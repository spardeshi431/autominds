"""Optional "Login with Coditas" through Potato (OAuth 2.0 + PKCE).

Everything here is inert until POTATO_AUTH is on. No network call happens at import or startup;
Potato is only contacted while a login or a session re-check is in progress.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlencode

import httpx

from autominds.db import DB

log = logging.getLogger("autominds.auth")

SESSION_COOKIE = "autominds_session"
CHECK_EVERY_S = 600
PENDING_TTL_S = 600
SESSION_MAX_AGE_S = 2_592_000
DEFAULT_BASE_URL = "https://potato.coditas.org"
_TRUE = {"1", "true", "yes", "on"}
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class AuthConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class AuthConfig:
    enabled: bool
    client_id: str
    client_secret: str
    base_url: str
    redirect_uri: str
    allowed_emails: frozenset[str]

    @classmethod
    def from_env(cls, port: int, env: Mapping[str, str] | None = None) -> "AuthConfig":
        env = os.environ if env is None else env
        emails = frozenset(e.strip().lower() for e in env.get("POTATO_ALLOWED_EMAILS", "").split(",")
                           if e.strip())
        return cls(
            enabled=env.get("POTATO_AUTH", "").strip().lower() in _TRUE,
            client_id=env.get("POTATO_CLIENT_ID", ""),
            client_secret=env.get("POTATO_CLIENT_SECRET", ""),
            base_url=(env.get("POTATO_BASE_URL") or DEFAULT_BASE_URL).rstrip("/"),
            redirect_uri=env.get("POTATO_REDIRECT_URI") or f"http://localhost:{port}/auth/callback",
            allowed_emails=emails,
        )

    def check(self) -> None:
        if self.enabled and not (self.client_id and self.client_secret):
            raise AuthConfigError(
                "POTATO_AUTH is on but POTATO_CLIENT_ID and POTATO_CLIENT_SECRET must both be set")

    @property
    def secure_cookie(self) -> bool:
        return self.redirect_uri.startswith("https://")

    def allows(self, email: str) -> bool:
        return not self.allowed_emails or (email or "").strip().lower() in self.allowed_emails


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def safe_next(value: str | None) -> str:
    """Only same-site paths survive; anything that could leave the site becomes "/"."""
    if value and value.startswith("/") and not value.startswith(("//", "/\\")):
        return value
    return "/"


def network_warning(host: str, auth_enabled: bool) -> str | None:
    if host not in _LOCAL_HOSTS and not auth_enabled:
        return "the portal and API are open to the network without login"
    return None


class PotatoError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class PotatoUnreachable(PotatoError):
    """Network error, timeout or 5xx."""


class PotatoRejected(PotatoError):
    """A 4xx answer. The message is Potato's error text, never a token."""


class PotatoClient:
    def __init__(self, cfg: AuthConfig, transport: httpx.BaseTransport | None = None) -> None:
        self.cfg = cfg
        self._http = httpx.Client(transport=transport, timeout=5.0)

    def authorize_url(self, state: str, challenge: str) -> str:
        q = urlencode({"response_type": "code", "client_id": self.cfg.client_id,
                       "redirect_uri": self.cfg.redirect_uri, "scope": "openid profile email",
                       "code_challenge": challenge, "code_challenge_method": "S256",
                       "state": state})
        return f"{self.cfg.base_url}/auth?{q}"

    def _send(self, method: str, path: str, **kw) -> dict:
        try:
            r = self._http.request(method, self.cfg.base_url + path, **kw)
        except httpx.HTTPError as e:
            raise PotatoUnreachable(f"Potato unreachable: {type(e).__name__}") from None
        if r.status_code >= 500:
            raise PotatoUnreachable(f"Potato answered {r.status_code}", r.status_code)
        if r.status_code >= 400:
            text = ""
            try:
                body = r.json()
                text = str(body.get("error_description") or body.get("error") or "")[:200]
            except Exception:
                pass
            raise PotatoRejected(text or f"Potato answered {r.status_code}", r.status_code)
        try:
            data = r.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def exchange_code(self, code: str, verifier: str) -> dict:
        return self._send("POST", "/auth/token", json={
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": self.cfg.redirect_uri, "client_id": self.cfg.client_id,
            "client_secret": self.cfg.client_secret, "code_verifier": verifier})

    def refresh(self, refresh_token: str) -> dict:
        return self._send("POST", "/auth/token", json={
            "grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": self.cfg.client_id, "client_secret": self.cfg.client_secret})

    def userinfo(self, access_token: str) -> dict:
        return self._send("GET", "/auth/userinfo",
                          headers={"Authorization": f"Bearer {access_token}"})

    def logout(self, access_token: str, refresh_token: str) -> None:
        self._send("POST", "/auth/logout", json={"refresh_token": refresh_token},
                   headers={"Authorization": f"Bearer {access_token}"})


@dataclass(frozen=True)
class User:
    email: str
    name: str | None
    picture: str | None
    sub: str | None


class PendingLogins:
    """State -> (verifier, next) for logins in flight. In memory, single use, short lived."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._items: dict[str, tuple[float, str, str]] = {}
        self._lock = threading.Lock()

    def put(self, state: str, verifier: str, next_path: str) -> None:
        now = self._clock()
        with self._lock:
            self._items = {k: v for k, v in self._items.items() if v[0] > now}
            self._items[state] = (now + PENDING_TTL_S, verifier, next_path)

    def pop(self, state: str) -> tuple[str, str] | None:
        with self._lock:
            item = self._items.pop(state, None)
        if item is None or item[0] <= self._clock():
            return None
        return item[1], item[2]


def _hash(cookie: str) -> str:
    return hashlib.sha256(cookie.encode()).hexdigest()


class SessionStore:
    def __init__(self, db: DB, client: PotatoClient, cfg: AuthConfig,
                 clock: Callable[[], float] = time.time) -> None:
        self.db, self.client, self.cfg, self._clock = db, client, cfg, clock
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _iso(self, ts: float | None = None) -> str:
        return datetime.fromtimestamp(self._clock() if ts is None else ts, timezone.utc).isoformat()

    def _lock_for(self, sid: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(sid, threading.Lock())

    def _expires(self, tokens: dict) -> str:
        return self._iso(self._clock() + float(tokens.get("expires_in") or 0))

    def create(self, tokens: dict, profile: dict) -> str:
        cookie = secrets.token_urlsafe(32)
        now = self._iso()
        self.db.insert("auth_sessions", id=_hash(cookie), sub=profile.get("sub"),
                       email=profile.get("email"), name=profile.get("name"),
                       picture=profile.get("picture"), access_token=tokens["access_token"],
                       refresh_token=tokens.get("refresh_token"), expires_at=self._expires(tokens),
                       checked_at=now, created_at=now, last_seen=now)
        return cookie

    def _delete(self, sid: str) -> None:
        self.db.execute("DELETE FROM auth_sessions WHERE id=?", (sid,))

    def _due(self, row: dict) -> bool:
        checked = datetime.fromisoformat(row["checked_at"]).timestamp()
        return self._clock() - checked >= CHECK_EVERY_S

    def _store_profile(self, sid: str, profile: dict) -> None:
        self.db.update("auth_sessions", {"id": sid}, sub=profile.get("sub"),
                       email=profile.get("email"), name=profile.get("name"),
                       picture=profile.get("picture"), checked_at=self._iso())

    def _recheck(self, sid: str, row: dict) -> dict | None:
        """Ask Potato whether the session is still good. Returns the current row, or None when
        the session has ended. Runs under the per-session lock."""
        try:
            profile = self.client.userinfo(row["access_token"])
        except PotatoUnreachable:
            log.warning("Potato unreachable; keeping session for %s", row["email"])
            return row
        except PotatoRejected:
            try:
                tokens = self.client.refresh(row["refresh_token"] or "")
            except PotatoUnreachable:
                log.warning("Potato unreachable; keeping session for %s", row["email"])
                return row
            except PotatoRejected:
                self._delete(sid)
                return None
            self.db.update("auth_sessions", {"id": sid}, access_token=tokens["access_token"],
                           refresh_token=tokens.get("refresh_token") or row["refresh_token"],
                           expires_at=self._expires(tokens))
            try:
                profile = self.client.userinfo(tokens["access_token"])
            except PotatoUnreachable:
                log.warning("Potato unreachable; keeping session for %s", row["email"])
                return self.db.one("SELECT * FROM auth_sessions WHERE id=?", (sid,))
            except PotatoRejected:
                self._delete(sid)
                return None
        self._store_profile(sid, profile)
        row = self.db.one("SELECT * FROM auth_sessions WHERE id=?", (sid,))
        if row and not self.cfg.allows(row["email"]):
            self._delete(sid)
            return None
        return row

    def user(self, cookie: str | None) -> User | None:
        if not cookie:
            return None
        sid = _hash(cookie)
        row = self.db.one("SELECT * FROM auth_sessions WHERE id=?", (sid,))
        if row is None:
            return None
        if not self.cfg.allows(row["email"]):
            self._delete(sid)
            return None
        if self._due(row):
            with self._lock_for(sid):
                # another request may have re-checked or refreshed while this one waited
                row = self.db.one("SELECT * FROM auth_sessions WHERE id=?", (sid,))
                if row is not None and self._due(row):
                    row = self._recheck(sid, row)
            if row is None:
                return None
        self.db.update("auth_sessions", {"id": sid}, last_seen=self._iso())
        return User(row["email"], row["name"], row["picture"], row["sub"])

    def end(self, cookie: str | None) -> None:
        if not cookie:
            return
        sid = _hash(cookie)
        row = self.db.one("SELECT * FROM auth_sessions WHERE id=?", (sid,))
        if row is not None:
            try:
                self.client.logout(row["access_token"], row["refresh_token"] or "")
            except PotatoError:
                log.warning("Potato logout failed for %s; session removed locally", row["email"])
        self._delete(sid)


@dataclass
class Auth:
    cfg: AuthConfig
    client: PotatoClient
    sessions: SessionStore
    pending: PendingLogins


def build_auth(cfg: AuthConfig, db: DB, transport: httpx.BaseTransport | None = None) -> Auth:
    client = PotatoClient(cfg, transport)
    return Auth(cfg, client, SessionStore(db, client, cfg), PendingLogins())
