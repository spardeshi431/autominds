import json

import pytest
from pydantic import ValidationError

from autominds.artifacts import Ambiguity, Spec
from autominds.stations.analyst import run_analyst, update_spec


def make_spec(**kw):
    d = dict(summary="todo api",
             acceptance=[dict(id="AC-1", text="GET /api/todos lists todos")],
             contract=[dict(id="C-1", kind="route", value="/api/todos", ac=["AC-1"])])
    d.update(kw)
    return Spec.model_validate(d)


class FakeHuman:
    def __init__(self):
        self.calls = []

    def ask(self, run_id, agent, question, options, default):
        self.calls.append((run_id, agent, question, options, default))
        return default


def test_analyst_writes_spec_and_contract(ctx_factory):
    ctx = ctx_factory({"analyst": [make_spec()]})
    spec = run_analyst(ctx, "Build /api/todos", "ctx")
    assert "/api/todos" in ctx.read_artifact("contract.json")
    assert "AC-1" in ctx.read_artifact("spec.md")
    assert Spec.model_validate_json(ctx.read_artifact("spec.json")) == spec
    assert ctx.llm.calls[0]["prompt_name"] == "analyst"
    prompt = ctx.llm.calls[0]["messages"][0]["content"]
    assert "Build /api/todos" in prompt and "acceptance" in prompt


def test_analyst_blocking_ambiguity_uses_human_default(ctx_factory):
    amb = [Ambiguity(question="Which DB?", blocking=True, default="sqlite", options=["sqlite", "pg"]),
           Ambiguity(question="Page size?", blocking=False, default="20")]
    ctx = ctx_factory({"analyst": [make_spec(ambiguities=amb)]})
    ctx.human = FakeHuman()
    spec = run_analyst(ctx, "p", "c")
    assert "Which DB? → sqlite" in spec.assumptions
    assert "Page size? → 20" in spec.assumptions
    assert len(ctx.human.calls) == 1
    assert ctx.human.calls[0] == ("run-test", "analyst", "Which DB?", ["sqlite", "pg"], "sqlite")
    assert len(ctx.db.query("SELECT 1 FROM events WHERE type='decision'")) == 2


def test_analyst_blocking_without_human_uses_default(ctx_factory):
    amb = [Ambiguity(question="Which DB?", blocking=True, default="sqlite")]
    ctx = ctx_factory({"analyst": [make_spec(ambiguities=amb)]})
    assert "Which DB? → sqlite" in run_analyst(ctx, "p", "c").assumptions


def test_bad_ac_id_rejected():
    with pytest.raises(ValidationError):
        make_spec(acceptance=[dict(id="AC1", text="x")])
    with pytest.raises(ValidationError):
        make_spec(contract=[dict(id="X-1", kind="route", value="/a")])


def test_update_spec_bumps_version_and_writes_v2(ctx_factory):
    changed = make_spec(version=99, acceptance=[
        dict(id="AC-1", text="GET /api/todos lists todos", status="changed"),
        dict(id="AC-2", text="DELETE works", status="added")])
    ctx = ctx_factory({"analyst": [changed]})
    new = update_spec(ctx, make_spec(), "add delete")
    assert new.version == 2
    assert json.loads(ctx.read_artifact("spec_v2.json"))["version"] == 2
    assert "AC-2" in ctx.read_artifact("spec.md")
    assert "/api/todos" in ctx.read_artifact("contract.json")
    assert ctx.llm.calls[0]["prompt_name"] == "analyst_change"
    prompt = ctx.llm.calls[0]["messages"][0]["content"]
    assert "add delete" in prompt


@pytest.mark.parametrize("name, kw", [
    ("analyst", dict(problem="p", context_md="c", schema="{}")),
    ("analyst_change", dict(spec_json="{}", change_request="cr", schema="{}")),
])
def test_analyst_prompts_ask_for_testable_acs(name, kw):
    from autominds.prompts import render
    text = render(name, **kw)
    assert "exact status code" in text and "No project-wide criteria" in text
    # node-notes-app: "existing tests pass under CI=1 npx vitest run" became an AC, and its
    # coverage task wrote a test asserting process.env.CI
    assert '"existing tests pass", "other endpoints keep working"' in text
    assert "the gate runs the whole test suite after every task" in text


def test_analyst_drops_contract_names_that_exist_only_in_test_files(ctx_factory):
    """A helper the analyst saw in the existing tests is not an API: the gate never finds it in
    code and would fail every attempt of the task that owns it."""
    ctx = ctx_factory({"analyst": [make_spec(contract=[
        {"id": "C-1", "kind": "route", "value": "/api/todos", "ac": ["AC-1"]},
        {"id": "C-2", "kind": "symbol", "value": "do", "detail": "test helper", "ac": ["AC-1"]},
        {"id": "C-3", "kind": "symbol", "value": "add", "ac": ["AC-1"]}])]}, repo="pyrepo")
    (ctx.workdir / "tests" / "helpers_test.py").write_text("def do(x):\n    return x\n")
    ctx.git._must("add -A")
    spec = run_analyst(ctx, "Build /api/todos", "ctx")
    assert [c.id for c in spec.contract] == ["C-1", "C-3"]
    assert any("C-2" in a for a in spec.assumptions)
    assert "C-2" not in ctx.read_artifact("contract.json")
