"""LLM client: text and schema-validated JSON calls on top of the gateway."""
from __future__ import annotations

import json as _json
import re
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from autominds.config import ModelNotAllowed, ModelsConfig, UnknownModel
from autominds.events import EventType
from autominds.gateway import usage as U
from autominds.gateway.core import AGENT_ROLE, Gateway

T = TypeVar("T", bound=BaseModel)

JSON_MAX_TOKENS = 16384  # reasoning models spend most of a small budget before the JSON starts
JSON_MAX_TOKENS_CAP = 32768  # ceiling when a cut-off reply is asked for again
MIN_OUTPUT_TOKENS = 1024  # never ask for less, even when the prompt nearly fills the context
PROMPT_MARGIN_TOKENS = 512  # the prompt estimate is rough (4 characters a token)
_TRUNCATED = (
    "Your previous reply was cut off at the output token limit before the JSON was complete. "
    "Reply again with only the complete JSON matching the required schema. Keep free-text "
    "fields short and do not explain or think aloud outside the JSON.")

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

    def _output_cap(self, model_key: str, messages: list[dict] | None = None) -> int:
        """Largest output budget to ask a model for: at most three quarters of its (real) context
        window, and no more than what the prompt leaves of it."""
        try:
            context = self.models.resolve(model_key)[0].context
        except (UnknownModel, ModelNotAllowed):  # the gateway decides where the call goes
            return JSON_MAX_TOKENS_CAP
        cap = min(JSON_MAX_TOKENS_CAP, context * 3 // 4)
        if messages:
            room = context - U.estimate_tokens(U.prompt_text({"messages": messages}))
            cap = min(cap, max(MIN_OUTPUT_TOKENS, room - PROMPT_MARGIN_TOKENS))
        return cap

    def _call(self, agent: str, messages: list[dict], task_id: int | None, model_key: str,
              max_tokens: int, temperature: float | None, json_mode: bool = False,
              prompt_name: str | None = None) -> str:
        return self._complete(agent, messages, task_id, model_key, max_tokens, temperature,
                              json_mode, prompt_name)[0]

    def _complete(self, agent: str, messages: list[dict], task_id: int | None, model_key: str,
                  max_tokens: int, temperature: float | None, json_mode: bool = False,
                  prompt_name: str | None = None,
                  served: dict | None = None) -> tuple[str, str | None]:
        """-> (content, finish_reason); finish_reason "length" means the reply was cut off.
        `served` receives the key of the model that answered (the gateway may fall back)."""
        body: dict = {"model": model_key, "messages": messages, "max_tokens": max_tokens}
        if temperature is not None:
            body["temperature"] = temperature
        if json_mode and self._json_mode(agent, model_key):
            body["response_format"] = {"type": "json_object"}
        extra: dict = {"prompt_name": prompt_name} if prompt_name else {}  # never in the body
        if served is not None:
            extra["served"] = served
        resp = self.gateway.chat(self.run_id, agent, task_id, body, **extra)
        try:
            choice = resp["choices"][0]
            reason = choice.get("finish_reason") if isinstance(choice, dict) else None
            return choice["message"].get("content") or "", reason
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
        return self._call(agent, messages, task_id, key, max_tokens, temperature,
                          prompt_name=prompt_name)

    def _attempt(self, agent: str, messages: list[dict], schema: type[T], task_id: int | None,
                 key: str, max_tokens: int, prompt_name: str | None = None
                 ) -> tuple[T | None, str, list[str], str]:
        """Up to two calls on one model, the second carrying the errors.
        -> (result, raw, errors, key of the model that answered)

        A reply cut off at the token limit is not replayed (its errors would only describe the
        cut): the second call repeats the original messages with a larger budget instead. When
        the gateway had to fall back, the second call goes to the model that answered."""
        msgs = list(messages)
        raw = ""
        errors: list[str] = []
        max_tokens = min(max_tokens, self._output_cap(key, messages))
        for n in range(2):
            served: dict = {}
            raw, reason = self._complete(agent, msgs, task_id, key, max_tokens, 0.2,
                                         json_mode=True, prompt_name=prompt_name, served=served)
            key = served.get("model_key") or key
            try:
                return schema.model_validate(extract_json(raw)), raw, "", key
            except ValidationError as e:
                errors = [f"{'.'.join(map(str, d['loc'])) or '(root)'}: {d['msg']}" for d in e.errors()]
            except ValueError as e:
                errors = [f"Reply is not valid JSON: {e}"]
            if reason == "length":
                errors = [f"reply cut off at max_tokens={max_tokens}", *errors]
                if n == 0:
                    max_tokens = max(max_tokens, min(max_tokens * 2,
                                                     self._output_cap(key, messages)))
                    msgs = list(messages) + [{"role": "user", "content": _TRUNCATED}]
                continue
            if n == 0:
                msgs = msgs + [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": (
                        "Your previous reply was invalid:\n" + "\n".join(errors) +
                        "\nReply again with only the corrected JSON, matching the required schema.")},
                ]
        return None, raw, errors, key

    def json(self, agent: str, messages: list[dict], schema: type[T], task_id: int | None = None,
             model_key: str | None = None, max_tokens: int = JSON_MAX_TOKENS,
             prompt_name: str | None = None) -> T:
        ladder = self.models.ladder(AGENT_ROLE[agent])
        first = model_key or self._default_key(agent)
        result, raw, errors, answered = self._attempt(agent, messages, schema, task_id, first,
                                                      max_tokens, prompt_name)
        if result is not None:
            return result
        # one more model for a quality failure (bad JSON), never one already tried: the gateway
        # handles availability itself, so escalations do not stack on its fallbacks
        second = next((k for k in ladder if k not in (first, answered)), None)
        if second is not None:
            self.gateway.bus.emit(
                self.run_id, EventType.ESCALATION, agent,
                f"{agent}: invalid JSON from {answered}, escalating to {second}",
                task_id=task_id, **{"from": answered, "to": second})
            result, raw, errors, _ = self._attempt(agent, messages, schema, task_id, second,
                                                   max_tokens, prompt_name)
            if result is not None:
                return result
        raise LLMOutputError(f"{agent}: no valid {schema.__name__} after retries",
                             raw=raw, errors=errors)
