"""Coding-agent bake-off: one hands adapter, one bench problem, one task, hidden tests -> CSV.

    uv run python scripts/bakeoff.py --problem bench/problems/py-todo-api \
        --hands opencode|miniswe --model qwen3-coder --repeat 2

Uses a throwaway data dir (never the real data/ or runs/) and an in-process gateway.
"""
from __future__ import annotations

import argparse
import shutil
import socket
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
import yaml

from autominds.app import config_dir, create_app, load_dotenv
from autominds.artifacts import PlanTask, Spec
from autominds.config import AppConfig, load_config
from autominds.db import now_iso
from autominds.hands.brief import build_brief
from autominds.stations.base import RunContext
from autominds.workspace.git import Git
from autominds.workspace.repomap import build_repo_map
from autominds.workspace.shell import Shell
from autominds.workspace.testparse import clear_reports, parse_test_output

HEADER = ("hands,model,repeat,ok,hidden_passed,hidden_total,llm_calls,tokens_in,tokens_out,"
          "cost_usd,duration_s")
HIDDEN_TIMEOUT_S = 900
SETUP_TIMEOUT_S = 900
HANDS_TIMEOUT_S = 1200


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def repo_test_setup(repo: Path) -> tuple[str | None, str | None]:
    """(setup command, test command) for the copied starting repo, by project type."""
    if (repo / "package.json").is_file():
        return "npm ci", "npx vitest run"
    if (repo / "pom.xml").is_file():
        return None, "./mvnw -q -B test"
    if (repo / "requirements.txt").is_file():
        return ("python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt",
                ".venv/bin/python -m pytest -q")
    return None, None


def report_glob_for(workdir: Path) -> str | None:
    """JUnit report glob for build tools whose console output is too quiet to parse."""
    if (workdir / "pom.xml").is_file():
        return "target/surefire-reports/*.xml"
    if any(workdir.glob("build.gradle*")):
        return "build/test-results/test/*.xml"
    return None


def parse_hidden(workdir: Path, output: str, exit_code: int) -> tuple[int, int]:
    """(passed, total) of the hidden run; (0, 0) when nothing could be parsed."""
    parsed = parse_test_output(output, exit_code, workdir, report_glob_for(workdir))
    if parsed.parsed_from == "exit_code":
        return 0, 0
    return parsed.passed, parsed.total


def start_gateway(cfg: AppConfig):
    app = create_app(cfg, recover=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=cfg.factory.port,
                                           log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("gateway did not start within 15s")
        time.sleep(0.05)
    return app, server


def run_once(app, cfg: AppConfig, prob_dir: Path, meta: dict, hands_name: str, model: str,
             n: int, tmp: Path) -> str:
    from autominds.hands import make_hands

    db, bus = app.state.db, app.state.bus
    run_id = f"bakeoff-{hands_name}-{model}-{n}-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}"
    workdir = tmp / run_id / "repo"
    shutil.copytree(prob_dir / meta["repo_dir"], workdir)
    db.insert("runs", id=run_id, created_at=now_iso(), status="running", problem=meta["name"],
              workdir=str(workdir))
    shell = Shell(db, bus, cfg.factory.deny_patterns, 900)
    git = Git(shell, run_id, workdir, "bakeoff")
    if not (workdir / ".git").exists():
        shell.run(run_id, "bakeoff", "git init -q -b main", workdir, trusted=True)
    git.exclude([".venv/", "node_modules/", "__pycache__/", "*.pyc", ".pytest_cache/"])
    git.commit_all("bakeoff: starting repo")
    setup, test_cmd = repo_test_setup(workdir)
    if setup:
        res = shell.run(run_id, "bakeoff", setup, workdir, timeout_s=SETUP_TIMEOUT_S, trusted=True)
        if res.exit_code != 0:
            log(f"SETUP FAILED ({res.exit_code}): {setup}\n{res.output[-500:]}")

    problem = (prob_dir / meta["problem_file"]).read_text(encoding="utf-8")
    first = next((ln.lstrip("# ").strip() for ln in problem.splitlines() if ln.strip()), meta["name"])
    spec = Spec(summary=first, acceptance=[], contract=[])
    task = PlanTask(id=1, title=meta["name"], kind="feature", goal=problem, acceptance=[],
                    contract_items=[], files=[], tests_to_add=["tests for the new behaviour"])
    ctx = RunContext(run_id=run_id, cfg=cfg, db=db, bus=bus, shell=shell, git=git, llm=None,
                     workdir=workdir, art_dir=tmp / run_id / "artifacts")
    brief = build_brief(ctx, task, spec, build_repo_map(workdir))
    brief.test_cmd = test_cmd

    hands = make_hands(hands_name, bus, cfg)
    gateway_url = f"http://127.0.0.1:{cfg.factory.port}"
    log(f"[{run_id}] running {hands_name} with {model}")
    start = time.monotonic()
    try:
        result = hands.run(brief, workdir, model, gateway_url, HANDS_TIMEOUT_S, 1)
        ok, steps, error = result.ok, result.steps, result.error
    except Exception as e:  # noqa: BLE001 - a crashed hands is a data point, not a reason to lose rows
        ok, steps, error = False, 0, f"{type(e).__name__}: {e}"
    duration = time.monotonic() - start
    log(f"[{run_id}] hands ok={ok} steps={steps} error={error}")

    dest = workdir / meta["hidden_copy_to"]
    shutil.copytree(prob_dir / meta["hidden_tests_dir"], dest, dirs_exist_ok=True)
    clear_reports(workdir, report_glob_for(workdir))
    hidden = shell.run(run_id, "bakeoff", meta["hidden_cmd"], workdir, timeout_s=HIDDEN_TIMEOUT_S,
                       trusted=True)
    passed, total = parse_hidden(workdir, hidden.output, hidden.exit_code)
    if total == 0:
        log(f"[{run_id}] hidden output unparsable (exit {hidden.exit_code}):\n"
            f"{hidden.output[-1500:]}")

    row = db.one("SELECT COUNT(*) AS n, COALESCE(SUM(prompt_tokens),0) AS tin, "
                 "COALESCE(SUM(completion_tokens),0) AS tout, COALESCE(SUM(cost_usd),0) AS cost "
                 "FROM llm_calls WHERE run_id=?", (run_id,))
    db.update("runs", {"id": run_id}, status="done")
    return (f"{hands_name},{model},{n},{ok},{passed},{total},{row['n']},{row['tin']},"
            f"{row['tout']},{row['cost']:.6f},{duration:.1f}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--problem", type=Path, required=True)
    ap.add_argument("--hands", choices=["opencode", "miniswe"], required=True)
    ap.add_argument("--model", required=True, help="model key from config/models.yaml")
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--out", type=Path, help="append the CSV rows to this file")
    args = ap.parse_args(argv)

    load_dotenv()
    meta = yaml.safe_load((args.problem / "problem.yaml").read_text(encoding="utf-8"))
    prob_dir = args.problem.resolve()
    tmp = Path(tempfile.mkdtemp(prefix="bakeoff-"))
    cfg = load_config(config_dir())
    cfg.factory.data_dir, cfg.factory.runs_dir = tmp / "data", tmp / "runs"
    cfg.factory.port = free_port()
    cfg.factory.hands = args.hands
    app, server = start_gateway(cfg)
    if args.out and not args.out.exists():
        args.out.write_text(HEADER + "\n", encoding="utf-8")
    try:
        print(HEADER, flush=True)
        for n in range(1, args.repeat + 1):
            row = run_once(app, cfg, prob_dir, meta, args.hands, args.model, n, tmp)
            print(row, flush=True)
            if args.out:
                with args.out.open("a", encoding="utf-8") as f:
                    f.write(row + "\n")
    finally:
        server.should_exit = True
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
