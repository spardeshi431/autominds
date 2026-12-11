import os
import threading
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


def _group_gone(pgid: int) -> bool:
    for _ in range(50):  # a killed child may linger briefly as a zombie
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_cancel_kills_the_process_group_at_once(db, bus, tmp_path):
    """An abort stops a repo command now: exit 130, not a timeout, the group is killed."""
    cancel = threading.Event()
    shell = Shell(db, bus, DENY, cancel=cancel)
    threading.Timer(0.2, cancel.set).start()
    t = time.monotonic()
    r = shell.run("r1", "gate", "echo $$; sleep 30 & sleep 30", tmp_path, timeout_s=60)
    assert time.monotonic() - t < 3
    assert (r.exit_code, r.timed_out) == (130, False)
    assert r.output.endswith("[aborted by request]")
    assert _group_gone(int(r.output.split()[0]))
    row = db.one("SELECT exit_code, timed_out, output_tail FROM tool_commands")
    assert (row["exit_code"], row["timed_out"]) == (130, 0)
    assert "[aborted by request]" in row["output_tail"]


def test_cancel_leaves_trusted_factory_commands_alone(db, bus, tmp_path):
    """The factory's own git commands are short and must not die mid-write: they finish."""
    cancel = threading.Event()
    cancel.set()
    shell = Shell(db, bus, DENY, cancel=cancel)
    r = shell.run("r1", "git", "sleep 0.3; echo done", tmp_path, trusted=True)
    assert (r.exit_code, r.output, r.timed_out) == (0, "done\n", False)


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


def test_background_child_holding_stdout_does_not_stall(shell, tmp_path):
    """A1-I2: the command's own exit ends the wait, not pipe EOF; the real exit code is kept."""
    t = time.monotonic()
    r = shell.run("r1", "t", "sleep 30 & echo started; exit 7", tmp_path, timeout_s=20)
    assert time.monotonic() - t < 8
    assert (r.exit_code, r.timed_out) == (7, False) and "started" in r.output


def test_untrusted_env_is_allow_listed_and_trusted_is_full(shell, tmp_path, monkeypatch):
    """A1-I3: repo commands never see the factory's secrets; git (trusted) keeps its env."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    monkeypatch.setenv("GIT_PUSH_TOKEN", "tok")
    monkeypatch.setenv("MAVEN_OPTS", "-Xmx1g")
    monkeypatch.setenv("NPM_CONFIG_REGISTRY", "https://registry.example")
    monkeypatch.setenv("NODE_AUTH_TOKEN", "npm-secret")
    show = "env | sort"
    untrusted = dict(line.split("=", 1) for line in shell.run("r1", "t", show, tmp_path).output.splitlines()
                     if "=" in line)
    assert "OPENROUTER_API_KEY" not in untrusted and "GIT_PUSH_TOKEN" not in untrusted
    assert "NODE_AUTH_TOKEN" not in untrusted
    assert untrusted["MAVEN_OPTS"] == "-Xmx1g" and untrusted["NPM_CONFIG_REGISTRY"].endswith("example")
    assert untrusted["HOME"] and untrusted["PATH"]
    assert untrusted["GIT_SSH_COMMAND"] == "ssh -o BatchMode=yes"  # A1-M10
    trusted = shell.run("r1", "t", show, tmp_path, trusted=True).output
    assert "GIT_PUSH_TOKEN=tok" in trusted


def test_untrusted_env_drops_the_factory_venv(shell, tmp_path, monkeypatch):
    """A1-I3: under `uv run`, a repo's `python`/`pytest` must not be the factory's."""
    venv = tmp_path / "factory-venv"
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))
    monkeypatch.setenv("PATH", f"{venv / 'bin'}:/usr/local/bin:/usr/bin:/bin")
    out = shell.run("r1", "t", 'echo "$PATH|${VIRTUAL_ENV:-none}"', tmp_path).output.strip()
    path, virtual_env = out.split("|")
    assert str(venv) not in path and "/usr/bin" in path.split(":")
    assert virtual_env == "none"
