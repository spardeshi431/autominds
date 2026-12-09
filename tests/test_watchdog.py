import signal
import sys
import threading
import time

from autominds.watchdog import Watchdog

SCRIPT = """
import os, sys
log, limit = sys.argv[1], int(sys.argv[2])
with open(log, "a") as f:
    f.write(os.environ.get("AUTOMINDS_RESTART_COUNT", "-") + "\\n")
n = sum(1 for _ in open(log))
sys.exit(0 if n > limit else 1)
"""


def _child(tmp_path, fail_times):
    script, log = tmp_path / "child.py", tmp_path / "log.txt"
    script.write_text(SCRIPT)
    return [sys.executable, str(script), str(log), str(fail_times)], log


def test_watchdog_restarts_until_success(tmp_path):
    cmd, log = _child(tmp_path, 2)
    sleeps = []
    assert Watchdog(cmd, backoff_s=0.5, sleep=sleeps.append).run() == 0
    assert log.read_text().split() == ["-", "1", "2"]
    assert sleeps == [0.5, 0.5]


def test_watchdog_gives_up(tmp_path):
    cmd, log = _child(tmp_path, 999)
    code = Watchdog(cmd, max_restarts=2, sleep=lambda s: None).run()
    assert code != 0
    assert len(log.read_text().split()) == 3


def test_stop_during_backoff_prevents_relaunch(tmp_path):
    cmd, log = _child(tmp_path, 999)
    holder = {}
    wd = Watchdog(cmd, sleep=lambda s: holder["wd"].stop())
    holder["wd"] = wd
    assert wd.run() != 0
    assert len(log.read_text().split()) == 1


def test_sigterm_ignoring_child_is_killed_after_grace(tmp_path):
    ready = tmp_path / "ready"
    script = tmp_path / "stubborn.py"
    script.write_text("import signal, time, pathlib, sys\n"
                      "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                      f"pathlib.Path({str(ready)!r}).write_text('x')\n"
                      "time.sleep(60)\n")
    wd = Watchdog([sys.executable, str(script)], grace_s=0.5, sleep=lambda s: None)
    result = []
    t = threading.Thread(target=lambda: result.append(wd.run()))
    t.start()
    deadline = time.monotonic() + 10
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    wd.stop()
    t.join(10)
    assert not t.is_alive() and result == [-signal.SIGKILL]


def test_stable_runs_reset_the_restart_budget(tmp_path):
    cmd, log = _child(tmp_path, 5)
    ticks = iter(range(0, 10**6, 1000))  # every launch "ran" 1000s
    wd = Watchdog(cmd, max_restarts=2, stable_s=300, clock=lambda: next(ticks), sleep=lambda s: None)
    assert wd.run() == 0
    assert log.read_text().split() == ["-", "1", "2", "3", "4", "5"]


def test_signal_handler_never_blocks_on_the_lock(tmp_path):
    script = tmp_path / "sleeper.py"
    script.write_text("import time\ntime.sleep(60)\n")
    wd = Watchdog([sys.executable, str(script)], grace_s=5, sleep=lambda s: None)
    result = []
    t = threading.Thread(target=lambda: result.append(wd.run()))
    t.start()
    deadline = time.monotonic() + 10
    while wd._child is None and time.monotonic() < deadline:
        time.sleep(0.05)
    with wd._lock:
        done = threading.Event()
        threading.Thread(target=lambda: (wd._on_signal(signal.SIGTERM, None), done.set())).start()
        assert done.wait(2), "handler blocked on the lock"
    t.join(10)
    assert not t.is_alive() and result == [-signal.SIGTERM]
