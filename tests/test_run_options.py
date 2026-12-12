"""Per-run pipeline options: stop after spec/plan/review/merge, push/QA/deploy toggles."""
import json
import re
import subprocess
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from autominds import cli
from autominds import orchestrator as orch_mod
from autominds.app import create_app
from autominds.config import load_config
from autominds.db import now_iso
from autominds.metrics import compute_metrics
from autominds.runoptions import RunOptions
from autominds.stations.reporter import run_report
from autominds.workspace.git import Git
from tests.conftest import REPO_ROOT
from tests.orch_helpers import (  # noqa: F401
    KOLKATA,
    MUL,
    SUB,
    _events,
    _plan,
    _task,
    _tasks,
    orch_env,
)

LATER = ["developer", "gate", "reviewer", "merge", "final_qa", "deploy"]


def _git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout.strip()


def _top_stations(env, rid):
    return [(s["name"], s["status"]) for s in env.db.query(
        "SELECT name, status FROM stations WHERE run_id=? AND task_id IS NULL ORDER BY id", (rid,))]


def _decisions(env, rid):
    return [e["summary"] for e in _events(env, rid, "decision")]


def _count_pushes(monkeypatch):
    calls = []
    real = Git.push

    def push(self, branch):
        calls.append(branch)
        return real(self, branch)

    monkeypatch.setattr(Git, "push", push)
    return calls


def _no_pushes(env, rid, calls):
    assert calls == []
    assert _events(env, rid, "git.push") == [] and _events(env, rid, "git.push_failed") == []
    assert "final push" not in _decisions(env, rid)


def _workdir(env, rid):
    return env.cfg.factory.runs_dir / rid / "repo"


def _artifact(env, rid, name):
    return env.cfg.factory.runs_dir / rid / "artifacts" / name


def test_stop_after_spec_runs_only_spec_and_report(orch_env, monkeypatch):
    env = orch_env
    pushes = _count_pushes(monkeypatch)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL}, options=RunOptions(stop_after="spec"))
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    assert _top_stations(env, rid) == [
        ("scout", "done"), ("standards", "done"), ("analyst", "done"),
        *[(n, "skipped") for n in ["planner", *LATER]], ("report", "done")]
    assert _tasks(env, rid) == {} and env.hands.calls == []
    assert [c["agent"] for c in env.llm.calls if c["agent"] in ("planner", "qa")] == []
    decisions = _decisions(env, rid)
    for name in ["planner", *LATER]:
        assert decisions.count(f"skipped {name} (run option)") == 1
    assert _artifact(env, rid, "REPORT.md").exists()
    start = json.loads(_artifact(env, rid, "start.json").read_text())
    assert start == {"sha": _git("rev-parse", "main", cwd=_workdir(env, rid)), "branch": "main"}
    _no_pushes(env, rid, pushes)
    assert compute_metrics(env.db, rid).percent_complete == 100


def test_stop_after_plan(orch_env, monkeypatch):
    env = orch_env
    pushes = _count_pushes(monkeypatch)
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), {(1, 0): MUL, (2, 0): SUB},
                          options=RunOptions(stop_after="plan"))
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    assert _top_stations(env, rid) == [
        ("scout", "done"), ("standards", "done"), ("analyst", "done"), ("planner", "done"),
        *[(n, "skipped") for n in LATER], ("report", "done")]
    assert {t["status"] for t in _tasks(env, rid).values()} == {"pending"}
    assert env.hands.calls == [] and _artifact(env, rid, "plan.json").exists()
    _no_pushes(env, rid, pushes)
    assert compute_metrics(env.db, rid).percent_complete == 100


def test_stop_after_plan_defers_a_late_change_request(orch_env, monkeypatch):
    """A change request that arrives after the planner is deferred, never left pending."""
    env = orch_env
    real_json = env.llm.json

    def plan_then_change_request(agent, messages, schema, **kw):
        out = real_json(agent, messages, schema, **kw)
        if agent == "planner":  # arrives while the planner works: too late for this plan
            env.db.insert("change_requests", run_id=env.db.one("SELECT id FROM runs")["id"],
                          text="add pow", source="api", status="pending", received_at=now_iso())
        return out

    monkeypatch.setattr(env.llm, "json", plan_then_change_request)
    rid, status = env.run(_plan(_task(1)), {}, options=RunOptions(stop_after="plan"))
    assert status == "done"
    assert env.db.one("SELECT status FROM change_requests WHERE run_id=?", (rid,))["status"] == \
        "deferred"
    assert any(d.startswith("change request 1 deferred: the run stops after the plan")
               for d in _decisions(env, rid))


def test_review_mode_stacks_branches_and_leaves_target_untouched(orch_env, monkeypatch):
    env = orch_env
    pushes = _count_pushes(monkeypatch)
    gate_bases = []
    real_gate = orch_mod.run_gate

    def spy_gate(ctx, task, spec, commands, base_ref, *rest):
        gate_bases.append((task.id, base_ref))
        return real_gate(ctx, task, spec, commands, base_ref, *rest)

    monkeypatch.setattr(orch_mod, "run_gate", spy_gate)
    remote_before = _git("--git-dir", str(env.remote), "rev-parse", "main")
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), {(1, 0): MUL, (2, 0): SUB},
                          options=RunOptions(stop_after="review"))
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    tasks = _tasks(env, rid)
    assert {t["status"] for t in tasks.values()} == {"reviewed"}
    assert {t["merged_sha"] for t in tasks.values()} == {None}
    work = _workdir(env, rid)
    start = json.loads(_artifact(env, rid, "start.json").read_text())
    assert start["branch"] == "main"
    assert _git("rev-parse", "main", cwd=work) == start["sha"] == remote_before
    assert _git("--git-dir", str(env.remote), "rev-parse", "main") == remote_before
    t1, t2 = tasks[1], tasks[2]
    assert t1["head_sha"] == _git("rev-parse", "autominds/task-1", cwd=work)
    assert t2["head_sha"] == _git("rev-parse", "autominds/task-2", cwd=work)
    # task 2's branch was stacked on task 1's reviewed work
    subprocess.run(["git", "merge-base", "--is-ancestor", t1["head_sha"], t2["head_sha"]],
                   cwd=work, check=True)
    assert "calc/mul.py" in _git("ls-tree", "-r", "--name-only", "autominds/task-2", cwd=work)
    assert t1["base_sha"] == start["sha"] and t2["base_sha"] == t1["head_sha"]
    assert gate_bases == [(1, start["sha"]), (2, t1["head_sha"])]
    assert all(re.fullmatch(r"[0-9a-f]{40}", t[k]) for t in tasks.values() for k in ("base_sha", "head_sha"))
    _no_pushes(env, rid, pushes)
    assert {c["branch"] for c in env.db.query("SELECT branch FROM commits WHERE run_id=?",
                                              (rid,))} == {"autominds/task-1", "autominds/task-2"}
    assert env.db.query("SELECT 1 FROM stations WHERE run_id=? AND name='merge' AND task_id IS "
                        "NOT NULL", (rid,)) == []
    assert _top_stations(env, rid) == [
        ("scout", "done"), ("standards", "done"), ("analyst", "done"), ("planner", "done"),
        ("merge", "skipped"), ("final_qa", "skipped"), ("deploy", "skipped"), ("report", "done")]
    assert [s["payload"]["status"] for s in _events(env, rid, "task.status")
            if s["task_id"] == 1][-1] == "reviewed"
    m = compute_metrics(env.db, rid)
    assert m.tasks_done == 2 and m.percent_complete == 100


def test_review_stack_top_comes_from_the_task_row_not_the_event(orch_env, monkeypatch):
    """A crash between the `reviewed` row and its task.status event: the row alone (status,
    head_sha and reviewed_at, written in one UPDATE) is the stack top the next task builds on."""
    env = orch_env
    real_emit = env.bus.emit

    def lose_reviewed_event(run_id, type_, actor, summary, task_id=None, **payload):
        if str(type_) == "task.status" and payload.get("status") == "reviewed" and task_id == 1:
            return 0  # the process died after the row write, before the event
        return real_emit(run_id, type_, actor, summary, task_id=task_id, **payload)

    monkeypatch.setattr(env.bus, "emit", lose_reviewed_event)
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), {(1, 0): MUL, (2, 0): SUB},
                          options=RunOptions(stop_after="review"))
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    assert not [e for e in _events(env, rid, "task.status")
                if e["task_id"] == 1 and e["payload"]["status"] == "reviewed"]
    t1, t2 = _tasks(env, rid)[1], _tasks(env, rid)[2]
    assert t1["status"] == "reviewed" and t1["head_sha"]
    assert t2["base_sha"] == t1["head_sha"]  # stacked on task 1, not on the target
    assert t1["reviewed_at"]
    assert "calc/mul.py" in _git("ls-tree", "-r", "--name-only", "autominds/task-2",
                                 cwd=_workdir(env, rid))


def test_merge_mode_skips_qa_and_deploy(orch_env):
    env = orch_env
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL}, options=RunOptions(stop_after="merge"))
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    t = _tasks(env, rid)[1]
    assert t["status"] == "merged" and t["head_sha"] == t["merged_sha"]
    assert re.fullmatch(r"[0-9a-f]{40}", t["base_sha"])
    arts = {e["payload"]["name"]: (e["payload"].get("station"), e["task_id"])
            for e in _events(env, rid, "artifact.written")}
    assert arts["start.json"] == ("scout", None) and arts["spec.json"][0] == "analyst"
    assert "merge: task-1 task 1" in _git("--git-dir", str(env.remote), "log", "--format=%s",
                                          "main")
    assert _top_stations(env, rid) == [
        ("scout", "done"), ("standards", "done"), ("analyst", "done"), ("planner", "done"),
        ("final_qa", "skipped"), ("deploy", "skipped"), ("report", "done")]
    assert not _artifact(env, rid, "acceptance.json").exists()
    assert not _artifact(env, rid, "deploy.json").exists()
    assert [c for c in env.llm.calls if c["agent"] == "qa"] == []
    assert [e["payload"] for e in _events(env, rid, "decision")
            if e["summary"] == "final push"] == [{"pushed": True}]


def test_full_with_push_false_never_pushes(orch_env, monkeypatch):
    """Without an approved push the run never pushes its target (delivery `local`)."""
    env = orch_env
    env.approve_pushes = False
    env.orch.now = lambda: datetime(2026, 12, 12, 13, 35, tzinfo=KOLKATA)  # checkpoint due
    pushes = _count_pushes(monkeypatch)
    remote_before = _git("--git-dir", str(env.remote), "rev-parse", "main")
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL}, options=RunOptions(push=False))
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    assert _tasks(env, rid)[1]["status"] == "merged"
    _no_pushes(env, rid, pushes)
    assert [c["payload"] for c in _events(env, rid, "checkpoint")] == [
        {"pushed": False, "reason": "push not approved"}]
    assert [e["payload"]["pushed"] for e in _events(env, rid, "git.merge")] == [False]
    assert _git("--git-dir", str(env.remote), "rev-parse", "main") == remote_before
    assert env.db.one("SELECT push_failing FROM runs WHERE id=?", (rid,))["push_failing"] == 0


@pytest.mark.parametrize("options,final_qa,deploy", [
    (RunOptions(final_qa=False, deploy=False), "skipped", "skipped"),
    (RunOptions(deploy=False), "done", "skipped"),
])
def test_full_with_deploy_false_and_qa_false(orch_env, options, final_qa, deploy):
    env = orch_env
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL}, options=options)
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    assert _tasks(env, rid)[1]["status"] == "merged"
    assert _top_stations(env, rid)[-3:] == [("final_qa", final_qa), ("deploy", deploy),
                                            ("report", "done")]
    assert not _artifact(env, rid, "deploy.json").exists()
    assert [e["payload"] for e in _events(env, rid, "decision")
            if e["summary"] == "final push"] == [{"pushed": True}]
    if final_qa == "skipped":  # no final QA: no coverage task either
        assert [c for c in env.llm.calls if c["agent"] == "qa"] == []
        assert "coverage task added" not in _decisions(env, rid)


def test_default_options_unchanged(orch_env):
    env = orch_env
    rid, status = env.run(_plan(_task(1), _task(2, deps=[1])), {(1, 0): MUL, (2, 0): SUB})
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    row = env.db.one("SELECT options_json FROM runs WHERE id=?", (rid,))
    assert RunOptions.from_json(row["options_json"]) == RunOptions()
    assert _top_stations(env, rid) == [
        ("scout", "done"), ("standards", "done"), ("analyst", "done"), ("planner", "done"),
        ("final_qa", "done"), ("deploy", "done"), ("report", "done")]
    assert not [d for d in _decisions(env, rid) if d.startswith("skipped ")]
    tasks = _tasks(env, rid)
    assert {t["status"] for t in tasks.values()} == {"merged"}
    assert all(t["head_sha"] == t["merged_sha"] for t in tasks.values())
    start = json.loads(_artifact(env, rid, "start.json").read_text())
    assert tasks[1]["base_sha"] == start["sha"]
    assert tasks[2]["base_sha"] == tasks[1]["merged_sha"]
    subjects = _git("--git-dir", str(env.remote), "log", "--format=%s", "main").splitlines()
    assert "merge: task-1 task 1" in subjects and "merge: task-2 task 2" in subjects


def test_report_mentions_options(ctx_factory):
    ctx = ctx_factory({"reporter": ["Shipped.", "Reviewed, not merged."]})
    text = run_report(ctx).read_text()  # a run row without options_json: the defaults
    assert ("Run options: run until everything | delivery keep local | final QA on "
            "| smoke run on") in text
    assert "Skipped by run options" not in text and "_skipped (run option)_" not in text
    ctx.db.update("runs", {"id": ctx.run_id},
                  options_json=RunOptions(stop_after="review").model_dump_json())
    for name in ("merge", "final_qa", "deploy"):
        ctx.db.insert("stations", run_id=ctx.run_id, name=name, status="skipped",
                      started_at=now_iso(), ended_at=now_iso(), detail="run option")
    text = run_report(ctx).read_text()
    assert ("Run options: run until review (no merge) | delivery keep local | final QA off "
            "| smoke run off") in text
    assert "Skipped by run options: merge, final_qa, deploy" in text
    assert text.count("_skipped (run option)_") == 2  # acceptance and deploy
    assert "| merge |  | skipped |" in text


def test_percent_complete_100_for_done_early_stop(db):
    def seed(rid, options, statuses):
        db.insert("runs", id=rid, created_at=now_iso(), status="running", current_station="report",
                  human_inputs=0, external_inputs=0, push_failing=0,
                  options_json=options.model_dump_json())
        for i, status in enumerate(statuses, 1):
            db.insert("tasks", run_id=rid, id=i, title=f"task {i}", status=status)

    seed("r-plan", RunOptions(stop_after="plan"), ("pending", "pending"))
    assert compute_metrics(db, "r-plan").percent_complete == 10
    db.update("runs", {"id": "r-plan"}, status="done")
    assert compute_metrics(db, "r-plan").percent_complete == 100
    seed("r-review", RunOptions(stop_after="review"), ("reviewed", "reviewed", "blocked"))
    m = compute_metrics(db, "r-review")
    assert m.tasks_done == 2 and round(m.percent_complete, 2) == round(10 + 85 * 2 / 3, 2)
    db.update("runs", {"id": "r-review"}, status="done")
    assert compute_metrics(db, "r-review").percent_complete < 100  # a blocked task is not done
    db.execute("UPDATE tasks SET status='reviewed' WHERE run_id='r-review' AND id=3")
    assert compute_metrics(db, "r-review").percent_complete == 100
    seed("r-full", RunOptions(), ("merged", "pending"))
    db.update("runs", {"id": "r-full"}, status="done")
    assert compute_metrics(db, "r-full").percent_complete < 100  # unchanged for a full run


def test_effective_push_and_skipped_stations():
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.push = True
    # the target is pushed only on a `push` delivery (and still only after an approval)
    assert RunOptions().effective_push(cfg) is False
    assert RunOptions(delivery="push").effective_push(cfg) is True
    assert RunOptions(push=True).effective_push(cfg) is True  # legacy push=true reads as push
    assert RunOptions(stop_after="merge", delivery="push").effective_push(cfg) is True
    for stop in ("spec", "plan", "review"):
        assert RunOptions(stop_after=stop, delivery="push").effective_push(cfg) is False
    # `push` is now the permission to push task branches for pull requests
    assert RunOptions().branch_push(cfg) is True
    assert RunOptions(push=False).branch_push(cfg) is False
    cfg.factory.push = False
    assert RunOptions().effective_push(cfg) is False
    assert RunOptions(push=True).effective_push(cfg) is True
    assert RunOptions().skipped_stations() == []
    assert RunOptions(final_qa=False).skipped_stations() == ["final_qa"]
    assert RunOptions(stop_after="merge", deploy=True).skipped_stations() == ["final_qa", "deploy"]
    assert RunOptions(stop_after="spec").skipped_stations() == ["planner", *LATER]
    assert RunOptions.from_json(None) == RunOptions()
    with pytest.raises(ValueError):
        RunOptions(stop_after="deploy")


# ---------------------------------------------------------------- API and CLI


class _NoStart:
    def __init__(self, real):
        self.real, self.human, self.started = real, real.human, []

    def create_run(self, *args, **kw):
        return self.real.create_run(*args, **kw)

    def start(self, run_id):
        self.started.append(run_id)


@pytest.fixture
def api(tmp_path):
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.data_dir, cfg.factory.runs_dir = tmp_path / "data", tmp_path / "runs"
    app = create_app(cfg, recover=False)
    app.state.orchestrator = _NoStart(app.state.orchestrator)
    with TestClient(app) as c:
        c.db = app.state.db
        yield c


def test_post_runs_accepts_options_and_detail_returns_them(api):
    base = {"problem": "# Build it", "empty": "true"}
    r = api.post("/api/runs", data={**base, "stop_after": "review", "push": "false",
                                    "final_qa": "false", "deploy": "false"})
    assert r.status_code == 200, r.text
    detail = api.get(f"/api/runs/{r.json()['run_id']}").json()
    assert detail["options"] == {"stop_after": "review", "push": False, "deploy": False,
                                 "final_qa": False, "github_review": False,
                                 "delivery": "local", "deploy_env": None}
    r = api.post("/api/runs", data=base)
    assert r.status_code == 200, r.text
    assert api.get(f"/api/runs/{r.json()['run_id']}").json()["options"] == {
        "stop_after": "full", "push": None, "deploy": True, "final_qa": True, "github_review": False,
        "delivery": "local", "deploy_env": None}
    assert api.post("/api/runs", data={**base, "stop_after": "deploy"}).status_code == 422


def test_run_detail_of_an_old_run_without_options_has_the_defaults(api):
    api.db.insert("runs", id="r-old", created_at=now_iso(), status="done", human_inputs=0,
                  external_inputs=0, push_failing=0)  # created before options_json existed
    assert api.db.one("SELECT options_json FROM runs WHERE id='r-old'")["options_json"] is None
    r = api.get("/api/runs/r-old")
    assert r.status_code == 200, r.text
    assert r.json()["options"] == {"stop_after": "full", "push": None, "deploy": True,
                                   "final_qa": True, "github_review": False,
                                   "delivery": "local", "deploy_env": None}


@pytest.fixture
def cli_run(tmp_path, monkeypatch):
    seen = {}

    class Orch:
        def create_run(self, *args, **kw):
            seen["args"], seen["kw"] = args, kw
            return "r-cli"

        def start(self, run_id):
            seen["started"] = run_id

    fake_app = SimpleNamespace(state=SimpleNamespace(orchestrator=Orch()))
    monkeypatch.setattr(cli, "_load", lambda port=None: SimpleNamespace())
    monkeypatch.setattr(cli, "_lock_or_exit", lambda cfg: None)
    monkeypatch.setattr(cli, "_start_server",
                        lambda cfg, lock: (fake_app, SimpleNamespace(should_exit=False)))
    monkeypatch.setattr(cli, "_follow", lambda app_, run_id: 0)
    problem = tmp_path / "p.md"
    problem.write_text("problem")
    return seen, ["run", "--empty", "--problem", str(problem)]


def test_cli_run_flags_set_the_options(cli_run):
    seen, argv = cli_run
    res = CliRunner().invoke(cli.app, [*argv, "--stop-after", "review", "--no-push", "--no-qa",
                                       "--no-deploy"])
    assert res.exit_code == 0, res.output
    assert seen["started"] == "r-cli"
    assert seen["kw"]["options"] == RunOptions(stop_after="review", push=False, final_qa=False,
                                               deploy=False)
    res = CliRunner().invoke(cli.app, argv)
    assert res.exit_code == 0, res.output
    assert seen["kw"]["options"] == RunOptions()


def test_cli_run_rejects_an_unknown_stop_after(cli_run):
    seen, argv = cli_run
    res = CliRunner().invoke(cli.app, [*argv, "--stop-after", "deploy"])
    assert res.exit_code == 2
    assert "--stop-after must be one of spec, plan, review, merge, full" in res.output
    assert seen == {}


@pytest.mark.parametrize("stop_after", ["review", "merge"])
def test_review_and_merge_runs_finish_after_the_report_with_the_shipped_wait(
        orch_env, stop_after):
    """The shipped `await_change_requests: true` plus the event-day clock must not hold an
    early-stop run open until the wind-down."""
    env = orch_env
    env.cfg.factory.await_change_requests = True
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL}, options=RunOptions(stop_after=stop_after))
    row = env.db.one("SELECT status, current_station FROM runs WHERE id=?", (rid,))
    assert status == "done" and row["status"] == "done"
    assert row["current_station"] != "awaiting_change_requests"
    assert ("report", "done") in _top_stations(env, rid)


def test_a_pending_change_request_in_a_review_run_is_deferred(orch_env, monkeypatch):
    env = orch_env
    env.cfg.factory.await_change_requests = True
    original = env.bus.emit

    def emit(run_id, type, actor, summary, task_id=None, **payload):
        eid = original(run_id, type, actor, summary, task_id=task_id, **payload)
        if summary == "enter report":  # after the task loop: too late for this run
            env.db.insert("change_requests", run_id=run_id, text="add pow", source="api",
                          status="pending", received_at=now_iso())
        return eid

    monkeypatch.setattr(env.bus, "emit", emit)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL}, options=RunOptions(stop_after="review"))
    assert status == "done"
    assert env.db.one("SELECT status FROM change_requests WHERE run_id=?", (rid,))["status"] == \
        "deferred"
    assert any(d.startswith("change request 1 deferred: the run stops after the review")
               for d in _decisions(env, rid))


def test_a_full_run_still_waits_for_change_requests_after_the_report(orch_env, monkeypatch):
    """Pins the default path: with the wait on and an active clock, a full run announces the
    wait after the report, and finishes only when the wind-down ends it."""
    env = orch_env
    env.cfg.factory.await_change_requests = True
    env.orch.cr_poll_s = 0.01
    clock = {"now": datetime(2026, 12, 12, 11, 0, tzinfo=env.orch.now().tzinfo)}
    env.orch.now = lambda: clock["now"]
    waits, original = [], env.bus.emit

    def emit(run_id, type, actor, summary, task_id=None, **payload):
        eid = original(run_id, type, actor, summary, task_id=task_id, **payload)
        if str(type) == "decision" and summary.startswith("awaiting change requests"):
            waits.append(eid)
            clock["now"] = clock["now"].replace(hour=15, minute=5)  # wind-down ends the wait
        return eid

    monkeypatch.setattr(env.bus, "emit", emit)
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "done" and len(waits) == 1
    assert ("report", "done") in _top_stations(env, rid)
