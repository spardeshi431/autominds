import os
import stat
import time

from autominds.awake import keep_awake, release


def _fake_inhibit(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "args.txt"
    script = bin_dir / "systemd-inhibit"
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {log}\nexec sleep 30\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("AUTOMINDS_ALLOW_SLEEP", raising=False)
    return log


def _wait_for(path):
    deadline = time.monotonic() + 5
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return path.read_text().split("\n")


def test_keep_awake_blocks_sleep_idle_and_the_lid_switch(tmp_path, monkeypatch):
    """Closing the lid suspends the laptop despite a plain sleep inhibitor; a suspended run's
    freeze clock keeps ticking."""
    log = _fake_inhibit(tmp_path, monkeypatch)
    p = keep_awake("factory run")
    try:
        args = _wait_for(log)
        assert "--what=sleep:idle:handle-lid-switch" in args and "--mode=block" in args
        assert "--why=factory run" in args
        assert str(os.getpid()) in " ".join(args)  # the lock ends when AutoMinds dies
    finally:
        release(p)
    p.wait(timeout=5)
    assert p.poll() is not None


def test_keep_awake_is_a_no_op_without_systemd_or_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert keep_awake("x") is None
    _fake_inhibit(tmp_path, monkeypatch)
    monkeypatch.setenv("AUTOMINDS_ALLOW_SLEEP", "1")
    assert keep_awake("x") is None
    release(None)
