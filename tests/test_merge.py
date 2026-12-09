import subprocess

import pytest

from autominds.artifacts import PlanTask
from autominds.stations.merge import run_merge


def _setup(ctx, with_change=True):
    task = PlanTask(id=1, title="Add mul", kind="feature", goal="Multiply things", acceptance=["AC-1", "AC-2"],
                    contract_items=[], files=[], tests_to_add=[])
    ctx.db.insert("tasks", run_id=ctx.run_id, id=1, title="Add mul", status="running")
    ctx.git.checkout_new("autominds/task-1", "main")
    if with_change:
        (ctx.workdir / "mul.py").write_text("def mul(a, b):\n    return a * b\n")
    return task


def _git(ctx, *args):
    return subprocess.run(["git", *args], cwd=ctx.workdir, capture_output=True, text=True, check=True).stdout


def test_merge_creates_no_ff_merge_and_commit_rows(ctx_factory):
    ctx = ctx_factory(repo="pyrepo")
    task = _setup(ctx)
    sha = run_merge(ctx, task, "main")
    assert _git(ctx, "rev-parse", "main").strip() == sha
    first_parent = _git(ctx, "log", "--first-parent", "--format=%s", "main")
    assert first_parent.splitlines()[0] == "merge: task-1 Add mul"
    assert len(_git(ctx, "log", "-1", "--format=%P", "main").split()) == 2
    body = _git(ctx, "log", "-1", "--format=%B", "autominds/task-1")
    assert body.startswith("feat(task-1): Add mul") and "Refs: AC-1, AC-2" in body
    rows = ctx.db.query("SELECT * FROM commits ORDER BY id")
    assert len(rows) == 2
    assert rows[0]["branch"] == "autominds/task-1" and rows[0]["pushed"] == 0
    assert rows[1]["branch"] == "main" and rows[1]["sha"] == sha
    t = ctx.db.query("SELECT status, merged_sha FROM tasks")[0]
    assert t["status"] == "merged" and t["merged_sha"] == sha
    types = [e["type"] for e in ctx.db.query("SELECT type FROM events")]
    assert "git.commit" in types and "git.merge" in types


def test_merge_without_remote_continues(ctx_factory, db):
    ctx = ctx_factory(repo="pyrepo")
    ctx.cfg.factory.push = True
    task = _setup(ctx)
    run_merge(ctx, task, "main")
    assert ctx.db.query("SELECT push_failing FROM runs")[0]["push_failing"] == 1
    assert ctx.db.query("SELECT pushed FROM commits WHERE branch='main'")[0]["pushed"] == 0


def test_merge_push_disabled_does_not_push(ctx_factory):
    ctx = ctx_factory(repo="pyrepo")
    ctx.cfg.factory.push = False
    run_merge(ctx, _setup(ctx), "main")
    assert ctx.db.query("SELECT push_failing FROM runs")[0]["push_failing"] in (0, None)


def test_merge_nothing_to_merge(ctx_factory):
    ctx = ctx_factory(repo="pyrepo")
    task = _setup(ctx, with_change=False)
    head = _git(ctx, "rev-parse", "main").strip()
    assert run_merge(ctx, task, "main") == head
    assert ctx.db.query("SELECT COUNT(*) AS n FROM commits")[0]["n"] == 0
    t = ctx.db.query("SELECT status, merged_sha FROM tasks")[0]
    assert t["status"] == "merged" and t["merged_sha"] == head
    assert any("nothing to merge" in e["summary"] for e in ctx.db.query("SELECT summary FROM events"))


def test_merge_without_any_remote_does_not_mark_push_failing(ctx_factory):
    """A2-M13 (changes test_merge_without_remote_continues): an `--empty` run has no remote at
    all; that is not a failing push."""
    ctx = ctx_factory()
    ctx.git.clone(None)
    ctx.cfg.factory.push = True
    run_merge(ctx, _setup(ctx), "main")
    assert ctx.db.query("SELECT push_failing FROM runs")[0]["push_failing"] in (0, None)
    assert not ctx.db.query("SELECT 1 FROM events WHERE type='git.push_failed'")
