"""Deterministic seed: one realistic finished run for API tests and portal development.

    uv run python -m tests.seed [--db PATH] [--runs DIR]
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from autominds.db import DB

RUN_ID = "r-20261212-090000-seed"
T0 = datetime(2026, 12, 12, 9, 0, 0, tzinfo=timezone.utc)
MODELS = ("qwen3-coder", "deepseek-v3.2")
PRICES = {"qwen3-coder": (0.30, 1.00), "deepseek-v3.2": (0.28, 0.42)}
TASKS = [
    (1, "Add health endpoint", "feature"),
    (2, "Persist todos in SQLite", "feature"),
    (3, "Validate todo payloads", "feature"),
    (4, "Paginate todo listing", "feature"),
    (5, "Fix due-date timezone bug", "bugfix"),
]
PROBLEM = "# Todo API\n\nBuild a small todo service with a health endpoint, persistence and validation.\n"


def _ts(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat()


def seed(db: DB, runs_dir: Path) -> str:
    run_id = RUN_ID
    run_dir = Path(runs_dir) / run_id
    art_dir = run_dir / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    db.insert("runs", id=run_id, created_at=_ts(0), status="done", repo_url="https://example.com/todo.git",
              target_branch="main", problem=PROBLEM, workdir=str(run_dir / "repo"),
              current_station="report", human_inputs=1, external_inputs=1, push_failing=0)

    events: list[tuple[float, str, str, int | None, str, dict]] = []

    def ev(minute, typ, actor, summary, task_id=None, **payload):
        events.append((minute, typ, actor, task_id, summary, payload))

    stations: list[tuple[str, int | None, float, float]] = []
    ev(0, "run.created", "system", "run created: Todo API", repo_url="https://example.com/todo.git")
    ev(0.5, "run.started", "system", "run started")
    minute = 1.0
    for name in ("scout", "standards", "analyst", "planner"):
        ev(minute, "station.enter", "system", f"enter {name}", station=name)
        ev(minute + 1, "station.exit", "system", f"exit {name}", station=name, status="done")
        stations.append((name, None, minute, minute + 1))
        minute += 1.5
    for tid, title, _kind in TASKS:
        start = minute
        ev(start, "station.enter", "system", f"enter developer (task {tid})", tid, station="developer")
        ev(start + 3, "gate.result", "gate", f"gate passed for task {tid}", tid,
           passed=True, tests_passed=4 + tid, tests_failed=0)
        ev(start + 4, "review.verdict", "reviewer", f"approved: {title}", tid, verdict="approve")
        ev(start + 4.5, "git.merge", "merger", f"merged task {tid}", tid, sha=f"abc{tid:04d}")
        ev(start + 5, "task.status", "system", f"task {tid} merged", tid, status="merged")
        stations.append(("developer", tid, start, start + 2))  # the station names the orchestrator writes
        stations.append(("gate", tid, start + 2, start + 3))
        stations.append(("reviewer", tid, start + 3, start + 4))
        stations.append(("merge", tid, start + 4, start + 4.5))
        minute += 6
    for i, name in enumerate(("spec.md", "plan.json", "report.md")):
        ev(minute + i * 0.1, "artifact.written", "system", f"artifact written: {name}", name=name)
    ev(minute + 0.5, "human.question", "analyst", "question: Use UTC for due dates?", question_id=1)
    ev(minute + 0.6, "status.post", "reporter", "status posted", http_status=200)
    ev(minute + 1.5, "status.post", "reporter", "status posted", http_status=200)
    # the final QA summary metrics read: every AC verified by a passing test (a complete run)
    ev(minute + 1.5, "qa.result", "qa", "final QA: 1 of 1 ACs covered",
       rows=[{"ac": "AC-1", "status": "covered"}], mapped=True,
       suite={"passed": 1, "failed": 0, "errors": 0, "exit_code": 0}, gaps=[])
    ev(minute + 2, "run.finished", "system", "run finished", status="done")
    for m, typ, actor, tid, summary, payload in events:
        db.insert("events", run_id=run_id, ts=_ts(m), actor=actor, type=typ, task_id=tid,
                  summary=summary, payload_json=json.dumps(payload))

    for name, tid, a, b in stations:
        db.insert("stations", run_id=run_id, name=name, task_id=tid, status="done",
                  started_at=_ts(a), ended_at=_ts(b))
    for name, a, b in (("final_qa", minute, minute + 1), ("report", minute + 1, minute + 2)):
        db.insert("stations", run_id=run_id, name=name, task_id=None, status="done",
                  started_at=_ts(a), ended_at=_ts(b))

    for tid, title, kind in TASKS:
        db.insert("tasks", run_id=run_id, id=tid, title=title, kind=kind, goal=f"Goal: {title}",
                  spec_json="{}", status="merged", attempts=1, review_rounds=1,
                  model_key=MODELS[tid % 2], branch=f"task-{tid}", merged_sha=f"abc{tid:04d}")
        db.insert("commits", run_id=run_id, task_id=tid, sha=f"abc{tid:04d}", message=f"feat: {title}",
                  branch="main", pushed=1, ts=_ts(2 + 6 * tid))

    agents = ["scout", "analyst", "planner", "developer", "reviewer", "qa"]
    for i in range(20):
        agent = agents[i % len(agents)] if i < 6 else ("developer" if i % 2 else "reviewer")
        model = MODELS[i % 2]
        tin, tout = 800 + 150 * i, 200 + 40 * i
        pin, pout = PRICES[model]
        task = None if agent in ("scout", "analyst", "planner", "qa") else 1 + i % 5
        db.insert("llm_calls", run_id=run_id, agent=agent, task_id=task, model_key=model,
                  provider="openrouter", ts_start=_ts(1 + i), latency_ms=900 + 85 * i,
                  prompt_tokens=tin, completion_tokens=tout, tokens_estimated=0,
                  cost_usd=round((tin * pin + tout * pout) / 1e6, 6), provider_cost_usd=None,
                  status="ok", error=None, stream=0,
                  request_json=json.dumps({"model": model, "messages": [
                      {"role": "user", "content": f"seed prompt {i} for {agent}"}]}),
                  response_json=json.dumps({"choices": [{"message": {
                      "role": "assistant", "content": f"seed answer {i}"}}],
                      "usage": {"prompt_tokens": tin, "completion_tokens": tout}}))
    for agent in agents:
        db.insert("agent_state", run_id=run_id, agent=agent, status="idle", task_id=None, step="",
                  model_key=MODELS[0], updated_at=_ts(minute + 2))

    db.insert("test_runs", run_id=run_id, task_id=None, phase="baseline", passed=2, failed=0,
              errors=0, skipped=0, total=2, failing_json="[]", parsed_from="pytest", ts=_ts(2))
    db.insert("test_runs", run_id=run_id, task_id=5, phase="gate", passed=14, failed=0, errors=0,
              skipped=0, total=14, failing_json="[]", parsed_from="pytest", ts=_ts(32))
    db.insert("test_runs", run_id=run_id, task_id=None, phase="final", passed=14, failed=0, errors=0,
              skipped=0, total=14, failing_json="[]", parsed_from="pytest", ts=_ts(minute))

    db.insert("human_questions", run_id=run_id, asked_by="analyst", question="Use UTC for due dates?",
              options_json=json.dumps(["yes", "no"]), default_answer="yes", status="open",
              asked_at=_ts(minute + 0.5), deadline=_ts(minute + 10))
    for n in (1, 2):
        db.insert("status_posts", run_id=run_id, ts=_ts(minute + 0.6 * n), url="https://status.example/api",
                  payload_json=json.dumps({"run_id": run_id, "percent_complete": 100 if n == 2 else 95}),
                  http_status=200, error=None)

    for name, text in {"spec.md": "# Spec\n\n- AC-1: GET /health returns 200\n",
                       "plan.json": json.dumps({"tasks": [t[1] for t in TASKS]}, indent=2),
                       "report.md": "# Report\n\nAll 5 tasks merged.\n"}.items():
        path = art_dir / name
        path.write_text(text, encoding="utf-8")
        db.insert("artifacts", run_id=run_id, name=name, path=str(path),
                  kind=path.suffix.lstrip("."), updated_at=_ts(minute))
    return run_id


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed a demo run for portal development.")
    parser.add_argument("--db", type=Path, default=Path("data/autominds.db"))
    parser.add_argument("--runs", type=Path, default=Path("runs"))
    args = parser.parse_args()
    db = DB(args.db)
    db.migrate()
    if db.one("SELECT id FROM runs WHERE id=?", (RUN_ID,)):
        print(f"already seeded: {RUN_ID}")
        return
    print(f"seeded {seed(db, args.runs)}")


if __name__ == "__main__":
    main()
