"""Developer replies: after a fix round passes the gate, the developer answers every open review
thread (fixed, won't fix, or not addressed). A failed call leaves the threads unanswered and
never fails the task: the next review re-checks them either way."""
from __future__ import annotations

from collections import Counter

from autominds.artifacts import DeveloperReplies, DeveloperReply, PlanTask
from autominds.events import EventType
from autominds.llm import LLMOutputError
from autominds.prompts import render
from autominds.review_threads import Thread
from autominds.stations.base import RunContext
from autominds.stations.gate import GateResult
from autominds.stations.reviewer import DIFF_LIMIT

AGENT = "developer"
PROMPT = "developer_reply"


def _gate_summary(gate: GateResult) -> str:
    parts = ["passed" if gate.passed else "failed"]
    if gate.tests is not None:
        t = gate.tests
        parts.append(f"tests {t.passed} passed, {t.failed} failed, {t.errors} errors")
    parts.append(f"{gate.tests_added} new tests")
    parts.append("lint " + ("not run" if gate.lint_ok is None else "ok" if gate.lint_ok
                            else "failed"))
    return "; ".join(parts)


def run_developer_reply(ctx: RunContext, task: PlanTask, threads: list[Thread], diff: str,
                        gate: GateResult, model_key: str | None,
                        round_no: int) -> list[DeveloperReply]:
    """One reply per known open thread (the first one when the model repeats a thread);
    replies for unknown thread ids are dropped. [] when the call fails."""
    if not threads:
        return []
    if len(diff) > DIFF_LIMIT:
        diff = diff[:DIFF_LIMIT] + "\n…[diff truncated]"
    ctx.agent(AGENT, "working", f"answering review threads, round {round_no}", task.id, model_key)
    try:
        prompt = render(PROMPT, task=task, threads=threads, diff=diff, gate=_gate_summary(gate))
        try:
            out = ctx.llm.json(agent=AGENT, messages=[{"role": "user", "content": prompt}],
                               schema=DeveloperReplies, task_id=task.id, model_key=model_key,
                               prompt_name=PROMPT)
        except LLMOutputError as e:
            return _unavailable(ctx, task, e.errors[0] if e.errors else str(e))
        except Exception as e:  # noqa: BLE001 - a failed reply call never fails the task
            return _unavailable(ctx, task, f"{type(e).__name__}: {e}")
        known = {t.id for t in threads}
        replies: list[DeveloperReply] = []
        for r in out.replies:
            if r.thread_id in known:
                known.discard(r.thread_id)
                replies.append(r)
        counts = Counter(r.status for r in replies)
        ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                     f"task {task.id}: developer answered {len(replies)} of {len(threads)} review "
                     f"threads ({', '.join(f'{n} {s}' for s, n in sorted(counts.items())) or 'none'})",
                     task_id=task.id, round=round_no,
                     replies=[r.model_dump() for r in replies])
        return replies
    finally:
        ctx.agent(AGENT, "idle", "", task.id)


def _unavailable(ctx: RunContext, task: PlanTask, error: str) -> list[DeveloperReply]:
    ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT, f"developer replies unavailable: {error}",
                 task_id=task.id)
    return []
