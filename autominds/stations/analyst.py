"""Analyst: problem -> spec with verbatim contract items and numbered ACs."""
from __future__ import annotations

import json

from autominds.artifacts import Spec
from autominds.events import EventType
from autominds.prompts import render
from autominds.stations.base import RunContext

AGENT = "analyst"


def _schema_text() -> str:
    return json.dumps(Spec.model_json_schema())


def _write(ctx: RunContext, spec: Spec) -> None:
    ctx.write_artifact("spec.md", spec.to_markdown())
    ctx.write_artifact("spec.json", spec)
    ctx.write_artifact("contract.json",
                       json.dumps([c.model_dump() for c in spec.contract], indent=2))
    if spec.version == 1:  # the diff base of a later change request, also after a crash
        ctx.write_artifact("spec_v1.json", spec)


def run_analyst(ctx: RunContext, problem: str, context_md: str) -> Spec:
    ctx.agent(AGENT, "working", "analysing problem")
    prompt = render("analyst", problem=problem, context_md=context_md, schema=_schema_text())
    spec = ctx.llm.json(agent=AGENT, messages=[{"role": "user", "content": prompt}], schema=Spec,
                       prompt_name="analyst")
    limit = ctx.cfg.factory.limits.max_questions
    asked = 0
    for q in spec.ambiguities:
        # a human is asked only for a critical point (no safe default) and at most `limit` times
        # per run; everything else takes the default, as an autonomous factory should
        ask = q.blocking and q.critical is not None and ctx.human is not None and asked < limit
        if ask:
            asked += 1
            ctx.agent(AGENT, "waiting", "asking human")
            answer = ctx.human.ask(ctx.run_id, AGENT, q.question, q.options, q.default)
            how = f"asked a human ({q.critical})"
        else:
            answer = q.default
            how = ("default used: question limit reached" if q.blocking and q.critical
                   else "default used: not critical")
        spec.assumptions.append(f"{q.question} → {answer}")
        ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT, f"ambiguity resolved: {q.question}",
                     question=q.question, answer=answer, blocking=q.blocking,
                     critical=q.critical, asked=ask, how=how)
    _write(ctx, spec)
    ctx.agent(AGENT, "idle")
    return spec


def update_spec(ctx: RunContext, spec: Spec, change_request: str) -> Spec:
    ctx.agent(AGENT, "working", "applying change request")
    prompt = render("analyst_change", spec_json=spec.model_dump_json(),
                    change_request=change_request, schema=_schema_text())
    new = ctx.llm.json(agent=AGENT, messages=[{"role": "user", "content": prompt}], schema=Spec,
                      prompt_name="analyst_change")
    new.version = spec.version + 1
    _write(ctx, new)
    ctx.write_artifact(f"spec_v{new.version}.json", new)
    ctx.agent(AGENT, "idle")
    return new
