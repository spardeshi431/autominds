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
from autominds.events import EventBus

if TYPE_CHECKING:
    from autominds.hands.brief import TaskBrief

TAIL_CHARS = 20_000
DRAIN_TIMEOUT_S = 10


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
            timeout_s: int, attempt: int) -> HandsResult: ...


def gateway_base(gateway_url: str, run_id: str, task_id: int) -> str:
    return f"{gateway_url}/g/{run_id}/developer/{task_id}/v1"


def run_streaming(bus: EventBus, run_id: str, task_id: int, argv: list[str], shown_cmd: str,
                  cwd: Path, env: dict[str, str], timeout_s: int,
                  on_line: Callable[[str], None]) -> tuple[int, bool]:
    """Run argv, feeding stdout lines to on_line; kill the process group on timeout.

    Writes exactly one tool_commands row (brief text already masked in `shown_cmd`).
    Returns (exit_code, timed_out); the exit code is 124 on timeout.
    """
    start = time.monotonic()
    proc = subprocess.Popen(
        argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=True, text=True, errors="replace",
    )
    tail: list[str] = []

    def pump() -> None:
        for line in proc.stdout:
            tail.append(line)
            if line.strip():
                on_line(line.rstrip("\n"))

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        code = 124
    reader.join(DRAIN_TIMEOUT_S)
    # if still alive, a detached grandchild holds the pipe; give up on it
    proc.stdout.close()
    bus.db.insert(
        "tool_commands", run_id=run_id, agent="developer", task_id=task_id, ts=now_iso(),
        cmd=shown_cmd, cwd=str(cwd), exit_code=code,
        duration_ms=int((time.monotonic() - start) * 1000), timed_out=int(timed_out),
        output_tail="".join(tail)[-TAIL_CHARS:],
    )
    return code, timed_out
