"""A small GitHub REST/GraphQL client with typed errors. The token never appears in an error."""
from __future__ import annotations

from typing import Any

import time

import httpx

API = "https://api.github.com"
DEVICE_CODE_URL = "https://github.com/login/device/code"
ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"
GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"


class GitHubError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GitHubUnauthorized(GitHubError):
    pass


class GitHubNotFound(GitHubError):
    pass


class GitHubRateLimited(GitHubError):
    def __init__(self, message: str, status: int | None = None, retry_after: float | None = None) -> None:
        super().__init__(message, status)
        self.retry_after = retry_after


class GitHubUnavailable(GitHubError):
    pass


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return float(resp.headers["retry-after"])
    except (KeyError, ValueError):
        return None


def _reset_after(resp: httpx.Response) -> float | None:
    try:
        return max(0.0, float(resp.headers["x-ratelimit-reset"]) - time.time())
    except (KeyError, ValueError):
        return None


def _message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict) and isinstance(body.get("message"), str):
            return body["message"]
    except ValueError:
        pass
    return ""


class GitHubClient:
    def __init__(self, token: str, transport: httpx.BaseTransport | None = None,
                 timeout: float = 10.0) -> None:
        self._http = httpx.Client(
            base_url=API, transport=transport, timeout=timeout,
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})

    def request(self, method: str, path: str, *, json: dict | None = None,
                params: dict | None = None) -> Any:
        try:
            resp = self._http.request(method, path, json=json, params=params)
        except httpx.HTTPError as e:
            raise GitHubUnavailable(f"GitHub unreachable ({type(e).__name__})") from None
        return self._handle(resp)

    @staticmethod
    def _handle(resp: httpx.Response) -> Any:
        code = resp.status_code
        msg = _message(resp)
        if code == 401:
            raise GitHubUnauthorized(msg or "GitHub rejected the token", code)
        if code == 404:
            raise GitHubNotFound(msg or "not found", code)
        primary = code == 403 and resp.headers.get("x-ratelimit-remaining") == "0"
        if (code == 429 or primary or (code == 403 and ("retry-after" in resp.headers
                                       or "secondary rate limit" in msg.lower()))):
            wait = _retry_after(resp)
            if wait is None and primary:
                wait = _reset_after(resp)
            raise GitHubRateLimited(msg or "GitHub rate limit reached", code, wait)
        if 300 <= code < 400:
            raise GitHubError("GitHub moved this resource (renamed or transferred repo); "
                              "look it up again by its new name", code)
        if code >= 500:
            raise GitHubUnavailable(f"GitHub error {code}", code)
        if code >= 400:
            raise GitHubError(msg or f"GitHub error {code}", code)
        if code == 204:
            return None
        try:
            return resp.json()
        except ValueError:
            raise GitHubUnavailable("GitHub returned an unreadable response", code) from None

    def graphql(self, query: str, variables: dict) -> dict:
        data = self.request("POST", "/graphql", json={"query": query, "variables": variables})
        if not isinstance(data, dict):
            raise GitHubUnavailable("GitHub returned an unreadable response")
        if data.get("errors"):
            first = data["errors"][0] if isinstance(data["errors"], list) else data["errors"]
            text = first.get("message") if isinstance(first, dict) else str(first)
            kind = first.get("type") if isinstance(first, dict) else None
            if kind == "RATE_LIMITED":
                raise GitHubRateLimited(text or "GitHub rate limit reached")
            if kind == "NOT_FOUND":
                raise GitHubNotFound(text or "not found")
            raise GitHubError(text or "GitHub GraphQL error")
        return data.get("data") or {}

    def user(self) -> dict:
        return self.request("GET", "/user")

    def _paged(self, path: str, limit: int) -> list:
        out: list = []
        for page in range(1, 4):
            if len(out) >= limit:
                break
            items = self.request("GET", path, params={"per_page": 100, "page": page, "sort": "updated"}
                                 if path == "/user/repos" else {"per_page": 100, "page": page})
            if not isinstance(items, list):
                raise GitHubUnavailable("GitHub returned an unreadable response")
            out.extend(items)
            if len(items) < 100:
                break
        return out[:limit]

    def list_repos(self, limit: int = 300) -> list[dict]:
        return self._paged("/user/repos", limit)

    def repo(self, full_name: str) -> dict:
        return self.request("GET", f"/repos/{full_name}")

    def branches(self, full_name: str, limit: int = 300) -> list[str]:
        return [b["name"] for b in self._paged(f"/repos/{full_name}/branches", limit)]

    def fork(self, full_name: str) -> dict:
        return self.request("POST", f"/repos/{full_name}/forks")

    def close(self) -> None:
        self._http.close()

    # ---- pull requests (review on GitHub)

    def create_pr(self, full_name: str, head: str, base: str, title: str, body: str) -> dict:
        return _obj(self.request("POST", f"/repos/{full_name}/pulls",
                                 json={"title": title, "head": head, "base": base, "body": body}))

    def find_open_pr(self, full_name: str, head_owner: str, head_branch: str) -> dict | None:
        items = _list(self.request("GET", f"/repos/{full_name}/pulls", params={
            "head": f"{head_owner}:{head_branch}", "state": "open", "per_page": 10}))
        return next((p for p in items if isinstance(p, dict)
                     and (p.get("head") or {}).get("ref", head_branch) == head_branch), None)

    def close_pr(self, full_name: str, number: int) -> None:
        self.request("PATCH", f"/repos/{full_name}/pulls/{number}", json={"state": "closed"})

    def comment_issue(self, full_name: str, number: int, body: str) -> dict:
        return _obj(self.request("POST", f"/repos/{full_name}/issues/{number}/comments",
                                 json={"body": body}))

    def pr_files(self, full_name: str, number: int) -> list[dict]:
        """The PR's files with their `patch` (absent for binary or huge files), at most 300."""
        return [f for f in self._paged(f"/repos/{full_name}/pulls/{number}/files", 300)
                if isinstance(f, dict)]

    def create_review(self, full_name: str, number: int, commit_id: str, body: str,
                      comments: list[dict]) -> dict:
        return _obj(self.request("POST", f"/repos/{full_name}/pulls/{number}/reviews", json={
            "commit_id": commit_id, "body": body, "event": "COMMENT", "comments": comments}))

    def create_file_comment(self, full_name: str, number: int, commit_id: str, path: str,
                            body: str) -> dict:
        """A file-level review comment. A review's own `comments` take only line comments, so
        these go through the single-comment endpoint with `subject_type: file`."""
        return _obj(self.request("POST", f"/repos/{full_name}/pulls/{number}/comments", json={
            "body": body, "commit_id": commit_id, "path": path, "subject_type": "file"}))

    def review_comments(self, full_name: str, number: int, review_id: int) -> list[dict]:
        return [c for c in _list(self.request(
            "GET", f"/repos/{full_name}/pulls/{number}/reviews/{review_id}/comments",
            params={"per_page": 100})) if isinstance(c, dict)]

    def reply_to_comment(self, full_name: str, number: int, comment_id: int, body: str) -> dict:
        return _obj(self.request(
            "POST", f"/repos/{full_name}/pulls/{number}/comments/{comment_id}/replies",
            json={"body": body}))

    def review_threads(self, full_name: str, number: int) -> list[dict]:
        """The PR's review threads as {"id", "isResolved", "first_comment_id"} (GraphQL; at
        most 300)."""
        owner, _, name = full_name.partition("/")
        out: list[dict] = []
        cursor = None
        for _ in range(3):
            data = self.graphql(REVIEW_THREADS, {"owner": owner, "name": name, "number": number,
                                                 "cursor": cursor})
            conn = (((data.get("repository") or {}).get("pullRequest") or {})
                    .get("reviewThreads") or {})
            for node in conn.get("nodes") or []:
                if not isinstance(node, dict) or not node.get("id"):
                    continue
                first = ((node.get("comments") or {}).get("nodes") or [None])[0]
                out.append({"id": node["id"], "isResolved": bool(node.get("isResolved")),
                            "first_comment_id": first.get("databaseId")
                            if isinstance(first, dict) else None})
            page = conn.get("pageInfo") or {}
            if not page.get("hasNextPage") or not page.get("endCursor"):
                break
            cursor = page["endCursor"]
        return out

    def resolve_thread(self, thread_node_id: str) -> None:
        self.graphql(RESOLVE_THREAD, {"id": thread_node_id})


REVIEW_THREADS = """query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    reviewThreads(first: 100, after: $cursor) { pageInfo { hasNextPage endCursor }
      nodes { id isResolved comments(first: 1) { nodes { databaseId } } } } } } }"""
RESOLVE_THREAD = """mutation($id: ID!) {
  resolveReviewThread(input: {threadId: $id}) { thread { id isResolved } } }"""


def _obj(data: Any) -> dict:
    if not isinstance(data, dict):
        raise GitHubUnavailable("GitHub returned an unreadable response")
    return data


def _list(data: Any) -> list:
    if not isinstance(data, list):
        raise GitHubUnavailable("GitHub returned an unreadable response")
    return data


def repo_summary(r: dict) -> dict:
    return {"full_name": r["full_name"], "default_branch": r.get("default_branch"),
            "private": bool(r.get("private")),
            "can_push": bool((r.get("permissions") or {}).get("push"))}


def _device_post(url: str, data: dict, transport: httpx.BaseTransport | None) -> dict:
    try:
        with httpx.Client(transport=transport, timeout=10.0) as c:
            resp = c.post(url, data=data, headers={"Accept": "application/json"})
        body = resp.json()
    except httpx.HTTPError as e:
        raise GitHubUnavailable(f"GitHub unreachable ({type(e).__name__})") from None
    except ValueError:
        raise GitHubUnavailable("GitHub returned an unreadable response") from None
    if resp.status_code >= 400 or not isinstance(body, dict):
        raise GitHubUnavailable(f"GitHub error {resp.status_code}", resp.status_code)
    return body


def device_start(client_id: str, transport: httpx.BaseTransport | None = None) -> dict:
    body = _device_post(DEVICE_CODE_URL, {"client_id": client_id, "scope": "repo"}, transport)
    try:
        return {"device_code": body["device_code"], "user_code": body["user_code"],
                "verification_uri": body["verification_uri"],
                "expires_in": int(body["expires_in"]), "interval": int(body.get("interval", 5))}
    except (KeyError, TypeError, ValueError):
        msg = body.get("error_description") or body.get("error") or "unexpected response"
        raise GitHubError(f"GitHub device sign-in failed: {msg}") from None


_POLL_STATES = {"authorization_pending": "pending", "slow_down": "slow_down",
                "expired_token": "expired", "access_denied": "denied"}


def device_poll(client_id: str, device_code: str, transport: httpx.BaseTransport | None = None) -> dict:
    body = _device_post(ACCESS_TOKEN_URL, {"client_id": client_id, "device_code": device_code,
                                           "grant_type": GRANT_TYPE}, transport)
    if body.get("access_token"):
        return {"status": "connected", "access_token": body["access_token"],
                "scope": body.get("scope", "")}
    status = _POLL_STATES.get(body.get("error", ""))
    if status is None:
        raise GitHubError(f"GitHub device sign-in failed: {body.get('error') or 'unexpected response'}")
    out: dict = {"status": status}
    if isinstance(body.get("interval"), int):
        out["interval"] = body["interval"]
    return out
