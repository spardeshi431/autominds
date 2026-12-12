"""Reviewer: cross-model review of a gated change, with the test-modification rule enforced in code.

With review threads (`open_threads` given, possibly empty) the prompt carries the attempt's open
threads and their replies, and asks for a decision per thread; `on_review` (the orchestrator's
thread bookkeeping) sets the verdict before the review is recorded. Without them the prompt, the
artifact and the event are exactly the pre-thread ones.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from autominds.artifacts import Plan, PlanTask, Review, ReviewItem, Spec
from autominds.config import ModelsConfig
from autominds.events import EventType
from autominds.gateway.core import GatewayError
from autominds.llm import LLMOutputError
from autominds.prompts import render
from autominds.review_threads import Thread
from autominds.stations.base import RunContext
from autominds.stations.gate import GateResult

AGENT = "reviewer"
DIFF_LIMIT = 30_000
REVIEW_CONTEXT_LINES = 20  # enough surrounding code to see what the change touches
# thread-only fields, left out of the artifact and the event when review threads are off
OFF_EXCLUDE = {"thread_decisions": True, "items": {"__all__": {"line"}}}
RULES_LIMIT = 3000
RULE_FILES = ("CLAUDE.md", "AGENTS.md", ".github/copilot-instructions.md")
UNAVAILABLE = "review unavailable"
SELF_REVIEW = "self-review"


class ReviewRecord(Review):
    """The review plus who gave it (artifact and review.verdict event; metrics read the event)."""
    model: str | None = None  # the model that actually answered (the gateway may fall back)
    requested_model: str | None = None
    developer_model: str | None = None
    self_review: bool = False  # the reviewer shares a model family with the developer
    unavailable: bool = False  # no reviewer model answered: never an approval


def review_diff(git, base: str) -> str:
    """The staged change against `base` with wide context, or the plain diff when the wide one
    would not fit in DIFF_LIMIT (a truncated wide diff would hide changes, not show more)."""
    wide = git.diff(base, None, context=REVIEW_CONTEXT_LINES)
    return wide if len(wide) <= DIFF_LIMIT else git.diff(base, None)


def _family(models: dict, key: str | None) -> str | None:
    m = models.get(key) if key else None
    return m.family if m else None


def reviewer_candidates(models: ModelsConfig, developer_model_key: str,
                        developer_families: set[str] | frozenset = frozenset()) -> list[str]:
    """The reviewer ladder ordered for independence: models of another family than the
    developer's first, then the same family, the developer's own model last."""
    snapshot = models.models  # one snapshot: a live swap may replace the dict mid-call
    ladder = [k for k in models.ladder("reviewer") if k in snapshot]
    families = set(developer_families)
    if _family(snapshot, developer_model_key):
        families.add(_family(snapshot, developer_model_key))
    other = [k for k in ladder if snapshot[k].family not in families]
    same = [k for k in ladder if k not in other and k != developer_model_key]
    own = [k for k in ladder if k == developer_model_key]
    return other + same + own


def pick_reviewer_model(models: ModelsConfig, developer_model_key: str) -> str:
    candidates = reviewer_candidates(models, developer_model_key)
    return candidates[0] if candidates else models.ladder("reviewer")[0]


def _developer_families(ctx: RunContext, task_id: int) -> set[str]:
    """Families of the models that actually wrote this task (the gateway may have fallen back)."""
    rows = ctx.db.query("SELECT DISTINCT model_key FROM llm_calls WHERE run_id=? AND task_id=? "
                        "AND agent='developer' AND status='ok'", (ctx.run_id, task_id))
    snapshot = ctx.cfg.models.models
    return {f for f in (_family(snapshot, r["model_key"]) for r in rows) if f}


def _last_call_id(ctx: RunContext) -> int:
    row = ctx.db.one("SELECT COALESCE(MAX(id), 0) AS n FROM llm_calls WHERE run_id=?",
                     (ctx.run_id,))
    return row["n"] if row else 0


def _answered_by(ctx: RunContext, task_id: int, after: int) -> str | None:
    row = ctx.db.one("SELECT model_key FROM llm_calls WHERE run_id=? AND agent=? AND task_id=? "
                     "AND status='ok' AND id>? ORDER BY id DESC LIMIT 1",
                     (ctx.run_id, AGENT, task_id, after))
    return row["model_key"] if row else None


def repo_rules(workdir: Path) -> str:
    """The repo's own rules for agents (CLAUDE.md, AGENTS.md), capped."""
    parts: list[str] = []
    for name in RULE_FILES:
        try:
            text = (workdir / name).read_text(errors="replace").strip()
        except OSError:
            continue
        if text:
            parts.append(f"### {name}\n{text}")
    joined = "\n\n".join(parts)
    return joined[:RULES_LIMIT] + ("\n…[truncated]" if len(joined) > RULES_LIMIT else "")


def _norm(path: str) -> str:
    path = path.strip()
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _apply_rules(review: Review, spec: Spec, modified: list[str]) -> Review:
    active = {a.id for a in spec.active_acs()}
    approved = {_norm(m.file) for m in review.test_modifications if m.approved and m.ac in active}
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


def run_reviewer(ctx: RunContext, task: PlanTask, spec: Spec, diff: str, gate: GateResult,
                 checklist: str, developer_model_key: str, round_no: int,
                 open_threads: list[Thread] | None = None,
                 on_review: Callable[[Review], Review] | None = None,
                 plan: Plan | None = None) -> ReviewRecord:
    """A model of another family than the developer's reviews where the ladder has one. A failed
    reply is retried once on the next reviewer model; if that fails too the verdict is
    changes_requested ("review unavailable"), never an approval."""
    threads = open_threads is not None
    # a follow-up round re-reviews a change it has seen and the threads it opened; without
    # threads the prompt carries no earlier items, so it can never be told it is a follow-up
    followup = bool(open_threads)
    dev_families = _developer_families(ctx, task.id)
    candidates = (reviewer_candidates(ctx.cfg.models, developer_model_key, dev_families)
                  or [pick_reviewer_model(ctx.cfg.models, developer_model_key)])
    ctx.agent(AGENT, "working", f"reviewing round {round_no}", task.id, candidates[0])
    try:
        acs_by_id = {a.id: a for a in spec.acceptance}
        contract_by_id = {c.id: c for c in spec.contract}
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
            repo_rules=repo_rules(ctx.workdir))
        review: Review | None = None
        error, requested, answered = "", candidates[0], None
        for key in candidates[:2]:  # the first choice, then one retry on the next model
            requested, marker = key, _last_call_id(ctx)
            try:
                review = ctx.llm.json(agent=AGENT, messages=[{"role": "user", "content": prompt}],
                                      schema=Review, task_id=task.id, model_key=key,
                                      prompt_name="reviewer")
                answered = _answered_by(ctx, task.id, marker) or key
                break
            except (LLMOutputError, GatewayError) as e:
                errors = getattr(e, "errors", None)
                error = (errors[0] if errors else str(e)) or type(e).__name__
                ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                             f"reviewer unavailable ({key}): {error}", task_id=task.id,
                             model=key, error=error)
        unavailable = review is None
        if review is None:
            review = Review(verdict="changes_requested", test_modifications=[],
                            items=[ReviewItem(severity="must", text=f"{UNAVAILABLE}: {error}")],
                            summary=f"reviewer unavailable: {error}")
        review = _apply_rules(review, spec, modified)
        if on_review is not None:
            review = on_review(review)
        dev_family = _family(ctx.cfg.models.models, developer_model_key)
        families = dev_families | ({dev_family} if dev_family else set())
        self_review = not unavailable and _family(ctx.cfg.models.models, answered) in families
        review = ReviewRecord(**review.model_dump(), model=answered, requested_model=requested,
                              developer_model=developer_model_key, self_review=self_review,
                              unavailable=unavailable)
        extra: dict = {"requested_model": requested, "developer_model": developer_model_key,
                       "self_review": self_review, "unavailable": unavailable}
        if threads:
            ctx.write_artifact(f"review_{task.id}_{round_no}.json", review)
            items = [i.model_dump() for i in review.items]
            extra["thread_decisions"] = [d.model_dump() for d in review.thread_decisions]
        else:
            ctx.write_artifact(f"review_{task.id}_{round_no}.json",
                               review.model_dump_json(indent=2, exclude=OFF_EXCLUDE))
            items = [i.model_dump(exclude={"line"}) for i in review.items]
        if self_review:
            ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                         f"{SELF_REVIEW}: task {task.id} reviewed by {answered}, the developer's "
                         "model family", task_id=task.id, model=answered,
                         developer_model=developer_model_key)
        ctx.bus.emit(ctx.run_id, EventType.REVIEW_VERDICT, AGENT,
                     f"review {review.verdict}: task {task.id} round {round_no}", task_id=task.id,
                     verdict=review.verdict, round=round_no, model=answered, items=items,
                     **extra)
        return review
    finally:
        ctx.agent(AGENT, "idle", "", task.id)
