# Run Control, Transcripts, Repo View & Comparisons Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Per-run pipeline control (stop after spec/plan/review/merge, push/QA/deploy toggles), per-agent transcripts with prompt provenance, a repo browser, and stage outputs with file comparisons — backend and portal.

**Architecture:** Run options live in `runs.options_json` and steer the orchestrator (review mode uses stacked task branches and never touches the target). `llm_calls.prompt_name` records which prompt template produced each call; a transcript endpoint merges llm calls, commands, coding-agent steps and key events. A read-only git helper backs repo/tree/file/compare/stages endpoints. Three new portal pages (Transcripts, Repo, Changes) plus New Run/Floor changes.

**Tech Stack:** Python 3.12, FastAPI, pydantic v2, sqlite, git; React + TS + react-query, vitest.

**Spec:** `docs/superpowers/specs/2026-12-10-run-control-transcripts-repo-design.md`

## Global Constraints
- Defaults keep today's behaviour exactly: `stop_after="full"`, `push=None` (→ `factory.push`), `deploy=True`, `final_qa=True`. All existing tests stay green.
- In `review` mode the target branch is never modified or pushed (no merge, checkpoint push or final push).
- Every new endpoint is read-only except `POST /api/runs`; repo endpoints accept only run-known refs/commits and paths that git lists for that ref; outputs are size-capped (file ≤ 200 KB, diff ≤ 300 KB, message content ≤ 20 000 chars, transcript `limit` ≤ 2000).
- No API key ever appears in transcripts or any response.
- Read-only git queries for the portal run via `autominds/workspace/gitread.py` (subprocess, arg lists, 10 s timeout) and are not audited; every factory action still goes through `Shell.run`.
- DB changes use the idempotent `ADDED_COLUMNS` migration in `autominds/db.py`.
- Portal: brand tokens from `portal/src/theme.css` only; react-query; debounced stream invalidation via `useStreamInvalidation`; no polling.
- Tests offline; `uv run pytest -q -W error` and `cd portal && npx vitest run && npx tsc --noEmit && npm run build` stay green.

## Review Focus
1. **Review mode leaves the target untouched** — after a `review` run the target branch sha equals the start sha and nothing was pushed; task 2's branch contains task 1's commits.
2. **Ref/path injection** — `ref`/`base`/`head` like `--output=/tmp/x`, `HEAD~1`, `../`, `-p`, or a path not in the tree → 422, never passed to git as an option.
3. **Transcript ordering and completeness** — items from llm_calls, tool_commands, hands JSONL and events interleave by time; a task filter returns only that task's items; truncation is flagged.
4. **Skipped stations are honest** — the Floor strip, timeline and report show skipped stages as skipped (not done, not failed), and percent_complete is 100 for a finished early-stop run.
5. **Large repos/diffs** — a 5 000-file tree and a 1 MB diff return capped responses quickly, with a `truncated` flag.

---

### Task 1: Per-run pipeline options (backend)
**Files:** Modify `autominds/db.py` (columns `runs.options_json`, `tasks.head_sha`), `autominds/orchestrator.py`, `autominds/stations/scout.py` (write `start.json`), `autominds/stations/reporter.py` (state the options), `autominds/metrics.py` (100% on done early-stop), `autominds/api/routes.py` + `schemas.py` (`POST /runs` fields, `RunDetail.options`), `autominds/cli.py` (`run` gets `--stop-after`, `--no-push`, `--no-deploy`, `--no-qa`). Test: `tests/test_run_options.py`.
**Interfaces:** `RunOptions` (pydantic; fields per spec) with `effective_push(cfg)`; `Orchestrator.create_run(..., options: RunOptions | None = None)`; task status `reviewed`; `tasks.head_sha`; stations `skipped` rows + `decision` "skipped <station> (run option)"; artifact `start.json {sha, branch}`.
- [ ] Failing tests (`orch_env`): `test_stop_after_spec_runs_only_spec_and_report`, `test_stop_after_plan`, `test_review_mode_stacks_branches_and_leaves_target_untouched` (2 tasks; task-2 branch contains task-1's commit; target sha == start sha; no push events; tasks `reviewed`; Gate base of task 2 == task-1 tip), `test_merge_mode_skips_qa_and_deploy`, `test_full_with_push_false_never_pushes` (no checkpoint/final/merge push), `test_full_with_deploy_false_and_qa_false`, `test_default_options_unchanged` (existing behaviour), `test_report_mentions_options`, `test_percent_complete_100_for_done_early_stop`, API `test_post_runs_accepts_options_and_detail_returns_them`, CLI flags.
- [ ] Run → FAIL; implement; run focused + full suite → PASS.
- [ ] Commit `feat(runs): per-run pipeline options — stop after spec/plan/review/merge, push/QA/deploy toggles`

### Task 2: Prompt provenance and transcript API
**Files:** Modify `autominds/db.py` (`llm_calls.prompt_name`), `autominds/llm.py` (`prompt_name` kwarg on `text`/`json`), `autominds/gateway/core.py` (record it; developer path calls get `developer_brief`), every station/probe call site (pass the template name), `autominds/api/routes.py` + `schemas.py`. Test: `tests/test_transcript.py`.
**Interfaces:** `GET /api/runs/{id}/transcript?agent=&task=&after=&limit=` → `TranscriptItem[]` (`kind: "llm_call"|"command"|"agent_step"|"event"`, `ts`, `agent`, `task_id`, plus kind fields per spec; `truncated: bool`); `GET /api/runs/{id}/transcript/agents` → `[{agent, calls, commands, steps}]`.
- [ ] Failing tests: prompt_name recorded for a scout call via FakeLLM-free path (use the real `LLM` against a respx-mocked gateway); transcript interleaves llm_call/command/agent_step/event by ts; task filter; agent filter; truncation flag at 20 000 chars; hands JSONL parsed (text, tool_use with input, step_finish tokens) with attempt numbers; no `Authorization`/key strings in output.
- [ ] Implement; focused + full suite; commit `feat(transcripts): prompt provenance and per-agent transcript API`

### Task 3: Repo, stages and compare API
**Files:** Create `autominds/workspace/gitread.py`; modify `autominds/api/routes.py` + `schemas.py`. Test: `tests/test_repo_api.py`.
**Interfaces:** `gitread.run(repo, args: list[str], timeout=10, max_bytes=...) -> str` (raises `GitReadError`); `known_refs(ctx/run)` = target branch, `autominds/task-*` branches, start sha, task head/merged shas; endpoints `GET /repo/refs`, `GET /repo/tree?ref=`, `GET /repo/file?ref=&path=`, `GET /repo/compare?base=&head=[&path=]`, `GET /stages` per spec.
- [ ] Failing tests on a real git fixture (pyrepo + a merged task + a task branch): refs listing; tree; file text; binary flag; 404 for unknown path; 422 for injection refs (`--output=x`, `HEAD~1`, `-p`, `../x`) and paths outside the tree; compare file list with +/- and per-file diff; truncation flags (monkeypatched caps); stages list with artifacts per station and per-task files changed.
- [ ] Implement; focused + full suite; commit `feat(repo): read-only repo browser, stage outputs and file comparisons API`

### Task 4: Portal — pipeline options and navigation
**Files:** Modify `portal/src/types.ts`, `portal/src/api.ts`, `portal/src/pages/NewRun.tsx`, `portal/src/pages/FactoryFloor.tsx`, `portal/src/components/StationStrip.tsx`, `portal/src/components/Nav.tsx`, `portal/src/App.tsx` (routes for the three new pages — placeholders until Tasks 5–6). Test: `portal/src/pages/NewRun.test.tsx` (+ Floor test).
- [ ] Tests: the Pipeline section sends `stop_after`/`push`/`deploy`/`final_qa`; options excluded by "Run until" are disabled; the strip shows skipped stations as "skipped" (from `RunDetail.options` and `stations` rows); nav shows Floor, Observability, Transcripts, Repo, Changes for a run.
- [ ] Implement; `npx vitest run && npx tsc --noEmit && npm run build`; commit `feat(portal): per-run pipeline options and run navigation`

### Task 5: Portal — Transcripts page
**Files:** Create `portal/src/pages/Transcripts.tsx`, `portal/src/components/TranscriptItem.tsx`, `portal/src/pages/Transcripts.test.tsx`; modify `types.ts`, `api.ts`, `App.tsx`.
- [ ] Tests: agent list with counts; selecting an agent shows its items in order; a prompt block shows role + **prompt template name** and is collapsible; reply, tool call, command (exit code + collapsible output) and coding-agent steps (grouped by attempt) render; task filter; "truncated" badge; refetch on matching stream events (debounced).
- [ ] Implement; portal checks; commit `feat(portal): agent transcripts`

### Task 6: Portal — Repo and Changes pages
**Files:** Create `portal/src/pages/Repo.tsx`, `portal/src/pages/Changes.tsx`, `portal/src/components/{FileTree,FileViewer,DiffView}.tsx`, tests; modify `types.ts`, `api.ts`, `App.tsx`.
- [ ] Tests: ref selector lists target + task branches; tree expands folders; file viewer shows line numbers and the binary/truncated notices; Changes shows the stage timeline (artifacts + per-task files with +/-), compare pickers default to Start → latest, file list, unified diff with added/removed lines styled and labelled (not colour-only).
- [ ] Implement; portal checks; commit `feat(portal): repo browser and stage comparisons`

### Task 7: Docs and product guide
**Files:** Modify `README.md`, `docs/RUNBOOK.md`, `docs/product/src/parts/*.html` (new subsections: run options, transcripts, repo view, changes; update the portal tour and the CLI table), new screenshots in `docs/product/assets/` (captured with `.superpowers/cdp_shot.py` against a seeded scratch server — never real `data/`), rebuild with `bash docs/product/src/build.sh`.
- [ ] Verify every claim against the code; capture screenshots of New Run (Pipeline), Transcripts, Repo, Changes; rebuild the PDF; check sample pages visually; commit `docs: run options, transcripts, repo view and comparisons (README, runbook, product guide)`
