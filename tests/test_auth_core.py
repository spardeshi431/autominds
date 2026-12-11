import base64
import hashlib
import json
import threading
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from autominds.auth import (CHECK_EVERY_S, AuthConfig, AuthConfigError, PendingLogins, PotatoClient,
                            PotatoRejected, PotatoUnreachable, SessionStore, build_auth,
                            network_warning, pkce_pair, safe_next)

SECRET = "secret-xyz"


def cfg(**kw):
    env = {"POTATO_AUTH": "1", "POTATO_CLIENT_ID": "cid", "POTATO_CLIENT_SECRET": SECRET}
    env.update(kw)
    return AuthConfig.from_env(8100, env)


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class FakePotato:
    """httpx.MockTransport handler recording calls; behaviour is set per test."""

    def __init__(self):
        self.calls = []
        self.userinfo_status = {}  # access token -> status (default 200)
        self.userinfo_error = None
        self.refresh_status = 200
        self.refresh_count = 0
        self.profile = {"sub": "s1", "name": "Ann", "email": "ann@coditas.com",
                        "picture": "http://p/x.png", "email_verified": True}
        self.lock = threading.Lock()

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        self.calls.append((req.method, req.url.path, dict(req.headers), body))
        if req.url.path == "/auth/userinfo":
            if self.userinfo_error:
                raise self.userinfo_error
            tok = req.headers["authorization"].removeprefix("Bearer ")
            st = self.userinfo_status.get(tok, 200)
            return httpx.Response(st, json=self.profile if st == 200 else {"error": "bad"})
        if req.url.path == "/auth/token" and body["grant_type"] == "refresh_token":
            with self.lock:
                self.refresh_count += 1
            time.sleep(0.05)
            if self.refresh_status != 200:
                return httpx.Response(self.refresh_status, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "acc2", "refresh_token": "ref2",
                                             "expires_in": 3600})
        if req.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "acc1", "refresh_token": "ref1",
                                             "expires_in": 3600})
        if req.url.path == "/auth/logout":
            return httpx.Response(200, json={})
        return httpx.Response(404)

    def count(self, path):
        return sum(1 for c in self.calls if c[1] == path)


@pytest.fixture
def potato():
    return FakePotato()


@pytest.fixture
def clock():
    return Clock()


def make_store(db, potato, clock, **kw):
    c = cfg(**kw)
    client = PotatoClient(c, transport=httpx.MockTransport(potato))
    return SessionStore(db, client, c, clock=clock), client


TOKENS = {"access_token": "acc1", "refresh_token": "ref1", "expires_in": 3600}


def test_from_env_off_by_default():
    assert AuthConfig.from_env(8100, {}).enabled is False
    for v in ("1", "TRUE", "yes", "On"):
        assert AuthConfig.from_env(8100, {"POTATO_AUTH": v}).enabled is True
    for v in ("0", "false", ""):
        assert AuthConfig.from_env(8100, {"POTATO_AUTH": v}).enabled is False


def test_defaults_and_overrides():
    c = AuthConfig.from_env(8100, {})
    assert c.base_url == "https://potato.coditas.org"
    assert c.redirect_uri == "http://localhost:8100/auth/callback"
    c = AuthConfig.from_env(8100, {"POTATO_BASE_URL": "https://p.example/",
                                   "POTATO_ALLOWED_EMAILS": " A@coditas.com ,b@coditas.com"})
    assert c.base_url == "https://p.example"
    assert c.allowed_emails == frozenset({"a@coditas.com", "b@coditas.com"})
    assert c.allows("A@Coditas.com") and not c.allows("c@coditas.com")
    assert AuthConfig.from_env(8100, {}).allows("anyone@coditas.com")
    assert not c.secure_cookie
    assert AuthConfig.from_env(8100, {"POTATO_REDIRECT_URI": "https://x/cb"}).secure_cookie


def test_check_requires_credentials():
    with pytest.raises(AuthConfigError) as e:
        AuthConfig.from_env(8100, {"POTATO_AUTH": "1", "POTATO_CLIENT_ID": "x"}).check()
    assert str(e.value) == "POTATO_AUTH is on but POTATO_CLIENT_ID and POTATO_CLIENT_SECRET must both be set"
    AuthConfig.from_env(8100, {}).check()
    cfg().check()


def test_pkce_pair():
    verifier, challenge = pkce_pair()
    assert challenge == base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert 43 <= len(verifier) <= 128


def test_safe_next():
    assert safe_next("/runs/x?a=1") == "/runs/x?a=1"
    for bad in (None, "", "//evil.com", "https://evil.com", "/\\evil.com", "runs",
                "/\t/evil.com", "/\n/evil.com", "/\r/evil.com", "/a\\b", "/a\x7f"):
        assert safe_next(bad) == "/"


def test_authorize_url():
    url = PotatoClient(cfg()).authorize_url("st", "chal")
    u = urlparse(url)
    assert f"{u.scheme}://{u.netloc}{u.path}" == "https://potato.coditas.org/auth"
    q = {k: v[0] for k, v in parse_qs(u.query).items()}
    assert q == {"response_type": "code", "client_id": "cid",
                 "redirect_uri": "http://localhost:8100/auth/callback",
                 "scope": "openid profile email", "code_challenge": "chal",
                 "code_challenge_method": "S256", "state": "st"}


def test_exchange_code_sends_json_body(potato):
    client = PotatoClient(cfg(), transport=httpx.MockTransport(potato))
    assert client.exchange_code("the-code", "ver")["access_token"] == "acc1"
    method, path, _, body = potato.calls[0]
    assert (method, path) == ("POST", "/auth/token")
    assert body == {"grant_type": "authorization_code", "code": "the-code",
                    "redirect_uri": "http://localhost:8100/auth/callback", "client_id": "cid",
                    "client_secret": SECRET, "code_verifier": "ver"}


def test_errors_are_classified():
    def client(handler):
        return PotatoClient(cfg(), transport=httpx.MockTransport(handler))

    with pytest.raises(PotatoRejected) as e:
        client(lambda r: httpx.Response(400, json={"error": "invalid_grant"})).exchange_code("c", "v")
    assert e.value.status == 400 and SECRET not in str(e.value)
    with pytest.raises(PotatoUnreachable) as e:
        client(lambda r: httpx.Response(503)).refresh("r")
    assert SECRET not in str(e.value)

    def boom(r):
        raise httpx.ConnectError("down", request=r)

    with pytest.raises(PotatoUnreachable) as e:
        client(boom).userinfo("a")
    assert SECRET not in str(e.value)


def test_pending_logins_single_use_and_ttl(clock):
    p = PendingLogins(clock=clock)
    p.put("s", "v", "/n")
    assert p.pop("s") == ("v", "/n")
    assert p.pop("s") is None
    p.put("s", "v", "/n")
    clock.t += 601
    assert p.pop("s") is None


def test_pending_logins_are_capped(clock):
    p = PendingLogins(clock=clock)
    for i in range(1001):
        p.put(f"s{i}", "v", "/")
    assert len(p._items) == 1000 and p.pop("s0") is None and p.pop("s1") == ("v", "/")


def test_session_round_trip(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    rows = db.query("SELECT * FROM auth_sessions")
    assert len(rows) == 1 and rows[0]["id"] == hashlib.sha256(cookie.encode()).hexdigest()
    assert cookie not in [str(v) for v in rows[0].values()]
    u = store.user(cookie)
    assert u.email == "ann@coditas.com" and u.name == "Ann" and u.sub == "s1"
    assert store.user(None) is None and store.user("nope") is None


def test_recheck_only_every_600s(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    clock.t += CHECK_EVERY_S - 1
    store.user(cookie)
    assert potato.count("/auth/userinfo") == 0
    clock.t += 1
    store.user(cookie)
    assert potato.count("/auth/userinfo") == 1


def test_revoked_token_refreshes_and_rotates(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    potato.userinfo_status["acc1"] = 401
    clock.t += 700
    assert store.user(cookie).email == "ann@coditas.com"
    row = db.one("SELECT * FROM auth_sessions")
    assert row["refresh_token"] == "ref2" and row["access_token"] == "acc2"
    assert potato.refresh_count == 1


def test_failed_refresh_ends_session(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    potato.userinfo_status["acc1"] = 401
    potato.refresh_status = 400
    clock.t += 700
    assert store.user(cookie) is None
    assert db.query("SELECT * FROM auth_sessions") == []


def test_outage_keeps_session(db, potato, clock, caplog):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    potato.userinfo_error = httpx.ConnectError("down")
    clock.t += 700
    with caplog.at_level("WARNING"):
        assert store.user(cookie).email == "ann@coditas.com"
    assert len(db.query("SELECT * FROM auth_sessions")) == 1
    assert "ann@coditas.com" in caplog.text and "acc1" not in caplog.text


def test_allow_list_applies_to_existing_sessions(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    strict, _ = make_store(db, potato, clock, POTATO_ALLOWED_EMAILS="bob@coditas.com")
    assert strict.user(cookie) is None
    assert db.query("SELECT * FROM auth_sessions") == []


def test_concurrent_refresh_is_serialised(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    potato.userinfo_status["acc1"] = 401
    clock.t += 700
    out = []
    threads = [threading.Thread(target=lambda: out.append(store.user(cookie))) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert potato.refresh_count == 1
    assert len(out) == 2 and all(u is not None for u in out)
    assert len(db.query("SELECT * FROM auth_sessions")) == 1


def test_end_logs_out_and_deletes(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    store.end(cookie)
    _, path, headers, body = [c for c in potato.calls if c[1] == "/auth/logout"][0]
    assert headers["authorization"] == "Bearer acc1" and body == {"refresh_token": "ref1"}
    assert db.query("SELECT * FROM auth_sessions") == []
    store.end(None)

    def boom(r):
        raise httpx.ConnectError("down", request=r)

    c = cfg()
    store2 = SessionStore(db, PotatoClient(c, transport=httpx.MockTransport(boom)), c, clock=clock)
    cookie = store2.create(TOKENS, potato.profile)
    store2.end(cookie)
    assert db.query("SELECT * FROM auth_sessions") == []


def test_network_warning():
    assert network_warning("0.0.0.0", False) == "the portal and API are open to the network without login"
    assert network_warning("127.0.0.1", False) is None
    assert network_warning("0.0.0.0", True) is None


def test_build_auth_wires_parts(db):
    a = build_auth(cfg(), db)
    assert a.sessions and a.client and a.pending


def _due_session(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    potato.userinfo_status["acc1"] = 401
    clock.t += 700
    return store, cookie


@pytest.mark.parametrize("status", [429, 408, 418, 500])
def test_userinfo_non_401_keeps_session_without_refresh(db, potato, clock, status):
    store, cookie = _due_session(db, potato, clock)
    potato.userinfo_status["acc1"] = status
    assert store.user(cookie) is not None
    assert potato.refresh_count == 0
    assert len(db.query("SELECT * FROM auth_sessions")) == 1


def test_userinfo_403_ends_session(db, potato, clock):
    store, cookie = _due_session(db, potato, clock)
    potato.userinfo_status["acc1"] = 403
    assert store.user(cookie) is None
    assert db.query("SELECT * FROM auth_sessions") == []


@pytest.mark.parametrize("status,kept", [(429, True), (408, True), (503, True), (400, False),
                                         (401, False), (403, False)])
def test_refresh_status_rules(db, potato, clock, status, kept):
    store, cookie = _due_session(db, potato, clock)
    potato.refresh_status = status
    assert (store.user(cookie) is not None) is kept
    assert len(db.query("SELECT * FROM auth_sessions")) == int(kept)


def test_refresh_timeout_keeps_session(db, potato, clock):
    store, cookie = _due_session(db, potato, clock)
    orig = potato.__call__

    def handler(req):
        if req.url.path == "/auth/token":
            raise httpx.ReadTimeout("slow", request=req)
        return orig(req)

    c = cfg()
    store = SessionStore(db, PotatoClient(c, transport=httpx.MockTransport(handler)), c, clock=clock)
    assert store.user(cookie) is not None
    assert len(db.query("SELECT * FROM auth_sessions")) == 1


def test_malformed_2xx_bodies():
    def client(body):
        return PotatoClient(cfg(), transport=httpx.MockTransport(
            lambda r: httpx.Response(200, content=body)))

    for body in (b"<html>", b"[]", b"{}"):
        for call in (lambda c: c.exchange_code("c", "v"), lambda c: c.refresh("r"),
                     lambda c: c.userinfo("a")):
            with pytest.raises(PotatoUnreachable):
                call(client(body))


def test_malformed_refresh_keeps_session_and_tokens(db, potato, clock):
    store, cookie = _due_session(db, potato, clock)
    c = cfg()
    orig = potato.__call__

    def handler(req):
        if req.url.path == "/auth/token":
            return httpx.Response(200, content=b"oops")
        return orig(req)

    store = SessionStore(db, PotatoClient(c, transport=httpx.MockTransport(handler)), c, clock=clock)
    assert store.user(cookie) is not None
    assert db.one("SELECT * FROM auth_sessions")["refresh_token"] == "ref1"


def test_refresh_without_new_refresh_token_keeps_old(db, potato, clock):
    store, cookie = _due_session(db, potato, clock)
    c = cfg()
    orig = potato.__call__

    def handler(req):
        if req.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "acc2", "expires_in": 3600})
        return orig(req)

    store = SessionStore(db, PotatoClient(c, transport=httpx.MockTransport(handler)), c, clock=clock)
    assert store.user(cookie) is not None
    row = db.one("SELECT * FROM auth_sessions")
    assert row["access_token"] == "acc2" and row["refresh_token"] == "ref1"


def test_profile_update_never_writes_none(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    potato.profile = {"email": "ann@coditas.com", "name": None}
    clock.t += 700
    u = store.user(cookie)
    assert u.name == "Ann" and u.sub == "s1" and u.picture == "http://p/x.png"


def test_secret_not_in_repr(db):
    c = cfg()
    a = build_auth(c, db)
    for text in (repr(c), str(c), repr(a), repr(a.client), repr(a.sessions)):
        assert SECRET not in text


def test_outage_backs_off_60s(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    potato.userinfo_error = httpx.ConnectError("down")
    clock.t += 600
    store.user(cookie)
    assert potato.count("/auth/userinfo") == 1
    clock.t += 30
    store.user(cookie)
    assert potato.count("/auth/userinfo") == 1
    clock.t += 31
    store.user(cookie)
    assert potato.count("/auth/userinfo") == 2


def test_from_env_strips_and_warns_on_unknown(caplog):
    assert AuthConfig.from_env(8100, {"POTATO_AUTH": " true "}).enabled is True
    for v in (" off ", "No", " "):
        assert AuthConfig.from_env(8100, {"POTATO_AUTH": v}).enabled is False
    assert not caplog.records
    with caplog.at_level("WARNING", logger="autominds.auth"):
        assert AuthConfig.from_env(8100, {"POTATO_AUTH": "enabled"}).enabled is False
    assert "POTATO_AUTH=enabled is not recognised; login stays off (use true or false)" in caplog.text


@pytest.mark.parametrize("uri", ["http://localhost:8100/callback", "http://localhost:8100/auth/callback?x=1",
                                 "http://localhost:8100/auth/callback#f", "http://localhost:8100"])
def test_check_rejects_bad_redirect_path(uri):
    with pytest.raises(AuthConfigError, match="POTATO_REDIRECT_URI must end with /auth/callback"):
        cfg(POTATO_REDIRECT_URI=uri).check()
    cfg(POTATO_REDIRECT_URI="https://h.example:9/auth/callback").check()


def test_odd_profile_fields_and_huge_expiry(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    odd = {"sub": [], "name": 5, "picture": {}, "email": "ann@coditas.com"}
    cookie = store.create({**TOKENS, "expires_in": 1e20}, odd)
    u = store.user(cookie)
    assert u.email == "ann@coditas.com" and (u.name, u.picture, u.sub) == (None, None, None)
    row = db.query("SELECT expires_at FROM auth_sessions")[0]
    assert row["expires_at"]
    for bad in (float("inf"), float("nan"), "x", -5, 0):
        store.create({**TOKENS, "expires_in": bad}, odd)


def test_odd_profile_on_recheck_keeps_stored_values(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    potato.profile = {**potato.profile, "name": 5, "picture": {}, "sub": []}
    clock.t += CHECK_EVERY_S + 1
    u = store.user(cookie)
    assert (u.name, u.picture, u.sub) == ("Ann", "http://p/x.png", "s1")


def test_refresh_with_huge_expiry_still_stores_rotated_tokens(db, potato, clock):
    store, _ = make_store(db, potato, clock)
    cookie = store.create(TOKENS, potato.profile)
    potato.userinfo_status["acc1"] = 401
    orig = potato.__call__.__func__
    def h(req):
        r = orig(potato, req)
        if req.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "acc2", "refresh_token": "ref2",
                                             "expires_in": 1e20})
        return r
    store.client._http = httpx.Client(transport=httpx.MockTransport(h))
    clock.t += CHECK_EVERY_S + 1
    assert store.user(cookie) is not None
    row = db.query("SELECT access_token, refresh_token FROM auth_sessions")[0]
    assert (row["access_token"], row["refresh_token"]) == ("acc2", "ref2")
