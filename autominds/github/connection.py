"""Where the GitHub connection lives: token in data/secrets.env, metadata in data/github.json,
and the in-memory device-flow state (one pending flow per app)."""
from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import httpx

from autominds.github.client import GitHubClient, device_poll, device_start
from autominds.modelset import delete_secret, save_secret, snapshot_secrets

TOKEN_ENV = "AUTOMINDS_GITHUB_TOKEN"


@dataclass(frozen=True)
class Connection:
    login: str
    avatar_url: str | None
    source: Literal["oauth", "token"]
    scopes: str | None
    connected_at: str


def _meta_path(data_dir: Path) -> Path:
    return Path(data_dir) / "github.json"


def load_token(data_dir: Path) -> str | None:
    return snapshot_secrets(data_dir).get(TOKEN_ENV) or None


def load_connection(data_dir: Path) -> Connection | None:
    """The token alone decides "connected"; missing or unreadable metadata gets placeholders."""
    if not load_token(data_dir):
        return None
    try:
        meta = json.loads(_meta_path(data_dir).read_text())
        return Connection(login=meta["login"], avatar_url=meta.get("avatar_url"),
                          source=meta["source"], scopes=meta.get("scopes"),
                          connected_at=meta["connected_at"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return Connection(login="unknown", avatar_url=None, source="token", scopes=None,
                          connected_at="")


def save_connection(data_dir: Path, token: str, user: dict, source: str,
                    scopes: str | None) -> Connection:
    conn = Connection(login=user["login"], avatar_url=user.get("avatar_url"), source=source,  # type: ignore[arg-type]
                      scopes=scopes, connected_at=datetime.now(timezone.utc).isoformat())
    save_secret(data_dir, TOKEN_ENV, token)
    os.environ.pop(TOKEN_ENV, None)  # the file is the only home; git commands inherit os.environ
    path = _meta_path(data_dir)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(asdict(conn)))
    os.replace(tmp, path)
    return conn


def delete_connection(data_dir: Path) -> None:
    delete_secret(data_dir, TOKEN_ENV)
    _meta_path(data_dir).unlink(missing_ok=True)


class DeviceFlows:
    def __init__(self, client_id: str | None, data_dir: Path,
                 transport: httpx.BaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._client_id = client_id
        self._data_dir = Path(data_dir)
        self._transport = transport
        self._clock = clock
        self._lock = threading.Lock()
        self._flow: dict | None = None

    def start(self) -> dict:
        if not self._client_id:
            raise ValueError("GitHub sign-in needs GITHUB_CLIENT_ID to be set")
        started = device_start(self._client_id, self._transport)
        now = self._clock()
        with self._lock:
            self._flow = {"device_code": started["device_code"], "interval": started["interval"],
                          "expires_at": now + started["expires_in"], "next_poll": now + started["interval"]}
        return {k: started[k] for k in ("user_code", "verification_uri", "expires_in", "interval")}

    def poll(self) -> dict:
        with self._lock:
            flow = self._flow
            if flow is None:
                return {"status": "expired"}
            now = self._clock()
            if now >= flow["expires_at"]:
                self._flow = None
                return {"status": "expired"}
            if now < flow["next_poll"]:
                return {"status": "pending", "interval": flow["interval"]}
            flow["next_poll"] = now + flow["interval"]
            code, interval = flow["device_code"], flow["interval"]
        result = device_poll(self._client_id or "", code, self._transport)
        status = result["status"]
        with self._lock:
            if self._flow is not flow:  # replaced or cleared while we were calling GitHub
                return {"status": "pending", "interval": self._flow["interval"] if self._flow else interval}
            if status == "slow_down":
                flow["interval"] = result.get("interval") or interval + 5
                flow["next_poll"] = self._clock() + flow["interval"]
                return {"status": "slow_down", "interval": flow["interval"]}
            if status in ("expired", "denied"):
                self._flow = None
                return {"status": status}
            if status == "pending":
                return {"status": "pending", "interval": flow["interval"]}
            self._flow = None
        token = result["access_token"]
        user = GitHubClient(token, self._transport).user()
        conn = save_connection(self._data_dir, token, user, "oauth", result.get("scope") or None)
        return {"status": "connected", "login": conn.login, "avatar_url": conn.avatar_url}
