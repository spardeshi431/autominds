"""A local stand-in for the organizers' Factory Floor server, to rehearse the Heartbeat reporter.

It checks every message the way the reporting guide describes: Bearer token (401), JSON body
of at most 32 KB, `type` required, 1-20 unique stage names of up to 30 characters, a `stage`
that is one of the stages (any case), the four statuses, `now` up to 200 characters, at most
5 links, 30 messages a minute (429). Good messages get 202 with the team's current stage,
status and stages; bad ones get 400 with a `problems` list.

    uv run python scripts/mock_factory_floor.py --port 8787 --token ft_local_test

GET /tile shows the team's tile as the big screen would hold it; GET /log lists every message.
"""
from __future__ import annotations

import argparse
import json
import time
from collections import deque
from datetime import UTC, datetime

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

TYPES = {"pipeline", "heartbeat", "stage_change", "human_intervention", "artifact", "done"}
STATUSES = {"working", "blocked", "waiting_on_human", "done"}
MAX_BODY = 32 * 1024
STALLED_S = 180


def build_app(token: str) -> FastAPI:
    app = FastAPI(title="mock Factory Floor")
    tile: dict = {"stages": [], "stage": None, "status": None, "finished_at": None}
    log: list[dict] = []
    recent: deque[float] = deque()

    def problems_of(ev: dict) -> list[str]:
        problems = []
        kind = ev.get("type")
        if kind is None:
            problems.append("type is required")
        elif kind not in TYPES:
            problems.append(f"type {kind!r} is not one of {sorted(TYPES)}")
        stages = ev.get("stages", tile["stages"])
        if "stages" in ev:
            if not isinstance(stages, list) or not 1 <= len(stages) <= 20:
                problems.append("stages must be a list of 1 to 20 names")
            else:
                if any(not isinstance(s, str) or not s or len(s) > 30 for s in stages):
                    problems.append("each stage name is 1 to 30 characters")
                if len({str(s).lower() for s in stages}) != len(stages):
                    problems.append("stage names must not repeat")
        if "stage" in ev:
            names = {str(s).lower() for s in (stages or [])}
            if str(ev["stage"]).lower() not in names:
                problems.append(f"stage {ev['stage']!r} is not in your stages")
        if "status" in ev and ev["status"] not in STATUSES:
            problems.append(f"status {ev['status']!r} is not one of {sorted(STATUSES)}")
        if "now" in ev and (not isinstance(ev["now"], str) or len(ev["now"]) > 200):
            problems.append("now is one line of at most 200 characters")
        if "links" in ev and (not isinstance(ev["links"], dict) or len(ev["links"]) > 5):
            problems.append("links is an object of at most 5 URLs")
        for field in ("progress", "tests"):
            if field in ev and not isinstance(ev[field], dict):
                problems.append(f"{field} must be an object")
        usage = ev.get("usage")
        if usage is not None and (not isinstance(usage, dict)
                                  or not isinstance(usage.get("by_model", []), list)):
            problems.append("usage.by_model must be a list")
        return problems

    @app.post("/v1/events")
    async def events(request: Request):
        auth = request.headers.get("authorization", "")
        if auth != f"Bearer {token}":
            return JSONResponse({"error": "token missing or wrong"}, status_code=401)
        now = time.monotonic()
        while recent and now - recent[0] >= 60:
            recent.popleft()
        if len(recent) >= 30:
            return JSONResponse({"error": "too many messages: 30 a minute"}, status_code=429)
        recent.append(now)
        raw = await request.body()
        entry = {"received_at": datetime.now(UTC).isoformat(timespec="seconds"),
                 "content_type": request.headers.get("content-type")}
        problems = []
        if len(raw) > MAX_BODY:
            problems.append(f"body is {len(raw)} bytes; the limit is {MAX_BODY}")
        if "application/json" not in (request.headers.get("content-type") or ""):
            problems.append("send Content-Type: application/json")
        try:
            ev = json.loads(raw)
        except ValueError:
            ev = None
        if not isinstance(ev, dict):
            ev = {}
            problems.append("body is not a JSON object")
        problems += problems_of(ev)
        entry["event"] = ev
        if problems:
            entry["answer"] = 400
            log.append(entry)
            return JSONResponse({"problems": problems}, status_code=400)
        if "stages" in ev:
            tile["stages"] = ev["stages"]
        for key in ("stage", "status", "now", "progress", "tests", "agents_active",
                    "human_interventions", "links", "usage"):
            if key in ev:
                tile[key] = ev[key]
        if ev.get("type") == "done":
            tile["status"] = "done"
            tile["finished_at"] = tile["finished_at"] or entry["received_at"]
        elif ev.get("status") == "working" and tile["finished_at"]:
            tile["finished_at"] = None  # working after done clears the finish time
        tile["last_seen"] = time.time()
        entry["answer"] = 202
        log.append(entry)
        return JSONResponse({"stage": tile["stage"], "status": tile["status"],
                             "stages": tile["stages"]}, status_code=202)

    @app.get("/tile")
    def get_tile():
        out = dict(tile)
        seen = out.pop("last_seen", None)
        out["stalled"] = seen is not None and out.get("status") != "done" and \
            time.time() - seen > STALLED_S
        out["seconds_since_last_message"] = None if seen is None else round(time.time() - seen)
        if out.get("stage") and out.get("stages"):
            names = [s.lower() for s in out["stages"]]
            if str(out["stage"]).lower() in names:
                out["position"] = f"{out['stage']} {names.index(str(out['stage']).lower()) + 1}/{len(names)}"
        return out

    @app.get("/log")
    def get_log():
        return log

    return app


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--token", default="ft_local_test")
    args = ap.parse_args()
    uvicorn.run(build_app(args.token), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
