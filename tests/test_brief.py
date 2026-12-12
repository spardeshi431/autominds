import json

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
    for n in "de":
        (ctx.workdir / f"{n}.py").write_text("y" * 100)
    b = build_brief(ctx, _task(files=["d.py", "nope.py", "a.py", "b.py", "e.py"]), _spec(), _map())
    # the hands read files themselves: a few, within MAX_FILES_CHARS, the rest by name
    assert list(b.files) == ["d.py", "a.py"]
    assert len(b.files["a.py"]) == 12_000 - 100
    assert b.other_files == ["b.py", "e.py"]
    text = b.render()
    assert "## Other files you will likely change (read them yourself)\n- b.py\n- e.py" in text
    assert sum(len(t) for t in b.files.values()) <= 12_000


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


def test_brief_carries_repo_rules_commands_and_requirements(ctx_factory):
    ctx = ctx_factory()
    ctx.write_artifact("repo_rules.json", json.dumps(
        [{"text": f"rule {i} must hold", "source": "CLAUDE.md"} for i in range(15)]))
    ctx.write_artifact("standards_checklist.md", "# Standards checklist\n\n## Repo rules (verbatim "
                       "from the repo's own docs; never break these)\n1. [CLAUDE.md] rule 0 must "
                       "hold\n\n## Defaults\n2. Keep it small.\n")
    ctx.write_artifact("commands.json", json.dumps({
        "stack": "go", "test": "go test ./...", "lint": "go vet ./...",
        "run": "go run ./cmd/x serve",
        "components": [{"stack": "node", "dir": "web", "test": "cd web && npm test"}]}))
    spec = Spec(summary="s", acceptance=[AcceptanceCriterion(id="AC-1", text="page lists items")],
                contract=[], assumptions=["UI or API? → both"],
                requirements=[dict(id="R-1", text="a web page", ac=["AC-1"], surface="frontend",
                                   verify="http_probe"),
                              dict(id="R-2", text="other", ac=["AC-1"])])
    b = build_brief(ctx, _task(acceptance=["AC-1"], new_files=["web/index.html"]), spec, _map())
    assert len(b.repo_rules) == 15  # every invariant, beyond MAX_RULES
    assert b.standards_rules == ["Keep it small."]  # repo rules are not repeated
    assert b.commands == {"lint": "go vet ./...", "run": "go run ./cmd/x serve",
                          "test (web)": "cd web && npm test"}
    assert b.requirements[0] == "R-1 [ui; verify: http_probe]: a web page"
    assert b.decisions == ["UI or API? → both"] and b.new_files == ["web/index.html"]
    text = b.render()
    assert "- [CLAUDE.md] rule 14 must hold" in text and "- run: `go run ./cmd/x serve`" in text
    assert "web/index.html" in text and "UI or API? → both" in text
    assert b.to_json()["repo_rules"][0] == "[CLAUDE.md] rule 0 must hold"


def test_brief_json_and_render_unchanged_without_new_fields(ctx_factory):
    ctx = ctx_factory()
    ctx.write_artifact("commands.json", json.dumps({"stack": "py", "test": "pytest -q"}))
    b = build_brief(ctx, _task(files=[]), _spec(), _map())
    assert set(b.to_json()) == {"run_id", "task_id", "title", "goal", "acceptance", "contract",
                                "files", "repo_map_excerpt", "standards_rules", "skills",
                                "test_cmd", "failure", "review_items"}
    assert "## Commands" not in b.render() and "## Repo rules" not in b.render()
