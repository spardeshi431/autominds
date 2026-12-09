from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from autominds.clock import FreezeClock
from autominds.config import ClockCfg

TZ = ZoneInfo("Asia/Kolkata")


def _at(hhmm: str, cfg: ClockCfg | None = None) -> FreezeClock:
    h, m = hhmm.split(":")
    return FreezeClock(cfg or ClockCfg(), now=lambda: datetime(2026, 12, 12, int(h), int(m), tzinfo=TZ))


@pytest.mark.parametrize("hhmm,phase", [("14:00", "normal"), ("14:59", "normal"),
                                         ("15:00", "wind_down"), ("15:19", "wind_down"),
                                         ("15:20", "final"), ("15:30", "frozen")])
def test_clock_phases(hhmm, phase):
    assert _at(hhmm).phase() == phase


def test_no_freeze_is_always_normal():
    clock = _at("23:00", ClockCfg(freeze_at=None))
    assert clock.phase() == "normal" and clock.minutes_left() is None


def test_checkpoint_due_once():
    assert not _at("13:29").checkpoint_due()
    clock = _at("13:30")
    assert clock.checkpoint_due() is True
    assert clock.checkpoint_due() is False


def test_minutes_left_and_time_zone_handling():
    assert _at("15:00").minutes_left() == 30
    utc = FreezeClock(ClockCfg(), now=lambda: datetime(2026, 12, 12, 9, 30, tzinfo=ZoneInfo("UTC")))
    assert utc.phase() == "wind_down"  # 09:30 UTC is 15:00 in Kolkata
    naive = FreezeClock(ClockCfg(), now=lambda: datetime(2026, 12, 12, 15, 25))
    assert naive.phase() == "final"
    assert _at("15:10").seconds_to_final() == 600


# ---------------------------------------------------------------- orchestrator hooks

from tests.orch_helpers import (  # noqa: E402
    GOOD_ADD, KOLKATA, MORNING, MUL, SUB, _events, _plan, _task, _tasks, orch_env,  # noqa: F401
)


def _set_time(env, hh, mm=0):
    env.t = {"now": datetime(2026, 12, 12, hh, mm, tzinfo=KOLKATA)}
    env.orch.now = lambda: env.t["now"]


def _after_first_hands_call(env, hh, mm):
    """Move the fake time once the first hands call has returned."""
    real = env.hands.run

    def run(*args, **kw):
        result = real(*args, **kw)
        env.t["now"] = datetime(2026, 12, 12, hh, mm, tzinfo=KOLKATA)
        return result

    env.hands.run = run


def _freeze_decisions(env, rid):
    return [e for e in _events(env, rid, "decision") if e["summary"] == "freeze"]


def test_orchestrator_wind_down_blocks_new_tasks(orch_env):
    env = orch_env
    _set_time(env, 14, 0)
    _after_first_hands_call(env, 15, 5)
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    tasks = _tasks(env, rid)
    assert tasks[1]["status"] == "merged"  # in flight when the wind-down began: it finished
    assert tasks[2]["status"] == "skipped"
    assert [(d["task_id"], d["payload"]["phase"]) for d in _freeze_decisions(env, rid)] == [
        (2, "wind_down")]
    assert [c["task_id"] for c in env.hands.calls] == [1]
    assert [(e["payload"]["from"], e["payload"]["to"]) for e in _events(env, rid, "clock.phase")] == [
        (None, "normal"), ("normal", "wind_down")]
    names = [s["name"] for s in env.db.query(
        "SELECT name FROM stations WHERE run_id=? AND task_id IS NULL ORDER BY id", (rid,))]
    assert "final_qa" in names and "deploy" in names and names[-1] == "report"


def test_wind_down_gives_one_more_attempt_then_parks(orch_env):
    env = orch_env
    _set_time(env, 14, 0)
    _after_first_hands_call(env, 15, 5)
    bad = {"calc/ops.py": "def add(a, b):\n    return a - b - 7\n", **MUL}
    rid, status = env.run(_plan(_task(1)), {(1, 0): bad, (1, 1): {"calc/ops.py": "def add(a, b):\n    return a - b - 8\n"},
                                            (1, 2): GOOD_ADD})
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    t = _tasks(env, rid)[1]
    assert (t["status"], t["blocked_reason"]) == ("blocked", "freeze")
    assert [c["attempt"] for c in env.hands.calls] == [0, 1]  # exactly one attempt after the phase began
    assert _events(env, rid, "escalation") == []


def test_final_phase_parks_in_flight_task_and_pushes(orch_env):
    env = orch_env
    _set_time(env, 14, 0)
    _after_first_hands_call(env, 15, 25)
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    tasks = _tasks(env, rid)
    assert (tasks[1]["status"], tasks[1]["blocked_reason"]) == ("blocked", "freeze")
    assert tasks[2]["status"] == "skipped"
    assert env.db.query("SELECT 1 FROM commits WHERE run_id=? AND branch='main'", (rid,)) == []
    names = [s["name"] for s in env.db.query(
        "SELECT name FROM stations WHERE run_id=? AND task_id IS NULL ORDER BY id", (rid,))]
    assert names[-3:] == ["final_qa", "deploy", "report"]
    assert _events(env, rid, "git.push")  # the target is pushed after the report


def test_frozen_run_does_no_hands_no_qa_no_deploy_but_reports(orch_env):
    env = orch_env
    _set_time(env, 15, 40)
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    assert env.hands.calls == []
    assert {t["status"] for t in _tasks(env, rid).values()} == {"skipped"}
    assert len(_freeze_decisions(env, rid)) == 2
    names = [s["name"] for s in env.db.query(
        "SELECT name FROM stations WHERE run_id=? AND task_id IS NULL ORDER BY id", (rid,))]
    assert names == ["scout", "standards", "analyst", "planner", "report"]
    assert _events(env, rid, "checkpoint") == [] and _events(env, rid, "git.push") == []


def test_hands_timeout_never_runs_into_the_final_phase(orch_env):
    env = orch_env
    _set_time(env, 10, 0)
    env.cfg.factory.limits.hands_timeout_s = 99999
    seen = []
    real = env.hands.run
    env.hands.run = lambda brief, wd, model, url, timeout_s, attempt: (
        seen.append(timeout_s), real(brief, wd, model, url, timeout_s, attempt))[1]
    env.hands.script.update({(1, 0): MUL})
    rid = env.create(_plan(_task(1)))
    env.orch.db.update("runs", {"id": rid}, freeze_at="11:00")  # final starts 10:50
    env.orch.start(rid)
    assert env.orch.wait(rid, 120) == "done"
    assert seen == [50 * 60]


def test_checkpoint_pushes_target_once(orch_env):
    env = orch_env
    _set_time(env, 13, 35)
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    cps = _events(env, rid, "checkpoint")
    assert len(cps) == 1 and cps[0]["payload"]["pushed"] is True and len(cps[0]["payload"]["sha"]) == 40
