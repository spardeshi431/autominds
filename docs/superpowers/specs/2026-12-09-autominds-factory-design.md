# AutoMinds — Software Factory Design

Date: 2026-12-09 · Event: Coditas AIfwd Buildathon, Saturday 2026-12-12
Team: three people plus Claude Code · Build window: Wed afternoon → Sat morning (~2.5 days)

## 1. Intent

AutoMinds is a **software factory**: you give it a repository (which may be empty) and a problem statement. It plans, builds, tests, reviews, merges and deploys the feature locally, without a human touching the code. It runs only on free **open-weight models**, which the organizers provide on the day.

Why: we want to win the Buildathon, and Coditas will adopt the winning factory. So it has to work on an unseen codebase, be easy to observe, and be something Coditas can own and run afterwards.

Judging, by weight: (1) the feature ships with tests passing, which counts far more than anything else; (2) it follows Coditas engineering standards and the full build process; (3) autonomy; (4) how the agents are organised and hand work to each other; (5) evals, meaning how the factory checks its own work; (6) how well it understands the codebase; (7) cost and time; (8) the UI for running and monitoring it. If two builds are close, the one that works wins.

## 2. Goals, non-goals, anti-goals

**Goals**
1. **It works.** Given repo + problem statement, the factory produces committed code with tests passing on as many runs as possible. Reliability beats breadth.
2. **Full, visible build process:** understand → map codebase → spec → plan → develop → test → review (loop) → merge → final QA → deploy → report. Each stage is a named station with a typed handoff artifact.
3. **Hands-off:** the factory never waits silently. Each question to a human is logged, counted, and times out to a default answer.
4. **Handles a mid-run change request:** it updates the spec, replans the remaining work and keeps going.
5. **Observability portal:** shows what each agent is doing right now, tokens and cost per agent and per model, every model call (prompt and reply), and a complete audit log.
6. **Honest status reporting:** every few minutes a status post goes to the organizers' URL. All numbers in it are computed from run state, never written by a model.
7. **Low tokens and time:** deterministic work is done in code, the model sees only relevant context, retries are capped, and each role gets the cheapest model that is good enough.
8. **Proven before Saturday:** the factory has been run end-to-end on at least four sample problems, with measured results.

**Non-goals (v1)**
- Parallel development of several tasks at once. Tasks run one after another, which keeps merges trivial. Parallelism can come after the event.
- Cloud deployment, multi-user accounts, or auth on the portal itself.
- Writing our own coding agent. Approach B borrows one (section 4).
- Opening GitHub pull requests through the API. We commit and push to the fork, which is what is judged.

**Anti-goals** (the build fails if any of these happens, even when the code works)
- A status or "done" claim that is not backed by real test results.
- The factory stalling on a human question with no timeout.
- Existing tests broken, deleted, skipped or weakened to make the suite pass (see the test-change rule in 5.3).
- Sending the whole repository to a model. Token blowup is a scored cost.
- Losing a working state after a crash. Commits get pushed often.

## 3. Constraints

- **Runtime models:** only open-weight models, from endpoints shared on Saturday morning. We assume an OpenAI-compatible `/v1/chat/completions` API. If it differs, only the gateway's provider adapter changes.
- **Models before Saturday:** OpenRouter (decided by the team), with OpenCode Zen (opencode.ai) as a second provider. Both are OpenAI-compatible, so the gateway treats them like Saturday's endpoints.
  - OpenRouter also lists closed models (e.g. Qwen-Max/Plus), so every model in `models.yaml` carries an `open_weight` flag.
  - In **competition mode** the gateway refuses any model not flagged open-weight.
  - We test with the open-weight models closest to "frontier minus one" (e.g. Qwen3-Coder, DeepSeek, GLM, Kimi, gpt-oss), so bench numbers carry over.
- **Unknowns until Saturday morning:** which models, the status-post URL and field format, the Coditas standards document, the skills pack contents, and the target repo's language and stack. **Potato login is out of scope** (team decision).
- **Machine:** Linux, Python 3.12, uv, Node 24, Java 21, Docker, Ollama with `qwen3:4b` (CPU only, no GPU). A local model is fine for smoke-testing plumbing but too slow and weak for real runs.
- **Organizer meter:** the organizers provide a usage meter and run recorder. Our gateway must be able to forward calls through it if it is a proxy.
- **Code freeze:** only what is committed (and pushed to the fork) at freeze counts.
- **Saturday schedule (confirmed):**

  | Time | What happens |
  |---|---|
  | 9:00 | Kickoff and problem walkthrough |
  | 9:45 | Plan approach, split roles. This is our setup window: plug in endpoints, status format and standards, run the probe, dry run. |
  | 10:30–15:30 | Build and test. The factory runs. **Run window ≈ 5 hours.** |
  | 13:30 | Checkpoint: push a working version |
  | 15:30 | **Code freeze.** The last commit is the submission. |
  | After 15:30 | Organizers run every team's solution against **test cases nobody has seen** |
  | 17:30 | Results |

  From the event FAQ: we may restart, reconfigure and resume until freeze. A human stepping in while the factory waits is reported and counted against autonomy.
- **Judges run hidden tests after freeze.** This makes two things critical:
  - matching the exact contract in the problem statement (section 5.3, Analyst)
  - the target branch always being green and pushed (section 5.8)

  "Test cases nobody has seen" could also mean running our *factory* on new inputs. To cover that, the factory starts with one documented command (section 5.8).

## 4. Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| A | Our own orchestrator **and** our own coding loop | Full control of prompts and tokens, but making a coding loop reliable on weaker models is the riskiest work, and we would start from zero | Not chosen; kept as a future swap-in |
| **B** | **Our own orchestrator, stations, checks, gateway and portal; the developer station drives a proven open-source coding agent behind an interface** | Less control over the borrowed agent's prompts, plus a dependency to vet; in exchange the riskiest piece is already battle-tested | **Chosen by the team** |
| C | Build on CrewAI / MetaGPT / a LangGraph-based factory | Fast to start, but long prompts trip up weaker models, tokens are hard to control, it is hard to observe, and less of it is ours | Dropped |

The borrowed developer agent ("hands") is picked in a bake-off on day 1 (section 9):
- **OpenCode** (npm `opencode-ai` 1.19.6, updated 2026-11), the first choice:
  - actively maintained
  - native OpenRouter support plus custom OpenAI-compatible providers (pointed at our gateway)
  - headless `opencode run` and a server mode whose event stream can feed the Observability page
- **mini-swe-agent** (PyPI 2.4.6, released 2026-07), the runner-up: small, bash-only actions, model-agnostic via litellm, saves a trajectory.

Aider was dropped: its last release was 2026-02. OpenHands headless is the fallback if both candidates fail.

## 5. Architecture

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

### 5.1 Model Gateway (the single source of truth for tokens and cost)

- It serves an OpenAI-compatible API, and the path carries the tags: `http://localhost:8100/g/{run_id}/{agent}/{task_id}/v1/chat/completions`. Any OpenAI client gets attribution just by setting `base_url`. That includes the borrowed coding agent: OpenCode through a custom provider `baseURL`, or mini-swe-agent through litellm `api_base`.
- For OpenRouter it asks for usage accounting, so the provider's own cost figure is recorded next to ours.
- It resolves the requested role to a concrete provider and model from `config/models.yaml`, then forwards the call with retries, backoff, a timeout and a **fallback model**.
- It records every call in the `llm_calls` table:
  - run, agent, task and model
  - prompt and completion tokens, using the provider's `usage` when present and a tokenizer estimate otherwise (flagged as an estimate)
  - cost, using configured per-million-token prices
  - latency and status
  - the full request and response bodies
- Streaming responses are passed through, and usage is captured from the final chunk.

### 5.2 Model routing and escalation

`config/models.yaml` defines providers (base URL, API-key env var), the models on each, their prices, and a **role → model ladder**:

| Role | Needs | Default pick |
|---|---|---|
| scout (summarise code) | cheap, fast, long context | smallest capable model |
| analyst (spec) | reasoning | strong general model |
| planner | best reasoning, strict JSON | strongest model |
| developer | best coder | best coding model |
| reviewer | judgment; **must differ from the developer's model** | strong model from another family if available |
| qa / acceptance | judgment | strong general model |

**Escalation:** a task that fails its checks after N fix attempts on its ladder's first model is retried once on the next model up. This is how "send the problem to the model with the right expertise" works in practice, and each escalation is logged as a decision.

**Probe** (`autominds probe`, run on Saturday morning in about 10 minutes): every available model gets a small fixed set of role checks:
- produce valid plan JSON
- fix a seeded bug so a test passes
- catch a seeded defect in a diff
- summarise a module

Scores, latency and tokens are shown in the portal, and the probe writes a suggested role mapping to `models.yaml`.

### 5.3 Stations and handoffs

Each station reads typed artifacts from the run folder and writes its own. Every artifact is also shown in the portal. Code validates each artifact before the next station starts. Invalid output is retried once with the validation error; after that the station escalates to the next model.

| # | Station | Deterministic part (no LLM) | LLM part | Output artifact |
|---|---|---|---|---|
| 0 | **Intake** | create run, store problem, standards docs, repo URL | — | `run.json` |
| 1 | **Scout** | clone repo; detect stack and commands (install, test, lint, build, run) from manifests; file tree; README; **run baseline tests and record pre-existing failures**; build a symbol-level repo map | summarise architecture, conventions and where new code belongs | `context.md`, `repo_map.json`, `commands.json`, `baseline.json` |
| 1b | **Standards** | load the Coditas standards and skills-pack docs; index skill docs by topic (e.g. UI/brand, API, testing) | condense standards once into a numbered checklist (cached) | `standards_checklist.md`, `skills_index.json` |
| 2 | **Analyst** | — | turn the problem into a spec: testable acceptance criteria (numbered `AC-1…`), assumptions, ambiguities; **copy out verbatim every exact contract the problem names**: routes, function/class names, signatures, field names, file locations, CLI flags, response shapes | `spec.md`, `contract.json` |
| 3 | **Planner** | validate: schema, file paths exist, dependencies acyclic, 3–8 tasks | ordered tasks, each with goal, files likely touched, acceptance criteria, tests to add, depends-on | `plan.json` |
| 4 | **Developer** (per task) | build a compact **task brief**: goal, criteria, the exact contract items this task touches, relevant files and snippets (from plan + repo map), top standards rules, any skill-pack doc whose topic matches the task (e.g. brand guidelines for a UI task), test command, last failure output (trimmed) | borrowed coding agent edits code **and adds tests** on branch `autominds/task-<n>` | git diff, trajectory |
| 5 | **Gate** (per task) | run install, build, lint and the full test suite; compare to baseline; check new tests were added; **apply the test-change rule** (below); check contract items exist (route registered, symbol defined, file present); sanity-check diff size; scan for secrets | — | `gate_<n>.json` |
| 6 | **Reviewer** (per task) | — | review diff against task criteria, contract, spec and standards checklist; **explicitly approve or reject each modified existing test** → `approve` or `changes_requested` with concrete items | `review_<n>.json` |
| 7 | **Merge** | conventional-commit message, `--no-ff` merge into the target branch, push to fork | — | commit SHAs |
| 8 | **Final QA** | full suite on the target branch | map each acceptance criterion to the tests that cover it; any gap adds a task | `acceptance.json` |
| 9 | **Deployer** | detect and run: `docker compose up -d --build`, else Dockerfile, else the detected run command; health check (HTTP 200 or process alive) | only if nothing is runnable: a task to add a run script or Dockerfile | `deploy.json` (URL, health) |
| 10 | **Reporter** | assemble the final report from run state | short narrative summary | `REPORT.md` |

**Baseline rule.** Tests that already failed before the run are recorded in `baseline.json` and reported. They are not blamed on the factory and not fixed, unless the problem statement asks for it. Any test that passed at baseline and fails now is the factory's to fix.

**Test-change rule** (enforced by the Gate, tracked per test):
- **Deleting or skipping** a test that passed at baseline is never allowed. The Gate fails.
- **Modifying** a test is allowed only when a spec criterion changes that behaviour. This covers both pre-existing tests and tests written earlier in this run, and a change request is the usual cause.
  - The developer must list each modified test with the `AC-n` it serves; the Gate extracts this from the task brief contract and the commit message.
  - The Gate flags a modification that has no citation.
  - The Reviewer must approve each modification individually. An unapproved one sends the task back.
- **Weakening** a test is treated as a modification needing a citation. This covers removing assertions or loosening expected values without a changed criterion.

**Loops and limits** (defaults, all configurable):
- Developer ↔ Gate: up to 3 fix attempts, then escalate the model once.
- Reviewer → Developer: up to 2 review rounds. The Gate must pass again after every change.
- A task that is still failing is marked **blocked** with a reason, which becomes "stuck on" in status. The factory moves on to tasks that do not depend on it, then tries blocked tasks once more at the end with full context.
- The run has a token budget. Crossing 80% raises a warning event; crossing 100% stops new escalations.

**Greenfield mode** (empty or near-empty repo):
- The Scout detects it.
- The Planner's first task is always a scaffold: the stack named in the problem statement (or a default chosen and logged as a decision), a test framework, one passing smoke test, a README, and a run command or Dockerfile.

### 5.4 Change requests

- How the organizers will deliver the change request is not known yet. Intake therefore has three paths, all feeding the same inbox:
  - the portal's change-request box
  - `POST /runs/{id}/change-requests`
  - an optional **intake adapter** set in config on Saturday: poll a URL, watch a file or folder, or watch a path in the repo
- Change requests are logged as **external input**, separate from human interventions. If a teammate has to type one in, the audit log shows it as a relay of the organizers' request, not as steering.
- The orchestrator checks the inbox before each station and between tasks. When there is a pending request:
  1. The Analyst writes a spec delta into `spec.md` (v2), marking criteria as added, changed or removed.
  2. The Planner replans only the remaining work. Done tasks stay; a done task whose criteria changed gets a follow-up task.
  3. The run continues.
- The replan is shown as a decision with before/after plans.

### 5.5 Human questions

- `ask_human(question, options, default, timeout)` is used only by the Analyst and Planner, and only when the ambiguity is marked **blocking** by a rubric: the answer would change the data model or public API, and the repo and problem do not answer it.
- The question appears in the portal with a countdown (default 3 minutes). If nobody answers, the default is taken.
- Every question, answer or timeout is an audit event, and the run keeps a `human_inputs` count. Non-blocking ambiguities become logged **assumptions** in `spec.md`.

### 5.6 Status reporter

- A background timer (interval from config) builds the status payload from run state through a field-mapping template in `config/status.yaml`. Only the template changes on Saturday once the real format is known.
- The default fields follow the organizers' example: task (`3 of 7 · <title>`), station, tests (`14 of 16 passing`), tests written, commits, cost, tokens, % complete, human inputs, stuck on, elapsed time.
- It sends with curl-equivalent HTTP. Every post and its response is an audit event, and failures are retried at the next tick.
- If the factory crashes, posting stops. That is visible to judges by design ("if it stops reporting, that shows too").

### 5.7 State, audit and resume

- **SQLite** tables: `runs`, `tasks`, `stations` (enter/exit, status), `events` (append-only audit), `llm_calls`, `tool_commands` (command, cwd, exit code, duration, trimmed output), `human_questions`, `change_requests`, `status_posts`, `artifacts`. A JSONL mirror of `events` is written to the run folder.
- **Audit event types:**
  - run lifecycle
  - station enter and exit
  - LLM calls (by reference)
  - shell commands
  - files changed
  - gate results
  - review verdicts
  - decisions, each with a reason (model choice, escalation, assumption, replan, skipping a blocked task)
  - human question and answer
  - change requests
  - commit, merge and push
  - status posts
  - errors and retries
- **Resume:**
  - Stations are idempotent and keyed by run and task.
  - `autominds resume <run_id>` (or a portal button) continues from the last completed step after a crash or config change.
  - Push happens after every merge.
- **Watchdog:** a small supervisor process restarts the backend if it dies, and auto-resumes any run that was in progress. A crash therefore needs no human. Every auto-restart is an audit event. A manual restart by a teammate is logged as a human intervention.

### 5.8 Freeze-aware scheduling and one-command start

**Clock settings.** The run knows the clock: `checkpoint_at` (13:30) and `freeze_at` (15:30) are set in config.
- **Always green:** only gate-passed, review-approved work is merged into the target branch, and every merge is pushed at once. The submission is therefore valid at any minute.
- **Pace target:** the Planner orders tasks so the core of the feature (the contract items) lands first. The target is a first full green pass by about 13:00.
- **Checkpoint:** at `checkpoint_at` the factory makes sure the latest green state is pushed and logs a checkpoint event.

**Before freeze:**
- **Wind-down** at `freeze_at − 30 min`: no new tasks or escalations start. Work in flight gets one last gate attempt. Anything not green is left on its task branch and never merged.
- **Final push** at `freeze_at − 10 min`: final QA result, `REPORT.md` and the final push.

**One-command start.**
- `autominds start` brings up the watchdog, backend and portal.
- `autominds run --repo <url> --problem <file>` starts a run headless, without the portal.
- Both are documented in the README, so organizers or Coditas can run the factory without us.

### 5.9 Execution safety

- Commands run on the host inside the run's workspace, with a deny-list: `rm -rf /`, writes outside the workspace, `git push --force`, credential files, `sudo`. There is also a per-command timeout.
- The borrowed agent gets the same limits through its own config or a wrapper.
- Docker sandboxing is a stretch goal, not v1. *(Builder's call; noted as such.)*

## 6. Portal

The portal is built with React, Vite and TypeScript, styled with the Coditas web brand guidelines, and updated live through Server-Sent Events. FastAPI serves the built portal, so the whole thing runs from one command.

1. **New Run:** repo URL (or "empty repo"), target branch, problem statement (paste or upload), standards and skills docs (upload), model profile, start.
2. **Factory Floor** (per run):
   - The station strip highlights the current station.
   - Task list with status: pending, developing, gating, reviewing, merged, blocked.
   - Live tiles: tests passing/failing/written, commits, cost, tokens, elapsed time, human inputs.
   - Pending human question with its countdown.
   - Change-request box.
   - Artifact viewer: spec, plan, reviews, report.
   - Pause, resume and abort controls.
3. **Observability** (per run):
   - **Agents panel:** one card per agent (Scout, Analyst, Planner, Developer, Gate, Reviewer, QA, Deployer, Reporter). Each card shows status (idle, working, waiting), current task, current step, model, calls, tokens in/out, cost and time spent.
   - **Timeline:** a Gantt view of stations and agent steps over time.
   - **Token and cost breakdowns:** by agent, by model and by task.
   - **LLM call explorer:** filterable list; drill into the full prompt and reply.
   - **Audit log:** filter by type, agent, task and time; export as JSON.
   - **Status posts:** what was sent and when, with the response code.
4. **Models:** providers, role ladder, probe results, and a "test connection" button.
5. **Runs and Bench:** run history with outcome, time, tokens and cost; benchmark results across sample problems and model profiles.

## 7. Evals: how the factory checks itself

- **Per change, deterministic:**
  - tests, build and lint
  - baseline comparison, so pre-existing failures are not blamed on us and new failures are
  - no deleted or skipped tests
  - new tests required per task
  - diff size and secret scan
- **Per change, judgment:** a reviewer on a different model from the developer, working against task criteria plus the Coditas checklist.
- **Per run:** the acceptance-coverage matrix (each criterion → covering tests), the final full-suite result, and the deploy health check.
- **Per factory version (before Saturday):** `autominds bench` runs the sample-problem suite. Each problem ships with **hidden acceptance tests** the factory never sees, which are applied after the run. The bench reports pass rate, tokens, cost and time per model profile. This is how we tune prompts, limits and model choices, and how we show judges evidence.

## 8. Sample problems for the bench (before Saturday)

At least four, covering the shapes we expect on Saturday:
1. Feature on an existing Python web API (e.g., FastAPI + pytest), with a change request injected mid-run.
2. Feature on an existing Node/TypeScript app (e.g., Express or a Vite front end + Vitest/Jest).
3. Greenfield: an empty repo plus a problem statement, e.g. "build a small REST service with persistence".
4. Feature on an existing Java/Spring or other repo with a slower test suite, to stress time limits.

Each problem has a problem statement, a starting repo commit, an optional change request with a trigger time, and hidden acceptance tests. Problems use small public open-source repos or repos we create.

## 9. Delivery order (to be detailed in the implementation plan)

1. **Day 1 (Wed–Thu morning):** skeleton backend, SQLite, Model Gateway with logging, config files (OpenRouter + OpenCode Zen); **coding-agent bake-off** (OpenCode vs mini-swe-agent) on one sample problem through the gateway; Scout and Gate with baseline; portal shell with live events.
2. **Day 2 (Thu):** Analyst, Planner, Developer/Gate/Reviewer loop, Merge, Final QA, Deployer, Reporter; change-request flow; human-question broker; status reporter; Observability page; first end-to-end runs.
3. **Day 3 (Fri):** bench suite on all sample problems; tuning prompts, limits and the model ladder; probe command; resume from crash; polish the Factory Floor; a Saturday-morning runbook (plug in endpoints, status format, standards, run the probe, dry run).

Suggested split for three people: (1) orchestrator, stations and gateway; (2) portal and observability; (3) sample problems and bench, coding-agent bake-off, probe, and standards ingestion.

## 10. Decided vs left to the builder

**Decided by the team:**
- Approach B.
- A UI portal plus a backend.
- An observability page with per-agent activity, tokens and the audit log.
- Stages: understand → codebase context → plan → develop → test → review (loop) → merge → deploy locally.
- Route each problem to the model with the right expertise.
- Tested on several problems before Saturday.
- OpenRouter (and opencode.ai) for models before Saturday.
- Potato login out of scope.

**My calls (open to correction):**
- Python/FastAPI backend, React/Vite portal, SQLite.
- Gateway with path-based tagging.
- Tasks run one at a time.
- Per-task branches merged into the target branch and pushed after each merge.
- OpenCode as the first-choice developer "hands", mini-swe-agent as runner-up, Aider dropped.
- An `open_weight` flag on every model, with competition mode refusing closed models.
- Freeze-aware scheduling: always-green target branch, contract items first, wind-down 30 minutes before freeze.
- Default limits (3 fix attempts, 2 review rounds, 3-minute question timeout), sized for the 5-hour run window.
- Reviewer on a different model.
- Host execution with a deny-list instead of Docker in v1.
- Hidden acceptance tests in the bench.
- The four sample-problem shapes.
- Analyst extracts an exact contract from the problem statement, to score well if judges run hidden tests.
- Baseline failures are not ours unless the problem asks.
- The test-change rule: never delete or skip; modify only with a cited criterion and reviewer approval.
- Skill docs are both a review checklist and task-matched context for the developer.
- Change-request intake through the portal, the API or a configurable adapter, logged as external input.
- A watchdog that auto-restarts and auto-resumes.

**Left to the builder:**
- Exact prompts and DB schema details.
- Repo-map implementation (tree-sitter, ctags or regex).
- Stack-detection heuristics.
- Portal visual details within the Coditas brand.
- Which public repos to use for the bench.
