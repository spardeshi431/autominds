import json
import os

import pytest
from fastapi.testclient import TestClient

from autominds import app as app_mod
from autominds.app import create_app, load_dotenv
from autominds.config import load_config
from autominds.orchestrator import Orchestrator
from tests.conftest import REPO_ROOT


@pytest.fixture
def tmp_cfg(tmp_path):
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.data_dir = tmp_path / "data"
    cfg.factory.runs_dir = tmp_path / "runs"
    return cfg


@pytest.fixture
def static_dir(tmp_path, monkeypatch):
    d = tmp_path / "static"
    d.mkdir()
    monkeypatch.setattr(app_mod, "STATIC", d)
    return d


def test_create_app_serves_gateway_and_spa(tmp_cfg, static_dir):
    (static_dir / "index.html").write_text("<html>portal</html>")
    (static_dir / "logo.txt").write_text("logo")
    with TestClient(create_app(tmp_cfg)) as c:
        r = c.get("/g/r/-/-/v1/models")
        assert r.status_code == 200 and r.json()["object"] == "list"
        assert "portal" in c.get("/some/route").text
        assert c.get("/logo.txt").text == "logo"
        assert c.get("/api/nope").status_code == 404
        assert c.get("/g/nope").status_code in (404, 405)


def test_no_portal_returns_json(tmp_cfg, static_dir):
    with TestClient(create_app(tmp_cfg)) as c:
        assert c.get("/").json() == {"name": "AutoMinds", "portal": "not built"}


def _seed_running(app, run_id="r-1"):
    app.state.db.insert("runs", id=run_id, created_at="2026-12-12T00:00:00", status="running",
                        human_inputs=0)


def _events(app, run_id):
    return [(e["type"], json.loads(e["payload_json"])) for e in
            app.state.db.query("SELECT type, payload_json FROM events WHERE run_id=? ORDER BY id",
                               (run_id,))]


def test_startup_resumes_running_runs(tmp_cfg, monkeypatch):
    monkeypatch.setenv("AUTOMINDS_RESTART_COUNT", "3")
    resumed = []
    monkeypatch.setattr(Orchestrator, "resume", lambda self, rid: resumed.append(rid))
    app = create_app(tmp_cfg)
    _seed_running(app)
    with TestClient(app):
        pass
    assert resumed == ["r-1"]
    ev = [p for t, p in _events(app, "r-1") if t == "watchdog.restart"]
    assert ev == [{"restart_count": 3, "manual": False}]
    assert app.state.db.one("SELECT human_inputs h FROM runs")["h"] == 0


def test_manual_restart_counts_as_human_input(tmp_cfg, monkeypatch):
    monkeypatch.delenv("AUTOMINDS_RESTART_COUNT", raising=False)
    monkeypatch.setattr(Orchestrator, "resume", lambda self, rid: None)
    app = create_app(tmp_cfg)
    _seed_running(app)
    with TestClient(app):
        pass
    assert [p for t, p in _events(app, "r-1") if t == "watchdog.restart"] == [{"manual": True}]
    assert app.state.db.one("SELECT human_inputs h FROM runs")["h"] == 1


def test_dotenv_does_not_override(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('# c\nAM_KEEP=file\nAM_NEW="quoted value"\nexport AM_EXP=1\n')
    monkeypatch.setenv("AM_KEEP", "shell")
    for k in ("AM_NEW", "AM_EXP"):
        monkeypatch.delenv(k, raising=False)
    load_dotenv(env)
    assert os.environ["AM_KEEP"] == "shell"
    assert os.environ["AM_NEW"] == "quoted value" and os.environ["AM_EXP"] == "1"
    monkeypatch.delenv("AM_NEW"); monkeypatch.delenv("AM_EXP")
