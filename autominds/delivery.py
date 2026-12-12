"""Delivery: pushing a run's target branch and deploying it, each only after a human approval.

A delivery is a row in `deliveries` (kind `push` or `deploy`). It is created `awaiting_approval`,
either by the factory at the end of a run whose delivery option asks for it or by a person in the
portal, and nothing happens until someone approves it there (`approve` with the approver's
identity). Then it runs in a background thread, `running` -> `succeeded` | `failed`. A rejected
request is `rejected`; a local deployment that was stopped is `stopped`.

Push and deploy are independent: a push never deploys and a deployment never pushes. Once a push
of a run was approved, the run's later merges, checkpoint and final push may push its target too
(`push_approved`); before that, a run's merges stay on the local target branch.

A deployment runs from a snapshot (a detached git worktree of the target branch in
runs/<id>/deploy), so the run can keep working in its own checkout meanwhile. Environments come
from `factory.environments`: `local` starts the app on this machine (stations/deployer.py) and keeps
it running until stopped; `command` runs the user's `deploy_cmd` and polls its `health_url`.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Literal

from autominds.config import AppConfig, EnvironmentCfg
from autominds.db import DB, now_iso
from autominds.events import EventBus, EventType
from autominds.github.connection import load_token
from autominds.github.git_auth import redact, remote_env_factory
from autominds.stations import deployer
from autominds.stations.base import RunContext
from autominds.workspace import gitread
from autominds.workspace.detect import Commands, detect_commands
from autominds.workspace.git import Git, read_status
from autominds.workspace.shell import Shell

ACTOR = "delivery"
FACTORY = "factory"  # requested_by of the requests a run makes at its end
LOCAL_USER = "local user"  # the approver when the portal runs without sign-in
Kind = Literal["push", "deploy"]
KINDS = ("push", "deploy")
OPEN = "awaiting_approval"
# a push in one of these states lets the run push its target by itself afterwards
PUSH_GRANTED = ("approved", "running", "succeeded")
DEP_DIRS = (".venv", "venv", "node_modules")  # linked into the deploy snapshot, never copied
OUTPUT_TAIL = 2000

_threads: dict[int, threading.Thread] = {}  # delivery id -> its worker (all services share it)
_run_locks: dict[str, threading.Lock] = {}
_guard = threading.Lock()


class DeliveryError(Exception):
    """A request that cannot be honoured; `status` is the HTTP status the API answers with."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def push_approved(db: DB, run_id: str) -> bool:
    """A push of this run was approved: the run may push its target by itself from now on."""
    marks = ",".join("?" for _ in PUSH_GRANTED)
    return db.one(f"SELECT 1 FROM deliveries WHERE run_id=? AND kind='push' AND status IN ({marks})",
                  (run_id, *PUSH_GRANTED)) is not None


def _loads(text: str | None) -> dict:
    try:
        value = json.loads(text) if text else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def view(row: dict) -> dict:
    """A deliveries row with its JSON columns decoded."""
    out = {k: v for k, v in row.items() if k not in ("detail_json", "result_json")}
    out["detail"] = _loads(row.get("detail_json"))
    out["result"] = _loads(row.get("result_json"))
    return out


def _run_lock(run_id: str) -> threading.Lock:
    with _guard:
        return _run_locks.setdefault(run_id, threading.Lock())


class DeliveryService:
    def __init__(self, cfg: AppConfig, db: DB, bus: EventBus):
        self.cfg, self.db, self.bus = cfg, db, bus

    # ------------------------------------------------------------ reading

    def _run(self, run_id: str) -> dict:
        row = self.db.one("SELECT * FROM runs WHERE id=?", (run_id,))
        if row is None:
            raise DeliveryError(f"unknown run {run_id}", 404)
        return row

    def run_dir(self, run_id: str) -> Path:
        return Path(self.cfg.factory.runs_dir).resolve() / run_id

    def repo(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "repo"

    def list(self, run_id: str) -> list[dict]:
        self._run(run_id)
        return [view(r) for r in self.db.query(
            "SELECT * FROM deliveries WHERE run_id=? ORDER BY id DESC", (run_id,))]

    def get(self, run_id: str, did: int) -> dict:
        row = self.db.one("SELECT * FROM deliveries WHERE id=? AND run_id=?", (did, run_id))
        if row is None:
            raise DeliveryError(f"unknown delivery {did} of run {run_id}", 404)
        return view(row)

    def environment(self, name: str) -> EnvironmentCfg:
        env = self.cfg.factory.environments.get(name)
        if env is None:
            raise DeliveryError(f"unknown environment {name!r}; configure it under "
                                "`environments` in factory.yaml", 422)
        return env

    def git_status(self, run_id: str):
        run = self._run(run_id)
        repo = self.repo(run_id)
        if not (repo / ".git").exists():
            raise DeliveryError("the run has no repository yet", 404)
        return read_status(repo, run["target_branch"] or "main", self._start_sha(run_id))

    def _start_sha(self, run_id: str) -> str | None:
        try:
            sha = json.loads((self.run_dir(run_id) / "artifacts" / "start.json").read_text()).get("sha")
        except (OSError, ValueError, AttributeError):
            return None
        return sha if isinstance(sha, str) else None

    # ------------------------------------------------------------ requests

    def request(self, run_id: str, kind: str, environment: str | None = None,
                by: str | None = None) -> dict:
        """A new `awaiting_approval` request; an open request of the same kind (and environment)
        is returned instead of a duplicate."""
        run = self._run(run_id)
        if kind not in KINDS:
            raise DeliveryError(f"unknown delivery kind {kind!r}", 422)
        environment = (environment or "local") if kind == "deploy" else None
        target = run["target_branch"] or "main"
        if kind == "deploy":
            env = self.environment(environment)
            detail = {"branch": target, "environment_kind": env.kind,
                      "description": env.description, "url": env.url}
        else:
            detail = {"branch": target}
        if (self.repo(run_id) / ".git").exists():
            st = read_status(self.repo(run_id), target)
            detail.update(head_sha=st.head_sha, remote=st.remote, remote_url=st.remote_url,
                          ahead=st.ahead, behind=st.behind)
        with _run_lock(run_id):
            open_row = self.db.one(
                "SELECT * FROM deliveries WHERE run_id=? AND kind=? AND environment IS ? "
                "AND status=? ORDER BY id DESC LIMIT 1", (run_id, kind, environment, OPEN))
            if open_row is not None:
                return view(open_row)
            did = self.db.insert("deliveries", run_id=run_id, kind=kind, environment=environment,
                                 status=OPEN, requested_at=now_iso(), requested_by=by or LOCAL_USER,
                                 detail_json=json.dumps(detail))
        what = f"push of {target}" if kind == "push" else f"deploy of {target} to {environment}"
        self.bus.emit(run_id, EventType.DELIVERY_REQUESTED, ACTOR,
                      f"{what} requested; awaiting approval", delivery_id=did, kind=kind,
                      environment=environment, by=by or LOCAL_USER)
        return self.get(run_id, did)

    def request_after_run(self, run_id: str, kind: str, environment: str | None = None,
                          since: str | None = None) -> dict | None:
        """The factory's own request at the end of a run, made once per report: none when one
        was already made after `since` (the report's end), e.g. on a resume."""
        environment = (environment or "local") if kind == "deploy" else None
        if since and self.db.one(
                "SELECT 1 FROM deliveries WHERE run_id=? AND kind=? AND environment IS ? AND "
                "requested_by=? AND requested_at>=?", (run_id, kind, environment, FACTORY, since)):
            return None
        return self.request(run_id, kind, environment, by=FACTORY)

    def _decide(self, run_id: str, did: int, status: str, by: str | None) -> dict:
        """Move an open request to `status`; exactly one of two racing decisions wins."""
        row = self.get(run_id, did)
        changed = self.db.update("deliveries", {"id": did, "status": OPEN}, status=status,
                                 decided_at=now_iso(), decided_by=by or LOCAL_USER)
        if not changed:
            raise DeliveryError(f"delivery {did} is {row['status']}, not awaiting approval")
        return self.get(run_id, did)

    def reject(self, run_id: str, did: int, by: str | None) -> dict:
        row = self._decide(run_id, did, "rejected", by)
        self.bus.emit(run_id, EventType.DELIVERY_REJECTED, ACTOR,
                      f"{self._what(row)} rejected by {row['decided_by']}", delivery_id=did,
                      kind=row["kind"], environment=row["environment"], by=row["decided_by"])
        return row

    def approve(self, run_id: str, did: int, by: str | None, wait: bool = False) -> dict:
        """Record the approval and carry the delivery out in a background thread (`wait`: in
        this thread, for tests and the CLI)."""
        row = self.get(run_id, did)
        if row["kind"] == "deploy":
            self.environment(row["environment"])  # still configured
            busy = self.db.one("SELECT id FROM deliveries WHERE run_id=? AND kind='deploy' AND "
                               "status='running' AND id<>?", (run_id, did))
            if busy:
                raise DeliveryError(f"deployment {busy['id']} of this run is still running")
        row = self._decide(run_id, did, "approved", by)
        self.bus.emit(run_id, EventType.DELIVERY_APPROVED, ACTOR,
                      f"{self._what(row)} approved by {row['decided_by']}", delivery_id=did,
                      kind=row["kind"], environment=row["environment"], by=row["decided_by"])
        if wait:
            self._carry_out(run_id, did)
        else:
            thread = threading.Thread(target=self._carry_out, args=(run_id, did),
                                      name=f"autominds-delivery-{did}", daemon=True)
            _threads[did] = thread
            thread.start()
        return self.get(run_id, did)

    def wait(self, did: int, timeout_s: float | None = None) -> None:
        thread = _threads.get(did)
        if thread is not None:
            thread.join(timeout_s)

    @staticmethod
    def _what(row: dict) -> str:
        branch = row["detail"].get("branch", "target")
        return (f"push of {branch}" if row["kind"] == "push"
                else f"deploy of {branch} to {row['environment']}")

    # ------------------------------------------------------------ carrying out

    def _shell(self) -> Shell:
        factory = self.cfg.factory
        return Shell(self.db, self.bus, factory.deny_patterns, factory.limits.command_timeout_s)

    def _finish(self, run_id: str, did: int, ok: bool, result: dict) -> None:
        self.db.update("deliveries", {"id": did}, status="succeeded" if ok else "failed",
                       result_json=json.dumps({**result, "finished_at": now_iso()}, default=str))
        row = self.get(run_id, did)
        what = self._what(row)
        self.bus.emit(run_id, EventType.DELIVERY_SUCCEEDED if ok else EventType.DELIVERY_FAILED,
                      ACTOR, f"{what} {'succeeded' if ok else 'failed'}"
                      + ("" if ok else f": {str(result.get('error') or '')[:200]}"),
                      delivery_id=did, kind=row["kind"], environment=row["environment"],
                      url=result.get("url"))

    def _carry_out(self, run_id: str, did: int) -> None:
        self.db.update("deliveries", {"id": did}, status="running")
        row = self.get(run_id, did)
        try:
            if row["kind"] == "push":
                ok, result = self._push(run_id)
            else:
                ok, result = self._deploy(run_id, row)
        except Exception as exc:  # noqa: BLE001 - a delivery fails, it never kills the server
            ok, result = False, {"error": f"{type(exc).__name__}: {exc}"}
        self._finish(run_id, did, ok, result)

    def _push(self, run_id: str) -> tuple[bool, dict]:
        run = self._run(run_id)
        target = run["target_branch"] or "main"
        repo = self.repo(run_id)
        if not (repo / ".git").exists():
            return False, {"error": "the run has no repository yet"}
        # the same authenticated push as the run's own (GitHub connection, run repo only)
        git = Git(self._shell(), run_id, repo, agent=ACTOR,
                  remote_env=remote_env_factory(self.cfg.factory.data_dir),
                  expected_remote=run.get("repo_url"))
        res = git.push_result(target)
        st = read_status(repo, target)
        output = self._redact(res.output)
        result = {"branch": target, "remote": res.remote, "remote_url": st.remote_url,
                  "sha": res.sha or (st.head_sha if res.ok else None),
                  "output": output[-OUTPUT_TAIL:]}
        if res.ok:
            self.db.execute("UPDATE commits SET pushed=1 WHERE run_id=? AND branch=?",
                            (run_id, target))
        else:
            result["error"] = output.strip()[-300:] or "git push failed"
        return res.ok, result

    def _redact(self, text: str) -> str:
        try:
            token = load_token(self.cfg.factory.data_dir)
        except (OSError, ValueError):
            token = None
        return redact(text or "", token)

    def _context(self, run_id: str, workdir: Path) -> RunContext:
        shell = self._shell()
        return RunContext(run_id=run_id, cfg=self.cfg, db=self.db, bus=self.bus, shell=shell,
                          git=Git(shell, run_id, workdir, agent=ACTOR), llm=None, workdir=workdir,
                          art_dir=self.run_dir(run_id) / "artifacts", station="delivery")

    def _snapshot(self, run_id: str, target: str) -> tuple[Path, str | None]:
        """A detached worktree of the target at runs/<id>/deploy, with the workspace's dependency
        folders linked in; (path, sha)."""
        repo, snap = self.repo(run_id), self.run_dir(run_id) / "deploy"
        if not (repo / ".git").exists():
            raise DeliveryError("the run has no repository yet")
        Git(self._shell(), run_id, repo, agent=ACTOR).snapshot(snap, target)
        for name in DEP_DIRS:
            if (repo / name).is_dir() and not (snap / name).exists():
                (snap / name).symlink_to(repo / name, target_is_directory=True)
        return snap, _head(snap)

    def _commands(self, run_id: str, snap: Path) -> Commands:
        try:
            return Commands.model_validate_json(
                (self.run_dir(run_id) / "artifacts" / "commands.json").read_text())
        except (OSError, ValueError):
            return detect_commands(snap)

    def _stop_previous(self, run_id: str, keep: int) -> None:
        """A new deployment of a run replaces its running local one."""
        for r in self.db.query("SELECT id FROM deliveries WHERE run_id=? AND kind='deploy' AND "
                               "status='succeeded' AND id<>?", (run_id, keep)):
            try:
                self.stop(run_id, r["id"], FACTORY, reason="replaced by a new deployment")
            except DeliveryError:
                pass

    def _deploy(self, run_id: str, row: dict) -> tuple[bool, dict]:
        env = self.environment(row["environment"])
        target = self._run(run_id)["target_branch"] or "main"
        if env.kind == "local":
            self._stop_previous(run_id, row["id"])
        snap, sha = self._snapshot(run_id, target)
        base = {"environment": row["environment"], "kind": env.kind, "branch": target,
                "sha": sha, "workdir": str(snap)}
        if env.kind == "command":
            return self._deploy_command(run_id, row, env, snap, sha, base)
        ctx = self._context(run_id, snap)
        commands = self._commands(run_id, snap)
        if deployer.can_start(snap, commands):
            res = deployer.run_deploy(ctx, commands)
            out = {**base, **res.model_dump(), "running": res.healthy}
            if not res.healthy:
                out["error"] = res.detail
            return res.healthy, out
        entry = deployer.cli_entry(snap)
        if entry:  # a command-line tool: ready to run from the snapshot, nothing to keep running
            r = ctx.shell.run(run_id, ACTOR, f"{entry[0]} --help", snap,
                              timeout_s=deployer.CLI_TIMEOUT_S)
            ok = r.exit_code == 0 and not r.timed_out
            out = {**base, "method": "cli", "url": None, "healthy": ok, "running": False,
                   "detail": f"run it with: cd {snap} && {entry[0]}",
                   "output": r.output[-OUTPUT_TAIL:]}
            if not ok:
                out["error"] = f"`{entry[1]} --help` failed (exit {r.exit_code})"
            return ok, out
        return False, {**base, "method": "none", "url": None, "healthy": False, "running": False,
                       "error": "nothing to start here: no compose file, Dockerfile, run command "
                                "or command-line entry point; deploy it with a `command` "
                                "environment (deploy_cmd) instead"}

    def _deploy_command(self, run_id: str, row: dict, env: EnvironmentCfg, snap: Path,
                        sha: str | None, base: dict) -> tuple[bool, dict]:
        variables = {"AUTOMINDS_REPO_DIR": str(snap), "AUTOMINDS_RUN_ID": run_id,
                     "AUTOMINDS_TARGET_BRANCH": base["branch"], "AUTOMINDS_HEAD_SHA": sha or "",
                     "AUTOMINDS_ENV": row["environment"], "AUTOMINDS_DELIVERY_ID": str(row["id"])}
        r = self._shell().run(run_id, ACTOR, env.deploy_cmd, snap, timeout_s=env.timeout_s,
                              env=variables, trusted=True)  # the operator's own configured command
        out = {**base, "method": "command", "exit_code": r.exit_code, "timed_out": r.timed_out,
               "output": self._redact(r.output)[-OUTPUT_TAIL:], "url": env.url or env.health_url,
               "running": False}
        if r.exit_code != 0 or r.timed_out:
            out["error"] = ("deploy_cmd timed out" if r.timed_out
                            else f"deploy_cmd exited {r.exit_code}: {r.output.strip()[-300:]}")
            return False, out
        if env.health_url:
            ok, detail = deployer._wait_healthy(env.health_url)
            out.update(healthy=ok, health=detail)
            if not ok:
                out["error"] = f"{env.health_url}: {detail}"
                return False, out
        out["running"] = bool(env.url or env.health_url)
        return True, out

    # ------------------------------------------------------------ stop

    def stop(self, run_id: str, did: int, by: str | None, reason: str = "") -> dict:
        """Stop a deployment: the local app this delivery started, or the environment's
        `stop_cmd`."""
        row = self.get(run_id, did)
        if row["kind"] != "deploy" or row["status"] != "succeeded":
            raise DeliveryError(f"delivery {did} is not a running deployment")
        env = self.environment(row["environment"])
        result = dict(row["result"])
        if env.kind == "local":
            snap = Path(result.get("workdir") or self.run_dir(run_id) / "deploy")
            deployer.stop_deploy(self._context(run_id, snap))
        elif env.stop_cmd:
            r = self._shell().run(run_id, ACTOR, env.stop_cmd, self.run_dir(run_id) / "deploy",
                                  timeout_s=env.timeout_s, trusted=True,
                                  env={"AUTOMINDS_RUN_ID": run_id,
                                       "AUTOMINDS_ENV": row["environment"]})
            result["stop_output"] = r.output[-OUTPUT_TAIL:]
            if r.exit_code != 0:
                raise DeliveryError(f"stop_cmd exited {r.exit_code}: {r.output.strip()[-300:]}", 502)
        else:
            raise DeliveryError(f"environment {row['environment']!r} has no stop_cmd", 422)
        result.update(running=False, stopped_at=now_iso(), stopped_by=by or LOCAL_USER)
        self.db.update("deliveries", {"id": did}, status="stopped", result_json=json.dumps(result))
        self.bus.emit(run_id, EventType.DELIVERY_STOPPED, ACTOR,
                      f"deployment {did} to {row['environment']} stopped"
                      + (f" ({reason})" if reason else f" by {by or LOCAL_USER}"),
                      delivery_id=did, environment=row["environment"], by=by or LOCAL_USER)
        return self.get(run_id, did)


def _head(repo: Path) -> str | None:
    try:
        out, _ = gitread.run(repo, ["rev-parse", "HEAD"])
    except gitread.GitReadError:
        return None
    return out.strip() or None


def environments(cfg: AppConfig) -> list[dict]:
    """The configured environments, without their commands' secrets (only whether they are set)."""
    return [{"name": name, "kind": env.kind, "description": env.description, "url": env.url,
             "health_url": env.health_url, "can_stop": env.kind == "local" or bool(env.stop_cmd)}
            for name, env in cfg.factory.environments.items()]
