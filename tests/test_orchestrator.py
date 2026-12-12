import json
import shutil
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from autominds import orchestrator as orch_mod
from autominds.artifacts import (
    AcceptanceCriterion,
    ContractItem,
    Plan,
    PlanTask,
    Review,
    ReviewItem,
    Spec,
)
from autominds.config import load_config
from autominds.db import DB, now_iso
from autominds.events import EventBus
from autominds.llm import LLMOutputError
from autominds.orchestrator import Orchestrator
from autominds.stations import scout
from autominds.workspace.detect import Commands
from autominds.workspace.git import Git, GitError
from tests.conftest import FIXTURES, REPO_ROOT, make_git_repo
from tests.orch_helpers import (  # noqa: F401
    APPROVE, BROKEN_ADD, CHANGES, GOOD_ADD, MUL, SUB, TIMEOUT, _detect, _events, _plan, _spec,
    _task, _tasks, orch_env,
)
from tests.fakes import FakeLLM
from tests.fakes_hands import FakeHands, SimulatedCrash

def _git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def _remote_subjects(env, branch="main"):
    return _git("--git-dir", str(env.remote), "log", "--format=%s", branch).splitlines()


def test_happy_path_two_tasks(orch_env):
    env = orch_env
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), {(1, 0): MUL, (2, 0): SUB})
    assert re.fullmatch(r"r-\d{8}-\d{6}-[0-9a-f]{4}", rid)
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    assert {t["status"] for t in _tasks(env, rid).values()} == {"merged"}
    assert env.db.one("SELECT COUNT(*) AS n FROM commits WHERE run_id=?", (rid,))["n"] == 4
    subjects = _remote_subjects(env)
    assert "merge: task-1 task 1" in subjects and "merge: task-2 task 2" in subjects
    stations = env.db.query("SELECT name, status FROM stations WHERE run_id=? AND task_id IS NULL "
                            "ORDER BY id", (rid,))
    assert [(s["name"], s["status"]) for s in stations] == [
        ("scout", "done"), ("standards", "done"), ("analyst", "done"), ("planner", "done"),
        ("final_qa", "done"), ("deploy", "done"), ("report", "done")]
    assert [e["type"] for e in _events(env, rid, "run.finished")] == ["run.finished"]
    assert len(_events(env, rid, "station.enter")) == len(_events(env, rid, "station.exit"))
    assert {r["status"] for r in env.db.query(
        "SELECT status FROM agent_state WHERE run_id=?", (rid,))} == {"idle"}
    assert [(c["task_id"], c["attempt"]) for c in env.hands.calls] == [(1, 0), (2, 0)]
    # the second task's gate counted its new test against task 1's gate result, not the baseline
    gate2 = json.loads((env.cfg.factory.runs_dir / rid / "artifacts" / "gate_2.json").read_text())
    assert gate2["tests_added"] == 1


def test_gate_failure_then_fix(orch_env):
    env = orch_env
    rid, status = env.run(_plan(_task(1)), {(1, 0): {**BROKEN_ADD, **MUL}, (1, 1): GOOD_ADD})
    assert status == "done"
    t = _tasks(env, rid)[1]
    assert t["status"] == "merged" and t["attempts"] == 1
    gates = _events(env, rid, "gate.result")
    assert [g["payload"]["passed"] for g in gates] == [False, True]
    assert "new test failures" in env.hands.calls[1]["brief"].failure
    assert [s["payload"]["status"] for s in _events(env, rid, "task.status")] == [
        "developing", "gating", "developing", "gating", "reviewing", "merged"]
    assert _events(env, rid, "task.status")[2]["payload"]["attempts"] == 1


def test_escalation_after_max_attempts(orch_env):
    env = orch_env
    rid, status = env.run(_plan(_task(1)), {(1, 3): MUL})
    assert status == "done"
    t = _tasks(env, rid)[1]
    assert t["status"] == "merged" and t["attempts"] == 3 and t["model_key"] == env.ladder[1]
    esc = [e for e in _events(env, rid, "escalation") if e["actor"] == "orchestrator"]
    assert len(esc) == 1
    assert esc[0]["payload"]["from"] == env.ladder[0] and esc[0]["payload"]["to"] == env.ladder[1]
    assert esc[0]["task_id"] == 1
    assert [c["model_key"] for c in env.hands.calls] == [env.ladder[0]] * 3 + [env.ladder[1]]


def test_blocked_task_defers_dependents_and_skips(orch_env):
    env = orch_env
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), {})
    assert status == "done"
    tasks = _tasks(env, rid)
    assert tasks[1]["status"] == "blocked" and tasks[2]["status"] == "skipped"
    assert tasks[1]["blocked_reason"] == "no scripted edit for task 1 attempt 4"
    assert tasks[2]["blocked_reason"] == "dependency 1 blocked"
    skip = [d for d in _events(env, rid, "decision") if d["task_id"] == 2]
    assert skip and skip[0]["payload"]["reason"] == "dependency 1 blocked"
    calls = env.hands.calls
    assert {c["task_id"] for c in calls} == {1}
    assert [c["attempt"] for c in calls] == [0, 1, 2, 3, 4]  # 4 normal attempts + 1 retry
    retry = calls[-1]
    assert retry["model_key"] == env.ladder[1]
    assert retry["brief"].failure.startswith("no scripted edit for task 1 attempt 3")
    assert "## Repo context\nrepo context" in retry["brief"].failure
    assert tasks[1]["attempts"] == 5


def test_blocked_task_retry_on_fresh_branch_unblocks_dependent(orch_env):
    env = orch_env
    junk = {**BROKEN_ADD, "junk.txt": "left over\n"}
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])),
                          {(1, 0): junk, (1, 4): MUL, (2, 0): SUB})
    assert status == "done"
    tasks = _tasks(env, rid)
    assert tasks[1]["status"] == "merged" and tasks[2]["status"] == "merged"
    assert [(c["task_id"], c["attempt"]) for c in env.hands.calls] == [
        (1, 0), (1, 1), (1, 2), (1, 3), (1, 4), (2, 0)]
    workdir = env.cfg.factory.runs_dir / rid / "repo"
    tree = _git("ls-tree", "-r", "--name-only", "main", cwd=workdir).splitlines()
    assert "junk.txt" not in tree and "calc/mul.py" in tree
    retry_decision = [d for d in _events(env, rid, "decision")
                      if d["task_id"] == 1 and "retry" in d["summary"]]
    assert retry_decision


def test_reviewer_sees_the_later_tasks_of_the_plan(orch_env):
    env = orch_env
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done"
    prompts = [c["messages"][0]["content"] for c in env.llm.calls if c["agent"] == "reviewer"]
    assert len(prompts) == 2
    assert "Later tasks" in prompts[0] and "- 2: task 2" in prompts[0]
    assert "Later tasks" not in prompts[1]


def test_reviewer_gets_the_wide_diff(orch_env, monkeypatch):
    env = orch_env
    seen = []

    def wide(git, base):
        seen.append(base)
        return "WIDE-DIFF-SENTINEL"
    monkeypatch.setattr(orch_mod, "review_diff", wide, raising=False)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "done" and len(seen) == 1
    prompt = next(c["messages"][0]["content"] for c in env.llm.calls if c["agent"] == "reviewer")
    assert "WIDE-DIFF-SENTINEL" in prompt


def test_review_loop_then_merge_with_open_items(orch_env):
    env = orch_env
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL, (1, 1): MUL, (1, 2): MUL},
                          reviews=[CHANGES, CHANGES, CHANGES])
    assert status == "done"
    t = _tasks(env, rid)[1]
    assert t["status"] == "merged" and t["review_rounds"] == 2 and t["attempts"] == 0
    assert len(_events(env, rid, "review.verdict")) == 3
    assert len(_events(env, rid, "gate.result")) == 3
    open_items = [d for d in _events(env, rid, "decision")
                  if d["summary"] == "merged with open review items"]
    assert len(open_items) == 1 and open_items[0]["payload"]["items"] == ["rename mul to multiply"]
    assert [c["brief"].review_items for c in env.hands.calls] == [
        [], ["rename mul to multiply"], ["rename mul to multiply"]]
    assert [c["attempt"] for c in env.hands.calls] == [0, 1, 2]


def test_retry_after_review_rounds_gets_its_own_rounds(orch_env):
    env = orch_env
    script = {(1, 0): MUL, (1, 1): MUL, (1, 2): BROKEN_ADD, (1, 6): MUL, (1, 7): MUL}
    rid, status = env.run(_plan(_task(1)), script, reviews=[CHANGES, CHANGES, CHANGES, APPROVE])
    assert status == "done"
    t = _tasks(env, rid)[1]
    assert t["status"] == "merged" and t["attempts"] == 4 and t["review_rounds"] == 3
    # hands invocation index = attempts + review_rounds, so no transcript is overwritten
    assert [c["attempt"] for c in env.hands.calls] == [0, 1, 2, 3, 4, 5, 6, 7]
    assert env.hands.calls[7]["brief"].review_items == ["rename mul to multiply"]
    assert not [d for d in _events(env, rid, "decision")
                if d["summary"] == "merged with open review items"]


# the simulated crash kills the run thread, which pytest reports as an unhandled thread exception
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_resume_after_crash_mid_task(orch_env):
    env = orch_env
    env.hands.crash_on.add((2, 0))
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), {(1, 0): MUL, (2, 0): SUB})
    assert status == "failed"
    row = env.db.one("SELECT error FROM runs WHERE id=?", (rid,))
    assert row["error"].startswith(f"{SimulatedCrash.__name__}: simulated crash")
    assert not _events(env, rid, "run.finished")  # a dying thread is never reported as done
    assert len(_events(env, rid, "run.failed")) == 1
    assert _tasks(env, rid)[2]["status"] == "developing"
    env.hands.crash_on.clear()
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    tasks = _tasks(env, rid)
    assert tasks[1]["status"] == "merged" and tasks[2]["status"] == "merged"
    assert tasks[2]["attempts"] == 0  # a crash is not a failed attempt
    n1 = env.db.one("SELECT COUNT(*) AS n FROM commits WHERE run_id=? AND task_id=1", (rid,))["n"]
    assert n1 == 2
    assert [(c["task_id"], c["attempt"]) for c in env.hands.calls] == [(1, 0), (2, 0), (2, 0)]
    assert env.db.one("SELECT COUNT(*) AS n FROM stations WHERE run_id=? AND name='scout'",
                      (rid,))["n"] == 1
    dev2 = env.db.query("SELECT status FROM stations WHERE run_id=? AND name='developer' "
                        "AND task_id=2 ORDER BY id", (rid,))
    assert [d["status"] for d in dev2] == ["failed", "done"]
    assert len(_events(env, rid, "run.started")) == 2
    assert "merge: task-2 task 2" in _remote_subjects(env)


def test_station_exception_marks_run_failed(orch_env):
    env = orch_env
    plan = _plan(_task(1))
    rid = env.create(plan)
    # A2-I4: a station failure is retried automatically; it fails the run only when it persists
    env.llm.script["analyst"] = [LLMOutputError("analyst: no valid Spec after retries")] * 4
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "failed"
    assert len([e for e in _events(env, rid, "decision")
                if e["summary"].startswith("automatic retry")]) == 3
    row = env.db.one("SELECT error FROM runs WHERE id=?", (rid,))
    assert row["error"] == "LLMOutputError: analyst: no valid Spec after retries"
    failed = _events(env, rid, "run.failed")
    assert len(failed) == 1 and "LLMOutputError" in failed[0]["payload"]["traceback"]
    st = env.db.one("SELECT status, detail FROM stations WHERE run_id=? AND name='analyst'", (rid,))
    assert st["status"] == "failed" and "no valid Spec" in st["detail"]
    assert {r["status"] for r in env.db.query(
        "SELECT status FROM agent_state WHERE run_id=?", (rid,))} == {"idle"}


def test_resume_after_station_failure_reuses_done_stations(orch_env):
    env = orch_env
    plan = _plan(_task(1))
    rid = env.create(plan)
    spec = env.llm.script["analyst"][0]
    env.llm.script["analyst"] = [LLMOutputError("boom")] * 4  # A2-I4: 1 try + 3 automatic
    env.hands.script[(1, 0)] = MUL
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "failed"
    env.llm.script["analyst"] = [spec]
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    assert env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"] is None
    assert [c["agent"] for c in env.llm.calls] == ["scout", *["analyst"] * 5, "planner",
                                                   "reviewer", "qa", "reporter"]
    clones = env.db.query("SELECT cmd FROM tool_commands WHERE run_id=? AND cmd LIKE '%clone%'",
                          (rid,))
    assert len(clones) == 1
    assert _tasks(env, rid)[1]["status"] == "merged"


def _on_event(env, monkeypatch, match, action):
    """Call action(run_id) right after the first event for which match(type, payload) holds."""
    original = env.bus.emit
    fired = []

    def emit(run_id, type, actor, summary, task_id=None, **payload):
        eid = original(run_id, type, actor, summary, task_id=task_id, **payload)
        if not fired and match(str(type), payload):
            fired.append(task_id)
            action(run_id)
        return eid

    monkeypatch.setattr(env.bus, "emit", emit)


def _on_first_merge(env, monkeypatch, action):
    _on_event(env, monkeypatch, lambda type_, payload: type_ == "git.merge", action)


def test_abort_stops_between_tasks(orch_env, monkeypatch):
    env = orch_env
    _on_first_merge(env, monkeypatch, env.orch.abort)
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "aborted"
    tasks = _tasks(env, rid)
    assert tasks[1]["status"] == "merged" and tasks[2]["status"] == "pending"
    assert [c["task_id"] for c in env.hands.calls] == [1]
    assert len(_events(env, rid, "run.aborted")) == 1
    assert not _events(env, rid, "run.finished")
    with pytest.raises(ValueError):
        env.orch.resume(rid)


def test_pause_then_resume(orch_env, monkeypatch):
    env = orch_env
    _on_first_merge(env, monkeypatch, env.orch.pause)
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "paused"
    assert len(_events(env, rid, "run.paused")) == 1
    assert _tasks(env, rid)[2]["status"] == "pending"
    with pytest.raises(ValueError):
        env.orch.start(rid)
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    assert {t["status"] for t in _tasks(env, rid).values()} == {"merged"}
    assert [c["task_id"] for c in env.hands.calls] == [1, 2]


def test_abort_of_paused_run_is_final(orch_env, monkeypatch):
    env = orch_env
    _on_first_merge(env, monkeypatch, env.orch.pause)
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 0): MUL, (2, 0): SUB})
    assert status == "paused"
    env.orch.abort(rid)
    assert env.orch.wait(rid) == "aborted"
    assert len(_events(env, rid, "run.aborted")) == 1
    with pytest.raises(ValueError):
        env.orch.resume(rid)


ABORT_REQUESTED = "abort requested — stopping the current step"
PAUSE_REQUESTED = "pause requested — stopping after the current step"
SLOW_TEST = {"tests/test_slow.py": "import time\n\n\ndef test_slow():\n    time.sleep(60)\n"}


def _entered(env, rid):
    return [e["payload"]["station"] for e in _events(env, rid, "station.enter")]


def _decisions(env, rid):
    return [e["summary"] for e in _events(env, rid, "decision")]


def _start_blocked(env, key=(1, 0)):
    """A run whose coding agent is busy (blocked) on its first step."""
    env.hands.block_on = {key}
    rid = env.create(_plan(_task(1)))
    env.orch.start(rid)
    assert env.hands.entered.wait(TIMEOUT)
    return rid


def test_abort_kills_the_running_hands_and_stops_at_once(orch_env):
    env = orch_env
    rid = _start_blocked(env)
    t0 = time.monotonic()
    assert env.orch.abort(rid) is True
    assert env.orch.abort(rid) is False  # already pending: the same request, not a new one
    assert env.orch.stop_pending(rid) == "abort"
    assert env.orch.wait(rid, timeout_s=5) == "aborted"
    assert time.monotonic() - t0 < 5
    assert env.hands.cancelled == [(1, 0)]
    assert "gate" not in _entered(env, rid)  # nothing runs after the kill
    assert not env.db.query("SELECT 1 FROM stations WHERE run_id=? AND name IN "
                            "('gate', 'reviewer', 'merge')", (rid,))
    assert _decisions(env, rid).count(ABORT_REQUESTED) == 1
    assert _tasks(env, rid)[1]["attempts"] == 0  # an abort is no failed attempt
    assert len(_events(env, rid, "run.aborted")) == 1
    assert env.orch.stop_pending(rid) is None
    assert env.orch.abort(rid) is False  # a finished run: nothing to do


def test_pause_lets_the_running_hands_finish_then_stops(orch_env):
    env = orch_env
    env.hands.script[(1, 0)] = MUL
    rid = _start_blocked(env)
    assert env.orch.pause(rid) is True
    assert env.orch.pause(rid) is False
    assert env.orch.stop_pending(rid) == "pause"
    time.sleep(0.5)  # a pause never interrupts the step: the hands keep working
    cancel = env.hands.calls[0]["cancel"]
    assert cancel is not None and not cancel.is_set() and not env.hands.cancelled
    assert env.orch._threads[rid].is_alive()
    env.hands.release.set()
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "paused"
    assert not env.hands.cancelled and "gate" not in _entered(env, rid)
    assert _decisions(env, rid).count(PAUSE_REQUESTED) == 1
    assert env.orch.stop_pending(rid) is None
    # a resumed run gets a fresh cancel event: an old one, even set, cannot reach it
    cancel.set()
    env.hands.block_on.clear()
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    fresh = env.hands.calls[-1]["cancel"]
    assert fresh is not None and fresh is not cancel and not fresh.is_set()
    assert _tasks(env, rid)[1]["status"] == "merged"


def test_a_pending_pause_upgrades_to_abort_never_back(orch_env):
    env = orch_env
    rid = _start_blocked(env)
    assert env.orch.pause(rid) is True
    assert env.orch.abort(rid) is True  # an upgrade is a new request
    assert env.orch.pause(rid) is False  # an abort is never downgraded
    assert env.orch.stop_pending(rid) == "abort"
    assert env.orch.wait(rid, timeout_s=5) == "aborted"
    assert env.hands.cancelled == [(1, 0)]
    assert _decisions(env, rid).count(PAUSE_REQUESTED) == 1
    assert _decisions(env, rid).count(ABORT_REQUESTED) == 1


@pytest.mark.parametrize("action,stopped", [("abort", "aborted"), ("pause", "paused")])
def test_a_pending_stop_skips_the_retry_wait(orch_env, monkeypatch, action, stopped):
    """The stop lands before the run ever idled, then a step fails: the 60 s automatic-retry
    wait must not run."""
    env = orch_env
    env.orch.auto_retry_wait_s = 60

    def standards(ctx, docs):
        getattr(env.orch, action)(ctx.run_id)
        raise RuntimeError("standards failed")

    monkeypatch.setattr(orch_mod, "run_standards", standards)
    rid = env.create(_plan(_task(1)))
    env.orch.start(rid)
    t0 = time.monotonic()
    assert env.orch.wait(rid, timeout_s=10) == stopped
    assert time.monotonic() - t0 < 10


def test_abort_kills_a_running_gate_command(orch_env, monkeypatch):
    env = orch_env
    fired = []

    def abort_soon(run_id):
        def go():
            fired.append(time.monotonic())
            env.orch.abort(run_id)
        threading.Timer(1.5, go).start()

    _on_event(env, monkeypatch, lambda t, p: t == "station.enter" and p.get("station") == "gate",
              abort_soon)
    env.hands.script[(1, 0)] = {**MUL, **SLOW_TEST}  # the gate's test run would take a minute
    rid = env.create(_plan(_task(1)))
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "aborted"
    assert fired and time.monotonic() - fired[0] < 5
    killed = env.db.query("SELECT output_tail FROM tool_commands WHERE run_id=? AND agent='gate' "
                          "AND exit_code=130", (rid,))
    assert killed and all(r["output_tail"].endswith("[aborted by request]") for r in killed)
    assert "reviewer" not in _entered(env, rid) and "merge" not in _entered(env, rid)


def test_budget_exhausted_disables_escalation(orch_env):
    env = orch_env
    env.cfg.factory.limits.run_token_budget = 100
    plan = _plan(_task(1))
    rid = env.create(plan)
    env.db.insert("llm_calls", run_id=rid, agent="scout", ts_start=now_iso(),
                  prompt_tokens=90, completion_tokens=30)
    env.hands.script[(1, 3)] = MUL
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    assert _tasks(env, rid)[1]["status"] == "merged"
    assert not _events(env, rid, "escalation")
    summaries = [d["summary"] for d in _events(env, rid, "decision")]
    assert summaries.count("budget 80% used") == 1
    assert summaries.count("budget exhausted") == 1
    assert [c["model_key"] for c in env.hands.calls] == [env.ladder[0]] * 4
    assert env.orch.budget_exhausted[rid] is True


def test_budget_80_percent_warns_once_without_exhausting(orch_env):
    env = orch_env
    env.cfg.factory.limits.run_token_budget = 100
    plan = _plan(_task(1))
    rid = env.create(plan)
    env.db.insert("llm_calls", run_id=rid, agent="scout", ts_start=now_iso(),
                  prompt_tokens=80, completion_tokens=5)
    env.hands.script[(1, 3)] = MUL
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    summaries = [d["summary"] for d in _events(env, rid, "decision")]
    assert summaries.count("budget 80% used") == 1 and "budget exhausted" not in summaries
    assert len(_events(env, rid, "escalation")) == 1


def test_merge_conflict_counts_as_failed_attempt(orch_env, monkeypatch):
    env = orch_env
    real_merge = orch_mod.run_merge
    calls = []

    def flaky_merge(ctx, task, target_branch, *rest):
        calls.append(task.id)
        if len(calls) == 1:
            ctx.git.checkout(target_branch)
            raise GitError("git merge --no-ff autominds/task-1", "CONFLICT (content)")
        return real_merge(ctx, task, target_branch, *rest)

    monkeypatch.setattr(orch_mod, "run_merge", flaky_merge)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL, (1, 1): MUL},
                          reviews=[APPROVE, APPROVE])
    assert status == "done"
    t = _tasks(env, rid)[1]
    assert t["status"] == "merged" and t["attempts"] == 1
    assert env.hands.calls[1]["brief"].failure.startswith("merge conflict: ")
    merges = env.db.query("SELECT status FROM stations WHERE run_id=? AND name='merge' ORDER BY id",
                          (rid,))
    assert [m["status"] for m in merges] == ["failed", "done"]


def test_empty_remote_repo(orch_env):
    env = orch_env
    empty = env.tmp / "empty.git"
    subprocess.run(["git", "init", "-q", "--bare", str(empty)], check=True)
    scaffold = {"pytest.ini": "[pytest]\npythonpath = .\n", "calc/__init__.py": "",
                "calc/ops.py": "def add(a, b):\n    return a + b\n", "tests/__init__.py": "",
                "tests/test_ops.py": "from calc.ops import add\n\n\ndef test_add():\n"
                                     "    assert add(1, 2) == 3\n"}
    plan = _plan(_task(1, kind="scaffold", files=[], new_files=list(scaffold)))
    rid, status = env.run(plan, {(1, 0): scaffold}, repo_url=empty)
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    assert _tasks(env, rid)[1]["status"] == "merged"
    detail = env.db.one("SELECT detail FROM stations WHERE run_id=? AND name='scout'", (rid,))
    assert json.loads(detail["detail"]) == {"greenfield": True}
    subjects = _git("--git-dir", str(empty), "log", "--format=%s", "main").splitlines()
    assert subjects[0].startswith("docs(factory): FACTORY.md and factory-logs")  # the hand-in
    assert next(s for s in subjects if not s.startswith("docs(factory)")) == "merge: task-1 task 1"
    files = _git("--git-dir", str(empty), "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "FACTORY.md" in files and "factory-logs/README.md" in files
    assert "chore: initial empty commit" in subjects


def test_create_run_copies_standards_docs_and_guards_state(orch_env):
    env = orch_env
    doc = env.tmp / "api.md"
    doc.write_text("# API\n- use snake_case\n")
    rid = env.orch.create_run("p", str(env.remote), standards_docs=[doc])
    run_dir = env.cfg.factory.runs_dir / rid
    assert (run_dir / "inputs" / "api.md").read_text() == doc.read_text()
    row = env.db.one("SELECT * FROM runs WHERE id=?", (rid,))
    assert row["status"] == "created" and row["target_branch"] == "main"
    assert row["workdir"] == str((run_dir / "repo").resolve())
    assert _events(env, rid, "run.created")
    with pytest.raises(ValueError):
        env.orch.resume(rid)
    with pytest.raises(ValueError):
        env.orch.start("r-unknown")


def test_hands_exception_is_a_failed_attempt(orch_env):
    env = orch_env
    env.hands.raise_on.add((1, 0))
    rid, status = env.run(_plan(_task(1)), {(1, 1): MUL})
    assert status == "done"
    t = _tasks(env, rid)[1]
    assert t["status"] == "merged" and t["attempts"] == 1
    errors = [e for e in _events(env, rid, "error") if e["actor"] == "orchestrator"]
    assert len(errors) == 1
    assert errors[0]["payload"]["error"] == "RuntimeError: hands error: task 1 attempt 0"
    assert "Traceback" in errors[0]["payload"]["traceback"]
    assert len(errors[0]["payload"]["traceback"]) <= 2000
    assert env.hands.calls[1]["brief"].failure == "RuntimeError: hands error: task 1 attempt 0"


def test_hands_always_raising_blocks_task_and_skips_dependents(orch_env):
    env = orch_env
    env.hands.raise_on.update((1, a) for a in range(5))
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), {})
    assert status == "done"
    tasks = _tasks(env, rid)
    assert tasks[1]["status"] == "blocked" and tasks[1]["attempts"] == 5
    assert tasks[1]["blocked_reason"] == "RuntimeError: hands error: task 1 attempt 4"
    assert tasks[2]["status"] == "skipped" and tasks[2]["blocked_reason"] == "dependency 1 blocked"
    assert len([e for e in _events(env, rid, "error") if e["actor"] == "orchestrator"]) == 5


def test_stale_index_lock_is_cleaned_and_next_attempt_proceeds(orch_env):
    env = orch_env
    # attempt 0 leaves a stale index.lock behind, so the gate's `git add -A` fails
    rid, status = env.run(_plan(_task(1)), {(1, 0): {**MUL, ".git/index.lock": ""}, (1, 1): MUL})
    assert status == "done"
    t = _tasks(env, rid)[1]
    assert t["status"] == "merged" and t["attempts"] == 1
    assert env.hands.calls[1]["brief"].failure.startswith("GitError: ")
    assert any(d["summary"] == "removed stale .git/index.lock" for d in _events(env, rid, "decision"))
    assert not (env.cfg.factory.runs_dir / rid / "repo" / ".git" / "index.lock").exists()
    gates = env.db.query("SELECT status FROM stations WHERE run_id=? AND name='gate' ORDER BY id",
                         (rid,))
    assert [g["status"] for g in gates] == ["failed", "done"]


def test_workspace_recovery_failure_blocks_task_and_run_continues(orch_env, monkeypatch):
    env = orch_env
    env.hands.raise_on.add((1, 0))
    real = env.orch._recover_workspace
    calls = []

    def broken_once(ctx):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk unhappy")
        return real(ctx)

    monkeypatch.setattr(env.orch, "_recover_workspace", broken_once)
    rid, status = env.run(_plan(_task(1), _task(2)), {(1, 1): MUL, (2, 0): SUB})
    assert status == "done"
    blocked = [e for e in _events(env, rid, "task.status")
               if e["task_id"] == 1 and e["payload"]["status"] == "blocked"]
    assert len(blocked) == 1 and blocked[0]["payload"]["attempts"] == 1
    tasks = _tasks(env, rid)
    assert tasks[2]["status"] == "merged"
    assert tasks[1]["status"] == "merged" and tasks[1]["attempts"] == 1  # merged on its retry
    assert [(c["task_id"], c["attempt"]) for c in env.hands.calls] == [(1, 0), (2, 0), (1, 1)]
    assert env.hands.calls[2]["model_key"] == env.ladder[1]


def test_pause_after_gate_failure_keeps_failure_context(orch_env, monkeypatch):
    env = orch_env
    _on_event(env, monkeypatch, lambda t, p: t == "gate.result" and not p["passed"],
              env.orch.pause)
    rid, status = env.run(_plan(_task(1)), {(1, 0): {**BROKEN_ADD, **MUL},
                                           (1, 1): {**GOOD_ADD, **MUL}})
    assert status == "paused"
    assert _tasks(env, rid)[1]["status"] == "gating" and _tasks(env, rid)[1]["attempts"] == 1
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    assert _tasks(env, rid)[1]["status"] == "merged"
    failure = env.hands.calls[1]["brief"].failure
    assert failure.startswith("new test failures: 2")
    assert "Failing tests:\ntests.test_calc::test_add_ints" in failure
    assert "Test output (tail):" in failure
    state = json.loads((env.cfg.factory.runs_dir / rid / "artifacts" / "task_1_state.json")
                       .read_text())
    assert state["failure"].startswith("new test failures: 2") and state["review_items"] == []


def test_resume_between_first_pass_and_retry_keeps_full_failure(orch_env, monkeypatch):
    env = orch_env
    _on_event(env, monkeypatch, lambda t, p: t == "task.status" and p["status"] == "blocked",
              env.orch.pause)
    script = {(1, 3): {**BROKEN_ADD, **MUL}, (1, 4): MUL, (2, 0): SUB}
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), script)
    assert status == "paused"
    assert _tasks(env, rid)[1]["status"] == "blocked"
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    assert {t["status"] for t in _tasks(env, rid).values()} == {"merged"}
    retry = env.hands.calls[4]
    assert (retry["task_id"], retry["attempt"], retry["model_key"]) == (1, 4, env.ladder[1])
    assert retry["brief"].failure.startswith("new test failures: 2")
    assert "Failing tests:\ntests.test_calc::test_add_ints" in retry["brief"].failure
    assert retry["brief"].failure.endswith("## Repo context\nrepo context")


def test_recover_stale_runs(orch_env, monkeypatch):
    env = orch_env
    stale = env.orch.create_run("extend calc", str(env.remote))
    env.db.update("runs", {"id": stale}, status="running")
    seen = []
    _on_first_merge(env, monkeypatch, lambda rid: seen.append(env.orch.recover_stale()))
    _, status = env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "done"
    assert seen == [[stale]]  # the live run was left alone
    row = env.db.one("SELECT status, error FROM runs WHERE id=?", (stale,))
    assert row["status"] == "failed" and row["error"] == "process restarted while running"
    assert _events(env, stale, "run.failed")[0]["payload"]["error"] == "process restarted while running"
    assert env.orch.recover_stale() == []
    plan = _plan(_task(1))
    env.llm.script.update({"scout": ["repo context"], "analyst": [_spec(plan)], "planner": [plan],
                           "reviewer": [APPROVE]})
    env.hands.script[(1, 0)] = SUB  # the shared remote already has the first run's mul
    env.orch.resume(stale)
    assert env.orch.wait(stale, timeout_s=TIMEOUT) == "done"
    assert _tasks(env, stale)[1]["status"] == "merged"


def _coverage_env(env, qa):
    from autominds.stations.qa import QAMapping, QARow
    task = _task(1)
    task.acceptance = ["AC-1", "AC-2"]
    plan = _plan(task)
    spec = Spec(summary="s", contract=[], acceptance=[
        AcceptanceCriterion(id="AC-1", text="one"), AcceptanceCriterion(id="AC-2", text="two")])
    env.llm.script["qa"] = [QAMapping(rows=[QARow(ac=a, covered_by=c) for a, c in m]) for m in qa]
    env.llm.script["reporter"] = ["done"]
    return plan, spec


def test_orchestrator_adds_coverage_task_once(orch_env):
    env = orch_env
    plan, spec = _coverage_env(env, [[("AC-1", ["tests/test_ops.py::test_add"])],
                                     [("AC-1", ["tests/test_ops.py::test_add"])]])
    ops_test = {"tests/test_ops.py": "from calc.ops import add\n\n\ndef test_add():\n"
                                     "    assert add(1, 2) == 3\n"}
    cover = {"tests/test_cover.py": "def test_two():\n    assert 1 + 1 == 2\n"}
    rid, status = env.run(plan, {(1, 0): ops_test, (2, 0): cover}, spec=spec,
                          reviews=[APPROVE, APPROVE])
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    tasks = _tasks(env, rid)
    assert tasks[2]["blocked_reason"] is None, tasks[2]["blocked_reason"]
    assert sorted(tasks) == [1, 2] and tasks[2]["kind"] == "test" and tasks[2]["status"] == "merged"
    assert "AC-2" in tasks[2]["title"]
    assert [e["summary"] for e in _events(env, rid, "decision")].count("coverage task added") == 1
    names = [r["name"] for r in env.db.query("SELECT name FROM stations WHERE run_id=? AND "
                                              "task_id IS NULL ORDER BY id", (rid,))]
    assert names[-4:] == ["final_qa", "final_qa_recheck", "deploy", "report"]
    assert (env.cfg.factory.runs_dir / rid / "artifacts" / "REPORT.md").exists()
    assert json.loads((env.cfg.factory.runs_dir / rid / "artifacts" / "plan.json").read_text())["version"] == 2
    assert len(env.hands.calls) == 2  # no second coverage task although AC-2 stayed uncovered


def test_coverage_task_still_lists_the_tests_while_the_run_aborts(orch_env, monkeypatch):
    """`git ls-files` is the factory's own read-only query: an abort never turns it into data."""
    env = orch_env
    plan, spec = _coverage_env(env, [[("AC-1", ["tests/test_ops.py::test_add"])]])
    ops_test = {"tests/test_ops.py": "from calc.ops import add\n\n\ndef test_add():\n"
                                     "    assert add(1, 2) == 3\n"}
    real = Orchestrator._reconcile_coverage

    def reconcile(self, ctx, st):  # the abort lands after final QA's own check
        self.abort(ctx.run_id)
        return real(self, ctx, st)

    monkeypatch.setattr(Orchestrator, "_reconcile_coverage", reconcile)
    rid, status = env.run(plan, {(1, 0): ops_test}, spec=spec, reviews=[APPROVE])
    assert status == "aborted"
    listed = env.db.query("SELECT exit_code FROM tool_commands WHERE run_id=? AND "
                          "agent='orchestrator' AND cmd='git ls-files'", (rid,))
    assert [r["exit_code"] for r in listed] == [0]
    coverage = PlanTask.model_validate_json(_tasks(env, rid)[2]["spec_json"])
    assert "tests/test_ops.py" in coverage.files


def test_abort_in_final_qa_adds_no_coverage_task(orch_env, monkeypatch):
    env = orch_env
    plan, spec = _coverage_env(env, [[("AC-1", ["tests/test_ops.py::test_add"])]])
    ops_test = {"tests/test_ops.py": "from calc.ops import add\n\n\ndef test_add():\n"
                                     "    assert add(1, 2) == 3\n"}
    _on_event(env, monkeypatch,
              lambda t, p: t == "station.enter" and p.get("station") == "final_qa", env.orch.abort)
    rid, status = env.run(plan, {(1, 0): ops_test}, spec=spec, reviews=[APPROVE])
    assert status == "aborted"
    assert "coverage task added" not in _decisions(env, rid)
    assert sorted(_tasks(env, rid)) == [1] and len(env.hands.calls) == 1
    assert env.db.query("SELECT 1 FROM tool_commands WHERE run_id=? AND agent='qa' AND "
                        "exit_code=130", (rid,))  # its test run was killed


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_coverage_task_resume_never_adds_a_second(orch_env):
    env = orch_env
    mapping = [("AC-1", ["tests/test_ops.py::test_add"])]
    plan, spec = _coverage_env(env, [mapping, mapping])
    env.hands.crash_on.add((2, 0))
    ops_test = {"tests/test_ops.py": "from calc.ops import add\n\n\ndef test_add():\n"
                                     "    assert add(1, 2) == 3\n"}
    cover = {"tests/test_cover.py": "def test_two():\n    assert 1 + 1 == 2\n"}
    rid, status = env.run(plan, {(1, 0): ops_test, (2, 0): cover}, spec=spec,
                          reviews=[APPROVE, APPROVE])
    assert status == "failed" and sorted(_tasks(env, rid)) == [1, 2]
    env.hands.crash_on.clear()
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    tasks = _tasks(env, rid)
    assert sorted(tasks) == [1, 2] and tasks[2]["status"] == "merged"
    assert [e["summary"] for e in _events(env, rid, "decision")].count("coverage task added") == 1
    done = [r["name"] for r in env.db.query(
        "SELECT name FROM stations WHERE run_id=? AND task_id IS NULL AND status='done'", (rid,))]
    assert done.count("final_qa") == 1 and done.count("final_qa_recheck") == 1


def test_deploy_runs_from_the_target_branch(orch_env, monkeypatch):
    env = orch_env
    seen = {}
    original = Orchestrator._coverage

    def leave_on_task_branch(self, ctx, st, acceptance):
        original(self, ctx, st, acceptance)
        ctx.git.checkout_new("autominds/stray", st.target)
        (ctx.workdir / "calc" / "stray.py").write_text("x = 1\n")
        ctx.git.commit_all("stray")

    def fake_deploy(ctx, commands):
        seen["branch"] = ctx.git.current_branch()
        seen["stray"] = (ctx.workdir / "calc" / "stray.py").exists()

    monkeypatch.setattr(Orchestrator, "_coverage", leave_on_task_branch)
    monkeypatch.setattr(orch_mod, "run_deploy", fake_deploy)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "done"
    assert seen == {"branch": "main", "stray": False}


def _crash_at_coverage_row(env, monkeypatch):
    original = orch_mod._task_row

    def crashing(ctx, task):
        if task.title.startswith("Coverage"):
            monkeypatch.setattr(orch_mod, "_task_row", original)
            raise SimulatedCrash("crash between plan write and tasks row")
        original(ctx, task)

    monkeypatch.setattr(orch_mod, "_task_row", crashing)


def _half_written(orch_env, monkeypatch):
    env = orch_env
    mapping = [("AC-1", ["tests/test_ops.py::test_add"])]
    plan, spec = _coverage_env(env, [mapping, mapping])
    _crash_at_coverage_row(env, monkeypatch)
    ops_test = {"tests/test_ops.py": "from calc.ops import add\n\n\ndef test_add():\n"
                                     "    assert add(1, 2) == 3\n"}
    cover = {"tests/test_cover.py": "def test_two():\n    assert 1 + 1 == 2\n"}
    rid, status = env.run(plan, {(1, 0): ops_test, (2, 0): cover}, spec=spec,
                          reviews=[APPROVE, APPROVE])
    assert status == "failed" and sorted(_tasks(env, rid)) == [1]  # plan written, row missing
    return rid


def _finish_once(env, rid):
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    assert _tasks(env, rid)[2]["status"] == "merged"
    assert [c["task_id"] for c in env.hands.calls].count(2) == 1
    assert [e["summary"] for e in _events(env, rid, "decision")].count("coverage task added") == 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_coverage_resume_row_missing_from_tasks(orch_env, monkeypatch):
    rid = _half_written(orch_env, monkeypatch)
    _finish_once(orch_env, rid)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_coverage_resume_task_missing_from_plan(orch_env, monkeypatch):
    env = orch_env
    rid = _half_written(env, monkeypatch)
    art = env.cfg.factory.runs_dir / rid / "artifacts"
    plan = json.loads((art / "plan.json").read_text())
    extra = plan["tasks"].pop()
    plan["version"] -= 1
    (art / "plan.json").write_text(json.dumps(plan))
    env.db.insert("tasks", run_id=rid, id=extra["id"], title=extra["title"], kind=extra["kind"],
                  goal=extra["goal"], spec_json=json.dumps(extra), status="pending")
    _finish_once(env, rid)
    assert [t["id"] for t in json.loads((art / "plan.json").read_text())["tasks"]] == [1, 2]


GO_SCAFFOLD = {
    "go.mod": "module example.com/calc\n\ngo 1.21\n",
    "calc.go": "package calc\n\nfunc Add(a, b int) int { return a + b }\n",
    "calc_test.go": ('package calc\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n'
                     '\tif Add(1, 2) != 3 {\n\t\tt.Fatal("bad")\n\t}\n}\n'),
    "README.md": "# calc\n\nTest: `go test ./...`\n",
}


@pytest.mark.skipif(shutil.which("go") is None, reason="needs the go toolchain (offline)")
def test_greenfield_redetects_commands_after_scaffold(orch_env, monkeypatch):
    """A1-C2: the empty clone has no test command; the real detection re-runs once the scaffold
    exists, so the scaffold task gates, merges and later stations use the new commands."""
    from autominds.workspace.detect import detect_commands
    monkeypatch.setattr(scout, "detect_commands", detect_commands)  # undo the fixture's stub
    env = orch_env
    empty = env.tmp / "empty.git"
    subprocess.run(["git", "init", "-q", "--bare", str(empty)], check=True)
    plan = _plan(_task(1, kind="scaffold", files=[], new_files=list(GO_SCAFFOLD)))
    rid, status = env.run(plan, {(1, 0): GO_SCAFFOLD}, repo_url=empty)
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    assert _tasks(env, rid)[1]["status"] == "merged"
    art = env.cfg.factory.runs_dir / rid / "artifacts"
    commands = json.loads((art / "commands.json").read_text())
    assert commands["stack"] == "go" and commands["test"].startswith("go test")
    decisions = [e["summary"] for e in _events(env, rid, "decision")]
    assert any(s.startswith("commands re-detected") for s in decisions), decisions
    acceptance = json.loads((art / "acceptance.json").read_text())
    assert acceptance["full_suite"]["passed"] == 1  # final QA ran the re-detected test command


def test_unapproved_test_modification_is_never_merged(orch_env):
    """A2-I6: when review rounds run out, an unapproved test change fails the attempt instead of
    merging; the task ends blocked and the target never gets it."""
    env = orch_env
    env.cfg.factory.limits.max_review_rounds = 0
    env.cfg.factory.limits.max_fix_attempts = 1
    touched = (FIXTURES / "pyrepo" / "tests" / "test_calc.py").read_text() + "# loosened\n"
    edit = {**MUL, "tests/test_calc.py": touched}
    script = {(1, n): edit for n in range(3)}  # two attempts, then the end-of-run retry
    rid, status = env.run(_plan(_task(1)), script, reviews=[APPROVE] * 3)
    assert status == "done"
    task = _tasks(env, rid)[1]
    assert task["status"] == "blocked"
    assert task["blocked_reason"].startswith("unapproved test modifications")
    assert not any(s.startswith("merge: task-1") for s in _remote_subjects(env))
    assert not [e for e in _events(env, rid, "decision")
                if e["summary"] == "merged with open review items"]


def test_failure_outside_a_task_is_retried_automatically(orch_env):
    """A2-I4: a station blip (LLM output, clone, plan) is retried without a human resume."""
    env = orch_env
    env.orch.auto_retry_wait_s = 0
    plan = _plan(_task(1))
    rid = env.create(plan)
    spec = env.llm.script["analyst"][0]
    env.llm.script["analyst"] = [LLMOutputError("analyst: no valid Spec after retries"), spec]
    env.hands.script[(1, 0)] = MUL
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    retries = [e for e in _events(env, rid, "decision") if e["summary"].startswith("automatic retry")]
    assert [e["summary"] for e in retries] == ["automatic retry 1/3"]
    assert env.db.one("SELECT human_inputs FROM runs WHERE id=?", (rid,))["human_inputs"] == 0
    assert not _events(env, rid, "run.failed") and _tasks(env, rid)[1]["status"] == "merged"


# ---------------------------------------------------------------- promoted minors (P2)

def test_recover_db_keeps_done_station_rows_and_expires_open_questions(orch_env):
    """A2-T12b: only rows left `running` become failed; A1-M2: a crashed process's open
    question is expired so status posts stop claiming 'waiting for answer'."""
    env = orch_env
    rid = env.orch.create_run("p", str(env.remote))
    env.db.insert("tasks", run_id=rid, id=1, title="t", status="reviewing")
    gate = env.db.insert("stations", run_id=rid, name="gate", task_id=1, status="done")
    rev = env.db.insert("stations", run_id=rid, name="reviewer", task_id=1, status="running")
    env.db.insert("human_questions", run_id=rid, asked_by="analyst", question="which db?",
                  options_json="[]", default_answer="sqlite", status="open")
    env.orch._recover_db(env.orch._context(env.orch._run_row(rid)))
    st = {r["id"]: r["status"] for r in env.db.query("SELECT id, status FROM stations")}
    assert (st[gate], st[rev]) == ("done", "failed")
    assert env.db.one("SELECT status FROM human_questions")["status"] == "expired"
    assert [e for e in _events(env, rid, "decision") if "expired" in e["summary"]]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_resume_after_crash_between_merge_and_task_row(orch_env, monkeypatch):
    """A2-M4: the merge is on the target but the row still says reviewing: never redo it."""
    env = orch_env
    real_push, state = Git.push, {"crashed": False}

    def push(self, branch):
        if not state["crashed"]:
            state["crashed"] = True
            raise SimulatedCrash("crash right after the merge")
        return real_push(self, branch)

    monkeypatch.setattr(Git, "push", push)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "failed" and _tasks(env, rid)[1]["status"] == "reviewing"
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    assert _tasks(env, rid)[1]["status"] == "merged"
    assert [(c["task_id"], c["attempt"]) for c in env.hands.calls] == [(1, 0)]
    assert _remote_subjects(env).count("merge: task-1 task 1") == 1


def test_resume_reset_removes_a_stale_index_lock(orch_env):
    """A2-M2: a crash can leave .git/index.lock; the resume reset must not fail on it."""
    env = orch_env
    plan = _plan(_task(1))
    rid = env.create(plan)
    env.llm.script["analyst"] = [LLMOutputError("boom")] * 4
    env.orch.start(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "failed"
    (env.cfg.factory.runs_dir / rid / "repo" / ".git" / "index.lock").write_text("")
    env.llm.script["analyst"] = [_spec(plan)]
    env.hands.script[(1, 0)] = MUL
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    assert any(d["summary"] == "removed stale .git/index.lock" for d in _events(env, rid, "decision"))


def test_repo_map_is_rebuilt_after_each_merge(orch_env):
    """A2-M9: later briefs and replans see the code the earlier tasks merged."""
    env = orch_env
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done"
    brief2 = next(c["brief"] for c in env.hands.calls if c["task_id"] == 2)
    assert "calc/mul.py" in (brief2.repo_map_excerpt or "") or "calc/mul.py" in (
        env.cfg.factory.runs_dir / rid / "artifacts" / "repo_map.json").read_text()
    assert "calc/sub.py" in (env.cfg.factory.runs_dir / rid / "artifacts" / "repo_map.json").read_text()


def test_gate_rechecks_contract_items_of_merged_tasks(orch_env):
    """A2-M7: a later task that deletes an earlier task's contract item fails its gate."""
    env = orch_env
    t1 = _task(1, files=(), new_files=("calc/mul.py",)).model_copy(update={"contract_items": ["C-1"]})
    t2 = _task(2, deps=[1])
    plan = _plan(t1, t2)
    spec = _spec(plan).model_copy(update={"contract": [
        ContractItem(id="C-1", kind="symbol", value="mul", ac=["AC-1"])]})
    breaks = {"calc/mul.py": "def times(a, b):\n    return a * b\n",
              "tests/test_mul.py": "from calc.mul import times\n\n\ndef test_mul():\n"
                                   "    assert times(2, 3) == 6\n", **SUB}
    rid, status = env.run(plan, {(1, 0): MUL, (2, 0): breaks, (2, 1): {**MUL, **SUB}}, spec=spec)
    assert status == "done"
    gate2 = env.db.query("SELECT status FROM stations WHERE run_id=? AND name='gate' AND task_id=2 "
                         "ORDER BY id", (rid,))
    assert [g["status"] for g in gate2] == ["done", "done"]
    reasons = json.loads((env.cfg.factory.runs_dir / rid / "artifacts" / "gate_2.json").read_text())
    assert reasons["passed"] is True
    failed = [e for e in _events(env, rid, "gate.result") if e["task_id"] == 2]
    assert failed[0]["payload"]["passed"] is False
    assert any("C-1" in r and "merged" in r for r in failed[0]["payload"]["reasons"])
    assert _tasks(env, rid)[2]["status"] == "merged"


def test_final_qa_error_still_writes_the_report(orch_env, monkeypatch):
    """A2-M6: an exception in final QA is recorded and the report is still written."""
    env = orch_env

    def boom(*a, **kw):
        raise RuntimeError("qa exploded")

    monkeypatch.setattr(orch_mod, "run_final_qa", boom)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "done"
    names = [s["name"] for s in env.db.query(
        "SELECT name FROM stations WHERE run_id=? AND task_id IS NULL ORDER BY id", (rid,))]
    assert names[-2:] == ["deploy", "report"]
    assert any("final QA failed" in e["summary"] for e in _events(env, rid, "error"))


def test_mid_run_model_swap_logs_no_false_escalation(orch_env):
    """F11: a portal swap changes the developer ladder head; that is not an escalation."""
    env = orch_env
    swapped = []
    real_run = env.hands.run

    def run(brief, workdir, model_key, *a, **kw):
        if not swapped:
            swapped.append(True)
            env.cfg.models.roles["developer"] = list(reversed(env.ladder))
        return real_run(brief, workdir, model_key, *a, **kw)

    env.hands.run = run
    rid, status = env.run(_plan(_task(1)), {(1, 2): MUL})
    assert status == "done"
    assert [c["model_key"] for c in env.hands.calls] == [env.ladder[0]] + [env.ladder[-1]] * 2
    assert not [e for e in _events(env, rid, "escalation") if e["actor"] == "orchestrator"]


def test_threads_off_review_runs_no_unused_diff(orch_env):
    """With review threads off the review's only diff is the reviewer's own (wide context): the
    plain diff that feeds developer replies is not computed when nothing uses it."""
    env = orch_env
    for threads, change in ((False, MUL), (True, SUB)):  # on, no open thread to answer: same
        env.cfg.factory.review_threads = threads
        rid, status = env.run(_plan(_task(1)), {(1, 0): change})
        assert status == "done" and _tasks(env, rid)[1]["status"] == "merged"
        diffs = [r["cmd"].split(" diff", 1)[1] for r in env.db.query(
            "SELECT cmd FROM tool_commands WHERE run_id=? AND agent='git' AND cmd LIKE '% diff %' "
            "ORDER BY id", (rid,))]
        assert diffs and all(d.startswith(" -U") for d in diffs), (threads, diffs)
