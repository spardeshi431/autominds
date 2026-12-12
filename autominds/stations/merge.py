"""Merge station: commit the task branch, merge --no-ff into the target, push."""
from __future__ import annotations

from autominds.artifacts import PlanTask
from autominds.db import now_iso
from autominds.events import EventType
from autominds.stations.base import RunContext
from autominds.workspace.git import Git

AGENT = "merge"
COMMIT_TYPE = {"scaffold": "chore", "feature": "feat", "test": "test", "deploy": "build", "fix": "fix"}


def commit_task(ctx: RunContext, git: Git, task: PlanTask, branch: str) -> str | None:
    """Commit the task's work on its checked-out branch, with its commits row and event; None
    when there was nothing to commit."""
    message = (f"{COMMIT_TYPE[task.kind]}(task-{task.id}): {task.title}\n\n{task.goal}\n\n"
               f"Refs: {', '.join(task.acceptance)}")
    sha = git.commit_all(message)
    if sha is not None:
        ctx.db.insert("commits", run_id=ctx.run_id, task_id=task.id, sha=sha, message=message,
                      branch=branch, pushed=0, ts=now_iso())
        ctx.bus.emit(ctx.run_id, EventType.GIT_COMMIT, git.agent,
                     f"committed task-{task.id}: {sha[:8]}", task_id=task.id, sha=sha,
                     branch=branch)
    return sha


def run_merge(ctx: RunContext, task: PlanTask, target_branch: str, push: bool = False) -> str:
    """`push`: push the target after the merge; the orchestrator passes True only once a human
    approved a push of this run. Otherwise the merge stays on the local target branch."""
    git = Git(ctx.shell, ctx.run_id, ctx.workdir, agent=AGENT,
              remote_env=getattr(ctx.git, "remote_env", None),
              expected_remote=getattr(ctx.git, "expected_remote", None))  # the run's repo_url
    branch = f"autominds/task-{task.id}"
    ctx.agent(AGENT, "working", "merging", task.id)
    try:
        git.checkout(branch)
        task_sha = commit_task(ctx, git, task, branch)
        if task_sha is None and git.commits_ahead(target_branch, branch) == 0:
            git.checkout(target_branch)
            head = git.head_sha()
            ctx.db.update("tasks", {"run_id": ctx.run_id, "id": task.id},
                          status="merged", merged_sha=head)
            ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                         f"task-{task.id}: nothing to merge", task_id=task.id)
            return head
        merge_msg = f"merge: task-{task.id} {task.title}"
        merge_sha = git.merge_no_ff(branch, target_branch, merge_msg)
        # no remote at all (an `--empty` run) is not a failing push
        pushed = git.push(target_branch) if push and git.has_remote() else False
        ctx.db.insert("commits", run_id=ctx.run_id, task_id=task.id, sha=merge_sha,
                      message=merge_msg, branch=target_branch, pushed=int(pushed), ts=now_iso())
        ctx.db.update("tasks", {"run_id": ctx.run_id, "id": task.id},
                      status="merged", merged_sha=merge_sha)
        ctx.bus.emit(ctx.run_id, EventType.GIT_MERGE, AGENT,
                     f"merged task-{task.id} into {target_branch}: {merge_sha[:8]}",
                     task_id=task.id, sha=merge_sha, target=target_branch, pushed=pushed)
        return merge_sha
    finally:
        ctx.agent(AGENT, "idle", "", task.id)
