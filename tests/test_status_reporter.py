import json
import time

import httpx
import respx

from autominds import orchestrator
from autominds.config import StatusCfg, load_config
from autominds.db import now_iso
from autominds.status_reporter import (
    AWAITING,
    PIPELINE_RETRY_S,
    STAGES,
    StatusReporter,
    public_repo_url,
)
from tests.conftest import REPO_ROOT

RUN = "r-1"
URL = "http://floor.test:8787/v1/events"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _seed(db, station="developer", status="running"):
    db.insert("runs", id=RUN, created_at=now_iso(), status=status, current_station=station,
              repo_url="https://x-access-token:secret@github.com/team/fork.git",
              human_inputs=0, external_inputs=0, push_failing=0)
    for i in range(1, 8):
        db.insert("tasks", run_id=RUN, id=i, title="cleaning costs" if i == 3 else f"t{i}",
                  status="merged" if i < 3 else ("developing" if i == 3 else "pending"))
    db.insert("test_runs", run_id=RUN, phase="gate", passed=14, failed=2, errors=0, skipped=0,
              total=16, ts=now_iso())
    db.insert("llm_calls", run_id=RUN, model_key="qwen", prompt_tokens=100, completion_tokens=10,
              cost_usd=0.0)
    db.insert("llm_calls", run_id=RUN, model_key="qwen", prompt_tokens=50, completion_tokens=5,
              cost_usd=0.0)
    db.insert("agent_state", run_id=RUN, agent="developer", status="working")
    db.insert("agent_state", run_id=RUN, agent="scout", status="idle")


def _cfg(**kw):
    base = load_config(REPO_ROOT / "config").status.model_dump()
    return StatusCfg(**{**base, "enabled": True, "url": URL, **kw})


def _rep(db, bus, clock=None, **kw):
    return StatusReporter(_cfg(**kw), db, bus, RUN, clock=clock or Clock())


def _sent(route):
    return [json.loads(c.request.content) for c in route.calls]


def test_awaiting_name_matches_the_orchestrator():
    assert AWAITING == orchestrator.AWAITING


def test_repo_link_never_carries_credentials():
    assert public_repo_url("https://x-access-token:s3@github.com/a/b.git") == "https://github.com/a/b"
    assert public_repo_url("git@github.com:a/b.git") == "https://github.com/a/b"
    assert public_repo_url("/tmp/local/repo") is None and public_repo_url(None) is None


def test_heartbeat_payload_follows_the_guide(db, bus, monkeypatch):
    _seed(db)
    monkeypatch.setenv("FACTORY_TOKEN", "ft_x")
    body = _rep(db, bus, links={"deploy": "https://app.test"}).payload("heartbeat")
    assert body["type"] == "heartbeat" and body["stage"] == "developer"
    assert body["status"] == "working"
    assert body["now"] == "Writing code · task 3/7: cleaning costs"
    assert body["progress"] == {"done": 2, "total": 7}
    assert body["tests"] == {"passed": 14, "failed": 2}
    assert body["agents_active"] == 1 and body["human_interventions"] == 0
    assert body["links"] == {"repo": "https://github.com/team/fork", "deploy": "https://app.test"}
    assert body["usage"] == {"llm_calls": 2, "by_model": [
        {"model": "qwen", "input_tokens": 150, "output_tokens": 15}]}  # no price: no cost_usd
    assert "stages" not in body and "_summary" not in body
    assert "secret" not in json.dumps(body)


def test_stages_drop_what_the_run_options_skip(db, bus):
    _seed(db)
    db.update("runs", {"id": RUN}, options_json=json.dumps({"stop_after": "plan"}))
    st = _rep(db, bus).state()
    assert st["stages"] == ["scout", "standards", "analyst", "planner", "report"]
    assert all(len(s) <= 30 for s in STAGES) and len(STAGES) <= 20


def test_status_mapping(db, bus):
    _seed(db)
    rep = _rep(db, bus)
    db.insert("human_questions", run_id=RUN, question="Which DB?", status="open")
    assert rep.state()["status"] == "waiting_on_human"
    db.execute("UPDATE human_questions SET status='answered'")
    db.update("runs", {"id": RUN}, current_station=AWAITING)
    st = rep.state()
    assert st["status"] == "done" and st["stage"] == "report"  # shipped, open for changes
    db.insert("change_requests", run_id=RUN, text="add X", status="pending")
    st = rep.state()  # a change request reopens the run
    assert st["status"] == "working" and st["now"] == "Applying a change request"
    db.update("runs", {"id": RUN}, status="failed", error="boom")
    assert rep.state()["status"] == "blocked" and "boom" in rep.state()["now"]


@respx.mock
def test_tick_sends_pipeline_then_changes_then_heartbeats(db, bus, monkeypatch):
    _seed(db)
    monkeypatch.setenv("FACTORY_TOKEN", "ft_secret")
    route = respx.post(URL).mock(return_value=httpx.Response(202, json={"ok": True}))
    clock = Clock()
    rep = _rep(db, bus, clock)
    assert rep.tick() == "pipeline"
    assert route.calls[0].request.headers["authorization"] == "Bearer ft_secret"
    first = _sent(route)[0]
    assert first["stages"] == list(STAGES) and first["stage"] == "developer"
    clock.t += 1
    assert rep.tick() is None  # nothing changed, heartbeat not due
    db.update("runs", {"id": RUN}, current_station="gate")
    assert rep.tick() is None  # within the gap after the last message
    clock.t += 3
    assert rep.tick() == "stage_change" and _sent(route)[-1]["stage"] == "gate"
    db.execute("UPDATE runs SET human_inputs=1 WHERE id=?", (RUN,))
    bus.emit(RUN, "decision", "human", "human intervention: pause")
    clock.t += 3
    assert rep.tick() == "human_intervention"
    assert _sent(route)[-1]["message"] == "human intervention: pause"
    clock.t += 60
    assert rep.tick() == "heartbeat"
    db.update("runs", {"id": RUN}, current_station=AWAITING)
    clock.t += 3
    assert rep.tick() == "done" and _sent(route)[-1]["status"] == "done"
    clock.t += 3
    assert rep.tick() is None  # done is sent once
    db.insert("change_requests", run_id=RUN, text="add X", status="pending")
    clock.t += 3
    assert rep.tick() == "stage_change" and _sent(route)[-1]["status"] == "working"
    db.execute("UPDATE change_requests SET status='applied'")
    clock.t += 3
    assert rep.tick() == "done"  # finished again: a second done
    posts = db.query("SELECT * FROM status_posts ORDER BY id")
    assert len(posts) == len(route.calls) and all(p["http_status"] == 202 for p in posts)
    assert "ft_secret" not in json.dumps([dict(p) for p in posts])


@respx.mock
def test_refused_messages_go_lean_and_pipeline_is_resent(db, bus):
    _seed(db)
    route = respx.post(URL).mock(side_effect=[
        httpx.Response(202),
        httpx.Response(400, json={"problems": ["usage: bad shape"]}),
        httpx.Response(202), httpx.Response(202)])
    clock = Clock()
    rep = _rep(db, bus, clock)
    assert rep.tick() == "pipeline"
    clock.t += 60
    assert rep.tick() == "heartbeat"
    row = db.one("SELECT error FROM status_posts ORDER BY id DESC LIMIT 1")
    assert row["error"] == "HTTP 400: usage: bad shape"
    clock.t += PIPELINE_RETRY_S
    assert rep.tick() == "pipeline"
    clock.t += 60
    assert rep.tick() == "heartbeat"
    assert set(_sent(route)[-1]) == {"type", "stage", "status", "now"}  # lean after a 400


@respx.mock
def test_network_error_is_logged_never_raised(db, bus):
    _seed(db)
    respx.post(URL).mock(side_effect=httpx.ConnectError("down"))
    rep = _rep(db, bus)
    assert rep.send("heartbeat") is None
    row = db.one("SELECT * FROM status_posts WHERE run_id=?", (RUN,))
    assert row["http_status"] is None and "ConnectError" in row["error"]
    assert db.one("SELECT 1 FROM events WHERE type='status.post'") is not None


@respx.mock
def test_rate_limit_and_429_back_off(db, bus):
    _seed(db)
    respx.post(URL).mock(return_value=httpx.Response(429))
    clock = Clock()
    rep = _rep(db, bus, clock)
    assert rep.tick() == "pipeline"
    clock.t += 10
    assert rep.tick() is None  # held after a 429
    clock.t += 20
    assert rep.tick() == "pipeline"  # its retry is due 30 s after the first try


def test_disabled_reporter_posts_nothing(db, bus):
    _seed(db)
    thread = StatusReporter(StatusCfg(enabled=False, url=URL), db, bus, RUN).start()
    thread.join(2)
    assert not thread.is_alive() and db.query("SELECT * FROM status_posts") == []


@respx.mock
def test_thread_reports_and_sends_done_when_the_run_finishes(db, bus):
    _seed(db)
    route = respx.post(URL).mock(return_value=httpx.Response(202))
    reporter = StatusReporter(_cfg(interval_s=0), db, bus, RUN, poll_s=0.05)
    thread = reporter.start()
    deadline = time.monotonic() + 3
    while len(route.calls) < 1 and time.monotonic() < deadline:
        time.sleep(0.02)
    db.execute("UPDATE tasks SET status='merged' WHERE run_id=?", (RUN,))
    db.update("runs", {"id": RUN}, status="done", current_station="report")
    thread.join(5)
    assert not thread.is_alive()
    sent = _sent(route)
    assert sent[0]["type"] == "pipeline"
    assert sent[-1]["type"] == "done" and sent[-1]["message"].startswith("Shipped: 7/7 tasks")


@respx.mock
def test_failed_run_ends_with_a_blocked_heartbeat(db, bus):
    _seed(db)
    route = respx.post(URL).mock(return_value=httpx.Response(202))
    db.update("runs", {"id": RUN}, status="failed", error="clone failed")
    _rep(db, bus).final()
    last = _sent(route)[-1]
    assert last["type"] == "heartbeat" and last["status"] == "blocked"
