"""Deployer: start the app locally (compose, Dockerfile or run command) and health-check it."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from autominds.db import now_iso
from autominds.events import EventType
from autominds.hands.base import build_cache_env, child_env
from autominds.stations.base import RunContext
from autominds.workspace.detect import Commands

AGENT = "deployer"
DOCKER_TIMEOUT_S = 900
HEALTH_TIMEOUT_S = 60.0
POLL_S = 1.0
ALIVE_WAIT_S = 10.0
STOP_WAIT_S = 5.0
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.yaml", "compose.yaml", "compose.yml")
LOG_TAIL = 2000
GONE = "deploy process already gone"

_PROCS: dict[str, subprocess.Popen] = {}  # run_id -> the detached run_cmd process


class DeployResult(BaseModel):
    method: Literal["compose", "dockerfile", "run_cmd", "none"]
    url: str | None
    healthy: bool
    detail: str
    pid: int | None = None
    host_port: int | None = None
    starttime: int | None = None  # /proc/<pid>/stat field 22, guards against pid reuse


def _project(ctx: RunContext) -> str:
    return f"autominds-{ctx.run_id}".lower()


def _free_port(preferred: int | None) -> int:
    for port in ([preferred] if preferred else []) + [0]:
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return s.getsockname()[1]
    raise OSError("no free port")


def _probe(url: str) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            return resp.status < 500, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return exc.code < 500, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _wait_healthy(url: str, alive=lambda: True) -> tuple[bool, str]:
    deadline, last = time.monotonic() + HEALTH_TIMEOUT_S, "no response"
    while True:
        ok, last = _probe(url)
        if ok:
            return True, last
        if not alive():
            return False, f"process exited; last probe: {last}"
        if time.monotonic() >= deadline:
            return False, f"no healthy response within {HEALTH_TIMEOUT_S:g}s; last probe: {last}"
        time.sleep(POLL_S)


def _log_tail(path: Path) -> str:
    try:
        return path.read_text(errors="replace")[-LOG_TAIL:]
    except OSError:
        return ""


def run_deploy(ctx: RunContext, commands: Commands) -> DeployResult:
    ctx.agent(AGENT, "working", "deploying")
    try:
        result = _deploy(ctx, commands)
    finally:
        ctx.agent(AGENT, "idle")
    ctx.write_artifact("deploy.json", result)
    ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                 f"deploy {result.method}: {'healthy' if result.healthy else 'not healthy'}",
                 method=result.method, url=result.url, healthy=result.healthy)
    return result


def _docker(ctx: RunContext, cmd: str, cancellable: bool = True):
    return ctx.shell.run(ctx.run_id, AGENT, cmd, ctx.workdir, timeout_s=DOCKER_TIMEOUT_S,
                         cancellable=cancellable)


def _deploy(ctx: RunContext, commands: Commands) -> DeployResult:
    notes: list[str] = []
    compose = next((f for f in COMPOSE_FILES if (ctx.workdir / f).exists()), None)
    dockerfile = (ctx.workdir / "Dockerfile").exists()
    if (compose or dockerfile) and shutil.which("docker") is None:
        notes.append("docker is not installed; skipped compose/Dockerfile")
    elif compose or dockerfile:
        res = _compose(ctx, commands) if compose else _dockerfile(ctx, commands)
        if res.healthy:
            return res
        _docker_down(ctx, res.method)
        if not commands.run:
            return res
        notes.append(f"{res.method} deploy failed and was cleaned up: {res.detail}")
    if commands.run:
        res = _run_cmd(ctx, commands)
        res.detail = "; ".join([*notes, res.detail])
        return res
    return DeployResult(method="none", url=None, healthy=False,
                        detail="; ".join([*notes, "nothing to run: no compose file, Dockerfile or run command"]))


def _docker_down(ctx: RunContext, method: str) -> None:
    cmd = (f"docker compose -p {_project(ctx)} down" if method == "compose"
           else f"docker rm -f {_project(ctx)}")
    _docker(ctx, cmd, cancellable=False)  # an abort must not leave containers behind


def _http_result(method, port: int | None, ok: bool, detail: str, **extra) -> DeployResult:
    return DeployResult(method=method, url=f"http://127.0.0.1:{port}" if port else None,
                        healthy=ok, detail=detail, host_port=port, **extra)


def _compose(ctx: RunContext, commands: Commands) -> DeployResult:
    res = _docker(ctx, f"docker compose -p {_project(ctx)} up -d --build")
    if res.exit_code != 0:
        return DeployResult(method="compose", url=None, healthy=False,
                            detail=f"docker compose up failed (exit {res.exit_code}): {res.output[-LOG_TAIL:]}")
    port = commands.port  # the compose file owns the host mapping
    if not port:
        return _http_result("compose", None, True, "docker compose up succeeded; no port to check")
    ok, detail = _wait_healthy(f"http://127.0.0.1:{port}/")
    return _http_result("compose", port, ok, detail)


def _dockerfile(ctx: RunContext, commands: Commands) -> DeployResult:
    name = _project(ctx)
    res = _docker(ctx, f"docker build -t {name} .")
    if res.exit_code != 0:
        return DeployResult(method="dockerfile", url=None, healthy=False,
                            detail=f"docker build failed (exit {res.exit_code}): {res.output[-LOG_TAIL:]}")
    _docker(ctx, f"docker rm -f {name}")  # a container left by an earlier attempt
    port = _free_port(commands.port) if commands.port else None
    mapping = f"-p {port}:{commands.port} " if port else ""
    res = _docker(ctx, f"docker run -d --name {name} {mapping}{name}")
    if res.exit_code != 0:
        return DeployResult(method="dockerfile", url=None, healthy=False,
                            detail=f"docker run failed (exit {res.exit_code}): {res.output[-LOG_TAIL:]}")
    if not port:
        return _http_result("dockerfile", None, True, "container started; no port to check")
    ok, detail = _wait_healthy(f"http://127.0.0.1:{port}/")
    return _http_result("dockerfile", port, ok, detail)


def substitute_port(cmd: str, detected: int, port: int) -> str:
    """Detected run commands name their port (`--port 8000`, `127.0.0.1:8000`, `PORT=8000`):
    point them at the free port actually chosen."""
    return re.sub(rf"(--port[ =]|:|\bPORT=){detected}(?!\d)", rf"\g<1>{port}", cmd)


def _run_cmd(ctx: RunContext, commands: Commands) -> DeployResult:
    port = _free_port(commands.port) if commands.port else None
    run = commands.run
    if port and commands.port and port != commands.port:
        run = substitute_port(run, commands.port, port)
    env = child_env({"HOME": os.path.expanduser("~"), **build_cache_env(), **ctx.shell.repo_env,
                     **({"PORT": str(port), "SERVER_PORT": str(port)} if port else {})})
    log = ctx.art_dir.parent / "deploy.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    stop_deploy(ctx)  # a process left by an earlier attempt of this run
    start = time.monotonic()
    with open(log, "wb") as fh:
        proc = subprocess.Popen(["bash", "-c", run], cwd=ctx.workdir, env=env,
                                stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                start_new_session=True)
    _PROCS[ctx.run_id] = proc
    started = _starttime(proc.pid)
    ctx.write_artifact("deploy.json", DeployResult(
        method="run_cmd", url=None, healthy=False, detail="starting", pid=proc.pid, host_port=port,
        starttime=started))
    alive = lambda: proc.poll() is None  # noqa: E731
    if port:
        ok, detail = _wait_healthy(f"http://127.0.0.1:{port}/", alive)
    else:
        time.sleep(ALIVE_WAIT_S)
        ok = alive()
        detail = "process alive" if ok else f"process exited with {proc.returncode}"
    tail = _log_tail(log)
    code = proc.poll()
    ctx.db.insert("tool_commands", run_id=ctx.run_id, agent=AGENT, task_id=None, ts=now_iso(),
                  cmd=run, cwd=str(ctx.workdir), exit_code=code,
                  duration_ms=int((time.monotonic() - start) * 1000), timed_out=0,
                  output_tail=tail)
    result = _http_result("run_cmd", port, ok, detail, pid=proc.pid, starttime=started)
    if not ok:
        result.detail += f"; log tail: {tail.strip()[-LOG_TAIL:]}"
        _kill(ctx, proc.pid, started)
        result.detail += " (process stopped)" if code is None else ""
    return result


def _starttime(pid: int) -> int | None:
    """Process start time in clock ticks since boot (/proc/<pid>/stat field 22); None off Linux."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def _is_ours(pid: int, starttime: int | None) -> bool:
    """False when the pid is gone, was reused, or is not a group leader we started."""
    try:
        if os.getpgid(pid) != pid:
            return False
    except ProcessLookupError:
        return False
    if Path("/proc").is_dir():
        return starttime is not None and _starttime(pid) == starttime
    return True


def _kill(ctx: RunContext, pid: int, starttime: int | None) -> None:
    proc = _PROCS.pop(ctx.run_id, None)
    if proc is not None and proc.pid == pid:
        if proc.poll() is not None:
            ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT, GONE, pid=pid)
            return
    elif not _is_ours(pid, starttime):
        ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT, GONE, pid=pid)
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    if proc is not None and proc.pid == pid:
        try:
            proc.wait(STOP_WAIT_S)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        return
    deadline = time.monotonic() + STOP_WAIT_S
    while time.monotonic() < deadline:
        if not _is_ours(pid, starttime):
            return
        time.sleep(0.05)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def stop_deploy(ctx: RunContext) -> None:
    """Stop whatever run_deploy started for this run; a no-op when nothing is running."""
    try:
        data = json.loads(ctx.read_artifact("deploy.json"))
    except (FileNotFoundError, ValueError):
        return
    method = data.get("method")
    if method == "run_cmd" and data.get("pid"):
        _kill(ctx, data["pid"], data.get("starttime"))
    elif method == "compose":  # clean-up: runs even while the run aborts
        _docker(ctx, f"docker compose -p {_project(ctx)} down", cancellable=False)
    elif method == "dockerfile":
        _docker(ctx, f"docker rm -f {_project(ctx)}", cancellable=False)
