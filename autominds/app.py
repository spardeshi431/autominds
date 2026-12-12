"""App assembly: gateway at /g, API at /api, portal static files at /."""
from __future__ import annotations

import fcntl
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from autominds.auth import SESSION_COOKIE, AuthConfig, build_auth
from autominds.config import AppConfig, load_config
from autominds.db import DB
from autominds.events import EventBus, EventType
from autominds.gateway.core import Gateway
from autominds.gateway.routes import router as gateway_router
from autominds.github.connection import DeviceFlows
from autominds.heartbeat import HeartbeatService
from autominds.hands import make_hands
from autominds.modelset import load_overlay, load_secrets
from autominds.orchestrator import Orchestrator

log = logging.getLogger("autominds")
STATIC = Path(__file__).resolve().parent / "static"
ACTOR = "watchdog"


def load_dotenv(path: Path = Path(".env")) -> None:
    """Read KEY=VALUE lines into os.environ without overriding variables already set."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip().removeprefix("export ").strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def acquire_instance_lock(data_dir: Path):
    """Exclusive, process-lifetime lock on data_dir/autominds.lock; its fd, or None if already held."""
    data_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(data_dir / "autominds.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd  # a raw fd: held until the process exits (os.close releases it)


def lock_held_message(data_dir: Path) -> str:
    return (f"another AutoMinds process is using {data_dir} \u2014 "
            "use the portal or POST /api/runs")


def config_dir() -> Path:
    return Path(os.environ.get("AUTOMINDS_CONFIG", "config"))


def _restart_count() -> int:
    try:
        return int(os.environ.get("AUTOMINDS_RESTART_COUNT", "0"))
    except ValueError:
        return 0


def recover_and_resume(orch: Orchestrator) -> list[str]:
    """Resume runs left `running` by a dead process; log honestly who restarted us."""
    count = _restart_count()
    resumed = []
    for run_id in orch.recover_stale():
        try:
            orch.resume(run_id)
        except Exception as exc:  # noqa: BLE001 - one bad run must not block the rest
            orch.bus.emit(run_id, EventType.ERROR, ACTOR, f"resume after restart failed: {exc}")
            continue
        resumed.append(run_id)
        if count > 0:
            orch.bus.emit(run_id, EventType.WATCHDOG_RESTART, ACTOR,
                          f"server restarted by watchdog (restart {count}); run resumed",
                          restart_count=count, manual=False)
        else:
            orch.bus.emit(run_id, EventType.WATCHDOG_RESTART, ACTOR,
                          "server restarted manually; run resumed", manual=True)
            orch.db.execute("UPDATE runs SET human_inputs=COALESCE(human_inputs, 0)+1 WHERE id=?",
                            (run_id,))
    return resumed


def apply_portal_models(cfg: AppConfig, bus: EventBus | None = None) -> bool:
    """Make the portal-connected model set (data/models.local.yaml) the live one.

    Returns True when the overlay was applied; a missing overlay returns False, and an unreadable one
    is reported (error event under run id `system` when a bus is given, plus a log line).
    """
    load_secrets(cfg.factory.data_dir)
    try:
        overlay = load_overlay(cfg.factory.data_dir, cfg.models)
    except ValueError as exc:
        msg = f"models.local.yaml ignored, using config/models.yaml: {exc}"
        log.warning(msg)
        if bus is not None:
            bus.emit("system", EventType.ERROR, ACTOR, msg)
        return False
    if overlay is None:
        return False
    cfg.models.replace_with(overlay)
    return True


def create_app(cfg: AppConfig | None = None, recover: bool = True, lock=None,
               use_portal_models: bool = True, auth_cfg: AuthConfig | None = None,
               potato_transport: httpx.BaseTransport | None = None,
               github_transport: httpx.BaseTransport | None = None) -> FastAPI:
    if cfg is None:
        load_dotenv()
        cfg = load_config(config_dir())
    if auth_cfg is None:
        auth_cfg = AuthConfig.from_env(cfg.factory.port)
    auth_cfg.check()
    # imported here: autominds.api.routes imports this module
    from autominds.api.auth_routes import (LoginRequired, login_required_handler, login_router,
                                           loopback_only, me_router, require_user)
    cfg.factory.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.factory.runs_dir.mkdir(parents=True, exist_ok=True)
    db = DB(cfg.factory.data_dir / "autominds.db")
    db.migrate()
    bus = EventBus(db, cfg.factory.runs_dir)
    portal = use_portal_models and apply_portal_models(cfg, bus)
    gateway = Gateway(cfg.models, db, bus)
    orch = Orchestrator(cfg, db, bus, gateway, make_hands(cfg.factory.hands, bus, cfg),
                        gateway_url=f"http://127.0.0.1:{cfg.factory.port}")

    heartbeat = HeartbeatService(db, cfg.factory.data_dir, cfg.models)

    if recover and lock is None:
        lock = acquire_instance_lock(cfg.factory.data_dir)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if recover and lock is not None:
            recover_and_resume(orch)
        elif recover:
            log.warning("another AutoMinds process holds the lock on %s; skipping run recovery",
                        cfg.factory.data_dir)
        if recover and lock is not None:  # only the process that owns the data dir reports
            heartbeat.start()
        try:
            yield
        finally:
            heartbeat.stop()

    app = FastAPI(title="AutoMinds", lifespan=lifespan)
    app.state.cfg, app.state.db, app.state.bus = cfg, db, bus
    app.state.gateway, app.state.orchestrator = gateway, orch
    app.state.lock = lock
    app.state.heartbeat = heartbeat
    app.state.model_source = "portal" if portal else "config"
    auth = build_auth(auth_cfg, db, potato_transport) if auth_cfg.enabled else None
    app.state.auth = auth
    app.state.github_transport = github_transport
    app.state.github_flows = DeviceFlows(os.environ.get("GITHUB_CLIENT_ID"), cfg.factory.data_dir,
                                         github_transport)
    app.include_router(me_router)
    if auth:
        app.add_exception_handler(LoginRequired, login_required_handler)
        app.include_router(login_router)
    app.include_router(gateway_router, dependencies=[Depends(loopback_only)] if auth else [])
    try:
        from autominds.api import api_router
    except ModuleNotFoundError as e:
        if e.name != "autominds.api":
            raise
    else:
        from autominds.api.github_routes import github_router
        from autominds.api.heartbeat_routes import heartbeat_router
        app.include_router(api_router, dependencies=[Depends(require_user)] if auth else [])
        app.include_router(github_router, dependencies=[Depends(require_user)] if auth else [])
        app.include_router(heartbeat_router, dependencies=[Depends(require_user)] if auth else [])

    index = STATIC / "index.html"
    if index.is_file():
        if (STATIC / "assets").is_dir():
            app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        async def spa(path: str, request: Request):
            if path.split("/", 1)[0] in ("api", "g"):
                return JSONResponse({"error": "not found"}, status_code=404)
            target = (STATIC / path).resolve()
            if path and target.is_file() and STATIC.resolve() in target.parents:
                return FileResponse(target)
            if auth:
                user = await run_in_threadpool(auth.sessions.user, request.cookies.get(SESSION_COOKIE))
                if user is None:
                    q = request.url.query
                    here = request.url.path + (f"?{q}" if q else "")
                    return RedirectResponse(f"/auth/login?next={quote(here, safe='')}", status_code=302)
            return FileResponse(index)
    else:
        @app.get("/", include_in_schema=False)
        async def root():
            return {"name": "AutoMinds", "portal": "not built"}
    return app
