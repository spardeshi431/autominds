"""Reviewer: cross-model review of a gated change, with the test-modification rule enforced in code.

With review threads (`open_threads` given, possibly empty) the prompt carries the attempt's open
threads and their replies, and asks for a decision per thread; `on_review` (the orchestrator's
thread bookkeeping) sets the verdict before the review is recorded. Without them the prompt, the
artifact and the event are exactly the pre-thread ones.
"""
from __future__ import annotations

import re
from collections.abc import Callable

from autominds.artifacts import Plan, PlanTask, Review, ReviewItem, Spec
from autominds.config import ModelsConfig
from autominds.events import EventType
from autominds.llm import LLMOutputError
from autominds.prompts import render
from autominds.review_threads import Thread
from autominds.stations.base import RunContext
from autominds.stations.gate import GateResult
from autominds.workspace.testdiff import is_test_file

AGENT = "reviewer"
DIFF_LIMIT = 30_000
REVIEW_CONTEXT_LINES = 20  # enough surrounding code to see what the change touches
# thread-only fields, left out of the artifact and the event when review threads are off
OFF_EXCLUDE = {"thread_decisions": True, "items": {"__all__": {"line"}}}


def review_diff(git, base: str) -> str:
    """The staged change against `base` with wide context, or the plain diff when the wide one
    would not fit in DIFF_LIMIT (a truncated wide diff would hide changes, not show more)."""
    wide = git.diff(base, None, context=REVIEW_CONTEXT_LINES)
    return wide if len(wide) <= DIFF_LIMIT else git.diff(base, None)


def pick_reviewer_model(models: ModelsConfig, developer_model_key: str) -> str:
    snapshot = models.models  # one snapshot: a live swap may replace the dict mid-call
    ladder = [k for k in models.ladder("reviewer") if k in snapshot]
    dev = snapshot.get(developer_model_key)
    dev_family = dev.family if dev else None
    for key in ladder:
        if dev_family is None or snapshot[key].family != dev_family:
            return key
    for key in ladder:
        if key != developer_model_key:
            return key
    return ladder[0]


def _norm(path: str) -> str:
    path = path.strip()
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


_CITED_ID = re.compile(r"(?<![\w-])(?:AC|C)-\d+\b")


def _cites(ac: str | None, valid: set[str]) -> bool:
    """`ac` names a valid id; models write it loosely ("AC C-24", " AC-1 ")."""
    return any(i in valid for i in _CITED_ID.findall(ac or ""))


def _apply_rules(review: Review, spec: Spec, modified: list[str], task: PlanTask) -> Review:
    # an active AC, or a contract item of this task: a contract that changes a signature has to
    # touch the tests calling it, and a plan task can carry contract items and no AC at all
    valid = {a.id for a in spec.active_acs()} | set(task.contract_items)
    approved = {_norm(m.file) for m in review.test_modifications
                if m.approved and _cites(m.ac, valid)}
    reasons = {_norm(m.file): m.reason for m in review.test_modifications
               if not m.approved and m.reason}
    items = [i.model_copy(update={"test_mod": False}) for i in review.items]
    for path in modified:
        if _norm(path) not in approved:
            text = f"test file {path} was modified without an approved AC citation"
            if reasons.get(_norm(path)):
                text += f": {reasons[_norm(path)]}"
            items.append(ReviewItem(severity="must", file=path, text=text, test_mod=True))
    has_must = any(i.severity == "must" for i in items)
    return review.model_copy(update={
        "items": items, "verdict": "changes_requested" if has_must else "approve"})


def _scope(task: PlanTask, plan: Plan | None) -> tuple[dict[str, list[int]], list[str]]:
    """(AC id -> other task ids that list it, "id: title" of the later tasks) from the plan."""
    others = [t for t in plan.tasks if t.id != task.id] if plan is not None else []
    shared = {ac: sorted(t.id for t in others if ac in t.acceptance) for ac in task.acceptance}
    later = [f"{t.id}: {t.title}" for t in sorted(others, key=lambda t: t.id) if t.id > task.id]
    return shared, later


def _ac_line(ac_id: str, text: str, shared: list[int]) -> str:
    line = f"{ac_id}: {text}"
    if shared:
        line += f" (shared with task {', '.join(map(str, shared))}: judge only this task's part)"
    return line


def _tests_line(gate: GateResult) -> str:
    """The gate's run of the whole suite: the reviewer sees only the diff, so without this it
    cannot know that code outside the diff exists and works."""
    t = gate.tests
    if t is None or t.parsed_from == "exit_code":
        return ""
    return (f"{t.passed} passed, {t.failed + t.errors} failing of {t.total} "
            "(the whole suite, earlier tasks' tests included)")


_DIFF_FILE = re.compile(r"^diff --git a/\S+ b/(\S+)", re.MULTILINE)


def _already_built(diff: str, task: PlanTask, gate: GateResult) -> bool:
    """The change edits only test files, the gate found every contract item of the task and the
    whole suite passes: an earlier task built what this one's goal describes. A reviewer reading
    "update cli.py" over a tests-only diff otherwise asks for the code that is already there."""
    files = _DIFF_FILE.findall(diff)
    t = gate.tests
    return (bool(files) and all(is_test_file(f) for f in files) and bool(task.contract_items)
            and not gate.contract_missing and t is not None and t.parsed_from != "exit_code"
            and t.passed > 0 and t.failed + t.errors == 0)


def run_reviewer(ctx: RunContext, task: PlanTask, spec: Spec, diff: str, gate: GateResult,
                 checklist: str, developer_model_key: str, round_no: int,
                 open_threads: list[Thread] | None = None,
                 on_review: Callable[[Review], Review] | None = None,
                 plan: Plan | None = None) -> Review:
    threads = open_threads is not None
    # a follow-up round re-reviews a change it has seen and the threads it opened; without
    # threads the prompt carries no earlier items, so it can never be told it is a follow-up
    followup = bool(open_threads)
    model_key = pick_reviewer_model(ctx.cfg.models, developer_model_key)
    ctx.agent(AGENT, "working", f"reviewing round {round_no}", task.id, model_key)
    try:
        acs_by_id = {a.id: a for a in spec.acceptance}
        contract_by_id = {c.id: c for c in spec.contract}
        already_built = _already_built(diff, task, gate)
        if len(diff) > DIFF_LIMIT:
            diff = diff[:DIFF_LIMIT] + "\n…[diff truncated]"
        modified = list(gate.test_changes.modified_existing)
        shared, later = _scope(task, plan)
        prompt = render(
            "reviewer", task=task, checklist=checklist, diff=diff, modified_existing=modified,
            acs=[_ac_line(i, acs_by_id[i].text, shared.get(i, [])) for i in task.acceptance
                 if i in acs_by_id],
            later=later, followup=followup,
            contract=[f"{i} [{contract_by_id[i].kind}] {contract_by_id[i].value}"
                      for i in task.contract_items if i in contract_by_id],
            lint="not run" if gate.lint_ok is None else
            f"{'ok' if gate.lint_ok else 'failed'}\n{gate.lint_output}".rstrip(),
            threads=threads, open_threads=open_threads or [],
            tests_line=_tests_line(gate), already_built=already_built,
            verified=", ".join(i for i in task.contract_items
                               if i in contract_by_id and i not in gate.contract_missing))
        error: str | None = None
        try:
            review = ctx.llm.json(agent=AGENT, messages=[{"role": "user", "content": prompt}],
                                  schema=Review, task_id=task.id, model_key=model_key,
                                  prompt_name="reviewer")
        except LLMOutputError as e:
            error = (e.errors[0] if e.errors else str(e))
            review = Review(verdict="approve", items=[], test_modifications=[],
                            summary=f"reviewer unavailable: {error}")
        review = _apply_rules(review, spec, modified, task)
        if on_review is not None:
            review = on_review(review)
        extra: dict = {}
        if threads:
            ctx.write_artifact(f"review_{task.id}_{round_no}.json", review)
            items = [i.model_dump() for i in review.items]
            extra["thread_decisions"] = [d.model_dump() for d in review.thread_decisions]
        else:
            ctx.write_artifact(f"review_{task.id}_{round_no}.json",
                               review.model_dump_json(indent=2, exclude=OFF_EXCLUDE))
            items = [i.model_dump(exclude={"line"}) for i in review.items]
        if error is not None:
            ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT, f"reviewer unavailable: {error}",
                         task_id=task.id)
        ctx.bus.emit(ctx.run_id, EventType.REVIEW_VERDICT, AGENT,
                     f"review {review.verdict}: task {task.id} round {round_no}", task_id=task.id,
                     verdict=review.verdict, round=round_no, model=model_key, items=items,
                     **extra)
        return review
    finally:
        ctx.agent(AGENT, "idle", "", task.id)
