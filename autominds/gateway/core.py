"""Model gateway: the single place every model call passes through."""
from __future__ import annotations

import itertools
import json
import logging
import threading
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
from autominds.stops import STOPS, StopSwitch

log = logging.getLogger(__name__)

UPSTREAM_TIMEOUT = httpx.Timeout(300.0, connect=10.0)
RETRY_DELAYS = (2, 5, 10)  # backoff on one model; only the last model left uses all of them
ATTEMPTS_BEFORE_FALLBACK = 2  # tries on one model while another model is left to fall back to
MAX_MODELS_PER_CALL = 2  # models actually tried by one call (skipped dead models do not count)
MAX_WAIT_PER_CALL_S = 20  # total backoff of one call, Retry-After included
MAX_WAIT_PER_MODEL_S = MAX_WAIT_PER_CALL_S  # kept for callers of the old name
RETRY_STATUSES = frozenset({408, 409, 425, 429})  # plus every 5xx
QUOTA_COOLDOWN_S = 3600  # how long a spent quota is skipped when the upstream gives no reset time
GONE_COOLDOWN_S = 3600  # how long a model the provider does not serve (404/410) is skipped
GONE_STATUSES = frozenset({404, 410})
_QUOTA_WORDS = ("per-day", "per day", "per-month", "per month", "daily", "quota")
_SHARED_FREE_QUOTA = "free-models-per-day"  # OpenRouter: one cap shared by every :free model
DEMOTE_MIN_ATTEMPTS = 4  # live feedback: attempts on a model in a run before its error rate counts
DEMOTE_ERROR_RATE = 0.5  # ... and the failure share above which it moves to the ladder's end
CACHE_MIN_CHARS = 4000  # prompt-caching hint only for a long, reusable prefix
_CACHE_HINT_IDS = ("anthropic/", "google/gemini")  # OpenRouter honours cache_control for these
# what the gateway answers when no model has quota left or the run was stopped: statuses an
# OpenAI-compatible client does not retry (429/409 would make the coding agent loop on them)
QUOTA_STATUS = 402
STOPPED_STATUS = 403
# OpenRouter routing a client could use to reach a model the gateway did not pick
ROUTING_FIELDS = frozenset({"models", "route", "provider"})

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
    """`retryable`: transient, try the same model again; otherwise fall back at once."""

    def __init__(self, message: str, retryable: bool, status: int | None = None, payload=None,
                 retry_after: float | None = None, quota_until: float | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status
        self.payload = payload
        self.retry_after = retry_after
        self.quota_until = quota_until  # epoch seconds: a spent quota, skip the model until then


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


def _epoch(value, now: float) -> float | None:
    """A rate-limit reset header as epoch seconds: epoch ms, epoch s, or seconds from now."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v > 1e12:
        return v / 1000
    return v if v > 1e9 else now + v


def _quota_until(status: int, payload, headers, now: float) -> float | None:
    """When a 429 is a spent quota (a daily or monthly cap, not a burst limit), the epoch second
    it resets; None for an ordinary rate limit. Waiting out a quota with backoff only burns time."""
    if status != 429:
        return None
    err = payload.get("error") if isinstance(payload, dict) else None
    err = err if isinstance(err, dict) else {}
    meta = err.get("metadata") if isinstance(err.get("metadata"), dict) else {}
    upstream = meta.get("headers") if isinstance(meta.get("headers"), dict) else {}
    hdrs = {str(k).lower(): v for k, v in {**upstream, **dict(headers or {})}.items()}
    reset = _epoch(hdrs.get("x-ratelimit-reset"), now)
    message = str(err.get("message") or "").lower()
    spent = str(hdrs.get("x-ratelimit-remaining", "")).strip() == "0"
    if any(w in message for w in _QUOTA_WORDS) or (
            spent and reset is not None and reset - now > MAX_WAIT_PER_CALL_S):
        return reset if reset is not None and reset > now else now + QUOTA_COOLDOWN_S
    return None


def _status_failure(status: int, text: str, headers=None, now: float | None = None) -> _AttemptFailed:
    try:
        payload = json.loads(text)
    except ValueError:
        payload = {"error": {"message": text, "type": "upstream_error"}}
    now = time.time() if now is None else now
    quota = _quota_until(status, payload, headers, now)
    if quota is None and status in GONE_STATUSES:  # the provider does not serve this model
        quota = now + GONE_COOLDOWN_S
    retryable = quota is None and (status in RETRY_STATUSES or status >= 500)
    return _AttemptFailed(f"upstream HTTP {status}: {text[:300]}", retryable, status, payload,
                          _retry_after(headers), quota)


def _unavailable_reason(e: _AttemptFailed) -> str:
    if e.status in GONE_STATUSES:
        return f"not served by the provider (HTTP {e.status})"
    return "request quota spent"


def _cache_hints(payload: dict, model: ModelCfg, provider: ProviderCfg) -> None:
    """Mark the long system prompt cacheable where OpenRouter needs an explicit hint (Anthropic,
    Gemini); every other model is cached automatically or not at all, so it is left untouched."""
    if "openrouter.ai" not in provider.base_url or not model.model_id.startswith(_CACHE_HINT_IDS):
        return
    messages = payload.get("messages")
    if not isinstance(messages, list) or any(
            isinstance(m, dict) and isinstance(m.get("content"), list)
            and any(isinstance(p, dict) and "cache_control" in p for p in m["content"])
            for m in messages):
        return  # the client placed its own breakpoints
    for i, m in enumerate(messages):
        if (isinstance(m, dict) and m.get("role") == "system" and isinstance(m.get("content"), str)
                and len(m["content"]) >= CACHE_MIN_CHARS):
            messages = list(messages)
            messages[i] = {**m, "content": [{"type": "text", "text": m["content"],
                                             "cache_control": {"type": "ephemeral"}}]}
            payload["messages"] = messages
            return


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
                 http: httpx.Client | None = None, sleep: Callable[[float], None] | None = None,
                 clock: Callable[[], float] = time.time, stops: StopSwitch = STOPS):
        """`sleep` replaces the retry wait (tests); by default the wait ends early when the
        run is stopped."""
        self.cfg, self.db, self.bus, self.sleep, self.clock = cfg, db, bus, sleep, clock
        self.stops = stops
        self.http = http or httpx.Client(timeout=UPSTREAM_TIMEOUT)
        # model key -> epoch second it may be tried again: a spent quota or a model the provider
        # does not serve. Sticky across calls (and runs): later calls skip it with no request.
        self.quota_spent: dict[str, float] = {}
        self.unavailable_reason: dict[str, str] = {}
        self._lock = threading.Lock()
        self._health: dict[str, dict[str, list[int]]] = {}  # run -> key -> [ok, failed] attempts
        self._demoted: dict[str, list[str]] = {}  # run -> keys moved to the end of its ladders
        self._told: set[tuple] = set()  # (run, key, why) skip notices already emitted
        if getattr(cfg, "selection", "manual") == "auto":
            self.refresh_auto_ladders()

    def refresh_auto_ladders(self, run_id: str = "system"):
        """`selection: auto`: rebuild the role ladders from the latest probe results now.
        Returns the AutoLadders applied, or None when selection is manual or it failed."""
        if getattr(self.cfg, "selection", "manual") != "auto":
            return None
        # lazy: ladders imports the probe, which imports this module
        from autominds.ladders import apply_auto_selection
        try:
            return apply_auto_selection(self.cfg, self.db, gateway=self, bus=self.bus,
                                        run_id=run_id)
        except Exception as e:  # noqa: BLE001 - the configured ladders stay; never block a run
            log.warning("automatic model selection failed, keeping the ladders: %s", e)
            return None

    def _notice(self, run_id, key: str, why: str) -> bool:
        """True the first time (run, key, why) is seen: repeated skips are not re-announced."""
        mark = (run_id, key, why)
        with self._lock:
            if mark in self._told:
                return False
            self._told.add(mark)
            return True

    def unavailable(self) -> dict[str, str]:
        """Models skipped right now -> why and until when (for ladders and the portal)."""
        now = self.clock()
        out = {}
        for k, until in list(self.quota_spent.items()):
            if until > now:
                when = datetime.fromtimestamp(until, UTC).strftime("%H:%M UTC")
                out[k] = f"{self.unavailable_reason.get(k, 'request quota spent')} until {when}"
        return out

    def _mark_unavailable(self, key: str, provider: ProviderCfg | None, e: _AttemptFailed) -> None:
        keys = [key]
        message = json.dumps(e.payload, default=str) if e.payload is not None else str(e)
        if _SHARED_FREE_QUOTA in message and provider is not None:
            # one daily cap for every free model of the account: they are all spent now
            keys += [k for k, m in self.cfg.models.items()
                     if m.provider == provider.name and m.model_id.endswith(":free")]
        reason = _unavailable_reason(e)
        for k in keys:
            self.quota_spent[k] = max(self.quota_spent.get(k, 0), e.quota_until)
            self.unavailable_reason[k] = reason

    def _skip_spent(self, run_id, agent, task_id, order: list[str]) -> list[str]:
        """Drop models whose request quota is spent (or that the provider does not serve), unless
        every model is: then try them all anyway (the quota may have been raised)."""
        now = self.clock()
        fresh = [k for k in order if self.quota_spent.get(k, 0) <= now]
        if not fresh or len(fresh) == len(order):
            return order
        if fresh[0] != order[0] and self._notice(run_id, order[0], self.quota_spent[order[0]]):
            until = datetime.fromtimestamp(self.quota_spent[order[0]], UTC).strftime("%H:%M UTC")
            why = self.unavailable_reason.get(order[0], "request quota spent")
            self.bus.emit(run_id, EventType.FALLBACK, agent,
                          f"{order[0]} {why} until {until}; using {fresh[0]}",
                          task_id, from_model=order[0], to_model=fresh[0],
                          reason="quota spent" if why.startswith("request quota") else "unavailable")
        return fresh

    # ---- live feedback: per-run model health --------------------------------------------------

    def _note(self, run_id: str, agent: str, task_id, key: str, ok: bool) -> None:
        """Count one attempt; demote a model in this run once it fails too often."""
        with self._lock:
            counts = self._health.setdefault(run_id, {}).setdefault(key, [0, 0])
            counts[0 if ok else 1] += 1
            done, failed = sum(counts), counts[1]
            demoted = self._demoted.setdefault(run_id, [])
            if (key in demoted or done < DEMOTE_MIN_ATTEMPTS
                    or failed / done <= DEMOTE_ERROR_RATE):
                return
            demoted.append(key)
        self.bus.emit(run_id, EventType.DECISION, "gateway",
                      f"{key} demoted for this run: {failed} of {done} calls failed",
                      task_id, model_key=key, failed=failed, attempts=done, agent=agent,
                      reason="error rate")

    def demoted(self, run_id: str) -> list[str]:
        return list(self._demoted.get(run_id, []))

    def health(self, run_id: str) -> dict[str, dict[str, int]]:
        with self._lock:
            return {k: {"ok": v[0], "failed": v[1]}
                    for k, v in self._health.get(run_id, {}).items()}

    def ladder(self, run_id: str, role: str) -> list[str]:
        """A role's ladder as this run should use it: models demoted in the run go last, and
        models that are unavailable right now go after the rest (unless all are)."""
        return self._arrange(run_id, self.cfg.ladder(role))

    def _arrange(self, run_id: str, order: list[str]) -> list[str]:
        demoted = self._demoted.get(run_id, [])
        now = self.clock()
        out = sorted(order, key=lambda k: k in demoted)  # stable
        fresh = [k for k in out if self.quota_spent.get(k, 0) <= now]
        return fresh + [k for k in out if k not in fresh] if fresh else out

    def allowed_models(self) -> list[str]:
        return [k for k in self.cfg.models if self._is_allowed(k)]

    def is_exhausted(self, key: str) -> bool:
        """The model's quota is spent (or the provider does not serve it) right now."""
        return self.quota_spent.get(key, 0) > self.clock()

    def quota_exhausted(self, role: str) -> bool:
        """Every model on the role's ladder is out of quota: calls for it cannot succeed now."""
        ladder = self.cfg.ladder(AGENT_ROLE.get(role, role))
        return bool(ladder) and all(self.is_exhausted(k) for k in ladder)

    def _stopped_error(self, run_id: str) -> GatewayError:
        msg = f"run {run_id} was stopped (abort or pause); no more model calls for it"
        return GatewayError(msg, STOPPED_STATUS,
                            {"error": {"message": msg, "type": "run_stopped"}})

    def _wait(self, run_id: str, seconds: float) -> bool:
        """The retry backoff. True when the run was stopped meanwhile."""
        if self.sleep is not None:
            self.sleep(seconds)
            return self.stops.stopped(run_id)
        return self.stops.wait(run_id, seconds)

    def _is_allowed(self, key: str) -> bool:
        try:
            self.cfg.resolve(key)
            return True
        except (ModelNotAllowed, UnknownModel):
            return False

    # ---- public API -------------------------------------------------------------------------

    def chat(self, run_id: str, agent: str, task_id: int | None, body: dict,
             fallback: bool = True, retry: bool = True, prompt_name: str | None = None,
             served: dict | None = None) -> dict:
        """One completion. `fallback=False` serves only the requested model and `retry=False`
        makes a single attempt (a model test must not report another model's answer).
        `served`, when given, receives the key of the model that answered."""
        def attempt(model, provider, payload):
            try:
                resp = self.http.post(self._url(provider), json=payload,
                                      headers=self._headers(provider))
            except (httpx.TimeoutException, httpx.TransportError) as e:
                raise _AttemptFailed(f"{type(e).__name__}: {e}", True) from e
            if resp.status_code != 200:
                raise _status_failure(resp.status_code, resp.text, resp.headers, self.clock())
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
        if served is not None:
            served["model_key"] = key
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
                    raise _status_failure(resp.status_code, resp.text, resp.headers, self.clock())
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

    def _order(self, agent: str, body: dict, fallback: bool = True,
               run_id: str | None = None) -> list[str]:
        ladder = self.cfg.ladder(AGENT_ROLE.get(agent, agent))
        requested = body.get("model")
        if not requested or requested == "auto":
            if not fallback:
                return ladder[:1]
            order = ladder
        elif not fallback:
            return [requested]
        else:
            order = [requested] + [k for k in ladder if k != requested]
        demoted = self._demoted.get(run_id, []) if run_id is not None else []
        return sorted(order, key=lambda k: k in demoted)  # stable: demoted models go last

    def _refuse(self, run_id, agent, task_id, key, body, stream, exc, status, prompt_name=None):
        msg = str(exc.args[0]) if exc.args else key
        self._record(run_id, agent, task_id, key, None, None, time.monotonic(), 0, 0, False,
                     None, "error", msg, stream, body, None,
                     self._prompt_name(agent, prompt_name))
        raise GatewayError(msg, status, {"error": {"message": msg, "type": "invalid_request_error"}})

    def _drive(self, run_id, agent, task_id, body, stream, attempt, fallback=True, retry=True,
               prompt_name=None):
        """Try each model in order. A transient failure is retried on the same model with a short
        backoff (ATTEMPTS_BEFORE_FALLBACK tries while another model is left, more on the last
        one; at most MAX_WAIT_PER_CALL_S of waiting per call, Retry-After included); any other
        failure falls back at once. A spent quota or a model the provider does not serve is
        remembered, so later calls skip it without a request. At most MAX_MODELS_PER_CALL models
        are tried. Returns (key, model, provider, t0, result)."""
        if self.stops.stopped(run_id):
            raise self._stopped_error(run_id)
        order = self._order(agent, body, fallback, run_id)
        if not order:
            raise GatewayError(f"no models available for agent {agent!r}")
        if fallback:  # a model test (no fallback) still asks upstream, to see quota come back
            if all(self.is_exhausted(k) for k in order):
                msg = (f"every model for agent {agent!r} is out of quota ({', '.join(order)}); "
                       "add credits or another model, then resume")
                raise GatewayError(msg, QUOTA_STATUS,
                                   {"error": {"message": msg, "type": "quota_exhausted"}})
            order = self._skip_spent(run_id, agent, task_id, order)
        last, final = "no attempt made", None
        delays = RETRY_DELAYS if retry else ()
        waited, tried = 0.0, 0
        for i, key in enumerate(order):
            try:
                model, provider = self.cfg.resolve(key)
            except UnknownModel as e:
                if i + 1 < len(order):  # removed by a live model swap: go on down the ladder
                    if self._notice(run_id, key, "unknown"):
                        self.bus.emit(run_id, EventType.FALLBACK, agent,
                                      f"model {key} is no longer configured; using {order[i + 1]}",
                                      task_id, from_model=key, to_model=order[i + 1],
                                      reason="unknown model")
                    continue
                self._refuse(run_id, agent, task_id, key, body, stream, e, 400, prompt_name)
            except ModelNotAllowed as e:
                self._refuse(run_id, agent, task_id, key, body, stream, e, 403, prompt_name)
            if tried and self.quota_spent.get(key, 0) > self.clock():
                continue  # marked during this call (a quota its first model shared): skip it
            if tried >= MAX_MODELS_PER_CALL:
                break
            tried += 1
            payload = {k: v for k, v in body.items() if k not in ROUTING_FIELDS}
            payload["model"] = model.model_id
            if provider.usage_accounting:
                payload["usage"] = {"include": True}
            if stream:  # usage arrives in the final chunk only when asked for
                payload["stream_options"] = {"include_usage": True,
                                             **(body.get("stream_options") or {})}
            _cache_hints(payload, model, provider)
            more = i + 1 < len(order) and tried < MAX_MODELS_PER_CALL
            tries = min(len(delays) + 1, ATTEMPTS_BEFORE_FALLBACK) if more else len(delays) + 1
            for n in range(tries):
                t0 = time.monotonic()
                try:
                    result = attempt(model, provider, payload)
                    self.quota_spent.pop(key, None)
                    self.unavailable_reason.pop(key, None)
                    self._note(run_id, agent, task_id, key, True)
                    return key, model, provider, t0, result
                except _AttemptFailed as e:
                    last, final = str(e), e
                    self._record(run_id, agent, task_id, key, model, provider, t0, 0, 0, False,
                                 None, "error", last, stream, body, None,
                                 self._prompt_name(agent, prompt_name))
                    self._note(run_id, agent, task_id, key, False)
                    if e.quota_until is not None:
                        self._mark_unavailable(key, provider, e)
                    if not e.retryable or n + 1 >= tries:
                        break
                    left = MAX_WAIT_PER_CALL_S - waited
                    delay = max(delays[n], e.retry_after or 0)
                    if delay > left:
                        if more:  # a long Retry-After: another model is the faster way out
                            break
                        delay = left
                    if delay <= 0:
                        break
                    self.bus.emit(run_id, EventType.RETRY, agent, f"{key} retry {n + 1}: {last}",
                                  task_id, model_key=key, attempt=n + 1, delay_s=delay)
                    if self._wait(run_id, delay):
                        raise self._stopped_error(run_id)
                    waited += delay
            if self.stops.stopped(run_id):
                raise self._stopped_error(run_id)
            if more:
                now = self.clock()
                rest = order[i + 1:]
                nxt = next((k for k in rest if self.quota_spent.get(k, 0) <= now), rest[0])
                self.bus.emit(run_id, EventType.FALLBACK, agent, f"{key} -> {nxt}", task_id,
                              from_model=key, to_model=nxt, reason=last)
        msg = f"all models failed for agent {agent!r}; last error: {last}"
        self.bus.emit(run_id, EventType.ERROR, agent, msg, task_id)
        if (final is not None and final.quota_until is not None
                and final.status not in GONE_STATUSES):  # a status the caller will not retry on
            raise GatewayError(last, QUOTA_STATUS, final.payload)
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
