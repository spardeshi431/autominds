import sys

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
