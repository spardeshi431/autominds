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
    db.update("runs", {"id": RUN}, status="done")
    assert compute_metrics(db, RUN).percent_complete == 100


def test_tests_written_never_negative(db):
    _seed(db)
    _test_run(db, "baseline", 9, 0, 9)
    _test_run(db, "final", 4, 0, 4)
    assert compute_metrics(db, RUN).tests_written == 0
    assert json.dumps(compute_metrics(db, RUN).model_dump())
