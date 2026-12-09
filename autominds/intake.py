"""Change-request intake: portal/API submission plus poll-URL and watch-file adapters."""
from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path
from typing import Literal, Protocol

import httpx

from autominds.db import DB, now_iso
from autominds.events import EventBus, EventType

POLL_TIMEOUT_S = 10
ERROR_EVERY_S = 60


def submit_change_request(db: DB, bus: EventBus, run_id: str, text: str,
                          source: Literal["portal", "api", "adapter"]) -> int:
    text = text.strip()
    if not text:
        raise ValueError("change request text is empty")
    cr_id = db.insert("change_requests", run_id=run_id, text=text, source=source,
                      status="pending", received_at=now_iso())
    db.execute("UPDATE runs SET external_inputs=COALESCE(external_inputs, 0)+1 WHERE id=?",
               (run_id,))
    bus.emit(run_id, EventType.CHANGE_REQUEST_RECEIVED, source,
             f"change request received via {source}: {text[:120]}",
             cr_id=cr_id, source=source, text=text)
    return cr_id


def pending_change_requests(db: DB, run_id: str) -> list[dict]:
    return db.query("SELECT * FROM change_requests WHERE run_id=? AND status='pending' "
                    "ORDER BY id", (run_id,))


class Adapter(Protocol):
    def poll(self) -> list[str]: ...


class PollUrlAdapter:
    def __init__(self, url: str, http: httpx.Client):
        self.url, self.http = url, http
        self._seen: set[str] = set()

    def poll(self) -> list[str]:
        resp = self.http.get(self.url, timeout=POLL_TIMEOUT_S)
        body = resp.text.strip() if resp.status_code == 200 else ""
        if not body:
            return []
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if digest in self._seen:
            return []
        self._seen.add(digest)
        return [body]


class WatchFileAdapter:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._mtime: int | None = None
        self._last: str | None = None

    def poll(self) -> list[str]:
        mtime = self.path.stat().st_mtime_ns
        if mtime == self._mtime:
            return []
        self._mtime = mtime
        text = self.path.read_text(encoding="utf-8").strip()
        if not text or text == self._last:
            return []
        self._last = text
        return [text]


class IntakeRunner(threading.Thread):
    """Polls the adapters every `interval_s` until `stop()`; adapter errors never end it."""

    def __init__(self, adapters: list[Adapter], db: DB, bus: EventBus, run_id: str,
                 interval_s: float = 30):
        super().__init__(name=f"autominds-intake-{run_id}", daemon=True)
        self.adapters, self.db, self.bus, self.run_id = adapters, db, bus, run_id
        self.interval_s = interval_s
        self._stop_event = threading.Event()
        self._last_error: dict[int, float] = {}

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        while not self._stop_event.is_set():
            self.poll_once()
            self._stop_event.wait(self.interval_s)

    def _stored(self) -> set[str]:
        return {r["text"].strip() for r in self.db.query(
            "SELECT text FROM change_requests WHERE run_id=?", (self.run_id,))}

    def poll_once(self) -> None:
        for n, adapter in enumerate(self.adapters):
            try:
                for text in adapter.poll():
                    if text.strip() in self._stored():  # re-read after a resume or restart
                        continue
                    submit_change_request(self.db, self.bus, self.run_id, text, "adapter")
            except Exception as exc:  # noqa: BLE001 - one bad adapter must not stop intake
                now = time.monotonic()
                if now - self._last_error.get(n, -ERROR_EVERY_S) >= ERROR_EVERY_S:
                    self._last_error[n] = now
                    self.bus.emit(self.run_id, EventType.ERROR, "intake",
                                  f"intake adapter {type(adapter).__name__} failed: {exc}",
                                  adapter=type(adapter).__name__, error=str(exc))


def build_adapters(specs: list[dict], http: httpx.Client | None = None) -> list[Adapter]:
    http = http or httpx.Client()
    out: list[Adapter] = []
    for spec in specs:
        if spec.get("type") == "poll_url":
            out.append(PollUrlAdapter(spec["url"], http))
        elif spec.get("type") == "watch_file":
            out.append(WatchFileAdapter(Path(spec["path"])))
        else:
            raise ValueError(f"unknown intake adapter {spec!r}")
    return out
