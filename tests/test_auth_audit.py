import json
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from autominds.app import create_app
from autominds.auth import AuthConfig
from tests.test_api import tmp_cfg  # noqa: F401
from tests.test_api_modelset import _config_dir, draft  # noqa: F401
from tests.test_auth_core import SECRET, TOKENS, FakePotato

EMAIL = "a@coditas.com"
JOIN_S = 10


def _client(tmp_cfg, signed_in):  # noqa: F811
    if signed_in:
        cfg = AuthConfig.from_env(8100, {"POTATO_AUTH": "1", "POTATO_CLIENT_ID": "cid",
                                         "POTATO_CLIENT_SECRET": SECRET})
        app = create_app(tmp_cfg, recover=False, auth_cfg=cfg,
                         potato_transport=httpx.MockTransport(FakePotato()))
    else:
        app = create_app(tmp_cfg, recover=False)
    app.state.orchestrator.start = lambda run_id: None
    app.state.orchestrator.pause = lambda run_id: True  # a new request: counted
    c = TestClient(app, client=("127.0.0.1", 5000))
    if signed_in:
        cookie = app.state.auth.sessions.create(TOKENS, {"sub": "s1", "email": EMAIL, "name": "A"})
        c.cookies.set("autominds_session", cookie)
    return c, app


def _drive(c, app):
    """Exercise every human action through the API; returns the events by label."""
    db = app.state.db
    rid = c.post("/api/runs", data={"problem": "x", "empty": "true"}).json()["run_id"]
    broker = app.state.orchestrator.human
    out = {}
    t = threading.Thread(target=lambda: out.setdefault(
        "a", broker.ask(rid, "analyst", "Q?", ["y", "n"], "n", timeout_s=30)))
    t.start()
    qid = None
    for _ in range(200):
        row = db.one("SELECT id FROM human_questions WHERE run_id=?", (rid,))
        if row:
            qid = row["id"]
            break
        time.sleep(0.05)
    assert c.post(f"/api/questions/{qid}/answer", json={"answer": "y"}).status_code == 204
    t.join(JOIN_S)
    assert out["a"] == "y"
    assert c.post(f"/api/runs/{rid}/change-requests", json={"text": "more"}).status_code == 200
    db.update("runs", {"id": rid}, status="running")
    assert c.post(f"/api/runs/{rid}/pause").status_code == 204
    assert c.put("/api/model-set", json=draft()).status_code == 200
    assert c.delete("/api/model-set").status_code == 200
    payload = lambda where, *a: json.loads(db.one(  # noqa: E731
        f"SELECT payload_json FROM events WHERE {where}", a)["payload_json"])
    return {
        "run.created": payload("type='run.created'"),
        "human.answer": payload("type='human.answer'"),
        "change_request.received": payload("type='change_request.received'"),
        "pause": payload("summary='human intervention: pause'"),
        "updated": payload("summary='model set updated'"),
        "reverted": payload("summary='model set reverted to config'"),
    }, qid


def test_by_recorded_when_signed_in(tmp_cfg):  # noqa: F811
    c, app = _client(tmp_cfg, True)
    with c:
        events, qid = _drive(c, app)
        for name, p in events.items():
            assert p["by"] == EMAIL, name
        assert app.state.db.one("SELECT answered_by FROM human_questions WHERE id=?",
                                (qid,))["answered_by"] == EMAIL


def test_no_by_when_off(tmp_cfg):  # noqa: F811
    c, app = _client(tmp_cfg, False)
    with c:
        events, qid = _drive(c, app)
        for name, p in events.items():
            assert "by" not in p, name
        assert app.state.db.one("SELECT answered_by FROM human_questions WHERE id=?",
                                (qid,))["answered_by"] is None
