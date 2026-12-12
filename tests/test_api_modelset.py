import json
import os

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
    monkeypatch.setenv("AUTOMINDS_KEY_ACME", "")  # registers teardown
    monkeypatch.delenv("AUTOMINDS_KEY_ACME")
    monkeypatch.setenv("AUTOMINDS_KEY_ACME", "")
    monkeypatch.delenv("AUTOMINDS_KEY_ACME")
    yield
    for k in [k for k in os.environ if k.startswith("AUTOMINDS_KEY_")]:
        os.environ.pop(k)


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
    route.respond(200, json={"data": [
        {"id": "b", "context_length": 131072,
         "pricing": {"prompt": "0.0000003", "completion": "0.000001"}},
        {"id": "a"}, {"id": "a"}]})
    r = client.post("/api/model-set/discover", json={"base_url": BASE + "/", "api_key": KEY})
    assert r.json()["models"] == ["a", "b"]
    assert r.json()["details"] == {
        "a": {"context": None, "price_in_per_m": None, "price_out_per_m": None},
        "b": {"context": 131072, "price_in_per_m": 0.3, "price_out_per_m": 1.0}}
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


def test_discover_never_sends_stored_key_to_other_host(client, respx_mock):
    client.put("/api/model-set", json=draft())
    evil = respx_mock.get("https://evil.example/models").respond(200, json={"data": []})
    r = client.post("/api/model-set/discover",
                    json={"base_url": "https://evil.example", "provider": "acme"})
    assert r.status_code == 422 and "API key" in r.json()["detail"]
    assert not evil.called
    ok = respx_mock.get(BASE + "/models").respond(200, json={"data": []})
    r = client.post("/api/model-set/discover",
                    json={"base_url": "HTTPS://LLM.Example.test/v1/", "provider": "acme"})
    assert r.status_code == 200 and ok.called


def test_discover_robustness(client, respx_mock):
    route = respx_mock.get(BASE + "/models")
    route.mock(side_effect=httpx.ReadTimeout("slow"))
    r = client.post("/api/model-set/discover", json={"base_url": BASE, "api_key": KEY})
    assert r.status_code == 502 and "too long" in r.json()["detail"]
    route.mock(return_value=httpx.Response(302, headers={"location": "https://evil.example/"}))
    r = client.post("/api/model-set/discover", json={"base_url": BASE, "api_key": KEY})
    assert r.status_code == 502 and r.json()["detail"] == "provider redirected"
    for url in ("http://[bad", "ftp://x.test/v1", "not a url"):
        r = client.post("/api/model-set/discover", json={"base_url": url, "api_key": KEY})
        assert r.status_code in (422, 502) and KEY not in r.text


def test_put_fills_partial_and_empty_ladders(client):
    for roles in ({"developer": ["big"]}, {"developer": []}):
        r = client.put("/api/model-set", json=draft(roles=roles))
        assert r.status_code == 200, r.text
        got = r.json()["roles"]
        assert set(got) == set(ROLES) and all(0 < len(v) <= 3 for v in got.values())
    assert client.put("/api/model-set", json=draft(roles={"developer": ["big"]})
                      ).json()["roles"]["developer"] == ["big"]


@pytest.mark.parametrize("a,b", [("Acme", "acme"), ("a-b", "a_b")])
def test_put_rejects_env_name_collisions(client, a, b):
    d = draft(providers=[{"name": a, "base_url": BASE, "api_key": KEY},
                         {"name": b, "base_url": BASE, "api_key": KEY}],
              models=[{"key": "m", "provider": a, "model_id": "qwen3-8b"}])
    r = client.put("/api/model-set", json=d)
    assert r.status_code == 422 and "collide" in r.json()["detail"]


def test_put_failure_restores_secrets(client, monkeypatch):
    client.put("/api/model-set", json=draft())
    real = os.replace

    def boom(src, dst, *a, **k):
        if str(dst).endswith("models.local.yaml"):
            raise OSError("/secret/path disk full")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", boom)
    d = draft()
    d["providers"][0]["api_key"] = "sk-NEWKEY-9999"
    before = list(client.app_.state.cfg.models.models)
    r = client.put("/api/model-set", json=d)
    assert r.status_code == 500 and r.json()["detail"] == "could not save the model set"
    assert "secret/path" not in r.text and "NEWKEY" not in r.text
    assert os.environ["AUTOMINDS_KEY_ACME"] == KEY
    assert "NEWKEY" not in (client.cfg.factory.data_dir / "secrets.env").read_text()
    assert list(client.app_.state.cfg.models.models) == before


def test_delete_with_unreadable_config_changes_nothing(client, monkeypatch, tmp_path):
    client.put("/api/model-set", json=draft())
    monkeypatch.setenv("AUTOMINDS_CONFIG", str(tmp_path / "missing"))
    r = client.delete("/api/model-set")
    assert r.status_code == 500
    assert (client.cfg.factory.data_dir / "models.local.yaml").exists()
    assert list(client.app_.state.cfg.models.models) == ["big", "small"]


def test_put_keeps_context_and_json_mode_of_existing_keys(client):
    client.put("/api/model-set", json=draft())
    live = client.app_.state.cfg.models.models
    live["big"].context, live["big"].json_mode = 128000, False
    assert client.get("/api/model-set").json()["models"][0]["context"] == 128000
    d = draft()
    d["models"].append({"key": "new", "provider": "acme", "model_id": "glm-4"})
    assert client.put("/api/model-set", json=d).status_code == 200
    saved = {m.key: m for m in client.app_.state.cfg.models.models.values()}
    assert (saved["big"].context, saved["big"].json_mode) == (128000, False)
    assert (saved["new"].context, saved["new"].json_mode) == (32768, True)
    overlay = (client.cfg.factory.data_dir / "models.local.yaml").read_text()
    assert "128000" in overlay


# ---- final-review fixes: F2 key reuse, F5 source, F6 reasons, F8 validation, F13 lock

def test_put_without_key_at_changed_url_is_422(client):
    client.put("/api/model-set", json=draft())
    d = draft()
    d["providers"][0].pop("api_key")
    d["providers"][0]["base_url"] = "https://evil.example/v1"
    r = client.put("/api/model-set", json=d)
    assert r.status_code == 422 and "base URL changed" in r.json()["detail"]
    assert KEY not in r.text
    assert client.get("/api/model-set").json()["providers"][0]["base_url"] == BASE


def test_put_without_key_at_same_url_keeps_key(client):
    client.put("/api/model-set", json=draft())
    d = draft()
    d["providers"][0].pop("api_key")
    d["providers"][0]["base_url"] = "HTTPS://LLM.Example.test/v1/"
    assert client.put("/api/model-set", json=d).status_code == 200
    assert KEY in (client.cfg.factory.data_dir / "secrets.env").read_text()


def test_put_without_key_after_delete_is_422(client):
    client.put("/api/model-set", json=draft())
    client.delete("/api/model-set")
    d = draft()
    d["providers"][0].pop("api_key")
    r = client.put("/api/model-set", json=d)
    assert r.status_code == 422 and "enter the API key for provider acme" in r.json()["detail"]


def test_source_is_config_when_the_overlay_failed_to_load(tmp_cfg):  # noqa: F811
    tmp_cfg.factory.data_dir.mkdir(parents=True)
    (tmp_cfg.factory.data_dir / "models.local.yaml").write_text("models: [broken")
    with TestClient(create_app(tmp_cfg, recover=False)) as c:
        assert c.get("/api/model-set").json()["source"] == "config"
        assert c.put("/api/model-set", json=draft()).json()["source"] == "portal"
        assert c.delete("/api/model-set").json()["source"] == "config"


def test_reasons_say_set_by_hand_when_ladder_differs_from_auto(client):
    r = client.put("/api/model-set", json=draft(roles={"developer": ["small"]}))
    view = r.json()
    auto = auto_ladders(client.app_.state.cfg.models).roles
    assert view["roles"]["developer"] == ["small"] != auto["developer"]
    assert view["reasons"]["developer"] == "set by hand"
    other = next(role for role in ROLES if view["roles"][role] == auto[role])
    assert view["reasons"][other] not in ("set by hand", "from config/models.yaml")


def test_reasons_for_config_source_do_not_claim_auto(client):
    view = client.get("/api/model-set").json()
    auto = auto_ladders(client.app_.state.cfg.models).roles
    for role, ladder in view["roles"].items():
        if ladder != auto[role]:
            assert view["reasons"][role] == "from config/models.yaml"


def _mut(fn):
    d = draft()
    fn(d)
    return d


@pytest.mark.parametrize("make,msg", [
    (lambda: _mut(lambda d: d["models"][0].update(key="has space")), "model key"),
    (lambda: _mut(lambda d: d["models"][0].update(key="a/b")), "model key"),
    (lambda: _mut(lambda d: d["models"][0].update(key="auto")), "model key"),
    (lambda: _mut(lambda d: d["models"][0].update(model_id="  ")), "model id"),
    (lambda: _mut(lambda d: d["providers"][0].update(base_url="ftp://x.test/v1")), "http"),
    (lambda: _mut(lambda d: d["providers"][0].update(base_url="https://")), "http"),
    (lambda: _mut(lambda d: d["providers"][0].update(base_url="no scheme")), "http"),
])
def test_put_validates_keys_ids_and_urls(client, make, msg):
    r = client.put("/api/model-set", json=make())
    assert r.status_code == 422 and msg in r.json()["detail"]
    assert not (client.cfg.factory.data_dir / "models.local.yaml").exists()


def test_put_strips_api_key_whitespace_and_rejects_blank(client):
    d = draft()
    d["providers"][0]["api_key"] = f"  {KEY}\n"
    assert client.put("/api/model-set", json=d).status_code == 200
    assert f"={KEY}\n" in (client.cfg.factory.data_dir / "secrets.env").read_text()
    assert os.environ["AUTOMINDS_KEY_ACME"] == KEY
    d["providers"][0]["api_key"] = "   "  # blank is no key: the stored one is reused
    assert client.put("/api/model-set", json=d).status_code == 200
    assert os.environ["AUTOMINDS_KEY_ACME"] == KEY


def test_put_and_delete_run_under_the_model_set_lock(client, monkeypatch):
    from autominds.api import routes
    from autominds.config import ModelsConfig
    held = []
    real = ModelsConfig.replace_with

    def spy(self, other):
        held.append(routes._MODEL_SET_LOCK.locked())
        return real(self, other)

    monkeypatch.setattr(ModelsConfig, "replace_with", spy)
    client.put("/api/model-set", json=draft())
    client.delete("/api/model-set")
    assert held == [True, True]


def test_model_test_sends_json_mode_request_only_when_json_mode_is_on(client, respx_mock):
    route = respx_mock.post(BASE + "/chat/completions").respond(
        200, json={"choices": [{"message": {"content": '{"ok": true}'}}],
                   "usage": {"total_tokens": 7}})
    d = draft()
    d["models"][1]["json_mode"] = False
    assert client.put("/api/model-set", json=d).status_code == 200
    infos = {m["key"]: m for m in client.get("/api/model-set").json()["models"]}
    assert infos["big"]["json_mode"] is True and infos["small"]["json_mode"] is False
    assert infos["big"]["context"] == 32768
    assert client.post("/api/models/big/test").json()["ok"] is True
    sent = json.loads(route.calls.last.request.content)
    assert sent["response_format"] == {"type": "json_object"}
    assert "JSON" in sent["messages"][0]["content"]
    assert client.post("/api/models/small/test").json()["ok"] is True
    sent = json.loads(route.calls.last.request.content)
    assert "response_format" not in sent
    assert sent["messages"][0]["content"] == "Reply with: ok"


def test_model_test_reports_a_server_that_rejects_json_mode(client, respx_mock):
    respx_mock.post(BASE + "/chat/completions").respond(400, json={"error": "response_format unsupported"})
    client.put("/api/model-set", json=draft())
    r = client.post("/api/models/big/test").json()
    assert r["ok"] is False and KEY not in json.dumps(r)


def test_suggestion_and_apply_make_the_ladders_live_and_saved(client):
    import yaml
    client.put("/api/model-set", json=draft(roles={r: ["small"] for r in ROLES}))
    db = client.app_.state.db
    for k, score in (("big", 1.0), ("small", 0.2)):
        for c in ("bugfix", "tool_call", "json_plan", "review_catch", "summarize", "long_json"):
            db.insert("probe_results", run_id="probe-7", model_key=k, check_name=c, score=score,
                      latency_ms=10, ts="t", context=131072)
    s = client.get("/api/model-set/suggestion").json()
    assert s["run_id"] == "probe-7" and s["selection"] == "manual" and s["differs"] is True
    assert s["roles"]["developer"][0] == "big" and s["current"]["developer"] == ["small"]
    assert s["reasons"]["developer"].startswith("big scores best for developer")
    r = client.post("/api/model-set/apply-suggestion", json={"selection": "auto"})
    assert r.status_code == 200, r.text
    assert r.json()["roles"]["developer"] == s["roles"]["developer"]
    live = client.app_.state.cfg.models
    assert live.selection == "auto" and live.ladder("developer")[0] == "big"
    saved = yaml.safe_load((client.cfg.factory.data_dir / "models.local.yaml").read_text())
    assert saved["selection"] == "auto" and saved["roles"]["developer"][0] == "big"
    assert saved["models"]["big"]["context"] == 131072  # the real window is kept
    assert client.get("/api/model-set/suggestion").json()["differs"] is False
    assert any(e["summary"].startswith("suggested role ladders applied")
               for e in db.query("SELECT summary FROM events"))


def test_suggestion_without_probe_uses_the_names(client):
    client.put("/api/model-set", json=draft())
    s = client.get("/api/model-set/suggestion").json()
    assert s["run_id"] is None and s["source"] == "heuristic"
    assert client.post("/api/model-set/apply-suggestion").status_code == 200
    assert client.app_.state.cfg.models.selection == "manual"
