"""Deliveries: push and deploy requests that wait for a human approval; the smoke run."""
import json
import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from autominds.app import create_app
from autominds.config import EnvironmentCfg, load_config
from autominds.db import DB, now_iso
from autominds.delivery import DeliveryError, DeliveryService, push_approved
from autominds.events import EventBus
from autominds.runoptions import RunOptions
from autominds.stations import deployer
from autominds.stations.deployer import run_smoke, spec_cli_commands, spec_routes
from autominds.workspace.detect import Commands
from autominds.workspace.git import read_status, strip_credentials
from tests.conftest import FIXTURES, REPO_ROOT, make_git_repo

RID = "r-deliv"


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@local", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path):
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.data_dir, cfg.factory.runs_dir = tmp_path / "data", tmp_path / "runs"
    cfg.factory.data_dir.mkdir()
    db = DB(tmp_path / "d.db")
    db.migrate()
    bus = EventBus(db, cfg.factory.runs_dir)
    src = make_git_repo(FIXTURES / "webapp", tmp_path / "src")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "-q", "--bare", src, str(remote)], check=True)
    repo = cfg.factory.runs_dir / RID / "repo"
    subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True)
    (repo / "NEW.md").write_text("new\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feat: new")
    db.insert("runs", id=RID, created_at=now_iso(), status="done", repo_url=str(remote),
              target_branch="main", push_failing=0)
    (cfg.factory.runs_dir / RID / "artifacts").mkdir(parents=True)
    commands = Commands(stack="python", run=f"{sys.executable} server.py", port=8000)
    (cfg.factory.runs_dir / RID / "artifacts" / "commands.json").write_text(
        commands.model_dump_json())
    svc = DeliveryService(cfg, db, bus)
    yield type("Env", (), {"cfg": cfg, "db": db, "bus": bus, "svc": svc, "repo": repo,
                           "remote": remote})
    for row in db.query("SELECT id FROM deliveries WHERE status='succeeded' AND kind='deploy'"):
        try:
            svc.stop(RID, row["id"], "cleanup")
        except DeliveryError:
            pass
    db.close()


def _events(env, type_):
    return [r["summary"] for r in env.db.query("SELECT summary FROM events WHERE type=? ORDER BY id",
                                               (type_,))]


# ---------------------------------------------------------------- run options


def test_run_options_delivery_and_legacy_push():
    assert RunOptions().delivery == "local"
    assert RunOptions.from_json('{"stop_after": "full", "push": true}').delivery == "push"
    assert RunOptions.from_json('{"push": null}').delivery == "local"
    assert RunOptions(push=True, delivery="local").delivery == "local"
    assert RunOptions(delivery="deploy").environment == "local"
    assert RunOptions(delivery="deploy", deploy_env="staging").environment == "staging"
    cfg = load_config(REPO_ROOT / "config")
    assert RunOptions(delivery="push").effective_push(cfg) is True
    assert RunOptions(delivery="push", stop_after="review").effective_push(cfg) is False
    assert RunOptions(push=True).branch_push(cfg) is True
    assert "delivery push (awaits approval)" in RunOptions(delivery="push").summary(cfg)
    assert cfg.factory.push is False and "local" in cfg.factory.environments


def test_command_environment_needs_a_deploy_cmd():
    with pytest.raises(ValueError):
        EnvironmentCfg(kind="command")


# ---------------------------------------------------------------- git status


def test_strip_credentials():
    assert strip_credentials("https://user:ghp_x@github.com/o/r.git") == "https://github.com/o/r.git"
    assert strip_credentials("https://github.com/o/r.git") == "https://github.com/o/r.git"
    assert strip_credentials("git@github.com:o/r.git") == "git@github.com:o/r.git"
    assert strip_credentials(None) is None


def test_read_status_counts_ahead_and_lists_commits(env):
    st = read_status(env.repo, "main")
    assert (st.branch, st.ahead, st.behind, st.remote, st.dirty) == ("main", 1, 0, "origin", False)
    assert st.remote_url == str(env.remote) and st.commits[0].subject == "feat: new"
    base = _git(env.repo, "rev-parse", "HEAD~1")
    assert [c.subject for c in read_status(env.repo, "main", base).commits] == ["feat: new"]
    (env.repo / "NEW.md").write_text("changed\n")
    assert read_status(env.repo, "main").dirty is True


# ---------------------------------------------------------------- push


def test_push_waits_for_approval_then_pushes(env):
    row = env.svc.request(RID, "push", by="alice@example.com")
    assert row["status"] == "awaiting_approval" and row["detail"]["ahead"] == 1
    assert env.svc.request(RID, "push")["id"] == row["id"]  # no duplicate open request
    assert not push_approved(env.db, RID)
    remote_before = _git(env.remote, "rev-parse", "main")
    assert remote_before != _git(env.repo, "rev-parse", "main")  # nothing pushed yet
    env.svc.approve(RID, row["id"], "bob@example.com", wait=True)
    done = env.svc.get(RID, row["id"])
    assert done["status"] == "succeeded" and done["decided_by"] == "bob@example.com"
    assert done["result"]["sha"] == _git(env.repo, "rev-parse", "main") == _git(env.remote, "rev-parse", "main")
    assert push_approved(env.db, RID)
    assert read_status(env.repo, "main").ahead == 0
    assert _events(env, "delivery.requested") and _events(env, "delivery.approved")
    assert _events(env, "delivery.succeeded") and _events(env, "git.push")
    with pytest.raises(DeliveryError):  # decided once only
        env.svc.approve(RID, row["id"], "bob@example.com", wait=True)


def test_rejected_push_never_pushes(env):
    row = env.svc.request(RID, "push")
    before = _git(env.remote, "rev-parse", "main")
    assert env.svc.reject(RID, row["id"], None)["status"] == "rejected"
    assert env.svc.get(RID, row["id"])["decided_by"] == "local user"
    with pytest.raises(DeliveryError):
        env.svc.approve(RID, row["id"], "x", wait=True)
    assert _git(env.remote, "rev-parse", "main") == before and not push_approved(env.db, RID)


def test_failed_push_is_recorded_and_flags_the_run(env):
    _git(env.repo, "remote", "set-url", "origin", str(env.remote) + "-missing")
    row = env.svc.request(RID, "push")
    env.svc.approve(RID, row["id"], "bob", wait=True)
    done = env.svc.get(RID, row["id"])
    assert done["status"] == "failed" and done["result"]["error"]
    assert env.db.one("SELECT push_failing FROM runs WHERE id=?", (RID,))["push_failing"] == 1
    assert _events(env, "delivery.failed")


def test_request_after_run_once_per_report(env):
    since = now_iso()
    assert env.svc.request_after_run(RID, "deploy", None, since)["environment"] == "local"
    row = env.db.one("SELECT * FROM deliveries")
    env.svc.reject(RID, row["id"], "x")
    assert env.svc.request_after_run(RID, "deploy", None, since) is None  # e.g. a resume


# ---------------------------------------------------------------- deploy


def _fast(monkeypatch):
    monkeypatch.setattr(deployer, "POLL_S", 0.1)
    monkeypatch.setattr(deployer, "HEALTH_TIMEOUT_S", 15)


def test_local_deploy_runs_from_a_snapshot_and_stops(env, monkeypatch):
    _fast(monkeypatch)
    with pytest.raises(DeliveryError):
        env.svc.request(RID, "deploy", "nowhere")
    row = env.svc.request(RID, "deploy", "local")
    env.svc.approve(RID, row["id"], "carol", wait=True)
    done = env.svc.get(RID, row["id"])
    assert done["status"] == "succeeded", done["result"]
    res = done["result"]
    assert res["running"] and res["url"].startswith("http://127.0.0.1:") and res["pid"]
    assert res["workdir"].endswith(f"{RID}/deploy") and (env.repo.parent / "deploy" / "NEW.md").exists()
    assert res["sha"] == _git(env.repo, "rev-parse", "main")
    assert _git(env.remote, "rev-parse", "main") != res["sha"]  # a deployment never pushes
    stopped = env.svc.stop(RID, row["id"], "carol")
    assert stopped["status"] == "stopped" and stopped["result"]["running"] is False
    with pytest.raises(ProcessLookupError):
        os.kill(res["pid"], 0)
    with pytest.raises(DeliveryError):
        env.svc.stop(RID, row["id"], "carol")


def test_command_environment_runs_deploy_cmd_with_variables(env):
    out = env.repo.parent / "deployed.json"
    env.cfg.factory.environments["staging"] = EnvironmentCfg(
        kind="command", deploy_cmd=f"{sys.executable} -c \"import json,os; json.dump("
        f"{{k: v for k, v in os.environ.items() if k.startswith('AUTOMINDS_')}}, open('{out}', 'w'))\"")
    env.cfg.factory.environments["broken"] = EnvironmentCfg(kind="command", deploy_cmd="exit 7")
    row = env.svc.request(RID, "deploy", "staging")
    env.svc.approve(RID, row["id"], "dan", wait=True)
    assert env.svc.get(RID, row["id"])["status"] == "succeeded"
    seen = json.loads(out.read_text())
    assert seen["AUTOMINDS_RUN_ID"] == RID and seen["AUTOMINDS_ENV"] == "staging"
    assert seen["AUTOMINDS_REPO_DIR"].endswith("/deploy")
    bad = env.svc.request(RID, "deploy", "broken")
    env.svc.approve(RID, bad["id"], "dan", wait=True)
    failed = env.svc.get(RID, bad["id"])
    assert failed["status"] == "failed" and "exited 7" in failed["result"]["error"]


# ---------------------------------------------------------------- smoke run


SPEC = {"contract": [{"id": "C-1", "kind": "route", "value": "GET /version"},
                     {"id": "C-2", "kind": "route", "value": "POST /items"},
                     {"id": "C-3", "kind": "route", "value": "GET /items/{id}"}],
        "acceptance": [{"id": "AC-1", "text": "GET /health returns 200", "verify": "http"},
                       {"id": "AC-2", "text": "`calc add 1 2` prints 3", "verify": "cli"},
                       {"id": "AC-3", "text": "/gone", "verify": "http", "status": "removed"}]}


def test_spec_routes_and_cli_commands():
    assert spec_routes(SPEC) == ["/version", "/health"]
    assert spec_cli_commands(SPEC, "calc") == [["add", "1"]]
    assert spec_routes({}) == [] and spec_cli_commands({}, "x") == []


def test_smoke_run_probes_routes_then_stops(ctx_factory, monkeypatch):
    _fast(monkeypatch)
    ctx = ctx_factory(repo="webapp")
    ctx.write_artifact("spec.json", json.dumps({"contract": [], "acceptance": [
        {"id": "AC-1", "text": "GET /version answers", "verify": "http"}]}))
    res = run_smoke(ctx, Commands(stack="python", run=f"{sys.executable} server.py", port=8000))
    assert res.applicable and res.healthy and res.method == "run_cmd"
    assert [(c.kind, c.target, c.ok) for c in res.checks] == [("http", "/", True),
                                                               ("http", "/version", True)]
    detail = json.loads(res.station_detail())
    assert set(detail) == {"healthy", "method", "applicable", "url", "checks"}
    pid = json.loads(ctx.read_artifact("smoke_state.json"))["pid"]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)  # stopped: a smoke run is verification, not a deployment


def test_smoke_run_cli_and_library(ctx_factory):
    ctx = ctx_factory(repo="pyrepo")
    res = run_smoke(ctx, Commands(stack="python"))
    assert (res.applicable, res.healthy, res.method) == (False, False, "none")
    pkg = ctx.workdir / "calctool"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "__main__.py").write_text("import sys\nprint('usage: calctool add A B')\nsys.exit(0)\n")
    ctx.write_artifact("spec.json", json.dumps({"contract": [], "acceptance": [
        {"id": "AC-1", "text": "`calctool add 1 2` prints 3", "verify": "cli"}]}))
    res = run_smoke(ctx, Commands(stack="python"))
    assert res.applicable and res.healthy and res.method == "cli"
    assert [c.target for c in res.checks] == ["calctool --help", "calctool add 1 --help"]


# ---------------------------------------------------------------- API


@pytest.fixture
def api(env):
    app = create_app(env.cfg, recover=False)
    app.state.delivery = DeliveryService(env.cfg, app.state.db, app.state.bus)
    app.state.db.insert("runs", id=RID, created_at=now_iso(), status="done",
                        repo_url=str(env.remote), target_branch="main", push_failing=0)
    with TestClient(app) as c:
        c.app_ = app
        yield c


def test_api_approval_needs_confirm_and_records_the_user(api, env):
    assert api.get("/api/environments").json()[0]["name"] == "local"
    git = api.get(f"/api/runs/{RID}/git").json()
    assert git["ahead"] == 1 and git["branch"] == "main" and git["push_approved"] is False
    assert git["commits"][0]["subject"] == "feat: new"
    r = api.post(f"/api/runs/{RID}/deliveries", json={"kind": "push"})
    assert r.status_code == 200, r.text
    did = r.json()["id"]
    assert r.json()["status"] == "awaiting_approval"
    assert api.post(f"/api/runs/{RID}/deliveries/{did}/approve", json={}).status_code == 422
    assert api.post(f"/api/runs/{RID}/deliveries/{did}/approve",
                    json={"confirm": False}).status_code == 422
    assert api.get(f"/api/runs/{RID}/deliveries").json()[0]["status"] == "awaiting_approval"
    r = api.post(f"/api/runs/{RID}/deliveries/{did}/approve", json={"confirm": True})
    assert r.status_code == 200, r.text
    assert r.json()["decided_by"] == "local user"
    api.app_.state.delivery.wait(did, 60)
    assert api.get(f"/api/runs/{RID}/deliveries").json()[0]["status"] == "succeeded"
    git = api.get(f"/api/runs/{RID}/git").json()
    assert git["ahead"] == 0 and git["push_approved"] and git["last_push"]["by"] == "local user"
    assert api.post(f"/api/runs/{RID}/deliveries/{did}/reject").status_code == 409
    assert api.post(f"/api/runs/{RID}/deliveries/999/approve", json={"confirm": True}).status_code == 404
    assert api.post(f"/api/runs/{RID}/deliveries", json={"kind": "deploy",
                                                          "environment": "nope"}).status_code == 422


def test_api_create_run_takes_delivery_options(api):
    api.app_.state.orchestrator.start = lambda rid: None
    base = {"problem": "# Build it", "empty": "true"}
    r = api.post("/api/runs", data={**base, "delivery": "deploy", "deploy_env": "local"})
    assert r.status_code == 200, r.text
    opts = api.get(f"/api/runs/{r.json()['run_id']}").json()["options"]
    assert (opts["delivery"], opts["deploy_env"]) == ("deploy", "local")
    r = api.post("/api/runs", data={**base, "delivery": "deploy", "deploy_env": "mars"})
    assert r.status_code == 422 and "mars" in r.text
    assert api.post("/api/runs", data={**base, "delivery": "ship"}).status_code == 422
