# AutoMinds

AutoMinds is an autonomous software factory built for the Coditas AIfwd Buildathon (Saturday 2026-12-12).
Give it a problem statement and a repository; it scouts the code, writes a spec, plans tasks, has a coding agent implement each one, and gates, reviews, merges and pushes only green work.
It uses open-weight models through its own gateway, which records every token and cost, and it reports status and applies change requests without human steering.

## Prerequisites

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Node 24 and npm (builds the portal; also runs the OpenCode coding agent via `npx`)
- git
- Java 21 only if a target repo is Java
- Docker is optional (used by the Deployer only if the target has a compose file or Dockerfile)

## Setup

```bash
uv sync
cd portal && npm ci && npm run build && cd ..   # required: the build output autominds/static/ is git-ignored
cp .env.example .env                            # then fill in the keys
```

The portal uses Coditas's Sunset UI (`@coditas-ai/sunset-ui`) from a private registry, so `npm ci` needs your personal token first: sign in at https://npm.therixai.com with your Coditas account, copy the token from its Setup guide, and run `npm config set //npm.therixai.com/:_authToken "<token>"` (it goes in `~/.npmrc`, never in the repo). Tokens last 30 days; an `E401` from `npm ci` means sign in again.

Run all commands from the repo root: `.env` is read from the current directory.

Without the portal build, `/` returns `{"name": "AutoMinds", "portal": "not built"}`.

The first coding-agent run downloads OpenCode (`npx -y opencode-ai@1.19.6`); the npm cache is shared at `data/npm-cache`.
The fallback agent is mini-swe-agent: set `hands: miniswe` in `config/factory.yaml` (default `hands: opencode`).

### Git push credentials

Never put a token in the repo URL: the URL is stored in the database and shown in the portal. Use one of:

1. An SSH remote (`git@github.com:org/repo.git`) with a key loaded in the ssh agent.
2. An HTTPS remote plus a credential helper that reads `GIT_PUSH_TOKEN` from the environment:

```bash
# Only needed for a manual `git push --dry-run` in your shell; the factory loads .env itself.
set -a; . ./.env; set +a
git config --global credential.helper '!f() { echo username=x-access-token; echo "password=$GIT_PUSH_TOKEN"; }; f'
```

The factory itself does not read `GIT_PUSH_TOKEN`; only the helper does. Check with `git push --dry-run` in a clone of the target.

## Run it

```bash
uv run autominds start        # watchdog + server + portal at http://localhost:8100 (run it inside tmux or screen)
```

Create the run in the portal (New Run: repo URL, problem statement, standards docs). Or headless:

```bash
uv run autominds run --repo URL --problem problem.md [--standards std.md]... [--branch main] [--freeze HH:MM] [--checkpoint HH:MM] \
                     [--stop-after spec|plan|review|merge|full] [--no-push] [--no-qa] [--no-deploy]
uv run autominds run --empty --problem problem.md        # greenfield
```

`run` exits 0 when the run is done (including a run that stopped early as its options said), 1 on any other end state, 2 on bad arguments (including an unknown `--stop-after` value), 3 when another AutoMinds process holds the lock, 4 when the run is paused, 130 when interrupted with Ctrl-C (the run is paused). `resume` exits 2 for an unknown run id.

### Run options

By default a run goes all the way: each task is merged into the target branch and pushed, then final QA, deploy and the report run. A run can stop earlier or skip side effects: portal **New Run → Pipeline**, or the CLI flags above. The options are fixed for the life of the run.

| portal "Run until" | CLI | stations that run | target branch |
|---|---|---|---|
| Spec only | `--stop-after spec` | scout, standards, analyst, report | untouched, nothing pushed |
| Plan | `--stop-after plan` | + planner | untouched, nothing pushed |
| Review — no merge | `--stop-after review` | + developer, gate and reviewer per task, on stacked branches (`autominds/task-N` starts from task N-1's reviewed tip) | untouched, nothing pushed; tasks end `reviewed` |
| Merge — no QA or deploy | `--stop-after merge` | + merge after each task | merged; pushed unless push is off |
| Everything (default) | `--stop-after full` | all stations | merged; pushed unless push is off |

- `--no-push` (portal: untick **Push to remote**) never pushes the target: no merge, checkpoint or final push. Left unset, `push` in `config/factory.yaml` applies. Spec, plan and review runs never push the target anyway (a review run pushes only its task branches, and only with Review on GitHub ticked).
- `--no-qa` and `--no-deploy` (portal: **Final QA**, **Deploy**) skip those stations; `--no-qa` also skips the coverage task.
- Stations left out are recorded as `skipped` (a `stations` row with detail `run option` and a `decision` event `skipped <station> (run option)`). The Floor strip, the Observability timeline and the Changes page show them as skipped, and `REPORT.md` lists the options and the skipped stations. The report always runs; a finished early-stop run is `done` at 100%.
- API: `POST /api/runs` takes the form fields `stop_after` (`spec`, `plan`, `review`, `merge`, `full`), `push`, `final_qa` and `deploy`; `GET /api/runs/{id}` returns them as `options` (stored in `runs.options_json`).
- A run that never pushes cannot make the 13:30 checkpoint or the 15:30 submission: on the event day, keep the defaults.

Other commands:

| command | purpose |
|---|---|
| `autominds serve [--port] [--host]` | server only, no watchdog. Default host 127.0.0.1; `--host 0.0.0.0` shares the portal on the LAN but exposes the gateway, which spends the provider keys, without authentication |
| `autominds start [--port] [--host]` | `serve` under the watchdog, which restarts it if it dies and resumes in-progress runs. Exit 3 (lock held or startup failure) is terminal: the watchdog stops instead of retrying. Run it inside tmux or screen |
| `autominds resume RUN_ID` | resume a failed or paused run and follow it |
| `autominds models test KEY` | one tiny chat to exactly that model (one attempt, no fallback); prints latency and tokens, exits 1 on any failure |
| `autominds status test RUN_ID` | post the status payload once, print it with the HTTP status |
| `autominds probe [--keys a,b]` | capability checks per model; writes `config/models.suggested.yaml` |
| `autominds bench [--problems GLOB] [--profile NAME] [--models PATH]` | run the bench problems (see `bench/README.md`); forces status posts and intake adapters off |

**One process per data dir.** AutoMinds takes a lock (`data/autominds.lock`). While a server is up, `serve`, `run`, `resume` and `bench` exit 3; use the portal or `POST /api/runs` instead.

## GitHub connection (optional)

Connect a GitHub account from **New Run** (source **GitHub**, then **Connect with GitHub**) to pick a repo and branch, fork the organizers' repo with **Fork to my account**, and clone and push as that account. Two ways to connect:

- **Sign in with GitHub** (OAuth device flow). Register an OAuth App once: GitHub -> Settings -> Developer settings -> OAuth Apps -> New OAuth App. Any homepage and callback URL work (for example `http://localhost:8100`). Tick **Enable Device Flow**. Copy the Client ID into `.env` and restart:

  ```bash
  GITHUB_CLIENT_ID=...
  ```

  No trailing `# comment` on that line. The scope asked for is `repo`, which can write to every repo of the account.
- **Paste a token** (**Use a token instead**; the only option while `GITHUB_CLIENT_ID` is unset). Recommended: a **fine-grained token limited to the fork only**, with Contents read/write, Pull requests read/write and Metadata read. Classic: `repo` (every repo of the account).

**Where the token lives.** Only in `data/secrets.env` as `AUTOMINDS_GITHUB_TOKEN`, with the non-secret part (login, avatar, source, scopes, time) in `data/github.json`. A `GITHUB_TOKEN` in your shell is never used. The portal never shows it back, and it never appears in a repo URL, `.git/config`, a log, an event, an artifact or the coding agent's environment. Git gets it through an `Authorization` header set in environment variables, only for `clone`, `fetch`, `push` and `ls-remote` against `github.com`, with git tracing forced off and `core.hooksPath=/dev/null`. Before an authenticated push the factory checks for local git settings that could redirect or capture the connection (proxy, URL rewrites, includes, worktree config, credential helpers, ask-pass), and any push URL other than the run's repository; your own global or system git config (a company proxy or CA) is fine, and so is a hooks path in the repo's config (husky sets one on every `npm install`), because no hook runs with the credential. If it finds one, or the check cannot run, the push goes without credentials and the run logs `local git config overrides network settings; pushing without GitHub credentials` or `push URL is not the run's repository; pushing without GitHub credentials`. Without a GitHub connection none of this runs.

**Use the narrowest token.** The coding agent runs as the same user as the factory, so it (and the repo's own commands) could read local files, `data/secrets.env` included. The gate fails a change that contains any GitHub token format (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`) or the stored token itself, naming only "GitHub token". Still, use a fine-grained token limited to the fork, with Contents and Pull requests read/write and Metadata read. **Disconnect** on New Run deletes the token. To revoke it on GitHub: Settings -> Applications -> Authorized OAuth Apps, or delete the personal access token.

**Review on GitHub** (a per-run tick box, on by default when available): each task that passes the gate is pushed to `autominds/<run_id>/task-<N>` (`-a<k>` from attempt 2) and gets one pull request, `AutoMinds: task <N> — <title>`. The reviewer's comments, the developer's replies and the resolved threads are mirrored there, posted as the connected account. The factory still merges locally and pushes the target, so GitHub shows the PR as merged; in review mode (**Run until: Review**) the target is untouched and the PRs are stacked. It needs a repo picked from GitHub and push not switched off; the server answers 422 otherwise (`Connect GitHub first to review on pull requests`, `Review on GitHub needs a repo picked from GitHub`, `Review on GitHub needs push on`, `Review on GitHub needs the run to reach review`).

**Review conversation.** Every run keeps review threads (open, resolved, won't fix) with the developer's replies, shown on the Changes page, with a `PR #<n>` link and **View on GitHub** when there is a pull request. `factory.review_threads: false` in `config/factory.yaml` turns this off and restores the previous behaviour exactly (default `true`).

**If GitHub misbehaves.** Runs carry on locally: at most one GitHub write per second per run, `Retry-After` is honoured, a failed update emits `github.sync_failed` and is retried at later review rounds (3 times), and a GitHub failure never fails, pauses or stalls a task. A superseded PR (a new attempt on a fresh `-a<k>` branch) is closed with `Superseded by #<m> — the factory restarted this task from the latest target.` After a pause/resume or a crash restart, a task in mid-review redoes the round on a fresh branch with the same name, which its PR cannot follow without a force-push: that PR is closed with `Closed — the factory restarted this task and continued locally; this branch could not be updated without a force-push.`, the task forgets it, and the review finishes locally (decision `GitHub PR closed after a restart; reviewed locally`). A 403 that is not a rate limit (missing permission) records one `github.sync_failed` and stops GitHub calls for the rest of the run. Nothing is ever force-pushed.

## Login with Coditas (optional)

By default the portal and API have no login (the server listens on `127.0.0.1` only). To require a Coditas sign-in, switch on Login with Coditas, which signs people in through Potato, Coditas's OAuth 2.0 + PKCE identity service.

1. Register a **non-production** app at <https://potato.coditas.org/register-app>. It gives you a client id and secret at once and needs no approval.
2. Register the callback URL `http://localhost:8100/auth/callback` (use your own port if you changed `factory.port`).
3. Add to `.env`:

```bash
# Off unless 1, true, yes or on (any case)
POTATO_AUTH=true
# Both required when POTATO_AUTH is on
POTATO_CLIENT_ID=...
POTATO_CLIENT_SECRET=...
# Default; a trailing / is removed
POTATO_BASE_URL=https://potato.coditas.org
# Default is http://localhost:<factory.port>/auth/callback
POTATO_REDIRECT_URI=http://localhost:8100/auth/callback
# Comma-separated, case-insensitive; empty = any account Potato signs in (it only accepts Coditas Google Workspace accounts)
POTATO_ALLOWED_EMAILS=
```

`.env` values must not carry a trailing `# comment`: it becomes part of the value, so `POTATO_AUTH=true  # on` is not truthy and login silently stays off. Put comments on their own line.

**Shared portal.** If people open the portal from other machines (`--host 0.0.0.0`), set `POTATO_REDIRECT_URI` to the address they use, for example `http://<laptop-ip>:8100/auth/callback`, and register that exact URL as a callback in Potato; otherwise their browser is sent to its own `localhost`. Everyone, including you, must open the portal at that same host name, because the sign-in cookie is tied to it. If you start sign-in on another host name (for example `127.0.0.1`), you are sent on to the redirect address's host first, so the sign-in still completes there.

- **Open even when login is on:** `/auth/*` (sign-in, callback, sign-out), `GET /api/auth/me`, and the portal's static files. Every other `/api` call answers 401 `{"detail": "login required", "login": "/auth/login"}` and every other portal page redirects to the sign-in.
- **The model gateway** (`/g/*`) has no login, because the coding agent calls it, but while login is on it accepts only local callers (`127.0.0.1`, `::1`); anyone else gets 403. It also refuses any request carrying a proxy header (`X-Forwarded-For`, `X-Real-IP`, `Forwarded`, `X-Forwarded-Host`, `X-Forwarded-Proto`), so do not expose the gateway through a reverse proxy while login is on.
- **Potato outage:** nobody is signed out. A network error, timeout or 5xx from Potato keeps existing sessions and Potato is asked again after 60 s. Only a refusal from Potato ends a session (an expired or revoked token it will not refresh, a blocked account, or an email removed from `POTATO_ALLOWED_EMAILS`); a 408, 429 or 5xx counts as an outage. New sign-ins show a "Couldn't reach Potato" page (502) with a retry link while Potato is down.
- **Missing client id or secret:** with login on, `autominds serve` (and so `start`) prints `POTATO_AUTH is on but POTATO_CLIENT_ID and POTATO_CLIENT_SECRET must both be set` and exits with code 3, which the watchdog does not restart.
- **`--host 0.0.0.0` with login off** prints `warning: the portal and API are open to the network without login`. With login on there is no warning.
- **Audit:** answers, change requests, pause/resume/abort and run creation made by a signed-in user record `by: <email>` in the event. Without login, or without a session, the key is absent.
- The browser keeps the sign-in cookie for 30 days and Potato's refresh token expires after 30 days without use. Sessions are re-checked with Potato every 10 minutes, and are stored as a hash of the cookie (`autominds_session`); tokens and the secret are never shown or logged. The portal's nav shows the user and a **Sign out** button.

## Configuration files

All in `config/` (override the directory with `AUTOMINDS_CONFIG`).

- `models.yaml`: `competition_mode: true` refuses any model with `open_weight: false`; `providers` (base URL and API-key env var); `models` (id, family, prices per 1M tokens); `roles` (scout, standards, analyst, planner, developer, reviewer, qa, reporter, probe), each a ladder of model keys tried in order, escalating on failure. `autominds probe` writes `models.suggested.yaml`; copy the `roles:` you accept into `models.yaml`. Suggestions are also at `GET /api/probe/suggested`. The Models page can replace this file with a portal-connected set (see "Connect models from the portal" below).
- `factory.yaml`: port, `hands` (`opencode` or `miniswe`), `push`, command deny-list, `intake_adapters`, `await_change_requests`, `limits` (fix attempts, review rounds, timeouts, plan size, token budget), and `clock`.
  - `clock`: `date`, `checkpoint_at`, `freeze_at`, `tz`, `wind_down_min`, `final_min`. Phases apply only on `clock.date`: normal, then wind_down (freeze minus 30 min: no new tasks), then final (freeze minus 10 min: park in-flight work, final QA, report, push), then frozen. A run started with `--freeze/--checkpoint` uses those times instead, anchored to the run's start (first occurrence of HH:MM at or after it), which is how to rehearse on any day.
  - `intake_adapters`: a list of `{type: poll_url, url: ..., extract: ...}` or `{type: watch_file, path: ...}` that feed change requests into the running run. `extract` is optional (`json:<dotted.key>` or `regex:<pattern>`); at most 3 adapter change requests are taken per run.
  - `await_change_requests` (default `true`): after the report, a run with an active clock (event day, or `--freeze`/`--checkpoint` times) stays `running` in the state "awaiting change requests" until the wind-down, so a late change request is still applied (the final stations rerun). `false` ends the run right after the report.
- `status.yaml`: `enabled`, `url`, `method`, `interval_s`, `headers`, `body_format`, `fields` (Jinja templates over `m.*` run metrics). Ships disabled; set `enabled: true` and `url` on the day and test with `autominds status test RUN_ID`.
- `.env`: `OPENROUTER_API_KEY`; `OPENCODE_API_KEY` only for models on the `opencode_zen` provider. Write `KEY=value` with no inline `# comment` after the value (comments on their own line). Variables already set in the environment are not overridden. The optional `POTATO_*` variables are described in "Login with Coditas" above.

### Connect models from the portal

The Models page can connect the organizers' models without editing YAML. Open **Models** and use **Connect models**:

1. Enter a provider name, its base URL (for example `https://host/v1`) and the API key, then **Discover models**. This calls `GET {base URL}/models` with the key and lists the ids; errors are shown inline. Up to 8 discovered ids are pre-ticked (more than 8: tick the ones you want); ids that look like embedding, rerank, speech or guard models (`embed`, `rerank`, `whisper`, `tts`, `guard`, `moderation`) are listed but never pre-ticked, so untick anything that is not a chat model. You can also type an id and **Add**. Per model you can edit the model key (its short name), the family (blank = guessed from the id) the open-weight flag and **JSON mode** (on by default; untick it for a server that rejects `response_format`, then **Save & use**). **Add provider** repeats this for another provider.
2. **Preview ladders** shows the automatic role ladders without saving. **Save & use** writes the set and applies it immediately, to new and running runs.
3. Check **Role ladders** below it (see next section), then press **Test** on each model in the models table.

Behaviour:

- The portal set is stored in `data/models.local.yaml` and **replaces `config/models.yaml` while that file exists**. `competition_mode` always comes from `config/models.yaml`, so closed models are still refused in competition mode and at least one open-weight model is required.
- API keys are stored in `data/secrets.env` (mode 0600, one `AUTOMINDS_KEY_<PROVIDER>` line per provider) and loaded at startup. The portal never shows a key again, only "key set ...abcd" (the last 4 characters; "key set ...set" for short keys). Leave the key box empty on a later save to keep the stored key. A stored key is only reused for the same base URL, so after changing the URL type the key again; renaming a provider also asks for its key again. Re-running Discover keeps the models you unchecked unchecked.
- **Use config file instead** (with a confirmation) deletes the overlay and goes back to `config/models.yaml` immediately. Stored keys are kept. The **Active model set** card shows which source is active (Portal or Config file). Ladders of a config-file set are read-only on the Models page: edit `config/models.yaml`, or connect models.
- If a model is removed while a run is in progress, its calls fall back down the role's ladder and a `fallback` event is logged.
- `autominds models test`, `autominds probe`, `run`, `resume` and `serve` use the active model set (the portal set when one exists and loads, otherwise `config/models.yaml`); `autominds bench --models PATH` keeps the models file you give it. After `autominds probe` with a portal set active, apply the result with **Auto-assign**, then **Save ladders**, on the Models page.
- API: `GET`, `PUT` and `DELETE /api/model-set`, `POST /api/model-set/discover`, `POST /api/model-set/auto-assign`.

### Role ladders

A role ladder is the ordered list of models one factory role may use. The first model does the work; if it fails or is unavailable the gateway falls back to the next. The developer also moves up after 3 failed fix attempts. The reviewer prefers a different family than the developer's first model. Saving without edited ladders assigns them automatically:

- **1 model**: it takes every role, with a warning (no fallback, no escalation, the reviewer is the same model as the developer).
- **2 models**: the coding model (or the larger one) is the developer and the other reviews; the larger plans and analyses; the smaller or faster one does scout, standards, qa, reporter and probe. Each ladder has both models.
- **3 or more**: developer ladder puts coding models first, then largest; reviewer puts models from a different family than the developer's first choice first; planner and analyst go largest first; light roles (scout, standards, qa, reporter, probe) go fast or small first. At most 3 models per ladder.
- Size is read from the id (`480B`, `70b`), then a built-in table for known ids without a size (DeepSeek-V3, Kimi-K2, GLM-4.x and others), otherwise the median of the known sizes. If the latest probe batch covers all usable models with at least one positive score each, probe scores rank them instead (an all-zero batch, for example from a dead key, is ignored).

On the Models page, **Role ladders** lets you edit each role: move a model up or down, remove it with the x button (a ladder keeps at least 1 model), **Add model** (at most 3 per role), **Auto-assign** to preview the automatic proposal, and **Save ladders** to apply. "What is a role ladder?" opens the same explanation in the portal, and each role shows what it does and why its ladder was chosen.

## Heartbeat (Factory Floor reporting)

The **Heartbeat** tab reports the factory to the organizers' Factory Floor screen, following their reporting guide. It is separate from the run's Floor page and from `config/status.yaml` (the older status posts), which are unchanged.

- Enter the server address (`SERVER`, `host:port` or the full URL; port 8787 and `/v1/events` are added) and the team token, tick **Report to Factory Floor automatically** and **Save**. They are stored in `data/heartbeat.json` (mode 0600); `FACTORY_FLOOR_SERVER` and `FACTORY_TOKEN` in the environment fill a value not set there. The token is never shown again.
- It follows the newest running or paused run, or the run you pick. Every message is `POST` with `Authorization: Bearer <token>` and `Content-Type: application/json`:
  - `pipeline` once at the start (and again if the server rejects a stage): the 11 stages `scout … report`.
  - `heartbeat` every 60 s, and straight away on a stage change (`stage_change`) or a status change: `stage`, `status` (`working`, `waiting_on_human` while a question is open or the run is paused, `blocked` when the run failed or was aborted, `done`), `now`, `progress`, `tests`, `agents_active`, `human_interventions`, `links.repo`, `usage.by_model` (running totals from the gateway).
  - `human_intervention` when the run's human-input count goes up.
  - `done` once the run is done, or once it is awaiting change requests after its report. New work afterwards sends `working` (the server clears the finish time) and a later `done` again.
- A failed report is logged and never stops a run (5 s timeout, at most 25 messages a minute). The tab shows each message with the server's answer, including the `problems` of a 400, and a preview of what would be sent. **Send done** asks first: the finish time is the first `done` the server receives.
- Only the `autominds start`/`serve` process that holds the data-dir lock reports. Rehearse locally with `uv run python scripts/mock_factory_floor.py --token ft_local_test` and server `127.0.0.1`.

## Inspecting a run

When a run is open, the portal sidebar shows **Floor**, **Observability**, **Transcripts**, **Repo** and **Changes**. All of them update live; the last three are read-only views.

- **Transcripts** (`/runs/<id>/transcripts`, or **Transcript** on an agent card in Observability): one agent's work in time order. LLM calls show the prompt template they were written from, the reply and any tool calls, and a **Prompt (N messages)** section that loads every message with its role when you open it; commands show the exit code and the output tail; the coding agent's steps are grouped by task and attempt; key events are one line each. Filter by task. Every model call records its template name in `llm_calls.prompt_name` (`developer_brief` for the coding agent's own calls through the gateway).
- **Repo** (`/runs/<id>/repo`): the run's repository at the target branch, a task branch, the run start, or before/after a task, with a file tree and a file viewer with line numbers.
- **Changes** (`/runs/<id>/changes`): each station with the artifacts it wrote, each task's changed files, and **Compare** between any two points with per-file diffs.

Read-only API:

| endpoint | returns |
|---|---|
| `GET /api/runs/{id}/transcript?agent=&task=&after=&limit=&bodies=` | transcript items: `llm_call`, `command`, `agent_step`, `event` (limit 500 by default, at most 2000; `after` is the last item's `cursor`); text cut at 20 000 characters with a `truncated` flag. `bodies=false` (what the portal uses) returns light `llm_call` items: no `messages`, a `message_count`, the reply and tool-call arguments cut at 2 000 characters |
| `GET /api/runs/{id}/transcript/llm-calls/{call_id}` | one LLM call in full (messages, reply, tool calls, `cursor`); 404 if the call is not in this run |
| `GET /api/runs/{id}/transcript/agents` | each agent with its numbers of calls, commands and steps |
| `GET /api/runs/{id}/repo/refs` | the refs the run may browse: run start (`start.json`), target, `autominds/task-*` branches, task commits |
| `GET /api/runs/{id}/repo/tree?ref=` | the files of a ref (at most 5000) |
| `GET /api/runs/{id}/repo/file?ref=&path=` | one file's text (at most 200 KB) or a binary flag |
| `GET /api/runs/{id}/repo/compare?base=&head=[&path=]` | changed files with added/removed line counts; with `path`, that file's diff (at most 300 KB) |
| `GET /api/runs/{id}/stages` | station visits with the artifacts each wrote; per task, its base and head commits and changed files |

The repo endpoints accept only refs the run knows (anything else, such as `HEAD~1` or `--output=x`, gets 422) and paths git lists for that ref (otherwise 404). They run read-only git with a 10 s timeout (504 on timeout) and are not written to the audit log.

## How autonomy is measured

- **Human inputs** are counted per run: answering a question the Analyst or Planner asks, a manual pause/resume/abort (portal, API, or CLI `resume`), and a manual (non-watchdog) server restart that resumes runs.
- **Watchdog restarts** are audit events but are not counted as human input.
- **Change requests** (portal box, `POST /api/runs/{id}/change-requests`, or an intake adapter) are logged as external input, separate from human input.
- Every model call goes through the gateway, so the Observability page shows tokens and cost per agent.

## Architecture

```
                 ┌──────────────────────── Portal (React + Vite + TS) ────────────────────────┐
                 │  New Run · Factory Floor · Observability · Models · Runs & Bench            │
                 │  Transcripts · Repo · Changes (per run, read-only)                          │
                 └───────────────▲───────────── REST + Server-Sent Events ─────────────────────┘
                                 │
┌────────────────────────────── Backend (Python 3.12, FastAPI) ──────────────────────────────────┐
│  Orchestrator (deterministic state machine)                                                     │
│    Intake → Scout → Analyst → Planner → [per task: Developer → Gate → Reviewer → Merge]         │
│           → Final QA → Deployer → Reporter          ↑ Change-request inbox checked between steps│
│                                                                                                  │
│  Model Gateway (OpenAI-compatible proxy)   Status Reporter (timer)   Human-Question Broker       │
│  Event bus → SQLite (runs, tasks, events, llm_calls, …) + JSONL audit mirror                     │
└───────────────┬───────────────────────────────────────────────┬────────────────────────────────┘
                │ every model call (ours + the coding agent's)    │ git / shell commands
                ▼                                                 ▼
      Open-weight model endpoints                      runs/<run_id>/repo  (git clone of the fork)
      (via organizer meter if it is a proxy)
```

Full design: `docs/superpowers/specs/2026-12-09-autominds-factory-design.md`. Saturday procedure: `docs/RUNBOOK.md`.

## Development

```bash
uv run pytest -q                  # backend tests
cd portal && npx vitest run       # portal tests
uv run python -m tests.seed --db /tmp/seed.db --runs /tmp/seed-runs   # seed demo data into scratch paths (never the real data/ and runs/)
uv run autominds bench            # four bench problems (needs OPENROUTER_API_KEY)
```

Bench problems and layout: `bench/README.md`. Coding-agent comparison script: `scripts/bakeoff.py`.

## Known gaps

Steps that need a live model key have not been run yet: the coding-agent bake-off (decision pending in `docs/decisions.md`), `autominds probe`, and the live bench. No benchmark numbers are claimed.
