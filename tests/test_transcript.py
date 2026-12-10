import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from autominds.app import create_app
from autominds.config import ModelsConfig, load_config
from autominds.gateway.core import Gateway
from autominds.llm import LLM
from tests.conftest import REPO_ROOT

URL = "https://openrouter.ai/api/v1/chat/completions"
CFG = {
    "providers": {"openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "TR_KEY"}},
    "models": {"qwen3-coder": {"provider": "openrouter", "model_id": "qwen/qwen3-coder",
                               "open_weight": True, "family": "qwen"}},
    "roles": {r: ["qwen3-coder"] for r in ("scout", "developer", "probe")},
}
T0 = datetime(2026, 12, 12, 9, 0, 0, tzinfo=timezone.utc)
RUN = "r-tr"


def ts(sec):
    return (T0 + timedelta(seconds=sec)).isoformat()


@pytest.fixture
def client(tmp_path):
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.data_dir, cfg.factory.runs_dir = tmp_path / "data", tmp_path / "runs"
    app = create_app(cfg, recover=False)
    app.state.db.insert("runs", id=RUN, created_at=ts(0), status="running", problem="p")
    with TestClient(app) as c:
        c.db, c.runs = app.state.db, cfg.factory.runs_dir
        yield c


def hands_file(client, task, attempt, lines):
    d = client.runs / RUN / "hands"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"task-{task}-{attempt}.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")


def call(client, sec, agent="scout", task=None, latency_ms=9, **kw):
    req = kw.pop("request", {"messages": [{"role": "user", "content": "hi"}]})
    resp = kw.pop("response", {"choices": [{"message": {"content": "yo"}}]})
    return client.db.insert("llm_calls", run_id=RUN, agent=agent, task_id=task, model_key="m",
                            ts_start=ts(sec), status="ok", prompt_tokens=3, completion_tokens=2,
                            latency_ms=latency_ms, request_json=json.dumps(req),
                            response_json=json.dumps(resp), **kw)


def get(client, path="", **params):
    r = client.get(f"/api/runs/{RUN}/transcript{path}", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_prompt_name_recorded_and_never_sent(db, bus, monkeypatch):
    monkeypatch.setenv("TR_KEY", "sk-secret-123")
    models = ModelsConfig(**CFG)
    gw = Gateway(models, db, bus)
    llm = LLM(gw, RUN, models)
    with respx.mock:
        route = respx.post(URL).mock(return_value=httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}))
        llm.text("scout", [{"role": "user", "content": "hello"}], prompt_name="scout_summary")
        llm.text("scout", [{"role": "user", "content": "hello"}])
    sent = json.loads(route.calls[0].request.content)
    assert "prompt_name" not in sent and "scout_summary" not in route.calls[0].request.content.decode()
    names = [r["prompt_name"] for r in db.query("SELECT prompt_name FROM llm_calls ORDER BY id")]
    assert names == ["scout_summary", None]


def test_developer_path_calls_get_developer_brief(db, bus):
    gw = Gateway(ModelsConfig(**CFG), db, bus)
    with respx.mock:
        respx.post(URL).mock(return_value=httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}))
        gw.chat(RUN, "developer", 1, {"model": "qwen3-coder", "messages": []})
    assert db.one("SELECT prompt_name FROM llm_calls")["prompt_name"] == "developer_brief"


def test_transcript_interleaves_kinds_by_ts(client):
    client.db.insert("events", run_id=RUN, ts=ts(1), actor="system", type="station.enter",
                     task_id=None, summary="enter scout", payload_json="{}")
    client.db.insert("events", run_id=RUN, ts=ts(1.5), actor="system", type="artifact.written",
                     summary="noise", payload_json="{}")
    call(client, 2, prompt_name="scout_summary",
         response={"choices": [{"message": {"content": "answer", "tool_calls": [{"id": "t1"}]}}]})
    client.db.insert("tool_commands", run_id=RUN, agent="scout", ts=ts(3), cmd="ls", cwd="/w",
                     exit_code=0, duration_ms=5, output_tail="a b")
    hands_file(client, 1, 1, [{"type": "text", "timestamp": int((T0 + timedelta(seconds=4)).timestamp() * 1000),
                               "part": {"text": "thinking"}}])
    items = get(client)
    assert [i["kind"] for i in items] == ["event", "llm_call", "command", "agent_step"]
    c = items[1]
    assert (c["prompt_name"], c["reply"], c["tool_calls"], c["tokens_in"], c["tokens_out"]) == (
        "scout_summary", "answer", [{"id": "t1"}], 3, 2)
    assert c["messages"] == [{"role": "user", "content": "hi"}]
    assert items[2]["cmd"] == "ls" and items[2]["exit_code"] == 0 and items[2]["output_tail"] == "a b"
    assert items[3]["agent"] == "developer" and items[3]["text"] == "thinking"


def test_stream_shape_and_content_parts(client):
    call(client, 1, request={"messages": [{"role": "user", "content": [
        {"type": "text", "text": "a"}, {"type": "image_url", "image_url": {}}, {"type": "text", "text": "b"}]}]},
         response={"content": "streamed", "tool_calls": [{"id": "x"}]})
    item = get(client)[0]
    assert item["messages"][0]["content"] == "a\nb"
    assert item["reply"] == "streamed" and item["tool_calls"] == [{"id": "x"}]


def test_task_and_agent_filters(client):
    call(client, 1, agent="scout", task=None)
    call(client, 2, agent="reviewer", task=1)
    call(client, 3, agent="reviewer", task=2)
    client.db.insert("events", run_id=RUN, ts=ts(4), actor="reviewer", type="review.verdict",
                     task_id=2, summary="approved", payload_json="{}")
    hands_file(client, 1, 1, [{"type": "text", "part": {"text": "x"}}])
    hands_file(client, 2, 1, [{"type": "text", "part": {"text": "y"}}])
    assert {i["agent"] for i in get(client, agent="reviewer")} == {"reviewer"}
    assert len(get(client, agent="reviewer")) == 3
    t2 = get(client, task=2)
    assert {i["task_id"] for i in t2} == {2} and {i["kind"] for i in t2} == {"llm_call", "event", "agent_step"}
    assert [i["kind"] for i in get(client, agent="developer")] == ["agent_step", "agent_step"]


def test_truncation_flag_at_20000(client):
    call(client, 1, request={"messages": [{"role": "user", "content": "x" * 20_000}]})
    call(client, 2, request={"messages": [{"role": "user", "content": "y" * 20_001}]})
    exact, big = get(client)
    assert exact["truncated"] is False and len(exact["messages"][0]["content"]) == 20_000
    assert big["truncated"] is True and len(big["messages"][0]["content"]) == 20_000


def test_hands_jsonl_parsed_with_attempts(client):
    ms = int(T0.timestamp() * 1000)
    hands_file(client, 3, 2, [
        {"type": "text", "timestamp": ms, "part": {"text": "plan"}},
        {"type": "tool_use", "timestamp": ms + 1, "part": {"tool": "bash", "state": {"input": {"command": "ls"}}}},
        {"type": "step_finish", "timestamp": ms + 2, "part": {"tokens": {"input": 7, "output": 2, "total": 9}}},
        {"type": "unknown", "timestamp": ms + 3},
    ])
    hands_file(client, 3, 1, [{"type": "text", "timestamp": ms - 5000, "part": {"text": "first try"}}])
    items = get(client)
    assert [(i["attempt"], i["step"]) for i in items] == [
        (1, "text"), (2, "text"), (2, "tool_use"), (2, "step_finish")]
    assert items[2]["tool"] == "bash" and items[2]["input"] == {"command": "ls"}
    assert (items[3]["tokens_in"], items[3]["tokens_out"], items[3]["tokens_total"]) == (7, 2, 9)
    assert items[1]["ts"].startswith("2026-12-12T09:00:00")
    assert all(i["task_id"] == 3 for i in items)


def test_cursor_and_limit(client):
    for s in range(1, 6):
        call(client, s)
    first = get(client, limit=2)
    assert len(first) == 2
    rest = get(client, after=first[-1]["cursor"])
    assert [i["id"] for i in first + rest] == [1, 2, 3, 4, 5]
    assert client.get(f"/api/runs/{RUN}/transcript", params={"after": "junk"}).status_code == 422
    assert client.get(f"/api/runs/{RUN}/transcript", params={"limit": 2001}).status_code == 422


def test_agents_summary(client):
    call(client, 1, agent="scout")
    call(client, 2, agent="scout")
    client.db.insert("tool_commands", run_id=RUN, agent="scout", ts=ts(3), cmd="ls")
    hands_file(client, 1, 1, [{"type": "text", "part": {"text": "x"}}, {"type": "step_finish", "part": {}}])
    got = {a["agent"]: a for a in get(client, "/agents")}
    assert got["scout"] == {"agent": "scout", "calls": 2, "commands": 1, "steps": 0}
    assert got["developer"]["steps"] == 2


def test_unknown_run_is_404(client):
    assert client.get("/api/runs/nope/transcript").status_code == 404


def test_no_credentials_in_output(client, db, bus, monkeypatch):
    monkeypatch.setenv("TR_KEY", "sk-secret-123")
    models = ModelsConfig(**CFG)
    gw = Gateway(models, client.db, bus)
    with respx.mock:
        respx.post(URL).mock(return_value=httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}))
        gw.chat(RUN, "scout", None, {"model": "qwen3-coder", "messages": [{"role": "user", "content": "q"}]},
                prompt_name="scout_summary")
    stored = client.db.one("SELECT request_json FROM llm_calls")["request_json"]
    assert "sk-secret" not in stored
    text = client.get(f"/api/runs/{RUN}/transcript").text
    assert "sk-secret" not in text and "Authorization" not in text and "Bearer" not in text


def test_probe_checks_label_their_prompts():
    from autominds.probe.checks import CHECKS

    class Rec:
        def __init__(self):
            self.names = []

        def text(self, agent, messages, model_key=None, max_tokens=0, temperature=0, prompt_name=None):
            self.names.append(prompt_name)
            return ""

    for check in CHECKS:
        rec = Rec()
        check.run(rec, "m")
        assert rec.names == [f"probe:{check.name}"]


def test_stream_call_records_prompt_name(db, bus):
    gw = Gateway(ModelsConfig(**CFG), db, bus)
    sse = "".join(f"data: {c}\n\n" for c in (
        json.dumps({"choices": [{"delta": {"content": "hi"}}]}), "[DONE]")).encode()
    with respx.mock:
        respx.post(URL).mock(return_value=httpx.Response(200, content=sse))
        list(gw.chat_stream(RUN, "scout", None, {"model": "qwen3-coder", "messages": []},
                            prompt_name="scout_summary"))
        list(gw.chat_stream(RUN, "developer", 1, {"model": "qwen3-coder", "messages": []}))
    assert [r["prompt_name"] for r in db.query("SELECT prompt_name FROM llm_calls ORDER BY id")] == [
        "scout_summary", "developer_brief"]


def test_llm_call_sorts_by_completion_so_a_cursor_never_skips_it(client):
    client.db.insert("events", run_id=RUN, ts=ts(1), actor="system", type="station.enter",
                     summary="e1", payload_json="{}")
    client.db.insert("events", run_id=RUN, ts=ts(10), actor="system", type="station.exit",
                     summary="e2", payload_json="{}")
    seen = get(client)
    cursor = seen[-1]["cursor"]
    # a call that started before the cursor but completes after it, recorded afterwards
    call(client, 5, latency_ms=20_000)  # completes at +25s; started at +5s
    later = get(client, after=cursor)
    assert [i["kind"] for i in later] == ["llm_call"]
    assert later[0]["ts"].startswith("2026-12-12T09:00:25") and later[0]["ts_start"].startswith("2026-12-12T09:00:05")


def test_paging_all_kinds_has_no_gaps_or_duplicates(client):
    ms = lambda s: int((T0 + timedelta(seconds=s)).timestamp() * 1000)
    for s in (1, 4, 7):
        call(client, s)
        client.db.insert("tool_commands", run_id=RUN, agent="scout", ts=ts(s + 1), cmd="c")
        client.db.insert("events", run_id=RUN, ts=ts(s + 1), actor="system", type="decision",
                         summary="d", payload_json="{}")
    hands_file(client, 1, 1, [{"type": "text", "timestamp": ms(s + 2), "part": {"text": str(s)}}
                              for s in (1, 4, 7)])
    full = get(client)
    assert len(full) == 12
    paged, cursor = [], None
    while True:
        page = get(client, limit=2, **({"after": cursor} if cursor else {}))
        if not page:
            break
        paged += page
        cursor = page[-1]["cursor"]
    assert [i["cursor"] for i in paged] == [i["cursor"] for i in full]
    assert len({i["cursor"] for i in paged}) == 12


def test_hands_lines_inherit_the_previous_timestamp_not_mtime(client):
    ms = int(T0.timestamp() * 1000)
    hands_file(client, 1, 1, [{"type": "text", "part": {"text": "lead"}},
                              {"type": "text", "timestamp": ms + 5000, "part": {"text": "a"}},
                              {"type": "text", "part": {"text": "b"}}])
    items = get(client)
    assert [i["ts"][:19] for i in items] == ["2026-12-12T09:00:05"] * 3
    assert [i["text"] for i in items] == ["lead", "a", "b"]


def test_malformed_hands_lines_are_skipped(client):
    d = client.runs / RUN / "hands"
    d.mkdir(parents=True)
    (d / "task-1-1.jsonl").write_text("\n".join([
        '{"type":"text","part":"x"}', '{"timestamp": 1e30, "type":"text","part":{"text":"big"}}',
        "not json", "", "[1,2]", '{"type":"step_finish","part":{"tokens":"many"}}',
        '{"type":"tool_use","part":{"state":5}}', '{"type":"text","timestamp":1000,"part":{"text":"good"}}',
        "[" * 100000]) + "\n")
    items = get(client)
    assert "good" in [i.get("text") for i in items]
    assert not any(i.get("text") == "big" for i in items)
    assert get(client, "/agents")[0]["steps"] == len(items)


def test_heavy_json_loaded_only_for_the_page(client):
    for s in range(5000):
        client.db.insert("llm_calls", run_id=RUN, agent="scout", ts_start=ts(s), latency_ms=1,
                         status="ok", request_json="{}", response_json="{}")
    loaded = []
    real = client.db.query

    def counting(sql, params=()):
        rows = real(sql, params)
        if "request_json" in sql.split("FROM")[0]:
            loaded.append(len(rows))
        return rows

    client.db.query = counting
    page = get(client, limit=50)
    assert len(page) == 50 and loaded == [50]


def test_hands_file_over_line_cap_is_capped(client, monkeypatch):
    from autominds import transcript
    monkeypatch.setattr(transcript, "HANDS_MAX_LINES", 10)
    hands_file(client, 1, 1, [{"type": "text", "timestamp": 1000 + n, "part": {"text": str(n)}}
                              for n in range(25)])
    items = get(client)
    assert len(items) == 10 and items[-1]["truncated"] is True and items[0]["truncated"] is False


def test_output_is_bounded(client):
    big_args = {"id": "t", "function": {"name": "f", "arguments": "z" * 30_000}}
    call(client, 1, request={"messages": [{"role": "user", "content": "m" * 20_000}] * 12},
         response={"choices": [{"message": {"content": "r" * 20_000,
                                            "tool_calls": [big_args] * 60}}]})
    client.db.insert("events", run_id=RUN, ts=ts(2), actor="system", type="error",
                     summary="s" * 5000, payload_json="{}")
    client.db.insert("tool_commands", run_id=RUN, agent="scout", ts=ts(3), cmd="c", cwd="/" * 5000)
    item, ev, cmd = get(client)
    assert len(item["tool_calls"]) == 50
    assert all(len(t["function"]["arguments"]) <= 20_000 for t in item["tool_calls"])
    total = sum(len(m["content"]) for m in item["messages"]) + len(item["reply"]) + sum(
        len(t["function"]["arguments"]) for t in item["tool_calls"])
    assert item["truncated"] and total <= 200_000
    assert len(ev["summary"]) == 2000 and ev["truncated"]
    assert len(cmd["cwd"]) == 2000


def test_agents_summary_with_event_rows(client):
    for actor, typ in (("system", "station.enter"), ("analyst", "change_request.applied"),
                       ("noise", "artifact.written")):
        client.db.insert("events", run_id=RUN, ts=ts(1), actor=actor, type=typ, summary="s",
                         payload_json="{}")
    assert [a["agent"] for a in get(client, "/agents")] == ["analyst", "system"]


def _big_call(client):
    args = json.dumps({"path": "a.py", "content": "z" * 5_000})
    return call(client, 1, agent="developer", task=1, prompt_name="developer_brief",
                request={"messages": [{"role": "system", "content": "s" * 3_000},
                                      {"role": "user", "content": "u" * 3_000}]},
                response={"choices": [{"message": {"content": "r" * 5_000, "tool_calls": [
                    {"id": "t", "function": {"name": "write", "arguments": args}}]}}]})


def test_light_page_has_no_messages_and_caps_reply_and_tool_args(client):
    _big_call(client)
    light = get(client, bodies="false")[0]
    assert light["messages"] is None and light["message_count"] == 2
    assert len(light["reply"]) == 2_000
    assert len(light["tool_calls"][0]["function"]["arguments"]) == 2_000
    assert light["truncated"] is True
    assert light["prompt_name"] == "developer_brief" and light["tokens_in"] == 3
    assert light["cursor"].endswith(f"|llm_call|{light['id']}")


def test_light_page_of_a_short_call_is_not_truncated(client):
    call(client, 1)
    item = get(client, bodies="false")[0]
    assert item["messages"] is None and item["message_count"] == 1
    assert item["reply"] == "yo" and item["truncated"] is False


def test_light_page_leaves_other_kinds_unchanged(client):
    client.db.insert("tool_commands", run_id=RUN, agent="developer", ts=ts(2), cmd="ls",
                     cwd="/w", exit_code=0, duration_ms=1, output_tail="out")
    client.db.insert("events", run_id=RUN, ts=ts(3), actor="system", type="decision",
                     summary="d", payload_json="{}")
    hands_file(client, 1, 1, [{"type": "text", "part": {"text": "x"}}])
    assert get(client, bodies="false") == get(client)


def test_default_transcript_is_the_full_body(client):
    _big_call(client)
    assert get(client) == get(client, bodies="true")
    full = get(client)[0]
    assert [m["role"] for m in full["messages"]] == ["system", "user"]
    assert len(full["reply"]) == 5_000 and "message_count" in full


def test_single_call_endpoint_returns_the_full_body(client):
    cid = _big_call(client)
    r = client.get(f"/api/runs/{RUN}/transcript/llm-calls/{cid}")
    assert r.status_code == 200
    assert r.json() == get(client)[0]
    assert len(r.json()["messages"][0]["content"]) == 3_000 and r.json()["cursor"]


def test_single_call_endpoint_404_for_another_runs_call(client):
    client.db.insert("runs", id="r-other", created_at=ts(0), status="running", problem="p")
    other = client.db.insert("llm_calls", run_id="r-other", agent="scout", model_key="m",
                             ts_start=ts(1), status="ok", request_json="{}", response_json="{}")
    assert client.get(f"/api/runs/{RUN}/transcript/llm-calls/{other}").status_code == 404
    assert client.get(f"/api/runs/{RUN}/transcript/llm-calls/99999").status_code == 404
    assert client.get("/api/runs/nope/transcript/llm-calls/1").status_code == 404
