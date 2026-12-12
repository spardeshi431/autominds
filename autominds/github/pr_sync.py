"""Review on GitHub: mirror a task's review conversation onto a pull request.

One PR per task branch lifetime (`remote_branch_name`): the reviewer's new comments become one PR
review (inline when the line is in the PR diff, file-level when the file is in the PR, else a
bullet in the review body), developer and reviewer replies go to their threads, and accepted
threads are resolved (GraphQL). A fresh branch gets a new PR and the one it replaces is closed as
superseded.

Every call is best-effort and never raises: a failure emits `github.sync_failed` and the
operation waits for `flush` (the orchestrator's round boundary), which retries it up to
MAX_RETRIES times. Mutations go through one throttle (at most one per second). A rate limit
defers everything until its Retry-After has passed; an outage or a rejected token defers the rest
of the round, so a dead GitHub costs at most one timeout per round. A permission error (a 403
that is not a rate limit) stops GitHub for the rest of the run after one `github.sync_failed`.
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial

from autominds.artifacts import PlanTask
from autominds.db import DB
from autominds.events import EventBus, EventType
from autominds.github.client import (
    GitHubClient,
    GitHubError,
    GitHubRateLimited,
    GitHubUnauthorized,
    GitHubUnavailable,
)
from autominds.review_threads import Reply, Thread, ThreadStore

ACTOR = "github"
MIN_INTERVAL_S = 1.0  # between two mutations
MAX_RETRIES = 3  # flush retries of one failed operation
RATE_LIMIT_WAIT_S = 60.0  # a rate limit without Retry-After
BODY_CHARS = 60_000  # GitHub takes 65 536
QUOTE_CHARS = 300
ERROR_CHARS = 500
TITLE = "AutoMinds: task {id} — {title}"
SUPERSEDED = "Superseded by #{m} — the factory restarted this task from the latest target."
CLOSED_RESTART = ("Closed — the factory restarted this task and continued locally; this branch "
                  "could not be updated without a force-push.")
REVIEWER = "**AutoMinds reviewer** ({severity}): {text}"
REVIEW_HEAD = "**AutoMinds reviewer**"
DEVELOPER = "**AutoMinds developer** ({status}): {reply}"
FOLLOW_UP = "**AutoMinds reviewer**: still open — {note}"
DEV_STATUS = {"fixed": "fixed", "wont_fix": "won't fix", "not_addressed": "not yet"}
NOT_CONNECTED = "GitHub is not connected"
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def remote_branch_name(run_id: str, task_id: int, attempt: int) -> str:
    """`autominds/<run_id>/task-<N>` for attempt 1, `…/task-<N>-a<k>` for attempt k >= 2."""
    name = f"autominds/{run_id}/task-{task_id}"
    return name if attempt <= 1 else f"{name}-a{attempt}"


def diff_lines(patch: str) -> set[int]:
    """New-file line numbers present in a unified-diff patch (added and context lines): the
    lines GitHub accepts an inline comment on."""
    lines: set[int] = set()
    new: int | None = None
    for raw in (patch or "").splitlines():
        m = _HUNK.match(raw)
        if m:
            new = int(m.group(1))
        elif new is not None and not raw.startswith(("-", "\\")):
            lines.add(new)
            new += 1
    return lines


@dataclass
class PrRef:
    number: int
    url: str
    head_branch: str
    head_sha: str | None = None  # the commit pushed last; developer replies cite it


@dataclass
class _Op:
    """One mirroring step. `run` returns True when done, False while it waits on an earlier
    step (a reply to a thread whose review is not posted yet); it raises on a GitHub failure.
    `state` keeps what already succeeded, so a retry never posts anything twice."""
    what: str
    task_id: int | None
    run: Callable[[_Op], bool]
    threads: frozenset[int] = frozenset()  # a review: the threads it posts
    tries: int = 0
    state: dict = field(default_factory=dict)


def _path(file: str) -> str:
    while file.startswith("./"):
        file = file[2:]
    return file.lstrip("/")


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clip(text: str, limit: int = BODY_CHARS) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _comment(t: Thread) -> str:
    return _clip(REVIEWER.format(severity=t.severity, text=t.text))


def _bullet(t: Thread) -> str:
    where = ""
    if t.file:
        where = f" (`{_path(t.file)}:{t.line}`)" if t.line else f" (`{_path(t.file)}`)"
    return "- " + REVIEWER.format(severity=t.severity, text=t.text.replace("\n", "\n  ")) + where


def _quote(text: str) -> str:
    return "\n".join("> " + ln for ln in _clip(text, QUOTE_CHARS).splitlines())


class PrSync:
    """The GitHub mirror of one run's review threads (runs with `github_review`)."""

    def __init__(self, client: GitHubClient, db: DB, bus: EventBus, run_id: str, full_name: str,
                 owner: str, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, *,
                 connected: Callable[[], bool] | None = None) -> None:
        self.client, self.db, self.bus, self.run_id = client, db, bus, run_id
        self.full_name, self.owner = full_name, owner
        self.clock, self.sleep = clock, sleep
        self.connected = connected  # None: always; else checked before every call
        self.store = ThreadStore(db, run_id)
        self._prs: dict[str, PrRef] = {}  # head branch -> its PR
        self._pending: list[_Op] = []
        self._unposted: set[int] = set()  # threads whose review is still to be posted
        self._last: float | None = None  # when the last mutation started
        self._blocked_until = float("-inf")  # a rate limit's Retry-After
        self._down = False  # an outage or a rejected token: the rest of the round waits
        self.stopped = False  # a permission error: no GitHub call for the rest of the run

    def close(self) -> None:
        self.client.close()

    # ---------------------------------------------------------------- the PR

    def ensure_pr(self, task: PlanTask, attempt: int, base_branch: str,
                  body: str) -> PrRef | None:
        """The PR of this attempt's branch: the one already known (this process, the task row, or
        open on GitHub), else a new one. Stores tasks.pr_number/pr_url/remote_branch and closes
        the previous attempt's PR as superseded. None (and github.sync_failed) on failure."""
        head = remote_branch_name(self.run_id, task.id, attempt)
        if head in self._prs:
            return self._prs[head]
        if self.stopped:
            return None
        try:
            row = self.db.one("SELECT pr_number, pr_url, remote_branch FROM tasks WHERE run_id=? "
                              "AND id=?", (self.run_id, task.id)) or {}
            previous = row.get("pr_number")
            if previous is not None and row.get("remote_branch") == head:
                pr = PrRef(number=previous, url=row.get("pr_url") or "", head_branch=head)
            else:
                self._check()
                if self.clock() < self._blocked_until:  # the wait left, not a new full one
                    raise GitHubRateLimited("GitHub rate limit: waiting for Retry-After",
                                            retry_after=self._blocked_until - self.clock())
                found = self.client.find_open_pr(self.full_name, self.owner, head)
                if found is None:
                    found = self._mutate(self.client.create_pr, self.full_name, head, base_branch,
                                         TITLE.format(id=task.id, title=task.title), _clip(body))
                number = _int(found.get("number"))
                if number is None:
                    raise GitHubUnavailable("GitHub returned an unreadable response")
                pr = PrRef(number=number, url=str(found.get("html_url") or ""), head_branch=head)
                self.db.update("tasks", {"run_id": self.run_id, "id": task.id},
                               pr_number=pr.number, pr_url=pr.url, remote_branch=head)
        except Exception as exc:  # noqa: BLE001 - the task goes on with local review
            self._failed("open the pull request", task.id, exc)
            return None
        self._prs[head] = pr
        if previous is not None and previous != pr.number:
            self._submit(_Op("close the superseded pull request", task.id,
                             partial(self._supersede, previous, pr.number)))
        return pr

    def _supersede(self, old: int, new: int, op: _Op) -> bool:
        return self._close(old, SUPERSEDED.format(m=new), op)

    def close_stale(self, task_id: int, number: int) -> None:
        """Close a PR whose branch could not be updated without a force-push (the task restarted
        on a fresh branch with the same remote name and goes on locally)."""
        self._submit(_Op("close the stale pull request", task_id,
                         partial(self._close, number, CLOSED_RESTART)))

    def _close(self, number: int, comment: str, op: _Op) -> bool:
        if not op.state.get("commented"):
            self._mutate(self.client.comment_issue, self.full_name, number, comment)
            op.state["commented"] = True
        self._mutate(self.client.close_pr, self.full_name, number)
        return True

    # ---------------------------------------------------------------- the conversation

    def post_review(self, pr: PrRef, commit_sha: str, threads: list[Thread], summary: str) -> None:
        """The reviewer's new threads as one PR review: inline when (file, line) is in the PR
        diff, file-level when the file is in the PR, else a bullet in the review body. A 422
        retries once with every comment in the body. Records the GitHub ids on the threads."""
        if not threads:
            return
        ids = frozenset(t.id for t in threads)
        self._unposted |= ids
        self._submit(_Op("post the review", threads[0].task_id,
                         partial(self._review, pr, commit_sha, list(threads), summary), ids))

    def post_reply(self, pr: PrRef, thread: Thread, reply: Reply) -> None:
        """A developer reply or a reviewer follow-up on its thread (a PR comment when the thread
        lives in the review body)."""
        self._submit(_Op("post a reply", thread.task_id, partial(self._reply, pr, thread, reply)))

    def resolve(self, pr: PrRef, thread: Thread) -> None:
        """Resolve the thread's GitHub review thread (none for a review-body thread)."""
        self._submit(_Op("resolve a thread", thread.task_id, partial(self._resolve, pr, thread)))

    def flush(self) -> None:
        """Retry the operations that failed or waited, in order, up to MAX_RETRIES times each.
        Nothing is called before a rate limit's Retry-After; a new outage stops the flush."""
        try:
            if self.stopped:
                self._pending = []
                return
            if self.clock() < self._blocked_until:
                return
            self._down = False  # a new round: try GitHub again
            if not self._pending:
                return
            queue, self._pending = self._pending, []
            for i, op in enumerate(queue):
                if self._paused():
                    self._pending.extend(queue[i:])
                    break
                if self._attempt(op):
                    self._pending.append(op)
        except Exception as exc:  # noqa: BLE001 - a round boundary never fails on GitHub
            self._failed("retry deferred GitHub updates", None, exc)

    def _review(self, pr: PrRef, sha: str, threads: list[Thread], summary: str, op: _Op) -> bool:
        st = op.state
        if "placement" not in st:
            files = {_path(str(f.get("filename") or "")): str(f.get("patch") or "")
                     for f in self.client.pr_files(self.full_name, pr.number)}
            st["placement"] = self._place(threads, files)
        inline, file_level, body = st["placement"]
        if "review" not in st:
            try:
                review = self._mutate(self.client.create_review, self.full_name, pr.number, sha,
                                      self._review_body(summary, body),
                                      [{"path": _path(t.file or ""), "line": t.line,
                                        "side": "RIGHT", "body": _comment(t)} for t in inline])
            except GitHubError as exc:
                if exc.status != 422 or not inline:
                    raise
                inline, file_level, body = [], [], list(threads)  # one retry, all in the body
                st["placement"] = (inline, file_level, body)
                review = self._mutate(self.client.create_review, self.full_name, pr.number, sha,
                                      self._review_body(summary, body), [])
            st["review"] = review
            for t in body:
                self.store.set_github(t.id, url=str(review.get("html_url") or "") or None)
        if inline and not st.get("matched"):
            missed = self._match(inline, self.client.review_comments(
                self.full_name, pr.number, _int(st["review"].get("id")) or 0))
            st["matched"] = True
            if missed:  # visible, not retried: GitHub listed the review's comments without them
                self._failed("match the review's comments", threads[0].task_id, GitHubError(
                    f"{len(missed)} inline comment(s) not found on the pull request; their "
                    "threads cannot be resolved there"))
        done: set[int] = st.setdefault("files_done", set())
        for t in file_level:
            if t.id in done:
                continue
            try:
                c = self._mutate(self.client.create_file_comment, self.full_name, pr.number, sha,
                                 _path(t.file or ""), _comment(t))
                self.store.set_github(t.id, comment_id=_int(c.get("id")),
                                      url=c.get("html_url") or None)
            except GitHubError as exc:
                if exc.status != 422:
                    raise
                c = self._mutate(self.client.comment_issue, self.full_name, pr.number,
                                 _bullet(t)[2:])
                self.store.set_github(t.id, url=c.get("html_url") or None)
            done.add(t.id)
        if inline or file_level:
            self._link_threads(pr, [t.id for t in (*inline, *file_level)])
        return True

    @staticmethod
    def _place(threads: list[Thread], files: dict[str, str]) -> tuple[list, list, list]:
        inline: list[Thread] = []
        file_level: list[Thread] = []
        body: list[Thread] = []
        for t in threads:
            path = _path(t.file) if t.file else None
            if path is None or path not in files:
                body.append(t)
            elif t.line is not None and t.line in diff_lines(files[path]):
                inline.append(t)
            else:
                file_level.append(t)
        return inline, file_level, body

    @staticmethod
    def _review_body(summary: str, body: list[Thread]) -> str:
        text = f"{REVIEW_HEAD}: {summary.strip()}" if summary.strip() else REVIEW_HEAD
        if body:
            text += "\n\n" + "\n".join(_bullet(t) for t in body)
        return _clip(text)

    def _match(self, inline: list[Thread], comments: list[dict]) -> list[Thread]:
        """Record each inline thread's comment id and url: matched by path and body, else (GitHub
        changed the body) by path and line. Returns the threads left without a comment."""
        left = sorted(comments, key=lambda c: _int(c.get("id")) or 0)

        def by_body(t: Thread, c: dict) -> bool:
            return (c.get("path"), c.get("body")) == (_path(t.file or ""), _comment(t))

        def by_line(t: Thread, c: dict) -> bool:
            return (c.get("path"), _int(c.get("line"))) == (_path(t.file or ""), t.line)

        todo = list(inline)
        for same in (by_body, by_line):  # every exact match first
            missed = []
            for t in todo:
                c = next((c for c in left if same(t, c)), None)
                if c is None:
                    missed.append(t)
                    continue
                left.remove(c)
                self.store.set_github(t.id, comment_id=_int(c.get("id")),
                                      url=c.get("html_url") or None)
            todo = missed
        return todo

    def _gh(self, thread_id: int) -> dict:
        return self.db.one("SELECT gh_comment_id, gh_thread_id, gh_url FROM review_threads "
                           "WHERE id=? AND run_id=?", (thread_id, self.run_id)) or {}

    def _link_threads(self, pr: PrRef, thread_ids: list[int]) -> None:
        """Record the GraphQL review-thread ids of threads that have a comment id but none yet."""
        want = {}
        for tid in thread_ids:
            gh = self._gh(tid)
            if gh.get("gh_comment_id") is not None and not gh.get("gh_thread_id"):
                want[gh["gh_comment_id"]] = tid
        if not want:
            return
        for node in self.client.review_threads(self.full_name, pr.number):
            tid = want.get(node.get("first_comment_id"))
            if tid is not None:
                self.store.set_github(tid, thread_node_id=str(node["id"]))

    def _reply(self, pr: PrRef, thread: Thread, reply: Reply, op: _Op) -> bool:
        if thread.id in self._unposted:
            return False
        if reply.author == "reviewer":
            text = FOLLOW_UP.format(note=reply.text)
        else:
            text = DEVELOPER.format(status=DEV_STATUS.get(reply.status or "", "not yet"),
                                    reply=reply.text)
            if reply.status == "fixed" and pr.head_sha:
                text += f"\n\nfixed in {pr.head_sha[:7]}"
        comment_id = self._gh(thread.id).get("gh_comment_id")
        if comment_id is not None:
            c = self._mutate(self.client.reply_to_comment, self.full_name, pr.number,
                             int(comment_id), _clip(text))
            self.store.set_reply_github(reply.id, comment_id=_int(c.get("id")),
                                        url=c.get("html_url") or None)
        else:
            c = self._mutate(self.client.comment_issue, self.full_name, pr.number,
                             _clip(text + "\n\n" + _quote(_comment(thread))))
            self.store.set_reply_github(reply.id, url=c.get("html_url") or None)
        return True

    def _resolve(self, pr: PrRef, thread: Thread, op: _Op) -> bool:
        if thread.id in self._unposted:
            return False
        node = self._gh(thread.id).get("gh_thread_id")
        if not node:
            self._link_threads(pr, [thread.id])
            node = self._gh(thread.id).get("gh_thread_id")
        if node:
            self._mutate(self.client.resolve_thread, str(node))
        return True

    # ---------------------------------------------------------------- failures and pacing

    def _check(self) -> None:
        if self.connected is not None and not self.connected():
            raise GitHubUnauthorized(NOT_CONNECTED)

    def _paused(self) -> bool:
        return self.stopped or self._down or self.clock() < self._blocked_until

    def _mutate(self, fn: Callable, *args):
        """One GitHub mutation, at most one per MIN_INTERVAL_S."""
        now = self.clock()
        if self._last is not None and now < self._last + MIN_INTERVAL_S:
            self.sleep(self._last + MIN_INTERVAL_S - now)
            now = max(self.clock(), self._last + MIN_INTERVAL_S)
        self._last = now
        return fn(*args)

    def _submit(self, op: _Op) -> None:
        if self.stopped:
            return
        if self._paused() or self._attempt(op):
            self._pending.append(op)

    def _attempt(self, op: _Op) -> bool:
        """Run `op` once; True when it stays pending (it failed, or waits on an earlier op)."""
        try:
            self._check()
            done = op.run(op)
        except Exception as exc:  # noqa: BLE001 - GitHub never fails a task
            op.tries += 1
            gave_up = op.tries > MAX_RETRIES
            self._failed(op.what, op.task_id, exc, tries=op.tries, gave_up=gave_up)
            if gave_up:
                self._unposted -= op.threads
            return not gave_up
        if done:
            self._unposted -= op.threads
        return not done

    def _failed(self, what: str, task_id: int | None, exc: Exception, **extra) -> None:
        if isinstance(exc, GitHubRateLimited):
            wait = exc.retry_after if exc.retry_after is not None else RATE_LIMIT_WAIT_S
            self._blocked_until = max(self._blocked_until, self.clock() + wait)
        elif isinstance(exc, (GitHubUnavailable, GitHubUnauthorized)):
            self._down = True
        elif isinstance(exc, GitHubError) and exc.status == 403:  # no permission: for good
            self.stopped = True
            extra["stopped"] = True
        error = str(exc) if isinstance(exc, GitHubError) else f"{type(exc).__name__}: {exc}"
        try:
            self.bus.emit(self.run_id, EventType.GITHUB_SYNC_FAILED, ACTOR,
                          f"GitHub sync failed: {what}", task_id=task_id, op=what,
                          error=error[:ERROR_CHARS], **extra)
        except Exception:  # noqa: BLE001, S110 - recording a failure must not become one
            pass
