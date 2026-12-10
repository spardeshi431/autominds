"""Run metrics, computed only from the database."""
from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime

from pydantic import BaseModel

from autominds.db import DB
from autominds.runoptions import RunOptions

STATION_PROGRESS = {"scout": 2, "standards": 4, "analyst": 6, "planner": 10}
IN_FLIGHT = ("developing", "gating", "reviewing")
DONE = ("merged", "reviewed")  # reviewed: a review-mode run's finished task


class RunMetrics(BaseModel):
    tasks_total: int = 0
    tasks_done: int = 0
    tasks_blocked: int = 0
    current_task_index: int = 0
    current_task_title: str = ""
    percent_complete: float = 0.0
    station: str = ""
    phase: str = "normal"
    stuck_on: str = "nothing"
    tests_passing: int = 0
    tests_failing: int = 0
    tests_total: int = 0
    tests_written: int = 0
    commits: int = 0
    push_failing: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    human_inputs: int = 0
    external_inputs: int = 0
    elapsed_s: float = 0.0


DROPPED = "dropped by replan"


def _plan_order(db: DB, run_id: str) -> list[dict]:
    return db.query("SELECT id, title, status, blocked_reason FROM tasks WHERE run_id=? ORDER BY id",
                    (run_id,))


def _percent(run: dict, tasks: list[dict], done: int) -> float:
    """Done (merged, or reviewed in review mode) share of the tasks still in the plan (a
    replan's dropped tasks never count); a finished run is 100% only when all of them are done,
    or when its options stopped it before the tasks (after the spec or the plan)."""
    eligible = [t for t in tasks if not (t["status"] == "skipped" and t["blocked_reason"] == DROPPED)]
    if run["status"] == "done" and (
            done >= len(eligible) or not RunOptions.from_json(run.get("options_json")).runs_tasks):
        return 100.0
    if not eligible:
        return float(STATION_PROGRESS.get(run["current_station"] or "", 0))
    return 10 + 85 * done / len(eligible)


def _current(tasks: list[dict], done: int) -> tuple[int, str]:
    if not tasks:
        return 0, ""
    for i, t in enumerate(tasks, 1):
        if t["status"] in IN_FLIGHT:
            return i, t["title"] or ""
    i = min(done + 1, len(tasks))
    return i, tasks[i - 1]["title"] or ""


def _stuck_on(db: DB, run_id: str, tasks: list[dict]) -> str:
    q = db.one("SELECT question FROM human_questions WHERE run_id=? AND status='open' "
               "ORDER BY id DESC LIMIT 1", (run_id,))
    if q:
        return f"waiting for answer: {q['question']}"
    blocked = [t for t in tasks if t["status"] == "blocked"]
    if blocked:
        last = blocked[-1]
        return f"task {last['id']}: {last['blocked_reason'] or 'blocked'}"
    return "nothing"


def compute_metrics(db: DB, run_id: str, now: Callable[[], datetime] | None = None) -> RunMetrics:
    run = db.one("SELECT * FROM runs WHERE id=?", (run_id,))
    if run is None:
        raise ValueError(f"unknown run {run_id}")
    tasks = _plan_order(db, run_id)
    done = sum(1 for t in tasks if t["status"] in DONE)
    index, title = _current(tasks, done)
    latest = db.one("SELECT passed, failed, errors, total FROM test_runs WHERE run_id=? AND "
                    "phase IN ('gate','final') ORDER BY id DESC LIMIT 1", (run_id,))
    base = db.one("SELECT total FROM test_runs WHERE run_id=? AND phase='baseline' "
                  "ORDER BY id DESC LIMIT 1", (run_id,))
    total = (latest or {}).get("total") or 0
    usage = db.one("SELECT COALESCE(SUM(prompt_tokens),0) AS tin, COALESCE(SUM(completion_tokens),0) "
                   "AS tout, COALESCE(SUM(cost_usd),0) AS cost FROM llm_calls WHERE run_id=?",
                   (run_id,))
    phase = db.one("SELECT payload_json FROM events WHERE run_id=? AND type='clock.phase' "
                   "ORDER BY id DESC LIMIT 1", (run_id,))
    commits = db.one("SELECT COUNT(*) AS n FROM commits WHERE run_id=?", (run_id,))["n"]
    clock_now = (now or (lambda: datetime.now(UTC)))()
    if run["status"] != "running":  # a finished run's clock stopped at its last event
        last = db.one("SELECT ts FROM events WHERE run_id=? ORDER BY id DESC LIMIT 1", (run_id,))
        try:
            clock_now = datetime.fromisoformat(last["ts"]) if last else clock_now
            if clock_now.tzinfo is None:
                clock_now = clock_now.replace(tzinfo=UTC)
        except (TypeError, ValueError):
            pass
    try:
        created = datetime.fromisoformat(run["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        elapsed = max(0.0, (clock_now - created).total_seconds())
    except (TypeError, ValueError):
        elapsed = 0.0
    return RunMetrics(
        tasks_total=len(tasks), tasks_done=done,
        tasks_blocked=sum(1 for t in tasks if t["status"] == "blocked"),
        current_task_index=index, current_task_title=title,
        percent_complete=_percent(run, tasks, done), station=run["current_station"] or "",
        phase=json.loads(phase["payload_json"]).get("to", "normal") if phase else "normal",
        stuck_on=_stuck_on(db, run_id, tasks),
        tests_passing=(latest or {}).get("passed") or 0,
        tests_failing=((latest or {}).get("failed") or 0) + ((latest or {}).get("errors") or 0),
        tests_total=total, tests_written=max(0, total - ((base or {}).get("total") or 0)),
        commits=commits, push_failing=bool(run["push_failing"]),
        tokens_in=usage["tin"], tokens_out=usage["tout"], cost_usd=round(usage["cost"], 6),
        human_inputs=run["human_inputs"] or 0, external_inputs=run["external_inputs"] or 0,
        elapsed_s=elapsed)
