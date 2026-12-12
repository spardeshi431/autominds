"""Hands protocol, result type and the shared streaming subprocess runner."""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from autominds.db import now_iso
from autominds.events import EventBus, EventType
from autominds.workspace.shell import (ABORTED_EXIT, PROC_TAG, clean_path, kill_command,
                                       new_proc_tag, wait_or_cancel)

if TYPE_CHECKING:
    from autominds.hands.brief import TaskBrief

TAIL_CHARS = 20_000
DRAIN_TIMEOUT_S = 10
ABORTED = "aborted by request"  # HandsResult.error of a coding agent stopped by an abort


@dataclass
class HandsResult:
    ok: bool
    summary: str
    steps: int
    transcript_path: Path
    error: str | None = None


class Hands(Protocol):
    name: str

    def run(self, brief: TaskBrief, workdir: Path, model_key: str, gateway_url: str,
            timeout_s: int, attempt: int,
            cancel: threading.Event | None = None) -> HandsResult:
        """`cancel` is set when the run is aborted: stop at once and return
        HandsResult(ok=False, error=ABORTED)."""
        ...


def was_aborted(code: int, cancel: threading.Event | None) -> bool:
    """run_streaming's exit code came from the run's abort killing the agent."""
    return code == ABORTED_EXIT and cancel is not None and cancel.is_set()


def gateway_base(gateway_url: str, run_id: str, task_id: int) -> str:
    return f"{gateway_url}/g/{run_id}/developer/{task_id}/v1"


ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL", "TERM", "TMPDIR", "SHELL", "USER", "NODE_OPTIONS")


def child_env(extra: dict[str, str]) -> dict[str, str]:
    """Allow-listed parent env plus `extra`; no API keys ever reach the agent, and the factory's
    own virtualenv is not on PATH (the agent's `python`/`pytest` must be the repo's)."""
    env = {k: os.environ[k] for k in ENV_ALLOWLIST if k in os.environ}
    if "PATH" in env:
        env["PATH"] = clean_path(env["PATH"])
    return env | extra


def build_cache_env(real_home: Path | None = None) -> dict[str, str]:
    """Point build tools at the user's real caches despite the isolated hands HOME.

    Values the factory process already has set win. Caches hold no prompt-visible secrets.
    """
    home = real_home if real_home is not None else Path(os.path.expanduser("~"))
    defaults = {
        "MAVEN_USER_HOME": str(home / ".m2"),
        "MAVEN_ARGS": f"-Dmaven.repo.local={home / '.m2' / 'repository'}",
        "GRADLE_USER_HOME": str(home / ".gradle"),
        "PIP_CACHE_DIR": str(home / ".cache" / "pip"),
        # the package manager versions corepack already fetched (and its default pnpm), no prompt
        "COREPACK_HOME": str(home / ".cache" / "node" / "corepack"),
        "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
    }
    npmrc = home / ".npmrc"
    if npmrc.is_file():  # private registries (scoped packages) resolve as for the user
        defaults["NPM_CONFIG_USERCONFIG"] = str(npmrc)
    return {k: os.environ.get(k, v) for k, v in defaults.items()}


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_streaming(bus: EventBus, run_id: str, task_id: int, argv: list[str], shown_cmd: str,
                  cwd: Path, env: dict[str, str], timeout_s: int,
                  on_line: Callable[[str], None],
                  cancel: threading.Event | None = None) -> tuple[int, bool]:
    """Run argv, feeding stdout lines to on_line; the process group is killed on every exit.

    Writes exactly one tool_commands row (brief text already masked in `shown_cmd`).
    Returns (exit_code, timed_out); the exit code is 124 on timeout, and 130 (not timed out)
    once `cancel` is set: the run was aborted, the agent is killed at once.
    """
    start = time.monotonic()
    tag = new_proc_tag()  # the agent's tool commands run in sessions of their own: found by it
    proc = subprocess.Popen(
        argv, cwd=cwd, env=env | {PROC_TAG: tag}, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True, text=True,
        errors="replace",
    )
    tail: list[str] = []
    failures: list[Exception] = []

    def pump() -> None:
        for line in proc.stdout:
            tail.append(line)
            if line.strip():
                try:
                    on_line(line.rstrip("\n"))
                except Exception as e:  # keep draining so the child never blocks on the pipe
                    failures.append(e)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    timed_out, aborted = False, False
    code = 124
    try:
        exited = wait_or_cancel(proc, timeout_s, cancel)
        aborted = exited is None
        code = ABORTED_EXIT if aborted else exited
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        # every exit: the agent's group; an abort or a timeout also every tool command the
        # agent started (in sessions of their own, reparented or not), by the tag
        kill_command(proc, tag if aborted or timed_out else None)
        proc.wait()
        reader.join(DRAIN_TIMEOUT_S)
    reader_stuck = reader.is_alive()
    if not reader_stuck:
        proc.stdout.close()
    bus.db.insert(
        "tool_commands", run_id=run_id, agent="developer", task_id=task_id, ts=now_iso(),
        cmd=shown_cmd, cwd=str(cwd), exit_code=code,
        duration_ms=int((time.monotonic() - start) * 1000), timed_out=int(timed_out),
        output_tail="".join(tail)[-TAIL_CHARS:],
    )
    if reader_stuck:
        bus.emit(run_id, EventType.ERROR, "developer", "hands output reader did not finish",
                 task_id=task_id)
    if failures:
        bus.emit(run_id, EventType.ERROR, "developer",
                 f"hands line handler failed: {failures[0]!r}", task_id=task_id,
                 failures=len(failures))
    return code, timed_out
