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


def _get(url):
    import urllib.request
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.read().decode()


def test_deployed_process_gets_no_api_keys(ctx_factory, monkeypatch):
    _fast(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-secret")
    ctx = ctx_factory(repo="webapp")
    try:
        res = run_deploy(ctx, Commands(stack="python", run=f"{sys.executable} server.py",
                                       port=_free_port()))
        env = json.loads(_get(res.url + "/env"))
        assert "OPENROUTER_API_KEY" not in env and env["PORT"] == str(res.host_port)
    finally:
        stop_deploy(ctx)


def test_stop_deploy_ignores_reused_pid(ctx_factory):
    import os
    ctx = ctx_factory(repo="pyrepo")
    ctx.write_artifact("deploy.json", json.dumps({
        "method": "run_cmd", "url": None, "healthy": True, "detail": "", "pid": os.getpid(),
        "starttime": 1}))
    stop_deploy(ctx)  # would SIGTERM this very test process if the guard failed
    assert ctx.db.one("SELECT 1 AS x FROM events WHERE run_id=? AND type='decision' AND summary="
                      "'deploy process already gone'", (ctx.run_id,))


def test_stop_deploy_kills_matching_process_after_handle_loss(ctx_factory, monkeypatch):
    _fast(monkeypatch)
    ctx = ctx_factory(repo="webapp")
    res = run_deploy(ctx, Commands(stack="python", run=f"{sys.executable} server.py",
                                   port=_free_port()))
    proc = deployer._PROCS.pop(ctx.run_id)  # as after a factory restart
    try:
        assert json.loads(ctx.read_artifact("deploy.json"))["starttime"]
        stop_deploy(ctx)
        proc.wait(5)
        assert res.healthy and proc.returncode is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_docker_clean_up_runs_even_while_the_run_aborts(ctx_factory, monkeypatch, tmp_path):
    """An abort must not leave containers behind: `down` and `rm -f` are not cancellable."""
    import os
    import threading
    bin_dir, log = tmp_path / "bin", tmp_path / "docker.log"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(f'#!/bin/sh\nsleep 0.2\necho "$@" >> {log}\n')
    (bin_dir / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    ctx = ctx_factory()
    ctx.workdir.mkdir(parents=True)
    ctx.shell.cancel = threading.Event()
    ctx.shell.cancel.set()
    deployer._docker_down(ctx, "compose")
    deployer._docker_down(ctx, "dockerfile")
    ctx.write_artifact("deploy.json", json.dumps({"method": "compose"}))
    stop_deploy(ctx)
    ctx.write_artifact("deploy.json", json.dumps({"method": "dockerfile"}))
    stop_deploy(ctx)
    project = deployer._project(ctx)
    assert log.read_text().splitlines() == [f"compose -p {project} down", f"rm -f {project}"] * 2


def test_docker_failure_cleans_up_and_falls_through_to_run_cmd(ctx_factory, monkeypatch):
    _fast(monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/docker")
    ctx = ctx_factory(repo="webapp")
    from autominds.workspace.shell import CmdResult
    real, seen = ctx.shell.run, []

    def fake_run(run_id, agent, cmd, cwd, **kw):
        if cmd.startswith("docker"):
            seen.append(cmd)
            return CmdResult(1 if "build" in cmd else 0, "network unreachable", 1, False)
        return real(run_id, agent, cmd, cwd, **kw)

    monkeypatch.setattr(ctx.shell, "run", fake_run)
    (ctx.workdir / "Dockerfile").write_text("FROM scratch\n")
    try:
        res = run_deploy(ctx, Commands(stack="python", run=f"{sys.executable} server.py",
                                       port=_free_port()))
        assert res.method == "run_cmd" and res.healthy
        assert "dockerfile deploy failed" in res.detail and "network unreachable" in res.detail
        assert any(c.startswith("docker rm -f") for c in seen)
    finally:
        stop_deploy(ctx)


def test_run_command_gets_the_free_port_when_the_detected_one_is_taken(ctx_factory, monkeypatch):
    """A2-M5: a rehearsal deploy still holding the detected port must not make this one fail."""
    _fast(monkeypatch)
    ctx = ctx_factory(repo="webapp")
    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    held.listen()
    taken = held.getsockname()[1]
    try:
        res = run_deploy(ctx, Commands(stack="python", port=taken,
                                       run=f"PORT={taken} {sys.executable} server.py"))
        assert res.healthy and res.host_port != taken, res.detail
        row = ctx.db.one("SELECT cmd FROM tool_commands WHERE agent='deployer'")
        assert f"PORT={res.host_port} " in row["cmd"]
    finally:
        stop_deploy(ctx)
        held.close()


def test_substitute_port_in_detected_run_commands():
    from autominds.stations.deployer import substitute_port
    assert substitute_port(".venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000",
                           8000, 8123).endswith("--port 8123")
    assert substitute_port(".venv/bin/python manage.py runserver 127.0.0.1:8000", 8000, 9) \
        .endswith("127.0.0.1:9")
    assert substitute_port("npm start", 3000, 3001) == "npm start"
    assert substitute_port("serve --port=8080 --workers 18080", 8080, 81) == "serve --port=81 --workers 18080"
