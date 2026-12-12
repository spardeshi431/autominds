"""Orchestrator: the run state machine.

scout -> standards -> analyst -> planner, then per task hands -> gate -> reviewer -> merge with
fix attempts, one model escalation, blocking, one retry of blocked tasks, and skipping of tasks
whose dependencies never merged. Runs resume from DB state after a crash or a pause.

Per-run options (`RunOptions`) stop a run after the spec, the plan, the reviews (stacked task
branches, the target untouched) or the merges, and switch push, final QA and deploy off; the
stations they leave out are recorded as `skipped`, and the report always runs.
"""
from __future__ import annotations

import json
import re
import secrets
import shlex
import shutil
import threading
import time
import traceback
from datetime import timedelta
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

from autominds.artifacts import Plan, PlanTask, Review, Spec
from autominds.clock import FreezeClock
from autominds.config import AppConfig, ClockCfg
from autominds.db import DB, now_iso
from autominds.delivery import DeliveryService, push_approved
from autominds.events import EventBus, EventType
from autominds.gateway.core import QUOTA_STATUS, Gateway, GatewayError
from autominds.github.client import GitHubClient
from autominds.github.connection import load_token
from autominds.github.git_auth import redact, remote_env_factory
from autominds.github.pr_sync import PrRef, PrSync, remote_branch_name
from autominds.hands.base import Hands
from autominds.hands.brief import build_brief
from autominds.human import HumanBroker
from autominds.intake import IntakeRunner, build_adapters, pending_change_requests
from autominds.llm import LLM
from autominds.review_threads import OPEN, ReviewSync, ThreadReply, ThreadStore, brief_line
from autominds.runoptions import SKIPPABLE, RunOptions
from autominds.stations.analyst import _write as write_spec
from autominds.stations.analyst import run_analyst, update_spec
from autominds.stations.base import RunContext
from autominds.metrics import (BUDGET_DECISION, BUDGET_SKIPPED, MERGED_WITH_ISSUES,
                               TEST_MODS_APPROVED)
from autominds.stations.gate import GateResult, lint_baseline, run_gate
from autominds.stations.merge import commit_task, run_merge
from autominds.stations.deployer import SmokeResult, run_smoke
from autominds.stations.developer_reply import run_developer_reply
from autominds.stations.planner import _task_row, cr_record, replan, run_planner
from autominds.stations.qa import Acceptance, run_final_qa
from autominds.stations.reporter import run_report
from autominds.stations.reviewer import review_diff, run_reviewer
from autominds.stations.scout import ScoutResult, redetect_commands, refresh_commands, run_scout
from autominds.stations.standards import SkillDoc, StandardsResult, run_standards
from autominds.status_reporter import StatusReporter
from autominds.stops import STOPS
from autominds.workspace.detect import Commands
from autominds.workspace.git import Git, GitError
from autominds.workspace.repomap import RepoMap, build_repo_map
from autominds.workspace.shell import Shell
from autominds.workspace.testdiff import is_test_file
from autominds.workspace.testparse import TestResult

ACTOR = "orchestrator"
# the role ladder each station calls through the gateway; an empty one would fail mid-run
STATION_ROLES = ("scout", "standards", "analyst", "planner", "developer", "reviewer", "qa",
                 "reporter")
CONTEXT_CHARS = 14_000  # the scout caps context.md at 12k; its rules section is never cut
TRACEBACK_CHARS = 4000
IN_FLIGHT = ("developing", "gating", "reviewing")
RUNNABLE = ("pending", *IN_FLIGHT)
INTERRUPTED = "interrupted; redone on resume"
STALE = "process restarted while running"
RETRY = "retry blocked task {id} once on a fresh branch"
ERROR_TB_CHARS = 2000
STATION_AGENT = {"final_qa": "qa", "final_qa_recheck": "qa", "deploy": "deployer",
                 "report": "reporter"}
COVERAGE_TITLE = "Coverage: tests for "
COVERAGE_DECISION = "coverage task added"
COVERAGE_FILES = 8
FREEZE = "freeze"
MIN_HANDS_S = 60
CHECKPOINT_RETRY = timedelta(seconds=60)
PUSH_RETRY = timedelta(seconds=60)  # a failed push is retried at a boundary this often
FINAL_PUSH_TRIES = 3
FINAL_PUSH_WAIT_S = 15
FINAL_STATIONS = ("final_qa", "final_qa_recheck", "deploy", "report")
AWAITING = "awaiting_change_requests"
AWAITING_DECISION = "awaiting change requests until the wind-down"
CR_POLL_S = 5.0
AUTO_RETRIES = 3  # a failure outside a task attempt: run the sequence again before failing
CR_TRIES = 3  # tries to apply one change request before it is marked failed
AUTO_RETRY_WAIT_S = 60
# a task's finished states: `reviewed` is review mode's (its work on a stacked branch, unmerged),
# and a dependency in either state is satisfied
# `merged_with_issues`: merged while review items were still open (counts as merged)
DONE = ("merged", "reviewed", MERGED_WITH_ISSUES)
BUDGET_GRACE = 1.1  # past the token budget by this factor: no new task starts
TEST_MODS_REJECTED = "do not modify existing tests; satisfy them"
TEST_MOD_DIFF_CHARS = 3000  # of the test diff shown to the human
SKIPPED_BY_OPTION = "run option"
# review on GitHub (RunOptions.github_review)
GH_NOT_CONNECTED = "GitHub review off: not connected"
GH_NEEDS_THREADS = "GitHub review needs review threads; reviewing locally"
GH_NO_PUSH = "GitHub review off: push is off"
GH_LOCAL = "GitHub unavailable — reviewed locally"
GH_RESTARTED = "GitHub PR closed after a restart; reviewed locally"
GH_SETUP_FAILED = "GitHub review off: setup failed"
GH_OUTPUT_CHARS = 1000  # of a failed PR-branch push, in the decision
# a fast-forward push refused because the remote branch holds other commits
_NON_FAST_FORWARD = re.compile(r"\[rejected\].*\((non-fast-forward|fetch first)\)")


class _Stop(Exception):
    """Raised at a step boundary, or when a step ends, once the run was paused or aborted."""

    def __init__(self, status: str, reason: str | None = None):
        super().__init__(status)
        self.status = status
        self.reason = reason


STOP_STATUS = {"abort": "aborted", "pause": "paused"}


class _Freeze(Exception):
    """Raised inside a task attempt when the final or frozen phase begins."""


class _LateChange(Exception):
    """Raised before a final station when a change request is waiting: back to the task loop."""


@dataclass
class _RunState:
    target: str
    scout: ScoutResult
    standards: StandardsResult
    spec: Spec
    plan: Plan
    context_md: str
    before: TestResult | None


@dataclass
class _TaskRun:
    """Mutable state of one task while the orchestrator works on it."""
    task: PlanTask
    branch: str
    attempts: int
    rounds: int
    rounds_base: int  # review rounds used before this call; the retry gets its own allowance
    invocation: int  # hands invocation index (ruling 5)
    retry: bool
    failure: str | None
    review_items: list[str] = field(default_factory=list)
    base_ref: str | None = None
    model: str | None = None
    wind_down_attempt: bool = False
    head_sha: str | None = None  # the merge commit, or in review mode the reviewed branch tip
    # review threads (factory.review_threads): the key of this branch's threads, the attempt
    # count when the branch was created; an attempt that fails on the same branch keeps it
    thread_attempt: int = 0
    keep_threads: bool = False  # a resume redoes the round on a fresh branch: same threads
    # the last round's thread changes, for mirroring them (Task 4)
    developer_replies: list[ThreadReply] = field(default_factory=list)
    review_sync: ReviewSync | None = None
    # review on GitHub: this branch's pull request (None: reviewed locally), and the
    # thread_attempt whose branch fell back to local review after a GitHub failure
    pr: PrRef | None = None
    gh_local: int | None = None


def _local_now() -> datetime:
    return datetime.now().astimezone()


def _out_of_quota(exc: BaseException | None) -> bool:
    """The gateway refused because every model is out of quota (anywhere in the cause chain)."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, GatewayError) and exc.status == QUOTA_STATUS:
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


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
        self.human = HumanBroker(db, bus, cfg.factory.limits.question_timeout_s)
        self.stops = STOPS  # kills a run's child processes on abort or pause
        self.budget_exhausted: dict[str, bool] = {}
        self._lock = threading.RLock()
        self._threads: dict[str, threading.Thread] = {}
        self._active: set[str] = set()
        self._flags: dict[str, str] = {}
        self._phases: dict[str, str | None] = {}
        self._checkpoint_failed: dict[str, datetime] = {}  # run -> time of the failed push
        self._wake: dict[str, threading.Event] = {}  # interrupts an idle wait on pause/abort
        self._push_seen_failing: dict[str, datetime] = {}  # run -> when a retry was last due
        self._options: dict[str, RunOptions] = {}  # run -> its options (fixed at creation)
        self._pr_syncs: dict[str, PrSync | None] = {}  # run -> its GitHub mirror (None: off)
        self.github_transport = None  # tests: an httpx transport faking GitHub
        self.github_clock: Callable[[], float] = time.monotonic
        self.github_sleep: Callable[[float], None] = time.sleep
        self.cr_poll_s = CR_POLL_S
        self.auto_retry_wait_s = AUTO_RETRY_WAIT_S

    # ---------------------------------------------------------------- public API

    def check_ladders(self) -> None:
        """Fail fast (ValueError) when a station's role ladder has no allowed model."""
        empty = [r for r in STATION_ROLES if not self.cfg.models.ladder(r)]
        if empty:
            raise ValueError("no allowed model for role(s) " + ", ".join(empty)
                             + ": check `roles` in models.yaml (open-weight models only in "
                             "competition mode)")

    def create_run(self, problem: str, repo_url: str | None, target_branch: str = "main",
                   standards_docs: list[Path] | None = None, freeze_at: str | None = None,
                   checkpoint_at: str | None = None, options: RunOptions | None = None,
                   created_by: str | None = None, github_repo: str | None = None) -> str:
        ClockCfg(freeze_at=freeze_at, checkpoint_at=checkpoint_at)  # a bad HH:MM raises ValueError
        self.check_ladders()
        options = options or RunOptions()
        if options.delivery == "deploy" and options.environment not in self.cfg.factory.environments:
            raise ValueError(f"unknown deploy environment {options.environment!r}; configure it "
                             "under `environments` in factory.yaml")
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
        self.db.insert("runs", id=run_id, created_at=self.now().astimezone(timezone.utc).isoformat(),
                       status="created",
                       repo_url=repo_url, target_branch=target_branch, problem=problem,
                       workdir=str(self._run_dir(run_id) / "repo"), freeze_at=freeze_at,
                       checkpoint_at=checkpoint_at, human_inputs=0, external_inputs=0,
                       push_failing=0, options_json=options.model_dump_json(), github_repo=github_repo)
        self.bus.emit(run_id, EventType.RUN_CREATED, ACTOR, f"run created: {problem[:120]}",
                      repo_url=repo_url, target_branch=target_branch, standards_docs=copied,
                      options=options.model_dump(), **({"by": created_by} if created_by else {}))
        return run_id

    def start(self, run_id: str) -> threading.Thread:
        return self._launch(run_id, ("created",), resuming=False)

    def resume(self, run_id: str) -> threading.Thread:
        return self._launch(run_id, ("failed", "paused"), resuming=True)

    def pause(self, run_id: str) -> None:
        """Stop a running run now: its coding agent and commands are killed, and the step they
        were in is redone on resume."""
        with self._lock:
            self._run_row(run_id)
            if run_id in self._active and self._flags.get(run_id) != "abort":
                self._request_stop(run_id, "pause")

    def abort(self, run_id: str) -> None:
        """End a run for good. A running one stops within seconds: its coding agent and
        commands are killed instead of being waited for."""
        with self._lock:
            row = self._run_row(run_id)
            if run_id in self._active:
                self._request_stop(run_id, "abort")
            elif row["status"] in ("created", "paused", "failed"):
                self._finish(run_id, "aborted")

    def _request_stop(self, run_id: str, action: str) -> None:
        """Caller holds the lock. The request is saved first, so a restart honours it."""
        self._flags[run_id] = action
        self.db.update("runs", {"id": run_id}, stop_requested=action)
        self._wake_up(run_id)
        self.stops.stop(run_id)

    def _wake_up(self, run_id: str) -> None:
        event = self._wake.get(run_id)
        if event is not None:
            event.set()

    def _idle(self, ctx: RunContext, seconds: float) -> None:
        """Sleep between polls; a pause or abort ends the sleep at once."""
        event = self._wake.setdefault(ctx.run_id, threading.Event())
        event.wait(seconds)
        event.clear()

    def wait(self, run_id: str, timeout_s: float | None = None) -> str:
        thread = self._threads.get(run_id)
        if thread is not None:
            thread.join(timeout_s)
        return self._run_row(run_id)["status"]

    def recover_stale(self) -> list[str]:
        """`running` runs with no live thread in this process: one whose abort or pause was
        asked before the process died ends `aborted` or `paused`; the others become `failed`
        (resumable) and are returned, to be resumed."""
        with self._lock:
            stale = [r for r in self.db.query("SELECT id, stop_requested FROM runs "
                                              "WHERE status='running'")
                     if r["id"] not in self._active]
            resumable = []
            for row in stale:
                asked = STOP_STATUS.get(row["stop_requested"] or "")
                if asked:
                    self._finish(row["id"], asked)
                else:
                    self._finish(row["id"], "failed", STALE)
                    resumable.append(row["id"])
        return resumable

    # ---------------------------------------------------------------- lifecycle

    def _run_dir(self, run_id: str) -> Path:
        return Path(self.cfg.factory.runs_dir).resolve() / run_id

    def _run_row(self, run_id: str) -> dict:
        row = self.db.one("SELECT * FROM runs WHERE id=?", (run_id,))
        if row is None:
            raise ValueError(f"unknown run {run_id}")
        return row

    def _opts(self, run_id: str) -> RunOptions:
        options = self._options.get(run_id)
        if options is None:
            options = RunOptions.from_json(self._run_row(run_id).get("options_json"))
            self._options[run_id] = options
        return options

    def _push_on(self, ctx: RunContext) -> bool:
        """This run may push its target by itself (after a merge, at the checkpoint, at the end):
        only a run that merges, and only once a human approved a push of it in the portal."""
        return self._opts(ctx.run_id).merges and push_approved(self.db, ctx.run_id)

    def _launch(self, run_id: str, allowed: tuple[str, ...], resuming: bool) -> threading.Thread:
        with self._lock:
            status = self._run_row(run_id)["status"]
            if run_id in self._active or status not in allowed:
                verb = "resume" if resuming else "start"
                raise ValueError(f"cannot {verb} run {run_id} in status {status!r}")
            self.check_ladders()
            self._flags.pop(run_id, None)
            self.stops.clear(run_id)
            self._active.add(run_id)
            self.db.update("runs", {"id": run_id}, status="running", error=None,
                           stop_requested=None)
            thread = threading.Thread(target=self._run, args=(run_id, resuming),
                                      name=f"autominds-{run_id}", daemon=True)
            self._threads[run_id] = thread
        thread.start()
        return thread

    def _run(self, run_id: str, resuming: bool) -> None:
        status, error, tb = "failed", "run thread ended without finishing", ""
        intake: IntakeRunner | None = None
        reporter: StatusReporter | None = None
        try:
            row = self._run_row(run_id)
            ctx = self._context(row)
            reporter = StatusReporter(self.cfg.status, self.db, self.bus, run_id)
            reporter.start()
            if self.cfg.factory.intake_adapters:
                intake = IntakeRunner(build_adapters(self.cfg.factory.intake_adapters), self.db,
                                      self.bus, run_id)
                intake.start()
            self.bus.emit(run_id, EventType.RUN_STARTED, ACTOR,
                          "run resumed" if resuming else "run started", resumed=resuming)
            if resuming:
                self._recover_db(ctx)
            self._execute_with_retries(ctx, row, resuming)
            status, error = "done", None
        except _Stop as stop:
            status, error = stop.status, stop.reason
        except Exception as exc:  # noqa: BLE001 - any failure ends the run as failed, resumable
            status, error, tb = "failed", f"{type(exc).__name__}: {exc}", traceback.format_exc()
        except BaseException as exc:  # the thread dies: record it as failed, never as done
            error, tb = f"{type(exc).__name__}: {exc}", traceback.format_exc()
            raise
        finally:
            if intake is not None:
                intake.stop()
            for agent in self.db.query("SELECT agent FROM agent_state WHERE run_id=?", (run_id,)):
                self.bus.set_agent(run_id, agent["agent"], "idle")
            with self._lock:
                self._active.discard(run_id)
                if self._flags.pop(run_id, None) == "abort" and status != "done":
                    status = "aborted"
                self._finish(run_id, status, error, tb)
            if reporter is not None:
                reporter.stop()  # after the run row is final: its last post reports the end state
            sync = self._pr_syncs.pop(run_id, None)
            if sync is not None:
                try:
                    sync.close()
                except Exception:  # noqa: BLE001, S110 - the run's end state is already recorded
                    pass

    def _execute_with_retries(self, ctx: RunContext, row: dict, resuming: bool) -> None:
        """A failure outside a task attempt (a clone blip, a model's bad output in a station, a
        plan that would not validate) is retried like a resume, after a wait that still honours
        pause and abort, before the run is marked failed. Not a human input."""
        tries = 0
        while True:
            try:
                self._execute(ctx, row, resuming)
                return
            except _Stop:
                raise
            except Exception as exc:  # retried, then re-raised as the run's failure
                self._stop_now(ctx)  # a step that died because the run was stopped
                if _out_of_quota(exc):
                    self._quota_pause(ctx, "a model call")
                if tries >= AUTO_RETRIES:
                    raise
                tries += 1
                error = f"{type(exc).__name__}: {exc}"
                self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR, f"run step failed: {error}",
                              error=error, traceback=traceback.format_exc()[-ERROR_TB_CHARS:])
                self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                              f"automatic retry {tries}/{AUTO_RETRIES}", error=error,
                              wait_s=self.auto_retry_wait_s)
            if self.auto_retry_wait_s > 0:
                self._idle(ctx, self.auto_retry_wait_s)  # a pause or abort ends the wait early
            self._boundary(ctx)  # raises _Stop when a pause or abort arrived meanwhile
            self._recover_db(ctx)
            row, resuming = self._run_row(ctx.run_id), True

    def _finish(self, run_id: str, status: str, error: str | None = None, tb: str = "") -> None:
        self.db.update("runs", {"id": run_id}, status=status, error=error, stop_requested=None)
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
        overrides = {k: row[k] for k in ("freeze_at", "checkpoint_at") if row.get(k)}
        # an explicit per-run time is for rehearsals: anchored to the run's start, no event date
        anchor = datetime.fromisoformat(row["created_at"]) if overrides else None
        clock = FreezeClock(factory.clock.model_copy(update=overrides), now=self.now, anchor=anchor)
        return RunContext(run_id=run_id, cfg=self.cfg, db=self.db, bus=self.bus, shell=shell,
                          git=Git(shell, run_id, workdir,
                                  remote_env=remote_env_factory(self.cfg.factory.data_dir),
                                  expected_remote=row.get("repo_url")),
                          llm=llm, workdir=workdir,
                          art_dir=run_dir / "artifacts", human=self.human, clock=clock)

    # ---------------------------------------------------------------- run sequence

    def _execute(self, ctx: RunContext, row: dict, resuming: bool) -> None:
        target = row["target_branch"] or "main"
        stop_after = self._opts(ctx.run_id).stop_after
        scout = self._station(ctx, "scout", lambda: self._scout(ctx, row["repo_url"], target),
                              load=lambda: self._load_scout(ctx),
                              detail=lambda r: json.dumps({"greenfield": r.greenfield}))
        if resuming:
            self._recover_workspace(ctx)  # a stale index.lock from the crash, then reset --hard
            ctx.git.checkout(target)
        standards = self._station(ctx, "standards", lambda: run_standards(ctx, self._docs(ctx)),
                                  load=lambda: self._load_standards(ctx))
        context_md = ctx.read_artifact("context.md")[:CONTEXT_CHARS]
        spec = self._station(ctx, "analyst", lambda: self._analyse(ctx, row["problem"], context_md),
                             load=lambda: Spec.model_validate_json(ctx.read_artifact("spec.json")))
        if stop_after == "spec":
            self._finish_applying(ctx, spec_version=1)  # the analyst station is recorded done
            self._stop_early(ctx)
            return
        planned: dict[str, Spec] = {}

        def plan_fn() -> Plan:
            planned["spec"] = self._update_specs(ctx, spec)
            return self._plan(ctx, planned["spec"], context_md, scout)

        plan = self._station(ctx, "planner", plan_fn,
                             load=lambda: Plan.model_validate_json(ctx.read_artifact("plan.json")))
        # a request is applied once tasks for it exist: the analyst's (spec v1) ones with the
        # first plan; later ones only when the planner ran here, on a spec holding them
        self._finish_applying(ctx, spec_version=None if "spec" in planned else 1,
                              plan_version=plan.version)
        spec = planned.get("spec", spec)
        if stop_after == "plan":
            self._stop_early(ctx)
            return
        st = _RunState(target=target, scout=scout, standards=standards, spec=spec, plan=plan,
                       context_md=context_md, before=self._before(ctx, target, scout.baseline))
        self._task_loop(ctx, st)
        while True:
            if self._run_row(ctx.run_id).get("push_failing"):
                self._final_push(ctx, target)  # retry a failed push before the long final stations
            late = False
            try:
                late = self._final_stations(ctx, st)
            finally:
                if not late:
                    self._final_push(ctx, target)
            if not late:
                self._request_delivery(ctx)
            if not late and not self._await_change_requests(ctx):
                return
            # a change request arrived after the task loop: apply it, then rerun the final stations
            self._boundary(ctx)
            if self._apply_change_requests(ctx, st):
                self._supersede_final(ctx)
            self._task_loop(ctx, st)

    def _final_stations(self, ctx: RunContext, st: _RunState) -> bool:
        """Final QA (+ coverage), deploy and report. True when a pending change request sent the
        run back to the task loop before one of them. An error in final QA or deploy is recorded
        and never skips the report. Final QA and deploy run only when the run options keep them."""
        target = st.target
        options = self._opts(ctx.run_id)
        try:
            self._skip_stations(ctx, upto="final_qa")
            # frozen: no final QA and no deploy, only the report
            if self._phase(ctx) != "frozen" and options.runs_final_qa:
                self._late_change_check(ctx)
                try:
                    acceptance = self._station(
                        ctx, "final_qa",
                        lambda: run_final_qa(ctx, st.spec, st.scout.commands, target),
                        load=lambda: Acceptance.model_validate_json(
                            ctx.read_artifact("acceptance.json")))
                    self._coverage(ctx, st, acceptance)
                except (_Stop, _LateChange):
                    raise
                except Exception as exc:  # noqa: BLE001 - the report must still be written
                    self._final_error(ctx, "final QA", exc)
            self._skip_stations(ctx, upto="deploy")
            if self._phase(ctx) != "frozen" and options.runs_deploy:
                self._late_change_check(ctx)
                try:
                    self._station(ctx, "deploy",
                                  lambda: self._deploy(ctx, st.scout.commands, target),
                                  detail=lambda r: r.station_detail())
                except (_Stop, _LateChange):
                    raise
                except Exception as exc:  # noqa: BLE001 - the report must still be written
                    self._final_error(ctx, "deploy", exc)
            self._late_change_check(ctx)
            self._station(ctx, "report", lambda: run_report(ctx))
        except _LateChange:
            return True
        return False

    def _stop_early(self, ctx: RunContext) -> None:
        """A run that stops after the spec or the plan: the later stations are recorded skipped,
        a change request still pending is deferred, and the report is written. Nothing is
        merged or pushed."""
        self._skip_stations(ctx)
        self._defer_change_requests(
            ctx, f"the run stops after the {self._opts(ctx.run_id).stop_after}")
        self._station(ctx, "report", lambda: run_report(ctx))

    def _skip_stations(self, ctx: RunContext, upto: str = SKIPPABLE[-1]) -> None:
        """Once per station the run options leave out, up to `upto` in pipeline order (so the
        timeline keeps that order): a `skipped` stations row and a decision."""
        allowed = SKIPPABLE[:SKIPPABLE.index(upto) + 1]
        for name in (n for n in self._opts(ctx.run_id).skipped_stations() if n in allowed):
            if ctx.db.one("SELECT 1 FROM stations WHERE run_id=? AND name=? AND task_id IS NULL "
                          "AND status='skipped'", (ctx.run_id, name)) is not None:
                continue
            ts = now_iso()
            ctx.db.insert("stations", run_id=ctx.run_id, name=name, task_id=None,
                          status="skipped", started_at=ts, ended_at=ts, detail=SKIPPED_BY_OPTION)
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                          f"skipped {name} ({SKIPPED_BY_OPTION})", station=name)

    def _final_error(self, ctx: RunContext, what: str, exc: Exception) -> None:
        self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR,
                      f"{what} failed: {type(exc).__name__}: {exc}; continuing to the report",
                      error=f"{type(exc).__name__}: {exc}",
                      traceback=traceback.format_exc()[-ERROR_TB_CHARS:])

    def _late_change_check(self, ctx: RunContext) -> None:
        """Before a final station: a change request waiting in the normal phase sends the run
        back to the task loop; in a later phase it is deferred."""
        if not self._crs(ctx, "pending", "applying"):
            return
        if self._phase(ctx) == "normal":
            raise _LateChange()
        self._defer_change_requests(ctx)

    def _supersede_final(self, ctx: RunContext) -> None:
        """A change request was applied after the final stations: they run again."""
        marks = ",".join("?" for _ in FINAL_STATIONS)
        where = f"run_id=? AND task_id IS NULL AND status='done' AND name IN ({marks})"
        names = [r["name"] for r in ctx.db.query(f"SELECT name FROM stations WHERE {where} "
                                                 "ORDER BY id", (ctx.run_id, *FINAL_STATIONS))]
        if not names:
            return
        ctx.db.execute(f"UPDATE stations SET status='superseded' WHERE {where}",
                       (ctx.run_id, *FINAL_STATIONS))
        self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                      "final stations superseded by a change request; they run again",
                      stations=names)

    def _await_change_requests(self, ctx: RunContext) -> bool:
        """After the report, with an active clock: stay `running` and wait for a change request
        until the wind-down. True when one arrived; False to finish (no active clock, waiting
        disabled, the run stops early, or the wind-down began). Pause, abort, the clock and
        checkpoint still apply. A review or merge run finishes after its report; a change
        request still pending is deferred, never left silently pending."""
        stop_after = self._opts(ctx.run_id).stop_after
        if stop_after != "full":
            self._defer_change_requests(ctx, f"the run stops after the {stop_after}")
            return False
        if (not self.cfg.factory.await_change_requests or ctx.clock is None
                or ctx.clock.minutes_left() is None):
            return False
        announced = False
        try:
            while True:
                self._boundary(ctx)
                if self._phase(ctx) != "normal":
                    self._defer_change_requests(ctx)
                    if announced:
                        self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                                      "wind-down: no longer waiting for change requests")
                    return False
                if self._crs(ctx, "pending", "applying"):
                    return True
                if not announced:
                    announced = True
                    ctx.db.update("runs", {"id": ctx.run_id}, current_station=AWAITING)
                    left = ctx.clock.minutes_left() or 0
                    self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                                  f"{AWAITING_DECISION} ({left - ctx.clock.cfg.wind_down_min:.0f} "
                                  "min)", minutes_to_freeze=round(left, 1))
                    ctx.agent(ACTOR, "waiting", "awaiting change requests")
                self._idle(ctx, self.cr_poll_s)
        finally:
            if announced:
                ctx.agent(ACTOR, "idle")

    def _defer_change_requests(self, ctx: RunContext, why: str | None = None) -> None:
        """Past the normal phase (or in a run that stops early) no change request is applied:
        say so instead of leaving it silently pending."""
        phase = self._phase(ctx)
        why = why or f"the {phase} phase starts no new work"
        for c in self._crs(ctx, "pending"):
            ctx.db.update("change_requests", {"id": c["id"]}, status="deferred")
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                          f"change request {c['id']} deferred: {why}", cr_id=c["id"],
                          phase=phase)

    def _final_push(self, ctx: RunContext, target: str) -> None:
        """Always push the target at the end, whatever the phase and even when a station raised:
        it retries any earlier failed push, a few times unless frozen. Never raises. Only when the
        run pushes (its options over `factory.push`)."""
        if not self._push_on(ctx):
            return
        try:
            if not ctx.git.has_remote():
                return
            for n in range(FINAL_PUSH_TRIES):
                pushed = ctx.git.push(target)
                if pushed or n + 1 == FINAL_PUSH_TRIES or self._phase(ctx) == "frozen":
                    break
                self._idle(ctx, FINAL_PUSH_WAIT_S)
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, "final push", pushed=pushed)
        except Exception as exc:  # noqa: BLE001 - must not mask the stations' own exception
            self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR, f"final push failed: {exc}")

    def _request_delivery(self, ctx: RunContext) -> None:
        """After the report: the push or deployment the run's delivery option asks for, created
        `awaiting_approval` (once per report). Nothing is pushed or deployed until a human
        approves it in the portal. A push already approved needs no new request: the final push
        took care of it. Never raises."""
        options = self._opts(ctx.run_id)
        if options.delivery == "local" or not options.merges:
            return
        try:
            if options.delivery == "push" and push_approved(self.db, ctx.run_id):
                return
            report = self._done_row(ctx.run_id, "report", None)
            row = DeliveryService(self.cfg, self.db, self.bus).request_after_run(
                ctx.run_id, options.delivery, options.environment,
                since=report["ended_at"] if report else None)
            if row is not None:
                self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                              f"{options.delivery} requested; it waits for an approval in the "
                              "portal", delivery_id=row["id"])
        except Exception as exc:  # noqa: BLE001 - the run's work is done; a request is extra
            self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR,
                          f"delivery request failed: {type(exc).__name__}: {exc}")

    # ---------------------------------------------------------------- coverage task

    def _coverage_row(self, ctx: RunContext) -> dict | None:
        return ctx.db.one("SELECT * FROM tasks WHERE run_id=? AND title LIKE ? ORDER BY id LIMIT 1",
                          (ctx.run_id, COVERAGE_TITLE + "%"))

    def _deploy(self, ctx: RunContext, commands: Commands, target: str) -> SmokeResult:
        """The `deploy` station is a smoke run of the shipped code (start, probe, stop): it
        deploys nothing. A resume or a failed task can leave another branch checked out."""
        ctx.git.reset_hard()
        ctx.git.checkout(target)
        return run_smoke(ctx, commands)

    def _reconcile_coverage(self, ctx: RunContext, st: _RunState) -> dict | None:
        """Heal a crash between the plan write and the tasks row: the coverage task must exist in
        both, or it is silently never run. Returns the tasks row."""
        row = self._coverage_row(ctx)
        in_plan = next((t for t in st.plan.tasks if t.title.startswith(COVERAGE_TITLE)), None)
        if row is not None and in_plan is None:
            self._append_to_plan(ctx, st, PlanTask.model_validate_json(row["spec_json"]))
        elif in_plan is not None and row is None:
            _task_row(ctx, in_plan)
            row = self._coverage_row(ctx)
        return row

    def _coverage(self, ctx: RunContext, st: _RunState, acceptance: Acceptance) -> None:
        """After the first final QA: at most one `test` task for the uncovered ACs (ruling 4).
        The plan entry, the tasks row and the decision event are persistent markers, so a resume
        never adds a second one; it only finishes the task and the recheck."""
        existing = self._reconcile_coverage(ctx, st)
        done = ctx.db.one("SELECT 1 FROM events WHERE run_id=? AND type=? AND summary=?",
                          (ctx.run_id, str(EventType.DECISION), COVERAGE_DECISION)) is not None
        if existing is None:
            uncovered = [r.ac for r in acceptance.rows if r.status == "uncovered"]
            normal = ctx.clock is None or ctx.clock.phase() == "normal"
            if (done or not acceptance.mapped or not uncovered or not normal
                    or self.budget_exhausted.get(ctx.run_id)):
                return
            task = self._add_coverage_task(ctx, st, uncovered)
            self._decide_once(ctx, COVERAGE_DECISION, task_id=task.id, acs=uncovered)
            self._do_task(ctx, st, task)
        else:
            if not done:
                self._decide_once(ctx, COVERAGE_DECISION, task_id=existing["id"])
            task = next(t for t in st.plan.tasks if t.id == existing["id"])
            if existing["status"] in RUNNABLE:
                if self._phase(ctx) == "normal":
                    self._do_task(ctx, st, task)
                else:
                    self._skip_freeze(ctx, [task.id])
        if self._phase(ctx) == "frozen":
            return
        self._late_change_check(ctx)
        self._station(
            ctx, "final_qa_recheck",
            lambda: run_final_qa(ctx, st.spec, st.scout.commands, st.target), load=lambda: None)

    def _append_to_plan(self, ctx: RunContext, st: _RunState, task: PlanTask) -> None:
        st.plan = st.plan.model_copy(update={"version": st.plan.version + 1,
                                             "tasks": [*st.plan.tasks, task]})
        ctx.write_artifact("plan.json", st.plan)
        ctx.write_artifact(f"plan_v{st.plan.version}.json", st.plan)
        ctx.write_artifact("plan.md", st.plan.to_markdown())

    def _add_coverage_task(self, ctx: RunContext, st: _RunState, ids: list[str]) -> PlanTask:
        tracked = ctx.shell.run(ctx.run_id, "orchestrator", "git ls-files", ctx.workdir).output
        files = [f for f in tracked.splitlines() if f and is_test_file(f)][:COVERAGE_FILES]
        top = max([t.id for t in st.plan.tasks] + list(self._task_rows(ctx)))
        joined = ", ".join(ids)
        task = PlanTask(id=top + 1, title=f"{COVERAGE_TITLE}{joined}", kind="test",
                        goal=f"Add tests that verify {joined} as written in the spec",
                        acceptance=ids, contract_items=[], files=files,
                        tests_to_add=[f"test for {i}" for i in ids])
        self._append_to_plan(ctx, st, task)  # plan first, then the row, then the decision
        _task_row(ctx, task)
        return task

    # ---------------------------------------------------------------- change requests

    def _crs(self, ctx: RunContext, *statuses: str) -> list[dict]:
        marks = ",".join("?" for _ in statuses)
        return ctx.db.query(f"SELECT * FROM change_requests WHERE run_id=? AND status IN ({marks}) "
                            "ORDER BY id", (ctx.run_id, *statuses))

    def _analyse(self, ctx: RunContext, problem: str, context_md: str) -> Spec:
        """Analyst station body: change requests received so far are part of the problem. They
        stay `applying` until the station is recorded done, so a crash re-folds them in."""
        crs = self._crs(ctx, "pending", "applying")
        for c in crs:
            ctx.db.update("change_requests", {"id": c["id"]}, status="applying", spec_version=1)
        text = problem + "".join(f"\n\n## Change request\n{c['text']}" for c in crs)
        return run_analyst(ctx, text, context_md)

    def _finish_applying(self, ctx: RunContext, spec_version: int | None = None,
                         plan_version: int | None = None, above: int = 0) -> None:
        """Mark `applying` requests applied (those with spec_version > `above`, or == given)."""
        for c in self._crs(ctx, "applying"):
            v = c["spec_version"] or 1
            if (spec_version is not None and v == spec_version) or (
                    spec_version is None and v > above):
                self._cr_applied(ctx, c["id"], v, plan_version)

    def _cr_applied(self, ctx: RunContext, cr_id: int, spec_version: int,
                    plan_version: int | None) -> None:
        """Mark it applied and record what it changed (in the event and in
        change_requests.json), so final QA can verify exactly those ACs."""
        ctx.db.update("change_requests", {"id": cr_id}, status="applied", applied_at=now_iso())
        record = cr_record(ctx, cr_id, spec_version, plan_version)
        self.bus.emit(ctx.run_id, EventType.CHANGE_REQUEST_APPLIED, ACTOR,
                      f"change request {cr_id} applied", cr_id=cr_id, spec_version=spec_version,
                      plan_version=plan_version, acs=record["acs"],
                      removed_acs=record["removed_acs"], contract=record["contract"])

    def _cr_failed(self, ctx: RunContext, cr_id: int, exc: Exception) -> None:
        """One failed try to apply a change request: back to `pending` for the next pass, and
        `failed` only after CR_TRIES tries (counted from the error events)."""
        tries = 1 + ctx.db.one(
            "SELECT COUNT(*) AS n FROM events WHERE run_id=? AND type=? AND "
            "json_extract(payload_json, '$.cr_id')=?",
            (ctx.run_id, str(EventType.ERROR), cr_id))["n"]
        final = tries >= CR_TRIES
        ctx.db.update("change_requests", {"id": cr_id}, status="failed" if final else "pending",
                      spec_version=None)
        outcome = "could not be applied" if final else f"failed (try {tries}/{CR_TRIES}); retried"
        self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR,
                      f"change request {cr_id} {outcome}: {exc}",
                      cr_id=cr_id, cr_try=tries, error=f"{type(exc).__name__}: {exc}")

    def _update_specs(self, ctx: RunContext, spec: Spec) -> Spec:
        """update_spec once per `pending` request, in id order, marking each `applying` with its
        spec version. A failing one stays pending for the next pass (failed after CR_TRIES).
        `applying` ones are already in the loaded spec."""
        for cr in self._crs(ctx, "pending"):
            try:
                spec = update_spec(ctx, spec, cr["text"])
            except Exception as exc:  # noqa: BLE001 - a bad change request never kills the run
                self._stop_now(ctx)  # stopped mid-call: the request stays pending, no try used
                self._cr_failed(ctx, cr["id"], exc)
                ctx.agent("analyst", "idle")
                if ctx.db.one("SELECT status FROM change_requests WHERE id=?",
                              (cr["id"],))["status"] == "pending":
                    break  # retried on the next pass, in order: later requests wait for it
                continue
            ctx.db.update("change_requests", {"id": cr["id"]}, status="applying",
                          spec_version=spec.version)
        return spec

    def _apply_change_requests(self, ctx: RunContext, st: _RunState) -> bool:
        """At a safe point of the task loop: update_spec per pending change request, then one
        replan covering every `applying` one. True when something was applied."""
        if not self._crs(ctx, "pending", "applying"):
            return False
        loaded = st.spec
        new_spec = self._update_specs(ctx, loaded)
        applying = self._crs(ctx, "applying")
        if not applying:
            return False
        first = min(c["spec_version"] for c in applying)
        old_spec = loaded
        try:
            old_spec = Spec.model_validate_json(ctx.read_artifact(f"spec_v{first - 1}.json"))
        except (FileNotFoundError, ValueError):
            pass
        done = {i for i, r in self._task_rows(ctx).items() if r["status"] in DONE}
        try:
            plan = replan(ctx, old_spec, new_spec, st.plan, done,
                          greenfield=st.scout.greenfield, repo_map=st.scout.repo_map)
        except Exception as exc:  # noqa: BLE001 - continue on the old spec and plan
            write_spec(ctx, old_spec)  # spec.json must keep matching plan.json
            st.spec = old_spec
            ctx.agent("planner", "idle")
            for c in applying:
                self._cr_failed(ctx, c["id"], exc)
            return False
        st.spec, st.plan = new_spec, plan
        self._finish_applying(ctx, plan_version=plan.version, above=0)
        return True

    def _redetect(self, ctx: RunContext, st: _RunState, task_id: int | None) -> None:
        """No test command yet: detect again on the working tree (the gate fails without one).
        With one: a cheap refresh that picks up what a task added (a run command for a new
        `serve` subcommand, a lint, a frontend component). Never raises."""
        try:
            if st.scout.commands.test:
                commands = refresh_commands(ctx, st.scout.commands, task_id)
            else:
                commands = redetect_commands(ctx, task_id)
        except Exception as exc:  # noqa: BLE001 - the gate reports the missing test command
            self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR,
                          f"command re-detection failed: {type(exc).__name__}: {exc}",
                          task_id=task_id)
            return
        if commands is not None:
            st.scout.commands = commands

    def _scout(self, ctx: RunContext, repo_url: str | None, target: str) -> ScoutResult:
        if ctx.workdir.exists():  # a scout interrupted earlier left a partial clone
            shutil.rmtree(ctx.workdir)
        result = run_scout(ctx, repo_url, target)  # the baseline runs on the target branch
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
        """Gate tests of the most recently merged task (review mode: the newest reviewed one, the
        top of the stack), else the baseline."""
        if self._opts(ctx.run_id).merges:
            last = ctx.db.one("SELECT task_id FROM commits WHERE run_id=? AND branch=? AND task_id "
                              "IS NOT NULL ORDER BY id DESC LIMIT 1", (ctx.run_id, target))
            task_id = None if last is None else last["task_id"]
        else:
            top = self._newest_reviewed(ctx)
            task_id = None if top is None else top["id"]
        if task_id is None:
            return baseline
        gate = GateResult.model_validate_json(ctx.read_artifact(f"gate_{task_id}.json"))
        return gate.tests or baseline

    def _recover_db(self, ctx: RunContext) -> None:
        """After a crash or a failed step: stations left `running` were interrupted (rows that
        finished keep their result), and a question nobody can answer any more is expired."""
        in_flight = [r["id"] for r in ctx.db.query(
            "SELECT id FROM tasks WHERE run_id=? AND status IN (?,?,?) ORDER BY id",
            (ctx.run_id, *IN_FLIGHT))]
        ctx.db.execute("UPDATE stations SET status='failed', ended_at=?, detail=COALESCE(detail, ?) "
                       "WHERE run_id=? AND status='running'", (now_iso(), INTERRUPTED, ctx.run_id))
        if in_flight:
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                          f"resume: tasks {in_flight} restart on a fresh branch", tasks=in_flight)
        for q in ctx.db.query("SELECT id, question FROM human_questions WHERE run_id=? AND "
                              "status='open'", (ctx.run_id,)):
            ctx.db.update("human_questions", {"id": q["id"], "status": "open"}, status="expired",
                          answered_at=now_iso())
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                          f"question {q['id']} expired: asked before the restart",
                          question_id=q["id"], question=q["question"])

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
        kills = self.stops.kills(ctx.run_id)
        outer = ctx.station, ctx.task_id
        ctx.station, ctx.task_id = name, task_id
        try:
            result = fn()
        except Exception as exc:
            stop = self._pending_stop(ctx.run_id)  # killed by an abort or pause, not a failure
            detail = f"stopped by {stop}" if stop else (str(exc) or type(exc).__name__)
            ctx.db.update("stations", {"id": sid}, status="failed", ended_at=now_iso(),
                          detail=detail)
            self.bus.emit(ctx.run_id, EventType.STATION_EXIT, ACTOR, f"exit {label}: failed",
                          task_id=task_id, station=name, status="failed", error=detail)
            if stop:
                raise _Stop(STOP_STATUS[stop]) from exc
            raise
        finally:
            ctx.station, ctx.task_id = outer
            ctx.agent(agent, "idle", "", task_id)
        if self.stops.kills(ctx.run_id) != kills and (stop := self._pending_stop(ctx.run_id)):
            # a stop killed this step's processes mid-way: the result is not trusted, the step
            # counts as not done and is redone on resume. A step that finished untouched keeps
            # its result; the next boundary then stops the run.
            ctx.db.update("stations", {"id": sid}, status="failed", ended_at=now_iso(),
                          detail=f"stopped by {stop}")
            self.bus.emit(ctx.run_id, EventType.STATION_EXIT, ACTOR, f"exit {label}: stopped",
                          task_id=task_id, station=name, status="failed", error=f"stopped by {stop}")
            raise _Stop(STOP_STATUS[stop])
        ctx.db.update("stations", {"id": sid}, status="done", ended_at=now_iso(),
                      detail=detail(result) if detail else None)
        self.bus.emit(ctx.run_id, EventType.STATION_EXIT, ACTOR, f"exit {label}",
                      task_id=task_id, station=name, status="done")
        return result

    def _pending_stop(self, run_id: str) -> str | None:
        """Take a pending 'abort' or 'pause' request, or None."""
        with self._lock:
            if self._flags.get(run_id) in STOP_STATUS:
                return self._flags.pop(run_id)
        return None

    def _stop_now(self, ctx: RunContext) -> None:
        """Raise _Stop when an abort or pause is pending."""
        if stop := self._pending_stop(ctx.run_id):
            raise _Stop(STOP_STATUS[stop])

    def _out_of_developer_quota(self) -> bool:
        check = getattr(self.gateway, "quota_exhausted", None)  # tests may run without one
        return bool(check and check("developer"))

    def _quota_pause(self, ctx: RunContext, what: str) -> None:
        """No model has quota left: pause instead of burning attempts or retries on it."""
        msg = (f"{what} failed: every model is out of quota (daily limit or credits). Run paused: "
               "add credits or another model on the Models page, then resume")
        self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR, msg)
        raise _Stop("paused", msg)

    def _boundary(self, ctx: RunContext) -> None:
        self._stop_now(ctx)
        self._budget_check(ctx)
        self._clock_tick(ctx)

    # ---------------------------------------------------------------- freeze clock

    def _phase(self, ctx: RunContext) -> str:
        return "normal" if ctx.clock is None else ctx.clock.phase()

    def _clock_tick(self, ctx: RunContext) -> None:
        """Emit clock.phase on every change; push the target once at the checkpoint time."""
        if ctx.clock is None:
            return
        phase = ctx.clock.phase()
        if ctx.run_id not in self._phases:  # first look in this process: resume from the log
            last = ctx.db.one("SELECT payload_json FROM events WHERE run_id=? AND type=? "
                              "ORDER BY id DESC LIMIT 1", (ctx.run_id, str(EventType.CLOCK_PHASE)))
            self._phases[ctx.run_id] = json.loads(last["payload_json"]).get("to") if last else None
        before = self._phases[ctx.run_id]
        if phase != before:
            self._phases[ctx.run_id] = phase
            self.bus.emit(ctx.run_id, EventType.CLOCK_PHASE, ACTOR, f"phase: {before} -> {phase}",
                          **{"from": before, "to": phase})
        cloned = (ctx.workdir / ".git").is_dir()  # nothing to push before the scout has run
        if phase != "frozen" and cloned:
            self._retry_failed_push(ctx)
        if phase not in ("normal", "wind_down") or not cloned or ctx.db.one(
                "SELECT 1 FROM events WHERE run_id=? AND type=?",
                (ctx.run_id, str(EventType.CHECKPOINT))) is not None:
            return  # final/frozen: the final push takes over
        failed_at = self._checkpoint_failed.get(ctx.run_id)
        retry = failed_at is not None and ctx.clock.now() - failed_at >= CHECKPOINT_RETRY
        if ctx.clock.checkpoint_due() or retry:
            self._checkpoint(ctx)

    def _retry_failed_push(self, ctx: RunContext) -> None:
        """While `push_failing` is set, push the target again at most once a minute."""
        if not self._push_on(ctx) or not self._run_row(ctx.run_id).get("push_failing"):
            self._push_seen_failing.pop(ctx.run_id, None)
            return
        now = ctx.clock.now()
        due = self._push_seen_failing.setdefault(ctx.run_id, now + PUSH_RETRY)
        if now < due:
            return
        self._push_seen_failing[ctx.run_id] = now + PUSH_RETRY
        try:
            if not ctx.git.has_remote():
                return
            target = self._run_row(ctx.run_id)["target_branch"] or "main"
            pushed = ctx.git.push(target)
        except Exception as exc:  # noqa: BLE001 - a boundary must never fail on a push
            pushed = False
            self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR, f"push retry failed: {exc}")
        self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, "push retried", pushed=pushed)

    def _checkpoint(self, ctx: RunContext) -> None:
        """Push the target; the `checkpoint` event (the resume guard) is emitted only on success.
        A run that does not push (review mode, `push` off) records the checkpoint unpushed."""
        if not self._push_on(ctx):
            self.bus.emit(ctx.run_id, EventType.CHECKPOINT, ACTOR, "checkpoint: push not approved",
                          pushed=False, reason="push not approved")
            return
        target = self._run_row(ctx.run_id)["target_branch"] or "main"
        if not ctx.git.push(target):
            self._checkpoint_failed[ctx.run_id] = ctx.clock.now()
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, "checkpoint push failed",
                          target=target)
            return
        self._checkpoint_failed.pop(ctx.run_id, None)
        sha = ctx.shell.run(ctx.run_id, ACTOR, f"git rev-parse {target}", ctx.workdir).output.strip()
        self.bus.emit(ctx.run_id, EventType.CHECKPOINT, ACTOR, f"checkpoint: {target} pushed",
                      pushed=True, sha=sha)

    def _skip_freeze(self, ctx: RunContext, task_ids: list[int]) -> None:
        phase = self._phase(ctx)
        rows = self._task_rows(ctx)
        for task_id in task_ids:
            ctx.db.update("tasks", {"run_id": ctx.run_id, "id": task_id}, status="skipped",
                          blocked_reason=FREEZE)
            self.bus.emit(ctx.run_id, EventType.TASK_STATUS, ACTOR, f"task {task_id}: skipped",
                          task_id=task_id, status="skipped", attempts=rows[task_id]["attempts"])
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, FREEZE, task_id=task_id,
                          phase=phase)

    def _hands_timeout(self, ctx: RunContext) -> int:
        """The hands never run into the final phase (ruling 7)."""
        timeout = self.cfg.factory.limits.hands_timeout_s
        left = None if ctx.clock is None else ctx.clock.seconds_to_final()
        return timeout if left is None else int(min(timeout, max(MIN_HANDS_S, left)))

    def _freeze_check(self, ctx: RunContext) -> None:
        if self._phase(ctx) in ("final", "frozen"):
            raise _Freeze()

    def _budget_check(self, ctx: RunContext) -> None:
        """`run_token_budget` (0 or None: unlimited): at 100% no escalation and no coverage task;
        past the 10% grace no new task starts (`_do_task` skips the rest, the final stations
        still run). Each step is one decision event."""
        budget = self.cfg.factory.limits.run_token_budget
        if not budget or budget <= 0:
            return
        used = ctx.db.one("SELECT COALESCE(SUM(COALESCE(prompt_tokens, 0) + "
                          "COALESCE(completion_tokens, 0)), 0) AS n FROM llm_calls WHERE run_id=?",
                          (ctx.run_id,))["n"]
        if used >= 0.8 * budget:
            self._decide_once(ctx, "budget 80% used", tokens=used, budget=budget)
        if used >= budget:
            self.budget_exhausted[ctx.run_id] = True
            self._decide_once(ctx, "budget exhausted", tokens=used, budget=budget)
        if used >= BUDGET_GRACE * budget:
            self._decide_once(ctx, BUDGET_DECISION, tokens=used, budget=budget)

    def _budget_stopped(self, ctx: RunContext) -> bool:
        return ctx.db.one("SELECT 1 FROM events WHERE run_id=? AND type=? AND summary=?",
                          (ctx.run_id, str(EventType.DECISION), BUDGET_DECISION)) is not None

    def _skip_for_budget(self, ctx: RunContext) -> None:
        """Past the budget's grace: every task not started (or blocked, awaiting its retry) is
        skipped; they stay in the plan, so they count against completion."""
        for row in self._task_rows(ctx).values():
            if row["status"] not in ("pending", "blocked"):
                continue
            reason = BUDGET_SKIPPED + (f"; was blocked: {row['blocked_reason']}"
                                       if row["status"] == "blocked" and row["blocked_reason"]
                                       else "")
            ctx.db.update("tasks", {"run_id": ctx.run_id, "id": row["id"]}, status="skipped",
                          blocked_reason=reason)
            self.bus.emit(ctx.run_id, EventType.TASK_STATUS, ACTOR, f"task {row['id']}: skipped",
                          task_id=row["id"], status="skipped", attempts=row["attempts"],
                          reason=BUDGET_SKIPPED)

    def _decide_once(self, ctx: RunContext, summary: str, **payload) -> None:
        if ctx.db.one("SELECT 1 FROM events WHERE run_id=? AND type=? AND summary=?",
                      (ctx.run_id, str(EventType.DECISION), summary)) is None:
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, summary, **payload)

    # ---------------------------------------------------------------- task loop

    def _task_rows(self, ctx: RunContext) -> dict[int, dict]:
        return {r["id"]: r for r in ctx.db.query("SELECT * FROM tasks WHERE run_id=?", (ctx.run_id,))}

    def _retried(self, ctx: RunContext, task_id: int) -> bool:
        return ctx.db.one("SELECT 1 FROM events WHERE run_id=? AND type=? AND task_id=? AND summary=?",
                          (ctx.run_id, str(EventType.DECISION), task_id,
                           RETRY.format(id=task_id))) is not None

    def _next_task(self, ctx: RunContext, plan: Plan, rows: dict[int, dict]) -> PlanTask | None:
        """First runnable task in plan order, else the first blocked task not yet retried."""
        for t in plan.tasks:
            row = rows.get(t.id)
            if (row and row["status"] in RUNNABLE
                    and all(rows.get(d, {}).get("status") in DONE for d in t.depends_on)):
                return t
        for t in plan.tasks:
            row = rows.get(t.id)
            if row and row["status"] == "blocked" and not self._retried(ctx, t.id):
                return t
        return None

    def _task_loop(self, ctx: RunContext, st: _RunState) -> None:
        while True:
            self._boundary(ctx)
            if self._phase(ctx) != "normal":  # nothing new starts once the wind-down begins
                self._defer_change_requests(ctx)
                rows = self._task_rows(ctx)
                self._skip_freeze(ctx, [t.id for t in st.plan.tasks
                                        if rows.get(t.id, {}).get("status") in RUNNABLE])
                break
            self._apply_change_requests(ctx, st)
            task = self._next_task(ctx, st.plan, self._task_rows(ctx))
            if task is None:
                if self._apply_change_requests(ctx, st):  # one arrived while the loop drained
                    continue
                break
            self._do_task(ctx, st, task)
        self._github_flush(ctx)
        rows = self._task_rows(ctx)
        for t in st.plan.tasks:
            row = rows.get(t.id)
            if row is None or row["status"] not in RUNNABLE:
                continue
            dep = next((d for d in t.depends_on if rows.get(d, {}).get("status") not in DONE), None)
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

    def _status(self, ctx: RunContext, tr: _TaskRun, status: str, **cols) -> None:
        """Ruling 7: write the task row and emit task.status."""
        ctx.db.update("tasks", {"run_id": ctx.run_id, "id": tr.task.id}, status=status,
                      attempts=tr.attempts, review_rounds=tr.rounds, model_key=tr.model,
                      branch=tr.branch, **cols)
        self.bus.emit(ctx.run_id, EventType.TASK_STATUS, ACTOR, f"task {tr.task.id}: {status}",
                      task_id=tr.task.id, status=status, attempts=tr.attempts)

    def _load_task_state(self, ctx: RunContext,
                         task_id: int) -> tuple[str | None, list[str], int | None]:
        """Failure text, review items and (review threads) the thread attempt persisted in
        task_<id>_state.json; missing -> (None, [], None)."""
        try:
            data = json.loads(ctx.read_artifact(f"task_{task_id}_state.json"))
            thread_attempt = data.get("thread_attempt")
            return (data.get("failure"), [str(i) for i in data.get("review_items") or []],
                    thread_attempt if isinstance(thread_attempt, int) else None)
        except FileNotFoundError:
            return None, [], None
        except (ValueError, AttributeError, TypeError) as exc:
            self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR,
                          f"unreadable task_{task_id}_state.json; starting without it",
                          task_id=task_id, error=str(exc))
            return None, [], None

    def _save_progress(self, ctx: RunContext, tr: _TaskRun) -> None:
        """Persist counters and failure context so a pause or crash loses neither."""
        ctx.db.update("tasks", {"run_id": ctx.run_id, "id": tr.task.id}, attempts=tr.attempts,
                      review_rounds=tr.rounds)
        state: dict = {"failure": tr.failure, "review_items": tr.review_items}
        if self.cfg.factory.review_threads:  # off: the file stays exactly the old one
            state["thread_attempt"] = tr.thread_attempt
        ctx.write_artifact(f"task_{tr.task.id}_state.json", json.dumps(state, indent=2))

    def _developer_model(self, ctx: RunContext, attempts: int, retry: bool) -> str:
        ladder = self.cfg.models.ladder("developer")
        if not ladder:
            raise RuntimeError("no developer model available: check roles.developer in models.yaml")
        if self._phase(ctx) != "normal":  # no escalation during the wind-down
            return ladder[0]
        wants_up = retry or attempts >= self.cfg.factory.limits.max_fix_attempts
        if wants_up and len(ladder) > 1 and not self.budget_exhausted.get(ctx.run_id):
            return ladder[1]
        return ladder[0]

    def _fresh_branch(self, ctx: RunContext, branch: str, start: str) -> str:
        """(Re)create the task branch at `start`; returns that commit (the gate base)."""
        ctx.git.reset_hard()
        ctx.git.checkout_new(branch, start)
        return ctx.git.head_sha()

    def _newest_reviewed(self, ctx: RunContext) -> dict | None:
        """Review mode: the task reviewed last (`id`, `head_sha`), the top of the branch stack.
        From the task row alone: its status, head_sha and reviewed_at are written in one UPDATE,
        so a crash before the task.status event cannot hide it."""
        return ctx.db.one(
            "SELECT id, head_sha FROM tasks WHERE run_id=? AND status='reviewed' AND "
            "head_sha IS NOT NULL ORDER BY reviewed_at DESC, id DESC LIMIT 1", (ctx.run_id,))

    def _task_start(self, ctx: RunContext, st: _RunState) -> str:
        """Where a task branch starts: the target head, or in review mode the newest reviewed
        task's tip (stacked branches: later tasks see earlier work; the target is never touched)."""
        if self._opts(ctx.run_id).merges:
            return st.target
        top = self._newest_reviewed(ctx)
        return st.target if top is None else top["head_sha"]

    def _recover_workspace(self, ctx: RunContext) -> None:
        """Undo a failed attempt's workspace damage: a stale index.lock, then reset --hard."""
        lock = ctx.workdir / ".git" / "index.lock"
        if lock.exists():
            lock.unlink()
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, "removed stale .git/index.lock")
        ctx.git.reset_hard()

    def _park(self, ctx: RunContext, tr: _TaskRun, target: str, reason: str) -> None:
        """Keep a blocked task's edits committed on its branch, then return to the target.

        Never raises: a damaged workspace is reset, and the next task meets any remaining
        damage as a failed attempt of its own.
        """
        task_id = tr.task.id
        try:
            if ctx.git.current_branch() == tr.branch and self._phase(ctx) == "frozen":
                ctx.git.reset_hard()  # frozen: no git writes, the edits are dropped
            elif ctx.git.current_branch() == tr.branch:
                sha = ctx.git.commit_all(f"chore(task-{task_id}): blocked work in progress\n\n{reason}")
                if sha:
                    self.bus.emit(ctx.run_id, EventType.GIT_COMMIT, ACTOR,
                                  f"kept blocked work of task {task_id} on {tr.branch}",
                                  task_id=task_id, sha=sha, branch=tr.branch, wip=True)
            ctx.git.checkout(target)
        except Exception as exc:  # noqa: BLE001 - parking must not end the run
            self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR,
                          f"could not keep blocked work of task {task_id}; workspace reset",
                          task_id=task_id, error=str(exc))
            try:
                self._recover_workspace(ctx)
                ctx.git.checkout(target)
            except Exception as exc2:  # noqa: BLE001 - next task's attempt will meet it
                self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR,
                              f"workspace recovery failed after task {task_id}",
                              task_id=task_id, error=str(exc2))

    def _block(self, ctx: RunContext, st: _RunState, tr: _TaskRun, reason: str) -> None:
        self._park(ctx, tr, st.target, reason)
        self._status(ctx, tr, "blocked", blocked_reason=reason)

    def _merged_already(self, ctx: RunContext, st: _RunState, task: PlanTask) -> bool:
        """A crash between the merge commit and the task row leaves the merge on the target:
        record it instead of doing the task again."""
        r = ctx.shell.run(ctx.run_id, ACTOR, f"git log --format=%H -1 --grep='^merge: task-"
                          f"{task.id} ' {shlex.quote(st.target)}", ctx.workdir, trusted=True)
        sha = r.output.strip() if r.exit_code == 0 else ""
        if not sha:
            return False
        ctx.db.update("tasks", {"run_id": ctx.run_id, "id": task.id}, status="merged",
                      merged_sha=sha, head_sha=sha)
        if ctx.db.one("SELECT 1 FROM commits WHERE run_id=? AND sha=?", (ctx.run_id, sha)) is None:
            ctx.db.insert("commits", run_id=ctx.run_id, task_id=task.id, sha=sha,
                          message=f"merge: task-{task.id} {task.title}", branch=st.target,
                          pushed=0, ts=now_iso())
        self.bus.emit(ctx.run_id, EventType.TASK_STATUS, ACTOR, f"task {task.id}: merged",
                      task_id=task.id, status="merged")
        self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                      f"task {task.id} was already merged ({sha[:8]}); recorded after the restart",
                      task_id=task.id, sha=sha)
        try:
            st.before = GateResult.model_validate_json(
                ctx.read_artifact(f"gate_{task.id}.json")).tests or st.before
        except (FileNotFoundError, ValueError):
            pass
        return True

    def _do_task(self, ctx: RunContext, st: _RunState, task: PlanTask) -> None:
        limits = self.cfg.factory.limits
        row = ctx.db.one("SELECT * FROM tasks WHERE run_id=? AND id=?", (ctx.run_id, task.id))
        if row["status"] in IN_FLIGHT and self._merged_already(ctx, st, task):
            return
        if row["status"] not in IN_FLIGHT and self._budget_stopped(ctx):
            self._skip_for_budget(ctx)  # an in-flight task (a resume) is finished first
            return
        attempts, rounds = row["attempts"] or 0, row["review_rounds"] or 0
        starting_retry = row["status"] == "blocked"
        retry = starting_retry or (row["status"] in IN_FLIGHT and self._retried(ctx, task.id))
        failure, review_items, thread_attempt = self._load_task_state(ctx, task.id)
        tr = _TaskRun(task=task, branch=f"autominds/task-{task.id}", attempts=attempts,
                      rounds=rounds, rounds_base=rounds if retry else 0,
                      invocation=attempts + rounds, retry=retry, failure=failure,
                      review_items=review_items)
        if self.cfg.factory.review_threads:
            if thread_attempt is None:  # not persisted yet: the newest threads, if any
                thread_attempt = ThreadStore(ctx.db, ctx.run_id).last_attempt(task.id)
            tr.thread_attempt = attempts if thread_attempt is None else thread_attempt
            tr.keep_threads = row["status"] in IN_FLIGHT  # resuming: the same conversation
        limit = attempts + 1 if retry else limits.max_fix_attempts + 1
        if starting_retry:
            tr.failure = tr.failure or row["blocked_reason"] or ""
            tr.review_items = []  # they described code the fresh branch no longer has
            tr.thread_attempt = tr.attempts  # and their threads stay behind as history
            if self.cfg.factory.review_threads and thread_attempt is not None:
                # past the blocked branch's key (a FREEZE block counts no attempt): new threads,
                # a new remote branch
                tr.thread_attempt = max(tr.attempts, thread_attempt + 1)
            self._save_progress(ctx, tr)
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, RETRY.format(id=task.id),
                          task_id=task.id)
        escalated = False
        while tr.attempts < limit:
            self._boundary(ctx)
            self._github_flush(ctx)  # a round boundary: retry what GitHub refused
            phase = self._phase(ctx)
            if phase in ("final", "frozen") or (phase == "wind_down" and tr.wind_down_attempt):
                self._block(ctx, st, tr, FREEZE)  # the one wind-down attempt is spent
                return
            tr.wind_down_attempt = tr.wind_down_attempt or phase == "wind_down"
            ladder0 = self.cfg.models.ladder("developer")[:1]  # per attempt: a live swap moves the head
            tr.model = self._developer_model(ctx, tr.attempts, retry)
            if ladder0 and tr.model != ladder0[0] and not escalated:
                escalated = True
                self.bus.emit(ctx.run_id, EventType.ESCALATION, ACTOR,
                              f"task {task.id}: escalating {ladder0[0]} -> {tr.model}",
                              task_id=task.id, **{"from": ladder0[0], "to": tr.model})
            try:
                outcome = self._attempt(ctx, st, tr)
            except _Stop:
                raise
            except _Freeze:
                self._block(ctx, st, tr, FREEZE)
                return
            except Exception as exc:  # noqa: BLE001 - any error inside an attempt is a failed attempt
                self._stop_now(ctx)  # killed by an abort or pause: not a failed attempt
                if _out_of_quota(exc):
                    self._quota_pause(ctx, f"task {task.id}")
                tr.failure = f"{type(exc).__name__}: {exc}"
                tr.attempts += 1
                tr.base_ref = None  # the next attempt starts again on a fresh branch
                tr.thread_attempt = tr.attempts  # with no open threads
                self._save_progress(ctx, tr)
                self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR,
                              f"task {task.id}: attempt failed with {type(exc).__name__}",
                              task_id=task.id, error=tr.failure,
                              traceback=traceback.format_exc()[-ERROR_TB_CHARS:])
                try:
                    self._recover_workspace(ctx)
                except Exception as rexc:  # noqa: BLE001 - block the task, keep the run going
                    reason = f"workspace recovery failed: {type(rexc).__name__}: {rexc}"
                    self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR, reason, task_id=task.id)
                    self._block(ctx, st, tr, _first_line(reason))
                    return
                continue
            if outcome in DONE:  # one UPDATE: the review-mode stack top is read from this row
                stamp = {"reviewed_at": now_iso()} if outcome == "reviewed" else {}
                self._status(ctx, tr, outcome, head_sha=tr.head_sha, **stamp)
                return
            if outcome == "failed" and self._out_of_developer_quota():
                # the coding agent failed because no model would answer: not the code's fault
                self._quota_pause(ctx, f"task {task.id}")
            if outcome == "review":
                tr.rounds += 1
            else:
                tr.attempts += 1
                if tr.base_ref is None:  # a merge conflict: a fresh branch, no open threads
                    tr.thread_attempt = tr.attempts
            self._save_progress(ctx, tr)
        self._block(ctx, st, tr, _first_line(tr.failure))

    def _attempt(self, ctx: RunContext, st: _RunState, tr: _TaskRun) -> str:
        """One hands -> gate -> reviewer -> merge pass. Returns "merged", "merged_with_issues"
        (review items still open), "review" or "failed"; in review mode "reviewed" instead of
        "merged" (the work stays on the task branch)."""
        limits = self.cfg.factory.limits
        task = tr.task
        merges = self._opts(ctx.run_id).merges
        self._freeze_check(ctx)
        fresh = tr.base_ref is None
        if fresh:
            tr.base_ref = self._fresh_branch(ctx, tr.branch, self._task_start(ctx, st))
            if not tr.keep_threads:  # a fresh branch starts with no open threads (never an
                tr.thread_attempt = max(tr.attempts, tr.thread_attempt)  # older key: a retry's)
            tr.keep_threads = False
        # lint where the task starts (the checkout is clean only on a fresh branch; cached per sha)
        base_lint_ok = lint_baseline(ctx, st.scout.commands, tr.base_ref, task.id, run=fresh)
        self._status(ctx, tr, "developing", base_sha=ctx.git.resolve(tr.base_ref))
        store = ThreadStore(ctx.db, ctx.run_id) if self.cfg.factory.review_threads else None
        review_items = tr.review_items if store is None else [
            brief_line(t) for t in store.open_threads(task.id, tr.thread_attempt)]
        brief = build_brief(ctx, task, st.spec, st.scout.repo_map, failure=tr.failure,
                            review_items=review_items)
        if tr.retry:  # ruling 6: last failure plus repo context
            brief.failure = (brief.failure or "") + "\n\n## Repo context\n" + st.context_md
        index = tr.invocation
        tr.invocation += 1
        result = self._station(
            ctx, "developer",
            partial(self.hands.run, brief, ctx.workdir, tr.model, self.gateway_url,
                    self._hands_timeout(ctx), index),
            task.id, model_key=tr.model, skip_done=False)
        if not result.ok:
            tr.failure = result.error or "the hands failed without an error message"
            return "failed"

        self._freeze_check(ctx)
        self._status(ctx, tr, "gating")
        if not st.scout.commands.test:  # greenfield: the scaffold now names the stack
            self._redetect(ctx, st, task.id)
        gate = self._station(
            ctx, "gate",
            partial(run_gate, ctx, task, st.spec, st.scout.commands, tr.base_ref, st.before,
                    st.scout.baseline, base_lint_ok),
            task.id, skip_done=False)
        if not gate.passed:
            tr.failure = gate.failure_text
            return "failed"

        self._freeze_check(ctx)
        self._status(ctx, tr, "reviewing")
        tr.pr = self._publish(ctx, st, tr)  # review on GitHub: commit, push, PR (else None)
        open_threads = None
        if store is not None:
            tr.developer_replies = self._developer_replies(ctx, tr, store, gate)
            self._mirror_replies(ctx, tr)
            tr.review_sync = None  # set by _decide_threads inside the reviewer station
            open_threads = store.open_threads(task.id, tr.thread_attempt)
        review = self._station(
            ctx, "reviewer",
            partial(run_reviewer, ctx, task, st.spec, review_diff(ctx.git, tr.base_ref), gate,
                    st.standards.checklist,
                    tr.model, tr.rounds + 1, open_threads=open_threads,
                    on_review=None if store is None else partial(
                        self._decide_threads, store, tr, tr.rounds + 1), plan=st.plan),
            task.id, skip_done=False)
        self._mirror_review(ctx, tr, review)
        open_items: list[str] = []
        if review.verdict == "changes_requested":
            # in the wind-down another round would lose the green work: merge it now (A2-I7)
            rounds_left = tr.rounds - tr.rounds_base < limits.max_review_rounds
            if rounds_left and self._phase(ctx) == "normal":
                tr.review_items = self._review_items(store, tr, review)
                tr.failure = None
                return "review"
            open_items = ([i.text for i in review.items] if store is None else
                          [t.text for t in store.open_threads(task.id, tr.thread_attempt)])
            test_mods = [i.text for i in review.items if i.test_mod]
            if test_mods:  # an unapproved test change is never merged (A2-I6)
                tr.review_items = self._review_items(store, tr, review)
                tr.failure = "unapproved test modifications:\n" + "\n".join(test_mods)
                return "failed"
        if not self._test_mods_approved(ctx, tr, gate):
            tr.failure = (f"{TEST_MODS_REJECTED}: the change modified existing tests "
                          f"({', '.join(gate.test_changes.modified_existing)}) and a human did not "
                          "approve it. Restore them and change the code instead.")
            return "failed"

        self._freeze_check(ctx)
        if merges:
            try:
                tr.head_sha = self._station(
                    ctx, "merge", partial(run_merge, ctx, task, st.target, self._push_on(ctx)),
                    task.id, skip_done=False)
            except GitError as exc:
                tr.failure = f"merge conflict: {exc}"
                tr.base_ref = None  # the next attempt starts again from the current target
                return "failed"
        else:  # review mode: the reviewed work stays on its branch, the next task stacks on it
            commit_task(ctx, ctx.git, task, tr.branch)
            tr.head_sha = ctx.git.head_sha()
        outcome = "merged" if merges else "reviewed"
        if review.verdict == "changes_requested":
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR,
                          f"{outcome} with open review items", task_id=task.id, items=open_items)
            if merges:  # merged for the flow and dependencies, never counted as clean
                outcome = MERGED_WITH_ISSUES
        if gate.tests is not None:
            st.before = gate.tests
        if not st.scout.commands.test:  # greenfield: keep trying until the stack is known
            self._redetect(ctx, st, task.id)
        self._refresh_repo_map(ctx, st)
        return outcome

    def _test_mods_approved(self, ctx: RunContext, tr: _TaskRun, gate: GateResult) -> bool:
        """Existing tests guard the repo's invariants: a change to them merges only with a
        human's yes. No human, a timeout or a no rejects the attempt; a yes for the same files
        holds for the rest of the task."""
        files = sorted(gate.test_changes.modified_existing)
        if not files:
            return True
        task = tr.task
        for ev in ctx.db.query("SELECT payload_json FROM events WHERE run_id=? AND type=? AND "
                               "task_id=? AND summary LIKE ?",
                               (ctx.run_id, str(EventType.DECISION), task.id,
                                TEST_MODS_APPROVED + "%")):
            if set(files) <= set(json.loads(ev["payload_json"] or "{}").get("files") or []):
                return True
        paths = " ".join(shlex.quote(f) for f in files)
        base = shlex.quote(tr.base_ref or "HEAD")
        stat = ctx.shell.run(ctx.run_id, ACTOR, f"git diff --cached --stat {base} -- {paths}",
                             ctx.workdir, task_id=task.id, trusted=True).output.strip()
        diff = ctx.shell.run(ctx.run_id, ACTOR, f"git diff --cached --unified=1 {base} -- {paths}",
                             ctx.workdir, task_id=task.id, trusted=True).output
        question = (f"Task {task.id} ({task.title}) modifies existing tests: {', '.join(files)}. "
                    "Existing tests guard the repo's behaviour and rules; changing them can hide "
                    "a regression or weaken an invariant. Merge these test changes? (yes/no; no "
                    "answer means no)\n\n" + stat + "\n\n" + diff[:TEST_MOD_DIFF_CHARS])
        answer = "no"
        if ctx.human is not None:
            answer = ctx.human.ask(ctx.run_id, "reviewer", question, ["yes", "no"], "no")
        approved = answer.strip().lower() in ("yes", "y", "approve", "approved")
        summary = (f"{TEST_MODS_APPROVED}: task {task.id}" if approved
                   else f"existing test modifications rejected: task {task.id}")
        self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, summary, task_id=task.id,
                      files=files, answer=answer, human=ctx.human is not None)
        return approved

    # ---------------------------------------------------------------- review threads
    # (factory.review_threads; off, none of these run and the review flow is the old one)

    def _developer_replies(self, ctx: RunContext, tr: _TaskRun, store: ThreadStore,
                           gate: GateResult) -> list[ThreadReply]:
        """The developer answers the branch's open threads; returns the replies stored, each
        with its thread. Not in the wind-down or later: a reply can no longer change the outcome
        (a requested change merges anyway), and the time is the merge's."""
        round_no = tr.rounds + 1
        threads = store.open_threads(tr.task.id, tr.thread_attempt)
        if not threads or self._phase(ctx) != "normal":
            return []
        diff = ctx.git.diff(tr.base_ref, None)  # only when someone answers: it feeds the replies
        by_id = {t.id: t for t in threads}
        return [ThreadReply(thread=by_id[r.thread_id],
                            reply=store.add_reply(r.thread_id, "developer", round_no, r.reply,
                                                  r.status))
                for r in run_developer_reply(ctx, tr.task, threads, diff, gate, tr.model,
                                             round_no)]

    def _decide_threads(self, store: ThreadStore, tr: _TaskRun, round_no: int,
                        review: Review) -> Review:
        """Apply the reviewer's decisions, open threads for the new items (the code-enforced
        test-modification items among them), and set the verdict from the open musts."""
        tr.review_sync = store.record_review(tr.task.id, tr.thread_attempt, round_no,
                                             review.thread_decisions, review.items)
        return review.model_copy(update={"verdict": tr.review_sync.verdict})

    def _review_items(self, store: ThreadStore | None, tr: _TaskRun, review: Review) -> list[str]:
        """What the next brief asks the developer to address (kept in task_<id>_state.json)."""
        if store is None:
            return [i.text for i in review.items]
        return [brief_line(t) for t in store.open_threads(tr.task.id, tr.thread_attempt)]

    # ---------------------------------------------------------------- review on GitHub
    # (RunOptions.github_review; off, none of these do anything and the flow is the local one)

    def _github(self, ctx: RunContext) -> PrSync | None:
        """The run's GitHub mirror, made once per process: on when the run asks for it, has a
        GitHub repo, pushes, uses review threads and GitHub is connected; otherwise one decision
        says why the review stays local."""
        if ctx.run_id in self._pr_syncs:
            return self._pr_syncs[ctx.run_id]
        sync = None
        try:
            sync = self._new_pr_sync(ctx)
        except Exception as exc:  # noqa: BLE001 - GitHub review never fails a run
            self._decide_once(ctx, GH_SETUP_FAILED,
                              error=redact(f"{type(exc).__name__}: {exc}")[:300])
        self._pr_syncs[ctx.run_id] = sync
        return sync

    def _new_pr_sync(self, ctx: RunContext) -> PrSync | None:
        options = self._opts(ctx.run_id)
        if not options.github_review:
            return None
        data_dir = self.cfg.factory.data_dir
        repo = self._run_row(ctx.run_id).get("github_repo")
        token = load_token(data_dir)
        if not self.cfg.factory.review_threads:
            self._decide_once(ctx, GH_NEEDS_THREADS)
        elif not (repo and token):
            self._decide_once(ctx, GH_NOT_CONNECTED)
        elif not (self.cfg.factory.push if options.push is None else options.push):
            self._decide_once(ctx, GH_NO_PUSH)
        else:
            return PrSync(GitHubClient(token, self.github_transport), ctx.db, self.bus,
                          ctx.run_id, repo, repo.partition("/")[0], clock=self.github_clock,
                          sleep=self.github_sleep,
                          connected=lambda: load_token(data_dir) is not None)
        return None

    def _github_token(self) -> str | None:
        """The stored token, only to redact it from output; unreadable counts as none."""
        try:
            return load_token(self.cfg.factory.data_dir)
        except (OSError, ValueError):
            return None

    def _github_flush(self, ctx: RunContext) -> None:
        sync = self._github(ctx)
        if sync is not None:
            sync.flush()

    def _publish(self, ctx: RunContext, st: _RunState, tr: _TaskRun) -> PrRef | None:
        """After the gate: commit the round, push the branch (fast-forward only) to its remote
        name and make sure its PR exists. A failure sends this branch to local review for good,
        with one decision; a fresh branch tries GitHub again."""
        sync = self._github(ctx)
        if sync is None or tr.gh_local == tr.thread_attempt:
            return None
        task, attempt = tr.task, tr.thread_attempt + 1
        remote = remote_branch_name(ctx.run_id, task.id, attempt)
        pr, reason, pushed, output = None, "push failed", False, ""
        try:
            commit_task(ctx, ctx.git, task, tr.branch)
            sha = ctx.git.head_sha()
            pushed, output = ctx.git.push_ref(tr.branch, remote)
            if pushed:
                reason = "pull request unavailable"
                pr = sync.ensure_pr(task, attempt, self._pr_base(ctx, st),
                                    self._pr_body(ctx, st, task))
        except Exception as exc:  # noqa: BLE001 - GitHub review never fails a task
            reason = redact(f"{type(exc).__name__}: {exc}")[:300]
        if pr is not None:
            return replace(pr, head_sha=sha)
        tr.gh_local = tr.thread_attempt
        tail = redact(output, self._github_token())[-GH_OUTPUT_CHARS:]
        stale = None if pushed or not _NON_FAST_FORWARD.search(output) else ctx.db.one(
            "SELECT pr_number FROM tasks WHERE run_id=? AND id=? AND remote_branch=? AND "
            "pr_number IS NOT NULL", (ctx.run_id, task.id, remote))
        if stale is None:
            self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, GH_LOCAL, task_id=task.id,
                          branch=remote, reason=reason, output=tail)
            return None
        # a restart recreated this branch, so it cannot reach its PR without a force-push: the
        # PR goes (best-effort), the task forgets it and its branch, and the review goes on locally
        try:
            sync.close_stale(task.id, stale["pr_number"])
        except Exception as exc:  # noqa: BLE001 - GitHub review never fails a task
            self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR, f"GitHub mirror failed: {exc}",
                          task_id=task.id)
        ctx.db.update("tasks", {"run_id": ctx.run_id, "id": task.id}, pr_number=None, pr_url=None,
                      remote_branch=None)  # a later stacked PR bases on the target, not this
        self.bus.emit(ctx.run_id, EventType.DECISION, ACTOR, GH_RESTARTED, task_id=task.id,
                      pr_number=stale["pr_number"], branch=remote, output=tail)
        return None

    def _pr_base(self, ctx: RunContext, st: _RunState) -> str:
        """The target, or in review mode the newest reviewed task's remote branch (stacked)."""
        if self._opts(ctx.run_id).merges:
            return st.target
        top = self._newest_reviewed(ctx)
        row = None if top is None else ctx.db.one(
            "SELECT remote_branch FROM tasks WHERE run_id=? AND id=?", (ctx.run_id, top["id"]))
        return (row or {}).get("remote_branch") or st.target

    def _pr_body(self, ctx: RunContext, st: _RunState, task: PlanTask) -> str:
        texts = {a.id: a.text for a in st.spec.acceptance}
        acs = [f"- {a}: {texts[a]}" if a in texts else f"- {a}" for a in task.acceptance]
        link = f"Opened by AutoMinds for run `{ctx.run_id}`: {self.gateway_url}/runs/{ctx.run_id}"
        return "\n".join([task.goal, "", "**Acceptance criteria**", *(acs or ["- none listed"]), "",
                          link])

    def _mirror_replies(self, ctx: RunContext, tr: _TaskRun) -> None:
        """The developer's replies of this round, on their PR threads."""
        sync = self._pr_syncs.get(ctx.run_id)
        if tr.pr is None or sync is None:
            return
        try:
            for x in tr.developer_replies:
                sync.post_reply(tr.pr, x.thread, x.reply)
        except Exception as exc:  # noqa: BLE001 - GitHub review never fails a task
            self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR, f"GitHub mirror failed: {exc}",
                          task_id=tr.task.id)

    def _mirror_review(self, ctx: RunContext, tr: _TaskRun, review: Review) -> None:
        """The reviewer's decisions on the PR: accepted threads resolved, kept-open ones get the
        follow-up, new ones posted as one review."""
        sync = self._pr_syncs.get(ctx.run_id)
        rs = tr.review_sync
        if tr.pr is None or sync is None or rs is None:
            return
        try:
            for t in rs.changed:
                if t.status != OPEN:
                    sync.resolve(tr.pr, t)
            for x in rs.reviewer_replies:
                sync.post_reply(tr.pr, x.thread, x.reply)
            if rs.new:
                sync.post_review(tr.pr, tr.pr.head_sha or "", rs.new, review.summary)
        except Exception as exc:  # noqa: BLE001 - GitHub review never fails a task
            self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR, f"GitHub mirror failed: {exc}",
                          task_id=tr.task.id)

    def _refresh_repo_map(self, ctx: RunContext, st: _RunState) -> None:
        """Later briefs and replans see the merged (review mode: stacked) code (a greenfield run
        starts empty)."""
        try:
            st.scout.repo_map = build_repo_map(ctx.workdir)
            ctx.write_artifact("repo_map.json", st.scout.repo_map)
        except Exception as exc:  # noqa: BLE001 - a stale map is better than a failed task
            self.bus.emit(ctx.run_id, EventType.ERROR, ACTOR, f"repo map refresh failed: {exc}")
