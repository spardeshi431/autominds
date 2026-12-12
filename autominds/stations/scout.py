"""Scout: clone, detect commands, record the baseline test run, map the repo, read the repo's
own documents (agent instructions, README, requirements, specs, docs) and write a structured
context.md plus the repo's verbatim rules (repo_rules.md / repo_rules.json)."""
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
from autominds.workspace.repodocs import (
    RepoDoc,
    Rule,
    build_context,
    docs_summary,
    extract_rules,
    features_section,
    find_docs,
    rules_markdown,
)
from autominds.workspace.repomap import SKIP_DIRS, RepoMap, build_repo_map
from autominds.workspace.testparse import (
    TestResult,
    clear_reports,
    parse_test_output,
    safe_report_glob,
)

AGENT = "scout"
README_CHARS = 20_000  # the whole README of almost every repo
AGENT_DOC_CHARS = 8_000  # agent-instruction files, shown to the summary model in full
OVERVIEW_CHARS = 4_000
MANIFEST_CHARS = 1500
MANIFESTS = ("package.json", "pyproject.toml", "setup.py", "requirements.txt", "pom.xml",
             "build.gradle", "go.mod", "Makefile", "Dockerfile")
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


def _install(ctx: RunContext, commands: Commands, task_id: int | None = None,
             only_components: bool = False) -> None:
    """The primary stack's install, then each component's (a frontend next to a backend)."""
    installs = [c.install for c in commands.components if c.install]
    if commands.install and not only_components:
        installs.insert(0, commands.install)
    for install in installs:
        ctx.agent(AGENT, "working", "installing dependencies", task_id)
        r = ctx.shell.run(ctx.run_id, AGENT, install, ctx.workdir, task_id=task_id,
                          timeout_s=ctx.cfg.factory.limits.command_timeout_s)
        if r.exit_code != 0:
            ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                         f"install failed (exit {r.exit_code}); continuing",
                         task_id=task_id, command=install, output=r.output[-2000:])


def refresh_commands(ctx: RunContext, current: Commands,
                     task_id: int | None = None) -> Commands | None:
    """After a task: detection again, no model call. Fills what the current commands lack (a
    run command for a new `serve` subcommand, a lint, a build) and adds new components (a
    frontend the plan created). Returns the updated commands, written to commands.json, or None
    when nothing changed."""
    found = detect_commands(ctx.workdir)
    if found.stack.split(" ")[0] != current.stack.split(" ")[0]:
        found.run = found.lint = found.build = None  # the model chose other tooling: keep it
    updated = current.model_copy(deep=True)
    changed = []
    for key in ("run", "lint", "build"):
        if getattr(updated, key) is None and getattr(found, key):
            setattr(updated, key, getattr(found, key))
            changed.append(key)
    if "run" in changed and found.port:
        updated.port = found.port
    have = {(c.stack, c.dir) for c in updated.components}
    new = [c for c in found.components if (c.stack, c.dir) not in have]
    if new:
        updated.components += new
        changed.append("components")
    if not changed:
        return None
    if new:
        _install(ctx, Commands(stack=updated.stack, components=new), task_id, only_components=True)
    ctx.write_artifact("commands.json", updated)
    ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                 f"commands updated: {', '.join(changed)}", task_id=task_id, changed=changed,
                 run=updated.run, lint=updated.lint,
                 components=[c.dir for c in updated.components])
    return updated


def redetect_commands(ctx: RunContext, task_id: int | None = None) -> Commands | None:
    """Detect the commands again on the current working tree (a greenfield scaffold, or a repo
    whose first detection found no test command): detection, then the model fallback. When a
    test command is found, run the install, rewrite commands.json and return the commands;
    otherwise None."""
    ctx.agent(AGENT, "working", "re-detecting commands", task_id)
    try:
        commands = detect_commands(ctx.workdir)
        if commands.test is None and not is_greenfield(ctx.workdir):
            commands = _ask_commands(ctx, commands, _readme(ctx.workdir), _tree(ctx.workdir))
        if not commands.test:
            return None
        _install(ctx, commands, task_id)
        ctx.write_artifact("commands.json", commands)
        ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                     f"commands re-detected: {commands.stack}", task_id=task_id,
                     stack=commands.stack, test=commands.test, install=commands.install,
                     run=commands.run)
        return commands
    finally:
        ctx.agent(AGENT, "idle", "", task_id)


def _overview(ctx: RunContext, readme: str, tree: str, repo_map: RepoMap, commands: Commands,
              docs: list[tuple[RepoDoc, str]], rules: list[Rule]) -> str:
    """The one model call of the scout: purpose, architecture, key modules and conventions."""
    agent_docs = "\n\n".join(f"### {d.path}\n{t[:AGENT_DOC_CHARS]}" for d, t in docs
                             if d.kind == "agent") or "(none)"
    prompt = render("scout_summary", readme=readme, tree=tree, repo_map=repo_map.render(),
                    commands=commands.model_dump_json(indent=2, exclude_none=True),
                    agent_docs=agent_docs, docs=docs_summary(docs),
                    features=features_section(repo_map), rules=len(rules))
    summary = ctx.llm.text(agent=AGENT, messages=[{"role": "user", "content": prompt}],
                           prompt_name="scout_summary")
    return summary.strip()[:OVERVIEW_CHARS]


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
        commands = _ask_commands(ctx, commands, readme, tree)

    baseline: TestResult | None = None
    if not greenfield:
        _install(ctx, commands)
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
    ctx.agent(AGENT, "working", "reading the repo's documents")
    docs = find_docs(ctx.workdir)
    rules = extract_rules(docs)
    ctx.write_artifact("repo_rules.md", rules_markdown(rules))
    ctx.write_artifact("repo_rules.json",
                       json.dumps([r.model_dump() for r in rules], indent=2))
    ctx.write_artifact("repo_docs.json", json.dumps([d.model_dump() for d, _ in docs], indent=2))
    ctx.agent(AGENT, "working", "writing context")
    overview = _overview(ctx, readme, tree, repo_map, commands, docs, rules)
    ctx.write_artifact("context.md", build_context(commands, repo_map, rules, docs, overview,
                                                   greenfield))
    ctx.write_artifact("commands.json", commands)
    ctx.write_artifact("baseline.json", baseline if baseline else "null")
    ctx.write_artifact("repo_map.json", repo_map)
    ctx.agent(AGENT, "idle", "")
    return ScoutResult(commands=commands, greenfield=greenfield, baseline=baseline,
                       repo_map=repo_map)
