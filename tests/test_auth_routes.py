import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from autominds import app as app_mod
from autominds.app import create_app
from autominds.auth import AuthConfig, AuthConfigError
from autominds.config import load_config
from tests.conftest import REPO_ROOT
from tests.seed import seed
from tests.test_auth_core import SECRET, FakePotato

LOCAL = ("127.0.0.1", 5000)
GATEWAY_403 = {"detail": "the model gateway only accepts local callers while login is on"}


@pytest.fixture
def tmp_cfg(tmp_path):
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.data_dir = tmp_path / "data"
    cfg.factory.runs_dir = tmp_path / "runs"
    return cfg


def on(**kw):
    env = {"POTATO_AUTH": "1", "POTATO_CLIENT_ID": "cid", "POTATO_CLIENT_SECRET": SECRET, **kw}
    return AuthConfig.from_env(8100, env)


def make(tmp_cfg, potato=None, client=LOCAL, auth_cfg=None):
    potato = potato or FakePotato()
    app = create_app(tmp_cfg, recover=False, auth_cfg=auth_cfg or on(),
                     potato_transport=httpx.MockTransport(potato))
    return TestClient(app, client=client), potato, app


def login(c, nxt="/runs/x"):
    r = c.get("/auth/login", params={"next": nxt}, follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    return state, c.get("/auth/callback", params={"code": "c1", "state": state}, follow_redirects=False)


def test_off_by_default_me_and_no_auth_routes(tmp_cfg):
    app = create_app(tmp_cfg, recover=False, auth_cfg=AuthConfig.from_env(8100, {}))
    assert app.state.auth is None
    with TestClient(app, client=("10.0.0.5", 1)) as c:
        assert c.get("/api/auth/me").json() == {"enabled": False, "user": None}
        r = c.get("/auth/login", follow_redirects=False)
        assert r.status_code in (200, 404) and "location" not in r.headers
        assert c.get("/api/runs").status_code == 200
        assert c.get("/g/r/-/-/v1/models").status_code == 200


def test_on_without_credentials_refuses_to_start(tmp_cfg):
    with pytest.raises(AuthConfigError):
        create_app(tmp_cfg, recover=False, auth_cfg=AuthConfig.from_env(8100, {"POTATO_AUTH": "1"}))


def test_startup_makes_no_potato_calls(tmp_cfg):
    def boom(req):
        raise httpx.ConnectError("down")
    app = create_app(tmp_cfg, recover=False, auth_cfg=on(), potato_transport=httpx.MockTransport(boom))
    with TestClient(app, client=LOCAL) as c:
        assert c.get("/api/auth/me").json() == {"enabled": True, "user": None}
        r = c.get("/auth/login", follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"].startswith("https://potato.coditas.org/auth?")
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        r = c.get("/auth/callback", params={"code": "c", "state": state})
        assert r.status_code == 502 and "Couldn't reach Potato" in r.text


def test_login_redirect(tmp_cfg):
    c, _, app = make(tmp_cfg)
    r = c.get("/auth/login", params={"next": "//evil.com"}, follow_redirects=False)
    u = urlparse(r.headers["location"])
    q = parse_qs(u.query)
    assert r.status_code == 302 and f"{u.scheme}://{u.netloc}{u.path}" == "https://potato.coditas.org/auth"
    assert q["response_type"] == ["code"] and q["client_id"] == ["cid"]
    assert q["code_challenge_method"] == ["S256"] and q["code_challenge"] and q["scope"] == ["openid profile email"]
    assert q["redirect_uri"] == ["http://localhost:8100/auth/callback"]
    assert app.state.auth.pending.pop(q["state"][0])[1] == "/"


def test_callback_sets_cookie_and_redirects(tmp_cfg):
    c, potato, _ = make(tmp_cfg)
    _, r = login(c)
    assert r.status_code == 302 and r.headers["location"] == "/runs/x"
    sc = r.headers["set-cookie"]
    assert sc.startswith("autominds_session=") and "HttpOnly" in sc and "SameSite=lax" in sc
    assert "Path=/" in sc and "Max-Age=2592000" in sc and "Secure" not in sc
    for secret in ("acc1", "ref1", SECRET):
        assert secret not in r.text
    assert potato.count("/auth/token") == 1


def test_callback_state_is_single_use(tmp_cfg):
    c, _, _ = make(tmp_cfg)
    state, first = login(c)
    assert first.status_code == 302
    r = c.get("/auth/callback", params={"code": "c1", "state": state}, follow_redirects=False)
    assert r.status_code == 400 and "Sign-in expired" in r.text
    assert c.get("/auth/callback", follow_redirects=False).status_code == 400


def test_callback_disallowed_email(tmp_cfg):
    c, _, _ = make(tmp_cfg, auth_cfg=on(POTATO_ALLOWED_EMAILS="bob@coditas.com"))
    _, r = login(c)
    assert r.status_code == 403 and "ann@coditas.com" in r.text and "set-cookie" not in r.headers


def test_callback_potato_rejects(tmp_cfg):
    def reject(req):
        return httpx.Response(400, json={"error_description": "bad code"})
    app = create_app(tmp_cfg, recover=False, auth_cfg=on(), potato_transport=httpx.MockTransport(reject))
    c = TestClient(app, client=LOCAL)
    _, r = login(c)
    assert r.status_code == 502 and "bad code" in r.text


def test_api_requires_login(tmp_cfg):
    c, _, _ = make(tmp_cfg)
    r = c.get("/api/runs")
    assert r.status_code == 401 and r.json() == {"detail": "login required", "login": "/auth/login"}
    login(c)
    assert c.get("/api/runs").status_code == 200
    assert c.get("/api/auth/me").json() == {"enabled": True, "user": {
        "email": "ann@coditas.com", "name": "Ann", "picture": "http://p/x.png"}}


def test_stream_works_with_cookie(tmp_cfg):
    c, _, app = make(tmp_cfg)
    rid = seed(app.state.db, tmp_cfg.factory.runs_dir)
    url = f"/api/runs/{rid}/stream"
    assert c.get(url, params={"timeout_s": 1}).status_code == 401
    login(c)
    with c.stream("GET", url, params={"timeout_s": 1}) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        r.read()


def test_portal_redirects_to_login(tmp_cfg, tmp_path, monkeypatch):
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<html>portal</html>")
    (static / "assets" / "a.js").write_text("js")
    (static / "logo.txt").write_text("logo")
    monkeypatch.setattr(app_mod, "STATIC", static)
    c, _, _ = make(tmp_cfg)
    r = c.get("/runs/x?y=1", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/auth/login?next=%2Fruns%2Fx%3Fy%3D1"
    assert c.get("/assets/a.js").text == "js"
    assert c.get("/logo.txt").text == "logo"
    login(c)
    assert "portal" in c.get("/runs/x").text


def test_logout(tmp_cfg):
    c, potato, _ = make(tmp_cfg)
    login(c)
    old = c.cookies.get("autominds_session")
    r = c.post("/auth/logout")
    assert r.status_code == 204 and "Max-Age=0" in r.headers["set-cookie"]
    assert potato.count("/auth/logout") == 1
    c.cookies.set("autominds_session", old)  # replay the old cookie: the session must be gone
    assert c.get("/api/runs").status_code == 401
    assert "signed out" in c.get("/auth/signed-out").text


def test_gateway_loopback_only_when_on(tmp_cfg):
    remote, _, _ = make(tmp_cfg, client=("10.0.0.5", 1))
    r = remote.get("/g/r/-/-/v1/models")
    assert r.status_code == 403 and r.json() == GATEWAY_403
    local, _, _ = make(tmp_cfg)
    assert local.get("/g/r/-/-/v1/models").status_code != 403
    off = TestClient(create_app(tmp_cfg, recover=False, auth_cfg=AuthConfig.from_env(8100, {})),
                     client=("10.0.0.5", 1))
    assert off.get("/g/r/-/-/v1/models").status_code != 403
