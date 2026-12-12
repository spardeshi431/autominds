import json

from autominds.db import now_iso
from autominds.metrics import compute_metrics

RUN = "r-1"


def _seed(db, statuses=("merged", "merged", "pending", "pending"), station="developer"):
    db.insert("runs", id=RUN, created_at=now_iso(), status="running", current_station=station,
              human_inputs=1, external_inputs=2, push_failing=0)
    for i, status in enumerate(statuses, 1):
        db.insert("tasks", run_id=RUN, id=i, title=f"task {i}", status=status, blocked_reason=None)


def _test_run(db, phase, passed, failed, total):
    db.insert("test_runs", run_id=RUN, phase=phase, passed=passed, failed=failed, errors=0,
              skipped=0, total=total, ts=now_iso())


def test_metrics_from_seeded_db(db):
    _seed(db)
    _test_run(db, "baseline", 5, 0, 5)
    _test_run(db, "gate", 14, 2, 16)
    for i in range(23):
        db.insert("commits", run_id=RUN, sha=f"s{i}", branch="main", pushed=1, ts=now_iso())
    db.insert("llm_calls", run_id=RUN, prompt_tokens=100, completion_tokens=40, cost_usd=0.5)
    db.insert("llm_calls", run_id=RUN, prompt_tokens=50, completion_tokens=10, cost_usd=0.34)
    m = compute_metrics(db, RUN)
    assert (m.tasks_total, m.tasks_done, m.tasks_blocked) == (4, 2, 0)
    assert m.percent_complete == 52.5
    assert (m.tests_passing, m.tests_failing, m.tests_total, m.tests_written) == (14, 2, 16, 11)
    assert m.commits == 23 and m.stuck_on == "nothing" and m.phase == "normal"
    assert m.cost_usd == 0.84 and (m.tokens_in, m.tokens_out) == (150, 50)
    assert (m.current_task_index, m.current_task_title) == (3, "task 3")
    assert (m.human_inputs, m.external_inputs, m.station) == (1, 2, "developer")


def test_metrics_in_flight_task_and_phase_event(db, bus):
    _seed(db, ("merged", "gating", "pending"))
    bus.emit(RUN, "clock.phase", "orchestrator", "p", **{"from": None, "to": "wind_down"})
    m = compute_metrics(db, RUN)
    assert (m.current_task_index, m.current_task_title, m.phase) == (2, "task 2", "wind_down")


def test_metrics_stuck_on_open_question(db):
    _seed(db, ("merged", "blocked"))
    db.update("tasks", {"run_id": RUN, "id": 2}, blocked_reason="gate failed")
    assert compute_metrics(db, RUN).stuck_on == "task 2: gate failed"
    db.insert("human_questions", run_id=RUN, asked_by="analyst", question="which db?",
              status="open", asked_at=now_iso())
    assert compute_metrics(db, RUN).stuck_on == "waiting for answer: which db?"


def test_metrics_before_plan_and_when_done(db):
    _seed(db, (), station="standards")
    m = compute_metrics(db, RUN)
    assert m.percent_complete == 4 and m.current_task_title == "" and m.tests_total == 0
    db.update("runs", {"id": RUN}, status="done", options_json='{"stop_after": "spec"}')
    m = compute_metrics(db, RUN)
    assert m.percent_complete == 100 and m.outcome == "complete" and m.completion_issues == []


def test_tests_written_never_negative(db):
    _seed(db)
    _test_run(db, "baseline", 9, 0, 9)
    _test_run(db, "final", 4, 0, 4)
    assert compute_metrics(db, RUN).tests_written == 0
    assert json.dumps(compute_metrics(db, RUN).model_dump())


def test_percent_complete_is_honest_for_a_done_run(db):
    """A2-I8: `done` with a blocked task is not 100%; tasks dropped by a replan never count."""
    _seed(db, ("merged", "merged", "blocked", "skipped"))
    db.execute("UPDATE tasks SET blocked_reason='dropped by replan' WHERE id=4")
    assert round(compute_metrics(db, RUN).percent_complete, 2) == round(10 + 85 * 2 / 3, 2)
    db.update("runs", {"id": RUN}, status="done")
    assert round(compute_metrics(db, RUN).percent_complete, 2) == round(10 + 85 * 2 / 3, 2)
    db.execute("UPDATE tasks SET status='merged' WHERE id=3")
    m = compute_metrics(db, RUN)  # no final QA yet: never 100
    assert m.percent_complete == 95 and m.outcome == "complete_with_issues"
    assert m.completion_issues[0] == "final QA did not run"
    _qa(db, [("AC-1", "covered")])
    _smoke(db, healthy=True)
    m = compute_metrics(db, RUN)
    assert m.percent_complete == 100 and m.outcome == "complete" and m.completion_issues == []


def test_elapsed_stops_at_the_last_event_once_the_run_ended(db, bus):
    """B4: a finished run's elapsed time does not keep growing."""
    from datetime import datetime, timedelta, timezone
    t0 = datetime(2026, 12, 12, 4, 30, tzinfo=timezone.utc)
    db.insert("runs", id=RUN, created_at=t0.isoformat(), status="running", human_inputs=0,
              external_inputs=0, push_failing=0)
    db.insert("events", run_id=RUN, ts=(t0 + timedelta(minutes=30)).isoformat(), type="run.finished",
              actor="orchestrator", summary="run finished", payload_json="{}")
    later = lambda: t0 + timedelta(hours=3)  # noqa: E731
    assert compute_metrics(db, RUN, now=later).elapsed_s == 3 * 3600
    db.update("runs", {"id": RUN}, status="done")
    assert compute_metrics(db, RUN, now=later).elapsed_s == 30 * 60


def _qa(db, rows, gaps=(), failed=0, mapped=True):
    db.insert("events", run_id=RUN, ts=now_iso(), actor="qa", type="qa.result", summary="qa",
              payload_json=json.dumps({
                  "mapped": mapped, "gaps": list(gaps),
                  "rows": [{"ac": a, "status": st, "verify": v} for a, st, *rest in rows
                           for v in [rest[0] if rest else ""]],
                  "suite": {"passed": 5, "failed": failed, "errors": 0, "total": 5 + failed,
                            "exit_code": 1 if failed else 0}}))


def _smoke(db, healthy=True, applicable=True, method="run_cmd", **extra):
    db.insert("stations", run_id=RUN, name="deploy", task_id=None, status="done",
              detail=json.dumps({"healthy": healthy, "method": method, "applicable": applicable,
                                 **extra}))


def _done_run(db, statuses=("merged", "merged")):
    _seed(db, statuses)
    db.update("runs", {"id": RUN}, status="done")


def test_merged_with_issues_counts_as_done_but_blocks_complete(db):
    _done_run(db, ("merged", "merged_with_issues"))
    _qa(db, [("AC-1", "covered")])
    _smoke(db)
    m = compute_metrics(db, RUN)
    assert m.tasks_done == 2 and m.percent_complete == 95
    assert m.outcome == "complete_with_issues"
    assert m.completion_issues == ["task 2 merged with open review items"]


def test_qa_rows_gaps_and_failing_suite_are_issues(db):
    _done_run(db)
    _qa(db, [("AC-1", "covered"), ("AC-2", "failing"), ("AC-3", "uncovered"),
             ("AC-4", "unverified", "manual")], gaps=["a web dashboard"], failed=2)
    _smoke(db)
    m = compute_metrics(db, RUN)
    assert m.percent_complete == 95
    assert m.completion_issues == [
        "final test suite: 2 failing", "AC-2 not verified: failing",
        "AC-3 not verified: uncovered", "gap: a web dashboard", "AC-4 needs a manual check"]


def test_manual_ac_alone_does_not_block_100(db):
    _done_run(db)
    _qa(db, [("AC-1", "covered"), ("AC-2", "unverified", "manual")])
    _smoke(db, applicable=False, method="none")
    m = compute_metrics(db, RUN)
    assert m.percent_complete == 100 and m.outcome == "complete_with_issues"
    assert m.completion_issues == ["AC-2 needs a manual check"]


def test_http_probe_ac_verified_by_the_smoke_run(db):
    _done_run(db)
    _qa(db, [("AC-1", "unverified", "http_probe"), ("AC-2", "unverified", "cli")])
    _smoke(db, checks=[{"ac": "AC-1", "ok": True}, {"acs": ["AC-2"], "ok": False}])
    m = compute_metrics(db, RUN)
    assert m.completion_issues == ["AC-2 not verified: unverified"]


def test_smoke_run_states(db):
    _done_run(db)
    _qa(db, [("AC-1", "covered")])
    assert compute_metrics(db, RUN).completion_issues == ["smoke run not verified (it did not run)"]
    assert compute_metrics(db, RUN).percent_complete == 100  # unknown whether there is an app
    _smoke(db, healthy=False)
    m = compute_metrics(db, RUN)
    assert m.percent_complete == 95 and m.completion_issues == ["smoke run not healthy (run_cmd)"]
    _smoke(db, healthy=False, applicable=False, method="none", runnable=True)
    assert compute_metrics(db, RUN).completion_issues == [
        "smoke run not verified: the app was not started"]
    db.insert("stations", run_id=RUN, name="deploy", task_id=None, status="failed", detail="boom")
    assert compute_metrics(db, RUN).completion_issues == ["smoke run failed: boom"]


def test_legacy_deploy_decision_event_is_read(db, bus):
    _done_run(db)
    _qa(db, [("AC-1", "covered")])
    db.insert("stations", run_id=RUN, name="deploy", task_id=None, status="done", detail=None)
    bus.emit(RUN, "decision", "deployer", "deploy none: not healthy", method="none", healthy=False)
    assert compute_metrics(db, RUN).completion_issues == []


def test_budget_skipped_tasks_count_and_are_listed(db):
    _done_run(db, ("merged", "skipped", "skipped", "skipped"))
    db.execute("UPDATE tasks SET blocked_reason='token budget exhausted' WHERE id IN (2, 3)")
    db.execute("UPDATE tasks SET blocked_reason='dropped by replan' WHERE id=4")
    _qa(db, [("AC-1", "covered")])
    _smoke(db)
    m = compute_metrics(db, RUN)
    assert round(m.percent_complete, 2) == round(10 + 85 / 3, 2) and m.outcome == "incomplete"
    assert m.completion_issues == ["token budget exhausted, 2 task(s) skipped: 2, 3"]


def test_review_flags_and_running_outcome(db, bus):
    _seed(db, ("merged", "merged", "pending"))
    bus.emit(RUN, "review.verdict", "reviewer", "r", task_id=1, self_review=True, model="m1")
    bus.emit(RUN, "review.verdict", "reviewer", "r", task_id=2, unavailable=True)
    bus.emit(RUN, "review.verdict", "reviewer", "r", task_id=2, unavailable=False)
    bus.emit(RUN, "decision", "orchestrator", "existing tests modified with human approval",
             task_id=2, files=["a_test.go"])
    m = compute_metrics(db, RUN)
    assert m.outcome == "in_progress"
    assert "reviewer was same model family as developer on task 1 (self-review by m1)" in \
        m.completion_issues
    assert "task 2 modified existing tests with human approval: a_test.go" in m.completion_issues
    assert not any("review unavailable" in i for i in m.completion_issues)


def test_failed_run_is_incomplete(db):
    _seed(db, ("merged",))
    db.update("runs", {"id": RUN}, status="failed", error="boom")
    m = compute_metrics(db, RUN)
    assert m.outcome == "incomplete" and m.completion_issues[0] == "run failed: boom"
    assert m.percent_complete == 95


def test_smoke_checks_matched_by_route_or_subcommand(db):
    _done_run(db)
    rows = [{"ac": "AC-1", "status": "unverified", "verify": "http_probe",
             "text": "GET /health returns 200"},
            {"ac": "AC-2", "status": "unverified", "verify": "cli",
             "text": "`tool add` prints the sum"},
            {"ac": "AC-3", "status": "unverified", "verify": "http_probe",
             "text": "GET /items lists items"}]
    db.insert("events", run_id=RUN, ts=now_iso(), actor="qa", type="qa.result", summary="qa",
              payload_json=json.dumps({"mapped": True, "gaps": [], "rows": rows,
                                       "suite": {"failed": 0, "errors": 0, "exit_code": 0}}))
    _smoke(db, checks=[{"kind": "http", "target": "http://127.0.0.1:8000/health", "ok": True},
                       {"kind": "http", "target": "/", "ok": True},
                       {"kind": "cli", "target": "tool add --help", "ok": True}])
    assert compute_metrics(db, RUN).completion_issues == ["AC-3 not verified: unverified"]
