# Optional "Login with Coditas" (Potato) — design

## Intent
Let AutoMinds require a Coditas sign-in, through Potato (Coditas's OAuth 2.0 / OpenID Connect layer over Google Workspace), before anyone can use the portal or the API. It is switched by an environment variable: with `POTATO_AUTH` true the portal and API ask for login; otherwise AutoMinds behaves exactly as it does today.

## Goals
- One env switch (`POTATO_AUTH`), off by default; off = today's behaviour, byte for byte.
- When on: every portal page and `/api` call needs a signed-in Coditas user; the live event stream keeps working.
- Tokens and the client secret never reach the browser.
- Human actions record who did them in the audit log (when on).

## Non-goals
- Roles or per-page permissions (every signed-in, allowed user can do everything the portal does today).
- Protecting the model gateway with tokens (it stays as today; see "Always open").
- Using Potato's Employee Data / Zoho APIs.
- Machine tokens (`client_credentials`) for scripts — nothing in AutoMinds calls its own API over HTTP today (the CLI runs in-process).

## Anti-goals (a failure even if it "works")
- The unattended factory stops, pauses or loses a run because of login (Potato down, token expired, network blip).
- Turning auth on silently leaves anything protected-looking but open (e.g. enabled without credentials).
- An open redirect, token in a URL, or secret in a log, event, response or tracked file.

## Constraints (verified in the code / Potato docs)
- Potato flow: `GET {base}/auth` (response_type=code, client_id, redirect_uri, scope `openid profile email`, code_challenge, code_challenge_method `S256`, state) → callback `?code&state` → `POST {base}/auth/token` (JSON: grant_type `authorization_code`, code, redirect_uri, client_id, client_secret, code_verifier) → `{access_token, id_token, refresh_token, token_type, expires_in}`. PKCE is required. Access/ID tokens 7 days; refresh token opaque, 30 days of inactivity, **rotated on every use** (grant_type `refresh_token`, JSON). `GET {base}/auth/userinfo` (Bearer) → `{sub, name, email, picture, email_verified}`, 401 when invalid/expired/revoked. `POST {base}/auth/logout` (Bearer access token, JSON `{refresh_token}`). Only @coditas.com Google Workspace accounts can sign in.
- A **non-production** Potato app registration gives client id/secret instantly, has no origin checks, and works with `http://localhost` callbacks.
- The server binds `127.0.0.1` by default (`--host 0.0.0.0` exposes it). The portal is same-origin; it uses `fetch` and `EventSource` (which cannot send headers → a cookie is the only way to authenticate the stream).
- The coding agent (OpenCode) calls the model gateway at `http://127.0.0.1:<port>/g/...` with no user.
- `.env` is git-ignored and loaded at startup by `autominds.app.load_dotenv` (it never overrides variables already set).

## Approaches
- **A. Server-side session (chosen by the user).** AutoMinds runs the PKCE flow itself, keeps tokens in its SQLite database and gives the browser only a random HttpOnly session cookie. Works with the event stream, keeps secrets server-side, supports real sign-out and token refresh. Cost: one small table.
- B. Stateless signed cookie carrying the Potato token, verified against Potato's JWKS on each request. No table, but no server-side sign-out, and the rotating refresh token would have to live in the browser too.
- C. Browser holds the tokens and sends a header. Breaks `EventSource` and exposes tokens to page scripts. Rejected.

## Design (approach A)

### Configuration (`.env` or the environment)
| Variable | Default | Meaning |
|---|---|---|
| `POTATO_AUTH` | off | `1/true/yes/on` (any case) turns login on; anything else, or unset, keeps today's behaviour |
| `POTATO_CLIENT_ID` | — | required when on |
| `POTATO_CLIENT_SECRET` | — | required when on |
| `POTATO_BASE_URL` | `https://potato.coditas.org` | Potato origin (no trailing slash) |
| `POTATO_REDIRECT_URI` | `http://localhost:<factory.port>/auth/callback` | must equal a callback URL registered on the Potato app |
| `POTATO_ALLOWED_EMAILS` | empty = any Coditas account | optional comma-separated allow-list (case-insensitive) |

When on and the client id or secret is missing, `create_app` raises a clear error and the server does not start (never runs unprotected by accident).

### Routes (registered before the portal catch-all)
- `GET /auth/login?next=<path>` — makes a PKCE verifier (32 random bytes, base64url) and its S256 challenge plus a random `state`; keeps `{verifier, next}` in memory keyed by `state` for 10 minutes; 302 to Potato `/auth`. `next` is accepted only as a same-site path (starts with `/`, not `//`, no scheme); anything else becomes `/`.
- `GET /auth/callback?code&state` — unknown/expired `state` → 400 page "Sign-in expired — try again" (link to `/auth/login`); token exchange → userinfo → allow-list check (403 page "This account isn't allowed to use this AutoMinds" with the email); then create a session, set the cookie, 302 to `next`. Potato errors → 502 page with a retry link; Potato's error text is shown, never tokens.
- `POST /auth/logout` — best-effort revoke at Potato, delete the session, clear the cookie, 204.
- `GET /auth/signed-out` — small page "You're signed out" with a "Sign in" link (signing straight back in would be silent through Google SSO).
- `GET /api/auth/me` — always open: `{enabled: bool, user: {email, name, picture} | null}`.
- Pages are tiny server-rendered HTML in the portal's brand colours; no new frontend route needed.

### Sessions
- Table `auth_sessions(id TEXT PRIMARY KEY /* sha256 of cookie value */, sub, email, name, picture, access_token, refresh_token, expires_at, checked_at, created_at, last_seen)`, created with the other tables (`CREATE TABLE IF NOT EXISTS`).
- Cookie `autominds_session` = 32 random bytes (urlsafe); `HttpOnly`, `SameSite=Lax`, `Path=/`, `Secure` when the redirect URI is https; lifetime 30 days.
- Each authenticated request: look up the session by hash. At most every 10 minutes per session, re-check with `GET /auth/userinfo`:
  - 200 → update profile, `checked_at`.
  - 401 → refresh with the refresh token (store the rotated one); success → continue; failure → delete session → 401.
  - Network error / 5xx / timeout (5 s) → keep the session and log a warning (**a Potato outage never logs anyone out**).
- Concurrent refreshes for one session are serialised (a lock per session id), so the rotated refresh token is never replayed.

### What is protected when on
- `api_router` (every `/api/*` except `/api/auth/me`): no valid session → `401 {"detail": "login required", "login": "/auth/login"}`.
- The portal catch-all (`/{path}` serving `index.html`): no session → 302 `/auth/login?next=/<path>`. Built static files (`/assets/*`, favicon and other files in `static/`) stay open.
- **Always open:** `/auth/*`, `/api/auth/me`, static files, and the model gateway `/g/*` — but when login is on the gateway accepts only loopback callers (`127.0.0.1`, `::1`), so exposing the portal with `--host 0.0.0.0` does not expose the team's model keys.
- Off: none of the above is installed; routes, gateway and portal behave as today.

### Who did it (audit)
When on, these events gain payload `by=<email>`: run created, question answered (`human.answer`; the email is stored on the question row, new column `human_questions.answered_by`), change request received from the portal, pause/resume/abort ("human intervention"), and model-set changes (save, revert). Summaries and actors are unchanged (so agent lanes, timelines and tests stay stable); the existing audit-log payload view shows it.

### Portal
- `api.ts`: a 401 whose body has `login` → `window.location.assign("/auth/login?next=" + current path+query)`.
- Sidebar (`Nav`): when `/api/auth/me` says enabled and a user is present — avatar (picture, falls back to initials), name, email on hover, and "Sign out" (POST `/auth/logout`, then go to `/auth/signed-out`). Nothing changes when disabled.

### CLI and docs
- `autominds serve/start` with a non-loopback `--host` and login off logs a warning: "the portal and API are open to the network without login".
- README and RUNBOOK: how to register a non-production Potato app (developer portal `https://potato.coditas.org/register-app`), the callback URL to register, the `.env` lines, what stays open, and event-day advice (keep it off for a localhost-only unattended run unless the portal is shared; if Potato is down, set `POTATO_AUTH=false` and restart). The product guide gets a short text section (safety chapter + glossary) and is rebuilt.

### Tests (offline; Potato faked with `httpx.MockTransport` or a stub client)
- Off: the existing suite passes unchanged; `/api/auth/me` → `{enabled: false, user: null}`.
- On without id/secret → startup error.
- Login redirect carries client_id, redirect_uri, `response_type=code`, scope, `S256` challenge = sha256(verifier), state; unsafe `next` becomes `/`.
- Callback: good code → cookie + redirect; bad/expired state → 400; disallowed email → 403; token error → 502; no token or secret in any response body or log.
- API 401 without cookie, 200 with; `/api/auth/me` open; stream works with the cookie; portal page redirects to login.
- Re-check: userinfo 401 → refresh rotates tokens; refresh fails → 401 and session gone; Potato unreachable → still signed in.
- Logout revokes (best-effort), deletes the session, clears the cookie.
- Gateway: loopback allowed, other addresses 403 when on; unchanged when off.
- `by` present on the five human actions when on, absent when off.
- Portal: 401 → login redirect with `next`; Nav shows the user and Sign out only when enabled.

## Left to the builder
Module layout (suggested `autominds/auth.py` for config, PKCE, Potato client, sessions; `autominds/api/auth_routes.py` for routes), exact HTML of the three small pages, how the per-session refresh lock is held, and test fixtures.

## Calls made by Claude (user may correct)
- `POTATO_ALLOWED_EMAILS` optional allow-list (any Coditas account by default).
- Gateway restricted to loopback when login is on.
- Fail-open on Potato outages for existing sessions; fail-closed on an explicit 401 + failed refresh.
- Startup error (not a warning) when on without credentials.
- Audit attribution via payload `by`, not by changing actors or summaries.
- No machine tokens for scripts (YAGNI; nothing calls the API over HTTP today).
- Builder check done by self-review instead of a separate reviewer, for time (event is Saturday).
