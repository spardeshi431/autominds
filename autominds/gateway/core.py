"""Model gateway: the single place every model call passes through."""
from __future__ import annotations

import json
import time
from contextlib import ExitStack
from typing import Callable, Iterator

import httpx

from autominds.config import ModelCfg, ModelNotAllowed, ModelsConfig, ProviderCfg, UnknownModel
from autominds.db import DB, now_iso
from autominds.events import EventBus, EventType
from autominds.gateway import usage as U

UPSTREAM_TIMEOUT = httpx.Timeout(300.0, connect=10.0)
RETRY_DELAYS = (1, 3)

AGENT_ROLE = {r: r for r in (
    "scout", "standards", "analyst", "planner", "developer", "reviewer", "qa", "reporter", "probe",
)}
AGENT_ROLE["bakeoff"] = "developer"


class GatewayError(Exception):
    """A call could not be served. `status` and `payload` are what an HTTP caller should see."""

    def __init__(self, message: str, status: int = 502, payload: dict | str | None = None):
        super().__init__(message)
        self.status = status
        self.payload = payload if payload is not None else {
            "error": {"message": message, "type": "gateway_error"}}


class _AttemptFailed(Exception):
    def __init__(self, message: str, retryable: bool, status: int | None = None, payload=None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status
        self.payload = payload


def _status_failure(status: int, text: str) -> _AttemptFailed:
    try:
        payload = json.loads(text)
    except ValueError:
        payload = {"error": {"message": text, "type": "upstream_error"}}
    return _AttemptFailed(f"upstream HTTP {status}: {text[:300]}",
                          status == 429 or status >= 500, status, payload)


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

    def chat(self, run_id: str, agent: str, task_id: int | None, body: dict) -> dict:
        def attempt(model, provider, payload):
            try:
                resp = self.http.post(self._url(provider), json=payload,
                                      headers=self._headers(provider))
            except (httpx.TimeoutException, httpx.TransportError) as e:
                raise _AttemptFailed(f"{type(e).__name__}: {e}", True) from e
            if resp.status_code != 200:
                raise _status_failure(resp.status_code, resp.text)
            return resp.json()

        key, model, provider, t0, data = self._drive(run_id, agent, task_id, body, False, attempt)
        got = U.extract_usage(data)
        estimated = got is None
        p, c, provider_cost = got or (U.estimate_tokens(U.prompt_text(body)),
                                      U.estimate_tokens(U.completion_text(data)), None)
        self._record(run_id, agent, task_id, key, model, provider, t0, p, c, estimated,
                     provider_cost, "ok", None, False, body, data)
        return data

    def chat_stream(self, run_id: str, agent: str, task_id: int | None, body: dict) -> Iterator[bytes]:
        stack = ExitStack()

        def attempt(model, provider, payload):
            try:
                resp = stack.enter_context(self.http.stream(
                    "POST", self._url(provider), json=payload, headers=self._headers(provider)))
                if resp.status_code != 200:
                    resp.read()
                    raise _status_failure(resp.status_code, resp.text)
                lines = _raw_lines(resp.iter_bytes())
                return lines, next(lines, None)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                stack.close()
                raise _AttemptFailed(f"{type(e).__name__}: {e}", True) from e
            except _AttemptFailed:
                stack.close()
                raise

        with stack:
            key, model, provider, t0, (lines, first) = self._drive(
                run_id, agent, task_id, body, True, attempt)
            usage, parts, error, status = None, [], None, "ok"
            try:
                line = first
                while line is not None:
                    text_line = line.rstrip(b"\r\n").decode("utf-8", "replace")
                    if text_line.startswith("data:") and "[DONE]" not in text_line:
                        try:
                            chunk = json.loads(text_line[5:])
                        except ValueError:
                            chunk = {}
                        usage = U.extract_usage(chunk) or usage
                        parts.append(U.delta_text(chunk))
                    yield line
                    line = next(lines, None)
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
                p, c, provider_cost = usage or (U.estimate_tokens(U.prompt_text(body)),
                                                U.estimate_tokens(text), None)
                self._record(run_id, agent, task_id, key, model, provider, t0, p, c, usage is None,
                             provider_cost, status, error, True, body, {"content": text})

    # ---- shared retry / fallback driver -----------------------------------------------------

    def _order(self, agent: str, body: dict) -> list[str]:
        ladder = self.cfg.ladder(AGENT_ROLE.get(agent, agent))
        requested = body.get("model")
        if not requested or requested == "auto":
            return ladder
        return [requested] + [k for k in ladder if k != requested]

    def _drive(self, run_id, agent, task_id, body, stream, attempt):
        """Try each model in order with retries. Returns (key, model, provider, t0, result)."""
        order = self._order(agent, body)
        if not order:
            raise GatewayError(f"no models available for agent {agent!r}")
        last = "no attempt made"
        for i, key in enumerate(order):
            try:
                model, provider = self.cfg.resolve(key)
            except (ModelNotAllowed, UnknownModel) as e:
                status = 403 if isinstance(e, ModelNotAllowed) else 400
                msg = str(e.args[0]) if e.args else key
                self._record(run_id, agent, task_id, key, None, None, time.monotonic(), 0, 0, False,
                             None, "error", msg, stream, body, None)
                raise GatewayError(msg, status, {"error": {"message": msg, "type": "invalid_request_error"}})
            payload = dict(body, model=model.model_id)
            if provider.usage_accounting:
                payload["usage"] = {"include": True}
            for n in range(len(RETRY_DELAYS) + 1):
                t0 = time.monotonic()
                try:
                    return key, model, provider, t0, attempt(model, provider, payload)
                except _AttemptFailed as e:
                    last = str(e)
                    self._record(run_id, agent, task_id, key, model, provider, t0, 0, 0, False,
                                 None, "error", last, stream, body, None)
                    if not e.retryable:
                        raise GatewayError(last, e.status or 502, e.payload) from e
                    if n < len(RETRY_DELAYS):
                        self.bus.emit(run_id, EventType.RETRY, agent, f"{key} retry {n + 1}: {last}",
                                      task_id, model_key=key, attempt=n + 1)
                        self.sleep(RETRY_DELAYS[n])
            if i + 1 < len(order):
                self.bus.emit(run_id, EventType.FALLBACK, agent, f"{key} -> {order[i + 1]}", task_id,
                              from_model=key, to_model=order[i + 1], reason=last)
        msg = f"all models failed for agent {agent!r}; last error: {last}"
        self.bus.emit(run_id, EventType.ERROR, agent, msg, task_id)
        raise GatewayError(msg)

    # ---- helpers ----------------------------------------------------------------------------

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
                prompt, completion, estimated, provider_cost, status, error, stream, body, response):
        call_id = self.db.insert(
            "llm_calls", run_id=run_id, agent=agent, task_id=task_id, model_key=key,
            provider=provider.name if provider else None, ts_start=now_iso(),
            latency_ms=int((time.monotonic() - t0) * 1000), prompt_tokens=prompt,
            completion_tokens=completion, tokens_estimated=int(estimated),
            cost_usd=U.cost_usd(model, prompt, completion) if model and status == "ok" else 0.0,
            provider_cost_usd=provider_cost, status=status, error=error, stream=int(stream),
            request_json=json.dumps(body, default=str),
            response_json=json.dumps(response, default=str) if response is not None else None)
        if status == "ok":
            cost = U.cost_usd(model, prompt, completion)
            self.bus.emit(run_id, EventType.LLM_CALL, agent,
                          f"{key} {prompt}+{completion} tok ${cost:.6f}", task_id, call_id=call_id,
                          model_key=key, prompt_tokens=prompt, completion_tokens=completion,
                          cost_usd=cost)
        return call_id
