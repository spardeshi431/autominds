"""Portal JSON API (/api) and the server-sent-events stream."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import tempfile
import threading
import time
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import (
    APIRouter,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import ValidationError

from autominds.api import schemas as S
from autominds.api.auth_routes import current_email
from autominds.api.github_routes import valid_full_name
from autominds.app import config_dir
from autominds.config import ModelsConfig, load_config
from autominds.db import DB
from autominds.delivery import LOCAL_USER, DeliveryError, DeliveryService, push_approved
from autominds.delivery import environments as list_environments
from autominds.events import EventType
from autominds.github.connection import load_connection
from autominds.human import record_human_intervention
from autominds.intake import submit_change_request
from autominds.ladders import (
    LADDER_EXPLAINER,
    ROLE_DESCRIPTIONS,
    ROLES,
    AutoLadders,
    apply_probe_contexts,
    auto_ladders,
    guess_family,
    latest_probe_rows,
    suggestion,
)
from autominds.metrics import compute_metrics
from autominds.modelset import (
    commit_overlay,
    delete_overlay,
    key_hint,
    provider_env_name,
    restore_secrets,
    save_secret,
    snapshot_secrets,
    stage_overlay,
)
from autominds.orchestrator import STATION_AGENT
from autominds.probe.runner import LADDER_LEN
from autominds.review_threads import ThreadStore
from autominds.runoptions import Delivery, RunOptions, StopAfter
from autominds.transcript import (
    LIMIT_DEFAULT,
    LIMIT_MAX,
    BadCursor,
    transcript_agents,
    transcript_call,
)
from autominds.transcript import transcript as build_transcript
from autominds.workspace import gitread

api_router = APIRouter(prefix="/api")

TITLE_MAX = 80
EVENT_LIMIT_MAX = 2000
STREAM_POLL_S, METRICS_EVERY_S, HEARTBEAT_EVERY_S = 1.0, 2.0, 15.0  # tests monkeypatch these


def _by(request: Request) -> dict:
    email = current_email(request)
    return {"by": email} if email else {}


def _db(request: Request) -> DB:
    return request.app.state.db


def _run_row(db: DB, run_id: str) -> dict:
    row = db.one("SELECT * FROM runs WHERE id=?", (run_id,))
    if row is None:
        raise HTTPException(404, f"unknown run {run_id}")
    return row


def _parse(ts: str | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None
    if dt is not None and dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _json(text: str | None, default=None):
    if not text:
        return default
    try:
        return json.loads(text)
    except ValueError:
        return text if default is None else default


def _title(problem: str | None) -> str:
    for line in (problem or "").splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line[:TITLE_MAX]
    return ""


def _event(row: dict) -> S.Event:
    payload = _json(row["payload_json"], {})
    return S.Event(id=row["id"], ts=row["ts"], type=row["type"], actor=row["actor"],
                   summary=row["summary"], task_id=row["task_id"],
                   payload=payload if isinstance(payload, dict) else {"value": payload})


def _events_after(db: DB, run_id: str, after: int, limit: int = EVENT_LIMIT_MAX) -> list[S.Event]:
    return [_event(r) for r in db.query(
        "SELECT * FROM events WHERE run_id=? AND id>? ORDER BY id LIMIT ?", (run_id, after, limit))]


# ------------------------------------------------------------------ runs

def _summary(db: DB, run: dict) -> S.RunSummary:
    m = compute_metrics(db, run["id"])
    tokens = db.one("SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS n FROM llm_calls "
                    "WHERE run_id=?", (run["id"],))["n"]
    created = _parse(run["created_at"])
    end = datetime.now(UTC)
    if run["status"] != "running":
        last = db.one("SELECT ts FROM events WHERE run_id=? ORDER BY id DESC LIMIT 1", (run["id"],))
        end = _parse(last["ts"]) if last else None
        end = end or created
    duration = max(0.0, (end - created).total_seconds()) if created and end else 0.0
    return S.RunSummary(id=run["id"], created_at=run["created_at"], status=run["status"],
                        repo_url=run["repo_url"], problem_title=_title(run["problem"]),
                        percent_complete=m.percent_complete, cost_usd=m.cost_usd, tokens=tokens,
                        duration_s=duration)


@api_router.get("/runs", response_model=list[S.RunSummary])
def list_runs(request: Request):
    db = _db(request)
    return [_summary(db, r) for r in db.query("SELECT * FROM runs ORDER BY created_at DESC, id DESC")]


def _safe_name(name: str | None) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]", "_", Path((name or "").replace("\\", "/")).name).lstrip(".")
    return base or "standards.txt"


@api_router.post("/runs", response_model=S.RunCreated)
async def create_run(
    request: Request,
    problem: Annotated[str, Form()] = "",
    repo_url: Annotated[str | None, Form()] = None,
    empty: Annotated[bool, Form()] = False,
    target_branch: Annotated[str, Form()] = "main",
    freeze_at: Annotated[str | None, Form()] = None,
    checkpoint_at: Annotated[str | None, Form()] = None,
    stop_after: Annotated[StopAfter, Form()] = "full",
    push: Annotated[bool | None, Form()] = None,
    deploy: Annotated[bool, Form()] = True,
    final_qa: Annotated[bool, Form()] = True,
    github_repo: Annotated[str | None, Form()] = None,
    github_review: Annotated[bool, Form()] = False,
    delivery: Annotated[Delivery | None, Form()] = None,
    deploy_env: Annotated[str | None, Form()] = None,
    standards: Annotated[list[UploadFile] | None, File()] = None,
):
    repo_url = (repo_url or "").strip() or None
    github_repo = (github_repo or "").strip() or None
    if github_repo:
        if not valid_full_name(github_repo):
            raise HTTPException(422, "invalid repository name")
        canonical = f"https://github.com/{github_repo}.git"
        if repo_url and repo_url.rstrip("/").removesuffix(".git").lower() != canonical.removesuffix(".git").lower():
            raise HTTPException(422, "repo_url and github_repo disagree")
        repo_url = canonical
    if github_review:
        cfg = request.app.state.cfg
        if load_connection(cfg.factory.data_dir) is None:
            raise HTTPException(422, "Connect GitHub first to review on pull requests")
        if not github_repo:
            raise HTTPException(422, "Review on GitHub needs a repo picked from GitHub")
        if not (cfg.factory.push if push is None else push):
            raise HTTPException(422, "Review on GitHub needs push on")
        if stop_after in ("spec", "plan"):
            raise HTTPException(422, "Review on GitHub needs the run to reach review")
    if not problem.strip():
        raise HTTPException(422, "problem must not be empty")
    if bool(repo_url) == empty:
        raise HTTPException(422, "give exactly one of repo_url or empty=true")
    # delivery: what happens to the target after the report (a push or deploy request that waits
    # for an approval); unset, a legacy `push=true` reads as a push request
    extra = {"delivery": delivery} if delivery else {}
    if delivery == "deploy":
        extra["deploy_env"] = (deploy_env or "").strip() or None
    options = RunOptions(stop_after=stop_after, push=push, deploy=deploy, final_qa=final_qa,
                          github_review=github_review, **extra)
    orch = request.app.state.orchestrator
    email = current_email(request)
    uploads = [(_safe_name(f.filename), await f.read()) for f in standards or [] if f.filename]

    def create() -> str:
        with tempfile.TemporaryDirectory(prefix="autominds-standards-") as tmp:
            docs = []
            for i, (name, data) in enumerate(uploads):
                folder = Path(tmp) / str(i)  # same basename twice must not overwrite
                folder.mkdir()
                (folder / name).write_bytes(data)
                docs.append(folder / name)
            run_id = orch.create_run(problem, repo_url, target_branch, docs,
                                     (freeze_at or None), (checkpoint_at or None), options=options,
                                     created_by=email, github_repo=github_repo)
        orch.start(run_id)
        return run_id

    try:
        run_id = await run_in_threadpool(create)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return S.RunCreated(run_id=run_id)


@api_router.get("/runs/{run_id}", response_model=S.RunDetail)
def run_detail(run_id: str, request: Request):
    db = _db(request)
    run = _run_row(db, run_id)
    return S.RunDetail(
        run=S.RunRow(**{k: run[k] for k in S.RunRow.model_fields}),
        metrics=compute_metrics(db, run_id),
        stations=db.query("SELECT * FROM stations WHERE run_id=? ORDER BY id", (run_id,)),
        tasks=db.query("SELECT * FROM tasks WHERE run_id=? ORDER BY id", (run_id,)),
        artifacts=db.query("SELECT name, kind, updated_at FROM artifacts WHERE run_id=? ORDER BY name",
                           (run_id,)),
        options=RunOptions.from_json(run.get("options_json")), github_repo=run.get("github_repo"))


@api_router.get("/runs/{run_id}/events", response_model=list[S.Event])
def run_events(run_id: str, request: Request, after: int = 0, type: str | None = None,
               agent: str | None = None, task: int | None = None,
               limit: Annotated[int, Query(ge=1, le=EVENT_LIMIT_MAX)] = 500):
    db = _db(request)
    _run_row(db, run_id)
    sql, args = "SELECT * FROM events WHERE run_id=? AND id>?", [run_id, after]
    for column, value in (("type", type), ("actor", agent), ("task_id", task)):
        if value is not None:
            sql += f" AND {column}=?"
            args.append(value)
    return [_event(r) for r in db.query(sql + " ORDER BY id LIMIT ?", (*args, limit))]


@api_router.get("/runs/{run_id}/audit.json", response_model=list[S.Event])
def audit(run_id: str, request: Request):
    db = _db(request)
    _run_row(db, run_id)
    events = [e.model_dump() for e in _events_after(db, run_id, 0, -1)]
    return JSONResponse(events, headers={
        "Content-Disposition": f'attachment; filename="audit-{run_id}.json"'})


# ------------------------------------------------------------------ SSE

def _frame(event: str, data: str, event_id: int | None = None) -> str:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {data}\n\n"


@api_router.get("/runs/{run_id}/stream")
async def stream(run_id: str, request: Request, after: int | None = None,
                 timeout_s: float | None = None, last_event_id: Annotated[str | None, Header()] = None):
    db = _db(request)
    await run_in_threadpool(_run_row, db, run_id)
    if after is None:
        after = int(last_event_id) if last_event_id and last_event_id.isdigit() else 0

    async def gen():
        cursor, started = after, time.monotonic()
        last_metrics, last_beat = float("-inf"), time.monotonic()
        while True:
            now = time.monotonic()
            if timeout_s is not None and now - started >= timeout_s:
                return
            if await request.is_disconnected():
                return
            for ev in await run_in_threadpool(_events_after, db, run_id, cursor):
                cursor = ev.id
                yield _frame("event", ev.model_dump_json(), ev.id)
            if now - last_metrics >= METRICS_EVERY_S:
                last_metrics = now
                m = await run_in_threadpool(compute_metrics, db, run_id)
                yield _frame("metrics", m.model_dump_json())
            if now - last_beat >= HEARTBEAT_EVERY_S:
                last_beat = now
                yield ": heartbeat\n\n"
            await asyncio.sleep(STREAM_POLL_S)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ agents, usage, calls

@api_router.get("/runs/{run_id}/agents", response_model=list[S.AgentCard])
def agents(run_id: str, request: Request):
    db = _db(request)
    _run_row(db, run_id)
    usage = {r["agent"]: r for r in db.query(
        "SELECT agent, COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS tin, "
        "COALESCE(SUM(completion_tokens),0) AS tout, COALESCE(SUM(cost_usd),0) AS cost, "
        "COALESCE(AVG(latency_ms),0) AS lat FROM llm_calls WHERE run_id=? GROUP BY agent", (run_id,))}
    now, spent = datetime.now(UTC), {}
    for st in db.query("SELECT name, started_at, ended_at FROM stations WHERE run_id=?", (run_id,)):
        a, b = _parse(st["started_at"]), _parse(st["ended_at"]) or now  # a running station counts up to now
        if a:
            agent = STATION_AGENT.get(st["name"], st["name"])
            spent[agent] = spent.get(agent, 0.0) + max(0.0, (b - a).total_seconds())
    states = {r["agent"]: r for r in db.query("SELECT * FROM agent_state WHERE run_id=?", (run_id,))}
    cards = []
    for name in sorted(set(states) | {a for a in usage if a is not None}):
        row, u = states.get(name, {}), usage.get(name, {})
        cards.append(S.AgentCard(
            agent=name, status=row.get("status") or "idle", task_id=row.get("task_id"),
            step=row.get("step"), model_key=row.get("model_key"), updated_at=row.get("updated_at"),
            calls=u.get("calls", 0), tokens_in=u.get("tin", 0), tokens_out=u.get("tout", 0),
            cost_usd=round(u.get("cost", 0.0), 6), avg_latency_ms=u.get("lat", 0.0),
            time_spent_s=spent.get(name, 0.0)))
    return cards


@api_router.get("/runs/{run_id}/timeline", response_model=list[S.TimelineItem])
def timeline(run_id: str, request: Request):
    db = _db(request)
    _run_row(db, run_id)
    return [S.TimelineItem(name=r["name"], agent=STATION_AGENT.get(r["name"], r["name"]),
                           task_id=r["task_id"], start=r["started_at"], end=r["ended_at"],
                           status=r["status"])
            for r in db.query("SELECT * FROM stations WHERE run_id=? ORDER BY id", (run_id,))]


_GROUPS = {"agent": "agent", "model": "model_key", "task": "task_id"}


@api_router.get("/runs/{run_id}/usage", response_model=list[S.UsageRow])
def usage(run_id: str, request: Request, group: Literal["agent", "model", "task"] = "agent"):
    db = _db(request)
    _run_row(db, run_id)
    col = _GROUPS[group]
    rows = db.query(
        f"SELECT {col} AS k, COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS tin, "
        "COALESCE(SUM(completion_tokens),0) AS tout, COALESCE(SUM(cost_usd),0) AS cost "
        f"FROM llm_calls WHERE run_id=? GROUP BY {col} ORDER BY {col}", (run_id,))
    return [S.UsageRow(key="-" if r["k"] is None else str(r["k"]), calls=r["calls"],
                       tokens_in=r["tin"], tokens_out=r["tout"], cost_usd=round(r["cost"], 6))
            for r in rows]


CALL_COLUMNS = ", ".join(S.LlmCallSummary.model_fields)


@api_router.get("/runs/{run_id}/llm-calls", response_model=list[S.LlmCallSummary])
def llm_calls(run_id: str, request: Request, agent: str | None = None, model: str | None = None,
              task: int | None = None):
    db = _db(request)
    _run_row(db, run_id)
    sql, args = f"SELECT {CALL_COLUMNS} FROM llm_calls WHERE run_id=?", [run_id]
    for column, value in (("agent", agent), ("model_key", model), ("task_id", task)):
        if value is not None:
            sql += f" AND {column}=?"
            args.append(value)
    return db.query(sql + " ORDER BY id", tuple(args))


@api_router.get("/runs/{run_id}/transcript", response_model=list[S.TranscriptItem])
def run_transcript(run_id: str, request: Request, agent: str | None = None, task: int | None = None,
                   after: str | None = None, limit: int = Query(LIMIT_DEFAULT, ge=1, le=LIMIT_MAX),
                   bodies: bool = True):
    db = _db(request)
    _run_row(db, run_id)
    try:
        return build_transcript(db, request.app.state.cfg.factory.runs_dir, run_id, agent, task,
                                after, limit, bodies)
    except BadCursor as e:
        raise HTTPException(422, str(e)) from e


@api_router.get("/runs/{run_id}/transcript/llm-calls/{call_id}", response_model=S.TranscriptItem)
def run_transcript_call(run_id: str, call_id: int, request: Request):
    db = _db(request)
    _run_row(db, run_id)
    item = transcript_call(db, run_id, call_id)
    if item is None:
        raise HTTPException(404, "llm call not found in this run")
    return item


@api_router.get("/runs/{run_id}/transcript/agents", response_model=list[S.TranscriptAgent])
def run_transcript_agents(run_id: str, request: Request):
    db = _db(request)
    _run_row(db, run_id)
    return transcript_agents(db, request.app.state.cfg.factory.runs_dir, run_id)


@api_router.get("/llm-calls/{call_id}", response_model=S.LlmCallDetail)
def llm_call(call_id: int, request: Request):
    row = _db(request).one("SELECT * FROM llm_calls WHERE id=?", (call_id,))
    if row is None:
        raise HTTPException(404, f"unknown llm call {call_id}")
    row = {**row, "request": _json(row.pop("request_json")), "response": _json(row.pop("response_json"))}
    return S.LlmCallDetail(**row)


@api_router.get("/runs/{run_id}/artifacts/{name}", response_class=PlainTextResponse)
def artifact(run_id: str, name: str, request: Request):
    # only names registered in the artifacts table are served; the name is never joined to a path
    row = _db(request).one("SELECT path FROM artifacts WHERE run_id=? AND name=?", (run_id, name))
    if row is None:
        raise HTTPException(404, f"unknown artifact {name}")
    try:
        return PlainTextResponse(Path(row["path"]).read_text(encoding="utf-8"))
    except OSError as e:
        raise HTTPException(404, f"artifact {name} is not readable") from e


@api_router.get("/runs/{run_id}/status-posts", response_model=list[S.StatusPost])
def status_posts(run_id: str, request: Request):
    db = _db(request)
    _run_row(db, run_id)
    return [S.StatusPost(id=r["id"], ts=r["ts"], url=r["url"], payload=_json(r["payload_json"]),
                         http_status=r["http_status"], error=r["error"])
            for r in db.query("SELECT * FROM status_posts WHERE run_id=? ORDER BY id", (run_id,))]


@api_router.get("/runs/{run_id}/review-threads", response_model=list[S.ReviewThread])
def review_threads(run_id: str, request: Request, task: int | None = None):
    """The run's review threads (or one task's) with their replies, by task, attempt and id."""
    db = _db(request)
    _run_row(db, run_id)
    return [S.ReviewThread.model_validate(asdict(t)) for t in ThreadStore(db, run_id).threads(task)]


# ------------------------------------------------------------------ human input and control

@api_router.get("/runs/{run_id}/questions", response_model=list[S.Question])
def questions(run_id: str, request: Request):
    db = _db(request)
    _run_row(db, run_id)
    return [S.Question(**{**r, "options": _json(r["options_json"], [])})
            for r in db.query("SELECT * FROM human_questions WHERE run_id=? ORDER BY id", (run_id,))]


@api_router.post("/questions/{qid}/answer", status_code=204)
def answer_question(qid: int, body: S.AnswerBody, request: Request):
    if _db(request).one("SELECT id FROM human_questions WHERE id=?", (qid,)) is None:
        raise HTTPException(404, f"unknown question {qid}")
    try:
        request.app.state.orchestrator.human.answer(qid, body.answer, current_email(request))
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    return Response(status_code=204)


@api_router.post("/runs/{run_id}/change-requests", response_model=S.ChangeRequestCreated)
def change_request(run_id: str, body: S.ChangeRequestBody, request: Request):
    db = _db(request)
    if _run_row(db, run_id)["status"] == "aborted":
        raise HTTPException(409, f"run {run_id} was aborted; a change request would never apply")
    try:
        cr_id = submit_change_request(db, request.app.state.bus, run_id, body.text, "portal",
                                   by=current_email(request))
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return S.ChangeRequestCreated(id=cr_id)


# ------------------------------------------------------------------ delivery (push / deploy)

def _delivery(request: Request) -> DeliveryService:
    service = getattr(request.app.state, "delivery", None)
    if service is None:
        state = request.app.state
        service = state.delivery = DeliveryService(state.cfg, state.db, state.bus)
    return service


def _decider(request: Request) -> str:
    """Who decided: the signed-in user, or `local user` when the portal runs without sign-in."""
    return current_email(request) or LOCAL_USER


def _delivery_call(fn, *args):
    try:
        return fn(*args)
    except DeliveryError as e:
        raise HTTPException(e.status, str(e)) from e


@api_router.get("/environments", response_model=list[S.Environment])
def environments(request: Request):
    return list_environments(request.app.state.cfg)


@api_router.get("/runs/{run_id}/git", response_model=S.GitStatus)
def run_git(run_id: str, request: Request):
    """Branch, head, remote (credentials stripped), ahead/behind against the remote-tracking ref
    (never fetched here), the commits since the run's start and the last push."""
    db = _db(request)
    run = _run_row(db, run_id)
    st = _delivery_call(_delivery(request).git_status, run_id)
    out = S.GitStatus(**{k: v for k, v in vars(st).items() if k != "commits"},
                      commits=[S.GitCommit(**vars(c)) for c in st.commits],
                      push_failing=bool(run.get("push_failing")),
                      push_approved=push_approved(db, run_id))
    last = db.one("SELECT ts, payload_json FROM events WHERE run_id=? AND type=? ORDER BY id DESC "
                  "LIMIT 1", (run_id, EventType.GIT_PUSH.value))
    if last is not None:
        p = _json(last["payload_json"], {})
        by = db.one("SELECT decided_by FROM deliveries WHERE run_id=? AND kind='push' AND "
                    "status='succeeded' ORDER BY id DESC LIMIT 1", (run_id,))
        out.last_push = S.LastPush(ts=last["ts"], branch=p.get("branch"), remote=p.get("remote"),
                                   by=by["decided_by"] if by else None)
    return out


@api_router.get("/runs/{run_id}/deliveries", response_model=list[S.Delivery])
def run_deliveries(run_id: str, request: Request):
    return _delivery_call(_delivery(request).list, run_id)


@api_router.post("/runs/{run_id}/deliveries", response_model=S.Delivery)
def request_delivery(run_id: str, body: S.DeliveryCreate, request: Request):
    """A push or deploy request, `awaiting_approval`: nothing happens until it is approved."""
    return _delivery_call(_delivery(request).request, run_id, body.kind, body.environment,
                          _decider(request))


@api_router.post("/runs/{run_id}/deliveries/{did}/approve", response_model=S.Delivery)
def approve_delivery(run_id: str, did: int, body: S.DeliveryDecision, request: Request):
    """The explicit human approval (`{"confirm": true}`): the push or deployment then runs in
    the background; poll the deliveries list for its result."""
    return _delivery_call(_delivery(request).approve, run_id, did, _decider(request))


@api_router.post("/runs/{run_id}/deliveries/{did}/reject", response_model=S.Delivery)
def reject_delivery(run_id: str, did: int, request: Request):
    return _delivery_call(_delivery(request).reject, run_id, did, _decider(request))


@api_router.post("/runs/{run_id}/deliveries/{did}/stop", response_model=S.Delivery)
def stop_delivery(run_id: str, did: int, request: Request):
    """Stop a running deployment (the local app, or the environment's stop_cmd)."""
    return _delivery_call(_delivery(request).stop, run_id, did, _decider(request))


CONTROL_FROM = {"pause": ("running",), "resume": ("failed", "paused"),
                "abort": ("created", "running", "paused", "failed")}


@api_router.post("/runs/{run_id}/{action}", status_code=204)
def control(run_id: str, action: Literal["pause", "resume", "abort"], request: Request):
    db, orch = _db(request), request.app.state.orchestrator
    row = _run_row(db, run_id)
    status = row["status"]
    if status not in CONTROL_FROM[action]:
        raise HTTPException(409, f"cannot {action} run {run_id} in status {status!r}")
    if status == "running" and row.get("stop_requested") == action:
        return Response(status_code=204)  # already stopping: a repeated click is not new input
    try:
        getattr(orch, action)(run_id)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    record_human_intervention(db, request.app.state.bus, run_id, action, "api",
                             by=current_email(request))
    return Response(status_code=204)


# ------------------------------------------------------------------ models, probe, bench

@api_router.get("/models", response_model=S.ModelsResponse)
def models(request: Request):
    cfg, gateway = request.app.state.cfg.models, request.app.state.gateway
    allowed = set(gateway.allowed_models())
    return S.ModelsResponse(
        models=[S.ModelInfo(key=k, provider=m.provider, model_id=m.model_id, family=m.family,
                            open_weight=m.open_weight, allowed=k in allowed,
                            price_in_per_m=m.price_in_per_m, price_out_per_m=m.price_out_per_m, context=m.context,
                            json_mode=m.json_mode,
                            roles=[r for r, ladder in cfg.roles.items() if k in ladder])
                for k, m in cfg.models.items()],
        roles=cfg.roles)


@api_router.post("/models/{key}/test", response_model=S.ModelTestResult)
async def model_test(key: str, request: Request):
    model = request.app.state.cfg.models.models.get(key)
    if model is None:
        raise HTTPException(404, f"unknown model {key}")
    gateway = request.app.state.gateway
    body = {"model": key, "messages": [{"role": "user", "content": "Reply with: ok"}],
            "max_tokens": 8}
    if model.json_mode:  # the factory's JSON calls use it: a server that rejects it must fail here
        body["messages"][0]["content"] = 'Reply with the JSON {"ok": true}'
        body["response_format"] = {"type": "json_object"}
        body["max_tokens"] = 16
    t0 = time.monotonic()
    try:
        # this model only, one attempt: a fallback's answer would hide a down model
        data = await run_in_threadpool(partial(gateway.chat, "api-test", "probe", None, body,
                                               fallback=False, retry=False,
                                               prompt_name="model_test"))
    except Exception as e:  # noqa: BLE001 - any failure is reported to the portal, not raised
        return S.ModelTestResult(ok=False, error=str(e) or type(e).__name__)
    usage_ = (data or {}).get("usage") or {}
    tokens = usage_.get("total_tokens") or (usage_.get("prompt_tokens", 0) + usage_.get("completion_tokens", 0))
    return S.ModelTestResult(ok=True, latency_ms=int((time.monotonic() - t0) * 1000), tokens=tokens)


@api_router.get("/probe/latest", response_model=list[S.ProbeResult])
def probe_latest(request: Request):
    return _db(request).query(
        "SELECT * FROM probe_results WHERE run_id=(SELECT run_id FROM probe_results "
        "ORDER BY id DESC LIMIT 1) ORDER BY id")


def _suggestion_body(request: Request) -> dict:
    state = request.app.state
    cfg = state.cfg.models
    auto = suggestion(cfg, state.db, state.gateway)
    latest = state.db.one("SELECT run_id FROM probe_results ORDER BY id DESC LIMIT 1")
    current = {r: list(cfg.roles.get(r, [])) for r in ROLES}
    return {**auto.model_dump(), "run_id": latest["run_id"] if latest else None,
            "selection": cfg.selection, "current": current,
            "differs": any(current[r] != auto.roles.get(r, []) for r in ROLES)}


@api_router.get("/probe/suggested")
def probe_suggested(request: Request):
    """The automatic ladders from the latest probe results, with a reason per role."""
    body = _suggestion_body(request)
    if body["run_id"] is None:
        raise HTTPException(404, "no probe has run yet")
    return body


_probe_lock = threading.Lock()  # held for the whole life of a running probe


@api_router.post("/probe", status_code=202)
def probe(request: Request):
    try:
        run_probe = importlib.import_module("autominds.probe").run_probe
    except ModuleNotFoundError as e:
        if e.name != "autominds.probe":
            raise
        return JSONResponse({"detail": "probe not available"}, status_code=501)
    if not _probe_lock.acquire(blocking=False):
        raise HTTPException(409, "a probe is already running")
    state = request.app.state

    def work() -> None:
        try:
            run_probe(state.gateway, state.cfg.models)
        except Exception as e:  # noqa: BLE001 - reported on the audit log, never lost
            state.bus.emit("probe", EventType.ERROR, "probe", f"probe failed: {e}", error=str(e))
        finally:
            _probe_lock.release()

    threading.Thread(target=work, name="autominds-probe", daemon=True).start()
    return Response(status_code=202)


@api_router.get("/bench", response_model=list[S.BenchResult])
def bench(request: Request):
    return _db(request).query("SELECT * FROM bench_results ORDER BY id")


# ------------------------------------------------------------------ connected model set

def _latest_probe_rows(db: DB) -> list[dict]:
    return latest_probe_rows(db)  # each model's latest probe batch


def _model_set_view(request: Request) -> S.ModelSetView:
    state = request.app.state
    cfg = state.cfg.models
    auto = suggestion(cfg, state.db, state.gateway)
    source = getattr(state, "model_source", "config")
    roles = {r: list(v) for r, v in cfg.roles.items()}  # one snapshot for roles and reasons
    hand = "set by hand" if source == "portal" else "from config/models.yaml"
    reasons = {r: (auto.reasons.get(r, hand) if roles.get(r) == auto.roles.get(r) else hand)
               for r in roles}
    return S.ModelSetView(
        source=source,
        competition_mode=cfg.competition_mode,
        providers=[S.ProviderView(name=p.name, base_url=p.base_url,
                                  key_set=bool(p.api_key()), key_hint=key_hint(p.api_key_env or ""))
                   for p in cfg.providers.values()],
        models=models(request).models,
        roles=roles, reasons=reasons, warnings=auto.warnings,
        role_descriptions=ROLE_DESCRIPTIONS, explainer=LADDER_EXPLAINER)


@api_router.get("/model-set", response_model=S.ModelSetView)
def model_set(request: Request):
    return _model_set_view(request)


DISCOVER_DEADLINE_S, DISCOVER_MAX_BYTES = 10.0, 1_000_000


def _norm_url(url: str) -> str:
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"),
                       parts.query, "")) 


def _fetch_models(url: str, headers: dict, host: str) -> bytes:
    deadline = time.monotonic() + DISCOVER_DEADLINE_S
    try:
        with httpx.Client(timeout=httpx.Timeout(DISCOVER_DEADLINE_S), follow_redirects=False) as c:
            with c.stream("GET", url, headers=headers) as resp:
                if 300 <= resp.status_code < 400:
                    raise HTTPException(502, "provider redirected")
                if resp.status_code // 100 != 2:
                    raise HTTPException(502, f"provider returned HTTP {resp.status_code}")
                chunks, size = [], 0
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if size > DISCOVER_MAX_BYTES:
                        raise HTTPException(502, "response was too large")
                    if time.monotonic() > deadline:
                        raise HTTPException(502, f"{host} took too long to answer")
                    chunks.append(chunk)
                return b"".join(chunks)
    except httpx.InvalidURL:
        raise HTTPException(422, "base URL is not valid") from None
    except httpx.UnsupportedProtocol:
        raise HTTPException(422, "base URL must start with http:// or https://") from None
    except httpx.TimeoutException:
        raise HTTPException(502, f"{host} took too long to answer") from None
    except httpx.HTTPError:
        raise HTTPException(502, f"could not reach {host}") from None


def _check_base_url(base_url: str) -> str:
    """The URL's host (for messages); 422 unless it is an http(s) URL with a host."""
    try:
        parts = urlsplit(base_url.strip())
        host = parts.netloc or base_url
        _norm_url(base_url)
    except ValueError:
        raise HTTPException(422, "base URL is not valid") from None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise HTTPException(422, "base URL must start with http:// or https://")
    return host


@api_router.post("/model-set/discover")
def model_set_discover(body: S.DiscoverRequest, request: Request):
    host = _check_base_url(body.base_url)
    key = body.api_key
    if not key and body.provider:
        provider = request.app.state.cfg.models.providers.get(body.provider)
        if provider is None or _norm_url(provider.base_url) != _norm_url(body.base_url):
            raise HTTPException(422, "enter the API key to discover models at a new URL")
        key = os.environ.get(provider_env_name(body.provider))
    url = body.base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    raw = _fetch_models(url, headers, host)
    try:
        data = json.loads(raw)
    except ValueError:
        raise HTTPException(502, "response was not JSON") from None
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise HTTPException(502, "response had no model list")
    found = [i for i in items if isinstance(i, dict) and isinstance(i.get("id"), str)]
    return {"models": sorted({i["id"] for i in found}),
            "details": {i["id"]: _model_details(i) for i in found}}


def _per_million(value) -> float | None:
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return round(price * 1_000_000, 6) if price >= 0 else None


def _model_details(item: dict) -> dict:
    """What a provider's model list says about one model (OpenRouter: context_length and
    per-token prices); None where it says nothing."""
    from autominds.probe.runner import _context_length

    pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
    return {"context": _context_length(item),
            "price_in_per_m": _per_million(pricing.get("prompt")),
            "price_out_per_m": _per_million(pricing.get("completion"))}


_MODEL_KEY_RE = re.compile(r"[A-Za-z0-9._-]+")
_MODEL_SET_LOCK = threading.Lock()  # PUT and DELETE rewrite the overlay, secrets and live set


def _candidate(draft: S.ModelSetDraft, current: ModelsConfig, data_dir: Path,
               probe_rows: list[dict]) -> ModelsConfig:
    """Build and validate the new set; raises HTTPException 422 before anything is written."""
    def bad(msg: str):
        raise HTTPException(422, msg)

    names = [p.name for p in draft.providers]
    if len(set(names)) != len(names):
        bad("duplicate provider names")
    keys = [m.key for m in draft.models]
    if len(set(keys)) != len(keys):
        bad("duplicate model keys")
    envs = [provider_env_name(n) for n in names]
    if len(set(envs)) != len(envs):
        bad("provider names collide (they map to the same key name): use clearly different names")
    for p in draft.providers:
        if not p.name.strip() or not p.base_url.strip():
            bad("every provider needs a name and a base URL")
        _check_base_url(p.base_url)
        if p.api_key and any(ord(c) < 32 or ord(c) == 127 for c in p.api_key):
            bad("API key contains control characters")
        if not p.api_key:
            cur = current.providers.get(p.name)
            reusable = (cur is not None and cur.api_key_env == provider_env_name(p.name)
                        and _norm_url(cur.base_url) == _norm_url(p.base_url)
                        and os.environ.get(provider_env_name(p.name)))
            if not reusable:
                bad(f"enter the API key for provider {p.name}: it is new or its base URL changed")
    for m in draft.models:
        if not _MODEL_KEY_RE.fullmatch(m.key) or m.key == "auto":
            bad(f"model key {m.key!r} must use only letters, digits, . _ - and not be 'auto'")
        if not m.model_id.strip():
            bad(f"model {m.key} needs a model id")
        if m.provider not in names:
            bad(f"model {m.key} names unknown provider {m.provider}")
    providers = {p.name: {"base_url": p.base_url.strip(), "api_key_env": provider_env_name(p.name),
                          "usage_accounting": "openrouter.ai" in p.base_url} for p in draft.providers}
    live = current.models
    models_ = {m.key: {"provider": m.provider, "model_id": m.model_id,
                       "family": m.family or guess_family(m.model_id), "open_weight": m.open_weight,
                       "price_in_per_m": m.price_in_per_m, "price_out_per_m": m.price_out_per_m,
                       "context": m.context if m.context is not None
                       else (live[m.key].context if m.key in live else 32768),
                       "json_mode": m.json_mode if m.json_mode is not None
                       else (live[m.key].json_mode if m.key in live else True)}
                      for m in draft.models}
    try:
        cand = ModelsConfig(competition_mode=current.competition_mode, providers=providers,
                            models=models_, roles={})
    except ValidationError as exc:
        bad(f"invalid model set: {exc.errors()[0]['msg']}")
    allowed = {k for k, m in cand.models.items() if cand._allowed(m)}
    if not allowed:
        bad("no usable models: connect at least one open-weight model")
    given = draft.roles or {}
    for role, ladder in given.items():
        if role not in ROLES:
            bad(f"unknown role {role}")
        for k in ladder:
            if k not in cand.models:
                bad(f"role {role} names unknown model {k}")
            if k not in allowed:
                bad(f"role {role} names closed model {k}")
    auto = auto_ladders(cand, probe_rows).roles
    roles = {r: (list(dict.fromkeys(given[r]))[:LADDER_LEN] if given.get(r) else auto[r])
             for r in ROLES}
    return cand.model_copy(update={"roles": roles})


@api_router.post("/model-set/auto-assign", response_model=AutoLadders)
def model_set_auto_assign(draft: S.ModelSetDraft, request: Request):
    state = request.app.state
    # a preview needs no keys: borrow a placeholder so only structural errors surface
    probe = draft.model_copy(update={"roles": None, "providers": [
        p.model_copy(update={"api_key": p.api_key or "x"}) for p in draft.providers]})
    cand = _candidate(probe, state.cfg.models, state.cfg.factory.data_dir,
                      _latest_probe_rows(state.db))
    return auto_ladders(cand, _latest_probe_rows(state.db))


@api_router.put("/model-set", response_model=S.ModelSetView)
def model_set_put(draft: S.ModelSetDraft, request: Request):
    state = request.app.state
    data_dir = state.cfg.factory.data_dir
    with _MODEL_SET_LOCK:
        cand = _candidate(draft, state.cfg.models, data_dir, _latest_probe_rows(state.db))
        staged, snapshot = None, snapshot_secrets(data_dir)
        try:
            staged = stage_overlay(data_dir, cand)
            for p in draft.providers:
                if p.api_key:
                    save_secret(data_dir, provider_env_name(p.name), p.api_key)
            commit_overlay(data_dir, staged)
        except OSError:
            if staged is not None:
                staged.unlink(missing_ok=True)
            try:
                restore_secrets(data_dir, snapshot)
            except OSError:
                pass
            raise HTTPException(500, "could not save the model set") from None
        state.cfg.models.replace_with(cand)
        state.model_source = "portal"
    state.bus.emit("system", EventType.DECISION, "api", "model set updated",
                   providers=len(cand.providers), models=len(cand.models),
                   **_by(request))
    return _model_set_view(request)


@api_router.get("/model-set/suggestion")
def model_set_suggestion(request: Request):
    """The ladders automatic selection would use now, a reason per role, and how they differ
    from the live ones. Works without a probe (then from the model names)."""
    return _suggestion_body(request)


@api_router.post("/model-set/apply-suggestion", response_model=S.ModelSetView)
def model_set_apply_suggestion(request: Request, body: S.ApplySuggestion | None = None):
    """Make the suggested ladders the live ones and save them in data/models.local.yaml.
    `selection: "auto"` also re-picks them at every run start and after every probe."""
    state = request.app.state
    data_dir = state.cfg.factory.data_dir
    with _MODEL_SET_LOCK:
        live = state.cfg.models
        selection = (body.selection if body and body.selection else live.selection)
        cand = live.model_copy(deep=True)
        apply_probe_contexts(cand, latest_probe_rows(state.db))
        auto = suggestion(cand, state.db, state.gateway)
        roles = {**cand.roles, **{r: v for r, v in auto.roles.items() if v}}
        try:
            cand = ModelsConfig(competition_mode=live.competition_mode,
                                **{**cand.model_dump(include={"providers", "models"}),
                                   "roles": roles, "selection": selection})
        except ValidationError as exc:
            raise HTTPException(422, f"invalid model set: {exc.errors()[0]['msg']}") from None
        try:
            commit_overlay(data_dir, stage_overlay(data_dir, cand))
        except OSError:
            raise HTTPException(500, "could not save the model set") from None
        live.replace_with(cand)
        state.model_source = "portal"
    state.bus.emit("system", EventType.DECISION, "api",
                   "suggested role ladders applied" + (" (automatic selection on)"
                                                       if selection == "auto" else ""),
                   roles=auto.roles, reasons=auto.reasons, selection=selection, **_by(request))
    return _model_set_view(request)


@api_router.delete("/model-set", response_model=S.ModelSetView)
def model_set_delete(request: Request):
    state = request.app.state
    with _MODEL_SET_LOCK:
        try:
            base = load_config(config_dir()).models
        except Exception:  # noqa: BLE001 - any unreadable config leaves everything untouched
            raise HTTPException(500, "could not read config/models.yaml; model set left unchanged") from None
        delete_overlay(state.cfg.factory.data_dir)
        state.cfg.models.replace_with(base)
        state.model_source = "config"
    state.bus.emit("system", EventType.DECISION, "api", "model set reverted to config",
                   **_by(request))
    return _model_set_view(request)


# ---- repo browser, comparisons and stage outputs (read-only) ----

def _git_http(e: gitread.GitReadError) -> HTTPException:
    return HTTPException(504 if isinstance(e, gitread.GitReadTimeout) else 500, str(e))


def _repo(request: Request, run_id: str) -> tuple[Path, dict]:
    run = _run_row(_db(request), run_id)
    repo = request.app.state.cfg.factory.runs_dir / run_id / "repo"
    if not (repo / ".git").exists():
        raise HTTPException(404, "the run has no repository yet")
    return repo, run


def _start_sha(db: DB, run_id: str) -> str | None:
    row = db.one("SELECT path FROM artifacts WHERE run_id=? AND name='start.json'", (run_id,))
    try:
        sha = json.loads(Path(row["path"]).read_text(encoding="utf-8")).get("sha") if row else None
    except (OSError, ValueError, AttributeError):
        return None
    return sha if isinstance(sha, str) else None


def _refs(request: Request, run_id: str) -> tuple[Path, list[gitread.Ref]]:
    repo, run = _repo(request, run_id)
    db = _db(request)
    tasks = db.query("SELECT id, title, status, merged_sha, head_sha, base_sha FROM tasks WHERE run_id=? ORDER BY id",
                     (run_id,))
    try:
        return repo, gitread.known_refs(repo, run["target_branch"], tasks, _start_sha(db, run_id))
    except gitread.GitReadError as e:
        raise _git_http(e) from e


def _pick(refs: list[gitread.Ref], name: str) -> str:
    sha = gitread.pick(refs, name)
    if sha is None:
        raise HTTPException(422, "unknown ref")
    return sha


@api_router.get("/runs/{run_id}/repo/refs", response_model=list[S.RepoRef])
def repo_refs(run_id: str, request: Request):
    _, refs = _refs(request, run_id)
    return [S.RepoRef(**vars(r)) for r in refs]


@api_router.get("/runs/{run_id}/repo/tree", response_model=S.RepoTree)
def repo_tree(run_id: str, request: Request, ref: str):
    repo, refs = _refs(request, run_id)
    sha = _pick(refs, ref)
    try:
        entries = gitread.listing(repo, sha)
    except gitread.GitReadError as e:
        raise _git_http(e) from e
    return S.RepoTree(ref=ref, sha=sha, truncated=len(entries) > gitread.TREE_MAX,
                      entries=[S.RepoTreeEntry(path=e.path, size=e.size) for e in entries[:gitread.TREE_MAX]])


@api_router.get("/runs/{run_id}/repo/file", response_model=S.RepoFile)
def repo_file(run_id: str, request: Request, ref: str, path: str):
    repo, refs = _refs(request, run_id)
    sha = _pick(refs, ref)
    try:
        entry = next((e for e in gitread.listing(repo, sha) if e.path == path), None)
        if entry is None:
            raise HTTPException(404, "no such file in this ref")
        data, truncated = gitread.read_blob(repo, entry.blob)
    except gitread.GitReadError as e:
        raise _git_http(e) from e
    if gitread.is_binary(data):
        return S.RepoFile(ref=ref, path=path, size=entry.size, binary=True)
    return S.RepoFile(ref=ref, path=path, size=entry.size, text=data.decode("utf-8", "replace"),
                      truncated=truncated or (entry.size or 0) > gitread.FILE_MAX)


@api_router.get("/runs/{run_id}/repo/compare", response_model=S.RepoCompare)
def repo_compare(run_id: str, request: Request, base: str, head: str, path: str | None = None):
    repo, refs = _refs(request, run_id)
    b, h = _pick(refs, base), _pick(refs, head)
    try:
        files, truncated = gitread.changes(repo, b, h)
        out = S.RepoCompare(base=base, head=head, truncated=truncated,
                            files=[S.ChangedFile(**vars(c)) for c in files])
        if path is not None:
            if not any(c.path == path for c in files):
                raise HTTPException(404, "that file is not changed between these refs")
            out.path = path
            out.diff, out.diff_truncated = gitread.file_diff(repo, b, h, path)
    except gitread.GitReadError as e:
        raise _git_http(e) from e
    return out


@api_router.get("/runs/{run_id}/stages", response_model=S.RunStages)
def run_stages(run_id: str, request: Request):
    db = _db(request)
    run = _run_row(db, run_id)
    written = []  # (ts, name, station, task_id); events of older runs carry no station
    for r in db.query("SELECT ts, task_id, payload_json FROM events WHERE run_id=? AND type=? ORDER BY id",
                      (run_id, EventType.ARTIFACT_WRITTEN.value)):
        p = _json(r["payload_json"], {})
        written.append((r["ts"], p.get("name"), p.get("station"), r["task_id"]))
    stations = []
    for r in db.query("SELECT * FROM stations WHERE run_id=? ORDER BY id", (run_id,)):
        lo, hi = r["started_at"], r["ended_at"]
        names = []
        for ts, n, st, tid in written:
            if not n:
                continue
            if st is not None:
                mine = st == r["name"] and tid == r["task_id"] and lo and lo <= ts and (hi is None or ts <= hi)
            else:
                mine = lo and ts >= lo and (hi is None or ts <= hi)
            if mine:
                names.append(n)
        stations.append(S.StageStation(name=r["name"], task_id=r["task_id"], status=r["status"],
                                       started_at=lo, ended_at=hi, artifacts=list(dict.fromkeys(names))))
    repo = request.app.state.cfg.factory.runs_dir / run_id / "repo"
    have_repo = (repo / ".git").exists()
    tasks = []
    for t in db.query("SELECT * FROM tasks WHERE run_id=? ORDER BY id", (run_id,)):
        item = S.StageTask(id=t["id"], title=t["title"], status=t["status"], branch=t["branch"])
        head = t["merged_sha"] or t["head_sha"]
        if have_repo and head:
            try:
                item.head_sha = gitread.resolve(repo, head)
                item.base_sha = gitread.task_base(repo, run["target_branch"], t)
                if item.base_sha and item.head_sha:
                    files, item.files_truncated = gitread.changes(repo, item.base_sha, item.head_sha)
                    item.files = [S.ChangedFile(**vars(c)) for c in files]
            except gitread.GitReadTimeout as e:
                raise _git_http(e) from e
            except gitread.GitReadError:
                pass  # the repo may have been removed or rewritten; list the task without files
        tasks.append(item)
    return S.RunStages(stations=stations, tasks=tasks)
