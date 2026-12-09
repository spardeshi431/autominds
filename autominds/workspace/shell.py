"""Audited shell runner: deny-list, process-group timeout, tool_commands row + event."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from autominds.db import DB, now_iso
from autominds.events import EventBus, EventType

TAIL_CHARS = 20_000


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
            timeout_s: int | None = None, env: dict | None = None) -> CmdResult:
        for pat in self._deny:
            if pat.search(cmd):
                self.bus.emit(run_id, EventType.TOOL_DENIED, agent, f"denied: {cmd[:200]}",
                              task_id=task_id, cmd=cmd, pattern=pat.pattern)
                raise CommandDenied(f"command denied by pattern {pat.pattern!r}: {cmd}")
        timeout = timeout_s if timeout_s is not None else self.default_timeout_s
        start = time.monotonic()
        proc = subprocess.Popen(
            ["bash", "-c", cmd], cwd=cwd, env=(os.environ | env) if env else None,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        timed_out = False
        try:
            out, _ = proc.communicate(timeout=timeout)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, _ = proc.communicate()
            code = 124
        duration_ms = int((time.monotonic() - start) * 1000)
        text = (out or b"").decode("utf-8", errors="replace")
        cid = self.db.insert(
            "tool_commands", run_id=run_id, agent=agent, task_id=task_id, ts=now_iso(), cmd=cmd,
            cwd=str(cwd), exit_code=code, duration_ms=duration_ms, timed_out=int(timed_out),
            output_tail=text[-TAIL_CHARS:],
        )
        self.bus.emit(run_id, EventType.TOOL_COMMAND, agent, f"{cmd[:200]} → exit {code}",
                      task_id=task_id, exit_code=code, duration_ms=duration_ms,
                      timed_out=timed_out, command_id=cid)
        return CmdResult(code, text, duration_ms, timed_out)
