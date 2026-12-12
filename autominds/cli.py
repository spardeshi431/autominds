"""`autominds` command line: serve, start (watchdog), run, resume, models test, status test."""
from __future__ import annotations

import glob
import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import typer
import uvicorn
import yaml

from autominds.app import (
    acquire_instance_lock,
    apply_portal_models,
    config_dir,
    create_app,
    load_dotenv,
    lock_held_message,
)
from autominds.auth import AuthConfigError, network_warning
from autominds.awake import keep_awake
from autominds.config import AppConfig, load_config
from autominds.db import DB
from autominds.events import EventBus
from autominds.gateway.core import Gateway, GatewayError
from autominds.human import record_human_intervention
from autominds.runoptions import STOP_AFTER, RunOptions
from autominds.status_reporter import StatusReporter
from autominds.watchdog import Watchdog

app = typer.Typer(add_completion=False, no_args_is_help=True)
models_app = typer.Typer(no_args_is_help=True)
status_app = typer.Typer(no_args_is_help=True)
app.add_typer(models_app, name="models")
app.add_typer(status_app, name="status")

SHOWN = ("station.", "task.status", "gate.result", "review.verdict", "git.merge", "run.")
TERMINAL = ("done", "failed", "aborted")
EXIT_LOCKED, EXIT_PAUSED = 3, 4


def _load(port: int | None = None) -> AppConfig:
    load_dotenv()
    cfg = load_config(config_dir())
    if port is not None:
        cfg.factory.port = port
    return cfg


def _open_db(cfg: AppConfig) -> tuple[DB, EventBus]:
    cfg.factory.data_dir.mkdir(parents=True, exist_ok=True)
    db = DB(cfg.factory.data_dir / "autominds.db")
    db.migrate()
    return db, EventBus(db, cfg.factory.runs_dir)


def _lock_or_exit(cfg: AppConfig):
    lock = acquire_instance_lock(cfg.factory.data_dir)
    if lock is None:
        typer.echo(lock_held_message(cfg.factory.data_dir), err=True)
        raise typer.Exit(EXIT_LOCKED)
    return lock


def _build_app(cfg: AppConfig, **kw):
    try:
        return create_app(cfg, **kw)
    except AuthConfigError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(EXIT_LOCKED) from None  # 3: the watchdog does not restart a config error


AWAKE_NOTE = ("keeping this machine awake while AutoMinds runs (closing the lid will not suspend "
              "it); set AUTOMINDS_ALLOW_SLEEP=1 to allow sleep")


def _keep_awake() -> None:
    """Held until this process exits (see autominds.awake)."""
    if keep_awake("AutoMinds factory running") is not None:
        typer.echo(AWAKE_NOTE, err=True)


def _start_server(cfg: AppConfig, lock, use_portal_models: bool = True):
    _keep_awake()
    fastapi_app = _build_app(cfg, recover=False, lock=lock, use_portal_models=use_portal_models)
    server = uvicorn.Server(uvicorn.Config(fastapi_app, host="127.0.0.1", port=cfg.factory.port,
                                           log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            typer.echo("server did not start within 15s", err=True)
            raise typer.Exit(1)
        time.sleep(0.05)
    return fastapi_app, server


def _follow(fastapi_app, run_id: str) -> int:
    orch, db = fastapi_app.state.orchestrator, fastapi_app.state.db
    last = 0

    def drain() -> None:
        nonlocal last
        for ev in db.query("SELECT id, ts, type, summary FROM events WHERE run_id=? AND id>? "
                           "ORDER BY id", (run_id, last)):
            last = ev["id"]
            if ev["type"].startswith(SHOWN):
                ts = datetime.fromisoformat(ev["ts"]).astimezone().strftime("%H:%M:%S")
                typer.echo(f"{ts} {ev['type']} {ev['summary']}")

    try:
        while True:
            status = db.one("SELECT status FROM runs WHERE id=?", (run_id,))["status"]
            drain()
            if status == "paused":
                drain()
                typer.echo(f"run {run_id} paused \u2014 continue with: autominds resume {run_id}")
                return EXIT_PAUSED
            if status in TERMINAL:
                return 0 if status == "done" else 1
            time.sleep(0.5)
    except KeyboardInterrupt:
        orch.pause(run_id)
        orch.wait(run_id, 30)
        drain()
        return 130


@app.command()
def serve(port: int = typer.Option(None, "--port", help="Bind port (default from config)"),
          host: str = typer.Option("127.0.0.1", "--host", help="Bind address; 0.0.0.0 exposes the gateway to the LAN")):
    """Run the AutoMinds server (gateway, API, portal)."""
    cfg = _load(port)
    lock = _lock_or_exit(cfg)
    web = _build_app(cfg, lock=lock)
    warning = network_warning(host, web.state.auth is not None)
    if warning:
        typer.echo(f"warning: {warning}", err=True)
    uvicorn.run(web, host=host, port=cfg.factory.port)


@app.command()
def start(port: int = typer.Option(None, "--port"),
          host: str = typer.Option("127.0.0.1", "--host")):
    """Run the server under the watchdog, restarting it if it dies."""
    cmd = [sys.executable, "-m", "autominds.cli", "serve", "--host", host]
    if port is not None:
        cmd += ["--port", str(port)]
    _keep_awake()
    raise typer.Exit(Watchdog(cmd).run())


@app.command()
def run(
    repo: str = typer.Option(None, "--repo", help="Repository URL"),
    empty: bool = typer.Option(False, "--empty", help="Start from an empty repository"),
    problem: Path = typer.Option(..., "--problem", help="Problem statement file"),  # noqa: B008
    standards: list[Path] = typer.Option([], "--standards", help="Standards document (repeatable)"),  # noqa: B008
    branch: str = typer.Option("main", "--branch"),
    freeze: str = typer.Option(None, "--freeze", help="HH:MM"),
    checkpoint: str = typer.Option(None, "--checkpoint", help="HH:MM"),
    stop_after: str = typer.Option("full", "--stop-after",
                                   help="Run until: spec, plan, review (no merge), merge (no final "
                                        "QA or deploy) or full"),
    no_push: bool = typer.Option(False, "--no-push", help="Never push the target branch"),
    no_deploy: bool = typer.Option(False, "--no-deploy", help="Skip the deploy station"),
    no_qa: bool = typer.Option(False, "--no-qa", help="Skip final QA (and its coverage task)"),
    port: int = typer.Option(None, "--port"),
):
    """Create and run a run in-process, printing progress."""
    if bool(repo) == empty:
        typer.echo("give exactly one of --repo or --empty", err=True)
        raise typer.Exit(2)
    if stop_after not in STOP_AFTER:
        typer.echo(f"--stop-after must be one of {', '.join(STOP_AFTER)}", err=True)
        raise typer.Exit(2)
    options = RunOptions(stop_after=stop_after, push=False if no_push else None,
                         deploy=not no_deploy, final_qa=not no_qa)
    cfg = _load(port)
    lock = _lock_or_exit(cfg)
    fastapi_app, server = _start_server(cfg, lock)
    orch = fastapi_app.state.orchestrator
    try:
        run_id = orch.create_run(problem.read_text(encoding="utf-8"), None if empty else repo,
                                 branch, list(standards), freeze, checkpoint, options=options)
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    typer.echo(f"run {run_id}")
    orch.start(run_id)
    code = _follow(fastapi_app, run_id)
    server.should_exit = True
    raise typer.Exit(code)


@app.command()
def resume(run_id: str, port: int = typer.Option(None, "--port")):
    """Resume a failed or paused run and follow it."""
    cfg = _load(port)
    lock = _lock_or_exit(cfg)
    fastapi_app, server = _start_server(cfg, lock)
    orch, db = fastapi_app.state.orchestrator, fastapi_app.state.db
    row = db.one("SELECT status FROM runs WHERE id=?", (run_id,))
    if row is None:
        typer.echo(f"unknown run {run_id}", err=True)
        raise typer.Exit(2)
    orch.recover_stale()  # safe under the lock: a leftover `running` row has no live owner
    try:
        orch.resume(run_id)
    except Exception as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    record_human_intervention(db, fastapi_app.state.bus, run_id, "resume", "cli")
    code = _follow(fastapi_app, run_id)
    server.should_exit = True
    raise typer.Exit(code)


@app.command()
def bench(problems: str = typer.Option("bench/problems/*", "--problems", help="Glob of problem directories"),
          profile: str = typer.Option("default", "--profile", help="Label stored on each bench_results row"),
          models: Path = typer.Option(None, "--models", help="Alternate models.yaml for this bench session"),  # noqa: B008
          port: int = typer.Option(None, "--port")):
    """Run bench problems sequentially (copy, run, inject the change request, hidden tests)."""
    from autominds.bench import load_problem, run_problem
    from autominds.config import ModelsConfig

    dirs = sorted(p for p in map(Path, glob.glob(problems)) if (p / "problem.yaml").is_file())
    if not dirs:
        typer.echo(f"no problems match {problems!r}", err=True)
        raise typer.Exit(2)
    cfg = _load(port)
    if models is not None:
        cfg.models = ModelsConfig(**(yaml.safe_load(models.read_text()) or {}))
    # a rehearsal never posts to the organizers' status URL nor takes their change requests
    cfg.status.enabled = False
    cfg.factory.intake_adapters = []
    lock = _lock_or_exit(cfg)
    fastapi_app, server = _start_server(cfg, lock, use_portal_models=models is None)
    typer.echo(f"{'problem':<24} {'hidden':>8} {'tokens':>10} {'cost':>9} {'minutes':>8}")
    try:
        for d in dirs:
            r = run_problem(fastapi_app.state, load_problem(d), profile)
            typer.echo(f"{r.problem:<24} {f'{r.hidden_passed}/{r.hidden_total}':>8} {r.tokens:>10} "
                       f"{f'${r.cost_usd:.4f}':>9} {r.duration_s / 60:>8.1f}")
    finally:
        server.should_exit = True


@models_app.command("test")
def models_test(key: str):
    """One tiny chat through the gateway; prints latency and tokens."""
    cfg = _load()
    db, bus = _open_db(cfg)
    apply_portal_models(cfg, bus)
    gw = Gateway(cfg.models, db, bus)
    try:  # this model only, one attempt: a fallback's answer would hide a down model
        gw.chat("cli-test", "probe", None, {"model": key, "max_tokens": 8,
                                            "messages": [{"role": "user", "content": "Reply with: ok"}]},
                fallback=False, retry=False)
    except GatewayError as e:
        typer.echo(f"model={key} error: {e}", err=True)
        raise typer.Exit(1) from e
    row = db.one("SELECT model_key, latency_ms, prompt_tokens, completion_tokens FROM llm_calls "
                 "WHERE run_id='cli-test' AND status='ok' ORDER BY id DESC LIMIT 1")
    if row is None or row["model_key"] != key:
        typer.echo(f"model={key} error: fell back to {row and row['model_key']}", err=True)
        raise typer.Exit(1)
    typer.echo(f"model={key} latency_ms={row['latency_ms']} "
               f"tokens={row['prompt_tokens']}/{row['completion_tokens']}")


@app.command()
def probe(keys: str = typer.Option(None, "--keys", help="Comma-separated model keys (default: all allowed)")):
    """Run the four capability checks per model and write config/models.suggested.yaml."""
    from autominds.probe import run_probe
    from autominds.probe.runner import suggest_ladders

    cfg = _load()
    db, bus = _open_db(cfg)
    portal = apply_portal_models(cfg, bus)
    gw = Gateway(cfg.models, db, bus)
    results = run_probe(gw, cfg.models, [k.strip() for k in keys.split(",") if k.strip()] if keys else None,
                        config_dir=config_dir())
    for r in results:
        err = f"  ERROR {r['error']}" if r["error"] else ""
        typer.echo(f"{r['model_key']:<20} {r['check_name']:<13} score={r['score']:.2f} "
                   f"latency_ms={r['latency_ms']} tokens={r['tokens']}{err}")
    if results:
        typer.echo(f"wrote {config_dir() / 'models.suggested.yaml'} ({results[0]['run_id']})")
        if portal:
            typer.echo("portal model set active: apply with Auto-assign, then Save ladders, "
                       "on the Models page")
        for role, ladder in suggest_ladders(results, cfg.models).items():
            typer.echo(f"  {role}: {', '.join(ladder)}")


@status_app.command("test")
def status_test(run_id: str, kind: str = typer.Option("heartbeat", "--type",
                help="pipeline, heartbeat or done (done records our finish time!)"),
                message: str | None = typer.Option(None, help="the done message")):
    """Send one Factory Floor message for a run now and print it with the HTTP status."""
    cfg = _load()
    db, bus = _open_db(cfg)
    rep = StatusReporter(cfg.status, db, bus, run_id, models=lambda: cfg.models)
    if not cfg.status.url:
        typer.echo("status.url is not set in config/status.yaml", err=True)
        raise typer.Exit(2)
    typer.echo(json.dumps(rep.payload(kind, message=message), indent=2))
    code = rep.send_now(kind, message=message, manual=True)
    last = db.one("SELECT error FROM status_posts WHERE run_id=? ORDER BY id DESC LIMIT 1",
                  (run_id,))
    typer.echo(f"HTTP {code}" + (f"  {last['error']}" if last and last["error"] else ""))
    if code is None or code >= 400:
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
