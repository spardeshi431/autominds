import json
import os
import threading
import time

import httpx
import pytest
import respx

from autominds.intake import (
    MAX_ADAPTER_CRS,
    MAX_CR_CHARS,
    IntakeRunner,
    PollUrlAdapter,
    WatchFileAdapter,
    build_adapters,
    pending_change_requests,
    submit_change_request,
)
from autominds import orchestrator as orch_mod
from autominds.artifacts import Ambiguity
from tests.fakes_hands import SimulatedCrash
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
def test_poll_url_adapter_surfaces_non_200_and_ignores_empty():
    # A1-I5 changed this: a non-200 is an adapter error (the runner reports it, rate-limited)
    route = respx.get("http://cr.test/x").mock(return_value=httpx.Response(404, text="nope"))
    adapter = PollUrlAdapter("http://cr.test/x", httpx.Client())
    with pytest.raises(RuntimeError, match="HTTP 404"):
        adapter.poll()
    route.mock(return_value=httpx.Response(200, text="  "))
    assert adapter.poll() == []
    route.mock(return_value=httpx.Response(204))
    assert adapter.poll() == []


@respx.mock
def test_poll_url_adapter_skips_html_and_caps_length():
    route = respx.get("http://cr.test/x").mock(return_value=httpx.Response(
        200, text="<!DOCTYPE html><html><body>login</body></html>",
        headers={"content-type": "text/html; charset=utf-8"}))
    adapter = PollUrlAdapter("http://cr.test/x", httpx.Client())
    with pytest.raises(RuntimeError, match="HTML"):
        adapter.poll()
    route.mock(return_value=httpx.Response(200, text="x" * 50_000))
    [text] = adapter.poll()
    assert len(text) <= MAX_CR_CHARS + 40 and "truncated" in text


@respx.mock
def test_poll_url_adapter_extracts_json_key_or_regex():
    route = respx.get("http://cr.test/x").mock(return_value=httpx.Response(
        200, json={"status": "ok", "data": {"change_request": "Add tags", "ts": 1}}))
    adapter = PollUrlAdapter("http://cr.test/x", httpx.Client(), extract="json:data.change_request")
    assert adapter.poll() == ["Add tags"]
    route.mock(return_value=httpx.Response(200, json={"status": "ok", "data": {}}))
    assert adapter.poll() == []  # the key is not there yet: nothing announced
    route.mock(return_value=httpx.Response(200, text="== CR ==\nUse lower-case tags\n== END =="))
    rx = PollUrlAdapter("http://cr.test/x", httpx.Client(), extract=r"regex:== CR ==\n(.*?)\n== END")
    assert rx.poll() == ["Use lower-case tags"]
    with pytest.raises(ValueError):
        build_adapters([{"type": "poll_url", "url": "http://cr.test/x", "extract": "xpath:/a"}])


def test_adapter_change_requests_are_capped_per_run(db, bus):
    rid = _run(db)

    class Flood:
        n = 0

        def poll(self):
            Flood.n += 1
            return [f"change {Flood.n}"]

    runner = IntakeRunner([Flood()], db, bus, rid)
    for _ in range(6):
        runner.poll_once()
    assert len(pending_change_requests(db, rid)) == MAX_ADAPTER_CRS
    suppressed = db.query("SELECT summary FROM events WHERE type='decision'")
    assert len(suppressed) == 3 and all("suppressed" in e["summary"] for e in suppressed)
    submit_change_request(db, bus, rid, "typed by a teammate", "portal")  # the cap is adapters only
    assert len(pending_change_requests(db, rid)) == MAX_ADAPTER_CRS + 1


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


def test_adapter_text_folds_in_and_is_not_reingested(orch_env, tmp_path):
    env = orch_env
    path = tmp_path / "cr.txt"
    path.write_text("from adapter")
    plan = _plan(_task(1))
    rid = env.create(plan)
    adapters = [{"type": "watch_file", "path": str(path)}]
    from autominds.intake import build_adapters
    IntakeRunner(build_adapters(adapters), env.db, env.bus, rid).poll_once()
    env.cfg.factory.intake_adapters = adapters  # the run's own runner re-reads the same file
    env.hands.script.update({(1, 0): MUL})
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    crs = env.db.query("SELECT source, status FROM change_requests WHERE run_id=?", (rid,))
    assert [(c["source"], c["status"]) for c in crs] == [("adapter", "applied")]
    prompt = next(c for c in env.llm.calls if c["agent"] == "analyst")["messages"][0]["content"]
    assert "## Change request\nfrom adapter" in prompt
    assert env.db.one("SELECT external_inputs FROM runs WHERE id=?", (rid,))["external_inputs"] == 1


def test_restarted_runner_skips_stored_text_of_any_status(db, bus, tmp_path):
    rid = _run(db)
    path = tmp_path / "cr.txt"
    path.write_text("same text\n")
    for status in ("pending", "failed"):
        first = IntakeRunner([WatchFileAdapter(path)], db, bus, rid)
        first.poll_once()
        db.execute("UPDATE change_requests SET status=?", (status,))
        again = IntakeRunner([WatchFileAdapter(path)], db, bus, rid)  # fresh adapter state
        again.poll_once()
        assert len(db.query("SELECT 1 FROM change_requests")) == 1
        db.execute("DELETE FROM change_requests")
        db.execute("UPDATE runs SET external_inputs=0")
    first = IntakeRunner([WatchFileAdapter(path)], db, bus, rid)
    first.poll_once()
    IntakeRunner([WatchFileAdapter(path)], db, bus, rid).poll_once()
    assert db.one("SELECT external_inputs AS n FROM runs")["n"] == 1


def _crash_once(monkeypatch, name):
    real, state = getattr(orch_mod, name), {"left": 1}

    def wrapper(*a, **kw):
        if state["left"]:
            state["left"] -= 1
            raise SimulatedCrash(f"crash in {name}")
        return real(*a, **kw)

    monkeypatch.setattr(orch_mod, name, wrapper)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_crash_between_update_spec_and_replan_resumes_once(orch_env, monkeypatch):
    env = orch_env
    state = _submit_during(env, 1, "also add sub")
    rid = env.create(_plan(_task(1), _task(2, deps=[1])))
    state["rid"] = rid
    env.llm.script["analyst"] += [_spec(_plan_v2())]
    env.llm.script["planner"] += [_plan_v2()]
    env.llm.script["reviewer"] += [APPROVE]
    env.hands.script.update({(1, 0): MUL, (2, 0): NEG, (3, 0): SUB})
    _crash_once(monkeypatch, "replan")
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "failed"
    cr = env.db.one("SELECT status, spec_version FROM change_requests")
    assert (cr["status"], cr["spec_version"]) == ("applying", 2)
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    art = env.cfg.factory.runs_dir / rid / "artifacts"
    assert json.loads((art / "spec.json").read_text())["version"] == 2
    assert [c["status"] for c in env.db.query("SELECT status FROM change_requests")] == ["applied"]
    assert len(_events(env, rid, "change_request.applied")) == 1
    assert sum(1 for c in env.llm.calls if c["agent"] == "analyst") == 2  # analyst + one update
    assert {t["status"] for t in _tasks(env, rid).values()} == {"merged"}
    assert len(_tasks(env, rid)) == 3


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_crash_in_analyst_refolds_change_request(orch_env, monkeypatch):
    env = orch_env
    rid = env.create(_plan(_task(1)))
    submit_change_request(env.db, env.bus, rid, "use postgres", "api")
    env.hands.script.update({(1, 0): MUL})
    _crash_once(monkeypatch, "run_analyst")
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "failed"
    assert env.db.one("SELECT status, spec_version FROM change_requests") == {
        "status": "applying", "spec_version": 1}
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    prompt = next(c for c in env.llm.calls if c["agent"] == "analyst")["messages"][0]["content"]
    assert "## Change request\nuse postgres" in prompt
    assert env.db.one("SELECT status FROM change_requests")["status"] == "applied"


def test_cr_during_last_task_is_applied_when_loop_drains(orch_env):
    env = orch_env
    state = _submit_during(env, 2, "also add sub")
    rid = env.create(_plan(_task(1), _task(2, deps=[1])))
    state["rid"] = rid
    env.llm.script["analyst"] += [_spec(_plan_v2())]
    env.llm.script["planner"] += [_plan_v2()]
    env.llm.script["reviewer"] += [APPROVE]
    env.hands.script.update({(1, 0): MUL, (2, 0): NEG, (3, 0): SUB})
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    assert {t["status"] for t in _tasks(env, rid).values()} == {"merged"}
    assert len(_tasks(env, rid)) == 3
    merged3 = next(e["id"] for e in _events(env, rid, "task.status")
                   if e["task_id"] == 3 and e["payload"]["status"] == "merged")
    assert all(e["id"] > merged3 for e in _events(env, rid, "station.enter")
               if e["payload"]["station"] in ("final_qa", "deploy", "report"))


def test_blocking_ambiguity_times_out_in_real_run(orch_env):
    env = orch_env
    env.orch.human.default_timeout_s = 1
    plan = _plan(_task(1))
    spec = _spec(plan).model_copy(update={"ambiguities": [
        Ambiguity(question="Which DB?", blocking=True, default="sqlite", options=["sqlite", "pg"],
                  critical="unclear_goal")]})
    rid = env.create(plan, spec=spec)
    env.hands.script.update({(1, 0): MUL})
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    q = env.db.one("SELECT * FROM human_questions WHERE run_id=?", (rid,))
    assert q["status"] == "timed_out" and q["answer"] == "sqlite"
    assert env.db.one("SELECT human_inputs FROM runs WHERE id=?", (rid,))["human_inputs"] == 0
    assert _events(env, rid, "human.timeout")


# ----------------------------------------------------------------------- late change requests (A2-C3)

from datetime import datetime  # noqa: E402

from tests.orch_helpers import KOLKATA  # noqa: E402


def _stations(env, rid):
    return [(s["name"], s["status"]) for s in env.db.query(
        "SELECT name, status FROM stations WHERE run_id=? AND task_id IS NULL ORDER BY id", (rid,))]


def _script_v2(env):
    env.llm.script["analyst"] += [_spec(_plan_v2())]
    env.llm.script["planner"] += [_plan_v2()]
    env.llm.script["reviewer"] += [APPROVE]
    env.hands.script.update({(1, 0): MUL, (2, 0): NEG, (3, 0): SUB})


def test_cr_after_task_loop_before_final_qa_goes_back_to_tasks(orch_env):
    env = orch_env
    rid = env.create(_plan(_task(1), _task(2, deps=[1])))
    _script_v2(env)
    real_loop, calls = env.orch._task_loop, []

    def loop(ctx, st):  # the request lands after the loop drained, before the final stations
        real_loop(ctx, st)
        if not calls:
            calls.append(1)
            submit_change_request(env.db, env.bus, rid, "also add sub", "api")

    env.orch._task_loop = loop
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    tasks = _tasks(env, rid)
    assert len(tasks) == 3 and {t["status"] for t in tasks.values()} == {"merged"}
    assert env.db.one("SELECT status FROM change_requests")["status"] == "applied"
    assert [n for n, _ in _stations(env, rid)].count("final_qa") == 1


def _event_day(env, hh, mm=0):
    env.t = {"now": datetime(2026, 12, 12, hh, mm, tzinfo=KOLKATA)}
    env.orch.now = lambda: env.t["now"]


def test_cr_after_report_on_event_day_reruns_final_stations(orch_env, monkeypatch):
    env = orch_env
    env.cfg.factory.await_change_requests = True
    env.orch.cr_poll_s = 0.01
    _event_day(env, 11)
    rid = env.create(_plan(_task(1), _task(2, deps=[1])))
    _script_v2(env)
    original, waits = env.bus.emit, []

    def emit(run_id, type, actor, summary, task_id=None, **payload):
        eid = original(run_id, type, actor, summary, task_id=task_id, **payload)
        if str(type) == "decision" and summary.startswith("awaiting change requests"):
            waits.append(eid)
            if len(waits) == 1:  # the run is finished and waiting: the organizers' CR lands
                submit_change_request(env.db, env.bus, rid, "also add sub", "portal")
            else:  # waiting again after the rerun: the wind-down ends the wait
                env.t["now"] = datetime(2026, 12, 12, 15, 5, tzinfo=KOLKATA)
        return eid

    monkeypatch.setattr(env.bus, "emit", emit)
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done", env.db.one(
        "SELECT error FROM runs WHERE id=?", (rid,))["error"]
    tasks = _tasks(env, rid)
    assert len(tasks) == 3 and {t["status"] for t in tasks.values()} == {"merged"}
    assert env.db.one("SELECT status FROM change_requests")["status"] == "applied"
    finals = [s for s in _stations(env, rid) if s[0] in ("final_qa", "deploy", "report")]
    assert finals == [("final_qa", "superseded"), ("deploy", "superseded"), ("report", "superseded"),
                      ("final_qa", "done"), ("deploy", "done"), ("report", "done")]
    assert len(waits) == 2
    merged3 = next(e["id"] for e in _events(env, rid, "task.status")
                   if e["task_id"] == 3 and e["payload"]["status"] == "merged")
    assert merged3 > waits[0]


def test_no_active_clock_finishes_after_report(orch_env):
    env = orch_env
    env.cfg.factory.await_change_requests = True
    env.orch.now = lambda: datetime(2026, 12, 10, 10, 0, tzinfo=KOLKATA)  # not the event day
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "done"
    assert not [e for e in _events(env, rid, "decision")
                if e["summary"].startswith("awaiting change requests")]


def test_transient_cr_failure_is_retried_on_the_next_pass(orch_env):
    """A2-I5: one failed attempt (a model blip) does not drop the organizers' change request."""
    env = orch_env
    state = _submit_during(env, 1, "also add sub")
    rid = env.create(_plan(_task(1), _task(2, deps=[1])))
    state["rid"] = rid
    env.llm.script["analyst"] += [RuntimeError("model blip"), _spec(_plan_v2())]
    env.llm.script["planner"] += [_plan_v2()]
    env.llm.script["reviewer"] += [APPROVE]
    env.hands.script.update({(1, 0): MUL, (2, 0): NEG, (3, 0): SUB})
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=120) == "done"
    assert env.db.one("SELECT status FROM change_requests")["status"] == "applied"
    errors = [e for e in _events(env, rid, "error") if e["payload"].get("cr_id")]
    assert len(errors) == 1 and "model blip" in errors[0]["summary"]
    assert len(_tasks(env, rid)) == 3 and {t["status"] for t in _tasks(env, rid).values()} == {"merged"}
