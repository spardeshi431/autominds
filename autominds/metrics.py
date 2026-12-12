"""Run metrics, computed only from the database."""
from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlparse

from pydantic import BaseModel

from autominds.db import DB
from autominds.runoptions import RunOptions

STATION_PROGRESS = {"scout": 2, "standards": 4, "analyst": 6, "planner": 10}
IN_FLIGHT = ("developing", "gating", "reviewing")
# merged after its review rounds ran out with review items still open: merged for the flow and
# for dependencies, but not done cleanly
MERGED_WITH_ISSUES = "merged_with_issues"
DONE = ("merged", "reviewed", MERGED_WITH_ISSUES)  # reviewed: a review-mode run's finished task
BUDGET_SKIPPED = "token budget exhausted"  # blocked_reason of a task skipped for the budget
BUDGET_DECISION = "token budget exhausted: remaining tasks skipped"
OPEN_ITEMS = "with open review items"  # suffix of the orchestrator's decision for such a task
TEST_MODS_APPROVED = "existing tests modified with human approval"
QA_RESULT = "qa.result"
SMOKE_STATION = "deploy"
CAP = 95.0  # a finished run with completion issues never shows more
FINISHED = ("done", "failed", "aborted")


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
    # in_progress | complete | complete_with_issues | incomplete
    outcome: str = "in_progress"
    completion_issues: list[str] = []  # why a finished run is not (cleanly) complete


DROPPED = "dropped by replan"


def _plan_order(db: DB, run_id: str) -> list[dict]:
    return db.query("SELECT id, title, status, blocked_reason FROM tasks WHERE run_id=? ORDER BY id",
                    (run_id,))


def _eligible(tasks: list[dict]) -> list[dict]:
    """The tasks still in the plan: a replan's dropped tasks never count (a budget skip does)."""
    return [t for t in tasks if not (t["status"] == "skipped" and t["blocked_reason"] == DROPPED)]


def _percent(run: dict, tasks: list[dict], done: int, blocking: bool) -> float:
    """Done share of the eligible tasks. A finished run is 100% only with no blocking completion
    issue (every task done cleanly, final QA passed, the smoke run healthy or not applicable),
    or when its options stopped it before the tasks (after the spec or the plan); else <= 95."""
    eligible = _eligible(tasks)
    if run["status"] == "done" and not RunOptions.from_json(run.get("options_json")).runs_tasks:
        return 100.0
    if run["status"] == "done" and not blocking:
        return 100.0
    if not eligible:
        return float(STATION_PROGRESS.get(run["current_station"] or "", 0))
    return min(CAP, 10 + 85 * done / len(eligible))


def _payloads(db: DB, run_id: str, type_: str, summary_like: str | None = None) -> list[dict]:
    sql = "SELECT task_id, summary, payload_json FROM events WHERE run_id=? AND type=?"
    args: tuple = (run_id, type_)
    if summary_like is not None:
        sql, args = sql + " AND summary LIKE ?", (*args, summary_like)
    out = []
    for row in db.query(sql + " ORDER BY id", args):
        try:
            data = json.loads(row["payload_json"] or "{}")
        except ValueError:
            data = {}
        out.append({**(data if isinstance(data, dict) else {}), "_task_id": row["task_id"],
                    "_summary": row["summary"]})
    return out


def _task_issues(db: DB, run_id: str, tasks: list[dict]) -> tuple[list[str], list[str]]:
    """(blocking, informational) issues of the tasks."""
    blocking: list[str] = []
    info: list[str] = []
    budget = [t for t in _eligible(tasks) if t["status"] == "skipped"
              and (t["blocked_reason"] or "").startswith(BUDGET_SKIPPED)]
    if budget:
        blocking.append(f"token budget exhausted, {len(budget)} task(s) skipped: "
                        + ", ".join(str(t["id"]) for t in budget))
    for t in _eligible(tasks):
        if t in budget:
            continue
        status, reason = t["status"], t["blocked_reason"] or ""
        if status == MERGED_WITH_ISSUES:
            blocking.append(f"task {t['id']} merged with open review items")
        elif status not in DONE:
            blocking.append(f"task {t['id']} {status}" + (f": {reason}" if reason else ""))
    done_ids = {t["id"] for t in tasks if t["status"] in DONE}
    for ev in _payloads(db, run_id, "decision", f"reviewed {OPEN_ITEMS}"):
        if ev["_task_id"] in done_ids:
            blocking.append(f"task {ev['_task_id']} reviewed with open review items")
    reviews: dict[int, dict] = {}
    for ev in _payloads(db, run_id, "review.verdict"):
        if ev["_task_id"] is not None:
            reviews[ev["_task_id"]] = ev  # the last review of each task decided it
    for task_id, ev in sorted(reviews.items()):
        if task_id not in done_ids:
            continue
        if ev.get("unavailable"):
            blocking.append(f"task {task_id}: review unavailable")
        elif ev.get("self_review"):
            info.append(f"reviewer was same model family as developer on task {task_id} "
                        f"(self-review by {ev.get('model')})")
    for ev in _payloads(db, run_id, "decision", f"{TEST_MODS_APPROVED}%"):
        if ev["_task_id"] in done_ids:
            info.append(f"task {ev['_task_id']} modified existing tests with human approval: "
                        + ", ".join(ev.get("files") or []))
    exhausted = _payloads(db, run_id, "decision", "budget exhausted")
    if exhausted and not budget:
        ev = exhausted[-1]
        info.append(f"token budget exceeded ({ev.get('tokens')} of {ev.get('budget')} tokens)")
    return blocking, info


def _smoke(db: DB, run_id: str) -> dict | None:
    """The smoke run's verdict: the deploy station's JSON detail (`healthy`, `method`,
    `applicable`, optional `checks`), else the deployer's own decision event. None: not run."""
    row = db.one("SELECT status, detail FROM stations WHERE run_id=? AND name=? AND task_id IS NULL "
                 "ORDER BY id DESC LIMIT 1", (run_id, SMOKE_STATION))
    if row is None:
        return None
    try:
        data = json.loads(row["detail"] or "")
    except ValueError:
        data = None
    if isinstance(data, dict) and "healthy" in data:
        data.setdefault("applicable", data.get("method") not in (None, "none"))
        return {**data, "_status": row["status"]}
    if row["status"] == "failed":
        return {"healthy": False, "applicable": True, "method": "?", "_status": "failed",
                "error": row["detail"] or ""}
    events = _payloads(db, run_id, "decision", "deploy %")
    if events and "healthy" in events[-1]:
        ev = events[-1]
        return {"healthy": bool(ev["healthy"]), "method": ev.get("method") or "none",
                "applicable": (ev.get("method") or "none") != "none", "_status": row["status"]}
    return {"healthy": False, "method": "none", "applicable": False, "_status": row["status"]}


def _check_target(check: dict, kind: str) -> str | None:
    """What a smoke check exercised, as an AC would name it: an http check's path (never the
    bare root), a cli check's subcommand words (without the program and its flags)."""
    target = str(check.get("target") or "")
    if kind == "http":
        path = urlparse(target).path if "://" in target else target.split("?", 1)[0]
        return path if path not in ("", "/") else None
    words = [w for w in target.split()[1:] if not w.startswith("-")]
    return " ".join(words) or None


def _smoke_verified(smoke: dict | None, row: dict) -> bool | None:
    """Did the smoke run verify this http_probe/cli AC? A check counts when it names the AC
    (`ac`/`acs`) or when its target (route, subcommand) appears in the AC's text; all such
    checks must pass. None when no check concerns the AC."""
    if not smoke or not isinstance(smoke.get("checks"), list):
        return None
    kind = "http" if row.get("verify") == "http_probe" else "cli"
    text = row.get("text") or ""
    results: list[bool] = []
    for check in smoke["checks"]:
        if not isinstance(check, dict):
            continue
        acs = check.get("acs") or ([check["ac"]] if check.get("ac") else [])
        if row.get("ac") not in acs:
            target = _check_target(check, kind) if check.get("kind") == kind else None
            if not target or target not in text:
                continue
        results.append(bool(check.get("ok", check.get("passed", check.get("healthy")))))
    return all(results) if results else None


def _qa_issues(db: DB, run_id: str, smoke: dict | None) -> tuple[list[str], list[str]]:
    """(blocking, informational) issues from the latest final QA summary."""
    results = _payloads(db, run_id, QA_RESULT)
    if not results:
        return ["final QA did not run"], []
    qa = results[-1]
    blocking: list[str] = []
    info: list[str] = []
    if not qa.get("mapped", True):
        blocking.append("final QA could not map acceptance criteria to tests")
    suite = qa.get("suite") or {}
    failing = (suite.get("failed") or 0) + (suite.get("errors") or 0)
    if failing:
        blocking.append(f"final test suite: {failing} failing")
    elif suite.get("exit_code") not in (0, None):
        blocking.append(f"final test suite exited {suite.get('exit_code')}")
    for row in qa.get("rows") or []:
        status, ac, verify = row.get("status"), row.get("ac"), row.get("verify") or ""
        if status == "covered":
            continue
        if status == "unverified" and verify == "manual":
            info.append(f"{ac} needs a manual check")
            continue
        if status in ("unverified", "uncovered") and verify in ("http_probe", "cli"):
            by_smoke = _smoke_verified(smoke, row)
            if by_smoke:
                continue
        note = f" ({row['note']})" if row.get("note") else ""
        blocking.append(f"{ac} not verified: {status}{note}")
    blocking += [f"gap: {g}" for g in qa.get("gaps") or []]
    return blocking, info


def _smoke_issues(smoke: dict | None, runs_deploy: bool) -> tuple[list[str], list[str]]:
    """(blocking, informational). Missing or not applicable is "not verified": blocking only
    when the project has a runnable app (`runnable` in the station detail)."""
    if smoke is None:
        return [], (["smoke run not verified (it did not run)"] if runs_deploy else [])
    if smoke.get("_status") == "failed":
        return [f"smoke run failed: {smoke.get('error') or 'error'}"[:300]], []
    if not smoke.get("applicable"):
        return (["smoke run not verified: the app was not started"]
                if smoke.get("runnable") else []), []
    if not smoke.get("healthy"):
        return [f"smoke run not healthy ({smoke.get('method') or 'unknown method'})"], []
    return [], []


def completion(db: DB, run: dict, tasks: list[dict]) -> tuple[str, list[str], bool]:
    """(outcome, issues, any blocking issue). Issues are human-readable; the blocking ones come
    first and keep a finished run below 100%."""
    opts = RunOptions.from_json(run.get("options_json"))
    blocking: list[str] = []
    info: list[str] = []
    if run["status"] in ("failed", "aborted"):
        blocking.append(f"run {run['status']}" + (f": {run['error']}" if run.get("error") else ""))
    if opts.runs_tasks:
        b, i = _task_issues(db, run["id"], tasks)
        blocking, info = blocking + b, info + i
        smoke = _smoke(db, run["id"])
        if opts.runs_final_qa:
            b, i = _qa_issues(db, run["id"], smoke)
            blocking, info = blocking + b, info + i
        b, i = _smoke_issues(smoke, opts.runs_deploy)
        blocking, info = blocking + b, info + i
    issues = blocking + info
    if run["status"] not in FINISHED:
        return "in_progress", issues, bool(blocking)
    if run["status"] == "done" and not opts.runs_tasks:
        return ("complete" if not issues else "complete_with_issues"), issues, False
    eligible = _eligible(tasks)
    all_done = run["status"] == "done" and all(t["status"] in DONE for t in eligible)
    if not all_done:
        return "incomplete", issues, True
    return ("complete" if not issues else "complete_with_issues"), issues, bool(blocking)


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
    outcome, issues, blocking = completion(db, run, tasks)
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
        percent_complete=_percent(run, tasks, done, blocking), station=run["current_station"] or "",
        phase=json.loads(phase["payload_json"]).get("to", "normal") if phase else "normal",
        stuck_on=_stuck_on(db, run_id, tasks),
        tests_passing=(latest or {}).get("passed") or 0,
        tests_failing=((latest or {}).get("failed") or 0) + ((latest or {}).get("errors") or 0),
        tests_total=total, tests_written=max(0, total - ((base or {}).get("total") or 0)),
        commits=commits, push_failing=bool(run["push_failing"]),
        tokens_in=usage["tin"], tokens_out=usage["tout"], cost_usd=round(usage["cost"], 6),
        human_inputs=run["human_inputs"] or 0, external_inputs=run["external_inputs"] or 0,
        elapsed_s=elapsed, outcome=outcome, completion_issues=issues)
