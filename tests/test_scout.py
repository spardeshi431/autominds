import json
import sys
from pathlib import Path

import pytest

from autominds.stations import scout
from autominds.stations.scout import run_scout
from autominds.workspace.detect import Commands
from tests.conftest import FIXTURES, make_git_repo


@pytest.fixture
def fake_detect(monkeypatch):
    def detect(repo: Path) -> Commands:
        return Commands(
            stack="python", install=None,
            test=f"{sys.executable} -m pytest -q --junitxml=.autominds/junit.xml",
            test_report=".autominds/junit.xml",
        )

    monkeypatch.setattr(scout, "detect_commands", detect)


def test_scout_on_python_fixture(ctx_factory, fake_detect, tmp_path):
    url = make_git_repo(FIXTURES / "pyrepo", tmp_path / "src")
    ctx = ctx_factory({"scout": ["ctx"]})
    res = run_scout(ctx, url)
    assert res.commands.stack == "python"
    assert not res.greenfield
    assert res.baseline.passed == 2
    for name in ("context.md", "commands.json", "baseline.json", "repo_map.json"):
        assert (ctx.art_dir / name).exists()
    assert ctx.read_artifact("context.md") == "ctx"
    row = ctx.db.one("SELECT * FROM test_runs WHERE run_id=?", (ctx.run_id,))
    assert row["phase"] == "baseline" and row["task_id"] is None and row["passed"] == 2
    assert json.loads(row["failing_json"]) == []
    art = ctx.db.one("SELECT * FROM artifacts WHERE name='context.md'")
    assert art["kind"] == "md"
    assert ctx.db.one("SELECT 1 FROM events WHERE type='artifact.written'")
    agents = {r["agent"] for r in ctx.db.query("SELECT agent FROM tool_commands")}
    assert "scout" in agents
    assert ctx.db.one("SELECT status FROM agent_state WHERE agent='scout'")["status"] == "idle"
    exclude = (ctx.workdir / ".git" / "info" / "exclude").read_text()
    assert ".autominds/" in exclude


def test_scout_asks_llm_when_no_test_command(ctx_factory, tmp_path):
    src = tmp_path / "raw"
    src.mkdir()
    (src / "main.sh").write_text("echo hi\n")
    (src / "README.md").write_text("# tool\nRun bash test.sh\n")
    url = make_git_repo(src, tmp_path / "rawrepo")
    ctx = ctx_factory({"scout": [Commands(stack="shell", test="bash test.sh"), "summary"]})
    res = run_scout(ctx, url)
    assert res.commands.test == "bash test.sh"
    assert [c["kind"] for c in ctx.llm.calls] == ["json", "text"]
    assert [c["prompt_name"] for c in ctx.llm.calls] == ["scout_commands", "scout_summary"]
    assert res.baseline is not None and res.baseline.failed >= 1


def test_scout_empty_repo_is_greenfield(ctx_factory):
    ctx = ctx_factory({"scout": ["empty"]})
    res = run_scout(ctx, None)
    assert res.greenfield
    assert res.baseline is None
    assert (ctx.art_dir / "baseline.json").read_text() == "null"
    assert ctx.db.one("SELECT 1 FROM test_runs") is None


def test_scout_install_failure_emits_error_and_continues(ctx_factory, monkeypatch, tmp_path):
    def detect(repo):
        return Commands(stack="python", install="exit 3",
                        test=f"{sys.executable} -m pytest -q", test_report=None)

    monkeypatch.setattr(scout, "detect_commands", detect)
    url = make_git_repo(FIXTURES / "pyrepo", tmp_path / "src")
    ctx = ctx_factory({"scout": ["ctx"]})
    res = run_scout(ctx, url)
    assert res.baseline.passed == 2
    err = ctx.db.one("SELECT actor FROM events WHERE type='error'")
    assert err["actor"] == "scout"


def test_scout_survives_invalid_commands_json(ctx_factory, tmp_path):
    src = tmp_path / "raw"
    src.mkdir()
    (src / "main.sh").write_text("echo hi\n")
    url = make_git_repo(src, tmp_path / "rawrepo")
    ctx = ctx_factory({"scout": ["not json at all", "summary"]})
    res = run_scout(ctx, url)
    assert res.baseline is None
    assert res.commands.test is None
    assert ctx.db.one("SELECT 1 FROM events WHERE type='error' AND actor='scout'")


def test_scout_rejects_unsafe_test_report(ctx_factory, tmp_path):
    src = tmp_path / "raw"
    src.mkdir()
    (src / "main.sh").write_text("echo hi\n")
    url = make_git_repo(src, tmp_path / "rawrepo")
    cmds = Commands(stack="shell", test="true", test_report="/etc/*")
    ctx = ctx_factory({"scout": [cmds, "summary"]})
    res = run_scout(ctx, url)
    assert res.commands.test_report is None
    assert ctx.db.one("SELECT 1 FROM events WHERE type='decision' AND actor='scout'")


def test_scout_baseline_runs_on_the_target_branch(ctx_factory, fake_detect, tmp_path):
    """A2-T12a: a non-default target's own tests are the baseline, not the default branch's."""
    import subprocess
    url = make_git_repo(FIXTURES / "pyrepo", tmp_path / "src")
    ident = ["-c", "user.name=F", "-c", "user.email=f@local"]
    subprocess.run(["git", "checkout", "-q", "-b", "release"], cwd=url, check=True)
    (Path(url) / "tests" / "test_extra.py").write_text("def test_extra():\n    assert True\n")
    subprocess.run(["git", "add", "-A"], cwd=url, check=True)
    subprocess.run(["git", *ident, "commit", "-q", "-m", "extra"], cwd=url, check=True)
    subprocess.run(["git", "checkout", "-q", "main"], cwd=url, check=True)
    ctx = ctx_factory({"scout": ["ctx"]})
    res = run_scout(ctx, url, target="release")
    assert res.baseline.passed == 3
    assert ctx.git.current_branch() == "release"
    release = subprocess.run(["git", "rev-parse", "release"], cwd=url, capture_output=True,
                             text=True, check=True).stdout.strip()
    assert json.loads(ctx.read_artifact("start.json")) == {"sha": release, "branch": "release"}


def test_scout_drops_checks_that_fail_before_any_change(ctx_factory, monkeypatch, tmp_path):
    def detect(repo: Path) -> Commands:
        return Commands(stack="python", test=f"{sys.executable} -m pytest -q",
                        typecheck="echo broken-types; false", setup="echo no-db; false")

    monkeypatch.setattr(scout, "detect_commands", detect)
    url = make_git_repo(FIXTURES / "pyrepo", tmp_path / "src")
    ctx = ctx_factory({"scout": ["ctx"]})
    res = run_scout(ctx, url)
    assert res.commands.typecheck is None and res.commands.setup is None
    saved = Commands.model_validate_json(ctx.read_artifact("commands.json"))
    assert saved.typecheck is None and saved.setup is None
    texts = [e["summary"] for e in ctx.db.query("SELECT summary FROM events")]
    assert any("type check fails before any change" in t for t in texts)
    assert any("database setup failed before any change" in t for t in texts)


def test_scout_keeps_checks_that_pass(ctx_factory, monkeypatch, tmp_path):
    def detect(repo: Path) -> Commands:
        return Commands(stack="python", test=f"{sys.executable} -m pytest -q",
                        typecheck="true", setup="true")

    monkeypatch.setattr(scout, "detect_commands", detect)
    url = make_git_repo(FIXTURES / "pyrepo", tmp_path / "src")
    res = run_scout(ctx_factory({"scout": ["ctx"]}), url)
    assert res.commands.typecheck == "true" and res.commands.setup == "true"


def test_scout_starts_postgres_before_install(ctx_factory, monkeypatch, tmp_path):
    def detect(repo: Path) -> Commands:
        return Commands(stack="python", install='test -n "$DATABASE_URL"',
                        test=f"{sys.executable} -m pytest -q", services=["postgres"])

    started = []

    def fake_start(shell, run_id, agent, image, suffix=""):
        started.append(image)
        return {"DATABASE_URL": "postgresql://u:p@127.0.0.1:5999/app", "PGPORT": "5999"}

    monkeypatch.setattr(scout, "detect_commands", detect)
    monkeypatch.setattr(scout, "start_postgres", fake_start)
    url = make_git_repo(FIXTURES / "pyrepo", tmp_path / "src")
    ctx = ctx_factory({"scout": ["ctx"]})
    run_scout(ctx, url)
    assert started == [ctx.cfg.factory.postgres_image]
    install = ctx.db.one("SELECT exit_code FROM tool_commands WHERE cmd LIKE 'test -n%'")
    assert install["exit_code"] == 0  # the install already saw the database
    scout.resume_services(ctx, Commands(stack="python", services=["postgres"]))
    assert len(started) == 1  # already running in this process


def test_scout_goes_on_when_postgres_cannot_start(ctx_factory, monkeypatch, tmp_path):
    def detect(repo: Path) -> Commands:
        return Commands(stack="python", test=f"{sys.executable} -m pytest -q",
                        services=["postgres"])

    def fail(*a, **k):
        raise scout.ServiceError("docker is not installed")

    monkeypatch.setattr(scout, "detect_commands", detect)
    monkeypatch.setattr(scout, "start_postgres", fail)
    url = make_git_repo(FIXTURES / "pyrepo", tmp_path / "src")
    ctx = ctx_factory({"scout": ["ctx"]})
    res = run_scout(ctx, url)
    assert res.baseline.passed == 2 and ctx.shell.repo_env == {}
    assert ctx.db.one("SELECT 1 FROM events WHERE summary LIKE 'postgres needed but not started%'")
