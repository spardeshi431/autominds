import time

import pytest

from autominds.workspace.shell import CommandDenied, Shell

DENY = [r"\bsudo\b", r"rm\s+-rf\s+/(\s|$)"]


@pytest.fixture
def shell(db, bus):
    return Shell(db, bus, DENY)


def test_run_logs_tool_command(shell, db, tmp_path):
    r = shell.run("r1", "tester", "echo hi", tmp_path)
    assert r.exit_code == 0 and r.output == "hi\n" and not r.timed_out
    rows = db.query("SELECT * FROM tool_commands")
    assert len(rows) == 1 and rows[0]["cmd"] == "echo hi" and rows[0]["output_tail"] == "hi\n"
    ev = db.one("SELECT * FROM events WHERE type='tool.command'")
    assert ev["summary"] == "echo hi → exit 0"


def test_denied_command_raises_and_logs(shell, bus, db, tmp_path):
    with pytest.raises(CommandDenied):
        shell.run("r1", "tester", "sudo ls", tmp_path)
    assert db.one("SELECT * FROM events WHERE type='tool.denied'")["actor"] == "tester"
    assert db.query("SELECT * FROM tool_commands") == []


def test_invalid_pattern_raises(db, bus):
    with pytest.raises(ValueError):
        Shell(db, bus, ["("])


def test_timeout_kills_process_group(shell, tmp_path):
    t = time.monotonic()
    r = shell.run("r1", "tester", "sleep 30 & sleep 30", tmp_path, timeout_s=1)
    assert r.timed_out and r.exit_code == 124
    assert time.monotonic() - t < 5


def test_untrusted_denied_trusted_runs(shell, db, tmp_path):
    with pytest.raises(CommandDenied):
        shell.run("r1", "t", "sudo ls", tmp_path)
    r = shell.run("r1", "t", "echo sudo", tmp_path, trusted=True)
    assert r.exit_code == 0 and r.output == "sudo\n"
    assert len(db.query("SELECT * FROM tool_commands")) == 1
    assert db.one("SELECT * FROM events WHERE type='tool.command'")


def test_stdin_is_devnull(shell, tmp_path):
    r = shell.run("r1", "t", "cat", tmp_path, timeout_s=5)
    assert r.exit_code == 0 and r.output == "" and not r.timed_out


def test_env_non_interactive(shell, tmp_path):
    r = shell.run("r1", "t", "echo $GIT_TERMINAL_PROMPT $GCM_INTERACTIVE", tmp_path,
                  env={"X": "1"})
    assert r.output == "0 never\n"
