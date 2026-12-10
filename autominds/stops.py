"""Per-run stop switch: abort and pause kill a run's live child processes at once.

Every child process a run starts (the coding agent, repo commands, git) is tracked here under
the run id. `stop(run_id)` marks the run stopped and kills each tracked process group, so an
abort no longer waits for a 20-minute coding-agent step or a long test run to end by itself.
While a run is stopped, new untrusted processes for it are killed as soon as they start and
gateway waits for it end early. `clear(run_id)` (on start or resume) lifts the mark.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager


def kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the process group `proc` leads (children started with start_new_session=True)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class StopSwitch:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: dict[str, set[subprocess.Popen]] = {}
        self._stopped: dict[str, threading.Event] = {}
        self._kills: dict[str, int] = {}  # processes killed by a stop, per run (only grows)

    def stop(self, run_id: str) -> int:
        """Mark the run stopped and kill every process group it has running; returns how many."""
        with self._lock:
            self._stopped.setdefault(run_id, threading.Event()).set()
            procs = list(self._procs.get(run_id, ()))
            self._kills[run_id] = self._kills.get(run_id, 0) + len(procs)
        for proc in procs:
            kill_group(proc)
        return len(procs)

    def clear(self, run_id: str) -> None:
        """The run starts or resumes: its processes may run again."""
        with self._lock:
            self._stopped.pop(run_id, None)

    def stopped(self, run_id: str) -> bool:
        with self._lock:
            event = self._stopped.get(run_id)
        return event is not None and event.is_set()

    def kills(self, run_id: str) -> int:
        """How many of the run's processes a stop has killed so far: a step whose count moved
        was cut short, and its result cannot be trusted."""
        with self._lock:
            return self._kills.get(run_id, 0)

    def wait(self, run_id: str, seconds: float) -> bool:
        """Sleep up to `seconds`, ending early when the run is stopped. True when stopped."""
        with self._lock:
            event = self._stopped.setdefault(run_id, threading.Event())
        return event.wait(seconds)

    @contextmanager
    def track(self, run_id: str, proc: subprocess.Popen,
              kill_if_stopped: bool = True) -> Iterator[None]:
        """Track `proc` while the block runs. A process started for a run that is already stopped
        is killed at once (unless kill_if_stopped=False: short trusted git commands that tidy up
        the workspace). Adding and checking happen under one lock, so a concurrent stop() either
        sees the process or the process sees the stop."""
        with self._lock:
            self._procs.setdefault(run_id, set()).add(proc)
            event = self._stopped.get(run_id)
            already = event is not None and event.is_set() and kill_if_stopped
            if already:
                self._kills[run_id] = self._kills.get(run_id, 0) + 1
        if already:
            kill_group(proc)
        try:
            yield
        finally:
            with self._lock:
                live = self._procs.get(run_id)
                if live is not None:
                    live.discard(proc)
                    if not live:
                        del self._procs[run_id]


STOPS = StopSwitch()  # one per process: run ids are unique, and the gateway shares it
