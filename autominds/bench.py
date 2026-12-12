"""Bench runner: rehearse a Saturday run on a Task 22 problem and score it on hidden tests.

Per problem: isolated git repo + bare remote, a run with a freeze `time_budget_min` from now,
the change request injected mid-run, then the hidden tests in a fresh clone of the remote.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel

from autominds.db import now_iso
from autominds.events import EventType
from autominds.intake import submit_change_request
from autominds.stations.base import RunContext
from autominds.stations.deployer import stop_deploy
from autominds.workspace.detect import Commands
from autominds.workspace.git import Git
from autominds.workspace.services import ServiceError, start_postgres, stop_postgres
from autominds.workspace.shell import Shell
from autominds.workspace.testparse import TestResult, clear_reports, parse_test_output

AGENT = "bench"
HIDDEN_TIMEOUT_S = 900
INSTALL_TIMEOUT_S = 900
EVAL_DB = "-eval"  # the hidden tests' database, apart from the run's
WAIT_SLACK_S = 600
ABORT_WAIT_S = 30
IDENT = ["-c", "user.name=AutoMinds Bench", "-c", "user.email=bench@local"]
ROOT_ONLY_IGNORE = {".venv", "node_modules", "target", "build"}
ANY_DEPTH_IGNORE = {".git", "__pycache__", ".pytest_cache"}


def _copy_ignore(root: Path):
    """Caches anywhere; build output dirs only at the repo root (a Java package may be `build`)."""
    def ignore(src: str, names: list[str]) -> set[str]:
        at_root = Path(src) == root
        return {n for n in names if n in ANY_DEPTH_IGNORE or (at_root and n in ROOT_ONLY_IGNORE)}
    return ignore


class Problem(BaseModel):
    name: str
    repo_dir: Path
    problem_file: Path
    change_request_file: Path | None = None
    change_request_after_min: float | None = None
    time_budget_min: float
    hidden_tests_dir: Path
    hidden_copy_to: str
    hidden_cmd: str
    needs_deploy: bool = False
    dir: Path


class BenchResult(BaseModel):
    problem: str
    profile: str
    run_id: str
    status: str
    hidden_passed: int
    hidden_total: int
    tokens: int
    cost_usd: float
    duration_s: float


def load_problem(dir: Path) -> Problem:
    """Validate `<dir>/problem.yaml`; its file/dir keys are resolved against `dir`."""
    dir = Path(dir).resolve()
    meta = yaml.safe_load((dir / "problem.yaml").read_text(encoding="utf-8")) or {}
    for key in ("repo_dir", "problem_file", "change_request_file", "hidden_tests_dir"):
        if meta.get(key) is not None:
            meta[key] = dir / meta[key]
    return Problem(**meta, dir=dir)


def report_glob_for(workdir: Path) -> str | None:
    """JUnit report glob for build tools whose console output is too quiet to parse."""
    if (workdir / "pom.xml").is_file():
        return "target/surefire-reports/*.xml"
    if any(workdir.glob("build.gradle*")):
        return "build/test-results/test/*.xml"
    return None


def parse_hidden_result(workdir: Path, output: str, exit_code: int) -> TestResult | None:
    """The parsed hidden run; None when nothing could be parsed (only an exit code)."""
    parsed = parse_test_output(output, exit_code, workdir, report_glob_for(workdir))
    return None if parsed.parsed_from == "exit_code" else parsed


def parse_hidden(workdir: Path, output: str, exit_code: int) -> tuple[int, int]:
    """(passed, total) of the hidden run; (0, 0) when nothing could be parsed."""
    parsed = parse_hidden_result(workdir, output, exit_code)
    return (parsed.passed, parsed.total) if parsed else (0, 0)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *IDENT, *args], cwd=cwd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout.strip()


def _prepare_repo(problem: Problem, base: Path) -> tuple[Path, str]:
    """Copy repo/ to `base/work` (git init + commit) and a bare clone `base/remote.git`.
    Returns (remote path, branch)."""
    work, remote = base / "work", base / "remote.git"
    shutil.copytree(problem.repo_dir, work, ignore=_copy_ignore(problem.repo_dir))
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "--allow-empty", "-m", "bench: starting repo")
    branch = _git(work, "rev-parse", "--abbrev-ref", "HEAD")
    _git(base, "clone", "-q", "--bare", str(work), str(remote))
    return remote, branch


def _freeze_at(app_state, minutes: float) -> str:
    tz = ZoneInfo(app_state.cfg.factory.clock.tz)
    due = app_state.orchestrator.now().astimezone(tz) + timedelta(minutes=minutes)
    if due.second or due.microsecond:  # round up: the freeze is never earlier than the budget
        due = due.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return due.strftime("%H:%M")


def _note(app_state, run_id: str, text: str, **payload) -> None:
    app_state.bus.emit(run_id, EventType.DECISION, AGENT, text, **payload)


def _inject_change_request(app_state, run_id: str, text: str) -> None:
    row = app_state.db.one("SELECT status FROM runs WHERE id=?", (run_id,))
    if row and row["status"] == "running":
        submit_change_request(app_state.db, app_state.bus, run_id, text, "adapter")
    else:
        status = row["status"] if row else "missing"
        _note(app_state, run_id, f"change request not injected: the run is {status}",
              status=status)


def _evaluate_hidden(app_state, problem: Problem, run_id: str, remote: Path, branch: str,
                     base: Path) -> tuple[int, int, TestResult | None]:
    """Hidden tests in a fresh clone of `remote`; always stops the run's deploy afterwards."""
    cfg, db, bus = app_state.cfg, app_state.db, app_state.bus
    run_dir = Path(cfg.factory.runs_dir).resolve() / run_id
    shell = Shell(db, bus, cfg.factory.deny_patterns, HIDDEN_TIMEOUT_S)
    clone = base / "eval"
    ctx = RunContext(run_id=run_id, cfg=cfg, db=db, bus=bus, shell=shell,
                     git=Git(shell, run_id, run_dir / "repo"), llm=None, workdir=run_dir / "repo",
                     art_dir=run_dir / "artifacts")
    try:
        try:
            _git(base, "clone", "-q", "-b", branch, str(remote), str(clone))
        except RuntimeError as e:
            _note(app_state, run_id, f"hidden evaluation skipped: {e}")
            return 0, 0, None
        try:
            commands = Commands.model_validate_json(ctx.read_artifact("commands.json"))
        except (FileNotFoundError, ValueError):
            commands = Commands(stack="unknown")
        install = commands.install
        env: dict[str, str] = {}
        if "postgres" in commands.services:  # the hidden tests get a database of their own
            try:
                env.update(start_postgres(shell, run_id, AGENT, cfg.factory.postgres_image,
                                          suffix=EVAL_DB))
            except ServiceError as e:
                _note(app_state, run_id, f"postgres for the hidden tests not started: {e}")
        if install:
            res = shell.run(run_id, AGENT, install, clone, timeout_s=INSTALL_TIMEOUT_S, trusted=True)
            if res.exit_code != 0:
                _note(app_state, run_id, f"install failed (exit {res.exit_code}): {install}",
                      output_tail=res.output[-1000:])
        if commands.setup and env:
            res = shell.run(run_id, AGENT, commands.setup, clone, timeout_s=INSTALL_TIMEOUT_S,
                            env=env, trusted=True)
            if res.exit_code != 0:
                _note(app_state, run_id, f"database setup failed (exit {res.exit_code})",
                      output_tail=res.output[-1000:])
        healthy = True
        if problem.needs_deploy:
            try:
                deploy = json.loads(ctx.read_artifact("deploy.json"))
            except (FileNotFoundError, ValueError):
                deploy = {}
            healthy = bool(deploy.get("healthy") and deploy.get("url"))
            if healthy:
                env["BASE_URL"] = deploy["url"]
            else:
                _note(app_state, run_id, "deploy missing or unhealthy: hidden result forced to 0")
        shutil.copytree(problem.hidden_tests_dir, clone / problem.hidden_copy_to, dirs_exist_ok=True)
        clear_reports(clone, report_glob_for(clone))
        res = shell.run(run_id, AGENT, problem.hidden_cmd, clone, timeout_s=HIDDEN_TIMEOUT_S,
                        env=env, trusted=True)
        parsed = parse_hidden_result(clone, res.output, res.exit_code)
        if parsed is None:
            _note(app_state, run_id, f"hidden output unparsable (exit {res.exit_code})",
                  output_tail=res.output[-1500:])
            return 0, 0, None
        return (parsed.passed if healthy else 0), parsed.total, parsed
    finally:
        stop_deploy(ctx)
        stop_postgres(shell, run_id, AGENT, suffix=EVAL_DB)
        stop_postgres(shell, run_id, AGENT)  # the run's own, kept while its deploy ran


def run_problem(app_state, problem: Problem, profile: str = "default") -> BenchResult:
    """Run one problem end to end and record `bench_results` + a hidden `test_runs` row."""
    db, orch = app_state.db, app_state.orchestrator
    ts = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    base = Path(app_state.cfg.factory.runs_dir).resolve() / "bench-src" / f"{problem.name}-{ts}"
    base.mkdir(parents=True)
    remote, branch = _prepare_repo(problem, base)

    run_id = orch.create_run(problem.problem_file.read_text(encoding="utf-8"), str(remote), branch,
                             freeze_at=_freeze_at(app_state, problem.time_budget_min),
                             checkpoint_at=None)
    timer = None
    if problem.change_request_file and problem.change_request_after_min is not None:
        text = problem.change_request_file.read_text(encoding="utf-8")
        timer = threading.Timer(problem.change_request_after_min * 60, _inject_change_request,
                                (app_state, run_id, text))
        timer.daemon = True
    start = datetime.now()
    factory = app_state.cfg.factory
    awaiting = factory.await_change_requests
    if timer is None:  # no late change request will come: finish right after the report
        factory.await_change_requests = False
    orch.start(run_id)
    if timer:
        timer.start()
    try:
        status = orch.wait(run_id, problem.time_budget_min * 60 + WAIT_SLACK_S)
        if status == "running":
            orch.abort(run_id)
            status = orch.wait(run_id, ABORT_WAIT_S)
    finally:
        factory.await_change_requests = awaiting
        if timer:
            timer.cancel()
    duration = (datetime.now() - start).total_seconds()

    passed, total, parsed = _evaluate_hidden(app_state, problem, run_id, remote, branch, base)
    usage = db.one("SELECT COALESCE(SUM(prompt_tokens),0)+COALESCE(SUM(completion_tokens),0) AS tokens, "
                   "COALESCE(SUM(cost_usd),0) AS cost FROM llm_calls WHERE run_id=?", (run_id,))
    result = BenchResult(problem=problem.name, profile=profile, run_id=run_id, status=status,
                         hidden_passed=passed, hidden_total=total, tokens=int(usage["tokens"]),
                         cost_usd=float(usage["cost"]), duration_s=duration)
    db.insert("bench_results", problem=problem.name, profile=profile, run_id=run_id,
              hidden_passed=passed, hidden_total=total, tokens=result.tokens,
              cost_usd=result.cost_usd, duration_s=duration, ts=now_iso())
    db.insert("test_runs", run_id=run_id, task_id=None, phase="hidden", passed=passed,
              failed=parsed.failed if parsed else 0, errors=parsed.errors if parsed else 0,
              skipped=parsed.skipped if parsed else 0, total=total,
              failing_json=json.dumps(parsed.failing if parsed else []),
              parsed_from=parsed.parsed_from if parsed else "exit_code", ts=now_iso())
    return result
