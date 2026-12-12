"""Heartbeat reporter: messages follow the Factory Floor reporting guide, checked by the mock server."""
import importlib.util
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from autominds.db import now_iso
from autominds.heartbeat import STAGES, HeartbeatService, Snapshot, endpoint
from tests.conftest import REPO_ROOT

RUN = "r-hb"
TOKEN = "ft_test_token_1234"
SERVER = "10.1.2.3"
URL = "http://10.1.2.3:8787/v1/events"


def _mock_server():
    spec = importlib.util.spec_from_file_location(
        "mock_factory_floor", REPO_ROOT / "scripts" / "mock_factory_floor.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return TestClient(mod.build_app(TOKEN))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _seed(db, status="running", station="developer"):
    db.insert("runs", id=RUN, created_at=now_iso(), status=status, current_station=station,
              repo_url="git@github.com:team/app.git", human_inputs=0, external_inputs=0,
              push_failing=0)
    for i in range(1, 5):
        db.insert("tasks", run_id=RUN, id=i, title=f"task {i}",
                  status="merged" if i < 2 else ("developing" if i == 2 else "pending"))
    db.insert("test_runs", run_id=RUN, phase="gate", passed=41, failed=3, errors=0, skipped=0,
              total=44, ts=now_iso())
    db.insert("llm_calls", run_id=RUN, model_key="qwen3-coder", prompt_tokens=800,
              completion_tokens=90, cost_usd=0.0)
    db.insert("llm_calls", run_id=RUN, model_key="qwen3-coder", prompt_tokens=200,
              completion_tokens=10, cost_usd=0.0)


@pytest.fixture
def server():
    return _mock_server()


@pytest.fixture
def svc(db, tmp_path, server):
    s = HeartbeatService(db, tmp_path, http=server, clock=Clock())
    s.settings.save(enabled=True, server=SERVER, token=TOKEN)
    return s


def _log(server):
    return server.get("/log").json()


def test_endpoint_forms():
    assert endpoint("10.1.2.3") == URL
    assert endpoint("10.1.2.3:8787") == URL
    assert endpoint("http://10.1.2.3:8787") == URL
    assert endpoint("http://10.1.2.3:8787/v1/events") == URL
    assert endpoint("") == ""


def test_snapshot_matches_the_guide(db):
    _seed(db)
    snap = Snapshot(db, RUN)
    hb = snap.heartbeat()
    assert hb["type"] == "heartbeat" and hb["stage"] == "developer" and hb["status"] == "working"
    assert hb["now"] == "Writing code for task 2/4: task 2"
    assert hb["progress"] == {"done": 1, "total": 4}
    assert hb["tests"] == {"passed": 41, "failed": 3}
    assert hb["human_interventions"] == 0
    assert hb["links"] == {"repo": "https://github.com/team/app"}
    assert hb["usage"] == {"llm_calls": 2, "by_model": [
        {"model": "qwen3-coder", "input_tokens": 1000, "output_tokens": 100}]}
    assert snap.pipeline() == {"type": "pipeline", "stages": STAGES, "stage": "developer"}


def test_start_sends_stages_then_heartbeat_with_auth(db, svc, server):
    _seed(db)
    sent = svc.tick()
    assert [r["type"] for r in sent] == ["pipeline", "heartbeat"]
    assert all(r["http_status"] == 202 for r in sent)
    log = _log(server)
    assert log[0]["event"]["stages"] == STAGES
    assert log[0]["content_type"] == "application/json"
    tile = server.get("/tile").json()
    assert tile["position"] == "developer 5/11" and tile["status"] == "working"


def test_heartbeat_every_interval_and_on_change(db, svc, server):
    _seed(db)
    svc.tick()
    assert svc.tick() == []  # nothing changed, not due yet
    svc.clock.t += 60
    assert [r["trigger"] for r in svc.tick()] == ["timer"]
    db.update("runs", {"id": RUN}, current_station="gate")
    sent = svc.tick()
    assert [(r["type"], r["trigger"]) for r in sent] == [("stage_change", "stage")]
    assert server.get("/tile").json()["stage"] == "gate"


def test_question_is_waiting_on_human_and_answer_is_an_intervention(db, svc, server):
    _seed(db)
    svc.tick()
    qid = db.insert("human_questions", run_id=RUN, asked_by="analyst", question="Which unit?",
                    status="open")
    sent = svc.tick()
    assert sent[0]["payload"]["status"] == "waiting_on_human"
    assert sent[0]["payload"]["now"] == "Waiting for a person to answer: Which unit?"
    db.update("human_questions", {"id": qid}, status="answered")
    db.update("runs", {"id": RUN}, human_inputs=1)
    db.insert("events", run_id=RUN, ts=now_iso(), actor="human", type="human.answer",
              summary="answered: kg")
    sent = svc.tick()
    assert [r["type"] for r in sent] == ["human_intervention", "heartbeat"]
    assert sent[0]["payload"] == {"type": "human_intervention", "message": "answered: kg",
                                  "human_interventions": 1}
    assert server.get("/tile").json()["human_interventions"] == 1


def test_done_once_when_the_run_finishes(db, svc, server):
    _seed(db)
    svc.tick()
    db.update("runs", {"id": RUN}, status="done", current_station="report")
    db.execute("UPDATE tasks SET status='merged' WHERE run_id=?", (RUN,))
    sent = svc.tick()
    assert [r["type"] for r in sent] == ["done"]
    assert sent[0]["payload"]["message"] == "AutoMinds finished: 4/4 tasks done, 41/44 tests passing"
    assert server.get("/tile").json()["finished_at"] is not None
    svc.clock.t += 600
    assert svc.tick() == []  # finished and reported


def test_awaiting_change_requests_is_done_and_new_work_clears_it(db, svc, server):
    _seed(db)
    svc.tick()
    db.update("runs", {"id": RUN}, current_station="awaiting_change_requests")
    assert [r["type"] for r in svc.tick()] == ["done"]
    db.update("runs", {"id": RUN}, current_station="analyst")  # a new issue arrived
    sent = svc.tick()
    assert sent[0]["payload"]["status"] == "working"
    assert server.get("/tile").json()["finished_at"] is None
    db.update("runs", {"id": RUN}, current_station="awaiting_change_requests")
    assert [r["type"] for r in svc.tick()] == ["done"]


def test_failures_never_raise(db, tmp_path):
    _seed(db)

    def boom(request):
        raise httpx.ConnectError("network down")

    s = HeartbeatService(db, tmp_path, http=httpx.Client(transport=httpx.MockTransport(boom)),
                         clock=Clock())
    s.settings.save(enabled=True, server=SERVER, token=TOKEN)
    sent = s.tick()
    assert sent and all(r["http_status"] is None and "network down" in r["error"] for r in sent)
    row = db.one("SELECT * FROM heartbeat_posts ORDER BY id LIMIT 1")
    assert row["error"] and json.loads(row["payload_json"])["type"] == "pipeline"


def test_wrong_token_is_401_and_logged(db, tmp_path, server):
    _seed(db)
    s = HeartbeatService(db, tmp_path, http=server, clock=Clock())
    s.settings.save(enabled=True, server=SERVER, token="wrong")
    rec = s.tick()[0]
    assert rec["http_status"] == 401 and rec["error"] == "HTTP 401"


def test_disabled_or_unconfigured_sends_nothing(db, tmp_path, server):
    _seed(db)
    s = HeartbeatService(db, tmp_path, http=server, clock=Clock())
    assert s.tick() == []
    s.settings.save(enabled=True, server=SERVER)
    assert s.tick() == []  # no token


def test_settings_file_is_private(tmp_path, svc):
    path = tmp_path / "heartbeat.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    svc.settings.save(server="10.9.9.9")
    assert svc.settings.load()["token"] == TOKEN  # a save without a token keeps it


def test_manual_sends(db, svc, server):
    _seed(db)
    assert svc.send_now("ping")["payload"] == {"type": "heartbeat"}
    assert svc.send_now("pipeline")["http_status"] == 202
    rec = svc.send_now("done", message="Shipped")
    assert rec["http_status"] == 202 and rec["payload"]["message"] == "Shipped"
    assert svc.state(RUN)["status"] == "done"
    assert all(e["answer"] == 202 for e in _log(server))


def test_api_settings_send_and_posts(tmp_path, monkeypatch):
    from autominds.app import create_app
    from autominds.config import load_config

    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.data_dir = tmp_path / "data"
    cfg.factory.runs_dir = tmp_path / "runs"
    app = create_app(cfg, recover=False, use_portal_models=False)
    server = _mock_server()
    app.state.heartbeat.http = server
    _seed(app.state.db)
    with TestClient(app) as c:
        assert c.put("/api/heartbeat/settings", json={"server": "not a url ://"}).status_code == 422
        r = c.put("/api/heartbeat/settings",
                  json={"enabled": True, "server": SERVER, "token": TOKEN})
        body = r.json()
        assert body["endpoint"] == URL and body["token"] == "set ...1234"
        assert TOKEN not in r.text
        assert body["following"] == RUN
        prev = c.get("/api/heartbeat/preview").json()["preview"]
        assert prev["heartbeat"]["stage"] == "developer"
        sent = c.post("/api/heartbeat/send", json={"kind": "heartbeat"}).json()
        assert sent["http_status"] == 202
        posts = c.get("/api/heartbeat/posts").json()
        assert posts[0]["type"] == "heartbeat" and posts[0]["http_status"] == 202


def test_failed_pipeline_is_retried_slowly_and_blocks_stage_reports(db, tmp_path, server):
    _seed(db)
    calls = []

    def flaky(request):
        calls.append(json.loads(request.content)["type"])
        if len(calls) == 1:
            raise httpx.ConnectError("blip")
        return server.post("/v1/events", content=request.content, headers=dict(request.headers))

    s = HeartbeatService(db, tmp_path, http=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(flaky(r).status_code))), clock=Clock())
    s.settings.save(enabled=True, server=SERVER, token=TOKEN)
    assert [r["type"] for r in s.tick()] == ["pipeline"]
    s.clock.t += 5
    assert s.tick() == []  # waits PIPELINE_RETRY_S before trying again
    s.clock.t += 15
    assert [r["type"] for r in s.tick()] == ["pipeline", "heartbeat"]
    assert calls == ["pipeline", "pipeline", "heartbeat"]


def test_a_400_resends_the_stages(db, svc, server):
    _seed(db)
    svc.tick()
    svc.http = _mock_server()  # the server restarted and forgot our stages
    svc.clock.t += 60
    rec = svc.tick()[0]
    assert rec["http_status"] == 400 and "not in your stages" in rec["response"]["problems"][0]
    svc.clock.t += 60
    assert [r["http_status"] for r in svc.tick()] == [202, 202]
