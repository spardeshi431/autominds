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
    for q in spec.ambiguities:
        if q.blocking and ctx.human is not None:
            ctx.agent(AGENT, "waiting", "asking human")
            answer = ctx.human.ask(ctx.run_id, AGENT, q.question, q.options, q.default)
        else:
            answer = q.default
        spec.assumptions.append(f"{q.question} → {answer}")
        ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT, f"ambiguity resolved: {q.question}",
                     question=q.question, answer=answer, blocking=q.blocking)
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
