"""Status reporter: posts run metrics to the organizers' endpoint every few minutes."""
from __future__ import annotations

import json
import threading
import time

import httpx
from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

from autominds.config import StatusCfg
from autominds.db import DB, now_iso
from autominds.events import EventBus, EventType
from autominds.metrics import compute_metrics

ACTOR = "status"
LIVE = ("running", "paused")
TIMEOUT_S = 10


class StatusReporter:
    def __init__(self, cfg: StatusCfg, db: DB, bus: EventBus, run_id: str,
                 http: httpx.Client | None = None, poll_s: float = 1.0):
        self.cfg, self.db, self.bus, self.run_id = cfg, db, bus, run_id
        self.http = http
        self.poll_s = poll_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._env = SandboxedEnvironment(undefined=StrictUndefined)

    def _render(self) -> tuple[dict, list[str]]:
        m = compute_metrics(self.db, self.run_id)
        payload, errors = {}, []
        for name, template in self.cfg.fields.items():
            try:
                payload[name] = self._env.from_string(template).render(m=m)
            except Exception as exc:  # noqa: BLE001 - a bad template blanks its field only
                payload[name] = ""
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
        return payload, errors

    def build_payload(self) -> dict:
        return self._render()[0]

    def post_once(self) -> int | None:
        status: int | None = None
        payload: dict = {}
        errors: list[str] = []
        try:
            payload, errors = self._render()
            client = self.http or httpx.Client()
            kw = {"data": payload} if self.cfg.body_format == "form" else {"json": payload}
            try:
                resp = client.request(self.cfg.method, self.cfg.url, headers=self.cfg.headers,
                                      timeout=TIMEOUT_S, **kw)
                status = resp.status_code
                if status >= 400:
                    errors.append(f"HTTP {status}")
            finally:
                if self.http is None:
                    client.close()
        except Exception as exc:  # noqa: BLE001 - reporting must never break a run
            errors.append(f"{type(exc).__name__}: {exc}")
        try:
            self.db.insert(
                "status_posts", run_id=self.run_id, ts=now_iso(), url=self.cfg.url,
                payload_json=json.dumps(payload), http_status=status,
                error="; ".join(errors) or None)
            self.bus.emit(self.run_id, EventType.STATUS_POST, ACTOR,
                          f"status posted: {status}", http_status=status)
        except Exception:  # noqa: BLE001 - a failing log must not break the run either
            pass
        return status

    def _run_status(self) -> str | None:
        row = self.db.one("SELECT status FROM runs WHERE id=?", (self.run_id,))
        return row["status"] if row else None

    def _loop(self) -> None:
        last = None
        while not self._stop.is_set() and self._run_status() in LIVE:
            if last is None or time.monotonic() - last >= self.cfg.interval_s:
                self.post_once()
                last = time.monotonic()
            self._stop.wait(self.poll_s)
        self.post_once()  # the final post, once the run has ended or the reporter is stopped

    def start(self) -> threading.Thread:
        if not self.cfg.enabled or not self.cfg.url:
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
