import subprocess
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from autominds import orchestrator as orch_mod
from autominds.workspace.git import Git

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

from tests.delivery_helpers import approve_push, pushes_approved  # noqa: E402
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
    pushes_approved(env)  # in-run pushes need an approved push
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
    report_exit = [e for e in _events(env, rid, "station.exit")
                   if e["payload"]["station"] == "report"][0]
    final = [e for e in _events(env, rid, "decision") if e["summary"] == "final push"]
    assert len(final) == 1 and final[0]["payload"] == {"pushed": True}
    assert final[0]["id"] > report_exit["id"]


def test_frozen_run_does_no_hands_no_qa_no_deploy_but_reports(orch_env):
    env = orch_env
    pushes_approved(env)  # in-run pushes need an approved push
    _set_time(env, 15, 40)
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    assert env.hands.calls == []
    assert {t["status"] for t in _tasks(env, rid).values()} == {"skipped"}
    assert len(_freeze_decisions(env, rid)) == 2
    names = [s["name"] for s in env.db.query(
        "SELECT name FROM stations WHERE run_id=? AND task_id IS NULL ORDER BY id", (rid,))]
    assert names == ["scout", "standards", "analyst", "planner", "report"]
    assert _events(env, rid, "checkpoint") == []
    assert _final_pushes(env, rid) == [{"pushed": True}]  # the final push is unconditional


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
    pushes_approved(env)  # in-run pushes need an approved push
    _set_time(env, 13, 35)
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    cps = _events(env, rid, "checkpoint")
    assert len(cps) == 1 and cps[0]["payload"]["pushed"] is True and len(cps[0]["payload"]["sha"]) == 40


# ---------------------------------------------------------------- fix round 1

def _final_pushes(env, rid):
    return [e["payload"] for e in _events(env, rid, "decision") if e["summary"] == "final push"]


def _count_pushes(monkeypatch, fail_first=0):
    calls = []
    real = Git.push

    def push(self, branch):
        calls.append(branch)
        return False if len(calls) <= fail_first else real(self, branch)

    monkeypatch.setattr(Git, "push", push)
    return calls


def test_clock_cfg_validates_times_and_date():
    for bad in ("1530", "25:00", "15:61", "3:30pm", ""):
        with pytest.raises(ValueError):
            ClockCfg(freeze_at=bad)
        with pytest.raises(ValueError):
            ClockCfg(checkpoint_at=bad)
    with pytest.raises(ValueError):
        ClockCfg(date="12/12/2026")
    assert ClockCfg(freeze_at=None, checkpoint_at=None, date="2026-12-12").freeze_at is None


def test_create_run_rejects_bad_override_times(orch_env):
    with pytest.raises(ValueError):
        orch_env.orch.create_run("p", None, freeze_at="soon")
    with pytest.raises(ValueError):
        orch_env.orch.create_run("p", None, checkpoint_at="25:00")
    assert orch_env.db.query("SELECT id FROM runs") == []


def test_freeze_applies_only_on_the_event_date():
    cfg = ClockCfg(date="2026-12-12")
    other_day = FreezeClock(cfg, now=lambda: datetime(2026, 12, 10, 22, 0, tzinfo=TZ))
    assert other_day.phase() == "normal" and other_day.checkpoint_due() is False
    assert other_day.minutes_left() is None and other_day.seconds_to_final() is None
    event_day = FreezeClock(cfg, now=lambda: datetime(2026, 12, 12, 15, 5, tzinfo=TZ))
    assert event_day.phase() == "wind_down"
    # an explicit per-run time (date=None, as the orchestrator builds it) works on any day
    rehearsal = FreezeClock(ClockCfg(freeze_at="22:30", date=None),
                            now=lambda: datetime(2026, 12, 10, 22, 5, tzinfo=TZ))
    assert rehearsal.phase() == "wind_down"


def test_context_ignores_event_date_only_for_per_run_overrides(orch_env):
    env = orch_env
    env.t = {"now": datetime(2026, 12, 10, 22, 5, tzinfo=KOLKATA)}
    env.orch.now = lambda: env.t["now"]
    plain = env.orch.create_run("p", None)
    rehearsal = env.orch.create_run("p", None, freeze_at="22:30")
    assert env.orch._context(env.orch._run_row(plain)).clock.phase() == "normal"
    assert env.orch._context(env.orch._run_row(rehearsal)).clock.phase() == "wind_down"


def test_final_push_when_the_run_ends_in_wind_down(orch_env):
    env = orch_env
    pushes_approved(env)  # in-run pushes need an approved push
    _set_time(env, 14, 0)
    _after_first_hands_call(env, 15, 5)
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done"
    assert _final_pushes(env, rid) == [{"pushed": True}]


def test_final_push_when_the_report_raises(orch_env, monkeypatch):
    env = orch_env
    pushes_approved(env)  # in-run pushes need an approved push
    _set_time(env, 14, 0)

    def boom(ctx):
        raise RuntimeError("report exploded")

    monkeypatch.setattr(orch_mod, "run_report", boom)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "failed"
    assert "report exploded" in env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    # A2-I4: the failing report is retried 3 times; every pass still pushes the target
    assert _final_pushes(env, rid) == [{"pushed": True}] * 4


def test_no_approved_push_makes_no_push_calls(orch_env, monkeypatch):
    """Even a run whose delivery asks for a push pushes nothing by itself until a person
    approves it: the merges stay on the local target and a push request awaits approval."""
    from autominds.runoptions import RunOptions
    env = orch_env
    env.approve_pushes = False  # this test is about the run without an approval
    _set_time(env, 13, 35)
    env.cfg.factory.push = True  # the task-branch permission never pushes the target
    calls = _count_pushes(monkeypatch)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL}, options=RunOptions(delivery="push"))
    assert status == "done" and calls == []
    cps = _events(env, rid, "checkpoint")
    assert [c["payload"] for c in cps] == [{"pushed": False, "reason": "push not approved"}]
    rows = env.db.query("SELECT kind, status, requested_by FROM deliveries WHERE run_id=?", (rid,))
    assert rows == [{"kind": "push", "status": "awaiting_approval", "requested_by": "factory"}]
    assert _final_pushes(env, rid) == []
    assert env.db.one("SELECT push_failing FROM runs WHERE id=?", (rid,))["push_failing"] == 0


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_resume_after_the_freeze_only_reports(orch_env):
    env = orch_env
    _set_time(env, 14, 0)
    env.hands.crash_on.add((2, 0))
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "failed"
    env.hands.crash_on.clear()
    env.t["now"] = datetime(2026, 12, 12, 15, 40, tzinfo=KOLKATA)
    env.orch.resume(rid)
    assert env.orch.wait(rid, 120) == "done"
    tasks = _tasks(env, rid)
    assert (tasks[1]["status"], tasks[2]["status"]) == ("merged", "skipped")
    assert [(c["task_id"]) for c in env.hands.calls] == [1, 2]  # no hands call after the resume
    names = [s["name"] for s in env.db.query(
        "SELECT name FROM stations WHERE run_id=? AND task_id IS NULL ORDER BY id", (rid,))]
    assert names[-1] == "report" and "final_qa" not in names and "deploy" not in names
    assert [(e["payload"]["from"], e["payload"]["to"]) for e in _events(env, rid, "clock.phase")] == [
        (None, "normal"), ("normal", "frozen")]


def test_checkpoint_resume_safe_with_a_fresh_clock(orch_env, monkeypatch):
    env = orch_env
    _set_time(env, 13, 35)
    rid = env.orch.create_run("p", None)
    row = env.orch._run_row(rid)
    (env.cfg.factory.runs_dir / rid / "repo" / ".git").mkdir(parents=True)
    env.bus.emit(rid, "checkpoint", "orchestrator", "checkpoint", pushed=True, sha="x")
    calls = _count_pushes(monkeypatch)
    for _ in range(2):  # each resume builds a new FreezeClock whose checkpoint_due() is True again
        ctx = env.orch._context(row)
        assert ctx.clock.checkpoint_due() is True
        ctx2 = env.orch._context(row)
        env.orch._clock_tick(ctx2)
    assert calls == [] and len(_events(env, rid, "checkpoint")) == 1


def test_failed_checkpoint_push_is_retried_at_a_later_boundary(orch_env, monkeypatch):
    env = orch_env
    pushes_approved(env)  # in-run pushes need an approved push
    _set_time(env, 13, 35)
    _after_first_hands_call(env, 13, 37)
    _count_pushes(monkeypatch, fail_first=1)  # the checkpoint push is the first push call
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done"
    failed = [e for e in _events(env, rid, "decision") if e["summary"] == "checkpoint push failed"]
    cps = _events(env, rid, "checkpoint")
    assert len(failed) == 1 and len(cps) == 1 and cps[0]["payload"]["pushed"] is True
    assert failed[0]["id"] < cps[0]["id"]


def test_freeze_between_gate_and_review_parks_task_and_leaves_target(orch_env, monkeypatch):
    env = orch_env
    _set_time(env, 14, 0)
    real_gate = orch_mod.run_gate

    def gate(*args, **kw):
        result = real_gate(*args, **kw)
        env.t["now"] = datetime(2026, 12, 12, 15, 25, tzinfo=KOLKATA)
        return result

    monkeypatch.setattr(orch_mod, "run_gate", gate)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "done"
    t = _tasks(env, rid)[1]
    assert (t["status"], t["blocked_reason"]) == ("blocked", "freeze")
    assert env.db.query("SELECT 1 FROM stations WHERE run_id=? AND name IN ('reviewer','merge')",
                        (rid,)) == []
    remote = subprocess.run(["git", "--git-dir", str(env.remote), "log", "--format=%s", "main"],
                            capture_output=True, text=True, check=True).stdout.splitlines()
    assert remote == ["initial"]
    assert env.db.query("SELECT 1 FROM commits WHERE run_id=? AND branch='main'", (rid,)) == []


# ---------------------------------------------------------------- run-anchored times

def _anchored(anchor, now, freeze, cfg_kw=None):
    return FreezeClock(ClockCfg(freeze_at=freeze, checkpoint_at=None, date="2026-12-12", **(cfg_kw or {})),
                       now=lambda: now, anchor=anchor)


def test_anchored_freeze_across_midnight():
    anchor = datetime(2026, 12, 10, 23, 30, tzinfo=TZ)
    phases = {(10, 23, 31): "normal", (11, 0, 1): "wind_down", (11, 0, 21): "final",
              (11, 0, 30): "frozen"}
    for (d, h, m), want in phases.items():
        clock = _anchored(anchor, datetime(2026, 12, d, h, m, tzinfo=TZ), "00:30")
        assert clock.phase() == want, (d, h, m)  # date gate ignored with an anchor


def test_anchored_freeze_same_day_is_not_pushed_a_day():
    anchor = datetime(2026, 12, 10, 23, 0, tzinfo=TZ)
    assert _anchored(anchor, datetime(2026, 12, 10, 23, 21, tzinfo=TZ), "23:50").phase() == "wind_down"
    assert _anchored(anchor, datetime(2026, 12, 10, 23, 50, tzinfo=TZ), "23:50").phase() == "frozen"


def test_anchored_checkpoint_resolves_at_or_after_anchor():
    anchor = datetime(2026, 12, 10, 23, 30, tzinfo=TZ)
    cfg = ClockCfg(freeze_at=None, checkpoint_at="00:10")
    assert not FreezeClock(cfg, now=lambda: datetime(2026, 12, 10, 23, 59, tzinfo=TZ),
                           anchor=anchor).checkpoint_due()
    assert FreezeClock(cfg, now=lambda: datetime(2026, 12, 11, 0, 10, tzinfo=TZ),
                       anchor=anchor).checkpoint_due()


def test_run_created_at_2330_with_freeze_0030_is_not_frozen_at_2331(orch_env):
    env = orch_env
    env.t = {"now": datetime(2026, 12, 10, 23, 30, tzinfo=KOLKATA)}
    env.orch.now = lambda: env.t["now"]
    rid = env.orch.create_run("p", None, freeze_at="00:30")
    env.t["now"] = datetime(2026, 12, 10, 23, 31, tzinfo=KOLKATA)
    clock = env.orch._context(env.orch._run_row(rid)).clock
    assert clock.phase() == "normal"
    env.t["now"] = datetime(2026, 12, 11, 0, 31, tzinfo=KOLKATA)
    assert clock.phase() == "frozen"


def test_wind_down_merges_gate_passing_work_instead_of_another_round(orch_env):
    """A2-I7: in the wind-down a requested change is not worth losing the green work: merge."""
    from tests.orch_helpers import CHANGES
    env = orch_env
    _set_time(env, 14, 0)
    _after_first_hands_call(env, 15, 5)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL}, reviews=[CHANGES])
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    # merged to keep the green work, flagged: its review items are still open
    assert _tasks(env, rid)[1]["status"] == "merged_with_issues"
    assert [c["task_id"] for c in env.hands.calls] == [1]  # no second round in the wind-down
    assert [e for e in _events(env, rid, "decision") if e["summary"] == "merged with open review items"]


def test_failed_push_is_retried_at_a_boundary_a_minute_later(orch_env, monkeypatch):
    """A2-I3: a push that failed after a merge is retried within minutes, not only at the end."""
    from datetime import timedelta
    env = orch_env
    pushes_approved(env)  # in-run pushes need an approved push
    _set_time(env, 11, 0)
    calls, real_push = [], Git.push

    def push(self, branch):  # the merge of task 1 cannot push (the remote is down for a bit)
        calls.append(branch)
        if len(calls) == 1:
            return self._push_failed(branch, "remote unreachable")
        return real_push(self, branch)

    monkeypatch.setattr(Git, "push", push)
    real = env.hands.run

    def run(brief, *a, **kw):
        if brief.task_id == 2:
            env.t["now"] += timedelta(seconds=61)
        return real(brief, *a, **kw)

    env.hands.run = run
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done"
    retried = [e for e in _events(env, rid, "decision") if e["summary"] == "push retried"]
    assert retried and retried[0]["payload"]["pushed"] is True
    merge2 = next(e["id"] for e in _events(env, rid, "git.merge") if e["task_id"] == 2)
    assert retried[0]["id"] < merge2 and len(calls) >= 3
    assert env.db.one("SELECT push_failing FROM runs WHERE id=?", (rid,))["push_failing"] == 0


def test_final_push_retries_until_it_lands(orch_env, monkeypatch):
    env = orch_env
    _set_time(env, 11, 0)
    rid = env.orch.create_run("p", str(env.remote))
    approve_push(env.db, rid)
    ctx = env.orch._context(env.orch._run_row(rid))
    ctx.git.clone(str(env.remote))
    env.db.update("runs", {"id": rid}, push_failing=1)
    monkeypatch.setattr(env.orch, "_idle", lambda ctx, s: None)
    calls = _count_pushes(monkeypatch, fail_first=2)
    env.orch._final_push(ctx, "main")
    assert len(calls) == 3 and _final_pushes(env, rid) == [{"pushed": True}]
    calls.clear()
    env.db.update("runs", {"id": rid}, push_failing=1)
    env.t["now"] = datetime(2026, 12, 12, 15, 31, tzinfo=KOLKATA)  # frozen: one try only
    monkeypatch.setattr(Git, "push", lambda self, branch: calls.append(branch) or False)
    env.orch._final_push(ctx, "main")
    assert len(calls) == 1


def test_change_request_in_the_wind_down_is_deferred_not_left_pending(orch_env):
    """A2-M10: no new work starts in the wind-down; the request is marked so, with a reason."""
    from autominds.intake import submit_change_request
    env = orch_env
    _set_time(env, 14, 0)
    real = env.hands.run

    def run(brief, *a, **kw):
        result = real(brief, *a, **kw)
        env.t["now"] = datetime(2026, 12, 12, 15, 5, tzinfo=KOLKATA)
        submit_change_request(env.db, env.bus, brief.run_id, "late tweak", "portal")
        return result

    env.hands.run = run
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "done"
    assert env.db.one("SELECT status FROM change_requests")["status"] == "deferred"
    assert [e for e in _events(env, rid, "decision") if "deferred" in e["summary"]
            and e["payload"]["phase"] == "wind_down"]
