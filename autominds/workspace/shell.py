"""Audited shell runner: deny-list, process-group timeout, tool_commands row + event."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from autominds.db import DB, now_iso
from autominds.events import EventBus, EventType
from autominds.stops import STOPS

TAIL_CHARS = 20_000
DRAIN_TIMEOUT_S = 10
READ_CHUNK = 65536
NON_INTERACTIVE_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/true",
                       "GCM_INTERACTIVE": "never", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes"}

# what a repo's own commands (install, build, test, run) may see of the factory's environment
ENV_NAMES = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TMPDIR", "TZ", "CI",
    "M2_HOME", "GOPATH", "GOROOT", "GOCACHE", "GOMODCACHE", "GOFLAGS", "GOPROXY", "GOPRIVATE",
    "GOSUMDB", "GONOSUMDB", "GOTOOLCHAIN", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY"})
ENV_PREFIXES = ("LC_", "XDG_", "JAVA_", "JDK_", "MAVEN_", "GRADLE_", "NODE_", "NPM_CONFIG_",
                "npm_config_", "NVM_", "PIP_", "POETRY_", "PYENV_", "UV_", "CARGO_", "RUSTUP_",
                "SDKMAN_", "DOCKER_", "COMPOSE_")
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH", re.IGNORECASE)
# would point the repo's own tooling at the factory's virtualenv
_NEVER = frozenset({"UV_PROJECT_ENVIRONMENT", "UV_PYTHON", "POETRY_VIRTUALENVS_PATH"})


def factory_bin_dirs() -> set[str]:
    """The factory's own virtualenv bin dirs: under `uv run` they lead PATH, so a repo command's
    `python` or `pytest` would be the factory's."""
    dirs = set()
    if os.environ.get("VIRTUAL_ENV"):
        dirs.add(os.path.normpath(Path(os.environ["VIRTUAL_ENV"]) / "bin"))
    if sys.prefix != sys.base_prefix:
        dirs.add(os.path.normpath(Path(sys.prefix) / "bin"))
    return dirs


def clean_path(path: str | None = None) -> str:
    """PATH without the factory's virtualenv."""
    drop = factory_bin_dirs()
    parts = (path if path is not None else os.environ.get("PATH", "")).split(os.pathsep)
    return os.pathsep.join(p for p in parts if p and os.path.normpath(p) not in drop)


def untrusted_env() -> dict[str, str]:
    """Allow-listed environment for commands from the repo under work: build-tool settings
    pass, API keys and tokens never do, and the factory's virtualenv is not on PATH."""
    env = {k: v for k, v in os.environ.items()
           if (k in ENV_NAMES or k.startswith(ENV_PREFIXES)) and not _SECRET_NAME.search(k)
           and k not in _NEVER}
    env["PATH"] = clean_path()
    env.setdefault("HOME", os.path.expanduser("~"))
    return env


@dataclass
class CmdResult:
    exit_code: int
    output: str
    duration_ms: int
    timed_out: bool


class CommandDenied(Exception):
    pass


class Shell:
    def __init__(self, db: DB, bus: EventBus, deny_patterns: list[str], default_timeout_s: int = 900):
        self.db = db
        self.bus = bus
        self.default_timeout_s = default_timeout_s
        self._deny = []
        for p in deny_patterns:
            try:
                self._deny.append(re.compile(p))
            except re.error as e:
                raise ValueError(f"invalid deny pattern {p!r}: {e}") from e

    def run(self, run_id: str, agent: str, cmd: str, cwd: Path, task_id: int | None = None,
            timeout_s: int | None = None, env: dict | None = None,
            trusted: bool = False) -> CmdResult:
        for pat in () if trusted else self._deny:
            if pat.search(cmd):
                self.bus.emit(run_id, EventType.TOOL_DENIED, agent, f"denied: {cmd[:200]}",
                              task_id=task_id, cmd=cmd, pattern=pat.pattern)
                raise CommandDenied(f"command denied by pattern {pat.pattern!r}: {cmd}")
        timeout = timeout_s if timeout_s is not None else self.default_timeout_s
        base = dict(os.environ) if trusted else untrusted_env()
        start = time.monotonic()
        proc = subprocess.Popen(
            ["bash", "-c", cmd], cwd=cwd, env=base | NON_INTERACTIVE_ENV | (env or {}),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        chunks: list[bytes] = []

        def pump() -> None:
            chunks.extend(iter(lambda: proc.stdout.read1(READ_CHUNK), b""))

        reader = threading.Thread(target=pump, name="autominds-shell-reader", daemon=True)
        reader.start()
        timed_out, code = False, 124
        # an abort or pause kills the group; repo commands of a stopped run never get going
        with STOPS.track(run_id, proc, kill_if_stopped=not trusted):
            try:
                code = proc.wait(timeout=timeout)  # the command's exit, not EOF on its output pipe
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                try:  # every exit: background children still holding the pipe die with the group
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                proc.wait()
                reader.join(DRAIN_TIMEOUT_S)
        if not reader.is_alive():
            proc.stdout.close()
        # else: a grandchild in its own session still holds the pipe; keep what was read
        duration_ms = int((time.monotonic() - start) * 1000)
        text = b"".join(list(chunks)).decode("utf-8", errors="replace")
        cid = self.db.insert(
            "tool_commands", run_id=run_id, agent=agent, task_id=task_id, ts=now_iso(), cmd=cmd,
            cwd=str(cwd), exit_code=code, duration_ms=duration_ms, timed_out=int(timed_out),
            output_tail=text[-TAIL_CHARS:],
        )
        self.bus.emit(run_id, EventType.TOOL_COMMAND, agent, f"{cmd[:200]} → exit {code}",
                      task_id=task_id, exit_code=code, duration_ms=duration_ms,
                      timed_out=timed_out, command_id=cid)
        return CmdResult(code, text, duration_ms, timed_out)
