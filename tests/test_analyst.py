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


# ---------------------------------------------------------------- requirements and asks

def test_requirement_must_map_to_an_active_ac():
    with pytest.raises(ValidationError, match="R-1.*no acceptance criterion"):
        make_spec(requirements=[dict(id="R-1", text="an interactive web UI")])
    with pytest.raises(ValidationError, match="AC-9"):
        make_spec(requirements=[dict(id="R-1", text="UI", ac=["AC-9"])])
    removed = [dict(id="AC-1", text="x", status="removed"), dict(id="AC-2", text="y")]
    with pytest.raises(ValidationError, match="AC-1"):
        make_spec(acceptance=removed, requirements=[dict(id="R-1", text="UI", ac=["AC-1"])])
    with pytest.raises(ValidationError, match="unknown ask A-7"):
        make_spec(asks=[dict(id="A-1", text="x")],
                  requirements=[dict(id="R-1", text="x", ac=["AC-1"], asks=["A-7"])])
    ok = make_spec(requirements=[dict(id="R-1", text="list todos", ac=["AC-1"])])
    assert "R-1" in ok.to_markdown()


def test_spec_without_requirements_still_loads():
    spec = make_spec()  # specs written before requirements, asks and conflicts existed
    assert spec.requirements == [] and spec.asks == [] and spec.conflicts == []


def test_requirement_surface_and_verify_default_and_normalise():
    from autominds.artifacts import Requirement
    r = Requirement(id="R-1", text="x", ac=["AC-1"])
    assert (r.surface, r.verify, r.asks) == ("other", "", [])
    r = Requirement(id="R-1", text="x", surface="Frontend", verify="HTTP probe")
    assert (r.surface, r.verify) == ("ui", "http_probe")
    assert Requirement(id="R-1", text="x", surface="API").surface == "http_api"
    assert Requirement(id="R-1", text="x", surface="ml-model").surface == "ml_model"  # extendable


def test_analyst_schema_requires_asks_and_requirements(ctx_factory):
    from autominds.artifacts import AnalystSpec
    with pytest.raises(ValidationError):
        AnalystSpec.model_validate(make_spec().model_dump())
    ctx = ctx_factory({"analyst": [make_spec()]})
    run_analyst(ctx, "p", "c")
    assert ctx.llm.calls[0]["schema"] is AnalystSpec
    prompt = ctx.llm.calls[0]["messages"][0]["content"]
    assert "requirements" in prompt and "`asks`" in prompt and "`surface`" in prompt


def _req(rid, text, acs, surface, asks, verify="unit_test"):
    return dict(id=rid, text=text, ac=acs, surface=surface, verify=verify, asks=asks)


# one complete spec per kind of work: none of them should trigger a re-prompt
KINDS = {
    "backend": ("Add a POST /api/orders endpoint that validates the quantity and stores the order.",
                dict(asks=[dict(id="A-1", text="POST /api/orders endpoint"),
                           dict(id="A-2", text="validates the quantity and stores the order")],
                     acceptance=[dict(id="AC-1", text="POST /api/orders with quantity 2 returns "
                                      "201 and stores the order"),
                                 dict(id="AC-2", text="POST /api/orders with quantity 0 returns "
                                      "422 (validates quantity)")],
                     contract=[dict(id="C-1", kind="route", value="/api/orders",
                                    ac=["AC-1", "AC-2"])],
                     requirements=[_req("R-1", "POST /api/orders validates the quantity and "
                                        "stores the order", ["AC-1", "AC-2"], "http_api",
                                        ["A-1", "A-2"], "http_probe")])),
    "ui": ("Build a responsive dashboard page showing the open orders with a search box.",
           dict(asks=[dict(id="A-1", text="responsive dashboard page showing the open orders"),
                      dict(id="A-2", text="a search box")],
                acceptance=[dict(id="AC-1", text="GET / returns an HTML dashboard page listing "
                                 "open orders, with a responsive viewport meta tag"),
                            dict(id="AC-2", text="typing in the search box shows only matching "
                                 "orders")],
                contract=[],
                requirements=[_req("R-1", "responsive dashboard page showing open orders",
                                   ["AC-1"], "ui", ["A-1"], "http_probe"),
                              _req("R-2", "search box", ["AC-2"], "ui", ["A-2"])])),
    "cli": ("Add an `export` subcommand that writes all items as CSV to stdout.",
            dict(asks=[dict(id="A-1", text="`export` subcommand that writes all items as CSV "
                            "to stdout")],
                 acceptance=[dict(id="AC-1", text="`tool export` prints a CSV header and one row "
                                  "per item to stdout and exits 0")],
                 contract=[dict(id="C-1", kind="other", value="export", ac=["AC-1"])],
                 requirements=[_req("R-1", "export subcommand writing items as CSV to stdout",
                                    ["AC-1"], "cli", ["A-1"], "cli_run")])),
    "bugfix": ("Fix the crash when parsing an empty config file.",
               dict(asks=[dict(id="A-1", text="Fix the crash when parsing an empty config file")],
                    acceptance=[dict(id="AC-1", text="parsing an empty config file returns the "
                                     "default config instead of a crash")],
                    contract=[],
                    requirements=[_req("R-1", "no crash when parsing an empty config file",
                                       ["AC-1"], "library", ["A-1"])])),
}


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_complete_specs_pass_the_coverage_check(kind):
    from autominds.stations.analyst import coverage_issues
    problem, spec = KINDS[kind]
    assert coverage_issues(problem, make_spec(summary=kind, **spec)) == []


@pytest.mark.parametrize("kind, drop", [("backend", "validates"), ("ui", "search"),
                                        ("cli", "export"), ("bugfix", "empty")])
def test_dropped_part_of_the_problem_is_found(kind, drop):
    from autominds.stations.analyst import coverage_issues, missing_words
    problem, data = KINDS[kind]
    spec = make_spec(summary=kind, **data)
    narrowed = spec.model_copy(deep=True)  # a requirement that drops one ask
    narrowed.requirements = narrowed.requirements[:1]
    narrowed.requirements[0].asks = narrowed.requirements[0].asks[:1]
    words_gone = make_spec(summary=kind, asks=[], requirements=[], contract=[],
                           acceptance=[dict(id="AC-1", text="it works")])
    assert drop in missing_words(problem, words_gone)
    if len(spec.asks) > 1:
        assert any("is delivered by no requirement" in i
                   for i in coverage_issues(problem, narrowed))


def test_analyst_reprompts_once_with_the_missing_asks(ctx_factory):
    problem, data = KINDS["ui"]
    full = make_spec(summary="ui", **data)
    dropped = full.model_copy(deep=True)
    dropped.requirements = dropped.requirements[:1]
    dropped.acceptance = dropped.acceptance[:1]
    ctx = ctx_factory({"analyst": [dropped, full]})
    spec = run_analyst(ctx, problem, "c")
    assert spec == full and len(ctx.llm.calls) == 2
    note = ctx.llm.calls[1]["messages"][-1]["content"]
    assert "A-2" in note and "search box" in note
    assert ctx.db.one("SELECT 1 FROM events WHERE type='decision' AND summary LIKE "
                      "'spec may miss%'")


def test_analyst_keeps_its_spec_when_the_reprompt_fails(ctx_factory):
    problem, data = KINDS["ui"]
    dropped = make_spec(summary="ui", **data)
    dropped.requirements = dropped.requirements[:1]
    ctx = ctx_factory({"analyst": [dropped, ValueError("bad json")]})
    spec = run_analyst(ctx, problem, "c")
    assert spec == dropped
    assert ctx.db.one("SELECT 1 FROM events WHERE type='decision' AND summary LIKE "
                      "'spec coverage still incomplete%'")


def test_scope_narrowing_default_is_put_to_the_human(ctx_factory):
    amb = [Ambiguity(question="UI or API only?", blocking=False, default="API only",
                     narrows_scope=True),
           Ambiguity(question="Page size?", blocking=False, default="20")]
    ctx = ctx_factory({"analyst": [make_spec(ambiguities=amb)]})
    ctx.human = FakeHuman()
    spec = run_analyst(ctx, "p", "c")
    assert [c[2] for c in ctx.human.calls] == ["UI or API only?"]
    assert "Page size? → 20" in spec.assumptions


def test_unanswered_narrowing_question_takes_the_broadest_and_revises(ctx_factory):
    amb = [Ambiguity(question="UI or API only?", blocking=False, default="API only",
                     options=["API only", "UI and API"], narrows_scope=True,
                     broadest="UI and API")]
    revised = make_spec(summary="revised with UI")
    ctx = ctx_factory({"analyst": [make_spec(ambiguities=amb), revised]})
    ctx.human = FakeHuman()  # times out: returns the default it is given
    spec = run_analyst(ctx, "p", "c")
    assert ctx.human.calls[0][4] == "UI and API"
    assert spec.summary == "revised with UI"
    assert "UI or API only? → UI and API" in spec.assumptions
    assert spec.ambiguities == amb  # the question stays on record
    note = ctx.llm.calls[1]["messages"][-1]["content"]
    assert "UI and API" in note and "the spec assumed: API only" in note


def test_without_a_human_a_narrowing_default_is_never_applied(ctx_factory):
    amb = [Ambiguity(question="Which interfaces?", blocking=False, default="CLI only",
                     narrows_scope=True, broadest="CLI and HTTP API")]
    ctx = ctx_factory({"analyst": [make_spec(ambiguities=amb), make_spec(summary="both")]})
    spec = run_analyst(ctx, "p", "c")
    assert spec.summary == "both" and "Which interfaces? → CLI and HTTP API" in spec.assumptions


def test_conflict_with_a_repo_rule_is_a_blocking_question(ctx_factory):
    from autominds.artifacts import Conflict
    conflict = Conflict(problem_quote="a web dashboard", repo_rule="[CLAUDE.md] no network code",
                        question="Allow an HTTP server?",
                        options=["Allow a local HTTP server in a serve subcommand only",
                                 "Keep the rule: no server"],
                        default="Allow a local HTTP server in a serve subcommand only")

    class Answering(FakeHuman):
        def ask(self, run_id, agent, question, options, default):
            super().ask(run_id, agent, question, options, default)
            return "Keep the rule: no server"

    ctx = ctx_factory({"analyst": [make_spec(conflicts=[conflict]), make_spec(summary="static")]})
    ctx.human = Answering()
    spec = run_analyst(ctx, "p", "c")
    question = ctx.human.calls[0][2]
    assert '"a web dashboard"' in question and '"[CLAUDE.md] no network code"' in question
    assert spec.summary == "static"  # the answer differs from the default: revised
    assert spec.conflicts[0].resolution == "Keep the rule: no server"
    assert any("no network code" in a and "Keep the rule" in a for a in spec.assumptions)
    assert "Keep the rule: no server" in ctx.read_artifact("spec.md")
    ev = ctx.db.one("SELECT payload_json FROM events WHERE summary='repo rule conflict resolved'")
    assert json.loads(ev["payload_json"])["blocking"] is True


def test_update_spec_checks_the_change_request_coverage(ctx_factory):
    old = make_spec()
    partial = make_spec(asks=[dict(id="A-1", text="list todos")],
                        requirements=[dict(id="R-1", text="list todos", ac=["AC-1"],
                                           asks=["A-1"])])
    ctx = ctx_factory({"analyst": [partial, partial]})
    update_spec(ctx, old, "add CSV export of todos")
    assert len(ctx.llm.calls) == 2  # "export" appears nowhere: asked again once
    assert "export" in ctx.llm.calls[1]["messages"][-1]["content"]
