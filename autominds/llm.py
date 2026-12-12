"""LLM client: text and schema-validated JSON calls on top of the gateway."""
from __future__ import annotations

import json as _json
import re
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from autominds.config import ModelsConfig, UnknownModel
from autominds.events import EventType
from autominds.gateway.core import AGENT_ROLE, Gateway

T = TypeVar("T", bound=BaseModel)

CUT_OFF = "length"  # finish_reason of a reply that hit max_tokens
CHARS_PER_TOKEN = 3.5  # rough prompt estimate when keeping a raised budget inside the context
CONTEXT_MARGIN = 1000  # tokens kept free for the estimate's error
# model key -> the output budget a cut-off reply needed (process-wide): a reasoning model that ran
# out once starts every later call with that budget instead of wasting a call first
LEARNED_BUDGET: dict[str, int] = {}

_FENCE = re.compile(r"```(?:json|JSON)?[ \t]*\n?(.*?)```", re.DOTALL)
_OPEN_TO_CLOSE = {"{": "}", "[": "]"}


class LLMOutputError(Exception):
    """The model never produced output that parses and validates."""

    def __init__(self, message: str, raw: str = "", errors: list[str] | None = None):
        super().__init__(message)
        self.raw = raw
        self.errors: list[str] = errors or []


def _span_end(text: str, start: int) -> int | None:
    """Index just past the bracket matching text[start], string- and escape-aware."""
    stack: list[str] = []
    in_str = escape = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if escape:
                escape = False
            elif c == "\\":
                escape = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in _OPEN_TO_CLOSE:
            stack.append(_OPEN_TO_CLOSE[c])
        elif stack and c == stack[-1]:
            stack.pop()
            if not stack:
                return i + 1
        elif c in "}]":
            return None
    return None


def _parse_span(text: str) -> Any:
    for m in re.finditer(r"[{\[]", text):
        end = _span_end(text, m.start())
        if end is None:
            continue
        try:
            return _json.loads(text[m.start():end])
        except ValueError:
            continue
    raise ValueError("no JSON object or array found")


def extract_json(text: str) -> Any:
    """Parse JSON from a model reply: fenced block first, else the outermost {...} / [...] span."""
    for m in _FENCE.finditer(text):
        try:
            return _parse_span(m.group(1))
        except ValueError:
            continue
    try:
        return _parse_span(text)
    except ValueError:
        raise ValueError(f"no parsable JSON in reply: {text[:200]!r}") from None


SCHEMA_ECHO = ("You replied with the JSON schema itself. Reply with the JSON object that the "
               "schema describes, filled in with your answer, not the schema.")


def _is_schema(raw: str) -> bool:
    try:
        data = extract_json(raw)
    except ValueError:
        return False
    return isinstance(data, dict) and (
        "$defs" in data or (data.get("type") == "object" and "properties" in data))


class LLM:
    def __init__(self, gateway: Gateway, run_id: str, models: ModelsConfig):
        self.gateway, self.run_id, self.models = gateway, run_id, models

    def _json_mode(self, agent: str, model_key: str) -> bool:
        try:
            return self.models.resolve(model_key)[0].json_mode
        except UnknownModel:  # pinned key removed by a live swap: the gateway falls to the ladder
            ladder = self.models.ladder(AGENT_ROLE[agent])
            model = self.models.models.get(ladder[0]) if ladder else None
            return model is not None and model.json_mode

    def _raised_budget(self, model_key: str, messages: list[dict], max_tokens: int) -> int:
        """Twice `max_tokens` for a reply that was cut off (a reasoning model can spend the whole
        budget thinking), kept inside the model's context; never lower than `max_tokens`."""
        try:
            context = self.models.resolve(model_key)[0].context
        except Exception:  # noqa: BLE001 - unknown or closed model: the gateway decides
            return max_tokens * 2
        prompt = int(sum(len(str(m.get("content") or "")) for m in messages) / CHARS_PER_TOKEN)
        return max(max_tokens, min(max_tokens * 2, context - prompt - CONTEXT_MARGIN))

    @staticmethod
    def _start_budget(model_key: str, max_tokens: int) -> int:
        return max(max_tokens, LEARNED_BUDGET.get(model_key, 0))

    def _learn(self, model_key: str, messages: list[dict], budget: int) -> int:
        raised = self._raised_budget(model_key, messages, budget)
        LEARNED_BUDGET[model_key] = max(LEARNED_BUDGET.get(model_key, 0), raised)
        return raised

    def _call(self, agent: str, messages: list[dict], task_id: int | None, model_key: str,
              max_tokens: int, temperature: float | None, json_mode: bool = False,
              prompt_name: str | None = None) -> tuple[str, str | None]:
        """-> (content, finish_reason)"""
        body: dict = {"model": model_key, "messages": messages, "max_tokens": max_tokens}
        if temperature is not None:
            body["temperature"] = temperature
        if json_mode and self._json_mode(agent, model_key):
            body["response_format"] = {"type": "json_object"}
        extra = {"prompt_name": prompt_name} if prompt_name else {}  # provenance, never in the body
        resp = self.gateway.chat(self.run_id, agent, task_id, body, **extra)
        try:
            choice = resp["choices"][0]
            return choice["message"].get("content") or "", choice.get("finish_reason")
        except (KeyError, IndexError, TypeError, AttributeError):
            return "", None  # an empty reply: JSON callers re-ask with the parse error

    def _default_key(self, agent: str) -> str:
        ladder = self.models.ladder(AGENT_ROLE[agent])
        if not ladder:
            msg = f"no model available for role {AGENT_ROLE[agent]}"
            raise LLMOutputError(msg, raw="", errors=[msg])
        return ladder[0]

    def text(self, agent: str, messages: list[dict], task_id: int | None = None,
             model_key: str | None = None, max_tokens: int = 4096,
             temperature: float = 0.2, prompt_name: str | None = None) -> str:
        key = model_key or self._default_key(agent)
        max_tokens = self._start_budget(key, max_tokens)
        content, finish = self._call(agent, messages, task_id, key, max_tokens, temperature,
                                     prompt_name=prompt_name)
        if content or finish != CUT_OFF:
            return content  # a partial text is still usable
        budget = self._learn(key, messages, max_tokens)
        if budget == max_tokens:
            return content
        content, _ = self._call(agent, messages, task_id, key, budget, temperature,
                                prompt_name=prompt_name)
        return content

    def _attempt(self, agent: str, messages: list[dict], schema: type[T], task_id: int | None,
                 key: str, max_tokens: int,
                 prompt_name: str | None = None) -> tuple[T | None, str, list[str]]:
        """Up to two calls on one model, the second carrying the errors. -> (result, raw, errors)"""
        msgs = list(messages)
        raw = ""
        errors: list[str] = []
        budget = self._start_budget(key, max_tokens)
        for n in range(2):
            raw, finish = self._call(agent, msgs, task_id, key, budget, 0.2, json_mode=True,
                                     prompt_name=prompt_name)
            try:
                return schema.model_validate(extract_json(raw)), raw, ""
            except ValidationError as e:
                errors = ([SCHEMA_ECHO] if _is_schema(raw) else
                          [f"{'.'.join(map(str, d['loc'])) or '(root)'}: {d['msg']}" for d in e.errors()])
            except ValueError as e:
                errors = [f"Reply is not valid JSON: {e}"]
            if n == 0 and finish == CUT_OFF:
                # the same question with room to finish: an empty assistant turn plus a note about
                # "the required schema" got the schema itself back from a reasoning model
                budget = self._learn(key, msgs, budget)
            elif n == 0:
                msgs = msgs + [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": (
                        "Your previous reply was invalid:\n" + "\n".join(errors) +
                        "\nReply again with only the corrected JSON, matching the required schema.")},
                ]
        return None, raw, errors

    def json(self, agent: str, messages: list[dict], schema: type[T], task_id: int | None = None,
             model_key: str | None = None, max_tokens: int = 8192,
             prompt_name: str | None = None) -> T:
        ladder = self.models.ladder(AGENT_ROLE[agent])
        first = model_key or self._default_key(agent)
        result, raw, errors = self._attempt(agent, messages, schema, task_id, first, max_tokens,
                                                  prompt_name)
        if result is not None:
            return result
        second = next((k for k in ladder if k != first), None)
        if second is not None:
            self.gateway.bus.emit(
                self.run_id, EventType.ESCALATION, agent,
                f"{agent}: invalid JSON from {first}, escalating to {second}",
                task_id=task_id, **{"from": first, "to": second})
            result, raw, errors = self._attempt(agent, messages, schema, task_id, second,
                                                      max_tokens, prompt_name)
            if result is not None:
                return result
        raise LLMOutputError(f"{agent}: no valid {schema.__name__} after retries",
                             raw=raw, errors=errors)
