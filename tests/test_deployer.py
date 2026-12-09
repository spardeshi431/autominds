import json
import shutil
import socket
import sys

from autominds.stations import deployer
from autominds.stations.deployer import run_deploy, stop_deploy
from autominds.workspace.detect import Commands


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _fast(monkeypatch):
    monkeypatch.setattr(deployer, "POLL_S", 0.1)
    monkeypatch.setattr(deployer, "HEALTH_TIMEOUT_S", 15)


def test_deploy_run_cmd_healthy(ctx_factory, monkeypatch):
    _fast(monkeypatch)
    ctx = ctx_factory(repo="webapp")
    port = _free_port()
    try:
        res = run_deploy(ctx, Commands(stack="python", run=f"{sys.executable} server.py", port=port))
        assert res.method == "run_cmd" and res.healthy and res.url == f"http://127.0.0.1:{port}"
        data = json.loads(ctx.read_artifact("deploy.json"))
        assert data["pid"] and data["healthy"]
        row = ctx.db.one("SELECT * FROM tool_commands WHERE run_id=? AND agent='deployer'", (ctx.run_id,))
        assert "server.py" in row["cmd"]
        assert (ctx.art_dir.parent / "deploy.log").exists()
    finally:
        stop_deploy(ctx)
    assert not _alive(data["pid"])


def _alive(pid):
    import os
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_deploy_unhealthy_is_not_an_exception(ctx_factory, monkeypatch):
    monkeypatch.setattr(deployer, "POLL_S", 0.05)
    monkeypatch.setattr(deployer, "HEALTH_TIMEOUT_S", 0.5)
    ctx = ctx_factory(repo="webapp")
    try:
        res = run_deploy(ctx, Commands(stack="python", run="exit 3", port=_free_port()))
        assert res.method == "run_cmd" and not res.healthy and res.detail
    finally:
        stop_deploy(ctx)


def test_deploy_without_port_checks_process_alive(ctx_factory, monkeypatch):
    monkeypatch.setattr(deployer, "ALIVE_WAIT_S", 0.3)
    ctx = ctx_factory(repo="webapp")
    try:
        res = run_deploy(ctx, Commands(stack="python", run="sleep 30"))
        assert res.healthy and res.url is None
    finally:
        stop_deploy(ctx)


def test_deploy_none_when_nothing_runnable(ctx_factory):
    ctx = ctx_factory(repo="pyrepo")
    res = run_deploy(ctx, Commands(stack="python"))
    assert (res.method, res.url, res.healthy) == ("none", None, False)
    assert json.loads(ctx.read_artifact("deploy.json"))["method"] == "none"
    stop_deploy(ctx)


def test_docker_absent_falls_through_to_run_cmd(ctx_factory, monkeypatch):
    _fast(monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    ctx = ctx_factory(repo="webapp")
    (ctx.workdir / "Dockerfile").write_text("FROM scratch\n")
    (ctx.workdir / "compose.yaml").write_text("services: {}\n")
    try:
        res = run_deploy(ctx, Commands(stack="python", run=f"{sys.executable} server.py",
                                       port=_free_port()))
        assert res.method == "run_cmd" and res.healthy and "docker" in res.detail
    finally:
        stop_deploy(ctx)


def test_docker_paths_use_audited_shell(ctx_factory, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(deployer, "HEALTH_TIMEOUT_S", 0.2)
    monkeypatch.setattr(deployer, "POLL_S", 0.05)
    ctx = ctx_factory(repo="webapp")
    seen = []
    from autominds.workspace.shell import CmdResult

    def fake_run(run_id, agent, cmd, cwd, **kw):
        seen.append((agent, cmd))
        return CmdResult(0, "ok", 1, False)

    monkeypatch.setattr(ctx.shell, "run", fake_run)
    (ctx.workdir / "compose.yaml").write_text("services: {}\n")
    res = run_deploy(ctx, Commands(stack="python", port=_free_port()))
    assert res.method == "compose" and not res.healthy  # nothing listens on the port
    assert seen[0][0] == "deployer" and "docker compose" in seen[0][1] and "up -d --build" in seen[0][1]
    stop_deploy(ctx)
    assert any("down" in c for _, c in seen)
    (ctx.workdir / "compose.yaml").unlink()
    (ctx.workdir / "Dockerfile").write_text("FROM scratch\n")
    seen.clear()
    res = run_deploy(ctx, Commands(stack="python", port=_free_port()))
    assert res.method == "dockerfile"
    assert any(c.startswith("docker build -t autominds-") for _, c in seen)
    assert any(c.startswith("docker run -d") and "-p " in c for _, c in seen)
    stop_deploy(ctx)
    assert any(c.startswith("docker rm -f") for _, c in seen)
