"""Watchdog: restarts the server process when it dies, so a crash needs no human."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable


class Watchdog:
    def __init__(self, cmd: list[str], max_restarts: int = 20, backoff_s: float = 2.0,
                 sleep=time.sleep, stable_s: float = 300, clock: Callable[[], float] = time.monotonic,
                 grace_s: float = 15):
        self.cmd, self.max_restarts, self.backoff_s, self.sleep = cmd, max_restarts, backoff_s, sleep
        self.stable_s, self.clock, self.grace_s = stable_s, clock, grace_s
        self._child: subprocess.Popen | None = None
        self._stopping = threading.Event()
        self._lock = threading.Lock()

    def stop(self, signum: int = signal.SIGTERM) -> None:
        """Ask the child to stop (forwarding `signum`) and never restart it."""
        with self._lock:
            self._stopping.set()
            if self._child is not None and self._child.poll() is None:
                self._child.send_signal(signum)

    def run(self) -> int:
        old = {}
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                old[sig] = signal.signal(sig, lambda signum, _frame: self.stop(signum))
        try:
            return self._loop()
        finally:
            for sig, handler in old.items():
                signal.signal(sig, handler)

    def _spawn(self, total: int) -> subprocess.Popen | None:
        env = dict(os.environ)
        env.pop("AUTOMINDS_RESTART_COUNT", None)
        if total:
            env["AUTOMINDS_RESTART_COUNT"] = str(total)
        with self._lock:  # a stop requested before the child exists must prevent the launch
            if self._stopping.is_set():
                return None
            self._child = subprocess.Popen(self.cmd, env=env)
            return self._child

    def _wait(self, child: subprocess.Popen) -> int:
        deadline = None
        while True:
            try:
                return child.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                if not self._stopping.is_set():
                    continue
                deadline = deadline or time.monotonic() + self.grace_s
                if time.monotonic() >= deadline:
                    child.kill()

    def _backoff(self) -> None:
        if self.sleep is time.sleep:
            self._stopping.wait(self.backoff_s)
        else:
            self.sleep(self.backoff_s)

    def _loop(self) -> int:
        total = consecutive = 0
        code = 0
        while True:
            started = self.clock()
            child = self._spawn(total)
            if child is None:
                return code
            code = self._wait(child)
            if self._stopping.is_set() or code == 0:
                return code
            if self.clock() - started >= self.stable_s:
                consecutive = 0  # it ran long enough: this is a fresh crash, not a crash loop
            if consecutive >= self.max_restarts:
                print(f"watchdog: giving up after {consecutive} consecutive restarts (exit {code})",
                      file=sys.stderr)
                return code
            consecutive += 1
            total += 1
            print(f"watchdog: server exited with {code}; restart {total} "
                  f"({consecutive}/{self.max_restarts} consecutive)", file=sys.stderr, flush=True)
            self._backoff()
            if self._stopping.is_set():
                return code
