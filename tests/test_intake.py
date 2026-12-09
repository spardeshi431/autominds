import json
import os
import threading
import time

import httpx
import pytest
import respx

from autominds.intake import (
    IntakeRunner,
    PollUrlAdapter,
    WatchFileAdapter,
    pending_change_requests,
    submit_change_request,
)
from tests.orch_helpers import APPROVE, MUL, SUB, _events, _plan, _spec, _task, _tasks

JOIN_S = 10
NEG = {"calc/neg.py": "def neg(a):\n    return -a\n",
       "tests/test_neg.py": "from calc.neg import neg\n\n\ndef test_neg():\n    assert neg(2) == -2\n"}


def _run(db, status="running"):
    db.insert("runs", id="r1", created_at="t", status=status, human_inputs=0, external_inputs=0)
    return "r1"


def test_submit_change_request_counts_external(db, bus):
    rid = _run(db)
    cr = submit_change_request(db, bus, rid, "  add delete  ", "api")
    row = db.one("SELECT * FROM runs WHERE id=?", (rid,))
    assert row["external_inputs"] == 1 and row["human_inputs"] == 0
    assert [(c["id"], c["text"], c["source"]) for c in pending_change_requests(db, rid)] == [
        (cr, "add delete", "api")]
    assert db.one("SELECT type FROM events WHERE type='change_request.received'")


def test_submit_rejects_empty_and_accepts_after_finish(db, bus):
    rid = _run(db, status="done")
    with pytest.raises(ValueError):
        submit_change_request(db, bus, rid, "  \n", "portal")
    submit_change_request(db, bus, rid, "late", "portal")
    assert len(pending_change_requests(db, rid)) == 1


@respx.mock
def test_poll_url_adapter_dedupes():
    route = respx.get("http://cr.test/x").mock(return_value=httpx.Response(200, text=" add X \n"))
    adapter = PollUrlAdapter("http://cr.test/x", httpx.Client())
    assert adapter.poll() == ["add X"]
    assert adapter.poll() == []
    route.mock(return_value=httpx.Response(200, text="add Y"))
    assert adapter.poll() == ["add Y"]


@respx.mock
def test_poll_url_adapter_ignores_non_200_and_empty():
    route = respx.get("http://cr.test/x").mock(return_value=httpx.Response(404, text="nope"))
    adapter = PollUrlAdapter("http://cr.test/x", httpx.Client())
    assert adapter.poll() == []
    route.mock(return_value=httpx.Response(200, text="  "))
    assert adapter.poll() == []


def test_watch_file_adapter(tmp_path):
    path = tmp_path / "cr.txt"
    adapter = WatchFileAdapter(path)
    with pytest.raises(FileNotFoundError):
        adapter.poll()
    path.write_text("")
    assert adapter.poll() == []
    path.write_text("change A\n")
    assert adapter.poll() == ["change A"]
    assert adapter.poll() == []
    path.write_text("change A\n")
    os.utime(path, ns=(1, 1))  # new mtime, same content
    assert adapter.poll() == []
    path.write_text("change B")
    os.utime(path, ns=(2, 2))
    assert adapter.poll() == ["change B"]


def test_intake_runner_submits_and_survives_errors(db, bus, tmp_path):
    rid = _run(db)
    path = tmp_path / "cr.txt"  # missing at first: an error, not a crash
    runner = IntakeRunner([WatchFileAdapter(path)], db, bus, rid, interval_s=0.05)
    runner.start()
    try:
        deadline = time.monotonic() + JOIN_S
        while not db.query("SELECT 1 FROM events WHERE type='error'") and time.monotonic() < deadline:
            time.sleep(0.02)
        path.write_text("from file")
        while not pending_change_requests(db, rid) and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        runner.stop()
        runner.join(JOIN_S)
    assert not runner.is_alive()
    assert [c["source"] for c in pending_change_requests(db, rid)] == ["adapter"]
    assert len(db.query("SELECT 1 FROM events WHERE type='error'")) == 1  # throttled


# ----------------------------------------------------------------------- orchestrator hook

def _plan_v2():
    return _plan(_task(1), _task(2, deps=[1]),
                 _task(3, deps=[1], files=(), new_files=("calc/sub.py",)))


def _submit_during(env, key_task, text):
    """Submit a change request while hands works on `key_task` (applied at the next safe point)."""
    real = env.hands.run
    state = {"rid": None, "done": False}

    def run(brief, *a, **kw):
        if brief.task_id == key_task and not state["done"]:
            state["done"] = True
            submit_change_request(env.db, env.bus, state["rid"], text, "api")
        return real(brief, *a, **kw)

    env.hands.run = run
    return state


def test_orchestrator_applies_cr_between_tasks(orch_env):
    env = orch_env
    plan1, plan2 = _plan(_task(1), _task(2, deps=[1])), _plan_v2()
    state = _submit_during(env, 1, "also add sub")
    rid = env.create(plan1)
    state["rid"] = rid
    env.llm.script["analyst"] += [_spec(plan2)]
    env.llm.script["planner"] += [plan2]
    env.llm.script["reviewer"] += [APPROVE]
    env.hands.script.update({(1, 0): MUL, (2, 0): NEG,
                             (3, 0): SUB})
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done", env.db.one(
        "SELECT error FROM runs WHERE id=?", (rid,))
    art = env.cfg.factory.runs_dir / rid / "artifacts"
    assert json.loads((art / "spec.json").read_text())["version"] == 2
    assert json.loads((art / "plan.json").read_text())["version"] == 2
    assert {t["status"] for t in _tasks(env, rid).values()} == {"merged"} and len(_tasks(env, rid)) == 3
    assert _events(env, rid, "replan")
    cr = env.db.one("SELECT * FROM change_requests WHERE run_id=?", (rid,))
    assert cr["status"] == "applied" and cr["applied_at"]
    applied = _events(env, rid, "change_request.applied")
    assert applied[0]["payload"]["spec_version"] == 2 and applied[0]["payload"]["plan_version"] == 2
    run = env.db.one("SELECT * FROM runs WHERE id=?", (rid,))
    assert run["external_inputs"] == 1 and run["human_inputs"] == 0


def test_bad_change_request_never_kills_run(orch_env):
    env = orch_env
    state = _submit_during(env, 1, "garbage")
    plan = _plan(_task(1), _task(2, deps=[1]))
    rid = env.create(plan)
    state["rid"] = rid
    env.llm.script["analyst"] += [RuntimeError("llm exploded")]
    env.hands.script.update({(1, 0): MUL, (2, 0): SUB})
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    assert env.db.one("SELECT status FROM change_requests")["status"] == "failed"
    assert {t["status"] for t in _tasks(env, rid).values()} == {"merged"}
    assert any("llm exploded" in e["summary"] for e in _events(env, rid, "error"))
    assert not _events(env, rid, "change_request.applied")


def test_failed_replan_restores_spec_and_marks_failed(orch_env):
    env = orch_env
    state = _submit_during(env, 1, "also sub")
    plan = _plan(_task(1), _task(2, deps=[1]))
    rid = env.create(plan)
    state["rid"] = rid
    env.llm.script["analyst"] += [_spec(_plan_v2())]
    env.llm.script["planner"] += [RuntimeError("no plan")]
    env.hands.script.update({(1, 0): MUL, (2, 0): SUB})
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    assert env.db.one("SELECT status FROM change_requests")["status"] == "failed"
    spec = json.loads((env.cfg.factory.runs_dir / rid / "artifacts" / "spec.json").read_text())
    assert spec["version"] == 1


def test_cr_before_planning_updates_spec_only(orch_env):
    env = orch_env
    plan = _plan(_task(1), _task(2, deps=[1]))
    rid = env.create(plan)
    real = env.llm.json

    def json_(agent, *a, **kw):  # the change request arrives while the analyst is working
        if agent == "analyst" and not env.db.query("SELECT 1 FROM change_requests"):
            submit_change_request(env.db, env.bus, rid, "tweak", "portal")
        return real(agent, *a, **kw)

    env.llm.json = json_
    env.llm.script["analyst"] += [_spec(plan)]
    env.hands.script.update({(1, 0): MUL, (2, 0): SUB})
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    art = env.cfg.factory.runs_dir / rid / "artifacts"
    assert json.loads((art / "spec.json").read_text())["version"] == 2
    assert json.loads((art / "plan.json").read_text())["version"] == 1
    assert env.db.one("SELECT status FROM change_requests")["status"] == "applied"
    assert not _events(env, rid, "replan")


def test_cr_before_analyst_is_folded_into_problem(orch_env):
    env = orch_env
    rid = env.create(_plan(_task(1)))
    submit_change_request(env.db, env.bus, rid, "use postgres", "api")
    env.hands.script.update({(1, 0): MUL})
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    prompt = next(c for c in env.llm.calls if c["agent"] == "analyst")["messages"][0]["content"]
    assert "## Change request\nuse postgres" in prompt
    assert env.db.one("SELECT status FROM change_requests")["status"] == "applied"
    assert not _events(env, rid, "replan")


def test_intake_adapter_runs_with_the_run(orch_env, tmp_path):
    env = orch_env
    path = tmp_path / "cr.txt"
    path.write_text("from adapter")
    env.cfg.factory.intake_adapters = [{"type": "watch_file", "path": str(path)}]
    rid = env.create(_plan(_task(1)))
    env.hands.script.update({(1, 0): MUL})
    env.llm.script["analyst"] += [_spec(_plan(_task(1)))]
    # the adapter's first poll races the run; whichever stage sees it, it ends up handled
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    crs = env.db.query("SELECT source FROM change_requests WHERE run_id=?", (rid,))
    assert [c["source"] for c in crs] == ["adapter"]
    assert env.db.one("SELECT external_inputs FROM runs WHERE id=?", (rid,))["external_inputs"] == 1
    assert env.orch.human.default_timeout_s == env.cfg.factory.limits.question_timeout_s
