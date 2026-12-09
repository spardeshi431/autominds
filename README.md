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
uv run autominds run --repo URL --problem problem.md [--standards std.md]... [--branch main] [--freeze HH:MM] [--checkpoint HH:MM]
uv run autominds run --empty --problem problem.md        # greenfield
```

`run` exits 0 when the run is done, 1 on any other end state, 2 on bad arguments, 3 when another AutoMinds process holds the lock, 4 when the run is paused, 130 when interrupted with Ctrl-C (the run is paused). `resume` exits 2 for an unknown run id.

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

## Configuration files

All in `config/` (override the directory with `AUTOMINDS_CONFIG`).

- `models.yaml`: `competition_mode: true` refuses any model with `open_weight: false`; `providers` (base URL and API-key env var); `models` (id, family, prices per 1M tokens); `roles` (scout, standards, analyst, planner, developer, reviewer, qa, reporter, probe), each a ladder of model keys tried in order, escalating on failure. `autominds probe` writes `models.suggested.yaml`; copy the `roles:` you accept into `models.yaml`. Suggestions are also at `GET /api/probe/suggested`.
- `factory.yaml`: port, `hands` (`opencode` or `miniswe`), `push`, command deny-list, `intake_adapters`, `await_change_requests`, `limits` (fix attempts, review rounds, timeouts, plan size, token budget), and `clock`.
  - `clock`: `date`, `checkpoint_at`, `freeze_at`, `tz`, `wind_down_min`, `final_min`. Phases apply only on `clock.date`: normal, then wind_down (freeze minus 30 min: no new tasks), then final (freeze minus 10 min: park in-flight work, final QA, report, push), then frozen. A run started with `--freeze/--checkpoint` uses those times instead, anchored to the run's start (first occurrence of HH:MM at or after it), which is how to rehearse on any day.
  - `intake_adapters`: a list of `{type: poll_url, url: ..., extract: ...}` or `{type: watch_file, path: ...}` that feed change requests into the running run. `extract` is optional (`json:<dotted.key>` or `regex:<pattern>`); at most 3 adapter change requests are taken per run.
  - `await_change_requests` (default `true`): after the report, a run with an active clock (event day, or `--freeze`/`--checkpoint` times) stays `running` in the state "awaiting change requests" until the wind-down, so a late change request is still applied (the final stations rerun). `false` ends the run right after the report.
- `status.yaml`: `enabled`, `url`, `method`, `interval_s`, `headers`, `body_format`, `fields` (Jinja templates over `m.*` run metrics). Ships disabled; set `enabled: true` and `url` on the day and test with `autominds status test RUN_ID`.
- `.env`: `OPENROUTER_API_KEY`; `OPENCODE_API_KEY` only for models on the `opencode_zen` provider. Write `KEY=value` with no inline `# comment` after the value (comments on their own line). Variables already set in the environment are not overridden.

## How autonomy is measured

- **Human inputs** are counted per run: answering a question the Analyst or Planner asks, a manual pause/resume/abort (portal, API, or CLI `resume`), and a manual (non-watchdog) server restart that resumes runs.
- **Watchdog restarts** are audit events but are not counted as human input.
- **Change requests** (portal box, `POST /api/runs/{id}/change-requests`, or an intake adapter) are logged as external input, separate from human input.
- Every model call goes through the gateway, so the Observability page shows tokens and cost per agent.

## Architecture

```
                 ┌──────────────────────── Portal (React + Vite + TS) ────────────────────────┐
                 │  New Run · Factory Floor · Observability · Models · Runs & Bench            │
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
