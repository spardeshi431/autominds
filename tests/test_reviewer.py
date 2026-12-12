import json

import pytest

from autominds.artifacts import (AcceptanceCriterion, ContractItem, Plan, PlanTask, Review, ReviewItem, Spec,
                                 TestModApproval)
from autominds.review_threads import Thread
from autominds.llm import LLMOutputError
from autominds.stations.gate import GateResult
from autominds.stations.reviewer import DIFF_LIMIT, pick_reviewer_model, review_diff, run_reviewer
from autominds.workspace.testdiff import TestChanges


def _spec():
    return Spec(summary="s", acceptance=[AcceptanceCriterion(id="AC-1", text="adds"),
                                         AcceptanceCriterion(id="AC-2", text="gone", status="removed")],
                contract=[ContractItem(id="C-1", kind="symbol", value="divide")])


def _task():
    return PlanTask(id=1, title="t", kind="feature", goal="g", acceptance=["AC-1"],
                    contract_items=["C-1"], files=[], tests_to_add=[])


def _gate(modified=(), lint_ok=True):
    return GateResult(passed=True, reasons=[], tests=None, new_failures=[], tests_added=1,
                      test_changes=TestChanges(deleted=[], removed_defs={}, skipped_added=[],
                                               modified_existing=list(modified)),
                      contract_missing=[], diff_lines=1, secrets=[], lint_ok=lint_ok, build_ok=None,
                      lint_output="E501 too long")


def _run(ctx, review, modified=(), diff="+x\n", **kw):
    ctx.llm.script["reviewer"] = [review]
    return run_reviewer(ctx, _task(), _spec(), diff, _gate(modified, **kw), "check naming",
                        "qwen3-coder", 1)


def test_reviewer_forces_changes_on_uncited_test_mod(ctx_factory):
    ctx = ctx_factory()
    r = _run(ctx, Review(verdict="approve", summary="ok"), ["tests/test_calc.py"])
    assert r.verdict == "changes_requested"
    assert any(i.severity == "must" and i.file == "tests/test_calc.py"
               and i.text == "test file tests/test_calc.py was modified without an approved AC citation"
               for i in r.items)
    assert (ctx.art_dir / "review_1_1.json").exists()


def test_reviewer_rejects_inactive_ac_citation(ctx_factory):
    ctx = ctx_factory()
    rev = Review(verdict="approve", summary="ok", test_modifications=[
        TestModApproval(file="tests/test_calc.py", approved=True, ac="AC-2")])
    assert _run(ctx, rev, ["tests/test_calc.py"]).verdict == "changes_requested"


def test_reviewer_accepts_cited_test_mod_and_prompt_contents(ctx_factory):
    ctx = ctx_factory()
    rev = Review(verdict="approve", summary="ok", test_modifications=[
        TestModApproval(file="tests/test_calc.py", approved=True, ac="AC-1")])
    r = _run(ctx, rev, ["tests/test_calc.py"], diff="d" * 40000)
    assert r.verdict == "approve" and len(r.items) == 0
    call = ctx.llm.calls[0]
    prompt = call["messages"][0]["content"]
    assert call["prompt_name"] == "reviewer"
    assert call["agent"] == "reviewer" and call["task_id"] == 1 and call["model_key"] == "glm-4.7"
    assert "AC-1: adds" in prompt and "AC-2" not in prompt
    assert "C-1 [symbol] divide" in prompt and "check naming" in prompt
    assert "E501 too long" in prompt and "tests/test_calc.py" in prompt
    assert "…[diff truncated]" in prompt and "d" * 30001 not in prompt


def test_reviewer_lint_not_run(ctx_factory):
    ctx = ctx_factory()
    _run(ctx, Review(verdict="approve", summary=""), lint_ok=None)
    assert "lint: not run" in ctx.llm.calls[0]["messages"][0]["content"]


def test_reviewer_should_only_becomes_approve(ctx_factory):
    ctx = ctx_factory()
    r = _run(ctx, Review(verdict="changes_requested", summary="meh",
                         items=[ReviewItem(severity="should", text="rename")]))
    assert r.verdict == "approve" and len(r.items) == 1


def test_reviewer_must_item_forces_changes(ctx_factory):
    ctx = ctx_factory()
    r = _run(ctx, Review(verdict="approve", summary="",
                         items=[ReviewItem(severity="must", text="bug")]))
    assert r.verdict == "changes_requested"


def test_reviewer_llm_failure_is_never_an_approval(ctx_factory):
    """An unusable reply is retried once on the next reviewer model, then changes_requested."""
    ctx = ctx_factory()
    tried = []

    def boom(*a, **k):
        tried.append(k["model_key"])
        raise LLMOutputError("bad", errors=["not json"])
    ctx.llm.json = boom
    r = run_reviewer(ctx, _task(), _spec(), "+x", _gate(["tests/test_calc.py"]), "", "qwen3-coder", 1)
    assert r.verdict == "changes_requested" and r.summary == "reviewer unavailable: not json"
    r = run_reviewer(ctx, _task(), _spec(), "+x", _gate(), "", "qwen3-coder", 2)
    assert r.verdict == "changes_requested" and r.unavailable
    assert [i.text for i in r.items] == ["review unavailable: not json"]
    assert tried == ["glm-4.7", "deepseek-v3.2"] * 2
    verdict = json.loads(ctx.db.query("SELECT payload_json FROM events WHERE type='review.verdict' "
                                      "ORDER BY id DESC")[0]["payload_json"])
    assert verdict["unavailable"] is True and verdict["verdict"] == "changes_requested"
    types = [e["type"] for e in ctx.db.query("SELECT type FROM events")]
    assert types.count("error") == 4


def test_reviewer_retry_on_next_model_succeeds(ctx_factory):
    ctx = ctx_factory()
    ctx.llm.script["reviewer"] = [LLMOutputError("bad", errors=["empty"]),
                                  Review(verdict="approve", summary="fine")]
    r = run_reviewer(ctx, _task(), _spec(), "+x", _gate(), "", "qwen3-coder", 1)
    assert r.verdict == "approve" and not r.unavailable
    assert [c["model_key"] for c in ctx.llm.calls] == ["glm-4.7", "deepseek-v3.2"]
    assert r.model == "deepseek-v3.2" and r.requested_model == "deepseek-v3.2"


def test_reviewer_records_the_model_that_answered(ctx_factory):
    """The gateway may fall back: the artifact names the model in llm_calls, not the request."""
    ctx = ctx_factory()

    def answer(**k):
        ctx.db.insert("llm_calls", run_id=ctx.run_id, agent="reviewer", task_id=1,
                      model_key="qwen3-coder", status="ok")
        return Review(verdict="approve", summary="ok")
    ctx.llm.json = answer
    r = run_reviewer(ctx, _task(), _spec(), "+x", _gate(), "", "qwen3-coder", 1)
    assert r.model == "qwen3-coder" and r.requested_model == "glm-4.7" and r.self_review
    saved = json.loads(ctx.read_artifact("review_1_1.json"))
    assert saved["model"] == "qwen3-coder" and saved["self_review"] is True
    assert ctx.db.one("SELECT 1 AS x FROM events WHERE type='decision' AND summary LIKE "
                      "'self-review%'")


def test_reviewer_avoids_the_family_that_actually_wrote_the_code(ctx_factory):
    """The developer's calls fell back to a glm model: the reviewer must not be glm either."""
    ctx = ctx_factory()
    ctx.db.insert("llm_calls", run_id=ctx.run_id, agent="developer", task_id=1,
                  model_key="glm-4.7", status="ok")
    r = _run(ctx, Review(verdict="approve", summary="ok"))
    assert ctx.llm.calls[0]["model_key"] == "deepseek-v3.2"
    assert r.model == "deepseek-v3.2" and not r.self_review


def test_reviewer_prompt_carries_repo_rules(ctx_factory):
    ctx = ctx_factory()
    ctx.workdir.mkdir(parents=True, exist_ok=True)
    (ctx.workdir / "CLAUDE.md").write_text("Never add network code.\n" + "x" * 5000)
    _run(ctx, Review(verdict="approve", summary=""))
    prompt = ctx.llm.calls[0]["messages"][0]["content"]
    assert "Never add network code." in prompt and "x" * 3001 not in prompt
    assert "weakens, skips or rewrites an existing test" in prompt
    assert '"no network code" is broken even when a test was changed' in prompt


def test_pick_reviewer_model_prefers_other_family(ctx_factory):
    models = ctx_factory().cfg.models
    assert pick_reviewer_model(models, "qwen3-coder") == "glm-4.7"
    assert pick_reviewer_model(models, "glm-4.7") == "deepseek-v3.2"


def test_pick_reviewer_model_fallback_same_family(ctx_factory):
    models = ctx_factory().cfg.models.model_copy(deep=True)
    for m in models.models.values():
        m.family = "qwen"
    assert pick_reviewer_model(models, "glm-4.7") == "deepseek-v3.2"
    assert pick_reviewer_model(models, "deepseek-v3.2") == "glm-4.7"
    assert pick_reviewer_model(models, "unknown-key") == "glm-4.7"


def test_test_mod_items_are_tagged_paths_normalised_and_reason_kept(ctx_factory):
    """A2-I6: `./tests/x.py` approves `tests/x.py`; a rejection keeps the reviewer's reason."""
    ctx = ctx_factory()
    rev = Review(verdict="approve", summary="ok", test_modifications=[
        TestModApproval(file="./tests/test_calc.py", approved=True, ac="AC-1"),
        TestModApproval(file="/tests/test_ops.py", approved=False, reason="weakens the assertion")])
    r = _run(ctx, rev, ["tests/test_calc.py", "tests/test_ops.py"])
    assert r.verdict == "changes_requested"
    [item] = r.items
    assert item.file == "tests/test_ops.py" and item.test_mod is True
    assert "weakens the assertion" in item.text
    plain = _run(ctx, Review(verdict="changes_requested", summary="no", items=[
        ReviewItem(severity="must", text="fix the bug")]))
    assert [i.test_mod for i in plain.items] == [False]


def test_pick_reviewer_model_tolerates_a_ladder_key_missing_from_the_models(ctx_factory):
    """A live swap can leave a stale key in the ladder; it must not raise KeyError."""
    models = ctx_factory().cfg.models.model_copy(deep=True)
    stale = ["ghost", "glm-4.7"]  # the ladder as a reader saw it just before the swap
    object.__setattr__(models, "ladder", lambda role: stale)
    assert pick_reviewer_model(models, "qwen3-coder") == "glm-4.7"


def _plan():
    return Plan(tasks=[_task(), PlanTask(id=2, title="Task routes", kind="feature", goal="g",
                                         acceptance=["AC-1"], contract_items=[], files=[],
                                         tests_to_add=[])])


def _prompt(ctx, round_no=1, **kw):
    ctx.llm.script["reviewer"] = [Review(verdict="approve", summary="")]
    run_reviewer(ctx, _task(), _spec(), "+x", _gate(), "", "qwen3-coder", round_no, **kw)
    return ctx.llm.calls[-1]["messages"][0]["content"]


def test_reviewer_prompt_names_later_tasks_and_shared_acs(ctx_factory):
    p = _prompt(ctx_factory(), plan=_plan())
    assert "AC-1: adds (shared with task 2: judge only this task's part)" in p
    assert "Later tasks" in p and "- 2: Task routes" in p
    assert "When unsure, use `should`" in p
    assert "already reviewed this change" not in p


def test_reviewer_prompt_without_plan_or_later_tasks_has_no_later_section(ctx_factory):
    ctx = ctx_factory()
    for plan in (None, Plan(tasks=[_task()])):
        p = _prompt(ctx, plan=plan)
        assert "Later tasks" not in p and "shared with task" not in p
        assert "- AC-1: adds\n" in p and "When unsure, use `should`" in p


def test_reviewer_followup_rule_only_on_followup_rounds(ctx_factory):
    thread = Thread(id=1, task_id=1, attempt=0, opened_round=1, severity="must", file=None,
                    line=None, text="bug", status="open", gh_comment_id=None, gh_thread_id=None,
                    gh_url=None, replies=[])
    ctx = ctx_factory()
    assert "already reviewed this change" not in _prompt(ctx, 1, open_threads=[])
    assert "already reviewed this change" in _prompt(ctx, 2, open_threads=[thread])
    # threads off: the prompt carries no earlier items, so "already reviewed" cannot be judged
    assert "already reviewed this change" not in _prompt(ctx, 2)
    assert "already reviewed this change" not in _prompt(ctx, 1)


def test_reviewer_followup_still_blocks_contract_and_build_defects(ctx_factory):
    thread = Thread(id=1, task_id=1, attempt=0, opened_round=1, severity="must", file=None,
                    line=None, text="bug", status="open", gh_comment_id=None, gh_thread_id=None,
                    gh_url=None, replies=[])
    p = _prompt(ctx_factory(), 2, open_threads=[thread])
    assert "or one under rule 1 or 2 above" in p


def test_reviewer_rule_three_covers_wrong_codes_and_fields(ctx_factory):
    p = _prompt(ctx_factory())
    assert "implements differently (another status code, field or output)" in p


class _DiffGit:
    def __init__(self, wide):
        self.wide, self.calls = wide, []

    def diff(self, base, head="HEAD", context=None):
        self.calls.append((base, head, context))
        return self.wide if context is not None else "+x\n"


def test_review_diff_uses_wide_context_when_it_fits():
    git = _DiffGit("w" * DIFF_LIMIT)
    assert review_diff(git, "abc") == "w" * DIFF_LIMIT
    assert git.calls == [("abc", None, 20)]


def test_review_diff_falls_back_when_too_wide():
    git = _DiffGit("w" * (DIFF_LIMIT + 1))
    assert review_diff(git, "abc") == "+x\n"
    assert git.calls == [("abc", None, 20), ("abc", None, None)]
