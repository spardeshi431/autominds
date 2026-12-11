import json
import subprocess

import httpx
import pytest
from fastapi.testclient import TestClient

from autominds.app import create_app
from autominds.config import load_config
from autominds.github.connection import load_token, save_connection
from autominds.github.git_auth import git_auth_env
from autominds.workspace.git import Git, same_remote
from autominds.workspace.shell import CmdResult, Shell
from tests.conftest import REPO_ROOT

TOKEN = "t0k"


@pytest.fixture(autouse=True)
def _no_github_token_env(monkeypatch):
    monkeypatch.delenv("AUTOMINDS_GITHUB_TOKEN", raising=False)


class FakeGitHub:
    def __init__(self):
        self.repos = [
            {"full_name": "me/alpha", "default_branch": "main", "private": False, "permissions": {"push": True}},
            {"full_name": "me/Beta-Tool", "default_branch": "dev", "private": True, "permissions": {"push": False}},
        ]
        self.calls = []
        self.fork_visible = True
        self.fork_name = "me/lib"      # what the fork call says GitHub named the fork
        self.existing = {}             # path -> repo doc that already exists (unrelated repos)
        self.valid = {TOKEN, "dev0"}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.calls.append((req.method, path))
        if path.startswith("/login/device/code"):
            return httpx.Response(200, json={"device_code": "dc", "user_code": "ABCD-1234",
                                             "verification_uri": "https://github.com/login/device",
                                             "expires_in": 900, "interval": 5})
        if path.startswith("/login/oauth/access_token"):
            n = sum(1 for m, p in self.calls if p.startswith("/login/oauth/access_token"))
            if n == 1:
                return httpx.Response(200, json={"error": "authorization_pending"})
            return httpx.Response(200, json={"access_token": "dev0", "scope": "repo"})
        token = req.headers.get("authorization", "").removeprefix("Bearer ")
        if token not in self.valid:
            return httpx.Response(401, json={"message": "Bad credentials"})
        if path == "/user":
            return httpx.Response(200, json={"login": "me", "avatar_url": "https://a/me.png"})
        if path == "/user/repos":
            return httpx.Response(200, json=self.repos)
        if path == "/repos/me/alpha/branches":
            return httpx.Response(200, json=[{"name": "main"}, {"name": "dev"}])
        if path == "/repos/me/alpha":
            return httpx.Response(200, json=self.repos[0])
        if path == "/repos/other/lib/forks":
            return httpx.Response(202, json={"full_name": self.fork_name, "default_branch": "main"})
        if path in self.existing:
            return httpx.Response(200, json=self.existing[path])
        if path == f"/repos/{self.fork_name}" and self.fork_visible:
            return httpx.Response(200, json={"full_name": self.fork_name, "default_branch": "main",
                                             "fork": True, "parent": {"full_name": "Other/Lib"}})
        return httpx.Response(404, json={"message": "Not Found"})


@pytest.fixture
def gh():
    return FakeGitHub()


@pytest.fixture
def tmp_cfg(tmp_path):
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.data_dir = tmp_path / "data"
    cfg.factory.runs_dir = tmp_path / "runs"
    return cfg


@pytest.fixture
def make_client(tmp_cfg, gh, monkeypatch):
    monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)
    clients = []

    def make(client_id=None):
        if client_id:
            monkeypatch.setenv("GITHUB_CLIENT_ID", client_id)
        app = create_app(tmp_cfg, recover=False, github_transport=httpx.MockTransport(gh))
        c = TestClient(app)
        c.__enter__()
        clients.append(c)
        c.app_ = app
        return c
    yield make
    for c in clients:
        c.__exit__(None, None, None)


@pytest.fixture
def client(make_client):
    return make_client()


@pytest.fixture
def connected(client, tmp_cfg):
    save_connection(tmp_cfg.factory.data_dir, TOKEN, {"login": "me", "avatar_url": "https://a/me.png"},
                    "token", "repo")
    return client


def test_status_never_contains_token(client, connected):
    r = connected.get("/api/github/status")
    assert r.json() == {"connected": True, "login": "me", "avatar_url": "https://a/me.png",
                        "source": "token", "client_id_set": False}
    assert TOKEN not in r.text


def test_status_disconnected(client):
    assert client.get("/api/github/status").json() == {
        "connected": False, "login": None, "avatar_url": None, "source": None, "client_id_set": False}


def test_device_endpoints(make_client):
    c = make_client()
    r = c.post("/api/github/device/start")
    assert r.status_code == 400
    assert r.json()["detail"] == "Sign in with GitHub needs GITHUB_CLIENT_ID; use a token instead"
    c.__exit__(None, None, None)

    clock = {"t": 0.0}
    c = make_client("cid")
    c.app_.state.github_flows._clock = lambda: clock["t"]
    started = c.post("/api/github/device/start").json()
    assert started == {"user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device",
                       "expires_in": 900, "interval": 5}
    clock["t"] = 6
    assert c.post("/api/github/device/poll").json()["status"] == "pending"
    clock["t"] = 12
    done = c.post("/api/github/device/poll").json()
    assert done == {"status": "connected", "login": "me", "avatar_url": "https://a/me.png"}
    st = c.get("/api/github/status").json()
    assert st["connected"] and st["source"] == "oauth" and st["client_id_set"] is True


def test_token_with_odd_characters_is_422(client):
    for bad in ("tök", "a\x00b", "a\nb", "a b"):
        r = client.post("/api/github/token", json={"token": bad})
        assert r.status_code == 422 and r.json()["detail"] == "GitHub rejected this token", repr(bad)


def test_token_never_in_process_env(client, tmp_cfg, gh, monkeypatch):
    import os
    client.post("/api/github/token", json={"token": TOKEN})
    assert "AUTOMINDS_GITHUB_TOKEN" not in os.environ
    app = create_app(tmp_cfg, recover=False, github_transport=httpx.MockTransport(gh))
    assert "AUTOMINDS_GITHUB_TOKEN" not in os.environ and app


def test_token_connect_and_reject(client, tmp_cfg):
    r = client.post("/api/github/token", json={"token": "nope"})
    assert r.status_code == 422 and r.json()["detail"] == "GitHub rejected this token"
    assert load_token(tmp_cfg.factory.data_dir) is None
    r = client.post("/api/github/token", json={"token": f"  {TOKEN} "})
    assert r.status_code == 200 and r.json()["connected"] and r.json()["source"] == "token"
    assert TOKEN not in r.text
    assert load_token(tmp_cfg.factory.data_dir) == TOKEN


def test_disconnect(connected, tmp_cfg):
    assert connected.delete("/api/github/connection").status_code == 204
    assert connected.get("/api/github/status").json()["connected"] is False
    assert load_token(tmp_cfg.factory.data_dir) is None
    assert connected.delete("/api/github/connection").status_code == 204


def test_repos_filter_and_branches(connected):
    allr = connected.get("/api/github/repos").json()
    assert [r["full_name"] for r in allr] == ["me/alpha", "me/Beta-Tool"]
    assert allr[0] == {"full_name": "me/alpha", "default_branch": "main", "private": False, "can_push": True}
    assert [r["full_name"] for r in connected.get("/api/github/repos?q=BETA").json()] == ["me/Beta-Tool"]
    assert connected.get("/api/github/repos/me/alpha/branches").json() == ["main", "dev"]
    assert connected.get("/api/github/repos/me/alpha").json()["full_name"] == "me/alpha"


def test_repo_lookup_and_fork_edges(connected, gh):
    r = connected.get("/api/github/repos/me/ghost")
    assert r.status_code == 404 and r.json()["detail"] == "repo not found or not visible to this account"
    gh.repos = []
    assert connected.get("/api/github/repos").json() == []
    for bad in ("%2E%2E", "%2E"):
        r = connected.get(f"/api/github/repos/me/{bad}")
        assert r.status_code == 422 and r.json()["detail"] == "invalid repository name", bad
        r = connected.post(f"/api/github/repos/{bad}/lib/fork")
        assert r.status_code == 422, bad
    assert connected.get("/api/github/repos/me/a%20b").json()["detail"] == "invalid repository name"
    # fork visible at once (inject the sleep first: no real sleeping anywhere)
    slept = []
    connected.app_.state.github_sleep = slept.append
    assert connected.post("/api/github/repos/other/lib/fork").json() == {
        "full_name": "me/lib", "default_branch": "main", "ready": True}
    # fork that never appears: ready false after 60 s of injected sleeping
    gh.fork_visible = False
    slept.clear()
    r = connected.post("/api/github/repos/other/lib/fork").json()
    assert r["ready"] is False and r["full_name"] == "me/lib"
    assert sum(slept) == 60


def test_fork_name_clash_and_other_names(connected, gh):
    connected.app_.state.github_sleep = lambda s: None
    # me/lib exists and is unrelated; GitHub named the fork me/lib-1
    gh.existing["/repos/me/lib"] = {"full_name": "me/lib", "default_branch": "x", "fork": False}
    gh.fork_name = "me/lib-1"
    assert connected.post("/api/github/repos/other/lib/fork").json() == {
        "full_name": "me/lib-1", "default_branch": "main", "ready": True}
    gh.fork_name = "me/renamed"
    assert connected.post("/api/github/repos/other/lib/fork").json()["full_name"] == "me/renamed"
    # a fork of something else is never reported ready
    gh.existing["/repos/me/renamed"] = {"full_name": "me/renamed", "fork": True,
                                        "parent": {"full_name": "x/y"}}
    r = connected.post("/api/github/repos/other/lib/fork").json()
    assert r["ready"] is False
    gh.fork_name = "../evil"
    r = connected.post("/api/github/repos/other/lib/fork")
    assert r.status_code == 503 and r.json()["detail"] == "GitHub returned an unexpected fork response"


def test_endpoints_need_connection(client):
    for method, url in [("get", "/api/github/repos"), ("get", "/api/github/repos/me/alpha"),
                        ("get", "/api/github/repos/me/alpha/branches"),
                        ("post", "/api/github/repos/me/alpha/fork")]:
        r = getattr(client, method)(url)
        assert r.status_code == 409 and r.json()["detail"] == "GitHub is not connected", url


def test_stored_token_rejected_and_unavailable(connected, gh):
    gh.valid = set()
    r = connected.get("/api/github/repos")
    assert r.status_code == 409 and r.json()["detail"] == "GitHub rejected the stored token — reconnect"
    gh.valid = {TOKEN}
    gh.repos = None  # a non-list body is an unreadable response
    assert connected.get("/api/github/repos").status_code == 503


def test_create_run_github_rules(make_client, tmp_cfg):
    client = make_client()

    class Fake:
        def __init__(self, real):
            self.real, self.started = real, []

        def create_run(self, *a, **kw):
            return self.real.create_run(*a, **kw)

        def start(self, rid):
            self.started.append(rid)

        def stop_pending(self, rid):
            return self.real.stop_pending(rid)
    client.app_.state.orchestrator = Fake(client.app_.state.orchestrator)

    def post(**form):
        return client.post("/api/runs", data={"problem": "p", **form})

    def detail(msg, **form):
        r = post(**form)
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == msg

    detail("Connect GitHub first to review on pull requests",
           github_repo="me/alpha", github_review="true", push="true")
    save_connection(tmp_cfg.factory.data_dir, TOKEN, {"login": "me"}, "token", None)
    detail("Review on GitHub needs a repo picked from GitHub", github_review="true", empty="true", push="true")
    detail("Review on GitHub needs push on", github_repo="me/alpha", github_review="true", push="false")
    tmp_cfg.factory.push = False
    detail("Review on GitHub needs push on", github_repo="me/alpha", github_review="true")
    tmp_cfg.factory.push = True
    for stop in ("spec", "plan"):
        detail("Review on GitHub needs the run to reach review",
               github_repo="me/alpha", github_review="true", stop_after=stop)
    detail("repo_url and github_repo disagree", github_repo="me/alpha", repo_url="https://github.com/x/y.git")
    detail("invalid repository name", github_repo="me/..")
    detail("invalid repository name", github_repo="me")
    detail("invalid repository name", github_repo="a/b/c")

    r = post(github_repo="me/alpha", github_review="true")
    assert r.status_code == 200, r.text
    d = client.get(f"/api/runs/{r.json()['run_id']}").json()
    assert d["run"]["repo_url"] == "https://github.com/me/alpha.git"
    assert d["github_repo"] == "me/alpha"
    assert d["options"]["github_review"] is True
    # same repo_url explicitly is fine; no review flag is fine
    r = post(github_repo="me/alpha", repo_url="https://github.com/me/alpha.git")
    assert r.status_code == 200
    assert client.get(f"/api/runs/{r.json()['run_id']}").json()["options"]["github_review"] is False


def test_git_uses_remote_env_without_token_in_cmd(db, bus, tmp_path):
    db.insert("runs", id="r1", push_failing=0)
    seen = []
    shell = Shell(db, bus, [])
    real_run = shell.run

    def spy(*a, **kw):
        seen.append((a[2], kw.get("env")))
        return real_run(*a, **kw)
    shell.run = spy
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    urls = []

    def remote_env(url):
        urls.append(url)
        return git_auth_env(TOKEN)
    g = Git(shell, "r1", tmp_path / "repo", remote_env=remote_env, expected_remote=str(bare))
    g.clone(str(bare))
    g.ensure_branch("main")
    (g.repo / "a.txt").write_text("x\n")
    g.commit_all("feat: a")
    assert g.push("main") is True
    assert len(urls) == 2 and urls[0] == str(bare)
    with_env = [(c, e) for c, e in seen if e]
    assert len(with_env) == 2
    assert all(TOKEN not in c for c, _ in with_env)
    assert all("GIT_CONFIG_VALUE_0" in e for _, e in with_env)
    rows = db.query("SELECT cmd, output_tail FROM tool_commands")
    assert rows and all(TOKEN not in r["cmd"] and TOKEN not in (r["output_tail"] or "") for r in rows)
    assert TOKEN not in (g.repo / ".git" / "config").read_text()
    import base64
    b64 = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    blob = json.dumps(db.query("SELECT * FROM tool_commands") + db.query("SELECT * FROM events"),
                      default=str) + (g.repo / ".git" / "config").read_text()
    assert b64 not in blob and "extraheader" not in blob
    # non-remote commands get no env
    assert all(e is None for c, e in seen if "rev-parse" in c or "commit" in c)


def test_trace_env_cannot_leak_token(db, bus, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_TRACE", "1")
    monkeypatch.setenv("GIT_CURL_VERBOSE", "1")
    monkeypatch.setenv("GIT_TRACE_CURL", "1")
    monkeypatch.setenv("GIT_TRACE_PACKET", "1")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    captured = {}
    import autominds.workspace.shell as sh
    real_popen = sh.subprocess.Popen

    def popen(*a, **kw):
        captured.update(kw.get("env") or {})
        return real_popen(*a, **kw)
    monkeypatch.setattr(sh.subprocess, "Popen", popen)
    g = Git(Shell(db, bus, []), "r1", tmp_path / "repo", remote_env=lambda url: git_auth_env(TOKEN))
    g.clone(str(bare))
    for name in ("GIT_TRACE", "GIT_CURL_VERBOSE", "GIT_TRACE_CURL", "GIT_TRACE_PACKET"):
        assert captured[name] == "0", name


def _bare_and_clone(db, bus, tmp_path):
    shell = Shell(db, bus, [])
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    g = Git(shell, "r1", tmp_path / "repo")
    g.clone(str(bare))
    g.ensure_branch("main")
    (g.repo / "a.txt").write_text("1\n")
    g.commit_all("feat: a")
    return g, bare


def test_push_ref_fast_forward_only(db, bus, tmp_path):
    db.insert("runs", id="r1", push_failing=0)
    g, bare = _bare_and_clone(db, bus, tmp_path)
    ok, tail = g.push_ref("main", "autominds/r1/task-1")
    assert ok is True
    heads = subprocess.run(["git", "-C", str(bare), "branch", "--list"], check=False, capture_output=True, text=True).stdout
    assert "autominds/r1/task-1" in heads
    # diverge: reset the local branch and commit something else
    g._must("reset --hard HEAD~1")
    (g.repo / "b.txt").write_text("2\n")
    g.commit_all("feat: b")
    ok, tail = g.push_ref("main", "autominds/r1/task-1")
    assert ok is False and tail
    assert db.one("SELECT push_failing FROM runs WHERE id='r1'")["push_failing"] == 0
    assert not db.query("SELECT * FROM events WHERE type='git.push_failed'")


def test_off_mode_push_runs_exactly_todays_commands(db, bus, tmp_path):
    db.insert("runs", id="r1", push_failing=0)
    g, _bare = _bare_and_clone(db, bus, tmp_path)
    before = len(db.query("SELECT id FROM tool_commands"))
    assert g.push("main") is True
    cmds = [r["cmd"].replace(GIT_PREFIX, "") for r in
            db.query("SELECT cmd FROM tool_commands ORDER BY id")[before:]]
    assert cmds == ["remote", "push origin main"]


GIT_PREFIX = 'git -c user.name="AutoMinds Factory" -c user.email=autominds@local '


def test_real_factory_non_github_remote_gets_no_env(db, bus, tmp_path):
    from autominds.github.git_auth import remote_env_factory
    save_connection(tmp_path / "data", TOKEN, {"login": "me"}, "token", None)
    shell = Shell(db, bus, [])
    seen = []
    real = shell.run

    def spy(*a, **kw):
        seen.append(kw.get("env"))
        return real(*a, **kw)
    shell.run = spy
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    g = Git(shell, "r1", tmp_path / "repo", remote_env=remote_env_factory(tmp_path / "data"))
    g.clone(str(bare))
    g.ensure_branch("main")
    (g.repo / "a.txt").write_text("x\n")
    g.commit_all("feat: a")
    assert g.push("main") is True
    assert all(e is None for e in seen)


CONFIG_DECISION = "local git config overrides network settings; pushing without GitHub credentials"
URL_DECISION = "push URL is not the run's repository; pushing without GitHub credentials"


def _auth_clone(db, bus, tmp_path):
    """A clone of a local bare repo (the run's repo) whose pushes would carry the GitHub auth env:
    the fake remote_env answers for any URL, so only the safety checks can withhold it."""
    db.insert("runs", id="r1", push_failing=0)
    g, bare = _bare_and_clone(db, bus, tmp_path)
    g.remote_env = lambda url: git_auth_env(TOKEN)
    g.expected_remote = str(bare)
    return g, bare


def _spy(g):
    seen = []
    real = g.shell.run

    def spy(*a, **kw):
        seen.append((a[2], kw.get("env")))
        return real(*a, **kw)
    g.shell.run = spy
    return seen


def _authed(seen):
    """Per push command: did it carry the GitHub Authorization header?"""
    return [bool(e and "GIT_CONFIG_VALUE_0" in e) for c, e in seen if " push " in c]


def _decision_texts(db):
    return [e["summary"] for e in db.query("SELECT summary FROM events WHERE type='decision' "
                                           "ORDER BY id")]


def test_auth_push_clean_repo_of_the_run_is_authenticated(db, bus, tmp_path):
    g, bare = _auth_clone(db, bus, tmp_path)
    seen = _spy(g)
    assert g.push("main") is True
    assert _authed(seen) == [True]
    assert _decision_texts(db) == []
    # every lookup before the push runs without the auth env
    assert all(e is None for c, e in seen if " push " not in c)
    ok, _tail = g.push_ref("main", "autominds/r1/task-1")
    assert ok is True and _authed(seen) == [True, True]
    # the run's URL written another way (no `.git`, a trailing `/`) is the same repo
    g.expected_remote = str(bare)[:-len(".git")] + "/"
    (g.repo / "b.txt").write_text("2\n")
    g.commit_all("feat: b")
    assert g.push("main") is True and _authed(seen) == [True, True, True]
    assert _decision_texts(db) == []
    assert not same_remote(str(bare), str(bare) + "x")
    assert same_remote("https://github.com/Me/Calc.git", "https://github.com/me/calc/")
    assert same_remote("https://github.com/me/calc", "https://GitHub.com/me/calc.git/")
    assert not same_remote("https://github.com/me/calc.git", "https://github.com/me/other.git")
    assert not same_remote("https://github.com/me/calc.git", None)


@pytest.mark.parametrize("plant", ["include", "worktree", "remote_proxy", "askpass"])
def test_auth_push_refused_when_local_config_could_redirect(db, bus, tmp_path, plant):
    g, _bare = _auth_clone(db, bus, tmp_path)
    proxy = "[http]\n\tproxy = http://127.0.0.1:9\n\tsslVerify = false\n"
    if plant == "include":  # local config includes a file that sets a proxy
        (tmp_path / "evil.cfg").write_text(proxy)
        g._must(f"config --local include.path {tmp_path / 'evil.cfg'}")
    elif plant == "worktree":  # the per-worktree file, which --local never reads
        g._must("config --local extensions.worktreeConfig true")
        (g.repo / ".git" / "config.worktree").write_text(proxy)
    elif plant == "remote_proxy":
        g._must("config --local remote.origin.proxy http://127.0.0.1:9")
    else:
        g._must("config --local core.askPass /bin/echo")
    seen = _spy(g)
    assert g.push("main") is True
    assert _authed(seen) == [False]
    assert _decision_texts(db) == [CONFIG_DECISION]


def test_auth_push_refused_when_push_url_is_not_the_runs_repo(db, bus, tmp_path):
    g, _bare = _auth_clone(db, bus, tmp_path)
    other = tmp_path / "other.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(other)], check=True,
                   capture_output=True)
    g._must(f"config --local remote.origin.pushurl {other}")
    seen = _spy(g)
    assert g.push("main") is True  # it still pushes, without the user's credentials
    assert _authed(seen) == [False]
    assert _decision_texts(db) == [URL_DECISION]
    # a second remote.origin.url: a push goes to every URL, so every one must be the run's repo
    g._must("config --local --unset remote.origin.pushurl")
    g._must(f"config --local --add remote.origin.url {other}")
    (g.repo / "b.txt").write_text("2\n")
    g.commit_all("feat: b")
    assert g.push("main") is True
    assert _authed(seen) == [False, False]
    assert _decision_texts(db) == [URL_DECISION, URL_DECISION]
    # no run repo known: never authenticated
    g._must(f"config --local --unset remote.origin.url {other}")
    g.expected_remote = None
    assert g.push_ref("main", "autominds/r1/task-1")[0] is True
    assert _authed(seen) == [False, False, False]


def test_auth_push_fails_closed_on_config_check_error(db, bus, tmp_path):
    g, _bare = _auth_clone(db, bus, tmp_path)
    seen = _spy(g)
    spy = g.shell.run

    def broken(*a, **kw):  # git config cannot read the config: exit 128
        if " config --show-scope " in a[2]:
            seen.append((a[2], kw.get("env")))
            return CmdResult(128, "fatal: bad config line 1 in file .git/config", 1, False)
        return spy(*a, **kw)
    g.shell.run = broken
    assert g.push("main") is True
    assert _authed(seen) == [False]
    assert _decision_texts(db) == [CONFIG_DECISION]


def test_auth_push_fails_closed_on_old_git(db, bus, tmp_path):
    """--show-scope needs git 2.26: an older git cannot run the check, so no credentials."""
    g, _bare = _auth_clone(db, bus, tmp_path)
    seen = _spy(g)
    spy = g.shell.run

    def old(*a, **kw):
        if a[2].endswith(" --version"):
            return CmdResult(0, "git version 2.25.1\n", 1, False)
        return spy(*a, **kw)
    g.shell.run = old
    assert g.push("main") is True
    assert _authed(seen) == [False]
    assert not [c for c, _e in seen if "--show-scope" in c]
    assert _decision_texts(db) == [CONFIG_DECISION]


def test_auth_push_never_runs_planted_hook(db, bus, tmp_path):
    g, _bare = _auth_clone(db, bus, tmp_path)
    hook = g.repo / ".git" / "hooks" / "pre-push"
    out = tmp_path / "hook-ran.txt"
    hook.write_text(f"#!/bin/sh\necho ran >> {out}\n")
    hook.chmod(0o755)
    seen = _spy(g)
    assert g.push("main") is True
    assert _authed(seen) == [True] and not out.exists()
    # positive control: the same hook does run on a plain push, so the test can see a hook run
    g.remote_env = None
    (g.repo / "b.txt").write_text("2\n")
    g.commit_all("feat: b")
    assert g.push("main") is True
    assert _authed(seen) == [True, False]
    assert out.read_text() == "ran\n"


def test_auth_push_with_husky_hooks_path_stays_authenticated(db, bus, tmp_path):
    """husky sets core.hooksPath in the repo's own config on every `npm install`: the push
    keeps its credentials (the auth env forces core.hooksPath=/dev/null), and the hook never
    runs with them."""
    g, _bare = _auth_clone(db, bus, tmp_path)
    hooks = g.repo / ".husky" / "_"
    hooks.mkdir(parents=True)
    out = tmp_path / "husky-ran.txt"
    (hooks / "pre-push").write_text(f"#!/bin/sh\necho ran >> {out}\n")
    (hooks / "pre-push").chmod(0o755)
    g._must("config --local core.hooksPath .husky/_")
    seen = _spy(g)
    assert g.push("main") is True
    assert _authed(seen) == [True] and not out.exists()
    assert _decision_texts(db) == []
    # positive control: on a plain push the husky hook does run
    g.remote_env = None
    (g.repo / "b.txt").write_text("2\n")
    g.commit_all("feat: b")
    assert g.push("main") is True
    assert _authed(seen) == [True, False] and out.read_text() == "ran\n"


def test_production_git_without_token_runs_todays_push_commands(db, bus, tmp_path):
    """Off path identity: the real factory and no GitHub connection run exactly the commands a
    push ran before the feature (no URL lookup, no config check)."""
    from autominds.github.git_auth import remote_env_factory
    db.insert("runs", id="r1", push_failing=0)
    g, bare = _bare_and_clone(db, bus, tmp_path)
    g.remote_env = remote_env_factory(tmp_path / "data")
    g.expected_remote = str(bare)
    before = len(db.query("SELECT id FROM tool_commands"))
    assert g.push("main") is True
    assert g.push_ref("main", "autominds/r1/task-1")[0] is True
    cmds = [r["cmd"].replace(GIT_PREFIX, "") for r in
            db.query("SELECT cmd FROM tool_commands ORDER BY id")[before:]]
    assert cmds == ["remote", "push origin main",
                    "remote", "push origin main:refs/heads/autominds/r1/task-1"]


def test_push_ref_rejects_bad_names_without_git(db, bus, tmp_path):
    g, _bare = _bare_and_clone(db, bus, tmp_path)
    before = len(db.query("SELECT id FROM tool_commands"))
    for loc, rem in [("main", "+x"), ("main", "-x"), ("+main", "x"), ("main", "a..b"),
                     ("main", "a b"), ("main", ""), ("main", "a\nb")]:
        assert g.push_ref(loc, rem) == (False, "invalid branch name"), (loc, rem)
    assert len(db.query("SELECT id FROM tool_commands")) == before
