"""HTTP surface of the gateway: OpenAI-compatible routes tagged by run/agent/task."""
from __future__ import annotations

import itertools

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, StreamingResponse

from autominds.gateway.core import GatewayError

router = APIRouter()


def _task(task_id: str) -> int | None:
    return None if task_id == "-" else int(task_id)


def _error(e: GatewayError) -> JSONResponse:
    return JSONResponse(e.payload, status_code=e.status)


@router.post("/g/{run_id}/{agent}/{task_id}/v1/chat/completions")
async def chat_completions(run_id: str, agent: str, task_id: str, request: Request):
    gw = request.app.state.gateway
    body = await request.json()
    tid = _task(task_id)
    try:
        if body.get("stream"):
            it = gw.chat_stream(run_id, agent, tid, body)
            first = await run_in_threadpool(next, it, None)  # errors surface before first byte
            chunks = it if first is None else itertools.chain([first], it)
            return StreamingResponse(chunks, media_type="text/event-stream")
        return await run_in_threadpool(gw.chat, run_id, agent, tid, body)
    except GatewayError as e:
        return _error(e)


@router.get("/g/{run_id}/{agent}/{task_id}/v1/models")
async def list_models(run_id: str, agent: str, task_id: str, request: Request):
    keys = request.app.state.gateway.allowed_models()
    return {"object": "list", "data": [{"id": k, "object": "model"} for k in keys]}
