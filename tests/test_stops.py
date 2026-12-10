"""Abort and pause stop a run at once: live processes are killed, waits end, restarts obey."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from autominds.gateway.core import QUOTA_STATUS, GatewayError
from autominds.hands.base import HandsResult, run_streaming
from autominds.human import HumanBroker, QuestionCancelled
from autominds.stops import STOPS, StopSwitch
from autominds.workspace.shell import Shell
from tests.fakes_hands import FakeHands
from tests.orch_helpers import (  # noqa: F401
    MUL,
    TIMEOUT,
    _events,
    _plan,
    _spec,
    _task,
    _tasks,
    orch_env,
)

SLEEPER = [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(120)"]


@pytest.fixture
def run_id(request):
    rid = f"stop-test-{request.node.name}"
    STOPS.clear(rid)
    yield rid
    STOPS.clear(rid)


def _popen(cmd=SLEEPER):
    return subprocess.Popen(cmd, start_new_session=True, stdout=subprocess.DEVNULL)


def _in_thread(fn):
    out: dict = {}
    t = threading.Thread(target=lambda: out.setdefault("value", fn()), daemon=True)
    t.start()
    return t, out


# ------------------------------------------------------------------ the switch itself

def test_stop_kills_tracked_processes_and_counts_them():
    stops = StopSwitch()
    proc = _popen()
    with stops.track("r", proc):
        assert stops.stop("r") == 1
        assert proc.wait(timeout=5) == -9
    assert stops.stopped("r") and stops.kills("r") == 1


def test_untrusted_process_of_a_stopped_run_dies_at_start_trusted_one_runs():
    stops = StopSwitch()
    stops.stop("r")
    proc = _popen()
    with stops.track("r", proc):
        assert proc.wait(timeout=5) == -9
    tidy = _popen([sys.executable, "-c", "pass"])
    with stops.track("r", tidy, kill_if_stopped=False):
        assert tidy.wait(timeout=10) == 0
    assert stops.kills("r") == 1


def test_clear_lets_the_run_start_processes_again():
    stops = StopSwitch()
    stops.stop("r")
    stops.clear("r")
    assert not stops.stopped("r")
    proc = _popen([sys.executable, "-c", "pass"])
    with stops.track("r", proc):
        assert proc.wait(timeout=10) == 0


def test_wait_ends_early_on_stop():
    stops = StopSwitch()
    threading.Timer(0.2, stops.stop, ("r",)).start()
    t0 = time.monotonic()
    assert stops.wait("r", 30) is True
    assert time.monotonic() - t0 < 5
    assert stops.wait("other", 0.01) is False


# ------------------------------------------------------------------ the process runners

def test_shell_command_is_killed_by_a_stop(db, bus, tmp_path, run_id):
    shell = Shell(db, bus, [], default_timeout_s=300)
    t, out = _in_thread(lambda: shell.run(run_id, "gate", "sleep 120", tmp_path))
    time.sleep(0.5)
    t0 = time.monotonic()
    STOPS.stop(run_id)
    t.join(15)
    assert not t.is_alive() and time.monotonic() - t0 < 10
    assert out["value"].exit_code != 0 and not out["value"].timed_out
    # later repo commands of the stopped run never get going; git (trusted) still runs
    assert shell.run(run_id, "gate", "sleep 120", tmp_path).exit_code != 0
    assert shell.run(run_id, "git", "true", tmp_path, trusted=True).exit_code == 0


def test_coding_agent_process_is_killed_by_a_stop(bus, tmp_path, run_id):
    up = threading.Event()
    t, out = _in_thread(lambda: run_streaming(
        bus, run_id, 1, SLEEPER, "agent", tmp_path, {"PATH": os.environ["PATH"]}, 300,
        lambda line: up.set()))
    assert up.wait(30)
    t0 = time.monotonic()
    STOPS.stop(run_id)
    t.join(15)
    assert not t.is_alive() and time.monotonic() - t0 < 10
    code, timed_out = out["value"]
    assert code != 0 and not timed_out


def test_question_wait_ends_when_the_run_is_stopped(db, bus, run_id):
    broker = HumanBroker(db, bus, default_timeout_s=600, sleep=lambda s: time.sleep(0.05))
    threading.Timer(0.3, STOPS.stop, (run_id,)).start()
    t0 = time.monotonic()
    with pytest.raises(QuestionCancelled):
        broker.ask(run_id, "analyst", "RS256 or HS256?", ["RS256", "HS256"], "RS256")
    assert time.monotonic() - t0 < 10
    assert db.one("SELECT status FROM human_questions")["status"] == "expired"


# ------------------------------------------------------------------ the orchestrator

class BlockingHands(FakeHands):
    """The first call runs a real long process through run_streaming, as OpenCode does."""

    def __init__(self, bus, script):
        super().__init__(script)
        self.bus = bus
        self.started = threading.Event()
        self.block = True
        self.blocked_for: float | None = None

    def run(self, brief, workdir, model_key, gateway_url, timeout_s, attempt):
        if not self.block:
            return super().run(brief, workdir, model_key, gateway_url, timeout_s, attempt)
        self.block = False
        t0 = time.monotonic()
        code, _ = run_streaming(self.bus, brief.run_id, brief.task_id, SLEEPER, "agent",
                                Path(workdir), {"PATH": os.environ["PATH"]}, 300,
                                lambda line: self.started.set())
        self.blocked_for = time.monotonic() - t0
        return HandsResult(ok=False, summary="", steps=0, transcript_path=Path(workdir) / "t",
                           error=f"agent exited with code {code}")


def _blocking(env, script=None):
    env.hands = BlockingHands(env.bus, script or {})
    env.orch.hands = env.hands
    return env.hands


def _start_and_wait_for_agent(env):
    rid = env.create(_plan(_task(1)))
    env.orch.start(rid)
    assert env.hands.started.wait(60), "the coding agent never started"
    return rid


def test_abort_kills_the_coding_agent_and_ends_the_run_at_once(orch_env):
    env = orch_env
    hands = _blocking(env)
    rid = _start_and_wait_for_agent(env)
    t0 = time.monotonic()
    env.orch.abort(rid)
    assert env.orch.wait(rid, timeout_s=30) == "aborted"
    assert time.monotonic() - t0 < 15 and hands.blocked_for < 30
    assert _tasks(env, rid)[1]["attempts"] == 0  # a killed step is not a failed attempt
    assert len(_events(env, rid, "run.aborted")) == 1
    row = env.db.one("SELECT stop_requested FROM runs WHERE id=?", (rid,))
    assert row["stop_requested"] is None
    dev = env.db.one("SELECT status, detail FROM stations WHERE run_id=? AND name='developer'",
                     (rid,))
    assert (dev["status"], dev["detail"]) == ("failed", "stopped by abort")


def test_pause_kills_the_agent_and_resume_redoes_the_task(orch_env):
    env = orch_env
    _blocking(env, {(1, 0): MUL})
    rid = _start_and_wait_for_agent(env)
    env.orch.pause(rid)
    assert env.orch.wait(rid, timeout_s=30) == "paused"
    assert _tasks(env, rid)[1]["attempts"] == 0
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    assert _tasks(env, rid)[1]["status"] == "merged"


def test_restart_honours_a_saved_abort_or_pause(orch_env):
    env = orch_env
    for rid, asked in (("r-abort", "abort"), ("r-pause", "pause"), ("r-plain", None)):
        env.db.insert("runs", id=rid, created_at="2026-12-12T00:00:00+00:00", status="running",
                      stop_requested=asked)
    assert env.orch.recover_stale() == ["r-plain"]  # only this one is resumed
    status = {r["id"]: (r["status"], r["stop_requested"])
              for r in env.db.query("SELECT id, status, stop_requested FROM runs")}
    assert status == {"r-abort": ("aborted", None), "r-pause": ("paused", None),
                      "r-plain": ("failed", None)}


class _OutOfQuota:
    def quota_exhausted(self, role):
        return role == "developer"


def test_out_of_quota_pauses_instead_of_burning_attempts(orch_env):
    env = orch_env
    env.orch.gateway = _OutOfQuota()
    rid, status = env.run(_plan(_task(1)), {})  # the hands fail: no model would answer
    assert status == "paused"
    assert len(env.hands.calls) == 1 and _tasks(env, rid)[1]["attempts"] == 0
    assert "out of quota" in env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]


def test_out_of_quota_in_a_station_pauses_without_automatic_retries(orch_env):
    env = orch_env
    plan = _plan(_task(1))
    rid = env.create(plan)
    env.llm.script["analyst"] = [GatewayError("every model is out of quota", QUOTA_STATUS),
                                 _spec(plan)]
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "paused"
    assert not [e for e in _events(env, rid, "decision") if "automatic retry" in e["summary"]]
    env.hands.script[(1, 0)] = MUL
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
