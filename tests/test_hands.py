import json
import os
import stat
import sys
from pathlib import Path

import pytest

from autominds.config import load_config
from autominds.hands import MiniSweHands, OpenCodeHands, make_hands
from autominds.hands.brief import TaskBrief
from autominds.stations.standards import SkillDoc

REPO = Path(__file__).resolve().parent.parent
FAKE = REPO / "tests" / "fixtures" / "fake_opencode.py"


@pytest.fixture
def cfg():
    return load_config(REPO / "config")


def _brief(skills=None, goal="g"):
    return TaskBrief(run_id="run-1", task_id=2, title="T", goal=goal, acceptance=["AC-1: a"],
                     contract=[], files={}, repo_map_excerpt="", standards_rules=[],
                     skills=skills or [], test_cmd="pytest", failure=None, review_items=[])


def _oc(tmp_path, bus, cfg):
    return OpenCodeHands(bus, tmp_path / "runs", cfg.models, tmp_path / "data",
                         command=[sys.executable, str(FAKE)])


def _run(tmp_path, bus, cfg, monkeypatch, timeout=30, sleep=None, brief=None):
    if sleep:
        brief = _brief(goal=f"sleep:{sleep}")
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    res = _oc(tmp_path, bus, cfg).run(brief or _brief(), work, "qwen3-coder",
                                      "http://127.0.0.1:8100", timeout, 1)
    return res, work


def test_opencode_config_outside_repo_and_isolated_env(tmp_path, bus, cfg, monkeypatch):
    _, work = _run(tmp_path, bus, cfg, monkeypatch)
    hands = tmp_path / "runs" / "run-1" / "hands"
    conf = json.loads((hands / "opencode.json").read_text())
    prov = conf["provider"]["autominds"]
    assert prov["npm"] == "@ai-sdk/openai-compatible"
    assert prov["options"] == {"baseURL": "http://127.0.0.1:8100/g/run-1/developer/2/v1",
                               "apiKey": "local"}
    assert "qwen3-coder" in prov["models"]
    assert conf["autoupdate"] is False and conf["share"] == "disabled"
    dump = json.loads((tmp_path / "runs/run-1/hands/dump.json").read_text())
    env = dump["env"]
    assert env["OPENCODE_CONFIG"] == str(hands / "opencode.json")
    assert env["HOME"] == str(hands / "home") != str(Path.home())
    assert env["XDG_CONFIG_HOME"].startswith(str(hands / "home"))
    assert env["XDG_DATA_HOME"].startswith(str(hands / "home"))
    assert env["XDG_CACHE_HOME"] == str(tmp_path / "data" / "opencode-cache")
    assert not (work / "opencode.json").exists()
    argv = dump["argv"]
    assert argv[:7] == ["run", "--pure", "--auto", "-m", "autominds/qwen3-coder",
                        "--format", "json"]
    assert argv[7:11] == ["--title", "task-2", "--dir", str(work)]
    assert argv[-1] == _brief().render()


def test_opencode_events_and_transcript(tmp_path, bus, cfg, monkeypatch):
    res, work = _run(tmp_path, bus, cfg, monkeypatch)
    assert res.ok and res.error is None
    assert (work / "hello.txt").exists()
    assert res.steps == 3 and res.summary == "Hello from fake"
    lines = res.transcript_path.read_text().splitlines()
    assert res.transcript_path.name == "task-2-1.jsonl"
    assert len(lines) == 5  # 4 events + the non-json line
    rows = bus.db.query("SELECT summary FROM events WHERE type='hands.step' ORDER BY id")
    assert [r["summary"] for r in rows] == [
        'write: {"path":"hello.txt"}', "Hello from fake", "step done (14 tokens)"]
    state = bus.db.query("SELECT * FROM agent_state WHERE agent='developer'")[0]
    assert state["status"] == "working" and state["task_id"] == 2
    assert state["model_key"] == "qwen3-coder" and state["step"] == "step done (14 tokens)"
    cmds = bus.db.query("SELECT * FROM tool_commands")
    assert len(cmds) == 1 and cmds[0]["agent"] == "developer" and cmds[0]["exit_code"] == 0
    assert "<brief>" in cmds[0]["cmd"] and "Task 2" not in cmds[0]["cmd"]


def test_opencode_timeout_returns_not_ok(tmp_path, bus, cfg, monkeypatch):
    res, _ = _run(tmp_path, bus, cfg, monkeypatch, timeout=1, sleep=10)
    assert not res.ok and "timeout" in res.error
    cmd = bus.db.query("SELECT * FROM tool_commands")[0]
    assert cmd["exit_code"] == 124 and cmd["timed_out"] == 1


def test_opencode_permissions_deny_git_commit(tmp_path, bus, cfg, monkeypatch):
    _run(tmp_path, bus, cfg, monkeypatch)
    perm = json.loads((tmp_path / "runs/run-1/hands/opencode.json").read_text())["permission"]
    assert perm["bash"]["*"] == "allow" and perm["edit"] == "allow"
    assert perm["external_directory"] == "deny"  # the coding agent stays inside its repo
    for pat in ("git push*", "git commit*", "git checkout*", "git reset*", "sudo *"):
        assert perm["bash"][pat] == "deny"


def test_opencode_installs_skills_and_skips_unreadable(tmp_path, bus, cfg, monkeypatch):
    doc = tmp_path / "ui.md"
    doc.write_text("# UI rules\nbe nice")
    skills = [SkillDoc(topic="ui", title="UI guide", path=str(doc)),
              SkillDoc(topic="db", title="DB", path=str(tmp_path / "missing.md"))]
    res, _ = _run(tmp_path, bus, cfg, monkeypatch, brief=_brief(skills))
    assert res.ok
    md = (tmp_path / "runs/run-1/hands/home/.claude/skills/ui-1/SKILL.md").read_text()
    assert md.startswith("---\nname: ui-1\ndescription:") and "be nice" in md
    assert not (tmp_path / "runs/run-1/hands/home/.claude/skills/db-2").exists()
    assert bus.db.query("SELECT * FROM events WHERE type='error'")


def test_miniswe_hands_runs_runner_with_isolated_home(tmp_path, bus, cfg, monkeypatch):
    fake = REPO / "tests" / "fixtures" / "fake_miniswe.py"
    py = tmp_path / "fakepy"
    py.write_text(f"#!{sys.executable}\nimport runpy, sys\n"
                  f"sys.argv = [{str(fake)!r}] + sys.argv[1:]\n"
                  f"runpy.run_path({str(fake)!r}, run_name='__main__')\n")
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    work = tmp_path / "work"
    work.mkdir()
    hands = MiniSweHands(bus, tmp_path / "runs", cfg.models, python=str(py))
    res = hands.run(_brief(), work, "qwen3-coder", "http://gw", 30, 2)
    d = tmp_path / "runs/run-1/hands"
    dump = json.loads((tmp_path / "runs/run-1/hands/dump.json").read_text())
    assert dump["argv"] == ["-m", "autominds.hands.miniswe_runner",
                            str(d / "task-2-2.brief.json"), str(d / "task-2-2.traj.json")]
    assert dump["env"]["HOME"] == str(d / "home") != str(Path.home())
    payload = json.loads((d / "task-2-2.brief.json").read_text())
    assert payload["api_base"] == "http://gw/g/run-1/developer/2/v1"
    assert payload["model_key"] == "qwen3-coder" and payload["text"] == _brief().render()
    assert res.ok and res.steps == 1 and res.summary == "done"
    assert len(bus.db.query("SELECT * FROM tool_commands")) == 1


def test_miniswe_runner_uses_the_tool_call_config(tmp_path):
    """A1-I6 (changes the earlier default.yaml expectation): LitellmModel speaks tool calls, so
    the agent templates, the model's observation/format-error templates and the environment
    come from mini.yaml, and commands get a realistic timeout."""
    from autominds.hands import miniswe_runner
    t = miniswe_runner.load_templates()
    assert "mswea_bash_command" not in t["system_template"]
    assert "{{task}}" in t["instance_template"] and "tool call" in t["instance_template"]
    agent = miniswe_runner.build({"model_key": "qwen3-coder", "api_base": "http://gw/v1",
                                  "workdir": str(tmp_path), "timeout_s": 600},
                                 tmp_path / "out.traj.json")
    assert "Tool call error" in agent.model.config.format_error_template
    assert '"returncode"' in agent.model.config.observation_template
    kwargs = agent.model.config.model_kwargs
    assert kwargs["api_base"] == "http://gw/v1" and kwargs["drop_params"] is True
    assert agent.env.config.timeout == miniswe_runner.COMMAND_TIMEOUT_S == 300
    assert agent.env.config.env["PAGER"] == "cat" and agent.env.config.cwd == str(tmp_path)
    assert agent.config.step_limit == miniswe_runner.STEP_LIMIT
    assert agent.config.wall_time_limit_seconds == 600


def test_make_hands(bus, cfg):
    assert make_hands("opencode", bus, cfg).name == "opencode"
    assert make_hands("miniswe", bus, cfg).name == "miniswe"


def test_opencode_env_is_allow_listed(tmp_path, bus, cfg, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    monkeypatch.setenv("OPENCODE_API_KEY", "secret2")
    _run(tmp_path, bus, cfg, monkeypatch)
    env = json.loads((tmp_path / "runs/run-1/hands/dump.json").read_text())["env"]
    assert "OPENROUTER_API_KEY" not in env and "OPENCODE_API_KEY" not in env
    assert env["npm_config_cache"].endswith("npm-cache")
    assert not [k for k in env if k.endswith("_API_KEY")]


def test_run_streaming_kills_background_children_and_returns(tmp_path, bus, cfg, monkeypatch):
    import time
    t0 = time.monotonic()
    res, _ = _run(tmp_path, bus, cfg, monkeypatch, brief=_brief(goal="bgchild"))
    assert time.monotonic() - t0 < 5
    assert res.ok
    pid = int((tmp_path / "runs/run-1/hands/child.pid").read_text())
    for _ in range(50):  # the killed child may linger briefly as a zombie
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_run_streaming_survives_failing_on_line(tmp_path, bus):
    from autominds.hands.base import run_streaming
    seen = []

    def boom(line):
        seen.append(line)
        if len(seen) == 1:
            raise RuntimeError("bad handler")

    code, timed_out = run_streaming(
        bus, "run-1", 1, [sys.executable, "-c", "print('a');print('b');print('c')"], "cmd",
        tmp_path, {"PATH": os.environ["PATH"]}, 30, boom)
    assert (code, timed_out) == (0, False)
    assert seen == ["a", "b", "c"]
    errs = bus.db.query("SELECT summary FROM events WHERE type='error'")
    assert len(errs) == 1 and "bad handler" in errs[0]["summary"]


def _group_gone(pgid: int) -> bool:
    import time
    for _ in range(50):  # a killed child may linger briefly as a zombie
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_run_streaming_cancel_kills_the_group_at_once(tmp_path, bus):
    """An abort stops the coding agent now: exit 130, not a timeout, the group is killed."""
    import threading
    import time
    from autominds.hands.base import run_streaming
    pids: list[str] = []
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    t0 = time.monotonic()
    code, timed_out = run_streaming(
        bus, "run-1", 1, ["bash", "-c", "echo $$; sleep 30 & sleep 30"], "cmd", tmp_path,
        {"PATH": os.environ["PATH"]}, 60, pids.append, cancel=cancel)
    assert time.monotonic() - t0 < 3
    assert (code, timed_out) == (130, False)
    assert _group_gone(int(pids[0]))
    row = bus.db.one("SELECT exit_code, timed_out FROM tool_commands")
    assert (row["exit_code"], row["timed_out"]) == (130, 0)


def test_run_streaming_with_an_unset_cancel_keeps_the_exit_code(tmp_path, bus):
    import threading
    from autominds.hands.base import run_streaming
    code, timed_out = run_streaming(
        bus, "run-1", 1, ["bash", "-c", "exit 3"], "cmd", tmp_path, {"PATH": os.environ["PATH"]},
        30, lambda line: None, cancel=threading.Event())
    assert (code, timed_out) == (3, False)


def test_opencode_cancel_returns_aborted_by_request(tmp_path, bus, cfg):
    import threading
    import time
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    work = tmp_path / "work"
    work.mkdir()
    t0 = time.monotonic()
    res = _oc(tmp_path, bus, cfg).run(_brief(goal="sleep:30"), work, "qwen3-coder",
                                      "http://127.0.0.1:8100", 60, 1, cancel=cancel)
    assert time.monotonic() - t0 < 3
    assert not res.ok and res.error == "aborted by request"


def test_miniswe_cancel_returns_aborted_by_request(tmp_path, bus, cfg):
    import threading
    import time
    py = tmp_path / "sleepy"
    py.write_text("#!/bin/bash\nsleep 30\n")
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    work = tmp_path / "work"
    work.mkdir()
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    t0 = time.monotonic()
    res = MiniSweHands(bus, tmp_path / "runs", cfg.models, python=str(py)).run(
        _brief(), work, "qwen3-coder", "http://gw", 60, 2, cancel=cancel)
    assert time.monotonic() - t0 < 3
    assert not res.ok and res.error == "aborted by request"


CACHE_VARS = ("MAVEN_USER_HOME", "MAVEN_ARGS", "GRADLE_USER_HOME", "PIP_CACHE_DIR")


def _fake_real_home(tmp_path, monkeypatch):
    real = tmp_path / "realhome"
    real.mkdir()
    monkeypatch.setenv("HOME", str(real))
    for k in CACHE_VARS:
        monkeypatch.delenv(k, raising=False)
    return real


def test_build_cache_env_values_and_passthrough(tmp_path, monkeypatch):
    from autominds.hands.base import build_cache_env
    for k in CACHE_VARS:
        monkeypatch.delenv(k, raising=False)
    real = tmp_path / "rh"
    assert build_cache_env(real) == {
        "MAVEN_USER_HOME": str(real / ".m2"),
        "MAVEN_ARGS": f"-Dmaven.repo.local={real / '.m2' / 'repository'}",
        "GRADLE_USER_HOME": str(real / ".gradle"),
        "PIP_CACHE_DIR": str(real / ".cache" / "pip"),
    }
    monkeypatch.setenv("HOME", str(real))
    assert build_cache_env()["GRADLE_USER_HOME"] == str(real / ".gradle")
    monkeypatch.setenv("PIP_CACHE_DIR", "/custom/pip")
    assert build_cache_env(real)["PIP_CACHE_DIR"] == "/custom/pip"


def test_opencode_env_shares_build_caches(tmp_path, bus, cfg, monkeypatch):
    real = _fake_real_home(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    _run(tmp_path, bus, cfg, monkeypatch)
    env = json.loads((tmp_path / "runs/run-1/hands/dump.json").read_text())["env"]
    assert env["MAVEN_USER_HOME"] == str(real / ".m2")
    assert env["MAVEN_ARGS"] == f"-Dmaven.repo.local={real / '.m2' / 'repository'}"
    assert env["GRADLE_USER_HOME"] == str(real / ".gradle")
    assert env["PIP_CACHE_DIR"] == str(real / ".cache" / "pip")
    assert env["HOME"] == str(tmp_path / "runs/run-1/hands/home")
    assert "OPENROUTER_API_KEY" not in env


def test_opencode_env_passes_through_preset_maven_home(tmp_path, bus, cfg, monkeypatch):
    _fake_real_home(tmp_path, monkeypatch)
    monkeypatch.setenv("MAVEN_USER_HOME", "/preset/m2")
    _run(tmp_path, bus, cfg, monkeypatch)
    env = json.loads((tmp_path / "runs/run-1/hands/dump.json").read_text())["env"]
    assert env["MAVEN_USER_HOME"] == "/preset/m2"


def test_miniswe_env_shares_build_caches(tmp_path, bus, cfg, monkeypatch):
    real = _fake_real_home(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    fake = REPO / "tests" / "fixtures" / "fake_miniswe.py"
    py = tmp_path / "fakepy"
    py.write_text(f"#!{sys.executable}\nimport runpy, sys\n"
                  f"sys.argv = [{str(fake)!r}] + sys.argv[1:]\n"
                  f"runpy.run_path({str(fake)!r}, run_name='__main__')\n")
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    work = tmp_path / "work"
    work.mkdir()
    MiniSweHands(bus, tmp_path / "runs", cfg.models, python=str(py)).run(
        _brief(), work, "qwen3-coder", "http://gw", 30, 1)
    env = json.loads((tmp_path / "runs/run-1/hands/dump.json").read_text())["env"]
    assert env["MAVEN_USER_HOME"] == str(real / ".m2")
    assert env["PIP_CACHE_DIR"] == str(real / ".cache" / "pip")
    assert env["HOME"] == str(tmp_path / "runs/run-1/hands/home")
    assert "OPENROUTER_API_KEY" not in env


def test_child_env_drops_the_factory_venv_from_path(tmp_path, monkeypatch):
    """A1-I3: the agent's `python`/`pytest` resolve to the repo's, never the factory's."""
    from autominds.hands.base import child_env
    venv = tmp_path / "factory-venv"
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))
    monkeypatch.setenv("PATH", f"{venv / 'bin'}:/usr/bin:/bin")
    env = child_env({"X": "1"})
    assert env["PATH"] == "/usr/bin:/bin" and "VIRTUAL_ENV" not in env and env["X"] == "1"
