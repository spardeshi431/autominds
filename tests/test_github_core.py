import base64
import json
import os
import stat

import httpx
import pytest

from autominds.github.client import (GitHubClient, GitHubError, GitHubNotFound, GitHubRateLimited,
                                     GitHubUnauthorized, GitHubUnavailable, repo_summary)
from autominds.github.connection import (TOKEN_ENV, DeviceFlows, delete_connection, load_connection,
                                         load_token, save_connection)
from autominds.github.git_auth import git_auth_env, is_github_url, remote_env_factory
from autominds.workspace.shell import untrusted_env

TOKEN = "t0k"


def client(handler):
    return GitHubClient(TOKEN, transport=httpx.MockTransport(handler))


def test_client_headers_and_errors():
    seen = {}

    def ok(req):
        seen.update(req.headers)
        return httpx.Response(200, json={"login": "me"})
    assert client(ok).user() == {"login": "me"}
    assert seen["authorization"] == f"Bearer {TOKEN}"
    assert seen["accept"] == "application/vnd.github+json"
    assert seen["x-github-api-version"] == "2022-11-28"

    def resp(status, headers=None, body=None):
        return lambda req: httpx.Response(status, headers=headers or {}, json=body or {"message": "m"})
    with pytest.raises(GitHubUnauthorized):
        client(resp(401)).user()
    with pytest.raises(GitHubNotFound):
        client(resp(404)).user()
    with pytest.raises(GitHubRateLimited) as e:
        client(resp(429, {"Retry-After": "7"})).user()
    assert e.value.retry_after == 7.0
    with pytest.raises(GitHubRateLimited) as e:
        client(resp(403, {"x-ratelimit-remaining": "0", "Retry-After": "3"})).user()
    assert e.value.retry_after == 3.0 and e.value.status == 403
    with pytest.raises(GitHubUnavailable):
        client(resp(502)).user()
    with pytest.raises(GitHubUnavailable):
        client(lambda req: httpx.Response(200, text="<html>")).user()

    def boom(req):
        raise httpx.ConnectError("no route", request=req)
    with pytest.raises(GitHubUnavailable) as e:
        client(boom).user()
    assert TOKEN not in str(e.value)
    with pytest.raises(GitHubError) as e:
        client(resp(422)).user()
    assert TOKEN not in str(e.value)


def test_list_repos_paginates_to_limit():
    pages = []

    def h(req):
        page = int(req.url.params["page"])
        pages.append(page)
        assert req.url.params["per_page"] == "100"
        return httpx.Response(200, json=[{"full_name": f"o/r{page}-{i}"} for i in range(100)])
    repos = client(h).list_repos()
    assert len(repos) == 300 and pages == [1, 2, 3]
    assert repo_summary({"full_name": "o/r", "default_branch": "main", "private": True,
                         "permissions": {"push": False}}) == {
        "full_name": "o/r", "default_branch": "main", "private": True, "can_push": False}


def test_graphql_errors_raise():
    c = client(lambda req: httpx.Response(200, json={"errors": [{"message": "bad query"}]}))
    with pytest.raises(GitHubError, match="bad query"):
        c.graphql("query { x }", {})
    c = client(lambda req: httpx.Response(200, json={"data": {"x": 1}}))
    assert c.graphql("query { x }", {}) == {"x": 1}


def test_connection_round_trip(tmp_path, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "from-user-env")
    assert load_token(tmp_path) is None
    conn = save_connection(tmp_path, TOKEN, {"login": "octo", "avatar_url": "http://a"}, "token", "repo")
    secrets = tmp_path / "secrets.env"
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600
    assert f"{TOKEN_ENV}={TOKEN}" in secrets.read_text()
    assert TOKEN not in (tmp_path / "github.json").read_text()
    assert load_token(tmp_path) == TOKEN
    assert load_connection(tmp_path) == conn and conn.login == "octo"
    delete_connection(tmp_path)
    assert TOKEN_ENV not in secrets.read_text()
    assert not (tmp_path / "github.json").exists()
    assert TOKEN_ENV not in os.environ
    assert load_connection(tmp_path) is None and load_token(tmp_path) is None


def test_untrusted_env_excludes_token(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    env = untrusted_env()
    assert TOKEN_ENV not in env and TOKEN not in env.values()


class FakeGH:
    def __init__(self, polls):
        self.polls = list(polls)
        self.poll_calls = 0
        self.starts = 0
        self.codes = []

    def __call__(self, req):
        url = str(req.url)
        if url.endswith("/login/device/code"):
            self.starts += 1
            return httpx.Response(200, json={"device_code": f"dc{self.starts}", "user_code": "ABCD-1234",
                                             "verification_uri": "https://github.com/login/device",
                                             "expires_in": 900, "interval": 5})
        if url.endswith("/login/oauth/access_token"):
            self.poll_calls += 1
            self.codes.append(dict(p.split("=") for p in req.content.decode().split("&"))["device_code"])
            return httpx.Response(200, json=self.polls.pop(0))
        if url.endswith("/user"):
            return httpx.Response(200, json={"login": "octo", "avatar_url": "http://a"})
        raise AssertionError(url)


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def flows(tmp_path, polls, client_id="cid"):
    gh, clock = FakeGH(polls), Clock()
    return DeviceFlows(client_id, tmp_path, transport=httpx.MockTransport(gh), clock=clock), gh, clock


def test_device_flow_states(tmp_path, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    f, gh, clock = flows(tmp_path, [{"error": "authorization_pending"}, {"error": "slow_down"},
                                    {"access_token": "gho_fake", "token_type": "bearer", "scope": "repo"}])
    started = f.start()
    assert started["user_code"] == "ABCD-1234" and "device_code" not in started
    clock.t += 5
    assert f.poll()["status"] == "pending"
    clock.t += 5
    r = f.poll()
    assert r["status"] == "slow_down" and r["interval"] == 10
    clock.t += 10
    r = f.poll()
    assert r == {"status": "connected", "login": "octo", "avatar_url": "http://a"}
    c = load_connection(tmp_path)
    assert c.source == "oauth" and c.scopes == "repo" and load_token(tmp_path) == "gho_fake"

    for err, status in (("expired_token", "expired"), ("access_denied", "denied")):
        f, gh, clock = flows(tmp_path, [{"error": err}])
        f.start()
        clock.t += 5
        assert f.poll()["status"] == status

    f, *_ = flows(tmp_path, [], client_id=None)
    with pytest.raises(ValueError, match="GITHUB_CLIENT_ID"):
        f.start()


def test_device_flow_single_and_interval(tmp_path, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    f, gh, clock = flows(tmp_path, [{"error": "authorization_pending"}] * 3)
    first = f.start()
    assert "device_code" not in first
    f.start()
    assert gh.starts == 2
    assert f.poll()["status"] == "pending" and gh.poll_calls == 0
    clock.t += 5
    f.poll()
    assert gh.poll_calls == 1 and gh.codes == ["dc2"]
    clock.t += 2
    assert f.poll()["status"] == "pending" and gh.poll_calls == 1


def test_git_auth_env_exact(tmp_path, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    basic = base64.b64encode(b"x-access-token:t0k").decode()
    assert git_auth_env("t0k") == {
        "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
        "GIT_CONFIG_KEY_1": "core.hooksPath", "GIT_CONFIG_VALUE_1": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_TRACE": "0", "GIT_TRACE_CURL": "0", "GIT_TRACE_PACKET": "0", "GIT_CURL_VERBOSE": "0"}
    assert is_github_url("https://GitHub.com/a/b.git")
    assert not is_github_url("https://gitlab.com/a/b")
    env_for = remote_env_factory(tmp_path)
    assert env_for("https://github.com/a/b") == {}
    save_connection(tmp_path, "t0k", {"login": "o"}, "token", None)
    assert env_for("https://gitlab.com/a/b") == {}
    assert env_for("https://github.com/a/b")["GIT_CONFIG_COUNT"] == "2"
    delete_connection(tmp_path)
    assert env_for("https://github.com/a/b") == {}


def test_device_flow_expired_and_empty_make_no_call(tmp_path):
    f, gh, clock = flows(tmp_path, [])
    assert f.poll() == {"status": "expired"}
    f.start()
    clock.t += 901
    assert f.poll() == {"status": "expired"}
    assert gh.poll_calls == 0


def test_redirect_is_an_error():
    c = client(lambda req: httpx.Response(301, json={"message": "Moved Permanently"}))
    with pytest.raises(GitHubError, match="moved") as e:
        c.repo("o/old")
    assert e.value.status == 301


def test_rate_limit_variants(monkeypatch):
    import time as _t
    monkeypatch.setattr(_t, "time", lambda: 1000.0)
    r = lambda status, h, body=None: client(lambda req: httpx.Response(status, headers=h, json=body or {"message": "x"}))
    with pytest.raises(GitHubRateLimited) as e:
        r(403, {"Retry-After": "9"}).user()
    assert e.value.retry_after == 9.0
    with pytest.raises(GitHubRateLimited) as e:
        r(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1030"}).user()
    assert e.value.retry_after == 30.0
    with pytest.raises(GitHubRateLimited) as e:
        r(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "900"}).user()
    assert e.value.retry_after == 0.0
    with pytest.raises(GitHubRateLimited):
        r(200, {}, {"errors": [{"type": "RATE_LIMITED", "message": "slow"}]}).graphql("q", {})
    with pytest.raises(GitHubNotFound):
        r(200, {}, {"errors": [{"type": "NOT_FOUND", "message": "gone"}]}).graphql("q", {})


def test_token_without_metadata_is_connected(tmp_path, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    save_connection(tmp_path, TOKEN, {"login": "octo"}, "oauth", "repo")
    (tmp_path / "github.json").unlink()
    c = load_connection(tmp_path)
    assert (c.login, c.avatar_url, c.source, c.scopes, c.connected_at) == ("unknown", None, "token", None, "")
    (tmp_path / "github.json").write_text("not json")
    assert load_connection(tmp_path).login == "unknown"
    (tmp_path / "github.json").write_text("[1]")
    assert load_connection(tmp_path).login == "unknown"
    delete_connection(tmp_path)
    assert load_connection(tmp_path) is None


def test_paging_edges():
    calls = []

    def h(req):
        calls.append(int(req.url.params["page"]))
        n = 100 if calls[-1] == 1 else 40
        return httpx.Response(200, json=[{"full_name": "o/r"}] * n)
    assert len(client(h).list_repos()) == 140 and calls == [1, 2]
    calls.clear()
    assert len(client(h).list_repos(limit=50)) == 50 and calls == [1]
    with pytest.raises(GitHubUnavailable):
        client(lambda req: httpx.Response(200, json={"a": 1})).list_repos()
