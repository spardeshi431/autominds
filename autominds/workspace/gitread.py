"""Read-only git plumbing for the portal's repo browser and comparisons.

Not routed through Shell: these queries never change state and are deliberately kept out of the
audit log (`tool_commands`), which portal browsing would flood. Nothing user-supplied reaches git
as an option: refs are looked up in the run's own table of known names/shas and handed to git as
resolved 40-hex shas after `--end-of-options`; paths are matched against git's own listings.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

TREE_MAX = 5_000
FILE_MAX = 200_000
DIFF_MAX = 300_000
BINARY_PROBE = 8192
LISTING_MAX = 50_000_000  # whole-tree listing used to validate paths
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


class GitReadError(Exception):
    pass


class GitReadTimeout(GitReadError):
    """git took longer than the timeout; the API answers 504."""


def run_bytes(repo: Path, args: list[str], timeout: float = 10, max_bytes: int = 1_000_000) -> tuple[bytes, bool]:
    """Run `git -C repo args`; stdout beyond max_bytes is dropped and the process stopped."""
    with tempfile.TemporaryFile() as errf:
        try:
            proc = subprocess.Popen(["git", "--literal-pathspecs", "-C", str(repo), *args],
                                    stdout=subprocess.PIPE, stderr=errf, env=_ENV)
        except OSError as e:
            raise GitReadError("git is not available") from e
        timed_out = threading.Event()

        def expire() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(timeout, expire)
        timer.start()
        try:
            out = proc.stdout.read(max_bytes + 1)
            truncated = len(out) > max_bytes
            if truncated:
                proc.kill()
            proc.wait()
        finally:
            timer.cancel()
            proc.stdout.close()
        if timed_out.is_set():
            raise GitReadTimeout("git timed out")
        if not truncated and proc.returncode != 0:
            errf.seek(0)
            err = errf.read(2000).decode("utf-8", "replace").strip()
            raise GitReadError(f"git {args[0]} failed: {err[:200]}")
    return out[:max_bytes], truncated


def run(repo: Path, args: list[str], timeout: float = 10, max_bytes: int = 1_000_000) -> tuple[str, bool]:
    out, truncated = run_bytes(repo, args, timeout, max_bytes)
    return out.decode("utf-8", "replace"), truncated


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:BINARY_PROBE]


@dataclass
class Ref:
    name: str
    kind: str  # target | start | branch | commit
    sha: str
    label: str
    task_id: int | None = None
    title: str | None = None
    status: str | None = None


def _rev(repo: Path, rev: str) -> str | None:
    try:
        out, _ = run(repo, ["rev-parse", "--verify", "--quiet", "--end-of-options", rev + "^{commit}"])
    except GitReadTimeout:
        raise
    except GitReadError:
        return None
    sha = out.strip()
    return sha if _SHA.match(sha) else None


def resolve(repo: Path, rev: str) -> str | None:
    """Resolve a revision taken from the run's own records (never from a request)."""
    return _rev(repo, rev)


def task_base(repo: Path, target: str | None, task: dict) -> str | None:
    """Where a task started: its recorded base, else (older runs) before its merge commit, else
    off the target. The recorded base comes first: a task with nothing to merge records the
    target head as `merged_sha`, whose first parent is an earlier task's commit."""
    if task.get("base_sha") and (sha := _rev(repo, task["base_sha"])):
        return sha
    if task.get("merged_sha") and (sha := _rev(repo, task["merged_sha"] + "^1")):
        return sha
    head = task.get("merged_sha") or task.get("head_sha")
    if head and target:
        try:
            out, _ = run(repo, ["merge-base", "--end-of-options", "refs/heads/" + target, head])
        except GitReadTimeout:
            raise
        except GitReadError:
            return None
        return out.strip() if _SHA.match(out.strip()) else None
    return None


def known_refs(repo: Path, target: str | None, tasks: list[dict], start_sha: str | None) -> list[Ref]:
    """Every ref the portal may browse: start, target, task branches and task commits."""
    refs: list[Ref] = []
    by_task = {f"autominds/task-{t['id']}": t for t in tasks}
    if start_sha and (sha := _rev(repo, start_sha)):
        refs.append(Ref("start", "start", sha, "Run start", None))
    if target and (sha := _rev(repo, "refs/heads/" + target)):
        refs.append(Ref(target, "target", sha, f"Target ({target})"))
    out, _ = run(repo, ["for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/autominds/"])
    for line in out.splitlines():
        name, _, sha = line.partition(" ")
        t = by_task.get(name)
        if t is None or not _SHA.match(sha):
            continue
        refs.append(Ref(name, "branch", sha, f"Task {t['id']} branch", t["id"], t.get("title"), t.get("status")))
    for t in tasks:
        cands = [("merged_sha", "after merge", t.get("merged_sha")), ("head_sha", "reviewed tip", t.get("head_sha")),
                 ("base", "start", task_base(repo, target, t))]
        for field, kind, rev in cands:
            sha = rev and _rev(repo, rev)
            if sha and all(r.name != sha for r in refs):
                label = f"Before Task {t['id']}" if field == "base" else f"After Task {t['id']} ({kind})"
                refs.append(Ref(sha, "commit", sha, label, t["id"], t.get("title"), t.get("status")))
    return refs


def pick(refs: list[Ref], name: str) -> str | None:
    """The sha for a requested ref: only an exact known name or a known full sha."""
    for r in refs:
        if r.name == name:
            return r.sha
    if _SHA.match(name):
        for r in refs:
            if r.sha == name:
                return r.sha
    return None


@dataclass
class Entry:
    path: str
    size: int | None
    blob: str


def listing(repo: Path, sha: str) -> list[Entry]:
    """All blobs of a commit (`git ls-tree -r -l -z`)."""
    out, _ = run(repo, ["ls-tree", "-r", "-l", "-z", "--end-of-options", sha], timeout=10, max_bytes=LISTING_MAX)
    entries = []
    for rec in out.split("\0"):
        meta, _, path = rec.partition("\t")
        parts = meta.split()
        if len(parts) != 4 or parts[1] != "blob":
            continue  # submodules (commit entries) are not browsable
        entries.append(Entry(path, int(parts[3]) if parts[3].isdigit() else None, parts[2]))
    return entries


def read_blob(repo: Path, blob: str, limit: int | None = None) -> tuple[bytes, bool]:
    if not _SHA.match(blob):
        raise GitReadError("bad object")
    return run_bytes(repo, ["cat-file", "blob", blob], max_bytes=FILE_MAX if limit is None else limit)


@dataclass
class Change:
    path: str
    status: str
    additions: int | None
    deletions: int | None


def changes(repo: Path, base: str, head: str) -> tuple[list[Change], bool]:
    """Changed files between two shas: status from --name-status, counts from --numstat."""
    common = ["--no-renames", "--no-ext-diff", "--no-textconv", "-z"]
    out, t1 = run(repo, ["diff", "--name-status", *common, "--end-of-options", base, head],
                  timeout=10, max_bytes=LISTING_MAX)
    parts = out.split("\0")
    status = {parts[i + 1]: parts[i][:1] for i in range(0, len(parts) - 1, 2)}
    out, t2 = run(repo, ["diff", "--numstat", *common, "--end-of-options", base, head],
                  timeout=10, max_bytes=LISTING_MAX)
    counts = {}
    for rec in out.split("\0"):
        a, _, rest = rec.partition("\t")
        d, _, path = rest.partition("\t")
        if path:
            counts[path] = (None, None) if a == "-" else (int(a), int(d))
    files = [Change(p, s, *counts.get(p, (None, None))) for p, s in status.items()]
    return files[:TREE_MAX], t1 or t2 or len(files) > TREE_MAX


def file_diff(repo: Path, base: str, head: str, path: str) -> tuple[str, bool]:
    """Unified diff of one path that the caller has matched against `changes()`."""
    return run(repo, ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
                      "--end-of-options", base, head, "--", path], timeout=10, max_bytes=DIFF_MAX)
