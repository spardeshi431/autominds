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


def call(client, sec, agent="scout", task=None, **kw):
    req = kw.pop("request", {"messages": [{"role": "user", "content": "hi"}]})
    resp = kw.pop("response", {"choices": [{"message": {"content": "yo"}}]})
    return client.db.insert("llm_calls", run_id=RUN, agent=agent, task_id=task, model_key="m",
                            ts_start=ts(sec), status="ok", prompt_tokens=3, completion_tokens=2,
                            latency_ms=9, request_json=json.dumps(req),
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
