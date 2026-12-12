"""Scout: clone, detect commands, record the baseline test run, map the repo, write context.md."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from autominds.db import now_iso
from autominds.events import EventType
from autominds.llm import LLMOutputError
from autominds.prompts import render
from autominds.stations.base import RunContext
from autominds.workspace.detect import Commands, detect_commands, is_greenfield
from autominds.workspace.git import SCRATCH_EXCLUDES
from autominds.workspace.repomap import SKIP_DIRS, RepoMap, build_repo_map
from autominds.workspace.services import ServiceError, start_postgres
from autominds.workspace.testparse import (
    TestResult,
    clear_reports,
    parse_test_output,
    safe_report_glob,
)

AGENT = "scout"
README_CHARS = 4000
MANIFEST_CHARS = 1500
MANIFESTS = ("package.json", "pyproject.toml", "setup.py", "requirements.txt", "pom.xml",
             "build.gradle", "go.mod", "Makefile", "Dockerfile", "pnpm-workspace.yaml")
OUTPUT_TAIL = 2000
TREE_DEPTH = 3
TREE_MAX = 200


@dataclass
class ScoutResult:
    commands: Commands
    greenfield: bool
    baseline: TestResult | None
    repo_map: RepoMap


def _readme(repo: Path) -> str:
    for p in sorted(repo.iterdir()):
        if p.is_file() and p.name.lower().startswith("readme"):
            return p.read_text(errors="replace")[:README_CHARS]
    return "(no README)"


def _tree(repo: Path) -> str:
    out: list[str] = []

    def walk(d: Path, depth: int) -> None:
        for e in sorted(d.iterdir(), key=lambda p: (p.is_file(), p.name)):
            if len(out) >= TREE_MAX:
                return
            if e.is_dir():
                if e.name in SKIP_DIRS:
                    continue
                out.append("  " * depth + e.name + "/")
                if depth + 1 < TREE_DEPTH:
                    walk(e, depth + 1)
            else:
                out.append("  " * depth + e.name)

    walk(repo, 0)
    return "\n".join(out)


def _manifests(repo: Path) -> str:
    parts = [f"### {n}\n{(repo / n).read_text(errors='replace')[:MANIFEST_CHARS]}"
             for n in MANIFESTS if (repo / n).is_file()]
    return "\n\n".join(parts) or "(none)"


def _ask_commands(ctx: RunContext, detected: Commands, readme: str, tree: str) -> Commands:
    prompt = render("scout_commands", readme=readme, manifests=_manifests(ctx.workdir), tree=tree)
    try:
        commands = ctx.llm.json(agent=AGENT, messages=[{"role": "user", "content": prompt}],
                                schema=Commands, prompt_name="scout_commands")
    except (LLMOutputError, ValueError) as exc:  # FakeLLM and bad schemas raise ValueError
        ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                     "could not obtain commands from the model; continuing without tests",
                     error=str(exc))
        return detected
    if commands.test_report and safe_report_glob(commands.test_report) is None:
        ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                     "rejected unsafe test_report glob from the model",
                     test_report=commands.test_report)
        commands.test_report = None
    return commands


def _install(ctx: RunContext, commands: Commands, task_id: int | None = None) -> None:
    if not commands.install:
        return
    ctx.agent(AGENT, "working", "installing dependencies", task_id)
    r = ctx.shell.run(ctx.run_id, AGENT, commands.install, ctx.workdir, task_id=task_id,
                      timeout_s=ctx.cfg.factory.limits.command_timeout_s)
    if r.exit_code != 0:
        ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                     f"install failed (exit {r.exit_code}); continuing",
                     task_id=task_id, command=commands.install, output=r.output[-2000:])


def start_services(ctx: RunContext, commands: Commands, task_id: int | None = None) -> bool:
    """Start what the repo's commands need (a Postgres) unless this process already has; its
    connection settings then reach every repo command of the run. A failure is reported and the
    run goes on: the tests that need the database will say so."""
    if "postgres" not in commands.services or "DATABASE_URL" in ctx.shell.repo_env:
        return False
    ctx.agent(AGENT, "working", "starting postgres", task_id)
    try:
        env = start_postgres(ctx.shell, ctx.run_id, AGENT, ctx.cfg.factory.postgres_image)
    except ServiceError as exc:
        ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                     f"postgres needed but not started: {exc}", task_id=task_id)
        return False
    ctx.shell.repo_env.update(env)
    ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                 f"postgres started for the run on port {env['PGPORT']}", task_id=task_id,
                 port=int(env["PGPORT"]), image=ctx.cfg.factory.postgres_image)
    return True


def resume_services(ctx: RunContext, commands: Commands) -> None:
    """A resumed run (a new process) gets a fresh database with its schema applied."""
    if "postgres" not in commands.services or "DATABASE_URL" in ctx.shell.repo_env:
        return
    try:
        if start_services(ctx, commands) and commands.setup:
            r = ctx.shell.run(ctx.run_id, AGENT, commands.setup, ctx.workdir,
                              timeout_s=ctx.cfg.factory.limits.command_timeout_s)
            if r.exit_code != 0:
                ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                             f"database setup failed on resume (exit {r.exit_code})",
                             command=commands.setup, output=r.output[-OUTPUT_TAIL:])
    finally:
        ctx.agent(AGENT, "idle", "")


def _setup(ctx: RunContext, commands: Commands, task_id: int | None = None) -> None:
    """Bring the database schema up; a setup that fails before any change is dropped (the gate
    must not blame a task for it)."""
    if not commands.setup:
        return
    ctx.agent(AGENT, "working", "setting up the database", task_id)
    r = ctx.shell.run(ctx.run_id, AGENT, commands.setup, ctx.workdir, task_id=task_id,
                      timeout_s=ctx.cfg.factory.limits.command_timeout_s)
    if r.exit_code != 0:
        ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                     f"database setup failed before any change (exit {r.exit_code}); "
                     "not run by the gate", task_id=task_id, command=commands.setup,
                     output=r.output[-OUTPUT_TAIL:])
        commands.setup = None


def _baseline_typecheck(ctx: RunContext, commands: Commands, task_id: int | None = None) -> None:
    """The gate holds tasks to the type check only when it passes before any change."""
    if not commands.typecheck:
        return
    ctx.agent(AGENT, "working", "running the type check", task_id)
    r = ctx.shell.run(ctx.run_id, AGENT, commands.typecheck, ctx.workdir, task_id=task_id,
                      timeout_s=ctx.cfg.factory.limits.command_timeout_s)
    if r.exit_code != 0:
        ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                     f"type check fails before any change (exit {r.exit_code}); not gated",
                     task_id=task_id, command=commands.typecheck, output=r.output[-OUTPUT_TAIL:])
        commands.typecheck = None


def _keep_detected(commands: Commands, detected: Commands) -> Commands:
    """The model's commands keep what detection found that the model does not answer."""
    if not commands.services:
        commands.services = detected.services
    return commands


def redetect_commands(ctx: RunContext, task_id: int | None = None) -> Commands | None:
    """Detect the commands again on the current working tree (a greenfield scaffold, or a repo
    whose first detection found no test command): detection, then the model fallback. When a
    test command is found, run the install, rewrite commands.json and return the commands;
    otherwise None."""
    ctx.agent(AGENT, "working", "re-detecting commands", task_id)
    try:
        commands = detect_commands(ctx.workdir)
        if commands.test is None and not is_greenfield(ctx.workdir):
            commands = _keep_detected(
                _ask_commands(ctx, commands, _readme(ctx.workdir), _tree(ctx.workdir)), commands)
        if not commands.test:
            return None
        start_services(ctx, commands, task_id)
        _install(ctx, commands, task_id)
        _setup(ctx, commands, task_id)
        _baseline_typecheck(ctx, commands, task_id)
        ctx.write_artifact("commands.json", commands)
        ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                     f"commands re-detected: {commands.stack}", task_id=task_id,
                     stack=commands.stack, test=commands.test, install=commands.install,
                     run=commands.run)
        return commands
    finally:
        ctx.agent(AGENT, "idle", "", task_id)


def run_scout(ctx: RunContext, repo_url: str | None, target: str | None = None) -> ScoutResult:
    cfg = ctx.cfg
    ctx.agent(AGENT, "working", "cloning repository")
    ctx.git.clone(repo_url)
    ctx.git.exclude(SCRATCH_EXCLUDES)
    if target:  # the baseline belongs to the branch the factory will merge into
        ctx.git.ensure_branch(target)
        # the run's start commit: the base every later comparison starts from
        ctx.write_artifact("start.json", json.dumps(
            {"sha": ctx.git.head_sha(), "branch": target}, indent=2))
    greenfield = is_greenfield(ctx.workdir)
    readme, tree = _readme(ctx.workdir), _tree(ctx.workdir)

    ctx.agent(AGENT, "working", "detecting commands")
    commands = detect_commands(ctx.workdir)
    if commands.test is None and not greenfield:
        commands = _keep_detected(_ask_commands(ctx, commands, readme, tree), commands)

    baseline: TestResult | None = None
    if not greenfield:
        start_services(ctx, commands)
        _install(ctx, commands)
        _setup(ctx, commands)
        _baseline_typecheck(ctx, commands)
        if commands.test:
            ctx.agent(AGENT, "working", "running baseline tests")
            clear_reports(ctx.workdir, commands.test_report)
            r = ctx.shell.run(ctx.run_id, AGENT, commands.test, ctx.workdir,
                              timeout_s=cfg.factory.limits.command_timeout_s)
            baseline = parse_test_output(r.output, r.exit_code, ctx.workdir, commands.test_report)
            ctx.db.insert(
                "test_runs", run_id=ctx.run_id, task_id=None, phase="baseline",
                passed=baseline.passed, failed=baseline.failed, errors=baseline.errors,
                skipped=baseline.skipped, total=baseline.total,
                failing_json=json.dumps(baseline.failing), parsed_from=baseline.parsed_from,
                ts=now_iso(),
            )

    ctx.agent(AGENT, "working", "mapping repository")
    repo_map = build_repo_map(ctx.workdir)
    ctx.agent(AGENT, "working", "writing context")
    prompt = render("scout_summary", readme=readme, tree=tree, repo_map=repo_map.render(),
                    commands=commands.model_dump_json(indent=2))
    summary = ctx.llm.text(agent=AGENT, messages=[{"role": "user", "content": prompt}],
                           prompt_name="scout_summary")

    ctx.write_artifact("context.md", summary)
    ctx.write_artifact("commands.json", commands)
    ctx.write_artifact("baseline.json", baseline if baseline else "null")
    ctx.write_artifact("repo_map.json", repo_map)
    ctx.agent(AGENT, "idle", "")
    return ScoutResult(commands=commands, greenfield=greenfield, baseline=baseline,
                       repo_map=repo_map)
