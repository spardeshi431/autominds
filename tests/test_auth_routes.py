import logging
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from autominds import app as app_mod
from autominds.app import create_app
from autominds import cli
from autominds.auth import AuthConfig, AuthConfigError
from autominds.config import load_config
from tests.conftest import REPO_ROOT
from tests.seed import seed
from tests.test_auth_core import SECRET, FakePotato

LOCAL = ("127.0.0.1", 5000)
GATEWAY_403 = {"detail": "the model gateway only accepts local callers while login is on"}


def tc(app, client=LOCAL, base_url="http://localhost:8100"):
    # the default redirect URI is http://localhost:8100/auth/callback, so sign-in starts there
    return TestClient(app, base_url=base_url, client=client)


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
    return tc(app, client=client), potato, app


def login(c, nxt="/runs/x"):
    r = c.get("/auth/login", params={"next": nxt}, follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    return state, c.get("/auth/callback", params={"code": "c1", "state": state}, follow_redirects=False)


def test_off_by_default_me_and_no_auth_routes(tmp_cfg):
    app = create_app(tmp_cfg, recover=False, auth_cfg=AuthConfig.from_env(8100, {}))
    assert app.state.auth is None
    with tc(app, client=("10.0.0.5", 1)) as c:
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
    with tc(app, client=LOCAL) as c:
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
    assert r.status_code == 403 and "ann@coditas.com" in r.text
    assert not any(h.startswith("autominds_session=") for h in r.headers.get_list("set-cookie"))


def test_callback_potato_rejects(tmp_cfg):
    def reject(req):
        return httpx.Response(400, json={"error_description": "bad code"})
    app = create_app(tmp_cfg, recover=False, auth_cfg=on(), potato_transport=httpx.MockTransport(reject))
    c = tc(app, client=LOCAL)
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
    off = tc(create_app(tmp_cfg, recover=False, auth_cfg=AuthConfig.from_env(8100, {})),
                     client=("10.0.0.5", 1))
    assert off.get("/g/r/-/-/v1/models").status_code != 403


def _state(c, **kw):
    r = c.get("/auth/login", follow_redirects=False)
    return parse_qs(urlparse(r.headers["location"]).query)["state"][0], r


def test_login_sets_browser_binding_cookie(tmp_cfg):
    c, _, _ = make(tmp_cfg)
    state, r = _state(c)
    sc = r.headers["set-cookie"]
    assert sc.startswith(f"autominds_login={state}") and "HttpOnly" in sc and "SameSite=lax" in sc
    assert "Path=/auth" in sc and "Max-Age=600" in sc and "Secure" not in sc


def test_callback_requires_matching_login_cookie(tmp_cfg):
    c, _, _ = make(tmp_cfg)
    state, _ = _state(c)
    c.cookies.clear()
    r = c.get("/auth/callback", params={"code": "c", "state": state}, follow_redirects=False)
    assert r.status_code == 400 and "Sign-in expired" in r.text
    c.cookies.set("autominds_login", "other-state", path="/auth")
    r = c.get("/auth/callback", params={"code": "c", "state": state}, follow_redirects=False)
    assert r.status_code == 400
    c.cookies.clear()
    c.cookies.set("autominds_login", state, path="/auth")  # the pending login was not consumed
    r = c.get("/auth/callback", params={"code": "c", "state": state}, follow_redirects=False)
    assert r.status_code == 302 and "autominds_session=" in r.headers["set-cookie"]
    assert "autominds_login=" in r.headers["set-cookie"] or any(
        "autominds_login" in h and "Max-Age=0" in h for h in r.headers.get_list("set-cookie"))


def test_callback_clears_login_cookie_on_every_outcome(tmp_cfg):
    c, _, _ = make(tmp_cfg, auth_cfg=on(POTATO_ALLOWED_EMAILS="bob@coditas.com"))
    _, r = login(c)
    assert r.status_code == 403
    cleared = [h for h in r.headers.get_list("set-cookie") if h.startswith("autominds_login=")]
    assert cleared and "Max-Age=0" in cleared[0] and "Path=/auth" in cleared[0]


def test_malformed_potato_answers_are_502_or_ok(tmp_cfg):
    def handler(email, expires):
        def h(req):
            if req.url.path == "/auth/token":
                return httpx.Response(200, json={"access_token": "acc1", "refresh_token": "ref1",
                                                 "expires_in": expires})
            return httpx.Response(200, json={"email": email, "name": "Ann"})
        return h
    app = create_app(tmp_cfg, recover=False, auth_cfg=on(),
                     potato_transport=httpx.MockTransport(handler(123, 3600)))
    _, r = login(tc(app, client=LOCAL))
    assert r.status_code == 502
    app = create_app(tmp_cfg, recover=False, auth_cfg=on(),
                     potato_transport=httpx.MockTransport(handler("ann@coditas.com", "soon")))
    _, r = login(tc(app, client=LOCAL))
    assert r.status_code == 302 and "autominds_session=" in r.headers["set-cookie"]


def test_no_secrets_in_any_callback_body_or_log(tmp_cfg, caplog):
    caplog.set_level(logging.DEBUG)
    def reject(req):
        return httpx.Response(400, json={"error_description": "bad code"})
    bodies, cookies = [], []
    c, _, _ = make(tmp_cfg)
    state, r = login(c)
    bodies.append(r.text)
    cookies.append(c.cookies.get("autominds_session"))
    bodies.append(c.get("/auth/callback", params={"code": "c1", "state": state}).text)  # 400
    c2, _, _ = make(tmp_cfg, auth_cfg=on(POTATO_ALLOWED_EMAILS="bob@coditas.com"))
    bodies.append(login(c2)[1].text)  # 403
    c3 = tc(create_app(tmp_cfg, recover=False, auth_cfg=on(),
                               potato_transport=httpx.MockTransport(reject)), client=LOCAL)
    bodies.append(login(c3)[1].text)  # 502
    assert cookies[0] and all(bodies[1:])  # the 302 body is empty; the three error pages are not
    for secret in ("acc1", "ref1", SECRET, cookies[0]):
        assert all(secret not in b for b in bodies)
        assert secret not in caplog.text


def test_secure_cookies_when_redirect_is_https(tmp_cfg):
    c, _, _ = make(tmp_cfg, auth_cfg=on(POTATO_REDIRECT_URI="https://am.example/auth/callback"))
    c.base_url = "https://am.example"  # Secure cookies are only sent over https
    state, r = _state(c)
    assert "Secure" in r.headers["set-cookie"]
    r = c.get("/auth/callback", params={"code": "c", "state": state}, follow_redirects=False)
    assert all("Secure" in h for h in r.headers.get_list("set-cookie")) and r.status_code == 302


def test_callback_error_text_is_escaped(tmp_cfg):
    c, _, _ = make(tmp_cfg)
    state, _ = _state(c)
    r = c.get("/auth/callback", params={"error": "<script>x</script>", "state": state})
    assert r.status_code == 502 and "&lt;script&gt;" in r.text and "<script>" not in r.text


def test_logout_cookie_path(tmp_cfg):
    c, _, _ = make(tmp_cfg)
    login(c)
    sc = c.post("/auth/logout").headers["set-cookie"]
    assert "Max-Age=0" in sc and "Path=/" in sc


def test_serve_exits_3_on_auth_config_error(tmp_cfg, monkeypatch):
    from typer.testing import CliRunner
    monkeypatch.setenv("POTATO_AUTH", "true")
    monkeypatch.setattr(cli, "_load", lambda port=None: tmp_cfg)
    monkeypatch.setattr(cli, "_lock_or_exit", lambda cfg: None)
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **k: pytest.fail("server started"))
    res = CliRunner().invoke(cli.app, ["serve"])
    assert res.exit_code == 3 and "POTATO_CLIENT_ID and POTATO_CLIENT_SECRET" in res.output


def test_login_on_other_host_hops_to_redirect_origin(tmp_cfg):
    c, _, app = make(tmp_cfg)
    c = tc(app, base_url="http://127.0.0.1:8100")
    r = c.get("/auth/login", params={"next": "/runs/x"}, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "http://localhost:8100/auth/login?next=%2Fruns%2Fx"
    assert "set-cookie" not in r.headers and app.state.auth.pending._items == {}


def test_login_on_matching_origin_goes_to_potato(tmp_cfg):
    c, _, app = make(tmp_cfg)
    r = c.get("/auth/login", follow_redirects=False)
    assert r.headers["location"].startswith("https://potato.coditas.org/auth?")
    assert "autominds_login=" in r.headers["set-cookie"] and len(app.state.auth.pending._items) == 1


def test_round_trip_started_on_127_succeeds(tmp_cfg):
    c, _, app = make(tmp_cfg)
    c = tc(app, base_url="http://127.0.0.1:8100")
    hop = c.get("/auth/login", params={"next": "/runs/x"}, follow_redirects=False).headers["location"]
    c = tc(app)  # the browser follows the hop to the redirect origin
    path = hop.removeprefix("http://localhost:8100")
    r = c.get(path, follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = c.get("/auth/callback", params={"code": "c1", "state": state}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/runs/x"


@pytest.mark.parametrize("header", ["X-Forwarded-For", "X-Real-IP", "Forwarded", "X-Forwarded-Host",
                                    "X-Forwarded-Proto"])
def test_gateway_refuses_proxied_loopback(tmp_cfg, header):
    c, _, _ = make(tmp_cfg)
    r = c.get("/g/r/-/-/v1/models", headers={header: "1.2.3.4"})
    assert r.status_code == 403 and r.json() == GATEWAY_403
    assert c.get("/g/r/-/-/v1/models").status_code != 403


def test_gateway_accepts_ipv6_loopback(tmp_cfg):
    c, _, app = make(tmp_cfg)
    assert tc(app, client=("::1", 5000)).get("/g/r/-/-/v1/models").status_code != 403


def test_off_route_table_is_unchanged_plus_me(tmp_cfg):
    def walk(routes, prefix=""):
        for r in routes:
            if hasattr(r, "original_router"):  # an included router
                yield from walk(r.original_router.routes, prefix + r.include_context.prefix)
            else:
                yield (prefix + r.path, tuple(sorted(getattr(r, "methods", None) or ())))

    def table(app):
        return set(walk(app.routes))
    off = create_app(tmp_cfg, recover=False, auth_cfg=AuthConfig.from_env(8100, {}))
    assert not any(path.startswith("/auth/") for path, _ in table(off))
    assert ("/api/auth/me", ("GET",)) in table(off)
    on_app = create_app(tmp_cfg, recover=False, auth_cfg=on(),
                        potato_transport=httpx.MockTransport(FakePotato()))
    assert table(off) <= table(on_app)
    assert {p for p, _ in table(on_app) - table(off)} >= {"/auth/login", "/auth/callback"}


def test_disallowed_email_revokes_potato_tokens(tmp_cfg):
    c, potato, _ = make(tmp_cfg, auth_cfg=on(POTATO_ALLOWED_EMAILS="x@coditas.com"))
    _, r = login(c)
    assert r.status_code == 403
    logout = [x for x in potato.calls if x[1] == "/auth/logout"]
    assert len(logout) == 1 and logout[0][3] == {"refresh_token": "ref1"}
    assert logout[0][2]["authorization"] == "Bearer acc1"


def test_run_exits_3_on_auth_config_error(tmp_cfg, monkeypatch):
    from typer.testing import CliRunner
    prob = tmp_cfg.factory.data_dir.parent / "problem.md"
    prob.write_text("build a thing")
    monkeypatch.setenv("POTATO_AUTH", "true")
    monkeypatch.setattr(cli, "_load", lambda port=None: tmp_cfg)
    monkeypatch.setattr(cli, "_lock_or_exit", lambda cfg: None)
    res = CliRunner().invoke(cli.app, ["run", "--empty", "--problem", str(prob)])
    assert res.exit_code == 3 and "POTATO_CLIENT_ID and POTATO_CLIENT_SECRET" in res.output
    assert isinstance(res.exception, SystemExit)  # a clean exit, not a traceback
