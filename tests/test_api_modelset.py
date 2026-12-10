import json

import httpx
import pytest
from fastapi.testclient import TestClient

from autominds.app import create_app
from autominds.config import load_config
from autominds.ladders import ROLES, auto_ladders
from tests.conftest import REPO_ROOT
from tests.test_api import tmp_cfg  # noqa: F401

KEY = "sk-SECRET-1234"
BASE = "https://llm.example.test/v1"


@pytest.fixture(autouse=True)
def _config_dir(monkeypatch):
    monkeypatch.setenv("AUTOMINDS_CONFIG", str(REPO_ROOT / "config"))
    monkeypatch.delenv("AUTOMINDS_KEY_ACME", raising=False)


@pytest.fixture
def client(tmp_cfg):  # noqa: F811
    app = create_app(tmp_cfg, recover=False)
    with TestClient(app) as c:
        c.app_, c.cfg = app, tmp_cfg
        yield c


def draft(**over):
    d = {"providers": [{"name": "acme", "base_url": BASE, "api_key": KEY}],
         "models": [{"key": "big", "provider": "acme", "model_id": "qwen3-coder-480b"},
                    {"key": "small", "provider": "acme", "model_id": "llama-3.1-8b"}]}
    d.update(over)
    return d


def test_get_model_set_from_config(client):
    body = client.get("/api/model-set").json()
    assert body["source"] == "config"
    assert len(body["role_descriptions"]) == 9
    assert body["explainer"]
    assert body["providers"] and body["models"]


def test_put_replaces_live_and_hides_key(client):
    r = client.put("/api/model-set", json=draft())
    assert r.status_code == 200, r.text
    bodies = [r.text, client.get("/api/model-set").text, client.get("/api/models").text,
              client.post("/api/model-set/auto-assign", json=draft()).text]
    view = client.get("/api/model-set").json()
    assert view["source"] == "portal"
    assert view["providers"] == [{"name": "acme", "base_url": BASE, "key_set": True,
                                  "key_hint": "…1234"}]
    assert list(client.app_.state.gateway.cfg.models) == ["big", "small"]
    assert [m["key"] for m in client.get("/api/models").json()["models"]] == ["big", "small"]
    data_dir = client.cfg.factory.data_dir
    events = client.app_.state.db.query("SELECT payload_json, summary FROM events")
    assert any(e["summary"] == "model set updated" for e in events)
    bodies += [e["payload_json"] or "" for e in events]
    bodies.append((data_dir / "models.local.yaml").read_text())
    assert all(KEY not in b for b in bodies)
    assert KEY in (data_dir / "secrets.env").read_text()


def test_put_without_roles_auto_assigns(client):
    client.put("/api/model-set", json=draft())
    expected = auto_ladders(client.app_.state.cfg.models).roles
    assert client.get("/api/model-set").json()["roles"]["developer"] == expected["developer"]
    assert set(client.get("/api/model-set").json()["roles"]) == set(ROLES)


def test_put_keeps_stored_key_when_omitted(client):
    client.put("/api/model-set", json=draft())
    d = draft()
    d["providers"][0].pop("api_key")
    assert client.put("/api/model-set", json=d).status_code == 200
    assert client.get("/api/model-set").json()["providers"][0]["key_hint"] == "…1234"


def bad_dup_keys():
    d = draft()
    d["models"].append(dict(d["models"][0]))
    return d


def bad_provider():
    d = draft()
    d["models"][0]["provider"] = "nope"
    return d


def bad_closed():
    d = draft()
    for m in d["models"]:
        m["open_weight"] = False
    return d


def bad_role_model():
    return draft(roles={"developer": ["ghost"]})


def bad_role_name():
    return draft(roles={"wizard": ["big"]})


def bad_new_provider_no_key():
    d = draft()
    d["providers"][0].pop("api_key")
    return d


def bad_key_chars():
    d = draft()
    d["providers"][0]["api_key"] = "sk-\nbad"
    return d


def bad_dup_provider():
    d = draft()
    d["providers"].append(dict(d["providers"][0]))
    return d


@pytest.mark.parametrize("make", [bad_dup_keys, bad_provider, bad_closed, bad_role_model,
                                  bad_role_name, bad_new_provider_no_key, bad_key_chars,
                                  bad_dup_provider])
def test_put_invalid_sets_422_and_nothing_written(client, make):
    before = list(client.app_.state.cfg.models.models)
    r = client.put("/api/model-set", json=make())
    assert r.status_code == 422 and r.json()["detail"]
    data_dir = client.cfg.factory.data_dir
    assert not (data_dir / "models.local.yaml").exists()
    assert not (data_dir / "secrets.env").exists()
    assert list(client.app_.state.cfg.models.models) == before


def test_discover_lists_ids_and_reports_failures(client, respx_mock):
    route = respx_mock.get(BASE + "/models")
    route.respond(200, json={"data": [{"id": "b"}, {"id": "a"}, {"id": "a"}]})
    r = client.post("/api/model-set/discover", json={"base_url": BASE + "/", "api_key": KEY})
    assert r.json() == {"models": ["a", "b"]}
    assert route.calls.last.request.headers["authorization"] == f"Bearer {KEY}"
    for resp in (httpx.Response(401, json={}), httpx.Response(200, text="<html>"),
                 httpx.Response(200, json={"nope": 1})):
        route.mock(return_value=resp)
        r = client.post("/api/model-set/discover", json={"base_url": BASE, "api_key": KEY})
        assert r.status_code == 502 and r.json()["detail"] and KEY not in r.text
    route.mock(side_effect=httpx.ConnectError("boom"))
    r = client.post("/api/model-set/discover", json={"base_url": BASE, "api_key": KEY})
    assert r.status_code == 502 and "llm.example.test" in r.json()["detail"]


def test_discover_uses_stored_provider_key(client, respx_mock):
    client.put("/api/model-set", json=draft())
    route = respx_mock.get(BASE + "/models").respond(200, json={"data": []})
    client.post("/api/model-set/discover", json={"base_url": BASE, "provider": "acme"})
    assert route.calls.last.request.headers["authorization"] == f"Bearer {KEY}"


def test_auto_assign_preview_does_not_save(client):
    d = draft()
    d["providers"][0].pop("api_key")
    r = client.post("/api/model-set/auto-assign", json=d)
    assert r.status_code == 200
    assert set(r.json()["roles"]) == set(ROLES) and r.json()["reasons"]
    assert client.get("/api/model-set").json()["source"] == "config"
    assert not (client.cfg.factory.data_dir / "models.local.yaml").exists()


def test_delete_reverts_live_and_after_restart(client, tmp_cfg):  # noqa: F811
    original = list(load_config(REPO_ROOT / "config").models.models)
    client.put("/api/model-set", json=draft())
    r = client.delete("/api/model-set")
    assert r.json()["source"] == "config"
    assert list(client.app_.state.cfg.models.models) == original
    assert KEY not in r.text
    assert create_app(tmp_cfg, recover=False).state.cfg.models.models.keys() == set(original)


def test_restart_keeps_portal_set(tmp_cfg):  # noqa: F811
    with TestClient(create_app(tmp_cfg, recover=False)) as c:
        assert c.put("/api/model-set", json=draft()).status_code == 200
    fresh = load_config(REPO_ROOT / "config")
    fresh.factory.data_dir, fresh.factory.runs_dir = tmp_cfg.factory.data_dir, tmp_cfg.factory.runs_dir
    with TestClient(create_app(fresh, recover=False)) as c:
        v = c.get("/api/model-set").json()
        assert v["source"] == "portal" and v["providers"][0]["key_set"] is True
