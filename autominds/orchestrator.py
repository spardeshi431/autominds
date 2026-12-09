"""Orchestrator: the run state machine.

scout -> standards -> analyst -> planner, then per task hands -> gate -> reviewer -> merge with
fix attempts, one model escalation, blocking, one retry of blocked tasks, and skipping of tasks
whose dependencies never merged. Runs resume from DB state after a crash or a pause.
"""
from __future__ import annotations

import importlib
import json
import secrets
import shutil
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from autominds.artifacts import Plan, PlanTask, Spec
from autominds.config import AppConfig
from autominds.db import DB, now_iso
from autominds.events import EventBus, EventType
from autominds.gateway.core import Gateway
from autominds.hands.base import Hands
from autominds.hands.brief import build_brief
from autominds.llm import LLM
from autominds.stations.analyst import run_analyst
from autominds.stations.base import RunContext
from autominds.stations.gate import GateResult, run_gate
from autominds.stations.merge import run_merge
from autominds.stations.planner import run_planner
from autominds.stations.reviewer import run_reviewer
from autominds.stations.scout import ScoutResult, run_scout
from autominds.stations.standards import SkillDoc, StandardsResult, run_standards
from autominds.workspace.detect import Commands
from autominds.workspace.git import Git, GitError
from autominds.workspace.repomap import RepoMap
from autominds.workspace.shell import Shell
from autominds.workspace.testparse import TestResult

ACTOR = "orchestrator"
CONTEXT_CHARS = 6000
TRACEBACK_CHARS = 4000
IN_FLIGHT = ("developing", "gating", "reviewing")
RUNNABLE = ("pending", *IN_FLIGHT)
INTERRUPTED = "interrupted; redone on resume"
STATION_AGENT = {"final_qa": "qa", "deploy": "deployer", "report": "reporter"}


class _Stop(Exception):
    """Raised at a step boundary when the run was paused or aborted."""

    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


@dataclass
class _RunState:
    target: str
    scout: ScoutResult
    standards: StandardsResult
    spec: Spec
    plan: Plan
    context_md: str
    before: TestResult | None
    last_failure: dict[int, str] = field(default_factory=dict)


def _optional(module: str, name: str) -> Callable | None:
    """The hook `module.name`, or None while the module (a later task) does not exist yet."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError):
        return None


def _local_now() -> datetime:
    return datetime.now().astimezone()


def _first_line(text: str | None) -> str:
    return next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "unknown failure")


class Orchestrator:
    def __init__(self, cfg: AppConfig, db: DB, bus: EventBus, gateway: Gateway, hands: Hands,
                 gateway_url: str, llm_factory: Callable[[str], LLM] | None = None,
                 now: Callable[[], datetime] = _local_now):
        self.cfg, self.db, self.bus, self.gateway, self.hands = cfg, db, bus, gateway, hands
        self.gateway_url = gateway_url
        self.llm_factory = llm_factory
        self.now = now
        self.budget_exhausted: dict[str, bool] = {}
        self._lock = threading.RLock()
        self._threads: dict[str, threading.Thread] = {}
        self._active: set[str] = set()
        self._flags: dict[str, str] = {}

    # ---------------------------------------------------------------- public API

    def create_run(self, problem: str, repo_url: str | None, target_branch: str = "main",
                   standards_docs: list[Path] | None = None, freeze_at: str | None = None,
                   checkpoint_at: str | None = None) -> str:
        run_id = f"r-{self.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
        inputs = self._run_dir(run_id) / "inputs"
        inputs.mkdir(parents=True, exist_ok=True)
        copied = []
        for doc in standards_docs or []:
            doc = Path(doc)
            dest, n = inputs / doc.name, 1
            while dest.exists():
                dest, n = inputs / f"{doc.stem}-{n}{doc.suffix}", n + 1
            shutil.copy2(doc, dest)
            copied.append(dest.name)
        self.db.insert("runs", id=run_id, created_at=now_iso(), status="created",
                       repo_url=repo_url, target_branch=target_branch, problem=problem,
                       workdir=str(self._run_dir(run_id) / "repo"), freeze_at=freeze_at,
                       checkpoint_at=checkpoint_at, human_inputs=0, external_inputs=0,
                       push_failing=0)
        self.bus.emit(run_id, EventType.RUN_CREATED, ACTOR, f"run created: {problem[:120]}",
                      repo_url=repo_url, target_branch=target_branch, standards_docs=copied)
        return run_id

    def start(self, run_id: str) -> threading.Thread:
        return self._launch(run_id, ("created",), resuming=False)

    def resume(self, run_id: str) -> threading.Thread:
        return self._launch(run_id, ("failed", "paused"), resuming=True)

    def pause(self, run_id: str) -> None:
        with self._lock:
            self._run_row(run_id)
            if run_id in self._active and self._flags.get(run_id) != "abort":
                self._flags[run_id] = "pause"

    def abort(self, run_id: str) -> None:
        with self._lock:
            row = self._run_row(run_id)
            if run_id in self._active:
                self._flags[run_id] = "abort"
            elif row["status"] in ("created", "paused", "failed"):
                self._finish(run_id, "aborted")

    def wait(self, run_id: str, timeout_s: float | None = None) -> str:
        thread = self._threads.get(run_id)
        if thread is not None:
            thread.join(timeout_s)
        return self._run_row(run_id)["status"]

    # ---------------------------------------------------------------- lifecycle

    def _run_dir(self, run_id: str) -> Path:
        return Path(self.cfg.factory.runs_dir).resolve() / run_id

    def _run_row(self, run_id: str) -> dict:
        row = self.db.one("SELECT * FROM runs WHERE id=?", (run_id,))
        if row is None:
            raise ValueError(f"unknown run {run_id}")
        return row

    def _launch(self, run_id: str, allowed: tuple[str, ...], resuming: bool) -> threading.Thread:
        with self._lock:
            status = self._run_row(run_id)["status"]
            if run_id in self._active or status not in allowed:
                verb = "resume" if resuming else "start"
                raise ValueError(f"cannot {verb} run {run_id} in status {status!r}")
            self._flags.pop(run_id, None)
            self._active.add(run_id)
            self.db.update("runs", {"id": run_id}, status="running", error=None)
            thread = threading.Thread(target=self._run, args=(run_id, resuming),
                                      name=f"autominds-{run_id}", daemon=True)
            self._threads[run_id] = thread
        thread.start()
        return thread

    def _run(self, run_id: str, resuming: bool) -> None:
        status, error, tb = "done", None, ""
        try:
            row = self._run_row(run_id)
            ctx = self._context(row)
            self.bus.emit(run_id, EventType.RUN_STARTED, ACTOR,
                          "run resumed" if resuming else "run started", resumed=resuming)
            if resuming:
                self._recover_db(ctx)
            self._execute(ctx, row, resuming)
        except _Stop as stop:
            status = stop.status
        except Exception as exc:  # noqa: BLE001 - any failure ends the run as failed, resumable
            status, error, tb = "failed", f"{type(exc).__name__}: {exc}", traceback.format_exc()
        finally:
            for agent in self.db.query("SELECT agent FROM agent_state WHERE run_id=?", (run_id,)):
                self.bus.set_agent(run_id, agent["agent"], "idle")
            with self._lock:
                self._active.discard(run_id)
                if self._flags.pop(run_id, None) == "abort" and status != "done":
                    status = "aborted"
                self._finish(run_id, status, error, tb)

    def _finish(self, run_id: str, status: str, error: str | None = None, tb: str = "") -> None:
        self.db.update("runs", {"id": run_id}, status=status, error=error)
        if status == "done":
            self.bus.emit(run_id, EventType.RUN_FINISHED, ACTOR, "run finished")
        elif status == "failed":
            self.bus.emit(run_id, EventType.RUN_FAILED, ACTOR, f"run failed: {error}",
                          error=error, traceback=tb[-TRACEBACK_CHARS:])
        elif status == "paused":
            self.bus.emit(run_id, EventType.RUN_PAUSED, ACTOR, "run paused")
        elif status == "aborted":
            self.bus.emit(run_id, EventType.RUN_ABORTED, ACTOR, "run aborted")

    def _context(self, row: dict) -> RunContext:
        run_id, factory = row["id"], self.cfg.factory
        shell = Shell(self.db, self.bus, factory.deny_patterns, factory.limits.command_timeout_s)
        run_dir = self._run_dir(run_id)
        workdir = run_dir / "repo"
        llm = (self.llm_factory(run_id) if self.llm_factory
               else LLM(self.gateway, run_id, self.cfg.models))
        return RunContext(run_id=run_id, cfg=self.cfg, db=self.db, bus=self.bus, shell=shell,
                          git=Git(shell, run_id, workdir), llm=llm, workdir=workdir,
                          art_dir=run_dir / "artifacts")

    # ---------------------------------------------------------------- run sequence

    def _execute(self, ctx: RunContext, row: dict, resuming: bool) -> None:
        target = row["target_branch"] or "main"
        scout = self._station(ctx, "scout", lambda: self._scout(ctx, row["repo_url"], target),
                              load=lambda: self._load_scout(ctx),
                              detail=lambda r: json.dumps({"greenfield": r.greenfield}))
        if resuming:
            ctx.git.reset_hard()
            ctx.git.checkout(target)
        standards = self._station(ctx, "standards", lambda: run_standards(ctx, self._docs(ctx)),
                                  load=lambda: self._load_standards(ctx))
        context_md = ctx.read_artifact("context.md")[:CONTEXT_CHARS]
        spec = self._station(ctx, "analyst", lambda: run_analyst(ctx, row["problem"], context_md),
                             load=lambda: Spec.model_validate_json(ctx.read_artifact("spec.json")))
        plan = self._station(ctx, "planner", lambda: self._plan(ctx, spec, context_md, scout),
                             load=lambda: Plan.model_validate_json(ctx.read_artifact("plan.json")))
        st = _RunState(target=target, scout=scout, standards=standards, spec=spec, plan=plan,
                       context_md=context_md, before=self._before(ctx, target, scout.baseline))
        self._task_loop(ctx, st)

        commands = st.scout.commands
        hooks = (("final_qa", "autominds.stations.qa", "run_final_qa", (st.spec, st.plan, commands)),
                 ("deploy", "autominds.stations.deployer", "run_deploy", (commands,)),
                 ("report", "autominds.stations.reporter", "run_report", ()))
        for name, module, fn_name, args in hooks:
            hook = _optional(module, fn_name)
            if hook is not None:
                self._station(ctx, name, lambda h=hook, a=args: h(ctx, *a))

    def _scout(self, ctx: RunContext, repo_url: str | None, target: str) -> ScoutResult:
        if ctx.workdir.exists():  # a scout interrupted earlier left a partial clone
            shutil.rmtree(ctx.workdir)
        result = run_scout(ctx, repo_url)
        ctx.git.ensure_branch(target)
        return result

    def _load_scout(self, ctx: RunContext) -> ScoutResult:
        row = self._done_row(ctx.run_id, "scout", None)
        baseline = json.loads(ctx.read_artifact("baseline.json"))
        return ScoutResult(
            commands=Commands.model_validate_json(ctx.read_artifact("commands.json")),
            greenfield=bool(json.loads(row["detail"] or "{}").get("greenfield", False)),
            baseline=None if baseline is None else TestResult.model_validate(baseline),
            repo_map=RepoMap.model_validate_json(ctx.read_artifact("repo_map.json")))

    def _load_standards(self, ctx: RunContext) -> StandardsResult:
        skills = json.loads(ctx.read_artifact("skills_index.json"))
        return StandardsResult(checklist=ctx.read_artifact("standards_checklist.md"),
                               skills=[SkillDoc(**s) for s in skills])

    def _docs(self, ctx: RunContext) -> list[Path]:
        inputs = self._run_dir(ctx.run_id) / "inputs"
        return sorted(p for p in inputs.iterdir() if p.is_file()) if inputs.is_dir() else []

    def _plan(self, ctx: RunContext, spec: Spec, context_md: str, scout: ScoutResult) -> Plan:
        # rows from a planner interrupted after inserting its tasks would collide on re-insert
        ctx.db.execute("DELETE FROM tasks WHERE run_id=?", (ctx.run_id,))
        return run_planner(ctx, spec, context_md, scout.repo_map, scout.greenfield)

    def _before(self, ctx: RunContext, target: str, baseline: TestResult | None) -> TestResult | None:
        """Gate tests of the most recently merged task, else the baseline."""
        last = ctx.db.one("SELECT task_id FROM commits WHERE run_id=? AND branch=? AND task_id IS "
                          "NOT NULL ORDER BY id DESC LIMIT 1", (ctx.run_id, target))
        if last is None:
            return baseline
        gate = GateResult.model_validate_json(ctx.read_artifact(f"gate_{last['task_id']}.json"))
        return gate.tests or baseline

    def _recover_db(self, ctx: RunContext) -> None:
        in_flight = [r["id"] for r in ctx.db.query(
            "SELECT id FROM tasks WHERE run_id=? AND status IN (?,?,?) ORDER BY id",
            (ctx.run_id, *IN_FLIGHT))]
        now = now_iso()
        for task_id in in_flight:
            ctx.db.execute("UPDATE stations SET status='failed', ended_at=COALESCE(ended_at, ?), "
                           "detail=COALESCE(detail, ?) WHERE run_id=? AND task_id=? "
                           "AND status != 'failed'", (now, INTERRUPTED, ctx.run_id, task_id))
        ctx.db.execute("UPDATE stations SET status='failed', ended_at=?, detail=COALESCE(detail, ?) "
                       "WHERE run_id=? AND status='running'", (now, INTERRUPTED, ctx.run_id))
        if in_flight:
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                          f"resume: tasks {in_flight} restart on a fresh branch", tasks=in_flight)

    # ---------------------------------------------------------------- stations and boundaries

    def _done_row(self, run_id: str, name: str, task_id: int | None) -> dict | None:
        return self.db.one("SELECT * FROM stations WHERE run_id=? AND name=? AND task_id IS ? "
                           "AND status='done' ORDER BY id DESC LIMIT 1", (run_id, name, task_id))

    def _station(self, ctx: RunContext, name: str, fn: Callable[[], Any],
                 task_id: int | None = None, load: Callable[[], Any] | None = None, *,
                 detail: Callable[[Any], str] | None = None, model_key: str | None = None,
                 skip_done: bool = True) -> Any:
        """Run one station step with its stations row, events and agent state.

        With skip_done (top-level stations) a step already `done` is not run again: its result
        is rebuilt by `load`. Per-task steps repeat across attempts, so they pass skip_done=False.
        """
        if skip_done and self._done_row(ctx.run_id, name, task_id) is not None:
            return load() if load else None
        self._boundary(ctx)
        agent = STATION_AGENT.get(name, name)
        label = name if task_id is None else f"{name} (task {task_id})"
        sid = ctx.db.insert("stations", run_id=ctx.run_id, name=name, task_id=task_id,
                            status="running", started_at=now_iso())
        ctx.db.update("runs", {"id": ctx.run_id}, current_station=name)
        self.bus.emit(ctx.run_id, EventType.STATION_ENTER, ACTOR, f"enter {label}",
                      task_id=task_id, station=name)
        ctx.agent(agent, "working", name, task_id, model_key)
        try:
            result = fn()
        except Exception as exc:
            ctx.db.update("stations", {"id": sid}, status="failed", ended_at=now_iso(),
                          detail=str(exc) or type(exc).__name__)
            self.bus.emit(ctx.run_id, EventType.STATION_EXIT, ACTOR, f"exit {label}: failed",
                          task_id=task_id, station=name, status="failed", error=str(exc))
            raise
        finally:
            ctx.agent(agent, "idle", "", task_id)
        ctx.db.update("stations", {"id": sid}, status="done", ended_at=now_iso(),
                      detail=detail(result) if detail else None)
        self.bus.emit(ctx.run_id, EventType.STATION_EXIT, ACTOR, f"exit {label}",
                      task_id=task_id, station=name, status="done")
        return result

    def _boundary(self, ctx: RunContext) -> None:
        with self._lock:
            flag = self._flags.pop(ctx.run_id, None)
        if flag == "abort":
            raise _Stop("aborted")
        if flag == "pause":
            raise _Stop("paused")
        self._budget_check(ctx)

    def _budget_check(self, ctx: RunContext) -> None:
        budget = self.cfg.factory.limits.run_token_budget
        if budget <= 0:
            return
        used = ctx.db.one("SELECT COALESCE(SUM(COALESCE(prompt_tokens, 0) + "
                          "COALESCE(completion_tokens, 0)), 0) AS n FROM llm_calls WHERE run_id=?",
                          (ctx.run_id,))["n"]
        if used >= 0.8 * budget:
            self._decide_once(ctx, "budget 80% used", tokens=used, budget=budget)
        if used >= budget:
            self.budget_exhausted[ctx.run_id] = True
            self._decide_once(ctx, "budget exhausted", tokens=used, budget=budget)

    def _decide_once(self, ctx: RunContext, summary: str, **payload) -> None:
        if ctx.db.one("SELECT 1 FROM events WHERE run_id=? AND type=? AND summary=?",
                      (ctx.run_id, str(EventType.DECISION), summary)) is None:
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, summary, **payload)

    # ---------------------------------------------------------------- task loop

    def _task_rows(self, ctx: RunContext) -> dict[int, dict]:
        return {r["id"]: r for r in ctx.db.query("SELECT * FROM tasks WHERE run_id=?", (ctx.run_id,))}

    def _next_task(self, plan: Plan, rows: dict[int, dict]) -> PlanTask | None:
        """First runnable task in plan order, else the first blocked task not yet retried."""
        limits = self.cfg.factory.limits
        for t in plan.tasks:
            row = rows.get(t.id)
            if (row and row["status"] in RUNNABLE
                    and all(rows.get(d, {}).get("status") == "merged" for d in t.depends_on)):
                return t
        for t in plan.tasks:
            row = rows.get(t.id)
            if row and row["status"] == "blocked" and row["attempts"] <= limits.max_fix_attempts + 1:
                return t
        return None

    def _task_loop(self, ctx: RunContext, st: _RunState) -> None:
        while True:
            self._boundary(ctx)
            task = self._next_task(st.plan, self._task_rows(ctx))
            if task is None:
                break
            self._do_task(ctx, st, task)
        rows = self._task_rows(ctx)
        for t in st.plan.tasks:
            row = rows.get(t.id)
            if row is None or row["status"] not in RUNNABLE:
                continue
            dep = next((d for d in t.depends_on if rows.get(d, {}).get("status") != "merged"), None)
            if dep is None:
                continue
            reason = f"dependency {dep} {rows.get(dep, {}).get('status', 'missing')}"
            ctx.db.update("tasks", {"run_id": ctx.run_id, "id": t.id}, status="skipped",
                          blocked_reason=reason)
            row["status"] = "skipped"
            self.bus.emit(ctx.run_id, EventType.TASK_STATUS, ACTOR, f"task {t.id}: skipped",
                          task_id=t.id, status="skipped", attempts=row["attempts"])
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, f"task {t.id} skipped: {reason}",
                          task_id=t.id, reason=reason)

    def _set_task(self, ctx: RunContext, task_id: int, status: str, attempts: int,
                  review_rounds: int, model_key: str | None, branch: str, **cols) -> None:
        ctx.db.update("tasks", {"run_id": ctx.run_id, "id": task_id}, status=status,
                      attempts=attempts, review_rounds=review_rounds, model_key=model_key,
                      branch=branch, **cols)
        self.bus.emit(ctx.run_id, EventType.TASK_STATUS, ACTOR, f"task {task_id}: {status}",
                      task_id=task_id, status=status, attempts=attempts)

    def _developer_model(self, ctx: RunContext, attempts: int, retry: bool) -> str:
        ladder = self.cfg.models.ladder("developer")
        if not ladder:
            raise RuntimeError("no developer model available: check roles.developer in models.yaml")
        wants_up = retry or attempts >= self.cfg.factory.limits.max_fix_attempts
        if wants_up and len(ladder) > 1 and not self.budget_exhausted.get(ctx.run_id):
            return ladder[1]
        return ladder[0]

    def _fresh_branch(self, ctx: RunContext, branch: str, target: str) -> str:
        """(Re)create the task branch from the target head; returns that head (the gate base)."""
        ctx.git.reset_hard()
        ctx.git.checkout_new(branch, target)
        return ctx.git.head_sha()

    def _park(self, ctx: RunContext, task_id: int, branch: str, target: str, reason: str) -> None:
        """Keep a blocked task's edits committed on its branch, then return to the target."""
        try:
            if ctx.git.current_branch() == branch:
                sha = ctx.git.commit_all(f"chore(task-{task_id}): blocked work in progress\n\n{reason}")
                if sha:
                    self.bus.emit(ctx.run_id, EventType.GIT_COMMIT, ACTOR,
                                  f"kept blocked work of task {task_id} on {branch}",
                                  task_id=task_id, sha=sha, branch=branch, wip=True)
        except GitError as exc:
            self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR,
                          f"could not keep blocked work of task {task_id}; discarded",
                          task_id=task_id, error=str(exc))
            ctx.git.reset_hard()
        ctx.git.checkout(target)

    def _do_task(self, ctx: RunContext, st: _RunState, task: PlanTask) -> None:
        limits = self.cfg.factory.limits
        row = ctx.db.one("SELECT * FROM tasks WHERE run_id=? AND id=?", (ctx.run_id, task.id))
        attempts, rounds = row["attempts"] or 0, row["review_rounds"] or 0
        retry = attempts > limits.max_fix_attempts
        limit = attempts + 1 if retry else limits.max_fix_attempts + 1
        invocation = attempts + rounds
        rounds_base = rounds if retry else 0  # the retry gets its own review rounds
        branch = f"autominds/task-{task.id}"
        failure = st.last_failure.get(task.id)
        extra = ""
        if retry:
            failure = failure or row["blocked_reason"] or ""
            extra = "\n\n## Repo context\n" + st.context_md
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                          f"retry blocked task {task.id} once on a fresh branch", task_id=task.id)
        ladder0 = self.cfg.models.ladder("developer")[:1]
        review_items: list[str] = []
        base_ref: str | None = None
        model: str | None = None
        escalated = False

        def counters() -> None:
            ctx.db.update("tasks", {"run_id": ctx.run_id, "id": task.id}, attempts=attempts,
                          review_rounds=rounds)

        while attempts < limit:
            self._boundary(ctx)
            model = self._developer_model(ctx, attempts, retry)
            if ladder0 and model != ladder0[0] and not escalated:
                escalated = True
                self.bus.emit(ctx.run_id, EventType.ESCALATION, ACTOR,
                              f"task {task.id}: escalating {ladder0[0]} -> {model}",
                              task_id=task.id, **{"from": ladder0[0], "to": model})
            if base_ref is None:
                base_ref = self._fresh_branch(ctx, branch, st.target)
            self._set_task(ctx, task.id, "developing", attempts, rounds, model, branch)
            brief = build_brief(ctx, task, st.spec, st.scout.repo_map, failure=failure,
                                review_items=review_items)
            if extra:
                brief.failure = (brief.failure or "") + extra
            result = self._station(
                ctx, "developer",
                partial(self.hands.run, brief, ctx.workdir, model, self.gateway_url,
                        limits.hands_timeout_s, invocation),
                task.id, model_key=model, skip_done=False)
            invocation += 1
            if not result.ok:
                failure = result.error or "the hands failed without an error message"
                attempts += 1
                counters()
                continue

            self._set_task(ctx, task.id, "gating", attempts, rounds, model, branch)
            gate = self._station(
                ctx, "gate",
                partial(run_gate, ctx, task, st.spec, st.scout.commands, base_ref, st.before,
                        st.scout.baseline),
                task.id, skip_done=False)
            if not gate.passed:
                failure = gate.failure_text
                attempts += 1
                counters()
                continue

            self._set_task(ctx, task.id, "reviewing", attempts, rounds, model, branch)
            review = self._station(
                ctx, "reviewer",
                partial(run_reviewer, ctx, task, st.spec, ctx.git.diff(base_ref, None), gate,
                        st.standards.checklist, model, rounds + 1),
                task.id, skip_done=False)
            open_items: list[str] = []
            if review.verdict == "changes_requested":
                if rounds - rounds_base < limits.max_review_rounds:
                    review_items = [i.text for i in review.items]
                    failure = None
                    rounds += 1
                    counters()
                    continue
                open_items = [i.text for i in review.items]

            try:
                self._station(ctx, "merge", partial(run_merge, ctx, task, st.target), task.id,
                              skip_done=False)
            except GitError as exc:
                failure = f"merge conflict: {exc}"
                attempts += 1
                counters()
                base_ref = None  # the next attempt starts again from the current target
                continue
            if review.verdict == "changes_requested":
                self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, "merged with open review items",
                              task_id=task.id, items=open_items)
            if gate.tests is not None:
                st.before = gate.tests
            st.last_failure.pop(task.id, None)
            self._set_task(ctx, task.id, "merged", attempts, rounds, model, branch)
            return

        reason = _first_line(failure)
        st.last_failure[task.id] = failure or ""
        self._park(ctx, task.id, branch, st.target, reason)
        self._set_task(ctx, task.id, "blocked", attempts, rounds, model, branch,
                       blocked_reason=reason)
