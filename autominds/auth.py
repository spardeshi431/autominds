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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

import httpx

from autominds.db import DB

log = logging.getLogger("autominds.auth")

SESSION_COOKIE = "autominds_session"
CHECK_EVERY_S = 600
PENDING_TTL_S = 600
SESSION_MAX_AGE_S = 2_592_000
RETRY_AFTER_S = 60
MAX_PENDING = 1000
DEFAULT_EXPIRES_IN_S = 604_800
DEFAULT_BASE_URL = "https://potato.coditas.org"
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"", "0", "false", "no", "off"}
MAX_EXPIRES_IN_S = 31_536_000
CALLBACK_PATH = "/auth/callback"
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class AuthConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class AuthConfig:
    enabled: bool
    client_id: str
    client_secret: str = field(repr=False)
    base_url: str
    redirect_uri: str
    allowed_emails: frozenset[str]

    @classmethod
    def from_env(cls, port: int, env: Mapping[str, str] | None = None) -> "AuthConfig":
        env = os.environ if env is None else env
        emails = frozenset(e.strip().lower() for e in env.get("POTATO_ALLOWED_EMAILS", "").split(",")
                           if e.strip())
        flag = env.get("POTATO_AUTH", "").strip().lower()
        if flag not in _TRUE and flag not in _FALSE:
            log.warning("POTATO_AUTH=%s is not recognised; login stays off (use true or false)",
                        env.get("POTATO_AUTH", "").strip())
        return cls(
            enabled=flag in _TRUE,
            client_id=env.get("POTATO_CLIENT_ID", ""),
            client_secret=env.get("POTATO_CLIENT_SECRET", ""),
            base_url=(env.get("POTATO_BASE_URL") or DEFAULT_BASE_URL).rstrip("/"),
            redirect_uri=env.get("POTATO_REDIRECT_URI") or f"http://localhost:{port}/auth/callback",
            allowed_emails=emails,
        )

    def check(self) -> None:
        if not self.enabled:
            return
        if not (self.client_id and self.client_secret):
            raise AuthConfigError(
                "POTATO_AUTH is on but POTATO_CLIENT_ID and POTATO_CLIENT_SECRET must both be set")
        try:
            u = urlsplit(self.redirect_uri)
            ok = (u.scheme in ("http", "https") and bool(u.hostname) and u.path == CALLBACK_PATH
                  and not u.query and not u.fragment)
        except ValueError:
            ok = False
        if not ok:
            raise AuthConfigError(
                f"POTATO_REDIRECT_URI must end with /auth/callback (got {self.redirect_uri})")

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
    # browsers strip tab, CR and LF from URLs, so "/\t/evil.com" would become "//evil.com"
    if (value and value.startswith("/") and not value.startswith("//") and "\\" not in value
            and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in value)):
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
        if r.status_code >= 500 or r.status_code in (408, 429):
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
            data = None
        if not isinstance(data, dict):
            raise PotatoUnreachable("Potato sent an unreadable answer", r.status_code)
        return data

    @staticmethod
    def _need(data: dict, key: str) -> dict:
        if not data.get(key):
            raise PotatoUnreachable(f"Potato answer lacks {key}")
        return data

    def exchange_code(self, code: str, verifier: str) -> dict:
        return self._need(self._send("POST", "/auth/token", json={
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": self.cfg.redirect_uri, "client_id": self.cfg.client_id,
            "client_secret": self.cfg.client_secret, "code_verifier": verifier}), "access_token")

    def refresh(self, refresh_token: str) -> dict:
        return self._need(self._send("POST", "/auth/token", json={
            "grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": self.cfg.client_id, "client_secret": self.cfg.client_secret}), "access_token")

    def userinfo(self, access_token: str) -> dict:
        data = self._need(self._send("GET", "/auth/userinfo",
                                     headers={"Authorization": f"Bearer {access_token}"}), "email")
        if not isinstance(data["email"], str):
            raise PotatoUnreachable("Potato answer has an invalid email")
        return data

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
            while len(self._items) > MAX_PENDING:
                del self._items[next(iter(self._items))]  # dicts keep insertion order: oldest first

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
        try:
            seconds = min(max(float(tokens.get("expires_in") or 0), 1.0), float(MAX_EXPIRES_IN_S))
            if seconds != seconds:  # NaN
                raise ValueError
            return self._iso(self._clock() + seconds)
        except (TypeError, ValueError, OverflowError):
            return self._iso(self._clock() + DEFAULT_EXPIRES_IN_S)

    @staticmethod
    def _text(profile: dict, key: str) -> str | None:
        v = profile.get(key)
        return v if isinstance(v, str) else None

    def create(self, tokens: dict, profile: dict) -> str:
        cookie = secrets.token_urlsafe(32)
        now = self._iso()
        self.db.insert("auth_sessions", id=_hash(cookie), sub=self._text(profile, "sub"),
                       email=profile.get("email"), name=self._text(profile, "name"),
                       picture=self._text(profile, "picture"), access_token=tokens["access_token"],
                       refresh_token=tokens.get("refresh_token"), expires_at=self._expires(tokens),
                       checked_at=now, created_at=now, last_seen=now)
        return cookie

    def _delete(self, sid: str) -> None:
        self.db.execute("DELETE FROM auth_sessions WHERE id=?", (sid,))

    def _due(self, row: dict) -> bool:
        checked = datetime.fromisoformat(row["checked_at"]).timestamp()
        return self._clock() - checked >= CHECK_EVERY_S

    def _store_profile(self, sid: str, profile: dict) -> None:
        cols = {k: v for k in ("sub", "email", "name", "picture")
                if (v := self._text(profile, k))}
        self.db.update("auth_sessions", {"id": sid}, checked_at=self._iso(), **cols)

    def _back_off(self, sid: str, email: str, why: str) -> dict | None:
        """Keep the session; try Potato again no sooner than RETRY_AFTER_S from now."""
        log.warning("Potato %s; keeping session for %s", why, email)
        self.db.update("auth_sessions", {"id": sid},
                       checked_at=self._iso(self._clock() - CHECK_EVERY_S + RETRY_AFTER_S))
        return self.db.one("SELECT * FROM auth_sessions WHERE id=?", (sid,))

    def _recheck(self, sid: str, row: dict) -> dict | None:
        """Ask Potato whether the session is still good. Returns the current row, or None when
        the session has ended. Runs under the per-session lock.
        401 from userinfo -> refresh; 403 or a refused refresh -> end; anything else keeps it."""
        email = row["email"]
        try:
            profile = self.client.userinfo(row["access_token"])
        except PotatoUnreachable:
            return self._back_off(sid, email, "unreachable")
        except PotatoRejected as e:
            if e.status == 403:
                self._delete(sid)
                return None
            if e.status != 401:
                return self._back_off(sid, email, f"answered {e.status}")
            try:
                tokens = self.client.refresh(row["refresh_token"] or "")
            except PotatoUnreachable:
                return self._back_off(sid, email, "unreachable")
            except PotatoRejected as e2:
                if e2.status in (400, 401, 403):
                    self._delete(sid)
                    return None
                return self._back_off(sid, email, f"answered {e2.status}")
            self.db.update("auth_sessions", {"id": sid}, access_token=tokens["access_token"],
                           refresh_token=tokens.get("refresh_token") or row["refresh_token"],
                           expires_at=self._expires(tokens))
            try:
                profile = self.client.userinfo(tokens["access_token"])
            except PotatoUnreachable:
                return self._back_off(sid, email, "unreachable")
            except PotatoRejected as e3:
                if e3.status in (401, 403):
                    self._delete(sid)
                    return None
                return self._back_off(sid, email, f"answered {e3.status}")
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
