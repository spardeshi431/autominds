import json
import sys
import threading
import types
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from autominds.app import create_app
from autominds.config import load_config
from tests.conftest import REPO_ROOT
from tests.seed import seed


@pytest.fixture
def tmp_cfg(tmp_path):
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.data_dir = tmp_path / "data"
    cfg.factory.runs_dir = tmp_path / "runs"
    return cfg


@pytest.fixture
def client_seeded(tmp_cfg):
    app = create_app(tmp_cfg, recover=False)
    run_id = seed(app.state.db, tmp_cfg.factory.runs_dir)
    with TestClient(app) as c:
        c.run_id, c.db, c.app_ = run_id, app.state.db, app
        yield c


class FakeOrchestrator:
    def __init__(self, real):
        self.real, self.started, self.paused = real, [], []
        self.human = real.human

    def create_run(self, *args, **kw):
        return self.real.create_run(*args, **kw)

    def start(self, run_id):
        self.started.append(run_id)

    def pause(self, run_id):
        self.paused.append(run_id)
        return True  # a new request


@pytest.fixture
def client_with_fake_orchestrator(tmp_cfg):
    app = create_app(tmp_cfg, recover=False)
    app.state.orchestrator = FakeOrchestrator(app.state.orchestrator)
    with TestClient(app) as c:
        c.app_, c.cfg = app, tmp_cfg
        yield c


def test_list_and_detail(client_seeded):
    runs = client_seeded.get("/api/runs").json()
    assert len(runs) == 1
    r = runs[0]
    assert r["problem_title"] == "Todo API" and r["tokens"] > 0 and r["duration_s"] > 0
    assert r["percent_complete"] == 100.0
    d = client_seeded.get(f"/api/runs/{client_seeded.run_id}").json()
    assert len(d["tasks"]) == 5 and d["metrics"]["tests_total"] > 0
    assert d["stations"] and {a["name"] for a in d["artifacts"]} == {"spec.md", "plan.json", "report.md"}
    assert client_seeded.get("/api/runs/nope").status_code == 404


def test_events_filters(client_seeded):
    base = f"/api/runs/{client_seeded.run_id}/events"
    allev = client_seeded.get(base, params={"limit": 2000}).json()
    assert len(allev) >= 40 and [e["id"] for e in allev] == sorted(e["id"] for e in allev)
    gates = client_seeded.get(base, params={"type": "gate.result"}).json()
    assert gates and all(e["type"] == "gate.result" for e in gates)
    assert isinstance(gates[0]["payload"], dict)
    mid = allev[10]["id"]
    after = client_seeded.get(base, params={"after": mid}).json()
    assert after and all(e["id"] > mid for e in after)
    assert all(e["actor"] == "reviewer" for e in client_seeded.get(base, params={"agent": "reviewer"}).json())
    assert all(e["task_id"] == 2 for e in client_seeded.get(base, params={"task": 2}).json())
    assert len(client_seeded.get(base, params={"limit": 3}).json()) == 3
    assert client_seeded.get(base, params={"limit": 5000}).status_code == 422


def test_agents_aggregate_tokens(client_seeded):
    cards = client_seeded.get(f"/api/runs/{client_seeded.run_id}/agents").json()
    total_in = client_seeded.db.one("SELECT SUM(prompt_tokens) AS n FROM llm_calls")["n"]
    total_out = client_seeded.db.one("SELECT SUM(completion_tokens) AS n FROM llm_calls")["n"]
    assert sum(c["tokens_in"] for c in cards) == total_in
    assert sum(c["tokens_out"] for c in cards) == total_out
    assert sum(c["calls"] for c in cards) == 20
    scout = next(c for c in cards if c["agent"] == "scout")
    assert scout["time_spent_s"] == 60 and scout["avg_latency_ms"] > 0


def test_timeline_and_usage(client_seeded):
    rid = client_seeded.run_id
    tl = client_seeded.get(f"/api/runs/{rid}/timeline").json()
    assert tl[0]["name"] == "scout" and tl[0]["agent"] == "scout" and tl[0]["start"] < tl[0]["end"]
    assert {"name", "agent", "task_id", "start", "end", "status"} <= set(tl[0])
    for group in ("agent", "task"):
        rows = client_seeded.get(f"/api/runs/{rid}/usage", params={"group": group}).json()
        assert sum(r["calls"] for r in rows) == 20
    assert client_seeded.get(f"/api/runs/{rid}/usage", params={"group": "bad"}).status_code == 422


def test_usage_group_by_model(client_seeded):
    rows = client_seeded.get(f"/api/runs/{client_seeded.run_id}/usage", params={"group": "model"}).json()
    assert {r["key"] for r in rows} == {"qwen3-coder", "deepseek-v3.2"}
    for r in rows:
        db = client_seeded.db.one("SELECT SUM(prompt_tokens) AS a, SUM(cost_usd) AS c, COUNT(*) AS n "
                                  "FROM llm_calls WHERE model_key=?", (r["key"],))
        assert (r["tokens_in"], r["calls"]) == (db["a"], db["n"])
        assert r["cost_usd"] == pytest.approx(db["c"])


def test_llm_call_detail_has_bodies(client_seeded):
    rid = client_seeded.run_id
    calls = client_seeded.get(f"/api/runs/{rid}/llm-calls").json()
    assert len(calls) == 20 and "request" not in calls[0] and "request_json" not in calls[0]
    only = client_seeded.get(f"/api/runs/{rid}/llm-calls", params={"agent": "scout"}).json()
    assert only and all(c["agent"] == "scout" for c in only)
    d = client_seeded.get(f"/api/llm-calls/{calls[0]['id']}").json()
    assert d["request"]["messages"][0]["role"] == "user" and d["response"]["choices"]
    assert client_seeded.get("/api/llm-calls/99999").status_code == 404


def test_stream_emits_new_events(client_seeded):
    rid = client_seeded.run_id
    last = client_seeded.db.one("SELECT MAX(id) AS m FROM events")["m"]
    threading.Timer(0.3, lambda: client_seeded.app_.state.bus.emit(
        rid, "decision", "tester", "live one")).start()
    with client_seeded.stream("GET", f"/api/runs/{rid}/stream",
                              params={"after": last, "timeout_s": 3}) as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        frames = r.read().decode().split("\n\n")
    events = [f for f in frames if "event: event" in f]
    assert len(events) == 1 and "live one" in events[0] and f"id: {last + 1}" in events[0]
    assert any(f.startswith("event: metrics") for f in frames)


def test_stream_resumes_from_last_event_id(client_seeded):
    rid = client_seeded.run_id
    ids = [e["id"] for e in client_seeded.get(f"/api/runs/{rid}/events", params={"limit": 2000}).json()]
    with client_seeded.stream("GET", f"/api/runs/{rid}/stream", params={"timeout_s": 1.5},
                              headers={"Last-Event-ID": str(ids[-3])}) as r:
        body = r.read().decode()
    assert body.count("event: event") == 2
    assert client_seeded.get("/api/runs/nope/stream", params={"timeout_s": 1}).status_code == 404


def test_post_change_request_and_answer_question(client_seeded):
    rid = client_seeded.run_id
    before = client_seeded.db.one("SELECT external_inputs AS n FROM runs WHERE id=?", (rid,))["n"]
    r = client_seeded.post(f"/api/runs/{rid}/change-requests", json={"text": "add dark mode"})
    assert r.status_code == 200 and r.json()["id"] > 0
    assert client_seeded.db.one("SELECT external_inputs AS n FROM runs WHERE id=?", (rid,))["n"] == before + 1
    assert client_seeded.db.one("SELECT source FROM change_requests WHERE id=?", (r.json()["id"],))["source"] == "portal"
    assert client_seeded.post(f"/api/runs/{rid}/change-requests", json={"text": "  "}).status_code == 422

    q = client_seeded.get(f"/api/runs/{rid}/questions").json()
    assert len(q) == 1 and q[0]["status"] == "open" and q[0]["options"] == ["yes", "no"]
    assert client_seeded.post(f"/api/questions/{q[0]['id']}/answer", json={"answer": "yes"}).status_code == 204
    assert client_seeded.get(f"/api/runs/{rid}/questions").json()[0]["status"] == "answered"
    assert client_seeded.post(f"/api/questions/{q[0]['id']}/answer", json={"answer": "no"}).status_code == 409
    assert client_seeded.post("/api/questions/999/answer", json={"answer": "x"}).status_code == 404


def test_artifacts_allow_list(client_seeded):
    rid = client_seeded.run_id
    r = client_seeded.get(f"/api/runs/{rid}/artifacts/spec.md")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain") and "AC-1" in r.text
    assert client_seeded.get(f"/api/runs/{rid}/artifacts/events.jsonl").status_code == 404
    assert client_seeded.get(f"/api/runs/{rid}/artifacts/..%2F..%2Fdata%2Fautominds.db").status_code == 404


def test_status_posts_audit_models_bench_probe(client_seeded):
    rid = client_seeded.run_id
    posts = client_seeded.get(f"/api/runs/{rid}/status-posts").json()
    assert len(posts) == 2 and isinstance(posts[0]["payload"], dict)
    audit = client_seeded.get(f"/api/runs/{rid}/audit.json")
    assert f'filename="audit-{rid}.json"' in audit.headers["content-disposition"]
    assert len(audit.json()) == client_seeded.db.one("SELECT COUNT(*) AS n FROM events")["n"]
    m = client_seeded.get("/api/models").json()
    assert set(m["roles"]["developer"]) <= {x["key"] for x in m["models"]}
    assert any(x["allowed"] and x["roles"] for x in m["models"])
    assert client_seeded.post("/api/models/nope/test").status_code == 404
    assert client_seeded.get("/api/bench").json() == []
    assert client_seeded.get("/api/probe/latest").json() == []
    assert "RunSummary" in client_seeded.get("/openapi.json").json()["components"]["schemas"]


def test_floor_view_and_send(client_seeded, monkeypatch):
    rid = client_seeded.run_id
    monkeypatch.delenv("FACTORY_TOKEN", raising=False)
    v = client_seeded.get(f"/api/runs/{rid}/floor").json()
    assert v["enabled"] is False and v["token_set"] is False and v["token_env"] == "FACTORY_TOKEN"
    assert v["stages"][0] == "scout" and v["preview"]["type"] == "heartbeat"
    assert v["sent"] == 2 and v["failed"] == 0 and v["last_http"] == 202
    posts = client_seeded.db.query("SELECT ts FROM status_posts ORDER BY id")
    assert v["finished_at"] == posts[1]["ts"]  # the done after the working heartbeat
    r = client_seeded.post(f"/api/runs/{rid}/floor/send", json={"type": "done"})
    assert r.status_code == 409 and "reporting is off" in r.json()["detail"]
    assert client_seeded.post(f"/api/runs/{rid}/floor/send", json={"type": "x"}).status_code == 422
    client_seeded.app_.state.cfg.status.enabled = True
    client_seeded.app_.state.cfg.status.url = "http://floor.test:8787/v1/events"
    monkeypatch.setenv("FACTORY_TOKEN", "ft_t")
    import httpx
    import respx
    with respx.mock:
        route = respx.post("http://floor.test:8787/v1/events").mock(
            return_value=httpx.Response(400, json={"problems": ["stage not in stages"]}))
        sent = client_seeded.post(f"/api/runs/{rid}/floor/send", json={"type": "heartbeat"}).json()
    assert sent == {"http_status": 400, "error": "HTTP 400: stage not in stages"}
    assert len(route.calls) == 2  # refused, then sent again lean
    assert client_seeded.get(f"/api/runs/{rid}/floor").json()["token_set"] is True


def test_model_test_reports_errors_as_ok_false(client_seeded):
    def boom(*a, **k):
        raise RuntimeError("no network")
    client_seeded.app_.state.gateway.chat = boom
    r = client_seeded.post("/api/models/qwen3-coder/test")
    assert r.status_code == 200 and r.json()["ok"] is False and "no network" in r.json()["error"]
    client_seeded.app_.state.gateway.chat = lambda *a, **k: {"usage": {"prompt_tokens": 5, "completion_tokens": 1}}
    r = client_seeded.post("/api/models/qwen3-coder/test").json()
    assert r["ok"] is True and r["tokens"] == 6


def _inputs(c):
    return {k: v for k, v in {"problem": "# Build it\n", "target_branch": "main"}.items()}


def test_create_run_multipart_starts_run(client_with_fake_orchestrator):
    c = client_with_fake_orchestrator
    r = c.post("/api/runs", data={**_inputs(c), "repo_url": "https://example.com/x.git"},
               files=[("standards", ("../../evil name.md", b"# rules", "text/markdown")),
                      ("standards", ("evil name.md", b"# rules2", "text/markdown"))])
    assert r.status_code == 200, r.text
    run_id = r.json()["run_id"]
    assert c.app_.state.orchestrator.started == [run_id]
    inputs = c.cfg.factory.runs_dir / run_id / "inputs"
    assert sorted(p.name for p in inputs.iterdir()) == ["evil_name-1.md", "evil_name.md"]
    row = c.app_.state.db.one("SELECT repo_url, target_branch FROM runs WHERE id=?", (run_id,))
    assert row == {"repo_url": "https://example.com/x.git", "target_branch": "main"}


def test_create_run_validation(client_with_fake_orchestrator):
    c = client_with_fake_orchestrator
    assert c.post("/api/runs", data={"problem": " ", "empty": "true"}).status_code == 422
    assert c.post("/api/runs", data={"problem": "x"}).status_code == 422
    assert c.post("/api/runs", data={"problem": "x", "empty": "true", "repo_url": "u"}).status_code == 422
    assert c.post("/api/runs", data={"problem": "x", "empty": "true", "freeze_at": "25:99"}).status_code == 422
    assert c.app_.state.orchestrator.started == []
    assert c.post("/api/runs", data={"problem": "x", "empty": "true"}).status_code == 200


def test_control_counts_as_human_intervention(client_with_fake_orchestrator):
    c = client_with_fake_orchestrator
    db = c.app_.state.db
    db.insert("runs", id="r-1", created_at="2026-12-12T00:00:00+00:00", status="running", human_inputs=0)
    assert c.post("/api/runs/r-1/pause").status_code == 204
    assert c.app_.state.orchestrator.paused == ["r-1"]
    assert db.one("SELECT human_inputs AS n FROM runs WHERE id='r-1'")["n"] == 1
    ev = db.one("SELECT summary, payload_json FROM events WHERE run_id='r-1' AND type='decision'")
    assert ev["summary"] == "human intervention: pause"
    assert json.loads(ev["payload_json"]) == {"action": "pause", "via": "api"}
    # invalid status: 409 and no increment
    db.update("runs", {"id": "r-1"}, status="done")
    for action in ("pause", "resume", "abort"):
        assert c.post(f"/api/runs/r-1/{action}").status_code == 409
    assert db.one("SELECT human_inputs AS n FROM runs WHERE id='r-1'")["n"] == 1
    assert c.post("/api/runs/nope/pause").status_code == 404
    assert c.post("/api/runs/r-1/explode").status_code == 422


ABORT_REQUESTED = "abort requested — stopping the current step"
PAUSE_REQUESTED = "pause requested — stopping after the current step"


def _busy_run(c, monkeypatch):
    """A running run whose step stays busy until the run's cancel event is set, as a coding
    agent would."""
    orch = c.app_.state.orchestrator
    monkeypatch.setattr(orch, "_run", lambda run_id, resuming: orch._cancel[run_id].wait(30))
    rid = orch.create_run("busy run", None)
    orch.start(rid)
    return orch, rid


def _human_inputs(db, rid):
    return db.one("SELECT human_inputs AS n FROM runs WHERE id=?", (rid,))["n"]


def _decisions(db, rid):
    return [e["summary"] for e in db.query(
        "SELECT summary FROM events WHERE run_id=? AND type='decision' ORDER BY id", (rid,))]


def test_repeated_abort_counts_once_and_shows_pending(client_seeded, monkeypatch):
    c, db = client_seeded, client_seeded.db
    orch, rid = _busy_run(c, monkeypatch)
    assert c.get(f"/api/runs/{rid}").json()["stop_pending"] is None
    assert c.post(f"/api/runs/{rid}/abort").status_code == 204
    assert c.post(f"/api/runs/{rid}/abort").status_code == 204
    assert _human_inputs(db, rid) == 1
    assert _decisions(db, rid).count(ABORT_REQUESTED) == 1
    assert _decisions(db, rid).count("human intervention: abort") == 1
    assert c.get(f"/api/runs/{rid}").json()["stop_pending"] == "abort"
    assert orch._cancel[rid].is_set()  # the running step is told to stop now


def test_repeated_pause_counts_once_and_an_abort_upgrades_it(client_seeded, monkeypatch):
    c, db = client_seeded, client_seeded.db
    orch, rid = _busy_run(c, monkeypatch)
    for _ in range(2):
        assert c.post(f"/api/runs/{rid}/pause").status_code == 204
    assert _human_inputs(db, rid) == 1
    assert _decisions(db, rid).count(PAUSE_REQUESTED) == 1
    assert c.get(f"/api/runs/{rid}").json()["stop_pending"] == "pause"
    assert not orch._cancel[rid].is_set()  # a pause lets the running step finish
    assert c.post(f"/api/runs/{rid}/abort").status_code == 204  # an upgrade: a new request
    assert c.post(f"/api/runs/{rid}/pause").status_code == 204  # never a downgrade
    assert _human_inputs(db, rid) == 2
    assert c.get(f"/api/runs/{rid}").json()["stop_pending"] == "abort"
    assert _decisions(db, rid).count(ABORT_REQUESTED) == 1


def test_agent_cards_union_and_station_mapped_time(client_seeded):
    rid, db = client_seeded.run_id, client_seeded.db
    db.insert("llm_calls", run_id=rid, agent="ghost", task_id=None, model_key="qwen3-coder",
              prompt_tokens=7, completion_tokens=3, latency_ms=10, cost_usd=0.0, status="ok")
    now = datetime.now(timezone.utc)
    db.insert("stations", run_id=rid, name="final_qa_recheck", status="running",
              started_at=(now - timedelta(seconds=30)).isoformat())
    cards = {c["agent"]: c for c in client_seeded.get(f"/api/runs/{rid}/agents").json()}
    ghost = cards["ghost"]
    assert (ghost["status"], ghost["task_id"], ghost["step"], ghost["model_key"]) == ("idle", None, None, None)
    assert ghost["tokens_in"] == 7
    assert sum(c["tokens_in"] for c in cards.values()) == db.one("SELECT SUM(prompt_tokens) AS n FROM llm_calls")["n"]
    assert cards["developer"]["time_spent_s"] > 0
    assert cards["qa"]["time_spent_s"] >= 90  # closed final_qa (60s) + running final_qa_recheck (~30s)
    assert cards["reviewer"]["time_spent_s"] > 0


def test_duration_only_grows_while_running(client_seeded):
    rid, db = client_seeded.run_id, client_seeded.db
    db.update("runs", {"id": rid}, created_at="2026-12-12T09:00:00+00:00", status="paused")
    last = db.one("SELECT ts FROM events WHERE run_id=? ORDER BY id DESC LIMIT 1", (rid,))["ts"]
    want = (datetime.fromisoformat(last) - datetime(2026, 12, 12, 9, tzinfo=timezone.utc)).total_seconds()
    assert client_seeded.get("/api/runs").json()[0]["duration_s"] == want
    db.update("runs", {"id": rid}, status="running",
              created_at=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat())
    assert client_seeded.get("/api/runs").json()[0]["duration_s"] >= 7200


def test_stream_heartbeat(client_seeded, monkeypatch):
    from autominds.api import routes
    monkeypatch.setattr(routes, "HEARTBEAT_EVERY_S", 0.1)
    monkeypatch.setattr(routes, "STREAM_POLL_S", 0.05)
    monkeypatch.setattr(routes, "METRICS_EVERY_S", 0.5)
    last = client_seeded.db.one("SELECT MAX(id) AS m FROM events")["m"]
    with client_seeded.stream("GET", f"/api/runs/{client_seeded.run_id}/stream",
                              params={"after": last, "timeout_s": 0.6}) as r:
        body = r.read().decode()
    assert body.count(": heartbeat") >= 2


def _fake_probe(monkeypatch, fn):
    mod = types.ModuleType("autominds.probe")
    mod.run_probe = fn
    monkeypatch.setitem(sys.modules, "autominds.probe", mod)


def test_probe_latest_is_the_newest_batch(client_seeded):
    db = client_seeded.db
    for rid, score in (("probe-1", 1.0), ("probe-1", 0.9), ("probe-2", 0.5), ("probe-2", 0.4)):
        db.insert("probe_results", run_id=rid, model_key="m", check_name="c", score=score,
                  latency_ms=1, tokens=1, ts="2026-12-12T00:00:00")
    assert [p["score"] for p in client_seeded.get("/api/probe/latest").json()] == [0.5, 0.4]


def test_probe_absent_is_501(client_seeded, monkeypatch):
    monkeypatch.setitem(sys.modules, "autominds.probe", None)  # import raises ModuleNotFoundError
    r = client_seeded.post("/api/probe")
    assert r.status_code == 501 and r.json() == {"detail": "probe not available"}


def test_probe_runs_once_at_a_time_and_reports_errors(client_seeded, monkeypatch):
    started, release = threading.Event(), threading.Event()
    calls = []

    def run_probe(gateway, models, keys=None):
        calls.append((gateway, models))
        started.set()
        release.wait(5)
        raise RuntimeError("probe blew up")

    _fake_probe(monkeypatch, run_probe)
    assert client_seeded.post("/api/probe").status_code == 202
    assert started.wait(5)
    assert client_seeded.post("/api/probe").status_code == 409
    release.set()
    for _ in range(100):
        ev = client_seeded.db.one("SELECT summary FROM events WHERE run_id='probe' AND type='error'")
        if ev:
            break
        threading.Event().wait(0.05)
    assert ev and "probe blew up" in ev["summary"]
    assert calls[0][0] is client_seeded.app_.state.gateway
    assert calls[0][1] is client_seeded.app_.state.cfg.models
    for _ in range(100):  # the lock is released after the failure
        if client_seeded.post("/api/probe").status_code == 202:
            break
        threading.Event().wait(0.05)
    else:
        pytest.fail("probe lock never released")
    release.set()


def test_probe_suggested_404_then_ladders_from_latest_batch(client_seeded):
    assert client_seeded.get("/api/probe/suggested").status_code == 404
    db = client_seeded.db
    for model, score in (("qwen3-coder", 1.0), ("glm-4.7", 0.5)):
        for check in ("bugfix", "json_plan", "review_catch", "summarize"):
            db.insert("probe_results", run_id="probe-9", model_key=model, check_name=check,
                      score=score, latency_ms=10, tokens=1, ts="t")
    body = client_seeded.get("/api/probe/suggested").json()
    assert body["run_id"] == "probe-9"
    assert body["roles"]["developer"] == ["qwen3-coder", "glm-4.7"]
    assert body["roles"]["reviewer"] == ["glm-4.7", "qwen3-coder"]


def test_change_request_on_aborted_run_is_409(client_seeded):
    rid = client_seeded.run_id
    client_seeded.db.update("runs", {"id": rid}, status="aborted")
    r = client_seeded.post(f"/api/runs/{rid}/change-requests", json={"text": "add dark mode"})
    assert r.status_code == 409 and "aborted" in r.json()["detail"]
    assert client_seeded.db.query("SELECT 1 FROM change_requests WHERE text='add dark mode'") == []


def test_model_test_never_reports_a_fallback_as_ok(client_seeded):
    """B6: the probe ladder must not answer for a down model."""
    seen = {}

    def chat(run_id, agent, task_id, body, **kw):
        seen.update(kw, model=body["model"])
        return {"usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    client_seeded.app_.state.gateway.chat = chat
    assert client_seeded.post("/api/models/qwen3-coder/test").json()["ok"] is True
    assert seen == {"model": "qwen3-coder", "fallback": False, "retry": False,
                    "prompt_name": "model_test"}
