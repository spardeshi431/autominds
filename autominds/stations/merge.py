"""Merge station: commit the task branch, merge --no-ff into the target, push."""
from __future__ import annotations

from autominds.artifacts import PlanTask
from autominds.db import now_iso
from autominds.events import EventType
from autominds.stations.base import RunContext
from autominds.workspace.git import Git

AGENT = "merge"
COMMIT_TYPE = {"scaffold": "chore", "feature": "feat", "test": "test", "deploy": "build", "fix": "fix"}


def run_merge(ctx: RunContext, task: PlanTask, target_branch: str) -> str:
    git = Git(ctx.shell, ctx.run_id, ctx.workdir, agent=AGENT)
    branch = f"autominds/task-{task.id}"
    ctx.agent(AGENT, "working", "merging", task.id)
    try:
        git.checkout(branch)
        message = (f"{COMMIT_TYPE[task.kind]}(task-{task.id}): {task.title}\n\n{task.goal}\n\n"
                   f"Refs: {', '.join(task.acceptance)}")
        task_sha = git.commit_all(message)
        if task_sha is None and git.commits_ahead(target_branch, branch) == 0:
            git.checkout(target_branch)
            head = git.head_sha()
            ctx.db.update("tasks", {"run_id": ctx.run_id, "id": task.id},
                          status="merged", merged_sha=head)
            ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT,
                         f"task-{task.id}: nothing to merge", task_id=task.id)
            return head
        if task_sha is not None:
            ctx.db.insert("commits", run_id=ctx.run_id, task_id=task.id, sha=task_sha,
                          message=message, branch=branch, pushed=0, ts=now_iso())
            ctx.bus.emit(ctx.run_id, EventType.GIT_COMMIT, AGENT,
                         f"committed task-{task.id}: {task_sha[:8]}", task_id=task.id,
                         sha=task_sha, branch=branch)
        merge_msg = f"merge: task-{task.id} {task.title}"
        merge_sha = git.merge_no_ff(branch, target_branch, merge_msg)
        # no remote at all (an `--empty` run) is not a failing push
        pushed = git.push(target_branch) if ctx.cfg.factory.push and git.has_remote() else False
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
