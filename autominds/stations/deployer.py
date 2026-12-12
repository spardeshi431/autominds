"""Deployer: start the app locally (compose, Dockerfile or run command) and health-check it.

Two uses, kept apart by a `slot`: the in-run **smoke run** (`run_smoke`, slot `smoke`) starts the
shipped code, probes it (HTTP `/` and the spec's GET routes for a server, `--help` for a CLI) and
always stops it again: verification, not a deployment. An approved **local deployment**
(`run_deploy`, slot `deploy`, driven by autominds.delivery) starts it and keeps it running until
`stop_deploy`.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import time
import tomllib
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
CLI_TIMEOUT_S = 120
SMOKE_ROUTES_MAX = 8
SMOKE_CLI_MAX = 5

# slot -> the detached run_cmd process: key run_id for `deploy`, run_id:slot otherwise
_PROCS: dict[str, subprocess.Popen] = {}


class DeployResult(BaseModel):
    method: Literal["compose", "dockerfile", "run_cmd", "none"]
    url: str | None
    healthy: bool
    detail: str
    pid: int | None = None
    host_port: int | None = None
    starttime: int | None = None  # /proc/<pid>/stat field 22, guards against pid reuse


def _project(ctx: RunContext, slot: str = "deploy") -> str:
    suffix = "" if slot == "deploy" else f"-{slot}"
    return f"autominds-{ctx.run_id}{suffix}".lower()


def _key(ctx: RunContext, slot: str) -> str:
    return ctx.run_id if slot == "deploy" else f"{ctx.run_id}:{slot}"


def _state_name(slot: str) -> str:
    """The artifact that records what a slot started (read by stop_deploy). The smoke run's
    result is `deploy.json` (the station's artifact, read by the report)."""
    return "deployment.json" if slot == "deploy" else f"{slot}_state.json"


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
    """Start the app and keep it running (an approved local deployment); stop_deploy ends it."""
    ctx.agent(AGENT, "working", "deploying")
    try:
        result = _deploy(ctx, commands)
    finally:
        ctx.agent(AGENT, "idle")
    ctx.write_artifact("deployment.json", result)
    ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                 f"deploy {result.method}: {'healthy' if result.healthy else 'not healthy'}",
                 method=result.method, url=result.url, healthy=result.healthy)
    return result


def _docker(ctx: RunContext, cmd: str):
    return ctx.shell.run(ctx.run_id, AGENT, cmd, ctx.workdir, timeout_s=DOCKER_TIMEOUT_S)


def _compose_file(workdir: Path) -> str | None:
    return next((f for f in COMPOSE_FILES if (workdir / f).exists()), None)


def can_start(workdir: Path, commands: Commands) -> bool:
    """There is a way to start the app: compose or a Dockerfile (with docker), or a run command."""
    docker = (_compose_file(workdir) or (workdir / "Dockerfile").exists()) and shutil.which("docker")
    return bool(docker or commands.run)


def _deploy(ctx: RunContext, commands: Commands, slot: str = "deploy") -> DeployResult:
    notes: list[str] = []
    compose = _compose_file(ctx.workdir)
    dockerfile = (ctx.workdir / "Dockerfile").exists()
    if (compose or dockerfile) and shutil.which("docker") is None:
        notes.append("docker is not installed; skipped compose/Dockerfile")
    elif compose or dockerfile:
        res = _compose(ctx, commands, slot) if compose else _dockerfile(ctx, commands, slot)
        ctx.write_artifact(_state_name(slot), res)  # what to stop, should the probing fail
        if res.healthy:
            return res
        _docker_down(ctx, res.method, slot)
        if not commands.run:
            return res
        notes.append(f"{res.method} deploy failed and was cleaned up: {res.detail}")
    if commands.run:
        res = _run_cmd(ctx, commands, slot)
        res.detail = "; ".join([*notes, res.detail])
        return res
    return DeployResult(method="none", url=None, healthy=False,
                        detail="; ".join([*notes, "nothing to run: no compose file, Dockerfile or run command"]))


def _docker_down(ctx: RunContext, method: str, slot: str = "deploy") -> None:
    cmd = (f"docker compose -p {_project(ctx, slot)} down" if method == "compose"
           else f"docker rm -f {_project(ctx, slot)}")
    _docker(ctx, cmd)


def _http_result(method, port: int | None, ok: bool, detail: str, **extra) -> DeployResult:
    return DeployResult(method=method, url=f"http://127.0.0.1:{port}" if port else None,
                        healthy=ok, detail=detail, host_port=port, **extra)


def _compose(ctx: RunContext, commands: Commands, slot: str = "deploy") -> DeployResult:
    res = _docker(ctx, f"docker compose -p {_project(ctx, slot)} up -d --build")
    if res.exit_code != 0:
        return DeployResult(method="compose", url=None, healthy=False,
                            detail=f"docker compose up failed (exit {res.exit_code}): {res.output[-LOG_TAIL:]}")
    port = commands.port  # the compose file owns the host mapping
    if not port:
        return _http_result("compose", None, True, "docker compose up succeeded; no port to check")
    ok, detail = _wait_healthy(f"http://127.0.0.1:{port}/")
    return _http_result("compose", port, ok, detail)


def _dockerfile(ctx: RunContext, commands: Commands, slot: str = "deploy") -> DeployResult:
    name = _project(ctx, slot)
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


def _run_cmd(ctx: RunContext, commands: Commands, slot: str = "deploy") -> DeployResult:
    port = _free_port(commands.port) if commands.port else None
    run = commands.run
    if port and commands.port and port != commands.port:
        run = substitute_port(run, commands.port, port)
    env = child_env({"HOME": os.path.expanduser("~"), **build_cache_env(),
                     **({"PORT": str(port), "SERVER_PORT": str(port)} if port else {})})
    log = ctx.art_dir.parent / f"{slot}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    stop_deploy(ctx, slot)  # a process left by an earlier attempt of this run
    start = time.monotonic()
    with open(log, "wb") as fh:
        proc = subprocess.Popen(["bash", "-c", run], cwd=ctx.workdir, env=env,
                                stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                start_new_session=True)
    _PROCS[_key(ctx, slot)] = proc
    started = _starttime(proc.pid)
    ctx.write_artifact(_state_name(slot), DeployResult(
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
        _kill(ctx, proc.pid, started, slot)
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


def _kill(ctx: RunContext, pid: int, starttime: int | None, slot: str = "deploy") -> None:
    proc = _PROCS.pop(_key(ctx, slot), None)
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


def stop_deploy(ctx: RunContext, slot: str = "deploy") -> None:
    """Stop whatever run_deploy (or the smoke run, slot `smoke`) started for this run; a no-op
    when nothing is running."""
    try:
        data = json.loads(ctx.read_artifact(_state_name(slot)))
    except (FileNotFoundError, ValueError):
        return
    method = data.get("method")
    if method == "run_cmd" and data.get("pid"):
        _kill(ctx, data["pid"], data.get("starttime"), slot)
    elif method == "compose":
        ctx.shell.run(ctx.run_id, AGENT, f"docker compose -p {_project(ctx, slot)} down",
                      ctx.workdir, timeout_s=DOCKER_TIMEOUT_S)
    elif method == "dockerfile":
        ctx.shell.run(ctx.run_id, AGENT, f"docker rm -f {_project(ctx, slot)}", ctx.workdir,
                      timeout_s=DOCKER_TIMEOUT_S)


# ---------------------------------------------------------------- smoke run (verification only)

class SmokeCheck(BaseModel):
    kind: Literal["http", "cli", "process"]
    target: str
    ok: bool
    detail: str = ""


class SmokeResult(BaseModel):
    """`applicable` False: nothing to start (a library, or no run command, compose file,
    Dockerfile or CLI entry point); then `healthy` is False and means nothing."""
    applicable: bool
    healthy: bool
    method: str  # compose | dockerfile | run_cmd | cli | none
    url: str | None = None
    checks: list[SmokeCheck] = []
    detail: str = ""

    def station_detail(self) -> str:
        """The deploy station's `detail` JSON (read for honest progress)."""
        return json.dumps({"healthy": self.healthy, "method": self.method,
                           "applicable": self.applicable, "url": self.url,
                           "checks": [c.model_dump() for c in self.checks]})


_ROUTE = re.compile(r"(?:\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+)?(/[A-Za-z0-9_\-./{}<>:]*)")
_BACKTICK = re.compile(r"`([^`\n]+)`")
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


def _kind(item: dict, key: str) -> str:
    """A spec item's `surface`/`verify` as a lower-case word (a string, or a dict's kind)."""
    value = item.get(key)
    if isinstance(value, dict):
        value = value.get("kind") or value.get("type") or value.get("surface")
    return value.lower() if isinstance(value, str) else ""


def _target(item: dict) -> str:
    verify = item.get("verify")
    if isinstance(verify, dict):
        for key in ("target", "route", "path", "command", "cmd"):
            if isinstance(verify.get(key), str):
                return verify[key]
    return ""


def _spec_items(spec: dict) -> list[dict]:
    items = [*spec.get("acceptance", []), *spec.get("requirements", [])]
    return [i for i in items if isinstance(i, dict) and i.get("status") != "removed"]


def _static_get(method: str | None, path: str) -> bool:
    return (method in (None, "GET") and len(path) > 1 and not any(c in path for c in "{}<>:")
            and "//" not in path)


def spec_routes(spec: dict) -> list[str]:
    """GET routes without parameters the spec names: `route` contract items and the http ACs."""
    texts = [c.get("value", "") for c in spec.get("contract", [])
             if isinstance(c, dict) and c.get("kind") == "route"]
    for item in _spec_items(spec):
        if _kind(item, "verify") in ("http", "api", "route", "web") or (
                _kind(item, "surface") in ("http", "api", "web") and not _kind(item, "verify")):
            texts += [_target(item), item.get("text", "")]
    routes: list[str] = []
    for text in texts:
        for method, path in _ROUTE.findall(text or ""):
            path = path.rstrip(".")
            if _static_get(method or None, path) and path not in routes:
                routes.append(path)
    return routes[:SMOKE_ROUTES_MAX]


def spec_wants_cli(spec: dict) -> bool:
    items = _spec_items(spec)
    return any(_kind(i, "verify") == "cli" or _kind(i, "surface") == "cli" for i in items) or any(
        isinstance(c, dict) and c.get("kind") == "cli_flag" for c in spec.get("contract", []))


def spec_cli_commands(spec: dict, entry_name: str) -> list[list[str]]:
    """Subcommand paths (`tool add` -> ["add"]) named in the CLI ACs; only probed with --help."""
    found: list[list[str]] = []
    for item in _spec_items(spec):
        if _kind(item, "verify") != "cli" and _kind(item, "surface") != "cli":
            continue
        for text in [_target(item), *_BACKTICK.findall(item.get("text", ""))]:
            try:
                words = shlex.split(text or "")
            except ValueError:
                continue
            if not words or Path(words[0]).name != entry_name:
                continue
            sub = []
            for w in words[1:]:
                if not _WORD.match(w):
                    break
                sub.append(w)
            if sub and sub[:2] not in found:
                found.append(sub[:2])
    return found[:SMOKE_CLI_MAX]


def cli_entry(workdir: Path) -> tuple[str, str] | None:
    """(command, name) of the project's command-line entry point, or None."""
    py = ".venv/bin/python" if (workdir / ".venv/bin/python").exists() else "python3"
    pyproject = workdir / "pyproject.toml"
    if pyproject.exists():
        try:
            data = tomllib.loads(pyproject.read_text(errors="replace"))
        except tomllib.TOMLDecodeError:
            data = {}
        scripts = (data.get("project", {}).get("scripts")
                   or data.get("tool", {}).get("poetry", {}).get("scripts") or {})
        for name, target in scripts.items():
            if (workdir / ".venv/bin" / name).exists():
                return shlex.quote(f".venv/bin/{name}"), name
            module, _, func = str(target).partition(":")
            if module and func and _WORD.match(module) and _WORD.match(func):
                return f"{py} -c {shlex.quote(f'import sys; from {module} import {func} as f; sys.exit(f())')}", name
    package = workdir / "package.json"
    if package.exists():
        try:
            pkg = json.loads(package.read_text(errors="replace"))
        except ValueError:
            pkg = {}
        bins = pkg.get("bin")
        if isinstance(bins, str):
            bins = {pkg.get("name", "cli").split("/")[-1]: bins}
        if isinstance(bins, dict):
            for name, path in bins.items():
                if isinstance(path, str) and (workdir / path).is_file():
                    return f"node {shlex.quote(path)}", name
    for main in sorted(workdir.glob("*/__main__.py")):
        if main.parent.name not in ("tests", "test") and (main.parent / "__init__.py").exists():
            return f"{py} -m {main.parent.name}", main.parent.name
    if (workdir / "go.mod").exists() and (workdir / "main.go").exists():
        return "go run .", workdir.name
    if (workdir / "Cargo.toml").exists() and (workdir / "src/main.rs").exists():
        return "cargo run --quiet --", workdir.name
    return None


def _load_spec(ctx: RunContext) -> dict:
    try:
        spec = json.loads(ctx.read_artifact("spec.json"))
    except (OSError, ValueError):
        return {}
    return spec if isinstance(spec, dict) else {}


def run_smoke(ctx: RunContext, commands: Commands) -> SmokeResult:
    """Start the shipped app, probe it and stop it again: a server on an ephemeral port gets `/`
    and the spec's GET routes probed; a CLI its `--help` (and that of the subcommands the CLI ACs
    name); a library, or anything with no way to start, is not applicable. Never deploys."""
    ctx.agent(AGENT, "working", "smoke run")
    try:
        result = _smoke(ctx, commands, _load_spec(ctx))
    finally:
        ctx.agent(AGENT, "idle")
    ctx.write_artifact("deploy.json", result)  # the `deploy` station's result (and the report's)
    verdict = ("not applicable" if not result.applicable
               else "healthy" if result.healthy else "not healthy")
    ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT, f"smoke run {result.method}: {verdict}",
                 method=result.method, url=result.url, healthy=result.healthy,
                 applicable=result.applicable)
    return result


def _smoke(ctx: RunContext, commands: Commands, spec: dict) -> SmokeResult:
    entry = cli_entry(ctx.workdir)
    startable = can_start(ctx.workdir, commands)
    cli_first = spec_wants_cli(spec) and not spec_routes(spec)
    if entry and (cli_first or not startable):
        return _smoke_cli(ctx, entry, spec)
    if startable:
        return _smoke_server(ctx, commands, spec)
    return SmokeResult(applicable=False, healthy=False, method="none",
                       detail="nothing to start: no compose file, Dockerfile, run command or "
                              "command-line entry point (a library is checked by its tests)")


def _smoke_server(ctx: RunContext, commands: Commands, spec: dict) -> SmokeResult:
    try:
        res = _deploy(ctx, commands, slot="smoke")
        if res.method == "none":
            return SmokeResult(applicable=False, healthy=False, method="none", detail=res.detail)
        checks = []
        if res.url:
            checks.append(SmokeCheck(kind="http", target="/", ok=res.healthy, detail=res.detail))
            if res.healthy:
                for path in spec_routes(spec):
                    ok, detail = _probe_route(res.url + path)
                    checks.append(SmokeCheck(kind="http", target=path, ok=ok, detail=detail))
        else:
            checks.append(SmokeCheck(kind="process", target=res.method, ok=res.healthy,
                                     detail=res.detail))
        return SmokeResult(applicable=True, healthy=all(c.ok for c in checks), method=res.method,
                           url=res.url, checks=checks,
                           detail=f"{_checks_line(checks)}; started and stopped again")
    finally:
        stop_deploy(ctx, "smoke")


def _probe_route(url: str) -> tuple[bool, str]:
    """A named route must answer: 2xx/3xx, or 401/403 (there, behind auth)."""
    _, detail = _probe(url)
    code = int(detail[5:]) if detail.startswith("HTTP ") and detail[5:].isdigit() else None
    return (code is not None and (code < 400 or code in (401, 403))), detail


def _smoke_cli(ctx: RunContext, entry: tuple[str, str], spec: dict) -> SmokeResult:
    cmd, name = entry
    checks = []
    for sub in [[], *spec_cli_commands(spec, name)]:
        line = " ".join([cmd, *(shlex.quote(w) for w in sub), "--help"])
        try:
            r = ctx.shell.run(ctx.run_id, AGENT, line, ctx.workdir, timeout_s=CLI_TIMEOUT_S)
            ok = r.exit_code == 0 and not r.timed_out
            detail = ("timed out" if r.timed_out else f"exit {r.exit_code}") + (
                f": {r.output.strip()[-300:]}" if r.output.strip() else "")
        except Exception as exc:  # noqa: BLE001 - a denied command is a failed check
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        checks.append(SmokeCheck(kind="cli", target=" ".join([name, *sub, "--help"]), ok=ok,
                                 detail=detail))
    return SmokeResult(applicable=True, healthy=all(c.ok for c in checks), method="cli",
                       checks=checks, detail=_checks_line(checks))


def _checks_line(checks: list[SmokeCheck]) -> str:
    """One line for the report: each probe and whether it passed."""
    return "; ".join(f"{c.kind} {c.target}: {'ok' if c.ok else 'failed'}" for c in checks)
