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
    context = ctx.read_artifact("context.md")
    assert context.startswith("# Repo context")
    for section in ("Stack & entrypoints", "How to build/test/run/lint",
                    "Existing features/commands", "Repo rules & invariants", "Key modules",
                    "Docs summary"):
        assert f"## {section}" in context
    assert "## Key modules & overview\nctx" in context
    for name in ("repo_rules.md", "repo_rules.json", "repo_docs.json"):
        assert (ctx.art_dir / name).exists()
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


def test_scout_reads_agent_docs_and_keeps_invariants(ctx_factory, fake_detect, tmp_path):
    """The repo's own rules (CLAUDE.md, requirements, docs) reach context.md verbatim, even when
    the model's overview is huge, and are saved as repo_rules.md / repo_rules.json."""
    src = tmp_path / "raw"
    (src / "docs").mkdir(parents=True)
    (src / "calc").mkdir()
    (src / "calc" / "__init__.py").write_text("")
    (src / "calc" / "ops.py").write_text("def add(a, b):\n    return a + b\n")
    (src / "tests").mkdir()
    (src / "tests" / "test_ops.py").write_text(
        "from calc.ops import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    (src / "CLAUDE.md").write_text("# calc\n\n* Standard library only; no network code "
                                   "anywhere.\n* Run tests with pytest.\n")
    (src / "requirement.md").write_text("# Reqs\n\n| FR-1 | The tool MUST NOT write to "
                                        "stdin. |\n")
    (src / "docs" / "design.md").write_text("# Design\n## Storage\nA JSON file.\n")
    (src / "README.md").write_text("# calc\n" + "Background. " * 2000 + "\n")
    url = make_git_repo(src, tmp_path / "repo")
    ctx = ctx_factory({"scout": ["overview " * 3000]})
    run_scout(ctx, url)
    context = ctx.read_artifact("context.md")
    assert len(context) <= 12_500
    assert "[CLAUDE.md] Standard library only; no network code anywhere." in context
    assert "[requirement.md] FR-1: The tool MUST NOT write to stdin." in context
    assert "`docs/design.md`" in context or "(omitted for space)" in context
    rules = json.loads(ctx.read_artifact("repo_rules.json"))
    assert {"text": "Standard library only; no network code anywhere.",
            "source": "CLAUDE.md"} in rules
    assert "no network code" in ctx.read_artifact("repo_rules.md")
    prompt = ctx.llm.calls[-1]["messages"][0]["content"]
    assert "Run tests with pytest." in prompt  # the agent docs reach the summary model whole
    assert "Background. " * 1500 in prompt  # the README is no longer cut at 4000 chars


def test_refresh_commands_picks_up_a_new_run_command(ctx_factory, tmp_path, monkeypatch):
    from autominds.stations.scout import refresh_commands
    ctx = ctx_factory()
    ctx.workdir.mkdir(parents=True)
    current = Commands(stack="go", test="go test ./...")
    found = Commands(stack="go", test="go test ./... -json", run="go run ./cmd/x serve",
                     lint="go vet ./...", port=9090)
    monkeypatch.setattr(scout, "detect_commands", lambda repo: found)
    updated = refresh_commands(ctx, current, task_id=2)
    assert updated.run == "go run ./cmd/x serve" and updated.lint == "go vet ./..."
    assert updated.test == "go test ./..." and updated.port == 9090  # the test command stays
    assert Commands.model_validate_json(ctx.read_artifact("commands.json")) == updated
    assert refresh_commands(ctx, updated, task_id=3) is None  # nothing new
    other = Commands(stack="shell", test="bash t.sh")  # the model's tooling is left alone
    assert refresh_commands(ctx, other) is None
