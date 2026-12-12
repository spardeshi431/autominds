# Saturday runbook (2026-12-12)

Run every command from the repo root. `autominds` below means `uv run autominds`.

## Pre-flight checklist (Friday night or 9:00)

- [ ] `uv sync`, then `cd portal && npm ci && npm run build` (without the build the portal shows "not built").
- [ ] `.env` exists with `OPENROUTER_API_KEY` set (a variable already exported in the shell wins over `.env`). `OPENCODE_API_KEY` is needed only if a model uses the `opencode_zen` provider. Write each line as `KEY=value` with no inline `# comment` after the value (it would become part of the key); comments go on their own line.
- [ ] `autominds models test KEY` succeeds for every **open-weight** model key in the active set (the CLI uses the active model set: the portal set when one is connected, otherwise `config/models.yaml`; the Test buttons on the Models page do the same) (one attempt on that model only, no fallback; prints latency and tokens, or exits 1 with the error). A model with `open_weight: false` is refused by design in competition mode (exit 1), so do not test it.
- [ ] `config/factory.yaml` `clock.date` is `"2026-12-12"`, `tz` is `Asia/Kolkata`, `checkpoint_at` 13:30, `freeze_at` 15:30 (or whatever the organizers announce).
- [ ] `status.yaml` is pointed at the organizers' URL and `autominds status test RUN_ID` succeeds (HTTP < 400). Keep `enabled: false` until the dry run (below) is finished; `status test` posts regardless of `enabled`. It needs an existing run id: any run in the database works, for example the dry run's (read the id from the portal's Runs page or `curl -s localhost:8100/api/runs`, newest first, field `id`). `status test` does not take the lock, so it can run while the server is up.
- [ ] Push works: in a clone of the fork, `git push --dry-run` succeeds (SSH remote, or `GIT_PUSH_TOKEN` plus the credential helper from the README; never a token in the URL).
- [ ] Java targets: the machine can download Maven. If `wget` fails TLS, either fix its CA config or pre-warm once with the wget-to-curl shim and `./mvnw -v` (see `bench/README.md`, "mvnw download and wget/TLS"). Hands share `~/.m2`, `~/.gradle` and `~/.cache/pip` while HOME stays isolated.
- [ ] First OpenCode run needs network (`npx -y opencode-ai@1.19.6` downloads once; cache in `data/npm-cache`).
- [ ] Postgres targets: Docker is running (`docker info` succeeds) and the image is already pulled (`docker pull postgres:15`), so the first run does not wait on a download. Each run that needs Postgres gets its own throwaway container `autominds-pg-<run_id>` on a free `127.0.0.1` port; it is removed when the run ends. `factory.postgres_image` in `config/factory.yaml` changes the image (default `postgres:15`).
- [ ] pnpm targets: nothing to install (corepack enables pnpm on first use), but the first pnpm install needs network.
- [ ] To tell it worked: the scout's events show "postgres started for the run on port N". If Docker is missing or stopped they show "postgres needed but not started: ..." instead, and the tests that need the database will fail. Leftover containers: `docker ps -a --filter name=autominds-pg`, remove with `docker rm -f <name>`.
- [ ] No stray AutoMinds process is holding `data/autominds.lock`.

### Friday exit criteria (whole team)

- [ ] `uv run pytest -q` and `cd portal && npx vitest run` are green.
- [ ] `autominds bench` over all four problems with the chosen profile shows, per problem: the run reaches `done`; the change request is applied; hidden tests pass at 75% or more; the Observability page shows every agent's tokens.
- [ ] Status posts work against a local test endpoint. A POST echo in one command (prints each body, answers 200): 
  ```bash
  python3 -c 'import http.server as h
  class H(h.BaseHTTPRequestHandler):
      def do_POST(s):
          print(s.rfile.read(int(s.headers.get("Content-Length", 0))).decode(), flush=True)
          s.send_response(200); s.end_headers()
  h.HTTPServer(("127.0.0.1", 9999), H).serve_forever()'
  ```
  Point `status.yaml` `url` at `http://127.0.0.1:9999/` and run `autominds status test RUN_ID`.
- [ ] `kill -9` of the server mid-run is restarted by the watchdog, which resumes the run to `done`.
- [ ] Start `autominds start` inside `tmux` or `screen`, never in a plain terminal tab: closing the terminal must not take the factory down (the watchdog ignores SIGHUP, but a multiplexer is the safe way).

## Timeline

### 9:00-9:45 Read the problem

Collect: the endpoints (model provider URLs, status endpoint), the status payload format, the standards documents, and how change requests will be delivered.

### 9:45-10:30 Configure and rehearse

1. Portal **Models** page (`http://localhost:8100`, start it with `autominds start`): **Connect models**, then enter the provider name, base URL and API key the organizers gave and press **Discover models**; 8 or fewer ids are pre-ticked (with more, tick the ones you want); untick anything that is not a chat model (embedding, rerank, speech and guard ids are never pre-ticked); or add an id by hand; repeat with **Add provider** for each provider. Then **Save & use** (applies immediately; the key goes to `data/secrets.env` and is never shown again). Then check **Role ladders** (the automatic ladders are filled in: edit with the arrows, x and Add model, then **Save ladders**, available once the set is connected from the portal; at most 3 models per role, at least 1). Then press **Test** on each model in the table. Open-weight is ticked by default; untick it for a closed model, which competition mode refuses. If the **Active model set** card says "Config file", nothing is connected from the portal yet. Fallback: edit `config/models.yaml` (providers and models, `competition_mode: true`) and restart; a portal set, if present, overrides it until you press **Use config file instead**.
2. Optional: probe (expected about 10 minutes for the 4 open-weight models in competition mode; not yet measured live). With portal-connected models press **Run probe** on the Models page; once it covers every model, **Auto-assign** in Role ladders ranks by probe scores, then **Save ladders**. (`autominds probe` and `autominds models test` use the active set too: the portal set when one is connected, otherwise `config/models.yaml`.) With a YAML set: `autominds probe`, review `config/models.suggested.yaml`, copy the `roles:` you accept into `config/models.yaml`. (Also visible at `GET /api/probe/suggested`.) The suggestions cover every role, including `standards` and `probe`.
3. Clock: confirm the `clock` block in `factory.yaml`. If the organizers give a URL or file for change requests, add to `intake_adapters`:
   ```yaml
   intake_adapters:
     - {type: poll_url, url: "https://...", extract: "json:data.change_request"}
     - {type: watch_file, path: "/path/to/change_request.txt"}
   ```
   `extract` is optional (`json:<dotted.key>` or `regex:<pattern>`, group 1). At most 3 adapter change requests are taken per run, text is capped at 8000 characters, and an HTML page or non-200 reply is reported as an error event instead of becoming a change request.
4. Dry run on `py-todo-api` with Saturday's models, **before** enabling status posts: `autominds bench --problems 'bench/problems/py-todo-api'` (needs no other AutoMinds process; it takes the lock and serves the portal on :8100). Bench forces status posts and intake adapters off, so it never posts to the organizers. Expect 20 to 60 minutes (the problem has a 60-minute budget, the change request is injected at minute 20, and with a change request the run waits for more until the wind-down at minute 30). If it is not done by 10:20, abort it in the portal (bench serves :8100) and move on; never Ctrl-C it (that leaves a `running` row that `autominds start` would resume). Bench prints no run id; for `status test`, use the portal Runs page or `GET /api/runs` while it runs.
5. `config/status.yaml`: now set `enabled: true`, `url`, and the `fields` to match the format. Test: `autominds status test RUN_ID` (use the dry run's id).

### 10:30 Start

1. Fork the target repo.
2. `autominds start` inside tmux or screen (watchdog + server + portal at http://localhost:8100).
3. In the portal: New Run with the fork URL, the problem statement, and the standards docs. Leave **Pipeline** at its defaults (Run until **Everything**, **Push to remote** ticked); see "Run options" below.

### Login with Coditas (optional)

- Default is off, and that is right for a localhost-only, unattended run: leave `POTATO_AUTH` unset. Turn it on only if the portal is shared (for example `--host 0.0.0.0`); setup is in the README, section "Login with Coditas (optional)". Without login, `--host 0.0.0.0` prints a warning because anyone on the network can use the portal and the gateway.
- Sharing the portal needs two more settings: `POTATO_REDIRECT_URI` set to the address others use (e.g. `http://<laptop-ip>:8100/auth/callback`), registered as a callback in Potato, and everyone, including you, opening the portal at that same host name. On the laptop itself with the default, use `http://localhost:8100`, not `127.0.0.1` (otherwise "Sign-in expired"). In `.env`, write each `POTATO_*` line without a trailing `# comment`, or the comment becomes part of the value and login silently stays off.
- Test the sign-in on Friday with the exact `.env` you will use on Saturday. Register a non-production app at <https://potato.coditas.org/register-app> (instant, no approval) with the callback `http://localhost:8100/auth/callback`.
- If Potato is down mid-run, people already signed in stay signed in and the run is unaffected (the gateway never uses login). Only new sign-ins fail, with a retry page.
- If Potato misbehaves in any other way, set `POTATO_AUTH=false` (or remove the line) in `.env` and restart through the watchdog. A restart that resumes runs is recorded as an intervention.

### GitHub (optional)

- **Friday:** connect and fork the organizers' repo from New Run, then run one small rehearsal through the fork. Sign in with GitHub needs a registered OAuth App (GitHub -> Settings -> Developer settings -> OAuth Apps -> New OAuth App, any homepage and callback such as `http://localhost:8100`, **Enable Device Flow** ticked) and `GITHUB_CLIENT_ID=...` in `.env` (no trailing comment), then a restart. Without it, paste a token: fine-grained with Contents and Pull requests read/write and Metadata read, or classic `repo`. Details: README, "GitHub connection (optional)".
- **Use the narrowest token:** a fine-grained token limited to the fork only (Contents and Pull requests read/write, Metadata read), rather than the device flow's account-wide `repo` scope. The coding agent runs as the same user as the factory and could read local files, `data/secrets.env` included; the gate fails a change containing any GitHub token, but a fork-only token limits what a leak could do.
- **Review on GitHub** is a per-run tick box (one PR per task, with the review conversation); leave it unticked for a plain run.
- **If GitHub misbehaves:** the review carries on locally (decision "GitHub unavailable — reviewed locally", with the push output; `github.sync_failed` events are retried later) and tasks still finish. A 403 that is not a rate limit (the token lacks a permission) records one `github.sync_failed` and stops GitHub calls for that run: fix the token's permissions for the next run. But while the token is gone or GitHub is down the push of the target branch fails (`push_failing`, shown on the Floor); it is retried at the next checkpoint and the final push. Reconnect, or push by hand before the freeze. If the review conversation causes trouble, set `factory.review_threads: false` in `config/factory.yaml` and restart through the watchdog: it is the kill switch.
- **After a pause/resume or a restart**, a task that was mid-review cannot update its PR without a force-push: the PR is closed with "Closed — the factory restarted this task and continued locally; …", the decision log says "GitHub PR closed after a restart; reviewed locally", and the task is reviewed and merged locally. Expected, nothing to do.
- **Pushes without credentials:** before an authenticated push the factory checks for local git settings that could redirect or capture the connection (proxy, URL rewrites, includes, worktree config, credential helpers, ask-pass), and any push URL other than the run's repository. If the decision log says "local git config overrides network settings; pushing without GitHub credentials" or "push URL is not the run's repository; pushing without GitHub credentials", every later push of that run fails (`push_failing`). Look with `git -C runs/<run_id>/repo config --show-scope --list` and `git -C runs/<run_id>/repo remote -v`, remove the local setting (often one the agent added, such as `http.postBuffer`), and the next retry pushes. Your own global or system git config is not affected, and neither is a hooks path in the repo's config (husky sets one on every `npm install`): pushes keep their credentials and hooks never run with them.
- **Revoke:** do not disconnect or revoke until the final push is verified on GitHub. **Disconnect** on New Run (deletes `AUTOMINDS_GITHUB_TOKEN` from `data/secrets.env`), then on GitHub Settings -> Applications -> Authorized OAuth Apps, or delete the personal access token.

### During the run

- Humans only watch the Observability page (`/runs/<id>/observability`). Transcripts, Repo and Changes are read-only too and safe to open (see "Run options and inspecting a run" below).
- Restart only through the watchdog (`autominds start` does this on its own). A manual action (answering a question, pause/resume/abort, manual server restart) is recorded as an intervention.
- Change requests from the organizers: paste into the Floor's "Change request" box (logged as external input, not human steering), or let the intake adapter fetch it.
- After the report, a run on the event day does not finish: it stays `running` with the Floor badge "awaiting change requests" (`current_station = awaiting_change_requests`, orchestrator agent `waiting`) until the wind-down starts. A change request that arrives after the plan finished, even after the report, is still applied: the final QA, deploy and report stations are rerun (marked `superseded` in their earlier rows) and the report is rewritten. A change request that arrives during the wind-down or later is marked `deferred` and not applied. Pause, abort, the clock checkpoint and push retries still work while it waits. `factory.await_change_requests: false` in `config/factory.yaml` turns this off, so a finished run ends right after the report. A run without an active clock (not the event day, no `--freeze`) always ends right after the report.
- Failed pushes are retried about once a minute during the run and several times at the end; a transient failure outside a task (clone blip, model error in the analyst or planner) is retried automatically up to 3 times, logged as `automatic retry k/3` and not counted as human input.

### 13:30 Checkpoint

Check that the `checkpoint` event appears on the run's event feed (Observability audit log, type `checkpoint`; its `sha` payload is the pushed commit) and that the remote branch is at that commit: compare `git ls-remote <fork> <branch>` with the event's `sha`, or with `git -C runs/<run_id>/repo rev-parse <branch>`. Checkpoint and clock events fire at the next station boundary, so they can lag by up to one hands run (the hands timeout, 20 minutes by default). A failed checkpoint push shows as a `checkpoint push failed` decision and is retried.

### 15:00 Wind-down

Check that the `clock.phase` event for the wind-down appeared (same lag as the checkpoint). No new tasks start; in-flight work gets one last attempt with no escalation, and the task is blocked after that attempt.

### 15:20 Final phase (automatic)

In-flight work is parked, final QA, `REPORT.md` and the final push run.

### 15:30 Freeze

Freeze. Confirm the final push on the remote; do not touch the run afterward.

## Run options and inspecting a run

- **The real run keeps the defaults**: Run until **Everything**, **Push to remote** ticked (CLI: no `--stop-after`, no `--no-push`). A run that stops before merging, or has push off, never pushes the target: no checkpoint push at 13:30 (the `checkpoint` event says "push disabled") and nothing on the fork at 15:30. A ticked **Push to remote** follows `push` in `config/factory.yaml`; it does not force a push.
- **Dry runs that must not touch the fork** (9:45-10:30): **Run until: Review — no merge** in the portal, or `autominds run --repo <fork> --problem problem.md --stop-after review` when no server is up (`run` takes the lock). Every task is built, gated and reviewed on local stacked branches `autominds/task-N` in `runs/<run_id>/repo` (the last reviewed one holds all the work); the target branch is never modified or pushed, and no branch is pushed at all unless **Review on GitHub** is ticked (then only the task branches are). Leave **Review on GitHub** unticked for a dry run that must not touch the fork. `--stop-after plan` is a quicker check of the spec and plan, with no code. `--no-push` keeps a complete merge run local. A dry run finishes by itself after its report (it does not wait for change requests); let it finish, or abort it, before starting the real run, so the two do not compete for the models.
- **Inspecting a run** (read-only, not counted as human input):
  - **Transcripts** (`/runs/<id>/transcripts`, or **Transcript** on an Observability agent card): an agent's LLM calls with the prompt template name (the prompt's messages load when you open **Prompt**), its commands with exit code and output, and the coding agent's steps per task attempt. From a terminal: `curl -s 'localhost:8100/api/runs/RUN_ID/transcript?agent=developer&task=2&bodies=false'` (light pages), then `.../transcript/llm-calls/CALL_ID` for one call's full prompt.
  - **Changes** (`/runs/<id>/changes`): the artifacts each station wrote, the files each task changed, and **Compare** From/To with per-file diffs. In review mode this is where the work is, since the target branch has not moved.
  - **Repo** (`/runs/<id>/repo`): any file at the target branch, a task branch, the run start, or before/after a task.
- A station left out by the options shows as skipped on the Floor strip, the timeline and Changes, and in `REPORT.md`; it is never shown as done or failed.

## Troubleshooting

| symptom | action |
|---|---|
| A model is down or slow | Portal-connected set: on the Models page press **Test** on it, then move it down its ladders in **Role ladders** (or remove it) and **Save ladders**; it applies live, no restart. Otherwise (config file): `autominds models test KEY`. Run `autominds probe --keys a,b` and apply the reordered ladder from `models.suggested.yaml` to `models.yaml`; the gateway also falls back down the ladder itself. Restart after editing config; a manual restart that resumes runs is recorded as an intervention. |
| Discover says "enter the API key to discover models at a new URL" | You changed the base URL; a stored key is only reused for the same URL. Type the API key again. (Renaming a provider also needs the key again.) |
| Analyst fails with HTTP 400 mentioning `response_format` | The provider rejects JSON mode. On the Models page untick **JSON mode** for that model, then **Save & use**; **Test** on a JSON-mode model sends the same request, so it shows the problem. |
| Push is failing | Check the token and remote: `git push --dry-run` in `runs/<run_id>/repo`; confirm `GIT_PUSH_TOKEN` is exported where `autominds start` was launched and the credential helper is set; or switch to an SSH remote. |
| Run failed or paused | `autominds resume RUN_ID` (exit 4 from `run` means paused). If a server is already up (lock held), use the portal's resume button instead. Resuming is counted as a human intervention. |
| `autominds start` prints "watchdog: server exited with 3 ... not restarting" and stops | Exit 3 is terminal for the watchdog: another AutoMinds process holds `data/autominds.lock` (or the server could not bind its port). Find it with `pgrep -af autominds`, stop it, then start again. Any other exit code is restarted (up to 20 consecutive times). |
| `serve` prints "POTATO_AUTH is on but POTATO_CLIENT_ID and POTATO_CLIENT_SECRET must both be set" and exits 3 | Set both in `.env`, or set `POTATO_AUTH=false`. Exit 3 is terminal for the watchdog, so start it again by hand. |
| Sign-in shows "Couldn't reach Potato to finish signing in" | Potato is unreachable or refused the code. Retry; if it persists set `POTATO_AUTH=false` and restart. Existing sessions are not affected by an outage. |
| Sign-in shows "This account isn't allowed to use this AutoMinds" | The email is not in `POTATO_ALLOWED_EMAILS`. Add it and restart, or empty the variable to allow any account Potato signs in (Potato only accepts Coditas Google Workspace accounts). |
| Exit code 3 / "lock held" | Another AutoMinds process owns `data/autominds.lock`. Use its portal, or stop it first. |
| Portal shows `{"name": "AutoMinds", "portal": "not built"}` | `cd portal && npm ci && npm run build`, then restart. |
| `status test` prints HTTP 4xx/5xx or no code | Check `url`, `headers`, `method`, `body_format`, and the printed payload against the organizers' format. |
| Java target fails downloading Maven | See the pre-flight item on wget/TLS. |
