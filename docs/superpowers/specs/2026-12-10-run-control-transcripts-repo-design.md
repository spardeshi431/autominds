# Run control, agent transcripts, repo view and stage comparisons — design

**Date:** 2026-12-10 · **Status:** approved in conversation ("go with your pick, start building"). Decisions marked *(call)* were made by Claude and stated to the user.

## Intent
Give the team control over how far a run goes, and full visibility into what every agent did and what changed:
1. Per-run pipeline control — skip stages for one run ("don't push", "stop after review").
2. Agent transcripts — per agent, the exact prompt (and which prompt template), the model's reply, tool calls, commands and coding-agent steps, in order, like a subagent transcript.
3. Repo view — browse the run's repository (branches, file tree, file contents) in the portal.
4. Stage outputs and comparisons — what each stage produced, and file-by-file comparison between any two points of the run.

## Non-goals
Editing files from the portal; syntax-highlighting libraries; reordering stations (dependencies make that meaningless — role-ladder reordering already exists on the Models page).

## 1. Per-run pipeline control
- New `runs.options_json` column (idempotent migration). `RunOptions{stop_after: Literal["spec","plan","review","merge","full"]="full", push: bool|None=None (None → `factory.push`), deploy: bool=True, final_qa: bool=True}` in `autominds/orchestrator.py` (or a small `autominds/runoptions.py`).
- Semantics:
  - `spec` — Scout, Standards, Analyst; then Report.
  - `plan` — … + Planner; then Report.
  - `review` — … + per task Developer → Gate → Reviewer, **no merge**; then Report. *(call)* Tasks run on **stacked branches**: task N's branch starts from the tip of the most recent *reviewed* task branch (or the target head for the first task), so later tasks see earlier work; the target branch is never touched. A task ends with status `reviewed` (new status) and its branch tip recorded as `tasks.merged_sha`-equivalent field `head_sha` (new column) ; dependents treat `reviewed` as satisfied in review mode. Gate `base_ref` = the branch start point. No pushes, no QA, no deploy, no checkpoint push.
  - `merge` — full task loop with merges (+ push per `push`), then Report; no final QA, no deploy.
  - `full` — today's behaviour, with `push`, `deploy`, `final_qa` toggles honoured (`final_qa=False` also disables the coverage task).
  - Report always runs (it is the run summary); it states the options used.
- Skipped stations get a `stations` row with status `skipped` (so the timeline and strip can show them) and a `decision` event "skipped <station> (run option)".
- Checkpoint/final push only when the effective `push` is true.
- API: `POST /api/runs` accepts `stop_after`, `push`, `deploy`, `final_qa` form fields; `RunDetail` returns `options`.
- Portal: New Run gets a "Pipeline" section — "Run until" select (Spec · Plan · Review (no merge) · Merge (no QA/deploy) · Everything), and checkboxes Push to remote / Final QA / Deploy (disabled when "Run until" excludes them). Factory Floor station strip shows skipped stations greyed with "skipped".

## 2. Agent transcripts
- Prompt provenance: new `llm_calls.prompt_name` column; `LLM.text/json` accept `prompt_name: str|None`; the gateway records it; every station passes its template name (`scout_summary`, `scout_commands`, `standards`, `analyst`, `analyst_change`, `planner`, `replan`, `reviewer`, `qa`, `reporter`, probe check names). Hands calls get `prompt_name="developer_brief"` via the gateway path tag (OpenCode calls come through `/g/{run}/developer/{task}/…`; record `developer_brief` for agent `developer`).
- `GET /api/runs/{id}/transcript?agent=&task=` → ordered items (by timestamp, then id), each `{kind, ts, agent, task_id, ...}`:
  - `llm_call`: model_key, prompt_name, messages (role + content), reply text, tool_calls, tokens in/out, latency, status, error.
  - `command`: cmd, cwd, exit_code, duration_ms, output tail (from `tool_commands`).
  - `agent_step`: from the coding agent's transcript files `runs/<id>/hands/task-<n>-<attempt>.jsonl` — text, tool use (tool + input), step finish (tokens); attempt number.
  - `event`: station enter/exit, gate result, review verdict, decisions, errors (summaries only).
  Size-capped (message content truncated at 20 000 chars with a "truncated" flag; `limit` param default 500, `after` cursor).
- Portal page **Transcripts** (`/runs/:id/transcripts`): agent list on the left (all agents seen in the run, with call/command counts), task filter, and a conversation-style timeline — prompt messages as collapsible blocks labelled with role and **prompt template**, replies as bubbles, tool calls as cards, commands with exit code and collapsible output, coding-agent steps nested under their attempt. Live-refreshes on stream events (debounced, like Observability).

## 3. Repo view
- Read-only git plumbing helper `autominds/workspace/gitread.py`: runs `git` with `subprocess` (no shell, argument lists, 10 s timeout, output caps) in the run's `workdir`. *(call)* These read-only queries are **not** written to the audit log (`tool_commands`) — portal browsing would otherwise flood it; they never change state. Documented exception.
- `GET /api/runs/{id}/repo/refs` → target branch, task branches (with task id, title, status), run start commit.
- `GET /api/runs/{id}/repo/tree?ref=` → files (path, size) via `git ls-tree -r -l`; `ref` must be one of the refs/commits the run knows (validated; no arbitrary rev expressions).
- `GET /api/runs/{id}/repo/file?ref=&path=` → text (≤ 200 KB; binary → `{binary: true}`); `path` must be in that ref's tree.
- Portal page **Repo** (`/runs/:id/repo`): ref selector, collapsible file tree, file viewer with line numbers.

## 4. Stage outputs and comparisons
- Run start commit recorded by Scout as artifact `start.json` `{sha, branch}` (after `ensure_branch`).
- `GET /api/runs/{id}/stages` → ordered stages: each station (name, status, start/end, artifacts it wrote) and each task (title, status, base sha, head sha — merge commit in merge mode, branch tip in review mode, files changed with +/- via `git diff --numstat base head`).
- `GET /api/runs/{id}/repo/compare?base=&head=` → changed files `{path, status, additions, deletions}`; `&path=` → unified diff for that file (≤ 300 KB, `--no-color`). `base`/`head` must be run-known commits/refs.
- Portal page **Changes** (`/runs/:id/changes`): stage timeline ("what each stage produced": artifacts as links to the artifact viewer, task file lists with +/-); a compare bar with two pickers (Start · after Task 1 … · Target · task branches) defaulting to Start → latest; changed-file list; diff viewer (unified, added/removed line colouring, line numbers) for the selected file.

## Navigation
Run-scoped nav gains Transcripts, Repo, Changes next to Floor and Observability.

## Safety
No keys in transcripts (the gateway never stores the Authorization header; verify); repo/file/compare endpoints validate refs and paths against git's own listings; output caps everywhere; read-only.
