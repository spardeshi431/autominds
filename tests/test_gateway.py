import json
import math

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from autominds.config import ModelsConfig
from autominds.gateway.core import Gateway, GatewayError
from autominds.gateway.routes import router

URL = "https://openrouter.ai/api/v1/chat/completions"
CFG = {
    "competition_mode": True,
    "providers": {"openrouter": {"base_url": "https://openrouter.ai/api/v1", "usage_accounting": True}},
    "models": {
        "qwen3-coder": {"provider": "openrouter", "model_id": "qwen/qwen3-coder", "open_weight": True,
                        "family": "qwen", "price_in_per_m": 1.0, "price_out_per_m": 2.0},
        "deepseek-v3.2": {"provider": "openrouter", "model_id": "deepseek/deepseek-v3.2",
                          "open_weight": True, "family": "deepseek", "price_in_per_m": 1.0,
                          "price_out_per_m": 2.0},
        "qwen3.5-flash": {"provider": "openrouter", "model_id": "qwen/flash", "open_weight": False,
                          "family": "qwen"},
    },
    "roles": {"developer": ["qwen3-coder", "deepseek-v3.2"]},
}
BODY = {"model": "qwen3-coder", "messages": [{"role": "user", "content": "hi"}]}


def ok(content="hello", usage=None):
    out = {"choices": [{"message": {"content": content}}]}
    if usage is not False:
        out["usage"] = usage or {"prompt_tokens": 100, "completion_tokens": 20}
    return httpx.Response(200, json=out)


def sse(*chunks):
    return httpx.Response(200, content="".join(f"data: {c}\n\n" for c in chunks).encode())


def chunk(text="", usage=None):
    d = {"choices": [{"delta": {"content": text}}]}
    if usage:
        d["usage"] = usage
    return json.dumps(d)


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def gw(db, bus, sleeps):
    return Gateway(ModelsConfig(**CFG), db, bus, sleep=sleeps.append)


@pytest.fixture
def gw_client(gw):
    app = FastAPI()
    app.include_router(router)
    app.state.gateway = gw
    return TestClient(app)


@respx.mock
def test_chat_records_usage_and_cost(gw, db):
    route = respx.post(URL).mock(return_value=ok())
    gw.chat("r1", "developer", 1, dict(BODY))
    row = db.one("SELECT * FROM llm_calls")
    assert (row["prompt_tokens"], row["completion_tokens"]) == (100, 20)
    assert row["cost_usd"] == pytest.approx(0.00014)
    assert row["status"] == "ok" and row["tokens_estimated"] == 0
    assert json.loads(route.calls[0].request.content)["model"] == "qwen/qwen3-coder"
    ev = db.one("SELECT * FROM events WHERE type='llm.call'")
    assert ev["actor"] == "developer" and ev["task_id"] == 1
    assert json.loads(ev["payload_json"])["call_id"] == row["id"]


@respx.mock
def test_openrouter_usage_accounting_flag_sent(gw, db):
    route = respx.post(URL).mock(return_value=ok(usage={
        "prompt_tokens": 1, "completion_tokens": 1, "cost": 0.0002}))
    gw.chat("r1", "developer", None, dict(BODY))
    assert json.loads(route.calls[0].request.content)["usage"] == {"include": True}
    assert db.one("SELECT provider_cost_usd FROM llm_calls")["provider_cost_usd"] == 0.0002


def test_closed_model_refused(gw_client, db):
    r = gw_client.post("/g/r1/developer/-/v1/chat/completions", json={**BODY, "model": "qwen3.5-flash"})
    assert r.status_code == 403
    assert r.json()["error"]["type"]
    assert db.one("SELECT status, model_key FROM llm_calls")["status"] == "error"


def test_unknown_model_400_when_nothing_to_fall_back_to(gw_client, db):
    r = gw_client.post("/g/r1/-/-/v1/chat/completions", json={**BODY, "model": "nope"})
    assert r.status_code == 400
    assert db.one("SELECT status FROM llm_calls")["status"] == "error"


@respx.mock
def test_retry_then_fallback_on_500(gw, db, bus, sleeps):
    def side(request):
        if json.loads(request.content)["model"] == "qwen/qwen3-coder":
            return httpx.Response(500, text="boom")
        return ok()
    respx.post(URL).mock(side_effect=side)
    gw.chat("r1", "developer", None, dict(BODY))
    rows = db.query("SELECT * FROM llm_calls ORDER BY id")
    # two tries on a model while another is left, then the fallback (no minute-long backoff)
    assert [r["status"] for r in rows] == ["error"] * 2 + ["ok"]
    assert rows[2]["model_key"] == "deepseek-v3.2"
    types = [e["type"] for e in db.query("SELECT type FROM events")]
    assert "fallback" in types and types.count("retry") == 1
    assert sleeps == [2]


@respx.mock
def test_all_models_exhausted_raises_502(gw, db):
    respx.post(URL).mock(return_value=httpx.Response(503))
    with pytest.raises(GatewayError) as ei:
        gw.chat("r1", "developer", None, dict(BODY))
    assert ei.value.status == 502
    # 2 tries on the first model, the last one gets the rest of the 20 s backoff budget
    assert db.one("SELECT count(*) n FROM llm_calls")["n"] == 6


@respx.mock
def test_upstream_400_not_retried(gw_client, db, sleeps):
    # A1-I1: a 400 is not retried on the same model but falls back; the last error is returned
    respx.post(URL).mock(return_value=httpx.Response(400, json={"error": {"message": "bad"}}))
    r = gw_client.post("/g/r1/developer/-/v1/chat/completions", json=BODY)
    assert r.status_code == 400 and r.json()["error"]["message"] == "bad"
    assert db.one("SELECT count(*) n FROM llm_calls")["n"] == 2 and sleeps == []
    assert "fallback" in [e["type"] for e in db.query("SELECT type FROM events")]


@respx.mock
def test_timeout_is_retried(gw, db):
    respx.post(URL).mock(side_effect=[httpx.ReadTimeout("slow"), ok()])
    gw.chat("r1", "developer", None, dict(BODY))
    assert [r["status"] for r in db.query("SELECT status FROM llm_calls ORDER BY id")] == ["error", "ok"]


@respx.mock
def test_stream_passthrough_captures_usage(gw_client, db):
    chunks = [chunk("he"), chunk("llo"), chunk("", {"prompt_tokens": 7, "completion_tokens": 3}), "[DONE]"]
    route = respx.post(URL).mock(return_value=sse(*chunks))
    r = gw_client.post("/g/r1/developer/2/v1/chat/completions", json={**BODY, "stream": True})
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.text == "".join(f"data: {c}\n\n" for c in chunks)
    row = db.one("SELECT * FROM llm_calls")
    assert (row["prompt_tokens"], row["completion_tokens"], row["tokens_estimated"], row["stream"]) == (7, 3, 0, 1)
    assert json.loads(row["response_json"]) == {"content": "hello"}
    assert json.loads(route.calls[0].request.content)["model"] == "qwen/qwen3-coder"


@respx.mock
def test_stream_fallback_before_first_byte(gw_client, db, bus):
    def side(request):
        if json.loads(request.content)["model"] == "qwen/qwen3-coder":
            return httpx.Response(503)
        return sse(chunk("ok"), "[DONE]")
    respx.post(URL).mock(side_effect=side)
    r = gw_client.post("/g/r1/developer/-/v1/chat/completions", json={**BODY, "stream": True})
    assert r.status_code == 200 and "ok" in r.text
    assert "fallback" in [e["type"] for e in db.query("SELECT type FROM events")]
    assert db.one("SELECT model_key FROM llm_calls ORDER BY id DESC")["model_key"] == "deepseek-v3.2"


@respx.mock
def test_stream_without_usage_estimates(gw_client, db):
    respx.post(URL).mock(return_value=sse(chunk("abcdefghi"), "[DONE]"))
    gw_client.post("/g/r1/developer/-/v1/chat/completions", json={**BODY, "stream": True})
    row = db.one("SELECT * FROM llm_calls")
    assert row["tokens_estimated"] == 1 and row["completion_tokens"] == math.ceil(9 / 4)


@respx.mock
def test_path_tags_attribution(gw_client, db):
    respx.post(URL).mock(return_value=ok())
    gw_client.post("/g/r1/developer/3/v1/chat/completions", json=BODY)
    row = db.one("SELECT agent, task_id, run_id FROM llm_calls")
    assert (row["agent"], row["task_id"], row["run_id"]) == ("developer", 3, "r1")


@respx.mock
def test_auto_model_uses_ladder_head(gw_client):
    route = respx.post(URL).mock(return_value=ok())
    gw_client.post("/g/r1/developer/-/v1/chat/completions", json={"model": "auto", "messages": []})
    assert json.loads(route.calls[0].request.content)["model"] == "qwen/qwen3-coder"


def test_models_endpoint_lists_allowed_only(gw_client):
    ids = [m["id"] for m in gw_client.get("/g/r1/developer/-/v1/models").json()["data"]]
    assert "qwen3.5-flash" not in ids and "qwen3-coder" in ids


class _Closable(httpx.SyncByteStream):
    def __init__(self, parts, fail=None):
        self.parts, self.fail, self.closed = parts, fail, False

    def __iter__(self):
        yield from self.parts
        if self.fail:
            raise self.fail

    def close(self):
        self.closed = True


@respx.mock
def test_stream_closed_early_records_row(gw, db):
    body = _Closable([f"data: {chunk('a')}\n\n".encode(), f"data: {chunk('b')}\n\n".encode()])
    respx.post(URL).mock(return_value=httpx.Response(200, stream=body))
    gen = gw.chat_stream("r1", "developer", None, {**BODY, "stream": True})
    next(gen)
    gen.close()
    rows = db.query("SELECT status, error FROM llm_calls")
    assert len(rows) == 1 and rows[0]["status"] == "error" and "closed" in rows[0]["error"]
    assert body.closed


@respx.mock
def test_stream_midstream_failure_is_surfaced(gw_client, db):
    first = f"data: {chunk('a')}\n\n".encode()
    route = respx.post(URL).mock(return_value=httpx.Response(
        200, stream=_Closable([first], fail=httpx.ReadError("boom"))))
    r = gw_client.post("/g/r1/developer/-/v1/chat/completions", json={**BODY, "stream": True})
    assert r.content.startswith(first)
    tail = r.content[len(first):].decode()
    assert tail.startswith("data: ") and json.loads(tail[6:])["error"]["type"] == "upstream_error"
    assert "[DONE]" not in r.text and route.call_count == 1
    assert db.one("SELECT status FROM llm_calls")["status"] == "error"
    assert "error" in [e["type"] for e in db.query("SELECT type FROM events")]


@respx.mock
def test_stream_preserves_u2028_framing(gw_client, db):
    raw = f"data: {json.dumps({'choices': [{'delta': {'content': 'a\u2028b'}}]}, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode()
    respx.post(URL).mock(return_value=httpx.Response(200, content=raw))
    r = gw_client.post("/g/r1/developer/-/v1/chat/completions", json={**BODY, "stream": True})
    assert r.content == raw
    assert json.loads(db.one("SELECT response_json FROM llm_calls")["response_json"])["content"] == "a\u2028b"


# ---------------------------------------------------------------- resilience (A1-I1, B6, B8)

def _by_model(responses: dict):
    def side(request):
        queue = responses[json.loads(request.content)["model"]]
        return queue.pop(0) if len(queue) > 1 else queue[0]
    return side


@respx.mock
def test_retry_after_is_honoured_and_capped(gw, db, sleeps):
    respx.post(URL).mock(side_effect=_by_model({
        "qwen/qwen3-coder": [httpx.Response(429, headers={"Retry-After": "7"}), ok()]}))
    gw.chat("r1", "developer", None, dict(BODY))
    assert sleeps == [7]
    sleeps.clear()
    respx.post(URL).mock(side_effect=_by_model({
        "qwen/qwen3-coder": [httpx.Response(429, headers={"Retry-After": "900"})],
        "deepseek/deepseek-v3.2": [ok()]}))
    gw.chat("r1", "developer", None, dict(BODY))
    assert sleeps == []  # a wait beyond the call's budget: fall back at once instead


@pytest.mark.parametrize("status", [408, 409, 425])
@respx.mock
def test_transient_4xx_are_retried(gw, db, sleeps, status):
    respx.post(URL).mock(side_effect=_by_model({
        "qwen/qwen3-coder": [httpx.Response(status, text="later"), ok()]}))
    gw.chat("r1", "developer", None, dict(BODY))
    assert sleeps == [2]
    assert db.one("SELECT model_key FROM llm_calls WHERE status='ok'")["model_key"] == "qwen3-coder"


@pytest.mark.parametrize("bad", [
    httpx.Response(200, json={"error": {"message": "overloaded", "code": 502}}),
    httpx.Response(200, text="<html>gateway hiccup</html>")])
@respx.mock
def test_200_without_choices_is_a_failed_attempt(gw, db, sleeps, bad):
    respx.post(URL).mock(side_effect=_by_model({"qwen/qwen3-coder": [bad, ok()]}))
    data = gw.chat("r1", "developer", None, dict(BODY))
    assert data["choices"][0]["message"]["content"] == "hello"
    assert [r["status"] for r in db.query("SELECT status FROM llm_calls ORDER BY id")] == ["error", "ok"]
    assert sleeps == [2]


@pytest.mark.parametrize("status", [404, 413, 422])
@respx.mock
def test_model_specific_errors_fall_back_without_retry(gw, db, sleeps, status):
    respx.post(URL).mock(side_effect=_by_model({
        "qwen/qwen3-coder": [httpx.Response(status, json={"error": {"message": "no"}})],
        "deepseek/deepseek-v3.2": [ok()]}))
    gw.chat("r1", "developer", None, dict(BODY))
    assert sleeps == []
    assert [r["model_key"] for r in db.query("SELECT model_key FROM llm_calls ORDER BY id")] == [
        "qwen3-coder", "deepseek-v3.2"]


@respx.mock
def test_stream_whose_first_data_line_is_an_error_is_retried(gw_client, db, sleeps):
    err = json.dumps({"error": {"message": "rate limited", "code": 429}})
    respx.post(URL).mock(side_effect=_by_model({
        "qwen/qwen3-coder": [sse(err), sse(chunk("ok"), "[DONE]")]}))
    r = gw_client.post("/g/r1/developer/-/v1/chat/completions", json={**BODY, "stream": True})
    assert r.status_code == 200 and "rate limited" not in r.text and '"ok"' in r.text
    assert [x["status"] for x in db.query("SELECT status FROM llm_calls ORDER BY id")] == ["error", "ok"]
    assert sleeps == [2]


@respx.mock
def test_streamed_tool_calls_are_stored(gw_client, db):
    def tc(index, id=None, name=None, args=None):
        fn = {k: v for k, v in (("name", name), ("arguments", args)) if v is not None}
        call = {"index": index, "function": fn, **({"id": id, "type": "function"} if id else {})}
        return json.dumps({"choices": [{"delta": {"tool_calls": [call]}}]})
    chunks = [chunk("let me look"), tc(0, "c1", "bash", '{"comm'), tc(0, args='and": "ls"}'),
              tc(1, "c2", "edit", "{}"), "[DONE]"]
    respx.post(URL).mock(return_value=sse(*chunks))
    gw_client.post("/g/r1/developer/-/v1/chat/completions", json={**BODY, "stream": True})
    stored = json.loads(db.one("SELECT response_json FROM llm_calls")["response_json"])
    assert stored["content"] == "let me look"
    assert stored["tool_calls"] == [
        {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": '{"command": "ls"}'}},
        {"id": "c2", "type": "function", "function": {"name": "edit", "arguments": "{}"}}]


@respx.mock
def test_single_model_call_never_falls_back(gw, db, bus, sleeps):
    respx.post(URL).mock(return_value=httpx.Response(503))
    with pytest.raises(GatewayError):
        gw.chat("r1", "developer", None, dict(BODY), fallback=False, retry=False)
    assert [r["model_key"] for r in db.query("SELECT model_key FROM llm_calls")] == ["qwen3-coder"]
    assert sleeps == [] and "fallback" not in [e["type"] for e in db.query("SELECT type FROM events")]


@respx.mock
def test_stream_asks_every_provider_for_usage(gw_client, db):
    """A1-M3: streamed usage comes from the final chunk only when asked for."""
    route = respx.post(URL).mock(return_value=sse(chunk("x"), "[DONE]"))
    gw_client.post("/g/r1/developer/-/v1/chat/completions", json={**BODY, "stream": True})
    assert json.loads(route.calls[0].request.content)["stream_options"] == {"include_usage": True}
    gw_client.post("/g/r1/developer/-/v1/chat/completions",
                   json={**BODY, "stream": True, "stream_options": {"include_usage": False}})
    assert json.loads(route.calls[-1].request.content)["stream_options"] == {"include_usage": False}


@respx.mock
def test_client_routing_fields_are_stripped(gw, db):
    """A1-M4: an agent cannot route to a closed model through OpenRouter's own fields."""
    route = respx.post(URL).mock(return_value=ok())
    gw.chat("r1", "developer", None, {**BODY, "models": ["openai/gpt-5"], "route": "fallback",
                                      "provider": {"order": ["OpenAI"]}})
    sent = json.loads(route.calls[0].request.content)
    assert not {"models", "route", "provider"} & set(sent) and sent["model"] == "qwen/qwen3-coder"


@respx.mock
def test_ts_start_is_the_true_start(gw, db):
    """A1-M12/T3: ts_start is when the call began, not when it was recorded."""
    from datetime import datetime
    import time as _time

    def slow(request):
        _time.sleep(0.3)
        return ok()

    respx.post(URL).mock(side_effect=slow)
    before = datetime.now().astimezone()
    gw.chat("r1", "developer", None, dict(BODY))
    start = datetime.fromisoformat(db.one("SELECT ts_start FROM llm_calls")["ts_start"])
    assert (start - before).total_seconds() < 0.2


@respx.mock
def test_stale_model_key_falls_back_to_ladder(gw, db):
    respx.post(URL).mock(return_value=ok())
    gw.chat("r1", "developer", None, {**BODY, "model": "removed-by-swap"})
    row = db.one("SELECT model_key, status FROM llm_calls")
    assert (row["model_key"], row["status"]) == ("qwen3-coder", "ok")
    ev = db.one("SELECT summary FROM events WHERE type='fallback'")
    assert ev["summary"] == "model removed-by-swap is no longer configured; using qwen3-coder"


@respx.mock
def test_unknown_key_with_fallback_disabled_is_an_error(gw, db):
    route = respx.post(URL).mock(return_value=ok())
    with pytest.raises(GatewayError) as ei:
        gw.chat("r1", "developer", None, {**BODY, "model": "not-in-config"},
                fallback=False, retry=False)
    assert ei.value.status == 400
    assert db.query("SELECT 1 FROM events WHERE type='fallback'") == []
    assert not route.called


# ------------------------------------------------------------------ stop and quota

QUOTA_BODY = {"error": {"message": "Rate limit exceeded: free-models-per-day. Add 10 credits",
                        "code": 429}}


@respx.mock
def test_daily_quota_429_is_not_retried_and_falls_back(gw, db, sleeps):
    route = respx.post(URL)
    route.side_effect = [httpx.Response(429, json=QUOTA_BODY), ok("from deepseek")]
    out = gw.chat("r1", "developer", 1, dict(BODY))
    assert out["choices"][0]["message"]["content"] == "from deepseek"
    assert sleeps == [] and route.call_count == 2  # no backoff on a quota that cannot clear
    assert gw.is_exhausted("qwen3-coder") and not gw.quota_exhausted("developer")
    # the next call skips the exhausted model without asking upstream
    route.side_effect = [ok("again")]
    gw.chat("r1", "developer", 1, dict(BODY))
    assert json.loads(route.calls[-1].request.content)["model"] == "deepseek/deepseek-v3.2"


@respx.mock
def test_every_model_out_of_quota_answers_402_at_once(gw_client, gw, db, sleeps):
    route = respx.post(URL).mock(return_value=httpx.Response(429, json=QUOTA_BODY))
    r = gw_client.post("/g/r1/developer/1/v1/chat/completions", json=BODY)
    assert r.status_code == 402 and route.call_count == 2 and sleeps == []
    assert gw.quota_exhausted("developer")
    r = gw_client.post("/g/r1/developer/1/v1/chat/completions", json=BODY)
    assert r.status_code == 402 and r.json()["error"]["type"] == "quota_exhausted"
    assert route.call_count == 2  # refused without another upstream call


@respx.mock
def test_quota_cooldown_ends_and_a_success_clears_it(db, bus):
    clock = [0.0]
    gw = Gateway(ModelsConfig(**CFG), db, bus, sleep=lambda s: None, clock=lambda: clock[0])
    route = respx.post(URL)
    route.side_effect = [httpx.Response(429, json=QUOTA_BODY), ok()]
    gw.chat("r1", "developer", 1, dict(BODY))
    assert gw.is_exhausted("qwen3-coder")
    clock[0] = 3601.0
    assert not gw.is_exhausted("qwen3-coder")


def test_stopped_run_gets_403_without_an_upstream_call(gw_client):
    from autominds.stops import STOPS
    STOPS.stop("r-stopped")
    try:
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(URL).mock(return_value=ok())
            r = gw_client.post("/g/r-stopped/developer/1/v1/chat/completions", json=BODY)
        assert r.status_code == 403 and r.json()["error"]["type"] == "run_stopped"
        assert route.call_count == 0
    finally:
        STOPS.clear("r-stopped")


@respx.mock
def test_retry_wait_ends_when_the_run_is_stopped(db, bus):
    import threading
    import time
    from autominds.stops import STOPS
    gw = Gateway(ModelsConfig(**CFG), db, bus)  # the real, stop-aware wait
    respx.post(URL).mock(return_value=httpx.Response(503, text="busy"))
    threading.Timer(0.3, STOPS.stop, ("r-wait",)).start()
    t0 = time.monotonic()
    try:
        with pytest.raises(GatewayError) as err:
            gw.chat("r-wait", "developer", 1, dict(BODY))
    finally:
        STOPS.clear("r-wait")
    assert err.value.status == 403 and time.monotonic() - t0 < 5


def _daily_429(reset_ms=None):
    headers = {"X-RateLimit-Limit": "50", "X-RateLimit-Remaining": "0"}
    if reset_ms is not None:
        headers["X-RateLimit-Reset"] = str(reset_ms)
    return httpx.Response(429, json={"error": {
        "message": "Rate limit exceeded: free-models-per-day. Add 10 credits to unlock more.",
        "code": 429, "metadata": {"headers": headers}}})


@respx.mock
def test_spent_daily_quota_falls_back_at_once_and_is_skipped_until_reset(db, bus, sleeps):
    now = [1_797_000_000.0]
    gw = Gateway(ModelsConfig(**CFG), db, bus, sleep=sleeps.append, clock=lambda: now[0])
    reset_ms = int((now[0] + 7200) * 1000)
    route = respx.post(URL).mock(side_effect=_by_model({
        "qwen/qwen3-coder": [_daily_429(reset_ms)], "deepseek/deepseek-v3.2": [ok()]}))
    gw.chat("r1", "developer", None, dict(BODY))
    assert sleeps == []  # no backoff against a daily cap
    assert gw.quota_spent["qwen3-coder"] == pytest.approx(now[0] + 7200)

    gw.chat("r1", "developer", None, dict(BODY))  # qwen is skipped without a request
    models = [json.loads(c.request.content)["model"] for c in route.calls]
    assert models == ["qwen/qwen3-coder", "deepseek/deepseek-v3.2", "deepseek/deepseek-v3.2"]
    ev = db.query("SELECT summary, payload_json FROM events WHERE type='fallback' ORDER BY id")
    assert "request quota spent until" in ev[-1]["summary"]
    assert json.loads(ev[-1]["payload_json"])["reason"] == "quota spent"

    now[0] += 7201  # after the reset the model is tried again
    gw.chat("r1", "developer", None, dict(BODY))
    assert json.loads(route.calls[-2].request.content)["model"] == "qwen/qwen3-coder"


@respx.mock
def test_spent_quota_without_reset_header_uses_the_cooldown(db, bus, sleeps):
    gw = Gateway(ModelsConfig(**CFG), db, bus, sleep=sleeps.append, clock=lambda: 500.0)
    respx.post(URL).mock(side_effect=_by_model({
        "qwen/qwen3-coder": [_daily_429()], "deepseek/deepseek-v3.2": [ok()]}))
    gw.chat("r1", "developer", None, dict(BODY))
    assert gw.quota_spent == {"qwen3-coder": 500.0 + 3600}


@respx.mock
def test_when_every_quota_is_spent_a_call_is_refused_but_a_model_test_asks_again(db, bus, sleeps):
    gw = Gateway(ModelsConfig(**CFG), db, bus, sleep=sleeps.append, clock=lambda: 10.0)
    gw.quota_spent = {"qwen3-coder": 99.0, "deepseek-v3.2": 99.0}
    route = respx.post(URL).mock(return_value=ok())
    with pytest.raises(GatewayError) as err:  # the run pauses on this; no upstream call is made
        gw.chat("r1", "developer", None, dict(BODY))
    assert err.value.status == 402 and route.call_count == 0
    gw.chat("r1", "developer", None, dict(BODY, model="qwen3-coder"), fallback=False)  # a test
    assert "qwen3-coder" not in gw.quota_spent  # a success clears the mark


@respx.mock
def test_burst_429_is_still_retried(gw, db, sleeps):
    respx.post(URL).mock(side_effect=_by_model({"qwen/qwen3-coder": [
        httpx.Response(429, json={"error": {"message": "Rate limit exceeded: per-minute"}}),
        ok()]}))
    gw.chat("r1", "developer", None, dict(BODY))
    assert sleeps == [2] and gw.quota_spent == {}


# ---- sticky unavailability, call budget, live demotion, cache hints --------------------------

CFG3 = {**CFG, "models": {**CFG["models"], "glm": {
    "provider": "openrouter", "model_id": "z-ai/glm", "open_weight": True, "family": "glm"}},
    "roles": {"developer": ["qwen3-coder", "deepseek-v3.2", "glm"]}}


@respx.mock
def test_model_not_served_is_skipped_by_later_calls_without_a_request(db, bus, sleeps):
    gw = Gateway(ModelsConfig(**CFG), db, bus, sleep=sleeps.append, clock=lambda: 1000.0)
    route = respx.post(URL).mock(side_effect=_by_model({
        "qwen/qwen3-coder": [httpx.Response(404, json={"error": {"message": "No endpoints"}})],
        "deepseek/deepseek-v3.2": [ok()]}))
    for _ in range(3):
        gw.chat("r1", "developer", None, dict(BODY))
    sent = [json.loads(c.request.content)["model"] for c in route.calls]
    assert sent == ["qwen/qwen3-coder"] + ["deepseek/deepseek-v3.2"] * 3
    assert sleeps == []
    assert "not served by the provider" in gw.unavailable()["qwen3-coder"]
    skips = [e["summary"] for e in db.query("SELECT summary FROM events WHERE type='fallback'")
             if "not served" in e["summary"]]
    assert len(skips) == 1  # announced once per run, not on every call


@respx.mock
def test_shared_free_quota_marks_every_free_model_of_the_provider(db, bus, sleeps):
    cfg = {**CFG, "models": {
        "a": {"provider": "openrouter", "model_id": "x/a:free", "open_weight": True, "family": "x"},
        "b": {"provider": "openrouter", "model_id": "y/b:free", "open_weight": True, "family": "y"},
        "paid": {"provider": "openrouter", "model_id": "z/paid", "open_weight": True,
                 "family": "z"}},
        "roles": {"developer": ["a", "b", "paid"]}}
    gw = Gateway(ModelsConfig(**cfg), db, bus, sleep=sleeps.append, clock=lambda: 1000.0)
    route = respx.post(URL).mock(side_effect=_by_model({
        "x/a:free": [_daily_429()], "y/b:free": [_daily_429()], "z/paid": [ok()]}))
    gw.chat("r1", "developer", None, {**BODY, "model": "a"})
    # b shares a's daily cap: it is skipped at once, the paid model answers
    assert [json.loads(c.request.content)["model"] for c in route.calls] == ["x/a:free", "z/paid"]
    assert set(gw.quota_spent) == {"a", "b"}


@respx.mock
def test_one_call_tries_at_most_two_models(db, bus, sleeps):
    gw = Gateway(ModelsConfig(**CFG3), db, bus, sleep=sleeps.append)
    route = respx.post(URL).mock(return_value=httpx.Response(503))
    with pytest.raises(GatewayError):
        gw.chat("r1", "developer", None, dict(BODY))
    sent = {json.loads(c.request.content)["model"] for c in route.calls}
    assert sent == {"qwen/qwen3-coder", "deepseek/deepseek-v3.2"}
    assert sum(sleeps) <= 20


@respx.mock
def test_the_last_model_retries_within_the_call_budget(db, bus, sleeps):
    cfg = {**CFG, "roles": {"developer": ["qwen3-coder"]}}
    gw = Gateway(ModelsConfig(**cfg), db, bus, sleep=sleeps.append)
    respx.post(URL).mock(return_value=httpx.Response(429, headers={"Retry-After": "15"}))
    with pytest.raises(GatewayError):
        gw.chat("r1", "developer", None, dict(BODY))
    assert sleeps == [15, 5]  # Retry-After honoured, then the 20 s budget is spent


@respx.mock
def test_failing_model_is_demoted_for_the_run_only(db, bus, sleeps):
    gw = Gateway(ModelsConfig(**CFG), db, bus, sleep=sleeps.append)
    route = respx.post(URL).mock(side_effect=_by_model({
        "qwen/qwen3-coder": [httpx.Response(400, json={"error": {"message": "bad"}})],
        "deepseek/deepseek-v3.2": [ok()]}))
    for _ in range(4):
        gw.chat("r1", "developer", None, dict(BODY))
    assert gw.demoted("r1") == ["qwen3-coder"]
    assert gw.ladder("r1", "developer") == ["deepseek-v3.2", "qwen3-coder"]
    ev = db.one("SELECT summary, payload_json FROM events WHERE type='decision'")
    assert "qwen3-coder demoted for this run: 4 of 4 calls failed" == ev["summary"]
    n = len(route.calls)
    gw.chat("r1", "developer", None, dict(BODY))  # the demoted model is no longer tried first
    assert [json.loads(c.request.content)["model"] for c in route.calls[n:]] == [
        "deepseek/deepseek-v3.2"]
    gw.chat("r2", "developer", None, dict(BODY))  # another run starts afresh
    assert json.loads(route.calls[n + 1].request.content)["model"] == "qwen/qwen3-coder"
    assert gw.health("r1")["qwen3-coder"] == {"ok": 0, "failed": 4}


@respx.mock
def test_served_reports_the_model_that_answered_and_latency_is_recorded(gw, db):
    respx.post(URL).mock(side_effect=_by_model({
        "qwen/qwen3-coder": [httpx.Response(404, json={"error": {"message": "gone"}})],
        "deepseek/deepseek-v3.2": [ok()]}))
    served: dict = {}
    gw.chat("r1", "developer", None, dict(BODY), served=served)
    assert served == {"model_key": "deepseek-v3.2"}
    rows = db.query("SELECT status, latency_ms FROM llm_calls ORDER BY id")
    assert [r["status"] for r in rows] == ["error", "ok"]
    assert all(isinstance(r["latency_ms"], int) and r["latency_ms"] >= 0 for r in rows)


@respx.mock
def test_cache_hint_only_for_models_that_need_one(db, bus):
    cfg = {**CFG, "competition_mode": False, "models": {**CFG["models"], "claude": {
        "provider": "openrouter", "model_id": "anthropic/claude-x", "open_weight": False,
        "family": "claude"}}}
    gw = Gateway(ModelsConfig(**cfg), db, bus)
    route = respx.post(URL).mock(return_value=ok())
    long_system = {"role": "system", "content": "rules " * 1000}
    body = {"messages": [long_system, {"role": "user", "content": "hi"}]}
    gw.chat("r1", "developer", None, {**body, "model": "claude"}, fallback=False)
    sent = json.loads(route.calls[0].request.content)["messages"]
    assert sent[0]["content"] == [{"type": "text", "text": long_system["content"],
                                   "cache_control": {"type": "ephemeral"}}]
    assert sent[1] == {"role": "user", "content": "hi"}
    gw.chat("r1", "developer", None, {**body, "model": "qwen3-coder"}, fallback=False)
    assert json.loads(route.calls[1].request.content)["messages"][0] == long_system
    short = {"messages": [{"role": "system", "content": "short"}], "model": "claude"}
    gw.chat("r1", "developer", None, short, fallback=False)
    assert json.loads(route.calls[2].request.content)["messages"][0]["content"] == "short"
