"""Heartbeat: reports the factory to the organizers' Factory Floor screen.

Follows the Factory Floor reporting guide: `pipeline` (the stages) at the start, a `heartbeat`
every 60 seconds plus an extra message whenever the stage or status changes, a
`human_intervention` when a person steps in, and `done` when the work is finished. Every message
is a JSON POST to `http://SERVER:8787/v1/events` with `Authorization: Bearer <team token>`.

It is independent of the older status reporter (`status_reporter.py`, `config/status.yaml`):
its own settings file (`data/heartbeat.json`), its own tables (`heartbeat_posts`,
`heartbeat_state`) and its own thread, which only reads the run tables. A failed report is
logged and never raised: reporting must never crash the factory.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from autominds.config import ModelsConfig
from autominds.db import DB, now_iso
from autominds.metrics import compute_metrics

SETTINGS_FILE = "heartbeat.json"
DEFAULT_PORT = 8787
EVENTS_PATH = "/v1/events"
TIMEOUT_S = 5.0
INTERVAL_S = 60
PIPELINE_RETRY_S = 15  # a failed pipeline is tried again this often, not every tick
MAX_PER_MINUTE = 25  # the server allows 30 a minute per team; keep a margin for manual sends
NOW_MAX = 200
MESSAGE_MAX = 200
BODY_MAX = 32 * 1024
RESPONSE_MAX = 4000
LIVE = ("running", "paused")
TYPES = ("pipeline", "heartbeat", "stage_change", "human_intervention", "artifact", "done")
STATUSES = ("working", "blocked", "waiting_on_human", "done")

# Our factory's steps, in order (the orchestrator's station names).
STAGES = ["scout", "standards", "analyst", "planner", "developer", "gate", "reviewer", "merge",
          "final_qa", "deploy", "report"]
STAGE_ALIAS = {"final_qa_recheck": "final_qa", "awaiting_change_requests": "report"}
AWAITING = "awaiting_change_requests"

STAGE_NOW = {
    "scout": "Reading the repository and working out its commands",
    "standards": "Reading the coding standards",
    "analyst": "Writing the spec from the problem statement",
    "planner": "Splitting the spec into tasks",
    "final_qa": "Final QA: checking every acceptance criterion against the tests",
    "deploy": "Starting the app and checking it answers",
    "report": "Writing the run report",
}
TASK_NOW = {
    "developer": "Writing code for task {i}/{n}: {title}",
    "gate": "Running build and tests for task {i}/{n}: {title}",
    "reviewer": "Reviewer agent checking task {i}/{n}: {title}",
    "merge": "Merging and pushing task {i}/{n}: {title}",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS heartbeat_posts(
    id INTEGER PRIMARY KEY, ts TEXT, run_id TEXT, type TEXT, trigger TEXT, url TEXT,
    payload_json TEXT, http_status INT, response_json TEXT, error TEXT, duration_ms INT
);
CREATE TABLE IF NOT EXISTS heartbeat_state(
    run_id TEXT PRIMARY KEY, stage TEXT, status TEXT, human_interventions INT,
    pipeline_at TEXT, done_at TEXT, updated_at TEXT
);
"""


# ---------------------------------------------------------------- settings


def endpoint(server: str) -> str:
    """`SERVER`, `host:port`, `http://host:port` or the full events URL -> the events URL."""
    s = (server or "").strip().rstrip("/")
    if not s:
        return ""
    if "://" not in s:
        s = "http://" + s
    parts = urlsplit(s)
    host = parts.netloc
    try:
        port = parts.port
    except ValueError:
        return ""
    if (parts.scheme not in ("http", "https") or not parts.hostname or "@" in host
            or not re.fullmatch(r"[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:.]+\]", host.rsplit(":", 1)[0]
                                if port is not None else host)
            or any(c.isspace() for c in s)):
        return ""
    path = parts.path.rstrip("/")
    if not path:
        if port is None and parts.scheme == "http":
            host = f"{host}:{DEFAULT_PORT}"
        path = EVENTS_PATH
    return f"{parts.scheme}://{host}{path}"


def token_hint(token: str) -> str:
    if not token:
        return ""
    return f"set ...{token[-4:]}" if len(token) > 8 else "set"


class Settings:
    """`data/heartbeat.json` (mode 0600): enabled, server, token, run_id, interval_s.

    FACTORY_FLOOR_SERVER and FACTORY_TOKEN in the environment fill a server or token not set.
    """

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / SETTINGS_FILE
        self._lock = threading.Lock()

    def load(self) -> dict:
        data: dict = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        out = {
            "enabled": bool(data.get("enabled", False)),
            "server": str(data.get("server") or os.environ.get("FACTORY_FLOOR_SERVER", "")),
            "token": str(data.get("token") or os.environ.get("FACTORY_TOKEN", "")),
            "run_id": data.get("run_id") or None,
            "interval_s": INTERVAL_S,
        }
        try:
            out["interval_s"] = max(10, min(170, int(data.get("interval_s", INTERVAL_S))))
        except (TypeError, ValueError):
            pass
        return out

    def save(self, **changes) -> dict:
        with self._lock:
            try:
                current = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(current, dict):
                    current = {}
            except (OSError, ValueError):
                current = {}
            for key, value in changes.items():
                if value is not None:
                    current[key] = value
            if current.get("run_id") == "":
                current["run_id"] = None
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(current, f, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        return self.load()


# ---------------------------------------------------------------- what we report


def _repo_link(repo_url: str | None) -> str | None:
    """An https link to the repository, or None (never a URL that carries credentials)."""
    if not repo_url:
        return None
    m = re.match(r"^git@([^:]+):(.+?)(\.git)?$", repo_url.strip())
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    parts = urlsplit(repo_url.strip())
    if parts.scheme in ("http", "https") and parts.hostname and "@" not in parts.netloc:
        path = parts.path.removesuffix(".git")
        return f"{parts.scheme}://{parts.netloc}{path}"
    return None


def stage_of(station: str | None) -> str | None:
    if not station:
        return None
    name = STAGE_ALIAS.get(station, station)
    return name if name in STAGES else None


class Snapshot:
    """Everything one run reports, read from the database."""

    def __init__(self, db: DB, run_id: str, models: ModelsConfig | None = None):
        run = db.one("SELECT * FROM runs WHERE id=?", (run_id,))
        if run is None:
            raise ValueError(f"unknown run {run_id}")
        self.run = run
        self.run_id = run_id
        m = compute_metrics(db, run_id)
        self.metrics = m
        station = run.get("current_station")
        self.awaiting = station == AWAITING
        self.stage = stage_of(station)
        question = db.one("SELECT question FROM human_questions WHERE run_id=? AND status='open' "
                          "ORDER BY id DESC LIMIT 1", (run_id,))
        self.question = question["question"] if question else None
        status = run.get("status")
        if status == "done" or (status == "running" and self.awaiting):
            self.status = "done"
        elif self.question or status == "paused":
            self.status = "waiting_on_human"
        elif status in ("failed", "aborted"):
            self.status = "blocked"
        else:
            self.status = "working"
        self.now = self._now(m)
        self.agents_active = db.one(
            "SELECT COUNT(*) AS n FROM agent_state WHERE run_id=? AND status='working'",
            (run_id,))["n"]
        self.human_interventions = int(run.get("human_inputs") or 0)
        rows = db.query(
            "SELECT model_key, COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS tin, "
            "COALESCE(SUM(completion_tokens),0) AS tout, COALESCE(SUM(cost_usd),0) AS cost "
            "FROM llm_calls WHERE run_id=? GROUP BY model_key ORDER BY model_key", (run_id,))
        known = models.models if models is not None else {}
        self.by_model = []
        self.llm_calls = 0
        for r in rows:
            self.llm_calls += r["calls"]
            key = r["model_key"] or "unknown"
            entry = {"model": known[key].model_id if key in known else key,
                     "input_tokens": int(r["tin"]), "output_tokens": int(r["tout"])}
            if r["cost"]:
                entry["cost_usd"] = round(float(r["cost"]), 6)
            self.by_model.append(entry)
        self.repo = _repo_link(run.get("repo_url"))

    def _now(self, m) -> str:
        status = self.run.get("status")
        if status == "done" or self.awaiting:
            text = "Finished: " + self.summary()
        elif self.question:
            text = f"Waiting for a person to answer: {self.question}"
        elif status == "paused":
            text = "Paused by a person"
        elif status in ("failed", "aborted"):
            text = f"Stopped ({status}): {self.run.get('error') or 'no detail'}"
        else:
            station = self.run.get("current_station") or ""
            name = stage_of(station)
            if name in TASK_NOW and m.tasks_total:
                text = TASK_NOW[name].format(i=m.current_task_index, n=m.tasks_total,
                                             title=m.current_task_title or "untitled")
            elif name in STAGE_NOW:
                text = STAGE_NOW[name]
            else:
                text = "Starting the run"
        text = " ".join(text.split())
        return text[:NOW_MAX]

    def summary(self) -> str:
        m = self.metrics
        parts = []
        if m.tasks_total:
            parts.append(f"{m.tasks_done}/{m.tasks_total} tasks done")
        tested = m.tests_passing + m.tests_failing
        if tested:
            parts.append(f"{m.tests_passing}/{tested} tests passing")
        return ", ".join(parts) or "run finished"

    def links(self) -> dict:
        return {"repo": self.repo} if self.repo else {}

    def pipeline(self) -> dict:
        return {"type": "pipeline", "stages": list(STAGES), "stage": self.stage or STAGES[0]}

    def heartbeat(self, kind: str = "heartbeat") -> dict:
        m = self.metrics
        event: dict = {"type": kind}
        if self.stage:
            event["stage"] = self.stage
        event["status"] = self.status
        event["now"] = self.now
        if m.tasks_total:
            event["progress"] = {"done": m.tasks_done, "total": m.tasks_total}
        if m.tests_total or m.tests_passing or m.tests_failing:
            event["tests"] = {"passed": m.tests_passing, "failed": m.tests_failing}
        event["agents_active"] = self.agents_active
        event["human_interventions"] = self.human_interventions
        links = self.links()
        if links:
            event["links"] = links
        event["usage"] = {"llm_calls": self.llm_calls, "by_model": self.by_model}
        return event

    def done(self) -> dict:
        event: dict = {"type": "done", "status": "done",
                       "message": ("AutoMinds finished: " + self.summary())[:MESSAGE_MAX],
                       "now": ("Finished: " + self.summary())[:NOW_MAX]}
        if self.stage:
            event["stage"] = self.stage
        links = self.links()
        if links:
            event["links"] = links
        event["human_interventions"] = self.human_interventions
        event["usage"] = {"llm_calls": self.llm_calls, "by_model": self.by_model}
        return event


def human_message(db: DB, run_id: str) -> str:
    """The latest thing a person did in this run, as one line."""
    row = db.one("SELECT summary FROM events WHERE run_id=? AND type IN "
                 "('human.answer','run.paused','run.aborted','watchdog.restart') "
                 "ORDER BY id DESC LIMIT 1", (run_id,))
    text = row["summary"] if row and row["summary"] else "A person stepped in"
    return " ".join(text.split())[:MESSAGE_MAX]


# ---------------------------------------------------------------- the reporter


class HeartbeatService:
    """One background thread that follows a run and reports it to Factory Floor."""

    def __init__(self, db: DB, data_dir: Path, models: ModelsConfig | None = None,
                 http: httpx.Client | None = None, poll_s: float = 1.0,
                 clock: Callable[[], float] = time.monotonic):
        self.db = db
        self.settings = Settings(data_dir)
        self.models = models
        self.http = http
        self.poll_s = poll_s
        self.clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._send_lock = threading.Lock()
        self._sent: deque[float] = deque()
        self._following: str | None = None
        self._pipeline_sent: set[str] = set()  # per process: the stages go out on every start
        self._last_beat: dict[str, float] = {}
        self._pipeline_try: dict[str, float] = {}
        self.migrate()

    def migrate(self) -> None:
        conn = self.db._conn()
        conn.executescript(SCHEMA)
        conn.commit()

    # ------------------------------------------------------------ sending

    def _rate_ok(self) -> bool:
        now = self.clock()
        while self._sent and now - self._sent[0] >= 60:
            self._sent.popleft()
        return len(self._sent) < MAX_PER_MINUTE

    def post(self, event: dict, run_id: str | None, trigger: str,
             settings: dict | None = None) -> dict:
        """POST one event. Never raises: the outcome is logged in heartbeat_posts and returned."""
        settings = settings or self.settings.load()
        url = endpoint(settings["server"])
        token = settings["token"]
        status: int | None = None
        body_text: str | None = None
        error: str | None = None
        started = time.monotonic()
        try:
            if event.get("type") not in TYPES:
                raise ValueError(f"unknown type {event.get('type')!r}")
            if not url:
                raise ValueError("no Factory Floor server set")
            if not token:
                raise ValueError("no team token set")
            data = json.dumps(event).encode("utf-8")
            if len(data) > BODY_MAX:
                raise ValueError(f"message is {len(data)} bytes; the limit is {BODY_MAX}")
            with self._send_lock:
                if not self._rate_ok():
                    raise RuntimeError(f"held back: {MAX_PER_MINUTE} messages in the last minute")
                self._sent.append(self.clock())
                client = self.http or httpx.Client()
                try:
                    resp = client.post(url, content=data, timeout=TIMEOUT_S, headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json"})
                    status = resp.status_code
                    body_text = resp.text[:RESPONSE_MAX]
                finally:
                    if self.http is None:
                        client.close()
            if status is not None and status >= 300:
                error = f"HTTP {status}"
        except Exception as exc:  # noqa: BLE001 - never let a failed report crash the factory
            error = f"{type(exc).__name__}: {exc}"
        record = {"ts": now_iso(), "run_id": run_id, "type": event.get("type"),
                  "trigger": trigger, "url": url, "payload": event, "http_status": status,
                  "response": _parse(body_text), "error": error,
                  "duration_ms": int((time.monotonic() - started) * 1000)}
        try:
            record["id"] = self.db.insert(
                "heartbeat_posts", ts=record["ts"], run_id=run_id, type=record["type"],
                trigger=trigger, url=url, payload_json=json.dumps(event), http_status=status,
                response_json=body_text, error=error, duration_ms=record["duration_ms"])
        except Exception:  # noqa: BLE001, S110 - a failed log must not break the run either
            pass
        return record

    # ------------------------------------------------------------ state

    def state(self, run_id: str) -> dict:
        return self.db.one("SELECT * FROM heartbeat_state WHERE run_id=?", (run_id,)) or {}

    def _save_state(self, run_id: str, **cols) -> None:
        cols["updated_at"] = now_iso()
        if self.db.one("SELECT run_id FROM heartbeat_state WHERE run_id=?", (run_id,)):
            self.db.update("heartbeat_state", {"run_id": run_id}, **cols)
        else:
            self.db.insert("heartbeat_state", run_id=run_id, **cols)

    # ------------------------------------------------------------ which run

    def pick_run(self, settings: dict) -> str | None:
        """The pinned run, else the newest live run, else the run followed last tick (so its
        ending is still reported)."""
        if settings.get("run_id"):
            row = self.db.one("SELECT id FROM runs WHERE id=?", (settings["run_id"],))
            return row["id"] if row else None
        row = self.db.one("SELECT id FROM runs WHERE status IN ('running','paused') "
                          "ORDER BY created_at DESC LIMIT 1")
        if row:
            return row["id"]
        return self._following

    # ------------------------------------------------------------ one tick

    def tick(self) -> list[dict]:
        """Send whatever is due now. Returns the records of what was sent."""
        settings = self.settings.load()
        if not settings["enabled"] or not endpoint(settings["server"]) or not settings["token"]:
            return []
        run_id = self.pick_run(settings)
        if run_id is None:
            return []
        self._following = run_id
        try:
            snap = Snapshot(self.db, run_id, self.models)
        except Exception:  # noqa: BLE001 - a run being created or deleted: try next tick
            return []
        sent: list[dict] = []
        state = self.state(run_id)
        live = snap.run.get("status") in LIVE
        if not live and state.get("done_at") and state.get("status") == "done":
            return []  # finished and reported: nothing more to say
        if not live and not state:
            return []  # a run that ended before we ever reported it

        def send(event: dict, trigger: str) -> dict:
            rec = self.post(event, run_id, trigger, settings)
            sent.append(rec)
            return rec

        now = self.clock()
        if run_id not in self._pipeline_sent:
            if now - self._pipeline_try.get(run_id, float("-inf")) < PIPELINE_RETRY_S:
                return sent  # the stages must be on the screen before any stage is reported
            self._pipeline_try[run_id] = now
            if not _ok(self._send_pipeline(snap, run_id, "start", settings, sent)):
                return sent
        prev_stage, prev_status = state.get("stage"), state.get("status")
        prev_human = state.get("human_interventions")
        if snap.status == "done" and prev_status != "done":
            rec = send(snap.done(), "finished")
            if _ok(rec):
                self._save_state(run_id, stage=snap.stage, status="done", done_at=rec["ts"],
                                 human_interventions=snap.human_interventions)
                self._last_beat[run_id] = now
            return sent  # while it stays done (awaiting change requests) heartbeats say done
        if prev_human is not None and snap.human_interventions > int(prev_human):
            rec = send({"type": "human_intervention", "message": human_message(self.db, run_id),
                        "human_interventions": snap.human_interventions}, "human")
            if _ok(rec):
                self._save_state(run_id, human_interventions=snap.human_interventions)
        changed_stage = snap.stage is not None and snap.stage != prev_stage
        changed_status = snap.status != prev_status
        due = now - self._last_beat.get(run_id, float("-inf")) >= settings["interval_s"]
        if changed_stage or changed_status or due:
            kind = "stage_change" if changed_stage and prev_stage else "heartbeat"
            trigger = ("stage" if changed_stage else "status" if changed_status else "timer")
            rec = send(snap.heartbeat(kind), trigger)
            self._last_beat[run_id] = now  # a failure waits for the next interval, not 1 s
            if rec.get("http_status") == 400:
                self._pipeline_sent.discard(run_id)  # e.g. the server lost our stages: resend
            if _ok(rec):
                cols = {"stage": snap.stage or prev_stage, "status": snap.status,
                        "human_interventions": snap.human_interventions}
                if snap.status != "done" and prev_status == "done":
                    cols["done_at"] = None  # working again: the finish time was cleared
                self._save_state(run_id, **cols)
        return sent

    def _send_pipeline(self, snap: Snapshot, run_id: str, trigger: str, settings: dict,
                       sent: list[dict]) -> dict:
        rec = self.post(snap.pipeline(), run_id, trigger, settings)
        sent.append(rec)
        if _ok(rec):
            self._pipeline_sent.add(run_id)
            self._save_state(run_id, pipeline_at=rec["ts"])
        return rec

    # ------------------------------------------------------------ manual sends

    def send_now(self, kind: str, run_id: str | None = None, message: str | None = None) -> dict:
        """A send asked for from the portal: pipeline, heartbeat or done for the run."""
        settings = self.settings.load()
        run_id = run_id or self.pick_run(settings)
        if kind == "ping":
            return self.post({"type": "heartbeat"}, run_id, "manual", settings)
        if run_id is None:
            raise ValueError("no run to report: start a run or pick one")
        snap = Snapshot(self.db, run_id, self.models)
        if kind == "pipeline":
            return self._send_pipeline(snap, run_id, "manual", settings, [])
        if run_id not in self._pipeline_sent:  # a stage is only valid once the stages are known
            first = self._send_pipeline(snap, run_id, "manual", settings, [])
            if not _ok(first):
                return first
        if kind == "heartbeat":
            event = snap.heartbeat()
        elif kind == "done":
            event = snap.done()
            if message:
                event["message"] = message.strip()[:MESSAGE_MAX]
        else:
            raise ValueError(f"unknown kind {kind!r}")
        rec = self.post(event, run_id, "manual", settings)
        if _ok(rec):
            if kind == "done":
                self._save_state(run_id, status="done", done_at=rec["ts"], stage=snap.stage,
                                 human_interventions=snap.human_interventions)
            else:
                self._last_beat[run_id] = self.clock()
                self._save_state(run_id, stage=snap.stage, status=snap.status,
                                 human_interventions=snap.human_interventions)
        return rec

    def preview(self, run_id: str | None = None) -> dict | None:
        settings = self.settings.load()
        run_id = run_id or self.pick_run(settings)
        if run_id is None:
            return None
        try:
            snap = Snapshot(self.db, run_id, self.models)
        except ValueError:
            return None
        return {"run_id": run_id, "run_status": snap.run.get("status"), "stage": snap.stage,
                "status": snap.status, "pipeline": snap.pipeline(), "heartbeat": snap.heartbeat(),
                "done": snap.done()}

    def posts(self, limit: int = 100, run_id: str | None = None) -> list[dict]:
        sql = "SELECT * FROM heartbeat_posts"
        params: tuple = ()
        if run_id:
            sql += " WHERE run_id=?"
            params = (run_id,)
        rows = self.db.query(sql + " ORDER BY id DESC LIMIT ?", (*params, limit))
        out = []
        for r in rows:
            out.append({"id": r["id"], "ts": r["ts"], "run_id": r["run_id"], "type": r["type"],
                        "trigger": r["trigger"], "url": r["url"],
                        "payload": _parse(r["payload_json"]), "http_status": r["http_status"],
                        "response": _parse(r["response_json"]), "error": r["error"],
                        "duration_ms": r["duration_ms"]})
        return out

    # ------------------------------------------------------------ thread

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001, S110 - the reporter never stops on a bad tick
                pass
            self._stop.wait(self.poll_s)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="heartbeat", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 10) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_s)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


def _ok(rec: dict) -> bool:
    status = rec.get("http_status")
    return status is not None and 200 <= status < 300


def _parse(text: str | None):
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text
