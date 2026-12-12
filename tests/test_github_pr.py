"""Pull-request review on GitHub: one PR per task branch, the review conversation mirrored onto
it, accepted threads resolved; GitHub is best-effort and never fails a task."""
import base64
import itertools
import json
import re
import subprocess

import httpx
import pytest

from autominds.api.schemas import Task as TaskSchema
from autominds.artifacts import (
    DeveloperReplies,
    DeveloperReply,
    PlanTask,
    Review,
    ReviewItem,
    ThreadDecision,
)
from autominds import orchestrator as orch_mod
from autominds.github.client import GitHubClient
from autominds.github.connection import delete_connection, save_connection
from autominds.github.pr_sync import PrRef, PrSync, diff_lines, remote_branch_name
from autominds.review_threads import ThreadStore
from autominds.runoptions import RunOptions
from tests.delivery_helpers import pushes_approved
from tests.orch_helpers import (
    APPROVE,
    BROKEN_ADD,
    GOOD_ADD,
    MUL,
    SUB,
    TIMEOUT,
    _events,
    _plan,
    _spec,
    _task,
    _tasks,
)

TOKEN = "t0k"
B64_HEADER = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()  # git's header value
REPO = "me/calc"
SUPERSEDED = "Superseded by #{m} — the factory restarted this task from the latest target."
CLOSED_RESTART = ("Closed — the factory restarted this task and continued locally; this branch "
                  "could not be updated without a force-push.")
RESTARTED = "GitHub PR closed after a restart; reviewed locally"
GH_LOCAL = "GitHub unavailable — reviewed locally"
MUL2 = {"calc/mul.py": 'def multiply(a, b):\n    """Multiply."""\n    return a * b\n\n\nmul = multiply\n',
        "tests/test_mul.py": MUL["tests/test_mul.py"]}
TWO_MUSTS_LINED = Review(verdict="changes_requested", summary="two things", items=[
    ReviewItem(severity="must", file="calc/mul.py", line=1, text="rename mul to multiply"),
    ReviewItem(severity="must", text="add a docstring")])
RESOLVE_BOTH = Review(verdict="approve", summary="ok", thread_decisions=[
    ThreadDecision(thread_id=1, resolved=True), ThreadDecision(thread_id=2, resolved=True)])
FIXED_BOTH = DeveloperReplies(replies=[
    DeveloperReply(thread_id=1, status="fixed", reply="renamed to multiply"),
    DeveloperReply(thread_id=2, status="fixed", reply="docstring added")])


@pytest.fixture(autouse=True)
def _no_github_token_env(monkeypatch):
    monkeypatch.delenv("AUTOMINDS_GITHUB_TOKEN", raising=False)


# ------------------------------------------------------------------ fakes

class FakeClock:
    """A monotonic clock that only moves when something sleeps on it (or a test advances it)."""

    def __init__(self):
        self.t = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


def _git(repo, *args) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout


def _lines_in(patch: str) -> set[int]:
    """The fake's own reading of a patch: the new-side lines GitHub accepts a comment on."""
    out, n = set(), None
    for raw in patch.splitlines():
        m = re.match(r"@@ -\S+ \+(\d+)", raw)
        if m:
            n = int(m.group(1))
        elif n is not None and not raw.startswith(("-", "\\")):
            out.add(n)
            n += 1
    return out


class FakeGitHubPRs:
    """GitHub's pull-request API for `me/calc`, with state. A PR's files come from the local bare
    repo (the real pushed branches) or, without one, from `files[number]`.

    `faults[label]` holds responses (or "timeout") served once each, in order; `always[label]` is
    served on every call. Labels: find_pr, create_pr, close_pr, issue_comment, pr_files,
    create_review, review_comments, file_comment, reply, threads, resolve."""

    def __init__(self, bare=None, clock=None):
        self.bare, self.clock = bare, clock or (lambda: 0.0)
        self.prs: dict[int, dict] = {}
        self.reviews: dict[int, dict] = {}
        self.comments: dict[int, dict] = {}
        self.threads: dict[str, dict] = {}
        self.issue_comments: list[dict] = []
        self.calls: list[dict] = []
        self.faults: dict[str, list] = {}
        self.always: dict[str, object] = {}
        self.files: dict[int, list[dict]] = {}
        self.valid = True
        self._ids = itertools.count(100)

    ROUTES = (("GET", r"/repos/me/calc/pulls", "find_pr"), ("POST", r"/repos/me/calc/pulls", "create_pr"),
              ("PATCH", r"/repos/me/calc/pulls/(\d+)", "close_pr"),
              ("POST", r"/repos/me/calc/issues/(\d+)/comments", "issue_comment"),
              ("GET", r"/repos/me/calc/pulls/(\d+)/files", "pr_files"),
              ("POST", r"/repos/me/calc/pulls/(\d+)/reviews", "create_review"),
              ("GET", r"/repos/me/calc/pulls/(\d+)/reviews/(\d+)/comments", "review_comments"),
              ("POST", r"/repos/me/calc/pulls/(\d+)/comments", "file_comment"),
              ("POST", r"/repos/me/calc/pulls/(\d+)/comments/(\d+)/replies", "reply"))

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        label, args = "unknown", ()
        if req.url.path == "/graphql":
            label = "resolve" if "resolveReviewThread" in body["query"] else "threads"
        for method, pattern, name in self.ROUTES:
            m = re.fullmatch(pattern, req.url.path)
            if m and req.method == method:
                label, args = name, tuple(int(g) for g in m.groups())
        self.calls.append({"label": label, "path": req.url.path, "json": body, "t": self.clock(),
                           "params": dict(req.url.params)})
        if req.headers.get("authorization") != f"Bearer {TOKEN}" or not self.valid:
            return httpx.Response(401, json={"message": "Bad credentials"})
        queued = self.faults.get(label)
        fault = queued.pop(0) if queued else self.always.get(label)
        if fault == "timeout":
            raise httpx.ReadTimeout("timed out", request=req)
        if fault is not None:
            return fault
        return getattr(self, "_" + label)(body, req, *args)

    def by_label(self, label):
        return [c for c in self.calls if c["label"] == label]

    def mutations(self):
        return [c for c in self.calls if c["label"] in (
            "create_pr", "close_pr", "issue_comment", "create_review", "file_comment", "reply",
            "resolve")]

    # ---- state
    def _url(self, n, frag=""):
        return f"https://github.com/me/calc/pull/{n}{frag}"

    def _pr_files(self, body, req, n):
        if n in self.files:
            return httpx.Response(200, json=self.files[n])
        pr = self.prs[n]
        rng = f"refs/heads/{pr['base']['ref']}...refs/heads/{pr['head']['ref']}"
        out = []
        for name in _git(self.bare, "diff", "--name-only", rng).split():
            d = _git(self.bare, "diff", rng, "--", name)
            out.append({"filename": name, "status": "modified",
                        "patch": d[d.index("@@"):] if "@@" in d else ""})
        return httpx.Response(200, json=out)

    def _files_of(self, n):
        return {f["filename"]: f.get("patch") or "" for f in self._pr_files(None, None, n).json()}

    def _find_pr(self, body, req):
        owner, _, branch = req.url.params["head"].partition(":")
        assert owner == "me" and req.url.params["state"] == "open"
        return httpx.Response(200, json=[p for p in self.prs.values()
                                         if p["head"]["ref"] == branch and p["state"] == "open"])

    def _create_pr(self, body, req):
        n = len(self.prs) + 1
        sha = (_git(self.bare, "rev-parse", f"refs/heads/{body['head']}").strip() if self.bare
               else "f" * 40)
        self.prs[n] = {"number": n, "html_url": self._url(n), "state": "open",
                       "title": body["title"], "body": body["body"],
                       "head": {"ref": body["head"], "sha": sha}, "base": {"ref": body["base"]}}
        return httpx.Response(201, json=self.prs[n])

    def _close_pr(self, body, req, n):
        assert body == {"state": "closed"}
        self.prs[n]["state"] = "closed"
        return httpx.Response(200, json=self.prs[n])

    def _issue_comment(self, body, req, n):
        cid = next(self._ids)
        self.issue_comments.append({"id": cid, "pr": n, "body": body["body"]})
        return httpx.Response(201, json={"id": cid, "html_url": self._url(n, f"#issuecomment-{cid}")})

    def _new_comment(self, n, review_id, path, line, text, subject="line"):
        cid = next(self._ids)
        self.comments[cid] = {"id": cid, "pull_request_review_id": review_id, "path": path,
                              "line": line, "body": text, "subject_type": subject,
                              "html_url": self._url(n, f"#discussion_r{cid}"), "pr": n}
        self.threads[f"PRRT_{cid}"] = {"id": f"PRRT_{cid}", "isResolved": False, "pr": n,
                                       "comments": [cid]}
        return self.comments[cid]

    def _create_review(self, body, req, n):
        assert body["event"] == "COMMENT" and body["body"]
        files = self._files_of(n)
        for c in body["comments"]:
            if c.get("path") not in files or c.get("line") not in _lines_in(files[c["path"]]):
                return httpx.Response(422, json={"message": "Unprocessable Entity",
                                                 "errors": ["Line could not be resolved"]})
        rid = next(self._ids)
        self.reviews[rid] = {"id": rid, "pr": n, "body": body["body"],
                             "commit_id": body["commit_id"], "comments": body["comments"]}
        for c in body["comments"]:
            self._new_comment(n, rid, c["path"], c["line"], c["body"])
        return httpx.Response(200, json={"id": rid, "state": "COMMENTED",
                                         "html_url": self._url(n, f"#pullrequestreview-{rid}")})

    def _review_comments(self, body, req, n, rid):
        return httpx.Response(200, json=[{k: c[k] for k in ("id", "path", "line", "body", "html_url")}
                                         for c in self.comments.values()
                                         if c["pull_request_review_id"] == rid])

    def _file_comment(self, body, req, n):
        assert body.get("subject_type") == "file" and body.get("commit_id")
        if body["path"] not in self._files_of(n):
            return httpx.Response(422, json={"message": "Unprocessable Entity"})
        return httpx.Response(201, json=self._new_comment(n, None, body["path"], None,
                                                          body["body"], "file"))

    def _reply(self, body, req, n, cid):
        thread = next(t for t in self.threads.values() if t["comments"][0] == cid)
        rid = next(self._ids)
        self.comments[rid] = {"id": rid, "pull_request_review_id": None, "body": body["body"],
                              "html_url": self._url(n, f"#discussion_r{rid}"), "pr": n,
                              "in_reply_to": cid}
        thread["comments"].append(rid)
        return httpx.Response(201, json=self.comments[rid])

    def _threads(self, body, req):
        n = body["variables"]["number"]
        nodes = [{"id": t["id"], "isResolved": t["isResolved"],
                  "comments": {"nodes": [{"databaseId": t["comments"][0]}]}}
                 for t in self.threads.values() if t["pr"] == n]
        return httpx.Response(200, json={"data": {"repository": {"pullRequest": {"reviewThreads": {
            "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}}})

    def _resolve(self, body, req):
        t = self.threads[body["variables"]["id"]]
        t["isResolved"] = True
        return httpx.Response(200, json={"data": {"resolveReviewThread": {
            "thread": {"id": t["id"], "isResolved": True}}}})


def _sync(db, bus, fake, clock, connected=None):
    db.insert("runs", id="r1", status="running", push_failing=0)
    db.insert("tasks", run_id="r1", id=1, title="t", kind="feature", goal="g", status="reviewing")
    fake.clock = clock  # calls are stamped with the clock the throttle sleeps on
    client = GitHubClient(TOKEN, transport=httpx.MockTransport(fake))
    return PrSync(client, db, bus, "r1", REPO, "me", clock=clock, sleep=clock.sleep,
                  connected=connected)


def _utask():
    return PlanTask(id=1, title="t", kind="feature", goal="g", acceptance=["AC-1"],
                    contract_items=[], files=[], tests_to_add=[])


def _sync_events(db):
    return [dict(e, payload=json.loads(e["payload_json"])) for e in db.query(
        "SELECT * FROM events WHERE type='github.sync_failed' ORDER BY id")]


# ------------------------------------------------------------------ units

def test_remote_branch_names():
    assert remote_branch_name("r-20261212-100000-ab12", 3, 1) == "autominds/r-20261212-100000-ab12/task-3"
    assert remote_branch_name("r-1", 3, 2) == "autominds/r-1/task-3-a2"
    assert remote_branch_name("r-1", 12, 5) == "autominds/r-1/task-12-a5"


def test_diff_lines():
    patch = ("@@ -1,3 +1,4 @@\n"
             " a\n"
             "-b\n"
             "+B\n"
             "+B2\n"
             " c\n"
             "@@ -10,2 +11,2 @@ def f():\n"
             " x\n"
             "-y\n"
             "+Y\n"
             "\\ No newline at end of file\n")
    assert diff_lines(patch) == {1, 2, 3, 4, 11, 12}
    assert diff_lines("@@ -0,0 +1,2 @@\n+one\n+two") == {1, 2}  # a new file
    assert diff_lines("@@ -1,2 +0,0 @@\n-gone\n-too") == set()  # a deleted file
    assert diff_lines("") == set() and diff_lines("Binary files differ") == set()


def test_review_placement(db, bus):
    fake, clock = FakeGitHubPRs(), FakeClock()
    sync = _sync(db, bus, fake, clock)
    pr = sync.ensure_pr(_utask(), 1, "main", "body")
    assert pr == PrRef(number=1, url="https://github.com/me/calc/pull/1",
                       head_branch="autominds/r1/task-1")
    fake.files[1] = [{"filename": "a.py", "patch": "@@ -1,2 +1,3 @@\n x\n+y\n z"},
                     {"filename": "c.bin", "status": "added"}]  # no patch: a binary file
    store = ThreadStore(db, "r1")
    threads = store.add_items(1, 0, 1, [
        ReviewItem(severity="must", file="a.py", line=2, text="inline"),
        ReviewItem(severity="must", file="a.py", line=40, text="far line"),
        ReviewItem(severity="should", file="./a.py", text="whole file"),
        ReviewItem(severity="should", file="b.py", line=3, text="other file"),
        ReviewItem(severity="should", text="general"),
        ReviewItem(severity="must", file="c.bin", line=1, text="binary")])
    sync.post_review(pr, "abc123", threads, "two things")
    (review,) = fake.by_label("create_review")
    assert review["json"]["commit_id"] == "abc123" and review["json"]["event"] == "COMMENT"
    assert review["json"]["comments"] == [{"path": "a.py", "line": 2, "side": "RIGHT",
                                           "body": "**AutoMinds reviewer** (must): inline"}]
    body = review["json"]["body"]
    assert body.startswith("**AutoMinds reviewer**: two things")
    assert "- **AutoMinds reviewer** (should): other file (`b.py:3`)" in body
    assert "- **AutoMinds reviewer** (should): general" in body
    assert not any(t in body for t in ("inline", "far line", "whole file", "binary"))
    files = fake.by_label("file_comment")
    assert [(c["json"]["path"], c["json"]["body"], c["json"]["subject_type"], c["json"]["commit_id"])
            for c in files] == [
        ("a.py", "**AutoMinds reviewer** (must): far line", "file", "abc123"),
        ("c.bin", "**AutoMinds reviewer** (must): binary", "file", "abc123"),
        ("a.py", "**AutoMinds reviewer** (should): whole file", "file", "abc123")]
    got = {t.text: t for t in store.threads(1)}
    for text in ("inline", "far line", "whole file", "binary"):
        t = got[text]
        assert t.gh_comment_id in fake.comments and t.gh_thread_id == f"PRRT_{t.gh_comment_id}"
        assert t.gh_url == fake.comments[t.gh_comment_id]["html_url"]
    assert fake.comments[got["inline"].gh_comment_id]["path"] == "a.py"
    review_url = "https://github.com/me/calc/pull/1#pullrequestreview-" + str(next(iter(fake.reviews)))
    for text in ("other file", "general"):
        assert (got[text].gh_comment_id, got[text].gh_thread_id, got[text].gh_url) == (
            None, None, review_url)
    assert _sync_events(db) == []


def test_review_422_retries_as_body(db, bus):
    """Review Focus 4: GitHub rejects the whole review for one bad line; one retry puts every
    comment in the review body, and the threads are still recorded."""
    fake, clock = FakeGitHubPRs(), FakeClock()
    sync = _sync(db, bus, fake, clock)
    pr = sync.ensure_pr(_utask(), 1, "main", "body")
    fake.files[1] = [{"filename": "a.py", "patch": "@@ -1,2 +1,3 @@\n x\n+y\n z"}]
    fake.faults["create_review"] = [httpx.Response(422, json={
        "message": "Unprocessable Entity", "errors": ["pull_request_review_thread.line is invalid"]})]
    store = ThreadStore(db, "r1")
    threads = store.add_items(1, 0, 1, [
        ReviewItem(severity="must", file="a.py", line=2, text="inline"),
        ReviewItem(severity="should", file="a.py", line=99, text="file level"),
        ReviewItem(severity="should", text="general")])
    sync.post_review(pr, "abc123", threads, "")
    first, second = fake.by_label("create_review")
    assert len(first["json"]["comments"]) == 1 and second["json"]["comments"] == []
    body = second["json"]["body"]
    assert body.startswith("**AutoMinds reviewer**")
    assert body.splitlines()[2:] == ["- **AutoMinds reviewer** (must): inline (`a.py:2`)",
                                     "- **AutoMinds reviewer** (should): file level (`a.py:99`)",
                                     "- **AutoMinds reviewer** (should): general"]
    assert fake.by_label("file_comment") == []
    (rid,) = fake.reviews
    got = store.threads(1)
    assert [(t.status, t.gh_url, t.gh_comment_id) for t in got] == [
        ("open", f"https://github.com/me/calc/pull/1#pullrequestreview-{rid}", None)] * 3
    assert _sync_events(db) == []
    # a reply to a thread that lives in the review body: a PR comment quoting the item
    reply = store.add_reply(got[0].id, "developer", 2, "done", "fixed")
    sync.post_reply(PrRef(1, pr.url, pr.head_branch, head_sha="0123456789ab"), got[0], reply)
    (comment,) = fake.issue_comments
    assert comment["body"].startswith("**AutoMinds developer** (fixed): done\n\nfixed in 0123456\n\n> ")
    assert "> **AutoMinds reviewer** (must): inline" in comment["body"]


def test_throttle_one_per_second(db, bus):
    fake, clock = FakeGitHubPRs(), FakeClock()
    sync = _sync(db, bus, fake, clock)
    pr = sync.ensure_pr(_utask(), 1, "main", "body")
    fake.files[1] = [{"filename": "a.py", "patch": "@@ -0,0 +1,5 @@\n+1\n+2\n+3\n+4\n+5"}]
    store = ThreadStore(db, "r1")
    threads = store.add_items(1, 0, 1, [ReviewItem(severity="must", file="a.py", line=n, text=f"t{n}")
                                        for n in range(1, 5)])
    sync.post_review(pr, "abc", threads, "s")
    threads = store.threads(1)
    for t in threads:
        sync.post_reply(pr, t, store.add_reply(t.id, "developer", 2, "ok", "fixed"))
    for t in threads[:2]:
        sync.resolve(pr, t)
    times = [c["t"] for c in fake.mutations()]
    assert len(times) == 1 + 1 + 4 + 2  # PR, review, 4 replies, 2 resolves
    assert all(b - a >= 1.0 for a, b in itertools.pairwise(times)), times
    assert len(clock.slept) == len(times) - 1 and all(0 < s <= 1.0 for s in clock.slept)
    reads = [c for c in fake.calls if c["label"] in ("find_pr", "pr_files", "review_comments",
                                                    "threads")]
    assert reads  # reads are not throttled: no sleep before them
    assert sum(1 for t in fake.threads.values() if t["isResolved"]) == 2


def test_flush_retries_at_most_three_times(db, bus):
    fake, clock = FakeGitHubPRs(), FakeClock()
    sync = _sync(db, bus, fake, clock)
    pr = sync.ensure_pr(_utask(), 1, "main", "body")
    store = ThreadStore(db, "r1")
    (t,) = store.add_items(1, 0, 1, [ReviewItem(severity="must", text="general")])
    fake.always["issue_comment"] = httpx.Response(500, json={"message": "boom"})
    sync.post_reply(pr, t, store.add_reply(t.id, "developer", 2, "ok", "fixed"))
    for _ in range(6):
        sync.flush()
    assert len(fake.by_label("issue_comment")) == 4  # the call, then 3 retries
    events = _sync_events(db)
    assert [e["payload"]["tries"] for e in events] == [1, 2, 3, 4]
    assert [e["payload"]["gave_up"] for e in events] == [False, False, False, True]
    assert all(e["summary"] == "GitHub sync failed: post a reply" and e["task_id"] == 1
               and TOKEN not in e["payload_json"] for e in events)
    # a rate limit defers: nothing is called again before Retry-After has passed
    del fake.always["issue_comment"]
    fake.faults["issue_comment"] = [httpx.Response(
        403, headers={"retry-after": "30"}, json={"message": "You have exceeded a secondary rate limit"})]
    sync.post_reply(pr, t, store.add_reply(t.id, "developer", 3, "ok", "fixed"))
    n = len(fake.calls)
    sync.post_reply(pr, t, store.add_reply(t.id, "developer", 3, "again", "fixed"))
    sync.flush()
    assert len(fake.calls) == n  # deferred, not called
    clock.t += 31
    sync.flush()
    assert [c["json"]["body"].split("\n")[0] for c in fake.by_label("issue_comment")[-2:]] == [
        "**AutoMinds developer** (fixed): ok", "**AutoMinds developer** (fixed): again"]


def test_rate_limit_wait_keeps_its_retry_after(db, bus):
    """A PR asked for while a rate limit's wait is active fails with the time remaining, so the
    wait is not stretched: GitHub is asked again as soon as the first Retry-After has passed."""
    fake, clock = FakeGitHubPRs(), FakeClock()
    sync = _sync(db, bus, fake, clock)
    fake.faults["create_pr"] = [httpx.Response(429, headers={"retry-after": "30"},
                                               json={"message": "slow down"})]
    assert sync.ensure_pr(_utask(), 1, "main", "body") is None  # t=1000: wait until 1030
    calls = len(fake.calls)
    clock.t += 20
    assert sync.ensure_pr(_utask(), 1, "main", "body") is None  # still waiting: no call
    assert len(fake.calls) == calls
    clock.t += 11  # 1031
    pr = sync.ensure_pr(_utask(), 1, "main", "body")
    assert pr is not None and pr.number == 1


def _inline_pair(db, bus, comments):
    """Two inline threads posted as one review; `comments(list) -> list` edits what GitHub
    returns for the review's comments."""
    fake, clock = FakeGitHubPRs(), FakeClock()
    sync = _sync(db, bus, fake, clock)
    pr = sync.ensure_pr(_utask(), 1, "main", "body")
    fake.files[1] = [{"filename": "a.py", "patch": "@@ -0,0 +1,3 @@\n+1\n+2\n+3"}]
    real = fake._review_comments
    fake._review_comments = lambda body, req, n, rid: httpx.Response(
        200, json=comments(real(body, req, n, rid).json()))
    store = ThreadStore(db, "r1")
    threads = store.add_items(1, 0, 1, [ReviewItem(severity="must", file="a.py", line=1, text="one"),
                                        ReviewItem(severity="must", file="a.py", line=2, text="two")])
    sync.post_review(pr, "abc", threads, "s")
    return fake, {t.text: t for t in store.threads(1)}


def test_inline_comment_matched_by_line_when_github_changes_the_body(db, bus):
    fake, got = _inline_pair(db, bus, lambda cs: [dict(c, body=c["body"].replace("**", ""))
                                                  for c in reversed(cs)])
    for text, line in (("one", 1), ("two", 2)):
        t = got[text]
        assert fake.comments[t.gh_comment_id]["line"] == line
        assert t.gh_thread_id == f"PRRT_{t.gh_comment_id}"
    assert _sync_events(db) == []


def test_inline_comment_not_found_is_a_visible_sync_failure(db, bus):
    fake, got = _inline_pair(db, bus, lambda cs: [c for c in cs if c["line"] != 2])
    assert got["one"].gh_comment_id is not None and got["two"].gh_comment_id is None
    (event,) = _sync_events(db)
    assert event["payload"]["op"] == "match the review's comments" and event["task_id"] == 1
    assert "1 inline comment" in event["payload"]["error"]
    assert len(fake.by_label("create_review")) == 1  # the review itself is not posted again


def test_permission_error_stops_github_for_the_run(db, bus):
    """A 403 that is not a rate limit (the token may not write here) counts as an outage for the
    run: one github.sync_failed, then no GitHub call at all."""
    fake, clock = FakeGitHubPRs(), FakeClock()
    sync = _sync(db, bus, fake, clock)
    pr = sync.ensure_pr(_utask(), 1, "main", "body")
    fake.always["issue_comment"] = httpx.Response(
        403, json={"message": "Resource not accessible by personal access token"})
    store = ThreadStore(db, "r1")
    (t,) = store.add_items(1, 0, 1, [ReviewItem(severity="must", text="general")])
    sync.post_reply(pr, t, store.add_reply(t.id, "developer", 2, "ok", "fixed"))
    calls = len(fake.calls)
    for round_no in (3, 4, 5):
        clock.t += 100
        sync.flush()
        sync.post_reply(pr, t, store.add_reply(t.id, "developer", round_no, "ok", "fixed"))
        sync.resolve(pr, t)
    assert sync.ensure_pr(_utask(), 2, "main", "body") is None  # a new attempt's PR: no call
    assert len(fake.calls) == calls
    (event,) = _sync_events(db)
    assert event["payload"]["op"] == "post a reply" and event["payload"]["stopped"] is True


def test_disconnected_sync_makes_no_call(db, bus):
    fake, clock = FakeGitHubPRs(), FakeClock()
    sync = _sync(db, bus, fake, clock, connected=lambda: False)
    assert sync.ensure_pr(_utask(), 1, "main", "body") is None  # push OK, token gone at PR open
    store = ThreadStore(db, "r1")
    (t,) = store.add_items(1, 0, 1, [ReviewItem(severity="must", file="a.py", line=1, text="x")])
    pr = PrRef(1, "https://github.com/me/calc/pull/1", "autominds/r1/task-1")
    sync.post_review(pr, "abc", [t], "s")
    sync.post_reply(pr, t, store.add_reply(t.id, "developer", 2, "ok", "fixed"))
    sync.resolve(pr, t)
    sync.flush()
    assert fake.calls == []
    assert {e["payload"]["error"] for e in _sync_events(db)} == {"GitHub is not connected"}


# ------------------------------------------------------------------ orchestrator

@pytest.fixture
def gh_env(orch_env):
    env = orch_env
    env.cfg.factory.review_threads = True
    save_connection(env.cfg.factory.data_dir, TOKEN, {"login": "me"}, "token", "repo")
    env.clock = FakeClock()
    env.gh = FakeGitHubPRs(bare=env.remote, clock=env.clock)
    env.orch.github_transport = httpx.MockTransport(env.gh)
    env.orch.github_clock, env.orch.github_sleep = env.clock, env.clock.sleep
    # the run may push task branches (the opt-in confirmed at run creation) and a person approved
    # the push of its target, so the merged PRs reach GitHub
    env.cfg.factory.push = True
    pushes_approved(env)

    def run(plan, script, reviews, developer=(), options=None, github_repo=REPO):
        env.hands.script.update(script)
        env.llm.script.update({"scout": ["repo context"], "analyst": [_spec(plan)],
                               "planner": [plan], "reviewer": list(reviews),
                               "developer": list(developer)})
        rid = env.orch.create_run("extend calc", str(env.remote), github_repo=github_repo,
                                  options=options or RunOptions(github_review=True))
        env.orch.start(rid)
        return rid, env.orch.wait(rid, timeout_s=TIMEOUT)

    env.gh_run = run
    return env


def _cmds(env, rid):
    return [r["cmd"] for r in env.db.query("SELECT cmd FROM tool_commands WHERE run_id=? ORDER BY id",
                                           (rid,))]


def _decisions(env, rid):
    return [e["summary"] for e in _events(env, rid, "decision")]


def _assert_no_token(env, rid):
    """Neither the token nor git's base64 header value is in an event, a command, an artifact
    or anything sent to GitHub (PR bodies, reviews, comments, queries)."""
    texts = []
    for row in env.db.query("SELECT summary, payload_json FROM events WHERE run_id=?", (rid,)):
        texts.append((row["summary"] or "") + (row["payload_json"] or ""))
    for row in env.db.query("SELECT cmd, output_tail FROM tool_commands WHERE run_id=?", (rid,)):
        texts.append((row["cmd"] or "") + (row["output_tail"] or ""))
    texts += [json.dumps([c["json"], c["params"], c["path"]]) for c in env.gh.calls]
    arts = env.cfg.factory.runs_dir / rid / "artifacts"
    texts += [f.read_text(errors="replace") for f in arts.rglob("*") if f.is_file()]
    assert texts and env.gh.calls
    for text in texts:
        assert TOKEN not in text and B64_HEADER not in text


def test_full_pr_flow(gh_env):
    env = gh_env
    rid, status = env.gh_run(_plan(_task(1)), {(1, 0): MUL, (1, 1): MUL2},
                             reviews=[TWO_MUSTS_LINED, RESOLVE_BOTH], developer=[FIXED_BOTH])
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    head = f"autominds/{rid}/task-1"
    task = _tasks(env, rid)[1]
    assert task["status"] == "merged"
    # pushed fast-forward each round: one commit per round, the second on top of the first
    pushes = [c for c in _cmds(env, rid) if " push " in c and head in c]
    assert len(pushes) == 2 and all(c.endswith(f" push origin autominds/task-1:refs/heads/{head}")
                                    for c in pushes)
    commits = [r["sha"] for r in env.db.query(
        "SELECT sha FROM commits WHERE run_id=? AND branch='autominds/task-1' ORDER BY id", (rid,))]
    assert len(commits) == 2
    _git(env.remote, "merge-base", "--is-ancestor", commits[0], commits[1])
    assert _git(env.remote, "rev-parse", f"refs/heads/{head}").strip() == commits[1]
    # one PR, the exact title, stored on the task
    (pr,) = env.gh.prs.values()
    assert pr["title"] == "AutoMinds: task 1 — task 1"
    assert (pr["head"]["ref"], pr["base"]["ref"]) == (head, "main")
    assert "goal 1" in pr["body"] and "AC-1" in pr["body"] and rid in pr["body"]
    assert (task["pr_number"], task["pr_url"], task["remote_branch"]) == (1, pr["html_url"], head)
    api = TaskSchema.model_validate(task)
    assert (api.pr_number, api.pr_url) == (1, pr["html_url"])
    # the review: the lined item inline, the other in the body
    (review,) = env.gh.by_label("create_review")
    assert review["json"]["commit_id"] == commits[0]
    assert review["json"]["comments"] == [{"path": "calc/mul.py", "line": 1, "side": "RIGHT",
                                           "body": "**AutoMinds reviewer** (must): rename mul to multiply"}]
    assert "- **AutoMinds reviewer** (must): add a docstring" in review["json"]["body"]
    t1, t2 = ThreadStore(env.db, rid).threads(1)
    assert t1.gh_comment_id is not None and t1.gh_thread_id == f"PRRT_{t1.gh_comment_id}"
    # developer replies: the exact prefix, citing the pushed round-2 commit
    (reply,) = env.gh.by_label("reply")
    assert reply["path"].endswith(f"/comments/{t1.gh_comment_id}/replies")
    assert reply["json"]["body"] == ("**AutoMinds developer** (fixed): renamed to multiply\n\n"
                                     f"fixed in {commits[1][:7]}")
    (issue,) = env.gh.issue_comments
    assert issue["body"].startswith("**AutoMinds developer** (fixed): docstring added\n\n"
                                    f"fixed in {commits[1][:7]}")
    assert t1.replies[0].gh_url and t2.replies[0].gh_url
    # accepted threads resolved via GraphQL
    (resolve,) = env.gh.by_label("resolve")
    assert resolve["json"]["variables"] == {"id": t1.gh_thread_id}
    assert env.gh.threads[t1.gh_thread_id]["isResolved"] is True
    # merged locally (--no-ff) and the target pushed: the PR head is on main, so GitHub marks it
    assert any("merge --no-ff" in c for c in _cmds(env, rid))
    main = _git(env.remote, "rev-parse", "refs/heads/main").strip()
    assert _git(env.remote, "rev-list", "--parents", "-n", "1", main).split()[2] == commits[1]
    assert env.gh.by_label("close_pr") == []
    report = (env.cfg.factory.runs_dir / rid / "artifacts" / "REPORT.md").read_text()
    assert "## Pull requests" in report and f"[#1]({pr['html_url']})" in report
    assert not [e for e in _events(env, rid, "github.sync_failed")]
    _assert_no_token(env, rid)


def _supersede_run(env):
    env.hands.raise_on.add((1, 1))  # round 2's hands fail: a fresh branch from the target
    return env.gh_run(_plan(_task(1)), {(1, 0): MUL, (1, 2): MUL},
                      reviews=[TWO_MUSTS_LINED, APPROVE])


def test_new_attempt_new_branch_and_supersede(gh_env):
    env = gh_env
    rid, status = _supersede_run(env)
    assert status == "done"
    first, second = env.gh.prs[1], env.gh.prs[2]
    assert first["head"]["ref"] == f"autominds/{rid}/task-1"
    assert second["head"]["ref"] == f"autominds/{rid}/task-1-a2"
    assert first["state"] == "closed" and second["state"] == "open"
    assert [(c["pr"], c["body"]) for c in env.gh.issue_comments] == [
        (1, SUPERSEDED.format(m=2))]
    task = _tasks(env, rid)[1]
    assert task["status"] == "merged"
    assert (task["pr_number"], task["remote_branch"]) == (2, f"autominds/{rid}/task-1-a2")
    # the fresh attempt's PR has no review comments: its conversation starts clean
    assert [r["pr"] for r in env.gh.reviews.values()] == [1]


def test_gate_failure_keeps_branch_and_pr(gh_env):
    """A failed gate on the same branch keeps its remote branch and PR: no new PR, nothing
    superseded, the next push is a fast-forward."""
    env = gh_env
    rid, status = env.gh_run(_plan(_task(1)), {(1, 0): MUL, (1, 1): BROKEN_ADD, (1, 2): GOOD_ADD},
                             reviews=[TWO_MUSTS_LINED, RESOLVE_BOTH], developer=[FIXED_BOTH])
    assert status == "done"
    assert list(env.gh.prs) == [1] and env.gh.by_label("close_pr") == []
    assert _tasks(env, rid)[1]["status"] == "merged"
    assert len(env.gh.by_label("reply")) == 1
    assert env.gh.threads[ThreadStore(env.db, rid).threads(1)[0].gh_thread_id]["isResolved"]


def test_review_mode_stacks_and_never_merges(gh_env):
    env = gh_env
    before = _git(env.remote, "rev-parse", "refs/heads/main").strip()
    plan = _plan(_task(1, files=("calc/mul.py",)), _task(2, files=("calc/sub.py",)))
    rid, status = env.gh_run(plan, {(1, 0): MUL, (2, 0): SUB}, reviews=[APPROVE, APPROVE],
                             options=RunOptions(github_review=True, stop_after="review", push=True))
    assert status == "done"
    tasks = _tasks(env, rid)
    assert [tasks[i]["status"] for i in (1, 2)] == ["reviewed", "reviewed"]
    one, two = env.gh.prs[1], env.gh.prs[2]
    assert (one["head"]["ref"], one["base"]["ref"]) == (f"autominds/{rid}/task-1", "main")
    assert (two["head"]["ref"], two["base"]["ref"]) == (f"autominds/{rid}/task-2",
                                                        f"autominds/{rid}/task-1")
    assert one["state"] == two["state"] == "open"
    assert _git(env.remote, "rev-parse", "refs/heads/main").strip() == before
    cmds = _cmds(env, rid)
    assert not any("merge --no-ff" in c or c.endswith("push origin main") for c in cmds)
    # the stack: task 2's branch holds task 1's commit
    _git(env.remote, "merge-base", "--is-ancestor", f"refs/heads/autominds/{rid}/task-1",
         f"refs/heads/autominds/{rid}/task-2")


def test_github_failures_never_fail_the_task(gh_env):
    env = gh_env
    real = env.hands.run

    def hands(*a, **kw):  # each hands run takes a while: a rate limit's wait has passed
        env.clock.t += 100
        return real(*a, **kw)

    env.hands.run = hands
    env.gh.faults = {
        "create_review": ["timeout"],
        "reply": [httpx.Response(500, json={"message": "Server Error"})],
        "resolve": [httpx.Response(403, headers={"retry-after": "30"},
                                   json={"message": "You have exceeded a secondary rate limit"})]}

    def create_pr(body, req):  # task 2's PR cannot be created
        if "task-2" in body["head"]:
            return httpx.Response(502, json={"message": "Bad Gateway"})
        return FakeGitHubPRs._create_pr(env.gh, body, req)

    env.gh._create_pr = create_pr
    plan = _plan(_task(1, files=("calc/mul.py",)), _task(2, files=("calc/sub.py",)))
    rid, status = env.gh_run(plan, {(1, 0): MUL, (1, 1): MUL2, (2, 0): SUB},
                             reviews=[TWO_MUSTS_LINED, RESOLVE_BOTH, APPROVE],
                             developer=[FIXED_BOTH])
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    tasks = _tasks(env, rid)
    assert [tasks[i]["status"] for i in (1, 2)] == ["merged", "merged"]
    failed = _events(env, rid, "github.sync_failed")
    assert {e["payload"]["op"] for e in failed} == {
        "post the review", "post a reply", "resolve a thread", "open the pull request"}
    assert all(e["summary"].startswith("GitHub sync failed: ") for e in failed)
    assert [(d["summary"], d["task_id"]) for d in _events(env, rid, "decision")
            if d["summary"] == "GitHub unavailable — reviewed locally"] == [
        ("GitHub unavailable — reviewed locally", 2)]
    assert tasks[2]["pr_number"] is None
    # everything deferred was retried at a later round boundary and landed
    t1, _t2 = ThreadStore(env.db, rid).threads(1)
    assert t1.gh_thread_id and env.gh.threads[t1.gh_thread_id]["isResolved"]
    assert len(env.gh.by_label("create_review")) == 2 and len(env.gh.by_label("reply")) == 2
    assert [c["body"].split("\n")[0] for c in env.gh.issue_comments] == [
        "**AutoMinds developer** (fixed): docstring added"]
    assert len(env.gh.by_label("resolve")) == 2
    _assert_no_token(env, rid)


def test_disconnect_mid_run_falls_back(gh_env, monkeypatch):
    """Review Focus 3: the token is removed mid-run. Pushes fail as today (push_failing), the PR
    sync records failures, and the tasks still complete locally."""
    env = gh_env
    monkeypatch.setattr(env.orch, "_idle", lambda ctx, s: None)  # no waits between final pushes
    real = env.orch._developer_replies
    moved = env.tmp / "remote-gone.git"

    at_disconnect = []

    def replies(ctx, tr, *a):
        if tr.task.id == 1 and tr.rounds == 1:  # task 1, round 2: after the push, disconnect
            delete_connection(env.cfg.factory.data_dir)
            at_disconnect.append(len(env.gh.calls))
            env.remote.rename(moved)  # and the remote now rejects every push
        return real(ctx, tr, *a)

    env.orch._developer_replies = replies
    plan = _plan(_task(1, files=("calc/mul.py",)), _task(2, files=("calc/sub.py",)))
    rid, status = env.gh_run(plan, {(1, 0): MUL, (1, 1): MUL2, (2, 0): SUB},
                             reviews=[TWO_MUSTS_LINED, RESOLVE_BOTH, APPROVE],
                             developer=[FIXED_BOTH])
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    tasks = _tasks(env, rid)
    assert [tasks[i]["status"] for i in (1, 2)] == ["merged", "merged"]
    assert env.db.one("SELECT push_failing FROM runs WHERE id=?", (rid,))["push_failing"] == 1
    assert _events(env, rid, "git.push_failed")
    failed = _events(env, rid, "github.sync_failed")
    assert failed and all(e["payload"]["error"] == "GitHub is not connected" for e in failed)
    assert "post a reply" in {e["payload"]["op"] for e in failed}
    assert ("GitHub unavailable — reviewed locally", 2) in [
        (d["summary"], d["task_id"]) for d in _events(env, rid, "decision")]
    assert env.gh.by_label("reply") == [] and env.gh.by_label("resolve") == []
    assert list(env.gh.prs) == [1]
    assert at_disconnect and len(env.gh.calls) == at_disconnect[0]  # no GitHub call of any kind
    _assert_no_token(env, rid)


def test_never_force_push(gh_env):
    env = gh_env
    rid, status = _supersede_run(env)
    assert status == "done"
    pushes = [c for c in _cmds(env, rid) if " push " in c]
    assert len(pushes) >= 3  # two PR branches and the target
    for cmd in pushes:
        assert "--force" not in cmd and " -f" not in cmd and "+" not in cmd.split(" push ")[1], cmd


# the simulated crash kills the run thread, which pytest reports as an unhandled thread exception
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_resume_after_pushed_pr_closes_the_stale_pr(gh_env):
    """A crash after the task's PR was pushed: the resumed round starts on a fresh branch with
    the same remote name, so its fast-forward push is rejected. Nothing is forced: the stale PR
    is closed with the exact text, the task row forgets it, and the task is reviewed locally
    and merges."""
    env = gh_env
    env.hands.crash_on.add((1, 1))  # round 2's hands: the run thread dies
    rid, status = env.gh_run(_plan(_task(1)), {(1, 0): MUL, (1, 1): MUL2},
                             reviews=[TWO_MUSTS_LINED, RESOLVE_BOTH], developer=[FIXED_BOTH])
    assert status == "failed"
    head = f"autominds/{rid}/task-1"
    assert _tasks(env, rid)[1]["pr_number"] == 1 and env.gh.prs[1]["state"] == "open"
    env.hands.crash_on.clear()
    env.orch.resume(rid)
    assert env.orch.wait(rid, timeout_s=TIMEOUT) == "done"
    task = _tasks(env, rid)[1]
    assert task["status"] == "merged"
    # forgotten: a later stacked PR (review mode) bases on the target, not the stale branch
    assert (task["pr_number"], task["pr_url"], task["remote_branch"]) == (None, None, None)
    pushes = [c for c in _cmds(env, rid) if c.endswith(f":refs/heads/{head}")]
    assert len(pushes) == 2  # the first round's, then the rejected one: never forced
    assert all("--force" not in c and "+" not in c.split(" push ")[1] for c in pushes)
    assert list(env.gh.prs) == [1] and env.gh.prs[1]["state"] == "closed"
    assert [(c["pr"], c["body"]) for c in env.gh.issue_comments] == [(1, CLOSED_RESTART)]
    (closed,) = [d for d in _events(env, rid, "decision") if d["summary"] == RESTARTED]
    assert closed["task_id"] == 1 and closed["payload"]["pr_number"] == 1
    assert "non-fast-forward" in closed["payload"]["output"]
    assert GH_LOCAL not in _decisions(env, rid)
    # the conversation went on locally: no reply or resolve after the restart
    assert env.gh.by_label("reply") == [] and env.gh.by_label("resolve") == []
    assert [t.status for t in ThreadStore(env.db, rid).threads(1)] == ["resolved", "resolved"]
    report = (env.cfg.factory.runs_dir / rid / "artifacts" / "REPORT.md").read_text()
    assert "## Pull requests" not in report and "/pull/1" not in report
    _assert_no_token(env, rid)


def test_local_fallback_decision_carries_the_push_output_redacted(gh_env):
    env = gh_env
    fake = "gho_" + "Z9" * 18  # token-shaped, built at run time
    hook = env.remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nwhile read old new ref; do\n  case \"$ref\" in refs/heads/autominds/*)\n"
                    f"    echo 'protected branch, ask {fake}'; exit 1;;\n  esac\ndone\n")
    hook.chmod(0o755)
    rid, status = env.gh_run(_plan(_task(1)), {(1, 0): MUL}, reviews=[APPROVE])
    assert status == "done" and _tasks(env, rid)[1]["status"] == "merged"
    (local,) = [d for d in _events(env, rid, "decision") if d["summary"] == GH_LOCAL]
    assert local["payload"]["reason"] == "push failed"
    assert "protected branch, ask [redacted]" in local["payload"]["output"]
    assert fake not in local["payload_json"]
    assert env.gh.calls == []


def test_github_setup_error_reviews_locally(gh_env, monkeypatch):
    """Building the run's GitHub mirror fails: one decision, a local review, the run goes on."""
    env = gh_env

    def broken(*a, **kw):
        raise RuntimeError("cannot build the GitHub client")

    monkeypatch.setattr(orch_mod, "PrSync", broken)
    rid, status = env.gh_run(_plan(_task(1)), {(1, 0): MUL}, reviews=[APPROVE])
    assert status == "done", env.db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]
    assert _tasks(env, rid)[1]["status"] == "merged"
    setup = [d for d in _events(env, rid, "decision")
             if d["summary"] == "GitHub review off: setup failed"]
    assert len(setup) == 1 and "cannot build the GitHub client" in setup[0]["payload"]["error"]
    assert env.gh.calls == [] and not [c for c in _cmds(env, rid) if ":refs/heads/" in c]


def test_github_review_off_with_token_and_repo_makes_no_github_calls(gh_env):
    """Review on GitHub unticked, but connected, a GitHub repo and review threads on: a full
    conversation run (two rounds, replies, resolved threads) never calls GitHub."""
    env = gh_env
    rid, status = env.gh_run(_plan(_task(1)), {(1, 0): MUL, (1, 1): MUL2},
                             reviews=[TWO_MUSTS_LINED, RESOLVE_BOTH], developer=[FIXED_BOTH],
                             options=RunOptions())
    assert status == "done" and _tasks(env, rid)[1]["status"] == "merged"
    assert [t.status for t in ThreadStore(env.db, rid).threads(1)] == ["resolved", "resolved"]
    assert env.gh.calls == []
    assert not [c for c in _cmds(env, rid) if ":refs/heads/" in c]
    assert not [d for d in _decisions(env, rid) if "GitHub" in d]


def test_run_git_pins_the_run_repo(gh_env, monkeypatch):
    """Every Git of a run (the orchestrator's and the merge station's) knows the run's repo URL:
    the only push URL that may get the GitHub credentials."""
    import autominds.stations.merge as merge_mod
    env = gh_env
    made = []

    def recording(base):
        class Recording(base):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                made.append((self.agent, self.expected_remote))
        return Recording

    monkeypatch.setattr(orch_mod, "Git", recording(orch_mod.Git))
    monkeypatch.setattr(merge_mod, "Git", recording(merge_mod.Git))
    rid, status = env.gh_run(_plan(_task(1)), {(1, 0): MUL}, reviews=[APPROVE])
    assert status == "done" and _tasks(env, rid)[1]["status"] == "merged"
    assert {agent for agent, _ in made} >= {"git", "merge"}
    assert {url for _, url in made} == {str(env.remote)}


def test_github_review_off_paths(gh_env):
    """No token or no review threads: one decision, and the run is the local one."""
    env = gh_env
    delete_connection(env.cfg.factory.data_dir)
    rid, status = env.gh_run(_plan(_task(1)), {(1, 0): MUL}, reviews=[APPROVE])
    assert status == "done" and _tasks(env, rid)[1]["status"] == "merged"
    assert _decisions(env, rid).count("GitHub review off: not connected") == 1
    assert env.gh.calls == [] and not [c for c in _cmds(env, rid) if ":refs/heads/" in c]

    save_connection(env.cfg.factory.data_dir, TOKEN, {"login": "me"}, "token", "repo")
    env.cfg.factory.review_threads = False
    rid2, status2 = env.gh_run(_plan(_task(1, files=("calc/sub.py",))), {(1, 0): SUB},
                               reviews=[APPROVE])
    assert status2 == "done"
    assert _decisions(env, rid2).count("GitHub review needs review threads; reviewing locally") == 1
    assert env.gh.calls == []
