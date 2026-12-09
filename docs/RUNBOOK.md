# Saturday runbook (2026-12-12)

Run every command from the repo root. `autominds` below means `uv run autominds`.

## Pre-flight checklist (Friday night or 9:00)

- [ ] `uv sync`, then `cd portal && npm ci && npm run build` (without the build the portal shows "not built").
- [ ] `.env` exists with `OPENROUTER_API_KEY` and `OPENCODE_API_KEY` set (a variable already exported in the shell wins over `.env`).
- [ ] `autominds models test KEY` succeeds for every **open-weight** model key in `config/models.yaml` (prints latency and tokens). A model with `open_weight: false` is refused by design in competition mode (exit 1), so do not test it.
- [ ] `config/factory.yaml` `clock.date` is `"2026-12-12"`, `tz` is `Asia/Kolkata`, `checkpoint_at` 13:30, `freeze_at` 15:30 (or whatever the organizers announce).
- [ ] `status.yaml` is pointed at the organizers' URL and `autominds status test RUN_ID` succeeds (HTTP < 400). It needs an existing run id: start `autominds start`, then read the id from the portal's Runs page or `curl -s localhost:8100/api/runs` (newest first, field `id`). `status test` does not take the lock, so it can run while the server is up.
- [ ] Push works: in a clone of the fork, `git push --dry-run` succeeds (SSH remote, or `GIT_PUSH_TOKEN` plus the credential helper from the README; never a token in the URL).
- [ ] Java targets: the machine can download Maven. If `wget` fails TLS, either fix its CA config or pre-warm once with the wget-to-curl shim and `./mvnw -v` (see `bench/README.md`, "mvnw download and wget/TLS"). Hands share `~/.m2`, `~/.gradle` and `~/.cache/pip` while HOME stays isolated.
- [ ] First OpenCode run needs network (`npx -y opencode-ai@1.19.6` downloads once; cache in `data/npm-cache`).
- [ ] No stray AutoMinds process is holding `data/autominds.lock`.

### Friday exit criteria (whole team)

- [ ] `uv run pytest -q` and `cd portal && npx vitest run` are green.
- [ ] `autominds bench` over all four problems with the chosen profile shows, per problem: the run reaches `done`; the change request is applied; hidden tests pass at 75% or more; the Observability page shows every agent's tokens.
- [ ] Status posts work against a local test endpoint (a `python -m http.server`-style echo).
- [ ] `kill -9` of the server mid-run is restarted by the watchdog, which resumes the run to `done`.

## Timeline

### 9:00-9:45 Read the problem

Collect: the endpoints (model provider URLs, status endpoint), the status payload format, the standards documents, and how change requests will be delivered.

### 9:45-10:30 Configure and rehearse

1. `config/models.yaml`: add the providers and models the organizers give; set `competition_mode: true` (it refuses `open_weight: false` models).
2. `config/status.yaml`: set `enabled: true`, `url`, and the `fields` to match the format. Test: `autominds status test RUN_ID`.
3. `autominds probe` (expected about 10 minutes for 5 models; not yet measured live). Review `config/models.suggested.yaml`, copy the `roles:` you accept into `config/models.yaml`. (Also visible at `GET /api/probe/suggested`.)
4. Clock: confirm the `clock` block in `factory.yaml`. If the organizers give a URL or file for change requests, add to `intake_adapters`:
   ```yaml
   intake_adapters:
     - {type: poll_url, url: "https://..."}
     - {type: watch_file, path: "/path/to/change_request.txt"}
   ```
5. Dry run on `py-todo-api` (10 minutes) with Saturday's models: `autominds bench --problems 'bench/problems/py-todo-api'` (needs no other AutoMinds process; it takes the lock). Bench prints no run id; to get one for `status test`, use the portal Runs page or `GET /api/runs` while a server is up.

### 10:30 Start

1. Fork the target repo.
2. `autominds start` (watchdog + server + portal at http://localhost:8100).
3. In the portal: New Run with the fork URL, the problem statement, and the standards docs.

### During the run

- Humans only watch the Observability page (`/runs/<id>/observability`).
- Restart only through the watchdog (`autominds start` does this on its own). A manual action (answering a question, pause/resume/abort, manual server restart) is recorded as an intervention.
- Change requests from the organizers: paste into the portal box (logged as external input, not human steering), or let the intake adapter fetch it.

### 13:30 Checkpoint

Check that the checkpoint event appears on the run's event feed and that the remote branch has the latest merge (`git ls-remote <fork> <branch>`, compare with `git log -1` in `runs/<run_id>/repo`).

### 15:00 Wind-down

Check that the wind-down event appeared. No new tasks start; in-flight work gets one last attempt with no escalation, and the task is blocked after that attempt.

### 15:20 Final phase (automatic)

In-flight work is parked, final QA, `REPORT.md` and the final push run.

### 15:30 Freeze

Freeze. Confirm the final push on the remote; do not touch the run afterward.

## Troubleshooting

| symptom | action |
|---|---|
| A model is down or slow | `autominds models test KEY`. Run `autominds probe --keys a,b` and apply the reordered ladder from `models.suggested.yaml` to `models.yaml`; the gateway also falls back down the ladder itself. Restart after editing config; a manual restart that resumes runs is recorded as an intervention. |
| Push is failing | Check the token and remote: `git push --dry-run` in `runs/<run_id>/repo`; confirm `GIT_PUSH_TOKEN` is exported where `autominds start` was launched and the credential helper is set; or switch to an SSH remote. |
| Run failed or paused | `autominds resume RUN_ID` (exit 4 from `run` means paused). If a server is already up (lock held), use the portal's resume button instead. Resuming is counted as a human intervention. |
| `autominds start` loops with "watchdog: server exited with 3; restart ..." | Another AutoMinds process holds the lock, so each child exits 3 and the watchdog retries (up to 20 consecutive restarts). Check for a stray process first: `pgrep -af autominds`, stop it, then start again. |
| Exit code 3 / "lock held" | Another AutoMinds process owns `data/autominds.lock`. Use its portal, or stop it first. |
| Portal shows `{"name": "AutoMinds", "portal": "not built"}` | `cd portal && npm ci && npm run build`, then restart. |
| `status test` prints HTTP 4xx/5xx or no code | Check `url`, `headers`, `method`, `body_format`, and the printed payload against the organizers' format. |
| Java target fails downloading Maven | See the pre-flight item on wget/TLS. |
