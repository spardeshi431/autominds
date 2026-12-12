"""Model gateway: the single place every model call passes through."""
from __future__ import annotations

import itertools
import json
import time
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Callable, Iterator

import httpx

from autominds.config import ModelCfg, ModelNotAllowed, ModelsConfig, ProviderCfg, UnknownModel
from autominds.db import DB
from autominds.events import EventBus, EventType
from autominds.gateway import usage as U

UPSTREAM_TIMEOUT = httpx.Timeout(300.0, connect=10.0)
RETRY_DELAYS = (5,)  # one retry on the same model (2 failures), then the next model on the ladder
MAX_WAIT_PER_MODEL_S = 10  # Retry-After included
RETRY_STATUSES = frozenset({408, 409, 425, 429})  # plus every 5xx
# OpenRouter routing a client could use to reach a model the gateway did not pick
ROUTING_FIELDS = frozenset({"models", "route", "provider"})
OUTPUT_FIELDS = ("max_tokens", "max_completion_tokens")
PROMPT_CHARS_PER_TOKEN = 3  # conservative: JSON-encoded messages and tools, code-heavy
CONTEXT_MARGIN = 256
MIN_OUTPUT_TOKENS = 1024


HANDS_OUTPUT_CEILING = 16384


def _prompt_tokens(payload: dict) -> int:
    return (len(json.dumps(payload.get("messages", []), ensure_ascii=False))
            + len(json.dumps(payload.get("tools", []), ensure_ascii=False))) // PROMPT_CHARS_PER_TOKEN


def widen_output(payload: dict, context: int, ceiling: int = HANDS_OUTPUT_CEILING) -> None:
    """The coding agent asks the same output size every step (opencode's limit.output). A
    reasoning model can think through a whole edit before writing it, and a step cut off with no
    tool call ends the session with nothing done. Give the step the room the context has left, up
    to `ceiling`: opencode still compacts on its own figure, and a model that stops early costs
    nothing more."""
    room = min(ceiling, context - _prompt_tokens(payload) - CONTEXT_MARGIN)
    for field in OUTPUT_FIELDS:
        want = payload.get(field)
        if isinstance(want, int) and want < room:
            payload[field] = room


def clamp_output(payload: dict, context: int) -> None:
    """Keep prompt + requested output inside the model's context: a vLLM-style server rejects a
    request that does not fit (opencode asks 32000 output tokens by default)."""
    room = max(MIN_OUTPUT_TOKENS, context - _prompt_tokens(payload) - CONTEXT_MARGIN)
    for field in OUTPUT_FIELDS:
        want = payload.get(field)
        if isinstance(want, int) and want > room:
            payload[field] = room

AGENT_ROLE = {r: r for r in (
    "scout", "standards", "analyst", "planner", "developer", "reviewer", "qa", "reporter", "probe",
)}
AGENT_ROLE["bakeoff"] = "developer"
AGENT_ROLE["browser"] = "qa"  # the browser check runs on the QA models


class GatewayError(Exception):
    """A call could not be served. `status` and `payload` are what an HTTP caller should see."""

    def __init__(self, message: str, status: int = 502, payload: dict | str | None = None):
        super().__init__(message)
        self.status = status
        self.payload = payload if payload is not None else {
            "error": {"message": message, "type": "gateway_error"}}


class _AttemptFailed(Exception):
    """`retryable`: transient, try the same model again; otherwise fall back at once."""

    def __init__(self, message: str, retryable: bool, status: int | None = None, payload=None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status
        self.payload = payload
        self.retry_after = retry_after


def _retry_after(headers) -> float | None:
    value = (headers or {}).get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _status_failure(status: int, text: str, headers=None) -> _AttemptFailed:
    try:
        payload = json.loads(text)
    except ValueError:
        payload = {"error": {"message": text, "type": "upstream_error"}}
    return _AttemptFailed(f"upstream HTTP {status}: {text[:300]}",
                          status in RETRY_STATUSES or status >= 500, status, payload,
                          _retry_after(headers))


def _error_chunk(line: bytes) -> str | None:
    """The error message when an SSE data line carries an error instead of a completion."""
    text = line.strip()
    if not text.startswith(b"data:"):
        return None
    try:
        obj = json.loads(text[5:])
    except ValueError:
        return None
    if isinstance(obj, dict) and obj.get("error") and not obj.get("choices"):
        err = obj["error"]
        return str(err.get("message") if isinstance(err, dict) else err)[:300]
    return None


def _raw_lines(chunks: Iterator[bytes]) -> Iterator[bytes]:
    """Re-frame a byte stream into lines split only on b"\\n", bytes preserved exactly."""
    buf = b""
    for chunk in chunks:
        buf += chunk
        while (i := buf.find(b"\n")) >= 0:
            yield buf[:i + 1]
            buf = buf[i + 1:]
    if buf:
        yield buf


class Gateway:
    def __init__(self, cfg: ModelsConfig, db: DB, bus: EventBus,
                 http: httpx.Client | None = None, sleep: Callable[[float], None] = time.sleep):
        self.cfg, self.db, self.bus, self.sleep = cfg, db, bus, sleep
        self.http = http or httpx.Client(timeout=UPSTREAM_TIMEOUT)

    def allowed_models(self) -> list[str]:
        return [k for k in self.cfg.models if self._is_allowed(k)]

    def _is_allowed(self, key: str) -> bool:
        try:
            self.cfg.resolve(key)
            return True
        except (ModelNotAllowed, UnknownModel):
            return False

    # ---- public API -------------------------------------------------------------------------

    def chat(self, run_id: str, agent: str, task_id: int | None, body: dict,
             fallback: bool = True, retry: bool = True, prompt_name: str | None = None) -> dict:
        """One completion. `fallback=False` serves only the requested model and `retry=False`
        makes a single attempt (a model test must not report another model's answer)."""
        def attempt(model, provider, payload):
            try:
                resp = self.http.post(self._url(provider), json=payload,
                                      headers=self._headers(provider))
            except (httpx.TimeoutException, httpx.TransportError) as e:
                raise _AttemptFailed(f"{type(e).__name__}: {e}", True) from e
            if resp.status_code != 200:
                raise _status_failure(resp.status_code, resp.text, resp.headers)
            try:
                data = resp.json()
            except ValueError as e:
                raise _AttemptFailed(f"upstream 200 with a non-JSON body: {resp.text[:300]}",
                                     True) from e
            if not isinstance(data, dict) or not data.get("choices"):
                raise _AttemptFailed(f"upstream 200 without choices: {str(data)[:300]}", True)
            return data

        key, model, provider, t0, data = self._drive(run_id, agent, task_id, body, False, attempt,
                                                     fallback=fallback, retry=retry,
                                                     prompt_name=prompt_name)
        got = U.extract_usage(data)
        estimated = got is None
        p, c, provider_cost = got or (U.estimate_tokens(U.prompt_text(body)),
                                      U.estimate_tokens(U.completion_text(data)), None)
        self._record(run_id, agent, task_id, key, model, provider, t0, p, c, estimated,
                     provider_cost, "ok", None, False, body, data,
                     self._prompt_name(agent, prompt_name))
        return data

    def chat_stream(self, run_id: str, agent: str, task_id: int | None, body: dict,
                    prompt_name: str | None = None) -> Iterator[bytes]:
        stack = ExitStack()

        def attempt(model, provider, payload):
            try:
                resp = stack.enter_context(self.http.stream(
                    "POST", self._url(provider), json=payload, headers=self._headers(provider)))
                if resp.status_code != 200:
                    resp.read()
                    raise _status_failure(resp.status_code, resp.text, resp.headers)
                lines = _raw_lines(resp.iter_bytes())
                head: list[bytes] = []  # up to the first data line, which may be an error
                for line in lines:
                    head.append(line)
                    if line.strip().startswith(b"data:"):
                        if (err := _error_chunk(line)) is not None:
                            raise _AttemptFailed(f"upstream stream error: {err}", True)
                        break
                return lines, head
            except (httpx.TimeoutException, httpx.TransportError) as e:
                stack.close()
                raise _AttemptFailed(f"{type(e).__name__}: {e}", True) from e
            except _AttemptFailed:
                stack.close()
                raise

        with stack:
            key, model, provider, t0, (lines, head) = self._drive(
                run_id, agent, task_id, body, True, attempt, prompt_name=prompt_name)
            usage, parts, error, status = None, [], None, "ok"
            tool_calls: dict[int, dict] = {}
            try:
                for line in itertools.chain(head, lines):
                    text_line = line.rstrip(b"\r\n").decode("utf-8", "replace")
                    if text_line.startswith("data:") and "[DONE]" not in text_line:
                        try:
                            chunk = json.loads(text_line[5:])
                        except ValueError:
                            chunk = {}
                        usage = U.extract_usage(chunk) or usage
                        parts.append(U.delta_text(chunk))
                        U.merge_tool_call_deltas(tool_calls, chunk)
                    yield line
            except (httpx.TimeoutException, httpx.TransportError) as e:
                status, error = "error", f"{type(e).__name__}: {e}"
                self.bus.emit(run_id, EventType.ERROR, agent,
                              f"{key} stream failed mid-stream: {error}", task_id, model_key=key)
                yield ("data: " + json.dumps({"error": {"message": error, "type": "upstream_error"}})
                       + "\n\n").encode()
            except GeneratorExit:
                status, error = "error", "client closed stream"
                raise
            finally:
                text = "".join(parts)
                calls = [tool_calls[i] for i in sorted(tool_calls)]
                stored = {"content": text, **({"tool_calls": calls} if calls else {})}
                p, c, provider_cost = usage or (
                    U.estimate_tokens(U.prompt_text(body)),
                    U.estimate_tokens(text + "".join(t["function"]["arguments"] for t in calls)),
                    None)
                self._record(run_id, agent, task_id, key, model, provider, t0, p, c, usage is None,
                             provider_cost, status, error, True, body, stored,
                             self._prompt_name(agent, prompt_name))

    # ---- shared retry / fallback driver -----------------------------------------------------

    def _order(self, agent: str, body: dict, fallback: bool = True) -> list[str]:
        ladder = self.cfg.ladder(AGENT_ROLE.get(agent, agent))
        requested = body.get("model")
        if not requested or requested == "auto":
            return ladder if fallback else ladder[:1]
        if not fallback:
            return [requested]
        return [requested] + [k for k in ladder if k != requested]

    def _refuse(self, run_id, agent, task_id, key, body, stream, exc, status, prompt_name=None):
        msg = str(exc.args[0]) if exc.args else key
        self._record(run_id, agent, task_id, key, None, None, time.monotonic(), 0, 0, False,
                     None, "error", msg, stream, body, None,
                     self._prompt_name(agent, prompt_name))
        raise GatewayError(msg, status, {"error": {"message": msg, "type": "invalid_request_error"}})

    def _drive(self, run_id, agent, task_id, body, stream, attempt, fallback=True, retry=True,
               prompt_name=None):
        """Try each model in order: transient failures are retried on the same model (backoff,
        Retry-After, at most MAX_WAIT_PER_MODEL_S of waiting), any other failure falls back to
        the next model at once. Returns (key, model, provider, t0, result)."""
        order = self._order(agent, body, fallback)
        if not order:
            raise GatewayError(f"no models available for agent {agent!r}")
        last, final = "no attempt made", None
        delays = RETRY_DELAYS if retry else ()
        for i, key in enumerate(order):
            try:
                model, provider = self.cfg.resolve(key)
            except UnknownModel as e:
                if i + 1 < len(order):  # removed by a live model swap: go on down the ladder
                    self.bus.emit(run_id, EventType.FALLBACK, agent,
                                  f"model {key} is no longer configured; using {order[i + 1]}",
                                  task_id, from_model=key, to_model=order[i + 1],
                                  reason="unknown model")
                    continue
                self._refuse(run_id, agent, task_id, key, body, stream, e, 400, prompt_name)
            except ModelNotAllowed as e:
                self._refuse(run_id, agent, task_id, key, body, stream, e, 403, prompt_name)
            payload = {k: v for k, v in body.items() if k not in ROUTING_FIELDS}
            payload["model"] = model.model_id
            if AGENT_ROLE.get(agent) == "developer":
                widen_output(payload, model.context)
            clamp_output(payload, model.context)
            if provider.usage_accounting:
                payload["usage"] = {"include": True}
            if stream:  # usage arrives in the final chunk only when asked for
                payload["stream_options"] = {"include_usage": True,
                                             **(body.get("stream_options") or {})}
            waited = 0.0
            for n in range(len(delays) + 1):
                t0 = time.monotonic()
                try:
                    return key, model, provider, t0, attempt(model, provider, payload)
                except _AttemptFailed as e:
                    last, final = str(e), e
                    self._record(run_id, agent, task_id, key, model, provider, t0, 0, 0, False,
                                 None, "error", last, stream, body, None,
                                 self._prompt_name(agent, prompt_name))
                    if not e.retryable or n >= len(delays):
                        break
                    delay = min(max(delays[n], e.retry_after or 0), MAX_WAIT_PER_MODEL_S - waited)
                    if delay <= 0:
                        break
                    self.bus.emit(run_id, EventType.RETRY, agent, f"{key} retry {n + 1}: {last}",
                                  task_id, model_key=key, attempt=n + 1, delay_s=delay)
                    self.sleep(delay)
                    waited += delay
            if i + 1 < len(order):
                self.bus.emit(run_id, EventType.FALLBACK, agent, f"{key} -> {order[i + 1]}", task_id,
                              from_model=key, to_model=order[i + 1], reason=last)
        msg = f"all models failed for agent {agent!r}; last error: {last}"
        self.bus.emit(run_id, EventType.ERROR, agent, msg, task_id)
        if final is not None and not final.retryable and final.status:
            raise GatewayError(last, final.status, final.payload)  # the upstream's own answer
        raise GatewayError(msg)

    # ---- helpers ----------------------------------------------------------------------------

    @staticmethod
    def _prompt_name(agent: str, prompt_name: str | None) -> str | None:
        """The coding agent's own calls arrive over HTTP with no label: its brief is the prompt."""
        return prompt_name or ("developer_brief" if agent == "developer" else None)

    @staticmethod
    def _url(provider: ProviderCfg) -> str:
        return provider.base_url.rstrip("/") + "/chat/completions"

    @staticmethod
    def _headers(provider: ProviderCfg) -> dict[str, str]:
        headers = dict(provider.extra_headers)
        key = provider.api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _record(self, run_id, agent, task_id, key, model: ModelCfg | None, provider, t0,
                prompt, completion, estimated, provider_cost, status, error, stream, body, response,
                prompt_name=None):
        latency_s = time.monotonic() - t0
        started = datetime.now(UTC) - timedelta(seconds=latency_s)  # when the call began
        call_id = self.db.insert(
            "llm_calls", run_id=run_id, agent=agent, task_id=task_id, model_key=key,
            provider=provider.name if provider else None, ts_start=started.isoformat(),
            latency_ms=int(latency_s * 1000), prompt_tokens=prompt,
            completion_tokens=completion, tokens_estimated=int(estimated),
            cost_usd=U.cost_usd(model, prompt, completion) if model and status == "ok" else 0.0,
            provider_cost_usd=provider_cost, status=status, error=error, stream=int(stream),
            prompt_name=prompt_name, request_json=json.dumps(body, default=str),
            response_json=json.dumps(response, default=str) if response is not None else None)
        if status == "ok":
            cost = U.cost_usd(model, prompt, completion)
            self.bus.emit(run_id, EventType.LLM_CALL, agent,
                          f"{key} {prompt}+{completion} tok ${cost:.6f}", task_id, call_id=call_id,
                          model_key=key, prompt_tokens=prompt, completion_tokens=completion,
                          cost_usd=cost)
        return call_id
