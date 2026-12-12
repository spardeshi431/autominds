"""Keep the machine awake while the factory runs.

A suspend freezes a run while its freeze clock keeps ticking, and closing a laptop lid suspends it
even when a plain sleep inhibitor is held: only a `handle-lid-switch` lock stops that. The lock is
held by `systemd-inhibit` around a watcher that exits when this process dies, so a killed factory
never leaves the machine unable to sleep. Set AUTOMINDS_ALLOW_SLEEP=1 to opt out.
"""
from __future__ import annotations

import os
import shutil
import subprocess

WHAT = "sleep:idle:handle-lid-switch"


def keep_awake(why: str) -> subprocess.Popen | None:
    """Start holding the lock; None when systemd-inhibit is missing or sleep is allowed."""
    if os.environ.get("AUTOMINDS_ALLOW_SLEEP") == "1":
        return None
    exe = shutil.which("systemd-inhibit")
    if exe is None:
        return None
    watch = f"while kill -0 {os.getpid()} 2>/dev/null; do sleep 5; done"
    try:
        return subprocess.Popen(
            [exe, f"--what={WHAT}", "--who=AutoMinds", f"--why={why}", "--mode=block",
             "sh", "-c", watch],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def release(proc: subprocess.Popen | None) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
