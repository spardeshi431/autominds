"""Factory Floor reporter: tells the organizers' big screen where the run is.

The Buildathon reporting guide: small JSON events POSTed to `url` with a bearer token, at most
30 a minute. `pipeline` names our stages at the start; `heartbeat` every minute (3 minutes of
silence shows STALLED); `stage_change` at once when the stage or status changes;
`human_intervention` when a person steps in; `done` (compulsory) once the feature is shipped.
Sending `working` after `done` clears the finish time until the next `done`, so a change request
that arrives after the report reopens the run on the screen too. Every number is a running total,
so a lost message costs nothing. Reporting never raises into the run.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable

import httpx

from autominds.config import ModelsConfig, StatusCfg
from autominds.db import DB, now_iso
from autominds.events import EventBus, EventType
from autominds.metrics import compute_metrics
from autominds.runoptions import RunOptions

ACTOR = "status"
LIVE = ("running", "paused")
# our stations, in pipeline order: the stage names the screen shows (e.g. "gate 6/11")
STAGES = ("scout", "standards", "analyst", "planner", "developer", "gate", "reviewer", "merge",
          "final_qa", "deploy", "report")
AWAITING = "awaiting_change_requests"  # orchestrator.AWAITING (not imported: import cycle)
STAGE_OF = {"final_qa_recheck": "final_qa", AWAITING: "report"}
TASK_STATIONS = ("developer", "gate", "reviewer", "merge")
DOING = {
    "scout": "Reading the repo and running its tests",
    "standards": "Loading the Coditas engineering standards",
    "analyst": "Writing the spec from the problem statement",
    "planner": "Planning the tasks",
    "developer": "Writing code",
    "gate": "Running the test gate",
    "reviewer": "Reviewing the change",
    "merge": "Merging",
    "final_qa": "Final QA on the merged code",
    "final_qa_recheck": "Final QA recheck",
    "deploy": "Deploying",
    "report": "Writing the run report",
}
TYPES = ("pipeline", "heartbeat", "stage_change", "human_intervention", "artifact", "done")
STATUSES = ("working", "blocked", "waiting_on_human", "done")
NOW_MAX = 200
MAX_LINKS = 5
RATE_PER_MIN = 25  # the server allows 30 a minute
MIN_GAP_S = 3.0  # a stage change waits this long after the message before it
RETRY_S = 10.0  # a failed done is sent again after this
PIPELINE_RETRY_S = 30.0  # a failed pipeline is sent again after this (heartbeats go on meanwhile)
LEAN_S = 300.0  # after a 400, messages carry only the core fields for this long
LEAN_KEYS = ("stage", "status", "now")
BACKOFF_S = 20.0  # after a 429
FINAL_TRIES = 3
STALL_S = 180  # the screen's STALLED threshold


def _ok(code: int | None) -> bool:
    return code is not None and 200 <= code < 300


def public_repo_url(url: str | None) -> str | None:
    """An https link for the run's repo, with any credentials stripped; None when not a URL."""
    if not url:
        return None
    url = url.strip()
    m = re.match(r"^[\w.-]+@([\w.-]+):(.+)$", url)  # git@github.com:owner/repo.git
    if m:
        url = f"https://{m.group(1)}/{m.group(2)}"
    m = re.match(r"^(https?)://(?:[^@/]*@)?(.+)$", url)
    if not m:
        return None
    url = f"{m.group(1)}://{m.group(2)}"
    return url.removesuffix(".git")


def _one_line(text: str) -> str:
    return " ".join(str(text).split())[:NOW_MAX]


def _problems(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        found = body
        if isinstance(body, dict):
            found = body.get("problems") or body.get("detail") or body.get("error")
        text = "; ".join(map(str, found)) if isinstance(found, list) else str(found or "")
    except Exception:  # noqa: BLE001 - any body will do
        text = resp.text
    return f"HTTP {resp.status_code}" + (f": {text[:300]}" if text else "")


class StatusReporter:
    def __init__(self, cfg: StatusCfg, db: DB, bus: EventBus, run_id: str,
                 http: httpx.Client | None = None, poll_s: float = 1.0,
                 models: Callable[[], ModelsConfig] | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.cfg, self.db, self.bus, self.run_id = cfg, db, bus, run_id
        self.http = http
        self.poll_s = poll_s
        self.models = models
        self.clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sent: deque[float] = deque()
        self._last = float("-inf")  # when the last message went out
        self._hold_until = float("-inf")
        self._lean_until = float("-inf")
        self._tried = {"pipeline": float("-inf"), "done": float("-inf")}
        self._pipeline_ok = False
        self._done_ok = False
        self._key: tuple[str, str] | None = None
        self._human: int | None = None

    # ------------------------------------------------------------------ what the screen shows

    def _model_name(self, key: str | None) -> str:
        if not key:
            return "unknown"
        try:
            m = self.models().models.get(key) if self.models else None
        except Exception:  # noqa: BLE001 - the key is still a name
            m = None
        return m.model_id if m else key

    def _usage(self) -> dict:
        rows = self.db.query(
            "SELECT model_key, COUNT(*) AS n, COALESCE(SUM(prompt_tokens),0) AS tin, "
            "COALESCE(SUM(completion_tokens),0) AS tout, COALESCE(SUM(cost_usd),0) AS cost "
            "FROM llm_calls WHERE run_id=? GROUP BY model_key ORDER BY model_key", (self.run_id,))
        by: dict[str, dict] = {}
        for r in rows:
            name = self._model_name(r["model_key"])
            e = by.setdefault(name, {"model": name, "input_tokens": 0, "output_tokens": 0,
                                     "cost_usd": 0.0})
            e["input_tokens"] += int(r["tin"])
            e["output_tokens"] += int(r["tout"])
            e["cost_usd"] += float(r["cost"])
        models = []
        for e in by.values():
            if e["cost_usd"] > 0:  # open-weight at no price: leave it out, as the guide says
                e["cost_usd"] = round(e["cost_usd"], 4)
            else:
                del e["cost_usd"]
            models.append(e)
        return {"llm_calls": sum(int(r["n"]) for r in rows), "by_model": models}

    def stages(self, run: dict) -> list[str]:
        skipped = set(RunOptions.from_json(run.get("options_json")).skipped_stations())
        return [s for s in STAGES if s not in skipped] or list(STAGES)

    def state(self) -> dict:
        """Everything the screen shows for this run, from the database alone."""
        run = self.db.one("SELECT * FROM runs WHERE id=?", (self.run_id,))
        if run is None:
            raise ValueError(f"unknown run {self.run_id}")
        m = compute_metrics(self.db, self.run_id)
        stages = self.stages(run)
        station = run["current_station"] or ""
        stage = STAGE_OF.get(station, station)
        if stage not in stages:
            stage = (self._key[0] if self._key and self._key[0] in stages else stages[0])
        question = self.db.one("SELECT question FROM human_questions WHERE run_id=? AND "
                               "status='open' ORDER BY id DESC LIMIT 1", (self.run_id,))
        cr_open = self.db.one("SELECT 1 FROM change_requests WHERE run_id=? AND status IN "
                              "('pending','applying') LIMIT 1", (self.run_id,))
        awaiting = run["status"] == "running" and station == AWAITING and cr_open is None
        rs = run["status"]
        if rs == "done" or awaiting:
            status = "done"
        elif rs == "paused" or question:
            status = "waiting_on_human"
        elif rs in ("failed", "aborted"):
            status = "blocked"
        else:
            status = "working"
        summary = (f"{m.tasks_done}/{m.tasks_total} tasks done, "
                   f"{m.tests_passing}/{m.tests_total} tests passing")
        if status == "done":
            now = f"Shipped: {summary}" + ("; open for change requests" if awaiting else "")
        elif question:
            now = f"Waiting for a human answer: {question['question']}"
        elif rs == "paused":
            now = "Paused by a person"
        elif status == "blocked":
            now = f"Run {rs}: {run.get('error') or 'stopped'}"
        elif station == AWAITING:
            now = "Applying a change request"
        else:
            now = DOING.get(station, station.replace("_", " ") or "Starting")
            if station in TASK_STATIONS and m.tasks_total:
                now += f" · task {m.current_task_index}/{m.tasks_total}: {m.current_task_title}"
        links = {}
        repo = public_repo_url(run.get("repo_url"))
        if repo:
            links["repo"] = repo
        for k, v in (self.cfg.links or {}).items():
            if v and len(links) < MAX_LINKS:
                links[k] = v
        working = self.db.one("SELECT COUNT(*) AS n FROM agent_state WHERE run_id=? AND "
                              "status='working'", (self.run_id,))["n"]
        out = {
            "stages": stages, "stage": stage, "status": status, "now": _one_line(now),
            "agents_active": int(working), "human_interventions": int(run["human_inputs"] or 0),
            "usage": self._usage(),
        }
        if m.tasks_total:
            out["progress"] = {"done": m.tasks_done, "total": m.tasks_total}
        if m.tests_total or m.tests_passing or m.tests_failing:
            out["tests"] = {"passed": m.tests_passing, "failed": m.tests_failing}
        if links:
            out["links"] = links
        out["_summary"] = summary
        return out

    def payload(self, type_: str, state: dict | None = None, message: str | None = None,
                lean: bool = False) -> dict:
        """The message body. Lean (after the server refused a full one): only the core fields,
        so an unexpected field can never keep the tile from updating or the run from finishing."""
        if type_ not in TYPES:
            raise ValueError(f"unknown Factory Floor message type {type_!r}")
        s = state if state is not None else self.state()
        body: dict = {"type": type_}
        if type_ == "pipeline":
            keys = ("stages", "stage") if lean else ("stages", "stage", "status", "now")
            body.update({k: s[k] for k in keys if k in s})
        elif type_ == "human_intervention":
            body.update({k: s[k] for k in ("stage", "status", "human_interventions") if k in s})
            body["message"] = _one_line(message or "A person stepped in")
        elif type_ == "done":
            if not lean:
                body.update({k: v for k, v in s.items() if k not in ("stages", "_summary")})
                body["status"] = "done"
            summary = s.get("_summary")
            body["message"] = _one_line(message or (f"Shipped: {summary}" if summary else "Shipped"))
        else:
            keep = (lambda k: k in LEAN_KEYS) if lean else (lambda k: k not in ("stages", "_summary"))
            body.update({k: v for k, v in s.items() if keep(k)})
            if message:
                body["message"] = _one_line(message)
        return body

    # ------------------------------------------------------------------ sending

    def send(self, type_: str, state: dict | None = None, message: str | None = None,
             manual: bool = False, lean: bool | None = None) -> int | None:
        """Post one message and log it; returns the HTTP status (None: not sent). Never raises."""
        code: int | None = None
        payload: dict = {"type": type_}
        problems: list[str] = []
        if lean is None:
            lean = self.clock() < self._lean_until
        try:
            payload = self.payload(type_, state, message, lean=lean)
            token = os.environ.get(self.cfg.token_env or "", "")
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            client = self.http or httpx.Client()
            try:
                resp = client.post(self.cfg.url, json=payload, headers=headers,
                                   timeout=self.cfg.timeout_s)
                code = resp.status_code
                if code >= 400:
                    problems.append(_problems(resp))
            finally:
                if self.http is None:
                    client.close()
        except Exception as exc:  # noqa: BLE001 - reporting must never break a run
            problems.append(f"{type(exc).__name__}: {exc}")
        now = self.clock()
        self._sent.append(now)
        self._last = now
        if code == 429:
            self._hold_until = now + BACKOFF_S
        elif code == 400:
            self._lean_until = now + LEAN_S
            if type_ != "pipeline":
                self._pipeline_ok = False  # e.g. the server forgot our stages: name them again
        try:
            self.db.insert(
                "status_posts", run_id=self.run_id, ts=now_iso(), url=self.cfg.url,
                payload_json=json.dumps(payload), http_status=code,
                error="; ".join(problems) or None)
            how = "sent by hand" if manual else "sent"
            self.bus.emit(self.run_id, EventType.STATUS_POST, ACTOR,
                          f"factory floor: {type_} {how}, HTTP {code}", http_status=code,
                          message_type=type_, manual=manual)
        except Exception:  # noqa: BLE001, S110 - a failing log must not break the run either
            pass
        return code

    def send_now(self, type_: str, message: str | None = None, manual: bool = False) -> int | None:
        """Send one message at once (by hand, or the run's last); a refused full message is sent
        again lean."""
        try:
            s = self.state()
        except Exception:  # noqa: BLE001
            s = {}
        code = self.send(type_, s, message=message, manual=manual)
        if code == 400:
            code = self.send(type_, s, message=message, manual=manual, lean=True)
        return code

    def _room(self, now: float) -> bool:
        while self._sent and now - self._sent[0] >= 60:
            self._sent.popleft()
        return len(self._sent) < RATE_PER_MIN and now >= self._hold_until

    def _human_message(self) -> str:
        row = self.db.one("SELECT summary FROM events WHERE run_id=? AND actor='human' "
                          "ORDER BY id DESC LIMIT 1", (self.run_id,))
        return row["summary"] if row and row["summary"] else "A person stepped in"

    def tick(self) -> str | None:
        """One look at the run: sends at most one message, the most urgent one due. Returns
        its type, or None when nothing was due."""
        now = self.clock()
        if not self._room(now):
            return None
        try:
            s = self.state()
        except Exception:  # noqa: BLE001 - still say we are alive
            if now - self._last >= self.cfg.interval_s:
                self.send("heartbeat", state={})
                return "heartbeat"
            return None
        key = (s["stage"], s["status"])
        if self._human is None:
            self._human = s["human_interventions"]  # counted before this reporter started
        if s["status"] != "done":
            self._done_ok = False  # working again: the next finish needs its own done, at once
            self._tried["done"] = float("-inf")
        gap = now - self._last >= MIN_GAP_S
        if not self._pipeline_ok and now - self._tried["pipeline"] >= PIPELINE_RETRY_S:
            self._tried["pipeline"] = now
            self._pipeline_ok = _ok(self.send("pipeline", s))
            if self._key is None:
                self._key = key  # the pipeline already carried the stage and status
            return "pipeline"
        if s["status"] == "done" and not self._done_ok:
            if now - self._tried["done"] < RETRY_S or not gap:
                return None
            self._tried["done"] = now
            self._done_ok = _ok(self.send("done", s))
            self._key = key
            return "done"
        if key != self._key and gap:
            self._key = key
            self.send("stage_change", s)
            return "stage_change"
        if s["human_interventions"] > self._human and gap:
            self._human = s["human_interventions"]
            self.send("human_intervention", s, message=self._human_message())
            return "human_intervention"
        if now - self._last >= self.cfg.interval_s:
            self.send("heartbeat", s)
            return "heartbeat"
        return None

    def final(self) -> None:
        """The run thread ended: a finished run sends done (retried), any other a heartbeat
        carrying its end state (blocked, or waiting on a human when paused)."""
        try:
            s = self.state()
        except Exception:  # noqa: BLE001
            s = None
        if s is not None and s["status"] == "done":
            for i in range(FINAL_TRIES):
                if _ok(self.send("done", s, lean=i > 0 and self.clock() < self._lean_until)):
                    return
                if i + 1 < FINAL_TRIES:
                    time.sleep(2)
            return
        self.send("heartbeat", s if s is not None else {})

    # ------------------------------------------------------------------ thread

    def _run_status(self) -> str | None:
        row = self.db.one("SELECT status FROM runs WHERE id=?", (self.run_id,))
        return row["status"] if row else None

    def _loop(self) -> None:
        while not self._stop.is_set() and self._run_status() in LIVE:
            try:
                self.tick()
            except Exception:  # noqa: BLE001, S110 - never let reporting end the thread early
                pass
            self._stop.wait(self.poll_s)
        try:
            self.final()  # after the run row is final: it carries the end state
        except Exception:  # noqa: BLE001, S110
            pass

    @property
    def active(self) -> bool:
        return bool(self.cfg.enabled and self.cfg.url)

    def start(self) -> threading.Thread:
        if not self.active:
            self._thread = threading.Thread(target=lambda: None, daemon=True)
        else:
            self._thread = threading.Thread(target=self._loop, name=f"status-{self.run_id}",
                                            daemon=True)
        self._thread.start()
        return self._thread

    def stop(self, timeout_s: float = 15) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_s)
