import json

import pytest

from autominds.artifacts import AcceptanceCriterion, ContractItem, PlanTask, Spec
from autominds.hands.brief import build_brief
from autominds.stations.standards import SkillDoc
from autominds.workspace.repomap import FileEntry, RepoMap


def _spec():
    return Spec(
        summary="s",
        acceptance=[AcceptanceCriterion(id="AC-1", text="login works"),
                    AcceptanceCriterion(id="AC-2", text="other")],
        contract=[ContractItem(id="C-1", kind="route", value="/login"),
                  ContractItem(id="C-2", kind="route", value="/x")])


def _task(**kw):
    base = dict(id=3, title="Add login page UI", kind="feature", goal="build login",
                acceptance=["AC-1", "AC-9"], contract_items=["C-1"], files=["big.py"],
                tests_to_add=["t"])
    return PlanTask(**{**base, **kw})


def _map():
    return RepoMap(files=[FileEntry(path="login.py", lang="py", lines=10, symbols=["login", "Form"])])


def test_brief_trims_files_and_failure(ctx_factory):
    ctx = ctx_factory()
    ctx.workdir.mkdir(parents=True)
    (ctx.workdir / "big.py").write_text("\n".join(f"line{i}" for i in range(1000)))
    b = build_brief(ctx, _task(), _spec(), _map(), failure="x" * 4000 + "y" * 6000,
                    review_items=["fix naming"])
    assert len(b.files["big.py"].splitlines()) == 400
    assert b.failure == "y" * 6000
    assert b.acceptance == ["AC-1: login works"]
    assert [c.id for c in b.contract] == ["C-1"]
    assert b.repo_map_excerpt == "login.py (py, 10 lines): login, Form"
    assert len(b.standards_rules) == 10  # default standards, first 10
    text = b.render()
    assert "line399" in text and "line400" not in text
    assert "fix naming" in text and "NEVER touch git" in text
    assert "at least one NEW test" in text  # A2-M8: the gate requires the test count to grow


def test_brief_total_file_budget_and_missing_files(ctx_factory):
    ctx = ctx_factory()
    ctx.workdir.mkdir(parents=True)
    for n in "abc":
        (ctx.workdir / f"{n}.py").write_text("x" * 30_000)
    b = build_brief(ctx, _task(files=["a.py", "nope.py", "b.py", "c.py"]), _spec(), _map())
    assert list(b.files) == ["a.py", "b.py"]
    assert len(b.files["a.py"]) == 30_000 and len(b.files["b.py"]) == 10_000


def test_brief_includes_matching_skills(ctx_factory):
    ctx = ctx_factory()
    ctx.write_artifact("skills_index.json", json.dumps([
        SkillDoc(topic="ui", title="UI guide", path="/x/ui.md").model_dump(),
        SkillDoc(topic="db", title="DB guide", path="/x/db.md").model_dump()]))
    ctx.write_artifact("commands.json", json.dumps({"stack": "py", "test": "pytest -q"}))
    ctx.write_artifact("standards_checklist.md", "intro\n- one\n* two\n3. three\n")
    b = build_brief(ctx, _task(), _spec(), _map())
    assert [s.topic for s in b.skills] == ["ui"]
    assert b.test_cmd == "pytest -q"
    assert b.standards_rules == ["one", "two", "three"]
    assert "UI guide" in b.render() and "`pytest -q`" in b.render()


def test_brief_keeps_the_developer_inside_the_repo(ctx_factory):
    from autominds.prompts import render
    from autominds.hands.brief import TaskBrief
    text = render("developer_brief", b=TaskBrief(run_id="r", task_id=1, title="t", goal="g", acceptance=[], contract=[],
                   files={}, repo_map_excerpt="", standards_rules=[], skills=[], failure=None,
                   test_cmd=None))
    assert "Work ONLY inside this repository" in text
    assert "do not investigate the factory" in text


@pytest.mark.parametrize("factory_cmd, developer_cmd", [
    ("go test ./... -json", "go test ./..."),
    ("go test -json -count=1 ./...", "go test -count=1 ./..."),
    (".venv/bin/python -m pytest -q --junitxml=.autominds/junit.xml",
     ".venv/bin/python -m pytest -q --junitxml=.autominds/junit.xml"),
])
def test_brief_gives_the_developer_a_readable_test_command(ctx_factory, factory_cmd, developer_cmd):
    """The gate parses `go test -json`; the developer reads the output, and JSON events cost it
    tokens and hide the failures."""
    ctx = ctx_factory()
    ctx.write_artifact("commands.json", json.dumps({"stack": "go", "test": factory_cmd}))
    assert build_brief(ctx, _task(), _spec(), _map()).test_cmd == developer_cmd


def _brief(**kw):
    from autominds.hands.brief import TaskBrief
    return TaskBrief(run_id="r", task_id=1, title="t", goal="g", acceptance=[], contract=[],
                     files={}, repo_map_excerpt="", standards_rules=[], skills=[], failure=None,
                     test_cmd=None, **kw)


def test_ui_rules_found_once_per_package(tmp_path):
    from autominds.hands.brief import ui_rules
    for rel in ("node_modules/@kit/ui/agents/llms.txt",
                "apps/web/node_modules/@kit/ui/agents/llms.txt",
                "apps/web/node_modules/plainkit/agents/llms.txt",
                "node_modules/@kit/other/README.md"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("rules")
    assert ui_rules(tmp_path) == ["node_modules/@kit/ui/agents/llms.txt",
                                  "apps/web/node_modules/plainkit/agents/llms.txt"]
    assert ui_rules(tmp_path / "missing") == []


def test_brief_points_at_ui_kit_rules_only_when_found():
    from autominds.prompts import render
    text = render("developer_brief", b=_brief(ui_rules=["node_modules/@kit/ui/agents/llms.txt"]))
    assert "`node_modules/@kit/ui/agents/llms.txt`" in text and "never restyle them" in text
    assert "UI kit" not in render("developer_brief", b=_brief())
    assert "factory-logs/" in text  # the factory's own records are off limits
