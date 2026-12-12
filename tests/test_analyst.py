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
    amb = [Ambiguity(question="Which DB?", blocking=True, default="sqlite", options=["sqlite", "pg"],
                     critical="unclear_goal"),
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


def test_technical_choice_is_never_asked_even_if_marked_blocking(ctx_factory):
    amb = [Ambiguity(question="RS256 or HS256?", blocking=True, default="RS256",
                     options=["RS256", "HS256"])]  # blocking, but no critical reason given
    ctx = ctx_factory({"analyst": [make_spec(ambiguities=amb)]})
    ctx.human = FakeHuman()
    spec = run_analyst(ctx, "p", "c")
    assert ctx.human.calls == [] and "RS256 or HS256? → RS256" in spec.assumptions
    ev = ctx.db.one("SELECT payload_json FROM events WHERE type='decision'")
    assert json.loads(ev["payload_json"])["how"] == "default used: not critical"


def test_only_max_questions_critical_points_are_asked(ctx_factory):
    amb = [Ambiguity(question=f"Q{i}?", blocking=True, default="d", critical="contradiction")
           for i in range(3)]
    ctx = ctx_factory({"analyst": [make_spec(ambiguities=amb)]})
    ctx.human = FakeHuman()
    spec = run_analyst(ctx, "p", "c")
    assert [c[2] for c in ctx.human.calls] == ["Q0?"]  # default limit: 1 per run
    assert {"Q1? → d", "Q2? → d"} <= set(spec.assumptions)


def test_max_questions_zero_never_asks(ctx_factory):
    amb = [Ambiguity(question="Which product?", blocking=True, default="api",
                     critical="unclear_goal")]
    ctx = ctx_factory({"analyst": [make_spec(ambiguities=amb)]})
    ctx.cfg.factory.limits.max_questions = 0
    ctx.human = FakeHuman()
    assert "Which product? → api" in run_analyst(ctx, "p", "c").assumptions
    assert ctx.human.calls == []


@pytest.mark.parametrize("name, kw", [
    ("analyst", dict(problem="p", context_md="c", schema="{}")),
    ("analyst_change", dict(spec_json="{}", change_request="cr", schema="{}")),
])
def test_analyst_prompts_ask_for_testable_acs(name, kw):
    from autominds.prompts import render
    text = render(name, **kw)
    assert "exact status code" in text and "No project-wide criteria" in text
