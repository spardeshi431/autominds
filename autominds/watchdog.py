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
                 sleep: Callable[[float], None] = time.sleep):
        self.cmd, self.max_restarts, self.backoff_s, self.sleep = cmd, max_restarts, backoff_s, sleep
        self._child: subprocess.Popen | None = None
        self._stopping = False

    def _forward(self, signum, _frame) -> None:
        self._stopping = True
        if self._child is not None and self._child.poll() is None:
            self._child.send_signal(signum)

    def run(self) -> int:
        on_main = threading.current_thread() is threading.main_thread()
        old = {}
        if on_main:
            for sig in (signal.SIGINT, signal.SIGTERM):
                old[sig] = signal.signal(sig, self._forward)
        try:
            return self._loop()
        finally:
            for sig, handler in old.items():
                signal.signal(sig, handler)

    def _loop(self) -> int:
        restarts = 0
        while True:
            env = dict(os.environ)
            env.pop("AUTOMINDS_RESTART_COUNT", None)
            if restarts:
                env["AUTOMINDS_RESTART_COUNT"] = str(restarts)
            self._child = subprocess.Popen(self.cmd, env=env)
            code = self._child.wait()
            if self._stopping or code == 0:
                return code
            if restarts >= self.max_restarts:
                print(f"watchdog: giving up after {restarts} restarts (exit {code})", file=sys.stderr)
                return code
            restarts += 1
            print(f"watchdog: server exited with {code}; restart {restarts}/{self.max_restarts}",
                  file=sys.stderr, flush=True)
            self.sleep(self.backoff_s)
