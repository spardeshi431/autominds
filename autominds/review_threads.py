"""Review threads: each review comment is a thread the developer answers after the next fix
round and the next review decides (resolved, won't fix accepted, or still open).

Threads belong to one task attempt (`_TaskRun.attempts`): a fresh attempt starts with none, and
earlier threads stay as history. The verdict is computed here, from the open `must` threads.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from autominds.artifacts import ReviewItem, ThreadDecision
from autominds.db import DB, now_iso

MAX_NEW_ITEMS = 12  # new threads per review, musts first
OPEN, RESOLVED, WONT_FIX = "open", "resolved", "wont_fix"
NO_NOTE = "not resolved"  # a reviewer reply for a kept-open thread whose decision gave no note


@dataclass
class Reply:
    id: int
    author: Literal["developer", "reviewer"]
    round: int
    text: str
    status: str | None  # the developer's fixed | wont_fix | not_addressed; None for the reviewer
    gh_url: str | None
    ts: str


@dataclass
class Thread:
    id: int
    task_id: int
    attempt: int
    opened_round: int
    severity: str
    file: str | None
    line: int | None
    text: str
    status: Literal["open", "resolved", "wont_fix"]
    gh_comment_id: int | None
    gh_thread_id: str | None
    gh_url: str | None
    replies: list[Reply]


def _reply(row: dict) -> Reply:
    return Reply(id=row["id"], author=row["author"], round=row["round"], text=row["text"],
                 status=row["status"], gh_url=row["gh_url"], ts=row["ts"])


def _location(t: Thread) -> str:
    if not t.file:
        return ""
    return f" {t.file}:{t.line}" if t.line else f" {t.file}"


def brief_line(t: Thread) -> str:
    """The developer brief's line for an open thread: `[#<id>] (<severity>) <file>:<line> —
    <text>`, then the reviewer's latest note when the reviewer kept the thread open."""
    line = f"[#{t.id}] ({t.severity}){_location(t)} — {t.text}"
    last = t.replies[-1] if t.replies else None
    if last is not None and last.author == "reviewer":
        line += f"\n  Reviewer, round {last.round}: {last.text}"
    return line


def verdict(threads: list[Thread]) -> Literal["approve", "changes_requested"]:
    """`changes_requested` iff any `must` thread is open."""
    blocking = any(t.status == OPEN and t.severity == "must" for t in threads)
    return "changes_requested" if blocking else "approve"


class ThreadStore:
    """The review threads and replies of one run, in the `review_threads` / `review_replies`
    tables."""

    def __init__(self, db: DB, run_id: str) -> None:
        self.db, self.run_id = db, run_id

    def _select(self, cond: str = "", params: tuple = ()) -> list[Thread]:
        """Threads of this run matching `cond` (columns of alias `t`), with their replies."""
        where = "t.run_id=?" + cond
        rows = self.db.query(f"SELECT t.* FROM review_threads t WHERE {where} "
                             "ORDER BY t.task_id, t.attempt, t.id", (self.run_id, *params))
        if not rows:
            return []
        replies: dict[int, list[Reply]] = {}
        for r in self.db.query("SELECT r.* FROM review_replies r JOIN review_threads t "
                               f"ON r.thread_id = t.id WHERE {where} ORDER BY r.id",
                               (self.run_id, *params)):
            replies.setdefault(r["thread_id"], []).append(_reply(r))
        return [Thread(id=r["id"], task_id=r["task_id"], attempt=r["attempt"],
                       opened_round=r["opened_round"], severity=r["severity"], file=r["file"],
                       line=r["line"], text=r["text"], status=r["status"],
                       gh_comment_id=r["gh_comment_id"], gh_thread_id=r["gh_thread_id"],
                       gh_url=r["gh_url"], replies=replies.get(r["id"], []))
                for r in rows]

    def threads(self, task_id: int | None = None) -> list[Thread]:
        """Every thread of the run (or of one task), by task, attempt and id."""
        if task_id is None:
            return self._select()
        return self._select(" AND t.task_id=?", (task_id,))

    def open_threads(self, task_id: int, attempt: int) -> list[Thread]:
        return self._select(" AND t.task_id=? AND t.attempt=? AND t.status=?",
                            (task_id, attempt, OPEN))

    def add_items(self, task_id: int, attempt: int, round_no: int,
                  items: list[ReviewItem]) -> list[Thread]:
        """Open a thread per new item: musts first (code-enforced test-modification items
        before the reviewer's), at most MAX_NEW_ITEMS. An item identical to a thread still open
        in this attempt (the test-modification rule fires every review) is not repeated."""
        seen = {(t.severity, t.file, t.text) for t in self.open_threads(task_id, attempt)}
        ordered = sorted(items, key=lambda i: (i.severity != "must", not i.test_mod))
        made: list[Thread] = []
        for item in ordered:
            key = (item.severity, item.file, item.text)
            if not item.text.strip() or key in seen:
                continue
            if len(made) >= MAX_NEW_ITEMS:
                break
            seen.add(key)
            tid = self.db.insert(
                "review_threads", run_id=self.run_id, task_id=task_id, attempt=attempt,
                opened_round=round_no, severity=item.severity, file=item.file, line=item.line,
                text=item.text, status=OPEN, updated_at=now_iso())
            made.append(Thread(id=tid, task_id=task_id, attempt=attempt, opened_round=round_no,
                               severity=item.severity, file=item.file, line=item.line,
                               text=item.text, status=OPEN, gh_comment_id=None,
                               gh_thread_id=None, gh_url=None, replies=[]))
        return made

    def add_reply(self, thread_id: int, author: str, round_no: int, text: str,
                  status: str | None = None) -> Reply:
        ts = now_iso()
        rid = self.db.insert("review_replies", thread_id=thread_id, author=author, round=round_no,
                             text=text, status=status, ts=ts)
        self.db.update("review_threads", {"id": thread_id, "run_id": self.run_id}, updated_at=ts)
        return Reply(id=rid, author=author, round=round_no, text=text, status=status,
                     gh_url=None, ts=ts)

    def apply_decisions(self, task_id: int, attempt: int, round_no: int,
                        decisions: list[ThreadDecision]) -> list[Thread]:
        """Resolved -> `resolved`, or `wont_fix` when the developer's latest reply said so; not
        resolved -> stays open with a reviewer reply (the note). Decisions for ids not open in
        this attempt are ignored, and only the first decision per thread counts. Returns the
        threads changed (for a kept-open thread: the new reviewer reply)."""
        open_by_id = {t.id: t for t in self.open_threads(task_id, attempt)}
        changed: list[int] = []
        for d in decisions:
            t = open_by_id.pop(d.thread_id, None)
            if t is None:
                continue
            if d.resolved:
                dev = [r for r in t.replies if r.author == "developer"]
                status = WONT_FIX if dev and dev[-1].status == WONT_FIX else RESOLVED
                self.db.update("review_threads", {"id": t.id, "run_id": self.run_id},
                               status=status, updated_at=now_iso())
            else:
                self.add_reply(t.id, "reviewer", round_no, d.note.strip() or NO_NOTE)
            changed.append(t.id)
        by_id = {t.id: t for t in self.threads(task_id)} if changed else {}
        return [by_id[i] for i in changed]

    def set_github(self, thread_id: int, *, comment_id: int | None = None,
                   thread_node_id: str | None = None, url: str | None = None) -> None:
        """Record the GitHub ids of a thread; only the fields given change."""
        cols = {k: v for k, v in (("gh_comment_id", comment_id), ("gh_thread_id", thread_node_id),
                                  ("gh_url", url)) if v is not None}
        if cols:
            self.db.update("review_threads", {"id": thread_id, "run_id": self.run_id},
                           updated_at=now_iso(), **cols)

    def set_reply_github(self, reply_id: int, *, comment_id: int | None = None,
                         url: str | None = None) -> None:
        cols = {k: v for k, v in (("gh_comment_id", comment_id), ("gh_url", url))
                if v is not None}
        if cols:
            sets = ", ".join(f"{k}=?" for k in cols)
            self.db.execute(f"UPDATE review_replies SET {sets} WHERE id=? AND thread_id IN "
                            "(SELECT id FROM review_threads WHERE run_id=?)",
                            (*cols.values(), reply_id, self.run_id))
