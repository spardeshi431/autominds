# Optional Potato Login Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add an env-switched "Login with Coditas" (Potato OAuth 2.0 + PKCE). When it is on, the portal and API require a signed-in Coditas user. When it is off, AutoMinds behaves exactly as today.

**Architecture:** AutoMinds runs the authorization-code + PKCE flow on the server. It exchanges the code with the client secret and keeps Potato's tokens in a SQLite `auth_sessions` table. The browser only gets a random HttpOnly session cookie. A router dependency guards `/api/*`, the portal catch-all redirects to login, and the gateway accepts only loopback callers while login is on. Human actions carry `by=<email>` in their event payloads.

**Tech Stack:** Python 3 / FastAPI / httpx (already a dependency) / SQLite. React + TS + react-query portal. pytest with `httpx.MockTransport`, and vitest.

**Spec:** `docs/superpowers/specs/2026-12-10-potato-auth-design.md`

## Global Constraints
- **Off is the default.** With `POTATO_AUTH` unset, or set to anything other than `1/true/yes/on` (any case), nothing is installed except `GET /api/auth/me`, which returns `{"enabled": false, "user": null}`. In that mode there are no router dependencies, no `/auth/*` routes and no payload changes, and every existing test passes unchanged.
- **Env names are exact:** `POTATO_AUTH`, `POTATO_CLIENT_ID`, `POTATO_CLIENT_SECRET`, `POTATO_BASE_URL` (default `https://potato.coditas.org`, trailing `/` stripped), `POTATO_REDIRECT_URI` (default `http://localhost:<factory.port>/auth/callback`) and `POTATO_ALLOWED_EMAILS` (comma-separated, case-insensitive; empty means any Coditas account).
- **Startup check.** When login is on and the client id or secret is missing, `create_app` raises `AuthConfigError` with the message `POTATO_AUTH is on but POTATO_CLIENT_ID and POTATO_CLIENT_SECRET must both be set`.
- **Potato endpoints:**
  - `GET {base}/auth`
  - `POST {base}/auth/token`, with a JSON body for `authorization_code` and `refresh_token`
  - `GET {base}/auth/userinfo` (Bearer)
  - `POST {base}/auth/logout` (Bearer, JSON `{refresh_token}`)
  - scope `openid profile email`, `code_challenge_method=S256`
  - Every call times out after 5 s.
- **Cookie:** `autominds_session` = `secrets.token_urlsafe(32)`, with `HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000`. It is `Secure` only when the redirect URI starts with `https://`. The table stores only `sha256(cookie)`.
- **Timers:** a session is re-checked with Potato at most every 600 s, and a pending login lives 600 s.
- **Outages never sign anyone out.** A network error, timeout or 5xx from Potato never ends an existing session. Only an explicit 401 followed by a failed refresh ends one.
- **No leaks.** Tokens, the client secret and cookie values never appear in a response body, event, log line or tracked file.
- **Unauthenticated API body:** status 401 with exactly `{"detail": "login required", "login": "/auth/login"}`.
- **Gateway while login is on:** `/g/*` accepts only `127.0.0.1`, `::1` and `::ffff:127.0.0.1`. Any other caller gets 403 `{"detail": "the model gateway only accepts local callers while login is on"}`.
- **Audit:** the payload key `by` is added only when a signed-in user exists. It is never `null`.
- **Tests stay offline.** `uv run pytest -q -W error` and `cd portal && npx vitest run && npx tsc --noEmit && npm run build` stay green.

## Review Focus
1. **Refresh rotation race.** Two requests on one session arrive together after the access token was revoked. Both must succeed after a single refresh: the old refresh token must not be replayed, and the session must not be ended. Pinned in Task 1, `test_concurrent_refresh_is_serialised`.
2. **A developer's own `.env` or shell sets `POTATO_AUTH=true`.** The test suite must not change behaviour. An autouse fixture clears every `POTATO_*` variable. Pinned in Task 1 (conftest).
3. **A second use of the same callback** (back button, double-click, stale tab) shows the 400 "Sign-in expired" page, never a 500. Pinned in Task 2, `test_callback_state_is_single_use`.
4. **Potato is unreachable when the server starts.** The server still starts, because startup makes no network calls, and login shows the 502 retry page. Pinned in Task 2, `test_startup_makes_no_potato_calls`.
5. **An email is removed from `POTATO_ALLOWED_EMAILS` after login** (env edited, server restarted). That user's next request is 401 and the session is deleted. Pinned in Task 1, `test_allow_list_applies_to_existing_sessions`.

---

### Task 1: Auth core (config, PKCE, Potato client, sessions)

**Files:**
- Create: `autominds/auth.py`
- Modify: `autominds/db.py`: add the `auth_sessions` table to the schema; add `("human_questions", "answered_by", "TEXT")` to `ADDED_COLUMNS`.
- Modify: `tests/conftest.py`: add an autouse fixture that `monkeypatch.delenv`s every `POTATO_*` variable.
- Test: `tests/test_auth_core.py`

**Interfaces (Produces):**
```python
class AuthConfigError(RuntimeError): ...
@dataclass(frozen=True)
class AuthConfig:
    enabled: bool; client_id: str; client_secret: str; base_url: str; redirect_uri: str
    allowed_emails: frozenset[str]
    @classmethod
    def from_env(cls, port: int, env: Mapping[str, str] | None = None) -> "AuthConfig"  # env defaults to os.environ
    def check(self) -> None            # raises AuthConfigError (message above) when enabled and id/secret missing
    @property
    def secure_cookie(self) -> bool    # redirect_uri starts with "https://"
    def allows(self, email: str) -> bool

def pkce_pair() -> tuple[str, str]                    # (verifier, challenge); verifier = token_urlsafe(32); challenge = base64url(sha256(verifier)) without "="
def safe_next(value: str | None) -> str               # "/" unless value starts with "/" and not "//" or "/\\"
def network_warning(host: str, auth_enabled: bool) -> str | None
    # "the portal and API are open to the network without login" when host not in {"127.0.0.1","localhost","::1"} and not auth_enabled

class PotatoError(Exception): ...                     # .status: int | None
class PotatoUnreachable(PotatoError): ...             # network error, timeout, 5xx
class PotatoRejected(PotatoError): ...                # 4xx; .message = Potato's error text, never a token
class PotatoClient:
    def __init__(self, cfg: AuthConfig, transport: httpx.BaseTransport | None = None) -> None
    def authorize_url(self, state: str, challenge: str) -> str
    def exchange_code(self, code: str, verifier: str) -> dict   # {"access_token","id_token","refresh_token","expires_in",...}
    def refresh(self, refresh_token: str) -> dict
    def userinfo(self, access_token: str) -> dict               # {"sub","name","email","picture","email_verified"}
    def logout(self, access_token: str, refresh_token: str) -> None

@dataclass(frozen=True)
class User: email: str; name: str | None; picture: str | None; sub: str | None

class PendingLogins:                                  # in-memory, thread-safe, TTL 600 s
    def __init__(self, clock: Callable[[], float] = time.time) -> None
    def put(self, state: str, verifier: str, next_path: str) -> None
    def pop(self, state: str) -> tuple[str, str] | None   # single use; None if unknown/expired

class SessionStore:
    def __init__(self, db: DB, client: PotatoClient, cfg: AuthConfig, clock: Callable[[], float] = time.time) -> None
    def create(self, tokens: dict, profile: dict) -> str   # returns the cookie value
    def user(self, cookie: str | None) -> User | None      # see re-check rules
    def end(self, cookie: str | None) -> None              # best-effort Potato logout, then delete

@dataclass
class Auth:
    cfg: AuthConfig; client: PotatoClient; sessions: SessionStore; pending: PendingLogins
def build_auth(cfg: AuthConfig, db: DB, transport: httpx.BaseTransport | None = None) -> Auth
SESSION_COOKIE = "autominds_session"; CHECK_EVERY_S = 600; PENDING_TTL_S = 600; SESSION_MAX_AGE_S = 2_592_000
```
Table: `auth_sessions(id TEXT PRIMARY KEY, sub TEXT, email TEXT, name TEXT, picture TEXT, access_token TEXT, refresh_token TEXT, expires_at TEXT, checked_at TEXT, created_at TEXT, last_seen TEXT)`.

**Re-check rules for `user()`:**
- Look up the session by `sha256(cookie)`. Missing → None.
- Email not allowed by `cfg.allows` → delete the session and return None.
- If at least 600 s have passed since `checked_at`, call `userinfo`:
  - ok → update the profile and `checked_at`;
  - `PotatoRejected` → `refresh`. On success, store the rotated tokens and refetch userinfo. On failure, delete the session and return None;
  - `PotatoUnreachable` → keep the session and log a warning that includes the email but no token.
- Refreshes are serialised per session id with a lock keyed by the session hash.
- Update `last_seen` and return the `User`.

- [ ] **Step 1: Write the failing tests** in `tests/test_auth_core.py`, faking Potato with `httpx.MockTransport`:
  - `test_from_env_off_by_default`: `AuthConfig.from_env(8100, {}).enabled is False`. Each of `"1","TRUE","yes","On"` enables it, and `"0","false",""` do not.
  - `test_defaults_and_overrides`: base `https://potato.coditas.org`, redirect `http://localhost:8100/auth/callback`; a trailing slash on the base is stripped; `POTATO_ALLOWED_EMAILS=" A@coditas.com ,b@coditas.com"` gives `frozenset({"a@coditas.com","b@coditas.com"})`.
  - `test_check_requires_credentials`: enabled with no secret raises `AuthConfigError` with the exact message; disabled never raises.
  - `test_pkce_pair`: `challenge == base64.urlsafe_b64encode(sha256(verifier).digest()).rstrip(b"=").decode()`, and `43 <= len(verifier) <= 128`.
  - `test_safe_next`: `/runs/x?a=1` is kept; `None`, `""`, `"//evil.com"`, `"https://evil.com"`, `"/\\evil.com"` and `"runs"` all give `"/"`.
  - `test_authorize_url`: the query holds `response_type=code`, `client_id`, `redirect_uri`, `scope=openid profile email`, `code_challenge`, `code_challenge_method=S256` and `state`, on path `{base}/auth`.
  - `test_exchange_code_sends_json_body`: the request is a POST to `/auth/token` with JSON containing `grant_type=authorization_code`, code, redirect_uri, client_id, client_secret and code_verifier.
  - `test_errors_are_classified`: 400 → `PotatoRejected`; 503 and `httpx.ConnectError` → `PotatoUnreachable`. `str(err)` never contains the client secret.
  - `test_pending_logins_single_use_and_ttl`: `pop` returns the stored tuple once, then None. After the clock advances 601 s, `pop` returns None.
  - `test_session_round_trip`: `create` returns a cookie; the row id is `sha256(cookie)` and no column equals the cookie; `user(cookie).email` matches.
  - `test_recheck_only_every_600s`: userinfo is called 0 times at +599 s and once at +600 s.
  - `test_revoked_token_refreshes_and_rotates`: userinfo returns 401 for the old token; refresh returns new tokens; the stored refresh token equals the new one and the user is returned.
  - `test_failed_refresh_ends_session`: refresh returns 400 → `user()` is None and the row is deleted.
  - `test_outage_keeps_session`: userinfo raises `ConnectError` → the user is still returned and the row is kept.
  - `test_allow_list_applies_to_existing_sessions` (Review Focus 5).
  - `test_concurrent_refresh_is_serialised` (Review Focus 1): two threads call `user()` past 600 s with userinfo 401 for the old token; refresh is called exactly once and both threads get the user.
  - `test_end_logs_out_and_deletes`: Potato logout gets the Bearer access token and JSON `{refresh_token}`; the row is gone; a Potato failure still deletes the row.
  - `test_network_warning`: `("0.0.0.0", False)` gives the message; `("127.0.0.1", False)` and `("0.0.0.0", True)` give None.
- [ ] **Step 2: Run** `uv run pytest tests/test_auth_core.py -q`. Expected: FAIL (`ModuleNotFoundError: autominds.auth`).
- [ ] **Step 3: Implement** `autominds/auth.py` and the `db.py` table and column with the signatures above. Use one `httpx.Client(transport=..., timeout=5.0)`. The `token` POSTs use `json=`. A non-2xx response is classified by status code.
- [ ] **Step 4: Run** `uv run pytest tests/test_auth_core.py -q && uv run pytest -q -W error -p no:cacheprovider`. Expected: all pass. Then remove `config/models.suggested.yaml` if it appeared.
- [ ] **Step 5: Commit** `feat(auth): Potato login core — config, PKCE, client and sessions`

### Task 2: Login routes and protection wiring

**Files:**
- Create: `autominds/api/auth_routes.py`. It holds `login_router` (`/auth/login`, `/auth/callback`, `/auth/logout`, `/auth/signed-out`), `me_router` (`GET /api/auth/me`), and the dependencies `require_user` and `loopback_only`.
- Modify: `autominds/app.py` `create_app` (wiring and the SPA redirect).
- Modify: `autominds/cli.py` `serve`: echo `network_warning(...)` to stderr when it is not None.
- Test: `tests/test_auth_routes.py`

**Interfaces:**
- Consumes everything Task 1 produces.
- Produces:
  - `create_app(cfg=None, recover=True, lock=None, use_portal_models=True, auth_cfg: AuthConfig | None = None, potato_transport: httpx.BaseTransport | None = None)`. `auth_cfg` defaults to `AuthConfig.from_env(cfg.factory.port)` and its `check()` runs before anything else. `app.state.auth: Auth | None` is None when login is off.
  - `require_user(request) -> User | None` sets `request.state.user` and raises the 401 described in Global Constraints.
  - `current_email(request) -> str | None` returns `getattr(request.state, "user", None)`'s email. Task 3 uses it.
- Wiring when on:
  - `include_router(login_router)` comes before the SPA catch-all;
  - `include_router(gateway_router, dependencies=[Depends(loopback_only)])`;
  - `include_router(api_router, dependencies=[Depends(require_user)])`;
  - the SPA catch-all serves real static files as today, but for the `index.html` fallback with no valid session it returns 302 to `/auth/login?next=<quoted path+query>`.
- When off, only `me_router` is added and everything else is identical to today.
- Pages are small HTML in brand colours (violet `#9900E6` heading, Inter/Urbanist fonts via the portal's existing font stack or a system fallback). Exact copy:
  - 400: "Sign-in expired — try again", linking to `/auth/login`.
  - 403: "This account isn't allowed to use this AutoMinds" plus the email.
  - 502: "Couldn't reach Potato to finish signing in" plus Potato's error text if any, and a "Try again" link.
  - `/auth/signed-out`: "You're signed out" plus a "Sign in" link.
- Callback order: pop the state; call `exchange_code`, then `userinfo`, then `allows`, then `create`; set the cookie and return 302 to the stored `next`.

- [ ] **Step 1: Write the failing tests** in `tests/test_auth_routes.py`. Use `TestClient(create_app(cfg, recover=False, auth_cfg=AuthConfig(enabled=True, ...), potato_transport=MockTransport(fake_potato)), client=("127.0.0.1", 5000))`, with `cfg` from the existing app test fixtures.
  - `test_off_by_default_me_and_no_auth_routes`: with `auth_cfg` disabled, `/api/auth/me` returns `{"enabled": False, "user": None}`, `/auth/login` returns 404, and `/api/runs` returns 200 with no cookie.
  - `test_on_without_credentials_refuses_to_start`: `pytest.raises(AuthConfigError)`.
  - `test_startup_makes_no_potato_calls` (Review Focus 4): with a transport that raises on any call, `create_app` succeeds; `/api/auth/me` returns `{"enabled": True, "user": None}`; `/auth/login` returns 302 to Potato; the callback with a valid state returns 502 containing "Couldn't reach Potato".
  - `test_login_redirect`: 302 to `{base}/auth?...` with all PKCE params; `next=//evil.com` is stored as `/`.
  - `test_callback_sets_cookie_and_redirects`: the response is 302 to `/runs/x`; the `set-cookie` header holds `autominds_session=`, `HttpOnly`, `SameSite=lax`, `Path=/` and `Max-Age=2592000`; no response body contains the access token, refresh token or client secret.
  - `test_callback_state_is_single_use` (Review Focus 3): a second call with the same state returns 400 containing "Sign-in expired".
  - `test_callback_disallowed_email`: 403 containing the email; no cookie is set.
  - `test_api_requires_login`: `/api/runs` with no cookie returns 401 with exactly the body from Global Constraints; with a cookie it returns 200; `/api/auth/me` with a cookie returns the user's `email`, `name` and `picture`.
  - `test_stream_works_with_cookie`: `/api/runs/<id>/stream` with a cookie returns 200 `text/event-stream`, and without one returns 401. Use the existing stream-test pattern so it does not hang.
  - `test_portal_redirects_to_login`: when the portal is built (skip if `autominds/static/index.html` is missing), `/runs/x?y=1` with no cookie returns 302 to `/auth/login?next=%2Fruns%2Fx%3Fy%3D1`, and `/assets/...` is served without a cookie.
  - `test_logout`: POST `/auth/logout` returns 204; the cookie is cleared (`Max-Age=0`); Potato logout was called; `/api/runs` with the old cookie returns 401.
  - `test_gateway_loopback_only_when_on`: a client at `("10.0.0.5", 1)` gets 403 with the exact detail on a `/g/...` path, while `("127.0.0.1", 1)` passes the guard (any non-403 status). With login off, `("10.0.0.5", 1)` is not 403.
- [ ] **Step 2: Run** `uv run pytest tests/test_auth_routes.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the routes, dependencies, `create_app` wiring, SPA redirect and CLI warning. For the 401 body, use an exception class plus a handler registered in `create_app`.
- [ ] **Step 4: Run** `uv run pytest tests/test_auth_routes.py -q && uv run pytest -q -W error -p no:cacheprovider`. Expected: all pass.
- [ ] **Step 5: Commit** `feat(auth): login routes, API and portal protection, loopback-only gateway`

### Task 3: Who did it, in the audit log

**Files:**
- Modify:
  - `autominds/orchestrator.py`: `create_run(..., created_by: str | None = None)` adds `by=created_by` to the `RUN_CREATED` emit only when it is set.
  - `autominds/human.py`:
    - `HumanBroker.answer(question_id, answer, by: str | None = None)` stores `answered_by`.
    - The `HUMAN_ANSWER` emit adds `by=row["answered_by"]` only when that is set.
    - `record_human_intervention(db, bus, run_id, action, via, by: str | None = None)`.
  - `autominds/intake.py`: `submit_change_request(..., source, by: str | None = None)`.
  - `autominds/api/routes.py`: pass `current_email(request)` from `create_run`, `answer`, `change_requests`, `control`, `PUT /model-set` and `DELETE /model-set`. The two model-set emits add `by` only when it is set.
- Test: `tests/test_auth_audit.py`

**Interfaces:**
- Consumes `current_email(request) -> str | None` from Task 2.
- Produces nothing new for later tasks.

- [ ] **Step 1: Write the failing tests:**
  - `test_by_recorded_when_signed_in`: with login on and a session for `a@coditas.com`, the `run.created`, `human.answer`, `change_request.received`, `decision` "human intervention: pause" and "model set updated" / "model set reverted to config" events each carry `payload["by"] == "a@coditas.com"`. Drive each through the API; for `human.answer`, drive a question the way the existing human-broker tests do.
  - `test_no_by_when_off`: with login off, none of those payloads has a `by` key, and `human_questions.answered_by` is NULL.
- [ ] **Step 2: Run** `uv run pytest tests/test_auth_audit.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the parameter threading listed under Files. Only add the key when a value exists.
- [ ] **Step 4: Run** `uv run pytest tests/test_auth_audit.py -q && uv run pytest -q -W error -p no:cacheprovider`. Expected: all pass.
- [ ] **Step 5: Commit** `feat(auth): record who did each human action when login is on`

### Task 4: Portal — sign-in redirect and the signed-in user

**Files:**
- Modify:
  - `portal/src/types.ts`: `AuthMe { enabled: boolean; user: { email: string; name: string | null; picture: string | null } | null }`.
  - `portal/src/api.ts`: `getMe(): Promise<AuthMe>` and `logout(): Promise<void>` (POST `/auth/logout`). `failure()` on a 401 whose JSON has `login` calls `window.location.assign(\`${login}?next=${encodeURIComponent(location.pathname + location.search)}\`)` and still returns the `ApiError`.
  - `portal/src/components/Nav.tsx`: a react-query `["auth-me"]` query. When `enabled && user`, show a `nav-user` block at the bottom of the sidebar containing:
    - the avatar `<img alt="">` from `picture`, falling back to initials;
    - the name (falling back to the email), with `title=email`;
    - a "Sign out" button that calls `logout()` then `window.location.assign("/auth/signed-out")`.
    
    Render nothing extra when disabled.
  - `portal/src/theme.css`: `.nav-user` styles, using brand tokens only.
- Test: `portal/src/components/Nav.test.tsx` and a new `portal/src/api.test.ts` (or extend an existing api test).

- [ ] **Step 1: Write the failing tests:**
  - Nav shows the name, an avatar and "Sign out" when `getMe` returns enabled + user.
  - Nav shows none of them when `enabled: false`.
  - Clicking Sign out calls `logout` then assigns `/auth/signed-out`.
  - A 401 `{"detail":"login required","login":"/auth/login"}` makes `http()` call `window.location.assign("/auth/login?next=%2Fruns%2Fr1%3Fx%3D1")` when the location is `/runs/r1?x=1`.
  - A 401 without `login` does not redirect.
- [ ] **Step 2: Run** `cd portal && npx vitest run src/components/Nav.test.tsx src/api.test.ts`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `cd portal && npx vitest run && npx tsc --noEmit && npm run build`. Expected: all pass.
- [ ] **Step 5: Commit** `feat(portal): sign-in redirect and signed-in user with sign out`

### Task 5: Docs

**Files:**
- Modify `README.md`: add a "Login with Coditas (optional)" section.
- Modify `docs/RUNBOOK.md`: event-day guidance.
- Modify `docs/product/src/parts/07-safety-time.html`: a short section.
- Modify `docs/product/src/parts/10-glossary-faq.html`: glossary entries for Potato, PKCE and Session cookie, plus one FAQ entry: "Do people have to log in?".
- Rebuild `docs/product/AutoMinds-Product-Guide.{html,pdf}` with `bash docs/product/src/build.sh`.

Content, every item verified against the code:
- Registering a **non-production** app at `https://potato.coditas.org/register-app`, which gives instant credentials and needs no approval.
- Registering the callback URL `http://localhost:8100/auth/callback`.
- The `.env` lines (all six variables with their defaults).
- What stays open: `/auth/*`, `/api/auth/me`, static files, and the gateway (loopback only).
- What happens on a Potato outage.
- The startup error.
- The `--host 0.0.0.0` warning.
- Event-day advice: keep it off for a localhost-only unattended run unless the portal is shared. If Potato misbehaves, set `POTATO_AUTH=false` and restart.

No new screenshots.

- [ ] **Step 1: Write the sections.** Verify every claim against `autominds/auth.py`, `autominds/api/auth_routes.py` and `autominds/app.py`.
- [ ] **Step 2: Run** `bash docs/product/src/build.sh`. Expected: success, with the page count printed. Then render the changed pages with `pdftoppm -png -r 50` into the scratchpad and look at them.
- [ ] **Step 3: Commit** `docs: optional Login with Coditas (README, runbook, product guide)`
