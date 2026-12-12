"""Login routes and the dependencies that protect the API and gateway when login is on."""
from __future__ import annotations

import hmac
import secrets
from html import escape
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from autominds.auth import SESSION_COOKIE, SESSION_MAX_AGE_S, PotatoError, User, pkce_pair, safe_next

LOGIN_COOKIE = "autominds_login"
LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host", "x-forwarded-proto")
GATEWAY_REFUSAL = "the model gateway only accepts local callers while login is on"

login_router = APIRouter()
me_router = APIRouter()


class LoginRequired(Exception):
    pass


async def login_required_handler(_request: Request, _exc: LoginRequired) -> JSONResponse:
    return JSONResponse({"detail": "login required", "login": "/auth/login"}, status_code=401)


def require_user(request: Request) -> User | None:
    """Sync on purpose: the session check may call Potato, so FastAPI runs it in its threadpool."""
    auth = request.app.state.auth
    if auth is None:
        return None
    user = auth.sessions.user(request.cookies.get(SESSION_COOKIE))
    if user is None:
        raise LoginRequired()
    request.state.user = user
    return user


def current_email(request: Request) -> str | None:
    user = getattr(request.state, "user", None)
    return user.email if user else None


async def loopback_only(request: Request) -> None:
    host = request.client.host if request.client else ""
    # a same-machine proxy makes every caller look local; the coding agent never sends these
    if host not in LOOPBACK or any(h in request.headers for h in PROXY_HEADERS):
        raise HTTPException(403, GATEWAY_REFUSAL)


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AutoMinds</title>
<style>body{{font-family:Inter,Urbanist,system-ui,sans-serif;display:grid;place-items:center;
min-height:100vh;margin:0;background:#fafafa;color:#222}}main{{max-width:28rem;padding:2rem;text-align:center}}
h1{{color:#9900E6;font-size:1.5rem}}a{{color:#9900E6;font-weight:600}}</style></head>
<body><main><h1>{title}</h1>{body}</main></body></html>"""
    return HTMLResponse(html, status_code=status)


@me_router.get("/api/auth/me")
def me(request: Request):
    auth = request.app.state.auth
    if auth is None:
        return {"enabled": False, "user": None}
    user = auth.sessions.user(request.cookies.get(SESSION_COOKIE))
    if user is None:
        return {"enabled": True, "user": None}
    return {"enabled": True, "user": {"email": user.email, "name": user.name, "picture": user.picture}}


@login_router.get("/auth/login")
def login(request: Request, next: str | None = None):
    auth = request.app.state.auth
    target = safe_next(next)
    redirect = urlsplit(auth.cfg.redirect_uri)
    here = request.url
    if (here.scheme, here.netloc) != (redirect.scheme, redirect.netloc):
        # the login cookie must be set on the host the callback returns to
        hop = f"{redirect.scheme}://{redirect.netloc}/auth/login?{urlencode({'next': target})}"
        return RedirectResponse(hop, status_code=302)
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    auth.pending.put(state, verifier, target)
    resp = RedirectResponse(auth.client.authorize_url(state, challenge), status_code=302)
    # binds the login to this browser, so a callback URL handed to someone else is refused
    resp.set_cookie(LOGIN_COOKIE, state, max_age=600, path="/auth", httponly=True, samesite="lax",
                    secure=auth.cfg.secure_cookie)
    return resp


@login_router.get("/auth/callback")
def callback(request: Request, code: str | None = None, state: str | None = None,
             error: str | None = None):
    auth = request.app.state.auth
    resp = _finish_login(request, auth, code, state, error)
    resp.delete_cookie(LOGIN_COOKIE, path="/auth", httponly=True, samesite="lax",
                       secure=auth.cfg.secure_cookie)
    return resp


def _finish_login(request: Request, auth, code: str | None, state: str | None, error: str | None):
    bound = request.cookies.get(LOGIN_COOKIE)
    pending = None
    if state and bound and hmac.compare_digest(bound.encode(), state.encode()):
        pending = auth.pending.pop(state)
    if pending is None or (not code and not error):
        return _page("Sign-in expired \u2014 try again",
                     '<p><a href="/auth/login">Sign in again</a></p>', 400)
    verifier, next_path = pending
    try:
        if not code:
            raise PotatoError(str(error)[:200])
        tokens = auth.client.exchange_code(code, verifier)
        profile = auth.client.userinfo(tokens["access_token"])
        if not auth.cfg.allows(profile["email"]):
            try:  # don't leave Potato's fresh tokens alive for a refused account
                auth.client.logout(tokens["access_token"], tokens.get("refresh_token") or "")
            except PotatoError:
                pass
            return _page("This account isn't allowed to use this AutoMinds",
                         f'<p>{escape(profile["email"])}</p>', 403)
        cookie = auth.sessions.create(tokens, profile)
    except PotatoError as e:
        return _page("Couldn't reach Potato to finish signing in",
                     f'<p>{escape(e.message)}</p><p><a href="/auth/login">Try again</a></p>', 502)
    resp = RedirectResponse(next_path, status_code=302)
    resp.set_cookie(SESSION_COOKIE, cookie, max_age=SESSION_MAX_AGE_S, path="/", httponly=True,
                    samesite="lax", secure=auth.cfg.secure_cookie)
    return resp


@login_router.post("/auth/logout")
def logout(request: Request):
    auth = request.app.state.auth
    auth.sessions.end(request.cookies.get(SESSION_COOKIE))
    resp = Response(status_code=204)
    resp.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax",
                       secure=auth.cfg.secure_cookie)
    return resp


@login_router.get("/auth/signed-out")
def signed_out():
    return _page("You're signed out", '<p><a href="/auth/login">Sign in</a></p>')
