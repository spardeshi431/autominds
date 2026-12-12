"""Heartbeat API (/api/heartbeat): settings, preview, manual sends and the log of posts."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from autominds.heartbeat import STAGES, HeartbeatService, endpoint, token_hint

heartbeat_router = APIRouter(prefix="/api/heartbeat")


class SettingsIn(BaseModel):
    enabled: bool | None = None
    server: str | None = None
    token: str | None = None  # empty or missing keeps the stored token
    run_id: str | None = None  # "" follows the newest live run
    interval_s: int | None = None


class SendIn(BaseModel):
    kind: Literal["pipeline", "heartbeat", "done", "ping"]
    run_id: str | None = None
    message: str | None = None


def _svc(request: Request) -> HeartbeatService:
    return request.app.state.heartbeat


def _view(svc: HeartbeatService) -> dict:
    s = svc.settings.load()
    run_id = svc.pick_run(s)
    return {
        "enabled": s["enabled"], "server": s["server"], "endpoint": endpoint(s["server"]),
        "token": token_hint(s["token"]), "run_id": s["run_id"], "interval_s": s["interval_s"],
        "following": run_id, "reporter_running": svc.running, "stages": STAGES,
        "state": svc.state(run_id) if run_id else None,
    }


@heartbeat_router.get("")
def get_heartbeat(request: Request) -> dict:
    return _view(_svc(request))


@heartbeat_router.put("/settings")
def put_settings(body: SettingsIn, request: Request) -> dict:
    svc = _svc(request)
    changes: dict = {}
    if body.enabled is not None:
        changes["enabled"] = body.enabled
    if body.server is not None:
        server = body.server.strip()
        if server and not endpoint(server):
            raise HTTPException(422, "server: use an address like 10.0.0.5 or http://10.0.0.5:8787")
        changes["server"] = server
    if body.token:
        changes["token"] = body.token.strip()
    if body.run_id is not None:
        run_id = body.run_id.strip()
        if run_id and not request.app.state.db.one("SELECT id FROM runs WHERE id=?", (run_id,)):
            raise HTTPException(422, f"run_id: unknown run {run_id}")
        changes["run_id"] = run_id
    if body.interval_s is not None:
        if not 10 <= body.interval_s <= 170:
            raise HTTPException(422, "interval_s: between 10 and 170 seconds (3 minutes = STALLED)")
        changes["interval_s"] = body.interval_s
    svc.settings.save(**changes)
    return _view(svc)


@heartbeat_router.get("/preview")
def get_preview(request: Request, run_id: str | None = None) -> dict:
    return {"preview": _svc(request).preview(run_id or None)}


@heartbeat_router.post("/send")
async def post_send(body: SendIn, request: Request) -> dict:
    svc = _svc(request)
    try:
        return await run_in_threadpool(svc.send_now, body.kind, body.run_id or None, body.message)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@heartbeat_router.get("/posts")
def get_posts(request: Request, limit: int = Query(100, ge=1, le=500),
              run_id: str | None = None) -> list[dict]:
    return _svc(request).posts(limit, run_id or None)
