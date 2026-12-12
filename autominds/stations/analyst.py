"""Analyst: problem -> spec with verbatim contract items and numbered ACs.

The spec lists the problem's explicit asks, the requirements delivering them (each with its
surface and how it is verified) and the ACs delivering those. A deterministic check then makes
sure no ask was dropped (re-prompting once with what is missing); questions whose default would
narrow the scope, and conflicts between the problem and a repo rule, go to the human, and the
spec is revised when an answer differs from what it was built on.
"""
from __future__ import annotations

import json
import re

from autominds.artifacts import AnalystSpec, Spec
from autominds.events import EventType
from autominds.llm import LLMOutputError
from autominds.prompts import render
from autominds.stations.base import RunContext

AGENT = "analyst"
MIN_WORD = 4
MAX_MISSING_WORDS = 25
# generic English and request phrasing: never a feature on its own
STOPWORDS = frozenset("""
able about above across after again against also although always among another anything
anyone around based because been before being below best better between both bring build
built but called came can cannot case certain change changes could create created creates
current currently does doing done down during each easy easily either else enable enables
ensure ensuring entire etc even every everything exactly existing fully further give given
good great have having help here high however implement implementation implemented improve
include included includes including instead into itself just keep kept least less like
likely make makes making many might more most much must need needed needs never new next
nice none only other others over overall part per please possible proper properly provide
provided provides rather really related relevant same seamless seamlessly should show since
some something still such sure take than that their them then there these they thing things
this those though through thus together toward towards under unless until upon used useful
user users uses using various very want wants well were what when where whether which while
will with within without work works would your yours allow allows allowing support supports
supporting feature features functionality application applications system systems project
code repo repository way ways along develop developing execute executing reuse reusing
preserve preserving maintain maintaining adding update updating write writing
""".split())


def _schema_text() -> str:
    return json.dumps(AnalystSpec.model_json_schema())


def _as_spec(out: Spec) -> Spec:
    return Spec.model_validate(out.model_dump())


def _write(ctx: RunContext, spec: Spec) -> None:
    ctx.write_artifact("spec.md", spec.to_markdown())
    ctx.write_artifact("spec.json", spec)
    ctx.write_artifact("contract.json",
                       json.dumps([c.model_dump() for c in spec.contract], indent=2))
    if spec.version == 1:  # the diff base of a later change request, also after a crash
        ctx.write_artifact("spec_v1.json", spec)


def _stem(word: str) -> str:
    for suffix in ("ations", "ation", "ings", "ing", "ies", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= MIN_WORD:
            return word[:-len(suffix)]
    return word


def missing_words(text: str, spec: Spec) -> list[str]:
    """Content words of `text` (the problem or a change request) that appear nowhere in the
    spec's asks, requirements, ACs or contract: a sign that part of it was dropped."""
    covered = " ".join([*(a.text for a in spec.asks), *(r.text for r in spec.requirements),
                        *(a.text for a in spec.active_acs()),
                        *(f"{c.value} {c.detail}" for c in spec.contract)])
    blob = re.sub(r"[^a-z0-9]", "", covered.lower())
    out: list[str] = []
    for raw in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", text.lower()):
        word = raw.replace("-", "")
        if (len(word) < MIN_WORD or raw in STOPWORDS or word in STOPWORDS or word.isdigit()
                or word in out):
            continue
        if _stem(word) not in blob:
            out.append(word)
    return out[:MAX_MISSING_WORDS]


def coverage_issues(text: str, spec: Spec) -> list[str]:
    """Deterministic: asks no requirement delivers, and words of the text the spec never
    mentions. Empty for a spec without asks and requirements (one written before they
    existed)."""
    if not spec.asks and not spec.requirements:
        return []
    issues = [f"ask {a.id} ({a.text!r}) is delivered by no requirement: map it (`asks`) to a "
              "requirement, adding one with its ACs if needed" for a in spec.unmapped_asks()]
    words = missing_words(text, spec)
    if words:
        issues.append("these words of the request appear in no ask, requirement or AC: "
                      f"{', '.join(words)}. If any names something the request asks for, add it "
                      "as an ask, a requirement and ACs; never drop or narrow it")
    return issues


def _ask(ctx: RunContext, messages: list[dict], prompt_name: str) -> Spec:
    return _as_spec(ctx.llm.json(agent=AGENT, messages=messages, schema=AnalystSpec,
                                 prompt_name=prompt_name))


def _reprompt(ctx: RunContext, messages: list[dict], spec: Spec, note: str,
              prompt_name: str) -> Spec:
    """One more call carrying `note`; the earlier spec when that call fails."""
    msgs = [*messages, {"role": "assistant", "content": spec.model_dump_json()},
            {"role": "user", "content": note + "\nReturn the full corrected spec as JSON only."}]
    try:
        return _ask(ctx, msgs, prompt_name)
    except (LLMOutputError, ValueError) as exc:
        ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                     "spec revision failed; keeping the previous spec", error=str(exc))
        return spec


def _check_coverage(ctx: RunContext, text: str, messages: list[dict], spec: Spec,
                    prompt_name: str) -> Spec:
    issues = coverage_issues(text, spec)
    if not issues:
        return spec
    ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                 "spec may miss part of the request; asking the analyst again", issues=issues)
    spec = _reprompt(ctx, messages, spec, "The spec may drop part of the request:\n- "
                     + "\n- ".join(issues), prompt_name)
    left = coverage_issues(text, spec)
    if left:
        ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                     "spec coverage still incomplete after one revision", issues=left)
    return spec


def _ask_human(ctx: RunContext, question: str, options: list[str], default: str) -> str:
    ctx.agent(AGENT, "waiting", "asking human")
    if default and default not in options:
        options = [default, *options]
    return ctx.human.ask(ctx.run_id, AGENT, question, options, default)


def _resolve(ctx: RunContext, spec: Spec) -> list[str]:
    """Ask the human the questions that are theirs; record every answer. Returns the answers
    that differ from what the spec was built on (the spec must follow them).

    A human is asked for a critical point (no safe default), a default that would cut something
    the problem asks for, or a conflict with a repo rule; at most `max_questions` times per run.
    Everything else takes the default, as an autonomous factory should."""
    differs: list[str] = []
    limit = ctx.cfg.factory.limits.max_questions
    asked = 0
    for q in spec.ambiguities:
        # a default that cuts something the problem asks for is the human's call, never ours;
        # unanswered, the broadest reading wins
        fallback = q.broadest if q.narrows_scope and q.broadest else q.default
        theirs = (q.blocking and q.critical is not None) or q.narrows_scope
        ask = theirs and ctx.human is not None and asked < limit
        if ask:
            asked += 1
            answer = _ask_human(ctx, q.question, q.options, fallback)
            how = f"asked a human ({q.critical or 'narrows scope'})"
        else:
            answer = fallback
            how = ("default used: question limit reached" if theirs and ctx.human is not None
                   else "default used: not critical")
        spec.assumptions.append(f"{q.question} → {answer}")
        if answer.strip() != q.default.strip():
            differs.append(f"{q.question} → {answer} (the spec assumed: {q.default})")
        ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT, f"ambiguity resolved: {q.question}",
                     question=q.question, answer=answer, blocking=q.blocking,
                     critical=q.critical, narrows_scope=q.narrows_scope, asked=ask, how=how)
    for c in spec.conflicts:
        question = (f"The problem asks: \"{c.problem_quote}\". The repo rule says: "
                    f"\"{c.repo_rule}\". {c.question}")
        ask = ctx.human is not None and asked < limit
        if ask:
            asked += 1
        answer = _ask_human(ctx, question, c.options, c.default) if ask else c.default
        c.resolution = answer
        spec.assumptions.append(f"Conflict with repo rule \"{c.repo_rule}\": {answer}")
        if answer.strip() != c.default.strip():
            differs.append(f"{question} → {answer} (the spec assumed: {c.default})")
        ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT, "repo rule conflict resolved",
                     question=question, answer=answer, blocking=True, asked=ask,
                     problem_quote=c.problem_quote, repo_rule=c.repo_rule)
    return differs


def run_analyst(ctx: RunContext, problem: str, context_md: str) -> Spec:
    ctx.agent(AGENT, "working", "analysing problem")
    prompt = render("analyst", problem=problem, context_md=context_md, schema=_schema_text())
    messages = [{"role": "user", "content": prompt}]
    spec = _check_coverage(ctx, problem, messages, _ask(ctx, messages, "analyst"), "analyst")
    asked = spec.model_copy(deep=True)
    differs = _resolve(ctx, spec)
    if differs:
        ctx.agent(AGENT, "working", "revising spec to the answers")
        revised = _reprompt(ctx, messages, asked, "The human answered these questions "
                            "differently from what the spec assumed. Revise the spec so it "
                            "follows every answer (requirements, ACs, contract, out_of_scope):\n- "
                            + "\n- ".join(differs), "analyst")
        if revised is not asked:
            revised.ambiguities, revised.conflicts = spec.ambiguities, spec.conflicts
            revised.assumptions = [*revised.assumptions,
                                   *(a for a in spec.assumptions if a not in revised.assumptions)]
            spec = revised
    _write(ctx, spec)
    ctx.agent(AGENT, "idle")
    return spec


def update_spec(ctx: RunContext, spec: Spec, change_request: str) -> Spec:
    ctx.agent(AGENT, "working", "applying change request")
    prompt = render("analyst_change", spec_json=spec.model_dump_json(),
                    change_request=change_request, schema=_schema_text())
    messages = [{"role": "user", "content": prompt}]
    new = _check_coverage(ctx, change_request, messages, _ask(ctx, messages, "analyst_change"),
                          "analyst_change")
    new.version = spec.version + 1
    _write(ctx, new)
    ctx.write_artifact(f"spec_v{new.version}.json", new)
    ctx.agent(AGENT, "idle")
    return new
