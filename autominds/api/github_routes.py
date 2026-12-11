"""GitHub connection and repo picker API (/api/github). Every handler is a sync `def` so the
blocking GitHub client runs in the threadpool. The token never leaves the server."""
from __future__ import annotations

import re
import time
from contextlib import contextmanager

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from autominds.github.client import (
    GitHubClient,
    GitHubError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnauthorized,
    GitHubUnavailable,
    repo_summary,
)
from autominds.github.connection import (
    delete_connection,
    load_connection,
    load_token,
    save_connection,
)

github_router = APIRouter(prefix="/api/github")

NAME_PART = re.compile(r"^[A-Za-z0-9_.-]+$")
FORK_POLL_S, FORK_WAIT_S = 2, 60


def valid_name_part(part: str) -> bool:
    return bool(NAME_PART.fullmatch(part)) and part not in (".", "..")


def valid_full_name(full_name: str) -> bool:
    owner, sep, repo = full_name.partition("/")
    return bool(sep) and valid_name_part(owner) and valid_name_part(repo)


def _data_dir(request: Request):
    return request.app.state.cfg.factory.data_dir


def _client(request: Request) -> GitHubClient:
    token = load_token(_data_dir(request))
    if not token:
        raise HTTPException(409, "GitHub is not connected")
    return GitHubClient(token, getattr(request.app.state, "github_transport", None))


def _full_name(owner: str, repo: str) -> str:
    if not (valid_name_part(owner) and valid_name_part(repo)):
        raise HTTPException(422, "invalid repository name")
    return f"{owner}/{repo}"


@contextmanager
def _github_errors(not_found: str | None = None):
    try:
        yield
    except GitHubUnauthorized:
        raise HTTPException(409, "GitHub rejected the stored token — reconnect") from None
    except GitHubNotFound:
        raise HTTPException(404, not_found or "not found on GitHub") from None
    except (GitHubRateLimited, GitHubUnavailable) as e:
        raise HTTPException(503, str(e)) from None
    except GitHubError as e:
        raise HTTPException(502, str(e)) from None


def _status(request: Request) -> dict:
    conn = load_connection(_data_dir(request))
    return {"connected": conn is not None, "login": conn.login if conn else None,
            "avatar_url": conn.avatar_url if conn else None,
            "source": conn.source if conn else None,
            "client_id_set": bool(request.app.state.github_flows._client_id)}


@github_router.get("/status")
def status(request: Request):
    return _status(request)


@github_router.post("/device/start")
def device_start(request: Request):
    try:
        with _github_errors():
            return request.app.state.github_flows.start()
    except ValueError:
        raise HTTPException(400, "Sign in with GitHub needs GITHUB_CLIENT_ID; use a token instead") from None


@github_router.post("/device/poll")
def device_poll(request: Request):
    with _github_errors():
        return request.app.state.github_flows.poll()


class TokenBody(BaseModel):
    token: str


@github_router.post("/token")
def connect_token(body: TokenBody, request: Request):
    token = body.token.strip()
    if not token or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
        raise HTTPException(422, "GitHub rejected this token")
    try:
        user = GitHubClient(token, getattr(request.app.state, "github_transport", None)).user()
    except GitHubUnauthorized:
        raise HTTPException(422, "GitHub rejected this token") from None
    except GitHubError as e:
        raise HTTPException(503, str(e)) from None
    if not isinstance(user, dict) or not user.get("login"):
        raise HTTPException(503, "GitHub returned an unreadable response")
    save_connection(_data_dir(request), token, user, "token", None)
    return _status(request)


@github_router.delete("/connection", status_code=204)
def disconnect(request: Request):
    delete_connection(_data_dir(request))
    return Response(status_code=204)


@github_router.get("/repos")
def repos(request: Request, q: str = ""):
    client = _client(request)
    with _github_errors():
        found = client.list_repos()
    needle = q.strip().lower()
    return [repo_summary(r) for r in found if needle in r["full_name"].lower()]


@github_router.get("/repos/{owner}/{repo}")
def repo_lookup(owner: str, repo: str, request: Request):
    name = _full_name(owner, repo)
    client = _client(request)
    with _github_errors("repo not found or not visible to this account"):
        return repo_summary(client.repo(name))


@github_router.get("/repos/{owner}/{repo}/branches")
def repo_branches(owner: str, repo: str, request: Request):
    name = _full_name(owner, repo)
    client = _client(request)
    with _github_errors("repo not found or not visible to this account"):
        return client.branches(name)


@github_router.post("/repos/{owner}/{repo}/fork")
def fork_repo(owner: str, repo: str, request: Request):
    name = _full_name(owner, repo)
    client = _client(request)
    sleep = getattr(request.app.state, "github_sleep", time.sleep)
    unexpected = HTTPException(503, "GitHub returned an unexpected fork response")
    with _github_errors("repo not found or not visible to this account"):
        forked = client.fork(name)
        if not isinstance(forked, dict):
            raise unexpected
        fork_name = forked.get("full_name")
        if fork_name is None:
            conn = load_connection(_data_dir(request))
            login = conn.login if conn else None
            if not login or login == "unknown":
                user = client.user()
                login = user.get("login") if isinstance(user, dict) else None
            fork_name = f"{login}/{repo}"
        if not isinstance(fork_name, str) or not valid_full_name(fork_name):
            raise unexpected
        default_branch = forked.get("default_branch")
        waited = 0
        while True:
            try:
                info = client.repo(fork_name)
            except GitHubNotFound:
                info = None
            if info is not None:
                if not isinstance(info, dict) or not isinstance(info.get("full_name"), str):
                    raise unexpected
                parent = info.get("parent")
                parent_name = parent.get("full_name") if isinstance(parent, dict) else None
                if (info.get("fork") is True and isinstance(parent_name, str)
                        and parent_name.lower() == name.lower()):
                    return {"full_name": info["full_name"],
                            "default_branch": info.get("default_branch"), "ready": True}
            if waited >= FORK_WAIT_S:
                return {"full_name": fork_name, "default_branch": default_branch, "ready": False}
            sleep(FORK_POLL_S)
            waited += FORK_POLL_S
