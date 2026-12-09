# AutoMinds Software Factory — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build AutoMinds, a software factory with a portal and a backend. It turns a repo plus a problem statement into merged, tested, locally deployed code, using open-weight models only and with full observability.

**Architecture:**
- One Python process (FastAPI on port 8100) hosts four things:
  - the **Model Gateway** (`/g/...`, OpenAI-compatible, logs every call)
  - the **API** (`/api/...`, REST plus SSE)
  - the built **portal** (`/`)
  - the **Orchestrator**, which runs each factory run in a worker thread
- The Orchestrator is a deterministic state machine of stations. LLM work goes through `LLM` → `Gateway`. Code changes are made by a borrowed coding agent ("hands": OpenCode first, mini-swe-agent second) running as a subprocess against the gateway.
- All state lives in SQLite. The portal reads it through the API.

**Tech Stack:**
- **Backend:** Python 3.12, uv, FastAPI, uvicorn, httpx, pydantic v2, PyYAML, Jinja2, Typer, pypdf, sqlite3 (stdlib).
- **Tests:** pytest, respx.
- **Portal:** Node 24, Vite, React 18, TypeScript, react-router-dom, @tanstack/react-query, recharts, vitest, @testing-library/react.
- **Hands:** `opencode-ai@1.19.6` (npm), `mini-swe-agent==2.4.6` (PyPI).

**Spec:** `docs/superpowers/specs/2026-12-09-autominds-factory-design.md`

## Global Constraints

**Platform and layout**
- Python package name: `autominds`. Python `>=3.12`, managed with `uv`. The portal lives in `portal/` and builds into `autominds/static/`.
- One port, `8100`: gateway at `/g`, API at `/api`, portal at `/`.

**Models**
- Runtime models are **open-weight only**. Every model in `config/models.yaml` has `open_weight: bool`. When `competition_mode: true` (the default), the gateway refuses any model with `open_weight: false`.
- Pre-Saturday providers: OpenRouter (`https://openrouter.ai/api/v1`, key env `OPENROUTER_API_KEY`, `usage_accounting: true`) and OpenCode Zen (`https://opencode.ai/zen/v1`, key env `OPENCODE_API_KEY`).

**Logging and honesty**
- **Every model call** goes through the gateway and writes one `llm_calls` row.
- **Every shell command** goes through `Shell.run` and writes one `tool_commands` row. Commands matching the deny-list raise `CommandDenied`.
- **Every state change** emits an audit event through `EventBus.emit`.
- Numbers shown in status posts and in the portal are computed from the DB, never taken from LLM output.

**Limits and clock** (defaults, in `config/factory.yaml`)
- Limits: `max_fix_attempts: 3`, `max_review_rounds: 2`, `question_timeout_s: 180`, `command_timeout_s: 900`, `hands_timeout_s: 1200`, `plan_min_tasks: 1`, `plan_max_tasks: 8`, `max_diff_lines: 3000`, `run_token_budget: 5000000`.
- Clock: `checkpoint_at: "13:30"`, `freeze_at: "15:30"`, `tz: "Asia/Kolkata"`, `wind_down_min: 30`, `final_min: 10`.

**Git**
- Task branches are named `autominds/task-<n>`. Commits use conventional commits: `feat|fix|test|chore|build(task-<n>): <title>`. Committer: `AutoMinds Factory <autominds@local>`. Each merge into the target branch uses `--no-ff` and is pushed right away when `push: true` and a remote exists.
- The factory's own files never enter the target repo's tracked tree. Its scratch dirs (`.autominds/`, `.venv/`, `node_modules/`) go in `.git/info/exclude`. The OpenCode config and home live under `runs/<run_id>/hands/`.

**Hands**
- OpenCode runs with an isolated `HOME`, `XDG_CONFIG_HOME` and `XDG_DATA_HOME` under `runs/<run_id>/hands/home`, so the user's `~/.claude/skills` never leak into prompts.
- `XDG_CACHE_HOME` is shared at `data/opencode-cache`, so provider packages download only once.

**Portal**
- Uses Coditas web brand guidelines: load the `coditas-web` skill before writing portal styles.

## Review Focus

1. **Bad model output.** The model returns prose around JSON, fenced JSON, or truncated JSON. Expected: `LLM.json` extracts it, retries once with the validation error, then tries the next model on the ladder, and only then raises `LLMOutputError`. A station failure from that marks the station `failed` and the run `failed`, with a clear event. Never an uncaught thread crash. *(Test in Task 4 and Task 12.)*
2. **Upstream trouble.** The endpoint returns 429/5xx or times out, including before the first stream byte. Expected: the gateway retries the same model twice (1s, 3s backoff), then falls back to the next model in the role ladder, and every attempt is logged. *(Test in Task 3.)*
3. **Missing or hanging tests.** The repo has no detectable test command, or its tests hang. Expected: the command is killed at `command_timeout_s`, the Gate reports `"test command timed out"` or `"no test command"` as a reason and does not hang, and greenfield plans always start with a scaffold task that adds a test command. *(Test in Task 6 and Task 10.)*
4. **Crash mid-task.** The backend dies while a task is in `developing` or `gating`. Expected: on resume, merged tasks are not redone, the dirty task branch is reset and the task restarts with its attempt count kept, and no duplicate commits appear on the target. *(Test in Task 12.)*
5. **Push fails.** There is no remote, auth is missing, or the push is rejected. Expected: the merge stays local, a `git.push_failed` event is logged, metrics show `push_failing: true`, and the run continues. *(Test in Task 5 and Task 11.)*

## Ownership and order

Owners are suggestions: Person A = Engine, Person B = Portal & Ops, Person C = Hands & Evals. Claude helps every track.

| Day | A (Engine) | B (Portal & Ops) | C (Hands & Evals) |
|---|---|---|---|
| Wed (now) | Tasks 1–2 (Claude, everyone waits ~1h) → 3, 4 | 17 (on seeded DB), 18 | 5, 6, 22 (problem 1 first) |
| Thu | 7, 8, 11, 12 | 19, 20, 15 | 9, 23 (**bake-off decision by Thu noon**), 10 |
| Fri | 13, 14 | 21, 16 | 24, 25, 26, full bench + tuning (everyone) |

Tasks 1–2 define the shared config, DB and events every track builds on. Everything else can proceed in parallel against those interfaces.

---

## Task 1: Project skeleton and configuration

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `autominds/__init__.py`, `autominds/config.py`, `config/models.yaml`, `config/factory.yaml`, `config/status.yaml`, `tests/__init__.py`, `tests/test_config.py`

**Interfaces:**
- Produces (in `autominds/config.py`):
  - `ProviderCfg(name: str, base_url: str, api_key_env: str|None=None, extra_headers: dict[str,str]={}, usage_accounting: bool=False)`; `api_key() -> str|None` reads the env var at call time.
  - `ModelCfg(key: str, provider: str, model_id: str, open_weight: bool, family: str, price_in_per_m: float=0.0, price_out_per_m: float=0.0, context: int=32768, json_mode: bool=True)`
  - `ModelsConfig(competition_mode: bool=True, providers: dict[str,ProviderCfg], models: dict[str,ModelCfg], roles: dict[str,list[str]])`
    - `resolve(model_key: str) -> tuple[ModelCfg, ProviderCfg]` raises `ModelNotAllowed` (closed model in competition mode) or `UnknownModel`.
    - `ladder(role: str) -> list[str]`: allowed keys only, in order.
  - `Limits`, `ClockCfg` with fields and defaults exactly as in Global Constraints.
  - `FactoryConfig(data_dir: Path=Path("data"), runs_dir: Path=Path("runs"), port: int=8100, hands: Literal["opencode","miniswe"]="opencode", push: bool=True, deny_patterns: list[str], intake_adapters: list[dict]=[], limits: Limits, clock: ClockCfg)`
  - `StatusCfg(enabled: bool=False, url: str="", method: str="POST", interval_s: int=180, headers: dict[str,str]={}, body_format: Literal["json","form"]="json", fields: dict[str,str])`
  - `AppConfig(models: ModelsConfig, factory: FactoryConfig, status: StatusCfg)`; `load_config(config_dir: Path=Path("config")) -> AppConfig`
- Roles used everywhere: `scout, standards, analyst, planner, developer, reviewer, qa, reporter, probe`.

- [ ] **Step 1: Write `pyproject.toml` and the three YAML files**
  - `pyproject.toml`: deps `fastapi, uvicorn[standard], httpx, pydantic>=2, pyyaml, jinja2, typer, pypdf, mini-swe-agent==2.4.6`; dev deps `pytest, respx, ruff`; console script `autominds = "autominds.cli:app"`.
  - `models.yaml`: providers `openrouter` and `opencode_zen`, and at least these models: `qwen3-coder` (qwen/qwen3-coder, family qwen), `deepseek-v3.2` (deepseek/deepseek-v3.2, family deepseek), `glm-4.7` (z-ai/glm-4.7, family glm), `gpt-oss-120b` (openai/gpt-oss-120b, family gpt-oss), `qwen3.5-flash` (qwen/qwen3.5-flash-02-23, **open_weight false**, family qwen). Prices come from OpenRouter `/api/v1/models`. Roles: developer `[qwen3-coder, deepseek-v3.2]`, reviewer `[glm-4.7, deepseek-v3.2]`, planner `[deepseek-v3.2, glm-4.7]`; the rest point at `gpt-oss-120b` first.
  - `deny_patterns` (regex): `\bsudo\b`, `rm\s+-rf\s+/(\s|$)`, `git\s+push\s+.*--force`, `\bmkfs\b`, `:\(\)\s*\{`, `curl[^|]*\|\s*(ba)?sh`.
  - `status.yaml`: `enabled: false`, with fields mirroring the organizers' example. The templates are written in Task 15; leave `fields: {}` here.
- [ ] **Step 2: Write failing tests** in `tests/test_config.py`:
```python
def test_load_config_reads_all_three_files(tmp_path): ...  # cfg.factory.port == 8100; cfg.factory.limits.max_fix_attempts == 3; cfg.factory.clock.freeze_at == "15:30"
def test_resolve_refuses_closed_model_in_competition_mode(): ...  # pytest.raises(ModelNotAllowed): cfg.models.resolve("qwen3.5-flash")
def test_resolve_allows_closed_model_when_competition_off(): ...  # returns (ModelCfg, ProviderCfg) with provider.base_url set
def test_ladder_skips_disallowed_models(): ...  # role ladder containing a closed model returns only open ones, order kept
def test_api_key_read_from_env_at_call_time(monkeypatch): ...  # set env after load → provider.api_key() returns it
```
- [ ] **Step 3: Run** `uv run pytest tests/test_config.py -v`. Expected: FAIL (import error).
- [ ] **Step 4: Implement `autominds/config.py`.** Load the YAML with `yaml.safe_load` and validate with the pydantic models. A model's `key` defaults to its dict key.
- [ ] **Step 5: Run** `uv run pytest tests/test_config.py -v`. Expected: 5 passed.
- [ ] **Step 6: Commit** `git add -A && git commit -m "chore: project skeleton and config loading"`

## Task 2: SQLite store and audit event bus

**Files:**
- Create: `autominds/db.py`, `autominds/events.py`, `tests/test_db.py`, `tests/test_events.py`, `tests/conftest.py`

**Interfaces:**
- Consumes: `FactoryConfig.data_dir`, `FactoryConfig.runs_dir`
- Produces:
  - `DB(path: Path)`, thread-safe: a connection per thread, WAL mode, rows returned as `dict`. Methods:
    - `insert(table: str, **cols) -> int`
    - `update(table: str, where: dict, **cols) -> int`
    - `query(sql: str, params: tuple|dict=()) -> list[dict]`
    - `one(sql, params=()) -> dict|None`
    - `execute(sql, params=()) -> None`
    - `migrate() -> None`
  - Tables (columns exactly):
    - `runs(id TEXT PK, created_at, status, repo_url, target_branch, problem, workdir, current_station, freeze_at, checkpoint_at, human_inputs INT DEFAULT 0, external_inputs INT DEFAULT 0, push_failing INT DEFAULT 0, error)`. Status is one of `created|running|paused|done|failed|aborted`.
    - `tasks(run_id, id INT, title, kind, goal, spec_json, status, attempts INT DEFAULT 0, review_rounds INT DEFAULT 0, model_key, branch, blocked_reason, merged_sha, PK(run_id,id))`. Status is one of `pending|developing|gating|reviewing|merged|blocked|skipped`.
    - `stations(id INTEGER PK, run_id, name, task_id, status, started_at, ended_at, detail)`
    - `events(id INTEGER PK, run_id, ts, actor, type, task_id, summary, payload_json)`
    - `llm_calls(id INTEGER PK, run_id, agent, task_id, model_key, provider, ts_start, latency_ms, prompt_tokens, completion_tokens, tokens_estimated INT, cost_usd REAL, provider_cost_usd REAL, status, error, stream INT, request_json, response_json)`
    - `tool_commands(id INTEGER PK, run_id, agent, task_id, ts, cmd, cwd, exit_code, duration_ms, timed_out INT, output_tail)`
    - `agent_state(run_id, agent, status, task_id, step, model_key, updated_at, PK(run_id,agent))`
    - `human_questions(id INTEGER PK, run_id, asked_by, question, options_json, default_answer, status, answer, asked_at, deadline, answered_at)`
    - `change_requests(id INTEGER PK, run_id, text, source, status, received_at, applied_at)`
    - `status_posts(id INTEGER PK, run_id, ts, url, payload_json, http_status, error)`
    - `test_runs(id INTEGER PK, run_id, task_id, phase, passed, failed, errors, skipped, total, failing_json, parsed_from, ts)`. Phase is one of `baseline|gate|final|hidden`.
    - `commits(id INTEGER PK, run_id, task_id, sha, message, branch, pushed INT, ts)`
    - `artifacts(run_id, name, path, kind, updated_at, PK(run_id,name))`
    - `bench_results(id INTEGER PK, problem, profile, run_id, hidden_passed, hidden_total, tokens, cost_usd, duration_s, ts)`
    - `probe_results(id INTEGER PK, model_key, check_name, score REAL, latency_ms, tokens, ts)`
  - `EventType(StrEnum)` with these values:

    | Group | Values |
    |---|---|
    | Run | `run.created`, `run.started`, `run.finished`, `run.failed` |
    | Station | `station.enter`, `station.exit` |
    | Tools and models | `llm.call`, `tool.command`, `tool.denied`, `hands.step`, `artifact.written` |
    | Task work | `task.status`, `gate.result`, `review.verdict`, `decision` |
    | Human and intake | `human.question`, `human.answer`, `human.timeout`, `change_request.received`, `change_request.applied`, `replan` |
    | Git | `git.commit`, `git.merge`, `git.push`, `git.push_failed` |
    | Ops | `status.post`, `checkpoint`, `clock.phase`, `retry`, `fallback`, `escalation`, `error`, `watchdog.restart` |

  - `EventBus(db: DB, runs_dir: Path)`
    - `emit(run_id: str, type: EventType|str, actor: str, summary: str, task_id: int|None=None, **payload) -> int`: inserts a row in `events` and appends one JSON line to `runs/<run_id>/events.jsonl`.
    - `set_agent(run_id, agent, status: Literal["idle","working","waiting"], step: str="", task_id=None, model_key=None) -> None`: upserts `agent_state`.
  - `now_iso() -> str` (UTC ISO-8601), used for every timestamp.
  - `tests/conftest.py` fixtures: `db` (tmp DB, migrated) and `bus` (on tmp runs dir).

- [ ] **Step 1: Write failing tests:**
```python
def test_migrate_creates_all_tables(db): ...  # set of table names ⊇ the 15 tables above
def test_insert_update_query_roundtrip(db): ...  # insert run → update status → one() returns status "running"
def test_db_usable_from_threads(db): ...  # 4 threads insert 50 events each → count == 200
def test_emit_writes_row_and_jsonl(bus, db, tmp_path): ...  # returned id matches row; events.jsonl last line has type "decision" and payload key "reason"
def test_set_agent_upserts(bus, db): ...  # two calls → one agent_state row with latest step
```
- [ ] **Step 2: Run** `uv run pytest tests/test_db.py tests/test_events.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `autominds/db.py`. The schema is a single `SCHEMA` SQL string run by `migrate()`. Use `sqlite3.connect(check_same_thread=False)` stored per thread in `threading.local`, with `PRAGMA journal_mode=WAL` and `busy_timeout=5000`.
- [ ] **Step 4: Implement** `autominds/events.py`. Write JSONL under a module-level `threading.Lock`.
- [ ] **Step 5: Run the tests.** Expected: 5 passed.
- [ ] **Step 6: Commit** `git commit -am "feat: sqlite store and audit event bus"` (add new files first).

## Task 3: Model Gateway

**Files:**
- Create: `autominds/gateway/__init__.py`, `autominds/gateway/core.py`, `autominds/gateway/routes.py`, `autominds/gateway/usage.py`, `tests/test_gateway.py`

**Interfaces:**
- Consumes: `ModelsConfig`, `DB`, `EventBus` (Tasks 1–2)
- Produces:
  - `AGENT_ROLE: dict[str,str]`: identity mapping for the 9 roles, plus `"bakeoff": "developer"`.
  - `Gateway(cfg: ModelsConfig, db: DB, bus: EventBus, http: httpx.Client|None=None, sleep=time.sleep)`:
    - `chat(run_id: str, agent: str, task_id: int|None, body: dict) -> dict`
    - `chat_stream(run_id: str, agent: str, task_id: int|None, body: dict) -> Iterator[bytes]`
    - `allowed_models() -> list[str]`
  - Model choice: `body["model"]` is a model **key**. If it is missing or `"auto"`, the gateway uses `cfg.ladder(AGENT_ROLE[agent])[0]`. Before forwarding, it replaces the key with `ModelCfg.model_id`, sets `Authorization: Bearer <key>`, adds `extra_headers`, and adds `"usage": {"include": true}` when `usage_accounting` is on.
  - Each `llm_calls` row records the call id. The gateway emits `llm.call` with `call_id`, `model_key`, tokens and cost.
  - Retry and fallback: on 429, 5xx, timeout or connection error, retry the same model 2 more times with `sleep(1)` then `sleep(3)`. After that, move to the next ladder model (emit `fallback`). Every attempt writes its own `llm_calls` row. For streams, fallback is allowed only before the first byte is yielded.
  - `usage.py`: `estimate_tokens(text: str) -> int` = `ceil(len(text)/4)`; `cost_usd(m: ModelCfg, prompt_tokens: int, completion_tokens: int) -> float`.
  - `router: APIRouter` with:
    - `POST /g/{run_id}/{agent}/{task_id}/v1/chat/completions` (`task_id` `-` means None). It streams when `body.stream` is true.
    - `GET /g/{run_id}/{agent}/{task_id}/v1/models`, returning the OpenAI-style list of allowed keys.
  - The router gets the gateway from `request.app.state.gateway`.

- [ ] **Step 1: Write failing tests** using `respx` against `https://openrouter.ai/api/v1/chat/completions`:
```python
def test_chat_records_usage_and_cost(gw, db): ...  # upstream usage 100/20, prices 1.0/2.0 → row prompt 100, completion 20, cost_usd == pytest.approx(0.00014); upstream saw model "qwen/qwen3-coder"
def test_openrouter_usage_accounting_flag_sent(gw): ...  # upstream request json has usage.include True; provider cost 0.0002 stored in provider_cost_usd
def test_closed_model_refused(gw_client, db): ...  # POST with model "qwen3.5-flash" → HTTP 403; llm_calls row status "error"
def test_retry_then_fallback_on_500(gw, db, bus): ...  # first model 500 x3, second 200 → 4 rows; events include "fallback"; sleep called with 1 then 3
def test_stream_passthrough_captures_usage(gw_client, db): ...  # client receives every upstream chunk incl. [DONE]; row tokens from final usage chunk; tokens_estimated 0
def test_stream_fallback_before_first_byte(gw_client, db, bus): ...  # first model stream returns 503 before any chunk → second model streams; event "fallback"
def test_stream_without_usage_estimates(gw_client, db): ...  # row tokens_estimated == 1 and completion_tokens == ceil(len(text)/4)
def test_path_tags_attribution(gw_client, db): ...  # POST /g/r1/developer/3/v1/chat/completions → row agent "developer", task_id 3
def test_models_endpoint_lists_allowed_only(gw_client): ...  # ids exclude "qwen3.5-flash"
```
- [ ] **Step 2: Run** `uv run pytest tests/test_gateway.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement `usage.py`**, then `core.py`, then `routes.py`.
  - Streaming: use `http.stream("POST", ...)` and yield raw lines. Parse each `data:` line to find the last chunk carrying `usage` and to collect the content text for estimates.
  - Store `request_json` and `response_json`. For streams, store the assembled text as `{"content": ...}`.
- [ ] **Step 4: Run the tests.** Expected: 8 passed.
- [ ] **Step 5: Commit** `git add -A && git commit -m "feat: model gateway with attribution, cost, retry and fallback"`

## Task 4: LLM client and prompt rendering

**Files:**
- Create: `autominds/llm.py`, `autominds/prompts.py`, `prompts/.gitkeep`, `tests/fakes.py`, `tests/test_llm.py`

**Interfaces:**
- Consumes: `Gateway.chat` (Task 3)
- Produces:
  - `LLM(gateway: Gateway, run_id: str, models: ModelsConfig)`:
    - `text(agent: str, messages: list[dict], task_id: int|None=None, model_key: str|None=None, max_tokens: int=4096, temperature: float=0.2) -> str`
    - `json(agent: str, messages: list[dict], schema: type[T], task_id=None, model_key=None, max_tokens: int=8192) -> T`
  - `LLM` emits its events through `gateway.bus`.
  - `LLMOutputError(Exception)`, carrying `.raw` and `.errors`
  - `extract_json(text: str) -> Any`: strips ``` fences, then parses the outermost `{...}` or `[...]` span. Raises `ValueError`.
  - `render(name: str, **vars) -> str`: Jinja2 `StrictUndefined` on `prompts/<name>.md`.
  - `tests/fakes.py`: `FakeLLM(script: dict[str, list[str|BaseModel]])`, with the same `text`/`json` signatures, popping responses per agent and recording calls in `.calls`.

**How `json` works:**
1. Send `response_format={"type":"json_object"}` when `ModelCfg.json_mode`.
2. If validation fails, append the assistant reply plus a user message with the pydantic errors, and retry once on the same model.
3. If that fails too, try once on the next ladder model and emit `escalation`.
4. Then raise `LLMOutputError`.

- [ ] **Step 1: Write failing tests:**
```python
def test_extract_json_handles_fences_and_prose(): ...  # "Sure!\n```json\n{\"a\":1}\n```" → {"a":1}; "x {\"a\":{\"b\":2}} y" → {"a":{"b":2}}
def test_extract_json_raises_on_garbage(): ...
def test_json_retries_once_with_validation_error(fake_gateway): ...  # 1st reply invalid, 2nd valid → result valid; 2nd request's last message mentions the failing field
def test_json_escalates_to_next_model_then_raises(fake_gateway, bus): ...  # 4 invalid replies → LLMOutputError; 3rd call used ladder[1]; "escalation" event emitted
def test_render_strict_undefined(tmp_path): ...  # missing var raises jinja2.UndefinedError
```
- [ ] **Step 2: Run** `uv run pytest tests/test_llm.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `llm.py`, `prompts.py` and `tests/fakes.py`. Create `fake_gateway` as a small stub class in the test file.
- [ ] **Step 4: Run the tests.** Expected: 5 passed.
- [ ] **Step 5: Commit** `git commit -m "feat: LLM client with JSON validation, retry and escalation"`

## Task 5: Shell runner and git operations

**Files:**
- Create: `autominds/workspace/__init__.py`, `autominds/workspace/shell.py`, `autominds/workspace/git.py`, `tests/test_shell.py`, `tests/test_git.py`

**Interfaces:**
- Consumes: `DB`, `EventBus`, `FactoryConfig.deny_patterns`
- Produces:
  - `CmdResult(exit_code: int, output: str, duration_ms: int, timed_out: bool)`
  - `CommandDenied(Exception)`
  - `Shell(db, bus, deny_patterns: list[str], default_timeout_s: int=900)`: `run(run_id: str, agent: str, cmd: str, cwd: Path, task_id: int|None=None, timeout_s: int|None=None, env: dict|None=None) -> CmdResult`
    - Runs `["bash","-c",cmd]` in a new process group, with stderr merged into stdout.
    - On timeout it kills the whole group and returns `exit_code=124, timed_out=True`.
    - It stores the last 20,000 chars in `output_tail` and emits `tool.command`.
    - A command matching the deny-list emits `tool.denied` and raises.
  - `ChangedFile(path: str, status: Literal["A","M","D","R"])`
  - `Git(shell: Shell, run_id: str, repo: Path, agent: str="git")`, with these methods:
    - `clone(url: str|None) -> None`: when url is None, runs `git init -b main` plus an empty initial commit.
    - `exclude(patterns: list[str]) -> None`: appends to `.git/info/exclude`.
    - `current_branch() -> str`
    - `checkout(branch: str) -> None`
    - `checkout_new(branch: str, base: str) -> None`: recreates the branch if it already exists.
    - `commit_all(message: str) -> str|None`
    - `merge_no_ff(branch: str, into: str, message: str) -> str`
    - `push(branch: str) -> bool`
    - `has_remote() -> bool`
    - `diff(base: str, head: str="HEAD") -> str`
    - `changed_files(base: str, head: str="HEAD") -> list[ChangedFile]`
    - `show_file(ref: str, path: str) -> str|None`
    - `reset_hard(ref: str="HEAD") -> None`
    - `head_sha() -> str`
  - All git commands pass `-c user.name="AutoMinds Factory" -c user.email=autominds@local`.
  - `push()` returns False on a non-zero exit or when there is no remote. On failure it emits `git.push_failed` and sets `runs.push_failing=1`; on success it sets 0 and emits `git.push`.

- [ ] **Step 1: Write failing tests:**
```python
def test_run_logs_tool_command(shell, db, tmp_path): ...  # "echo hi" → exit 0, output "hi\n", one tool_commands row
def test_denied_command_raises_and_logs(shell, bus): ...  # "sudo ls" → CommandDenied; event type "tool.denied"
def test_timeout_kills_process_group(shell, tmp_path): ...  # "sleep 30 & sleep 30" timeout 1 → timed_out True, exit 124, elapsed < 5s
def test_git_branch_commit_merge_roundtrip(git): ...  # init → branch autominds/task-1 → write file → commit_all → merge_no_ff into main → main log has merge commit; changed_files(main~1) shows status "A"
def test_commit_all_returns_none_when_clean(git): ...
def test_push_without_remote_returns_false_and_flags(git, db, bus): ...  # False; runs.push_failing == 1; event "git.push_failed"
def test_exclude_appends_patterns(git): ...  # .git/info/exclude contains ".autominds/"
```
- [ ] **Step 2: Run** `uv run pytest tests/test_shell.py tests/test_git.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `shell.py` with `subprocess.Popen(..., start_new_session=True)`, killing via `os.killpg`. Then implement `git.py` on top of `Shell`.
- [ ] **Step 4: Run the tests.** Expected: 7 passed.
- [ ] **Step 5: Commit** `git commit -m "feat: audited shell runner with deny-list and git operations"`

## Task 6: Stack detection and test-result parsing

**Files:**
- Create: `autominds/workspace/detect.py`, `autominds/workspace/testparse.py`, `tests/test_detect.py`, `tests/test_testparse.py`, `tests/fixtures/testoutput/` (pytest.txt, jest.txt, vitest.txt, mocha.txt, go.jsonl, junit.xml)

**Interfaces:**
- Produces:
  - `Commands(stack: str, install: str|None, test: str|None, lint: str|None, build: str|None, run: str|None, port: int|None, test_report: str|None)`. It is a pydantic model; `test_report` is a junit path relative to the repo.
  - `detect_commands(repo: Path) -> Commands`
  - `is_greenfield(repo: Path) -> bool`: True when no files exist other than README*, LICENSE*, .git*, docs/.
  - `TestResult(passed: int, failed: int, errors: int, skipped: int, total: int, failing: list[str], parsed_from: Literal["junit","pytest","jest","vitest","mocha","go","exit_code"], exit_code: int)`
  - `parse_test_output(output: str, exit_code: int, repo: Path|None=None, report_glob: str|None=None) -> TestResult`
    - JUnit XML first: every file matching `report_glob`, summed.
    - Then regex summaries: pytest `N passed`/`N failed`/`N error`; jest `Tests: ... total`; vitest `Tests  ... (N)`; mocha `N passing`/`N failing`; go `-json` action counts.
    - Fallback `exit_code`: total 1, failed 1 if exit≠0 else passed 1.

**Detection rules** (first match wins; record each in `stack`):

| Stack | Marker | Commands |
|---|---|---|
| `python` | pyproject.toml / requirements*.txt / setup.py | install `python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt` (or `-e '.[dev]'` / `-e .` when pyproject); test `.venv/bin/python -m pytest -q --junitxml=.autominds/junit.xml`; lint `.venv/bin/python -m ruff check .` only if ruff is configured |
| `node` | package.json | install `npm ci` if lockfile else `npm install`; test `npm test --silent -- --reporter=junit --outputFile=.autominds/junit.xml` when vitest is in deps, `npx jest --ci --reporters=default --reporters=jest-junit` (env `JEST_JUNIT_OUTPUT_DIR=.autominds`) when jest is, else `npm test --silent`; lint `npm run lint` if script exists; build `npm run build` if script exists; run `npm start` if script exists |
| `java-maven` | pom.xml | `./mvnw -q -B test` (report glob `target/surefire-reports/*.xml`); requires `mvnw` |
| `java-gradle` | build.gradle* | `./gradlew test` (glob `build/test-results/test/*.xml`) |
| `go` | go.mod | test `go test ./... -json` |
| `unknown` | none of the above | all None |

  - Port: from `EXPOSE` in Dockerfile, `ports:` in docker-compose, or `PORT=` in `.env.example`. Default 8000 for python, 3000 for node, 8080 for java and go.

- [ ] **Step 1: Write failing tests:**
```python
@pytest.mark.parametrize("fixture,expected", [("pytest.txt",(5,2,0)),("jest.txt",(3,1,0)),("vitest.txt",(4,1,0)),("mocha.txt",(3,1,0)),("go.jsonl",(2,1,0))])
def test_parse_summaries(fixture, expected): ...  # (passed, failed, errors)
def test_parse_junit_sums_files_and_lists_failing(tmp_path): ...  # two junit files → totals summed; failing contains "tests/test_a.py::test_x"
def test_exit_code_fallback(): ...  # unparseable output, exit 1 → failed 1, parsed_from "exit_code"
def test_detect_python_pytest(tmp_path): ...  # requirements.txt + tests/ → stack "python", "pytest" in test, port 8000
def test_detect_node_vitest(tmp_path): ...  # package.json with vitest devDependency + lockfile → install "npm ci", "junit" in test
def test_detect_unknown_has_no_test(tmp_path): ...
def test_is_greenfield(tmp_path): ...  # only README.md → True; plus src/app.py → False
```
- [ ] **Step 2: Run** `uv run pytest tests/test_detect.py tests/test_testparse.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `testparse.py` (`xml.etree.ElementTree` for JUnit; failing name = `classname::name`), then `detect.py`.
- [ ] **Step 4: Run the tests.** Expected: all pass.
- [ ] **Step 5: Commit** `git commit -m "feat: stack detection and multi-format test result parsing"`

## Task 7: Repo map, run context, Scout and Standards stations

**Files:**
- Create: `autominds/workspace/repomap.py`, `autominds/stations/__init__.py`, `autominds/stations/base.py`, `autominds/stations/scout.py`, `autominds/stations/standards.py`, `prompts/scout_summary.md`, `prompts/scout_commands.md`, `prompts/standards.md`, `prompts/default_standards.md`, `tests/fixtures/pyrepo/` (a tiny Flask-free Python package `calc/` with `add()`, `tests/test_calc.py` with 2 passing tests, `requirements.txt` containing `pytest`), `tests/test_repomap.py`, `tests/test_scout.py`, `tests/test_standards.py`

**Interfaces:**
- Consumes: `Shell`, `Git`, `detect_commands`, `parse_test_output`, `LLM` (or `FakeLLM`), `EventBus`, `DB`
- Produces:
  - `FileEntry(path: str, lang: str, lines: int, symbols: list[str])`
  - `RepoMap(files: list[FileEntry])` with `render(budget_chars: int=12000) -> str` and `relevant(terms: list[str], k: int=8) -> list[str]`
  - `build_repo_map(repo: Path, max_files: int=400) -> RepoMap`
    - It uses regex symbols per language: py `def`/`class`; js/ts `function`, `class`, `export const`; java `class` and method signatures; go `func`/`type`.
    - It skips `.git`, `node_modules`, `.venv`, `dist`, `build`, `target` and `.autominds`.
  - `RunContext` (dataclass in `stations/base.py`). Fields: `run_id, cfg: AppConfig, db, bus, shell, git, llm, human, workdir: Path, art_dir: Path, clock`. Methods:
    - `write_artifact(name: str, content: str|BaseModel) -> Path`: writes the file, upserts the `artifacts` row, and emits `artifact.written`.
    - `read_artifact(name: str) -> str`
    - `agent(name: str, status: str, step: str="", task_id=None, model_key=None) -> None`
    - (`human` and `clock` may be `None` until Tasks 13 and 15 land.)
  - `ScoutResult(commands: Commands, greenfield: bool, baseline: TestResult|None, repo_map: RepoMap)`
  - `run_scout(ctx: RunContext, repo_url: str|None) -> ScoutResult`, in this order:
    1. Clone into `ctx.workdir` and run `git.exclude([".autominds/", ".venv/", "node_modules/"])`.
    2. Detect commands. If `test` is None and the repo isn't greenfield, ask `LLM.json(agent="scout", schema=Commands)` using `scout_commands.md` (README head plus manifest heads).
    3. Run install, then the baseline test run. Insert a `test_runs` row with phase `baseline`.
    4. Build the repo map.
    5. Run `LLM.text(agent="scout")` with `scout_summary.md`, giving it the README (first 4000 chars), the tree (depth 3, at most 200 entries) and `repo_map.render()`.
    6. Write artifacts `context.md`, `commands.json`, `baseline.json` and `repo_map.json`.
  - `SkillDoc(topic: str, title: str, path: str)`, `StandardsResult(checklist: str, skills: list[SkillDoc])`
  - `run_standards(ctx: RunContext, docs: list[Path]) -> StandardsResult`
    - It reads `.md`/`.txt` directly and `.pdf` through `pypdf`.
    - LLM agent `standards` condenses the docs into at most 25 numbered rules. The result is cached at `data/standards-cache/<sha256 of contents>.md`.
    - With no docs, it uses `prompts/default_standards.md`.
    - Topics come from filename and heading keywords: `ui|brand|frontend` → `ui`; `api|rest|backend` → `api`; `test` → `testing`; otherwise `general`.
    - It writes `standards_checklist.md` and `skills_index.json`.

- [ ] **Step 1: Write failing tests:**
```python
def test_repomap_finds_python_symbols(): ...  # fixture pyrepo → entry "calc/ops.py" has "add"
def test_repomap_relevant_ranks_by_terms(): ...  # relevant(["add"]) first item == "calc/ops.py"
def test_scout_on_python_fixture(ctx_factory): ...  # FakeLLM summary "ctx" → commands.stack "python"; baseline.passed == 2; artifacts context.md/commands.json/baseline.json exist; test_runs row phase "baseline"
def test_scout_asks_llm_when_no_test_command(ctx_factory): ...  # repo with only main.sh + README → FakeLLM Commands(test="bash test.sh") used
def test_scout_empty_repo_is_greenfield(ctx_factory): ...  # repo_url None → greenfield True, baseline None
def test_standards_condenses_and_caches(ctx_factory): ...  # 2 runs with same doc → FakeLLM called once; skills topic "ui" for "brand-guidelines.md"
def test_standards_default_without_docs(ctx_factory): ...  # checklist text equals default_standards.md
```
- [ ] **Step 2: Run** `uv run pytest tests/test_repomap.py tests/test_scout.py tests/test_standards.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `repomap.py`, `stations/base.py`, `scout.py`, `standards.py` and the four prompts. `ctx_factory` (conftest) builds a `RunContext` over a tmp copy of a fixture repo, with `FakeLLM`.
- [ ] **Step 4: Run the tests.** Expected: all pass.
- [ ] **Step 5: Commit** `git commit -m "feat: repo map, run context, scout and standards stations"`

## Task 8: Analyst and Planner stations

**Files:**
- Create: `autominds/artifacts.py`, `autominds/stations/analyst.py`, `autominds/stations/planner.py`, `prompts/analyst.md`, `prompts/analyst_change.md`, `prompts/planner.md`, `prompts/replan.md`, `tests/test_analyst.py`, `tests/test_planner.py`

**Interfaces:**
- Consumes: `RunContext`, `RepoMap`, `Limits`, `LLM.json`
- Produces (pydantic models in `autominds/artifacts.py`):
  - `AcceptanceCriterion(id: str, text: str, status: Literal["active","added","changed","removed"]="active")`. Ids look like `AC-1`.
  - `ContractItem(id: str, kind: Literal["route","symbol","file","cli_flag","field","response_shape","other"], value: str, detail: str="", ac: list[str]=[])`. Ids look like `C-1`. `value` is copied verbatim from the problem.
  - `Ambiguity(question: str, blocking: bool, default: str, options: list[str]=[])`
  - `Spec(version: int=1, summary: str, acceptance: list[AcceptanceCriterion], contract: list[ContractItem], assumptions: list[str], ambiguities: list[Ambiguity], out_of_scope: list[str]=[])`; `active_acs() -> list[AcceptanceCriterion]`; `to_markdown() -> str`
  - `PlanTask(id: int, title: str, kind: Literal["scaffold","feature","test","deploy","fix"], goal: str, acceptance: list[str], contract_items: list[str], files: list[str], new_files: list[str]=[], tests_to_add: list[str], depends_on: list[int]=[])`
  - `Plan(version: int=1, tasks: list[PlanTask])`; `to_markdown() -> str`
- Analyst functions:
  - `run_analyst(ctx, problem: str, context_md: str) -> Spec`
    - For each ambiguity with `blocking=True`, if `ctx.human` exists, call `ctx.human.ask(run_id, "analyst", q.question, q.options, q.default)`. Without `ctx.human`, use the default. Either way, record `"<question> → <answer>"` in `assumptions` and emit `decision`.
    - Writes `spec.md`, `spec.json` and `contract.json`.
  - `update_spec(ctx, spec: Spec, change_request: str) -> Spec`: version+1; criteria are marked added, changed or removed.
- Planner functions:
  - `validate_plan(plan: Plan, spec: Spec, repo: Path, limits: Limits, greenfield: bool, done_ids: set[int]=set()) -> list[str]`. It returns human-readable errors for:
    - a task count outside `[plan_min_tasks, plan_max_tasks]`
    - ids that are not unique or not ascending
    - a `depends_on` that does not reference an earlier id
    - a path in `files` that does not exist, unless it is in `new_files` or greenfield
    - an active AC not covered by any task
    - a contract item not assigned to any task
    - greenfield with task 1 `kind != "scaffold"`
  - `run_planner(ctx, spec: Spec, context_md: str, repo_map: RepoMap, greenfield: bool) -> Plan`
    - It calls `LLM.json(agent="planner", schema=Plan)`.
    - If `validate_plan` returns errors, it re-asks with the error list, up to 2 times, then raises `PlanInvalid(errors)`.
    - It inserts `tasks` rows (status `pending`) and writes `plan.json` and `plan.md`.
    - The prompt instructs it to put tasks that deliver contract items first.
  - `replan(ctx, old: Spec, new: Spec, plan: Plan, done_ids: set[int]) -> Plan`
    - Done tasks are kept unchanged, and new task ids continue after the max id.
    - It writes `plan.json` (v+1) and `plan_diff.md` and emits `replan` with `before`/`after` title lists.

- [ ] **Step 1: Write failing tests:**
```python
def test_analyst_writes_spec_and_contract(ctx_factory): ...  # FakeLLM Spec with C-1 route "/api/todos" → contract.json contains "/api/todos"; spec.md contains "AC-1"
def test_analyst_blocking_ambiguity_uses_human_default(ctx_factory): ...  # fake human returns default "sqlite" → assumptions contains "→ sqlite"; event "decision"
@pytest.mark.parametrize("mutation,needle", [("missing_file","does not exist"),("uncovered_ac","AC-2"),("unassigned_contract","C-1"),("forward_dep","depends on"),("greenfield_no_scaffold","scaffold")])
def test_validate_plan_errors(mutation, needle, tmp_path): ...  # any(needle in e for e in errors)
def test_planner_retries_with_errors_then_succeeds(ctx_factory): ...  # 1st plan invalid, 2nd valid → tasks rows == len(plan.tasks); 2nd planner prompt contains the 1st error text
def test_replan_keeps_done_tasks_and_appends(ctx_factory): ...  # done {1,2}, new plan returned → ids 1,2 unchanged, new ids start at 4 when max was 3; event "replan"
```
- [ ] **Step 2: Run** `uv run pytest tests/test_analyst.py tests/test_planner.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `artifacts.py`, `analyst.py`, `planner.py` and the prompts. Each prompt states the JSON schema (from `Model.model_json_schema()`) and the rules (verbatim contract values, numbered ACs, contract-first ordering).
- [ ] **Step 4: Run the tests.** Expected: all pass.
- [ ] **Step 5: Commit** `git commit -m "feat: analyst (spec + contract) and planner with deterministic validation"`

## Task 9: Hands — task brief, OpenCode and mini-swe-agent adapters

**Files:**
- Create: `autominds/hands/__init__.py`, `autominds/hands/base.py`, `autominds/hands/brief.py`, `autominds/hands/opencode.py`, `autominds/hands/miniswe.py`, `autominds/hands/miniswe_runner.py`, `prompts/developer_brief.md`, `tests/fixtures/fake_opencode.py`, `tests/test_brief.py`, `tests/test_hands.py`

**Interfaces:**
- Consumes: `PlanTask`, `Spec`, `ContractItem`, `RepoMap`, `EventBus`, `ModelsConfig`, `SkillDoc`
- Produces:
  - `TaskBrief(run_id: str, task_id: int, title: str, goal: str, acceptance: list[str], contract: list[ContractItem], files: dict[str,str], repo_map_excerpt: str, standards_rules: list[str], skills: list[SkillDoc], test_cmd: str|None, failure: str|None, review_items: list[str])`; `render() -> str` (through `prompts/developer_brief.md`).
  - `build_brief(ctx: RunContext, task: PlanTask, spec: Spec, repo_map: RepoMap, failure: str|None=None, review_items: list[str]=[]) -> TaskBrief`
    - Each file is trimmed to 400 lines, and all files together to a 40,000-char budget, in `task.files` order.
    - The repo-map excerpt is `relevant(task terms)`.
    - `failure` keeps only its last 6,000 chars.
    - It includes the top 10 standards rules and the skills whose topic matches the task's kind or title words.
  - `HandsResult(ok: bool, summary: str, steps: int, transcript_path: Path, error: str|None=None)`
  - `Hands(Protocol)` with `name: str` and `run(self, brief: TaskBrief, workdir: Path, model_key: str, gateway_url: str, timeout_s: int, attempt: int) -> HandsResult`
  - `OpenCodeHands(bus: EventBus, runs_dir: Path, models: ModelsConfig, data_dir: Path, command: list[str]=["npx","-y","opencode-ai@1.19.6"])`
    - Writes `runs/<run>/hands/opencode.json`. It defines provider `autominds` with `npm: "@ai-sdk/openai-compatible"`, `baseURL: f"{gateway_url}/g/{run}/developer/{task}/v1"`, `apiKey: "local"`, and every allowed model key as a model.
    - The same file sets the permissions: bash `*` allow; `git push*`, `git commit*`, `git checkout*`, `git reset*` and `sudo *` deny; edit allow. It also sets `autoupdate: false` and `share: "disabled"`.
    - Environment: `OPENCODE_CONFIG`, `HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME` (all under `runs/<run>/hands/home`) and `XDG_CACHE_HOME=data/opencode-cache`.
    - It installs the skills as `home/.claude/skills/<topic>-<n>/SKILL.md`, with `name`/`description` frontmatter.
    - Command: `run --pure --auto -m autominds/<model_key> --format json --title task-<n> --dir <workdir> <brief.render()>`.
    - Each stdout JSON line is saved to `runs/<run>/hands/task-<n>-<attempt>.jsonl`. Each `text`/`tool_use`/`step_finish` event becomes a `hands.step` event, with the summary trimmed to 300 chars. Each one also calls `bus.set_agent(run, "developer", "working", step=<summary>, task_id=n, model_key=model_key)`, so the Observability page shows what the developer is doing right now.
    - `ok` = exit 0 and not timed out. On timeout it kills the process group.
  - `MiniSweHands(bus, runs_dir, models, python: str=sys.executable)`
    - Writes the brief JSON and runs `python -m autominds.hands.miniswe_runner <brief.json> <out.traj.json>` with `HOME` isolated.
    - The runner builds `LitellmModel(model_name=f"openai/{model_key}", model_kwargs={"api_base": <gateway base>, "api_key": "local"}, cost_tracking="ignore_errors")`, `LocalEnvironment(cwd=workdir)` and `DefaultAgent(model, env, step_limit=40, wall_time_limit_seconds=timeout_s, output_path=traj, **templates from minisweagent/config/default.yaml)`, then `agent.run(brief_text)`.
  - `make_hands(name: Literal["opencode","miniswe"], bus, cfg: AppConfig) -> Hands`

- [ ] **Step 1: Write failing tests.** `fake_opencode.py` prints 3 JSON events, writes `hello.txt` into `--dir`, and dumps its env and argv to a file.
```python
def test_brief_trims_files_and_failure(ctx_factory): ...  # 1000-line file → 400 lines in brief; failure of 10k chars → last 6000 kept
def test_brief_includes_matching_skills(ctx_factory): ...  # task title "Add login page UI" + skill topic "ui" → skill in brief
def test_opencode_config_outside_repo_and_isolated_env(tmp_path, bus): ...  # opencode.json under runs/<run>/hands; HOME != real home; XDG_CACHE_HOME == data/opencode-cache; workdir has no opencode.json
def test_opencode_events_and_transcript(tmp_path, bus, db): ...  # 3 hands.step events; transcript file has 3 lines; result.ok True; hello.txt exists in workdir
def test_opencode_timeout_returns_not_ok(tmp_path, bus): ...  # fake sleeps 10s, timeout 1 → ok False, error contains "timeout"
def test_opencode_permissions_deny_git_commit(tmp_path, bus): ...  # written config permission.bash["git commit*"] == "deny"
```
- [ ] **Step 2: Run** `uv run pytest tests/test_brief.py tests/test_hands.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `base.py`, `brief.py`, `opencode.py`, `miniswe.py`, `miniswe_runner.py` and `developer_brief.md`.
  - The brief prompt tells the agent four things: implement only this task, add or update tests for its ACs, run the test command, and never touch git.
- [ ] **Step 4: Run the tests.** Expected: all pass.
- [ ] **Step 5: Smoke test against the real gateway.** Requires Task 3 and `OPENROUTER_API_KEY`.
  - Run: `uv run python -m autominds.hands.smoke --hands opencode --model qwen3-coder`. This small module starts the app on a free port, runs one brief ("create hello.py that prints hello and a pytest test for it") in a tmp git repo, and prints the result plus the `llm_calls` count.
  - Expected: `ok=True`, `hello.py` exists, and `llm_calls > 0` with agent `developer`.
- [ ] **Step 6: Commit** `git commit -m "feat: task brief and OpenCode / mini-swe-agent hands adapters"`

## Task 10: Gate station

**Files:**
- Create: `autominds/workspace/testdiff.py`, `autominds/stations/gate.py`, `tests/test_testdiff.py`, `tests/test_gate.py`

**Interfaces:**
- Consumes: `Shell`, `Git`, `Commands`, `parse_test_output`, `TestResult`, `PlanTask`, `Spec`, `Limits`
- Produces:
  - Helpers in `testdiff.py`:
    - `is_test_file(path: str) -> bool`: matches `test_*.py`, `*_test.py`, `*.test.[jt]sx?`, `*.spec.[jt]sx?`, `src/test/**`, `*_test.go`, and anything under `tests?/` or `__tests__/`.
    - `count_test_defs(text: str, path: str) -> int`: counts `def test_`, `it(`, `test(`, `@Test` and `func Test`.
    - `find_skip_markers(text: str) -> list[str]`: finds `@pytest.mark.skip`, `pytest.skip(`, `.skip(`, `xit(`, `xdescribe(`, `@Disabled`, `@Ignore` and `t.Skip(`.
  - `TestChanges(deleted: list[str], removed_defs: dict[str,int], skipped_added: list[str], modified_existing: list[str])`
  - `analyze_test_changes(git: Git, base_ref: str) -> TestChanges`
  - `check_contract(repo: Path, items: list[ContractItem]) -> list[str]`, returning the ids of missing items:
    - `file`: the path exists.
    - Every other kind: `git grep -F -- <value>` finds it in a non-test file.
  - `GateResult(passed: bool, reasons: list[str], tests: TestResult|None, new_failures: list[str], tests_added: int, test_changes: TestChanges, contract_missing: list[str], diff_lines: int, secrets: list[str], lint_ok: bool|None, build_ok: bool|None, failure_text: str)`
  - `run_gate(ctx: RunContext, task: PlanTask, spec: Spec, commands: Commands, base_ref: str, before: TestResult|None, baseline: TestResult|None) -> GateResult`
    - Runs install (only when a manifest changed versus base), then build, lint and test, all through `Shell` with agent `gate`.
    - Writes a `test_runs` row with phase `gate` and the artifact `gate_<task>.json`, and emits `gate.result`.

**Fail reasons** (each is one string in `reasons`):
- the build failed
- the test command timed out
- there is no test command
- `new_failures = set(tests.failing) - set(baseline.failing)` is not empty
- tests failed but the failing list is unknown (`parsed_from == "exit_code"` and exit≠0)
- a deleted test file existed at base
- `removed_defs` is not empty
- `skipped_added` is not empty
- `contract_missing` is not empty, for this task's `contract_items` only
- `tests_added <= 0` and `task.kind in {"feature","fix","test","scaffold"}`, where `tests_added = tests.total - before.total` (or `tests.total` when `before` is None)
- `diff_lines > limits.max_diff_lines`
- secrets were found: regexes for `AKIA[0-9A-Z]{16}`, `-----BEGIN (RSA|EC|OPENSSH) PRIVATE KEY-----`, `sk-[A-Za-z0-9]{32,}`, `ghp_[A-Za-z0-9]{36}`

Lint failures are **not** fail reasons. They are recorded, and the Reviewer gets them. `modified_existing` is not a fail reason either; the Reviewer must approve each one (Task 11).

`failure_text` holds the reasons, then the first 20 failing test names, then the last 6,000 chars of test output.

- [ ] **Step 1: Write failing tests.** They use `tests/fixtures/pyrepo` copied into tmp, with a `Git` and the real `Shell`:
```python
def test_gate_passes_good_change(gate_env): ...  # add calc.mul + test_mul → passed True, tests_added == 1
def test_gate_fails_on_new_failure(gate_env): ...  # break add() → passed False; "tests/test_calc.py::test_add" in new_failures
def test_gate_ignores_baseline_failures(gate_env): ...  # baseline already failing test_x; still failing → not in new_failures
def test_gate_fails_on_deleted_test(gate_env): ...  # git rm tests/test_calc.py → reason mentions "deleted"
def test_gate_fails_on_added_skip(gate_env): ...  # add @pytest.mark.skip → reason mentions "skip"
def test_gate_fails_on_missing_contract(gate_env): ...  # task contract C-1 symbol "divide" absent → contract_missing == ["C-1"]
def test_gate_requires_new_tests_for_feature(gate_env): ...  # code change without test → reason mentions "no new tests"
def test_gate_lists_modified_existing_tests_without_failing(gate_env): ...  # edit assertion message in existing test → modified_existing == ["tests/test_calc.py"], passed True
def test_gate_reports_test_timeout(gate_env): ...  # commands.test "sleep 30", timeout 1 → reason "test command timed out", returns within 5s
def test_gate_no_test_command(gate_env): ...  # commands.test None → passed False, reason "no test command"
def test_secret_scan(gate_env): ...  # add file with "AKIA" + 16 caps → secrets non-empty, passed False
```
- [ ] **Step 2: Run** `uv run pytest tests/test_testdiff.py tests/test_gate.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `testdiff.py`, then `gate.py`.
- [ ] **Step 4: Run the tests.** Expected: all pass.
- [ ] **Step 5: Commit** `git commit -m "feat: deterministic gate with baseline compare, test-change rule, contract check"`

## Task 11: Reviewer and Merge stations

**Files:**
- Create: `autominds/stations/reviewer.py`, `autominds/stations/merge.py`, `prompts/reviewer.md`, `tests/test_reviewer.py`, `tests/test_merge.py`
- Modify: `autominds/artifacts.py` (add the review models)

**Interfaces:**
- Consumes: `GateResult`, `PlanTask`, `Spec`, `Git`, `ModelsConfig`, `LLM.json`
- Produces:
  - Review models:
    - `ReviewItem(severity: Literal["must","should"], file: str|None=None, text: str)`
    - `TestModApproval(file: str, approved: bool, ac: str|None=None, reason: str="")`
    - `Review(verdict: Literal["approve","changes_requested"], items: list[ReviewItem], test_modifications: list[TestModApproval], summary: str)`
  - `pick_reviewer_model(models: ModelsConfig, developer_model_key: str) -> str`: the first key in the `reviewer` ladder whose `family` differs from the developer's family. Otherwise it uses the first key that differs from `developer_model_key`, and otherwise `ladder[0]`. Each fallback emits nothing, because the caller logs the decision.
  - `run_reviewer(ctx, task: PlanTask, spec: Spec, diff: str, gate: GateResult, checklist: str, developer_model_key: str, round_no: int) -> Review`
    - The diff is trimmed to 30,000 chars. The prompt includes the task's ACs, its contract items, the checklist, the lint output and `gate.test_changes.modified_existing`.
    - **Post-rules, applied in code:**
      - Every file in `modified_existing` needs a `TestModApproval` with `approved=True` and an `ac` that is active in `spec`. Otherwise the code adds a `must` item and forces `changes_requested`.
      - If `items` holds only `should` items, the verdict becomes `approve`.
    - Writes `review_<task>_<round>.json` and emits `review.verdict`.
  - Note: the spec has the developer cite an `AC-n` for each modified test. Here the citation is checked where it can be enforced: the Gate lists the modified tests, and the Reviewer must approve each one with an active `AC-n`.
  - `COMMIT_TYPE = {"scaffold":"chore","feature":"feat","test":"test","deploy":"build","fix":"fix"}`
  - `run_merge(ctx, task: PlanTask, target_branch: str) -> str`
    1. On the task branch: `commit_all(f"{type}(task-{id}): {title}\n\n{goal}\n\nRefs: {', '.join(task.acceptance)}")`.
    2. `merge_no_ff(task_branch, target, f"merge: task-{id} {title}")`.
    3. When `cfg.factory.push`, push the target.
    4. Insert `commits` rows for the task commit and the merge commit, with `pushed` set.
    5. Set `tasks.status='merged'` and `merged_sha`, and emit `git.commit` and `git.merge`.
    6. Return the merge sha.

- [ ] **Step 1: Write failing tests:**
```python
def test_reviewer_forces_changes_on_uncited_test_mod(ctx_factory): ...  # FakeLLM approve without TestModApproval; gate modified_existing ["tests/test_calc.py"] → verdict "changes_requested"
def test_reviewer_should_only_becomes_approve(ctx_factory): ...
def test_pick_reviewer_model_prefers_other_family(): ...  # developer qwen3-coder(qwen) → "glm-4.7"
def test_pick_reviewer_model_fallback_same_family(): ...  # all reviewer models qwen → returns a key != developer key
def test_merge_creates_no_ff_merge_and_commit_rows(ctx_factory): ...  # target log first-parent has "merge: task-1"; commits rows == 2; tasks.status "merged"
def test_merge_without_remote_continues(ctx_factory, db): ...  # push False → no exception; runs.push_failing == 1; commits.pushed == 0
```
- [ ] **Step 2: Run** `uv run pytest tests/test_reviewer.py tests/test_merge.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `reviewer.py`, `merge.py` and `reviewer.md`.
- [ ] **Step 4: Run the tests.** Expected: all pass.
- [ ] **Step 5: Commit** `git commit -m "feat: cross-model reviewer with test-modification rule, and merge station"`

## Task 12: Orchestrator — run lifecycle, task loop, escalation, resume

**Files:**
- Create: `autominds/orchestrator.py`, `tests/fakes_hands.py`, `tests/test_orchestrator.py`

**Interfaces:**
- Consumes: everything in Tasks 2–11. Uses `ctx.human` and `ctx.clock` when present (Tasks 13 and 15), and calls the `run_final_qa`/`run_deploy`/`run_report` hooks when importable (Task 14). Until then they are no-ops behind `_optional(...)`.
- Produces:
  - `Orchestrator(cfg: AppConfig, db: DB, bus: EventBus, gateway: Gateway, hands: Hands, gateway_url: str, llm_factory: Callable[[str], LLM]|None=None, now: Callable[[], datetime]=...)`. Methods:
    - `create_run(problem: str, repo_url: str|None, target_branch: str="main", standards_docs: list[Path]=[], freeze_at: str|None=None, checkpoint_at: str|None=None) -> str`: run id `r-YYYYMMDD-HHMMSS-<4 hex>`. Copies the docs into `runs/<id>/inputs/`.
    - `start(run_id: str) -> threading.Thread`
    - `resume(run_id: str) -> threading.Thread`
    - `pause(run_id: str) -> None`, `abort(run_id: str) -> None`: flags checked at every step boundary.
    - `wait(run_id: str, timeout_s: float|None=None) -> str` (returns the final status)
  - `_station(ctx, name: str, fn, task_id=None)`: a context helper. It inserts a `stations` row, emits `station.enter`/`station.exit`, and sets `runs.current_station` and the agent state. It **skips** the step when a `done` row already exists for `(run, name, task_id)` and reloads that station's artifact. That makes resume possible.
  - `tests/fakes_hands.py`: `FakeHands(script: dict[tuple[int,int], dict[str,str]])` writes the scripted files for `(task_id, attempt)` and returns ok. A missing entry returns `ok=False`.

**Run sequence (`_run`):**
1. `run.started`.
2. Stations: scout → standards → analyst → planner.
3. Task loop.
4. `final_qa` → `deploy` → `report`.
5. Status `done`. Any uncaught exception gives status `failed`, `runs.error` set, and a `run.failed` event with the traceback tail.

**Task loop**, in plan order:
- A task whose `depends_on` includes a blocked or skipped task is deferred.
- After the first pass, every blocked task is retried once. When it gets this retry, `failure` holds its last failure text, and the brief also gets `context.md`. Deferred tasks whose dependencies became merged then run. The rest become `skipped`, with event `decision` and reason `"dependency <id> blocked"`.

**`_do_task(ctx, task)`:**
- **Model choice:** the model is `ladder("developer")[0]` until `attempts == max_fix_attempts`. Then it escalates once to `ladder[1]` (event `escalation` with `from`/`to`) for one more attempt.
- **Branch:** the first attempt runs `checkout_new(f"autominds/task-{id}", target)`. Later attempts stay on that branch, which keeps the previous edits.
- **Each attempt:**
  1. Set status `developing` and run `hands.run(...)`.
  2. If `ok=False`, that counts as a failed attempt, with `failure = result.error`.
  3. Status `gating`, then `run_gate`. If it fails: `failure = gate.failure_text`, `attempts += 1`, continue.
  4. Status `reviewing`, then `run_reviewer`. On `changes_requested` with `review_rounds < max_review_rounds`: `review_items = [i.text for i in items]`, `review_rounds += 1`, continue (the gate runs again).
  5. Once `review_rounds` reaches the limit and the gate passes: merge anyway and emit `decision` `"merged with open review items"`, listing them.
  6. Merge, then return.
- **Out of attempts:** status `blocked`, `blocked_reason` = the first reason line, then `checkout(target)` and leave the task branch as it is.

**Token budget:**
- `_budget_check(ctx)` runs at every step boundary and sums the run's `llm_calls` tokens.
- At ≥80% of `run_token_budget` it emits `decision` "budget 80% used" (once).
- At ≥100% it disables escalation and coverage tasks (`decision` "budget exhausted"). Tasks still run on ladder[0].

**Resume:**
- Any task in `developing|gating|reviewing` has its station rows marked `failed`, then `git.reset_hard()`, `checkout(target)` and `checkout_new(task branch, target)`. The task's `attempts` value is kept.
- Merged tasks are never re-run.
- Stations marked `done` are skipped.

- [ ] **Step 1: Write failing tests.** They use `FakeLLM`, `FakeHands`, the `pyrepo` fixture, and a local bare remote to check pushes.
```python
def test_happy_path_two_tasks(orch_env): ...  # status "done"; tasks all "merged"; commits rows 4; bare remote main has both merges
def test_gate_failure_then_fix(orch_env): ...  # attempt0 breaks add(), attempt1 fixes → merged; attempts == 1; event "gate.result" twice
def test_escalation_after_max_attempts(orch_env): ...  # attempts 0-2 fail, 3 passes → event "escalation" from ladder[0] to ladder[1]; merged
def test_blocked_task_defers_dependents_and_skips(orch_env): ...  # task1 always fails, task2 depends on 1 → task1 "blocked", task2 "skipped"; run still "done"
def test_review_loop_then_merge_with_open_items(orch_env): ...  # reviewer always changes_requested(must) → merged after 2 rounds; decision "merged with open review items"
def test_resume_after_crash_mid_task(orch_env): ...  # raise in hands on task2 attempt0 via flag → run "failed"; clear flag; resume → task1 not re-merged (commits for task1 still 2), task2 merged
def test_station_exception_marks_run_failed(orch_env): ...  # FakeLLM raises LLMOutputError in analyst → run "failed"; runs.error set; event "run.failed"
def test_abort_stops_between_tasks(orch_env): ...
def test_budget_exhausted_disables_escalation(orch_env): ...  # run_token_budget tiny → no "escalation" event; decision "budget exhausted"
```
- [ ] **Step 2: Run** `uv run pytest tests/test_orchestrator.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `orchestrator.py`. Each run gets its own `RunContext`, built with `workdir = runs/<id>/repo` and `art_dir = runs/<id>/artifacts`.
- [ ] **Step 4: Run the tests.** Expected: all pass. Then run the full suite: `uv run pytest -q`.
- [ ] **Step 5: Commit** `git commit -m "feat: orchestrator state machine with fix loop, escalation, blocking and resume"`

## Task 13: Change requests, intake adapters and the human broker

**Files:**
- Create: `autominds/human.py`, `autominds/intake.py`, `tests/test_human.py`, `tests/test_intake.py`
- Modify: `autominds/orchestrator.py` (inbox hook; wire `ctx.human`)

**Interfaces:**
- Produces:
  - `HumanBroker(db, bus, default_timeout_s: int, sleep=time.sleep, now=time.monotonic)`
    - `ask(run_id, asked_by: str, question: str, options: list[str], default: str, timeout_s: int|None=None) -> str`
      - It inserts an `open` question, emits `human.question` and sets the agent state to `waiting`.
      - It polls once a second. If answered: emit `human.answer`, increment `runs.human_inputs`, return the answer.
      - At the deadline: status `timed_out`, emit `human.timeout`, return `default`. A timeout does not increment the count.
    - `answer(question_id: int, answer: str) -> None`
  - In `intake.py`:
    - `submit_change_request(db, bus, run_id: str, text: str, source: Literal["portal","api","adapter"]) -> int`: increments `runs.external_inputs` and emits `change_request.received`.
    - `pending_change_requests(db, run_id) -> list[dict]`
    - `PollUrlAdapter(url: str, http: httpx.Client)`: `poll() -> list[str]` returns the new non-empty bodies (deduped by sha256).
    - `WatchFileAdapter(path: Path)`: `poll() -> list[str]` returns the content when its mtime changes and it is non-empty.
    - `IntakeRunner(adapters, db, bus, run_id, interval_s=30)`: a daemon thread.
  - `Orchestrator._apply_change_requests(ctx) -> bool`, called before each station and between tasks:
    1. `update_spec`, then `replan` with `done_ids` = merged ids.
    2. Insert new `tasks` rows, mark the change request `applied`, and emit `change_request.applied`.
    3. Returns True when a change request was applied.

- [ ] **Step 1: Write failing tests:**
```python
def test_ask_returns_answer_from_other_thread(db, bus): ...  # thread answers after 0.2s → returned; runs.human_inputs == 1
def test_ask_times_out_to_default(db, bus): ...  # fake now advancing → returns default; status "timed_out"; human_inputs == 0; event "human.timeout"
def test_submit_change_request_counts_external(db, bus): ...  # external_inputs == 1; human_inputs == 0
def test_poll_url_adapter_dedupes(respx_mock): ...  # same body twice → returned once
def test_orchestrator_applies_cr_between_tasks(orch_env): ...  # CR submitted after task1 merged → spec v2, plan v2 has new task 3, task 3 merged; event "replan"
```
- [ ] **Step 2: Run** `uv run pytest tests/test_human.py tests/test_intake.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `human.py` and `intake.py`, then the orchestrator hook. Start `IntakeRunner` per run from `cfg.factory.intake_adapters` (`{"type":"poll_url","url":...}` | `{"type":"watch_file","path":...}`).
- [ ] **Step 4: Run the tests.** Expected: all pass, and `uv run pytest -q` is green.
- [ ] **Step 5: Commit** `git commit -m "feat: change-request intake, replanning hook and human question broker"`

## Task 14: Final QA, Deployer and Reporter stations

**Files:**
- Create: `autominds/stations/qa.py`, `autominds/stations/deployer.py`, `autominds/stations/reporter.py`, `prompts/qa.md`, `prompts/reporter.md`, `tests/fixtures/webapp/` (a `server.py` using `http.server` on `$PORT`, plus a `Procfile`-free README), `tests/test_qa.py`, `tests/test_deployer.py`, `tests/test_reporter.py`
- Modify: `autominds/orchestrator.py` (replace the `_optional` no-ops)

**Interfaces:**
- Produces:
  - `AcceptanceRow(ac: str, covered_by: list[str], status: Literal["covered","uncovered"])`, `Acceptance(rows: list[AcceptanceRow], full_suite: TestResult)`
  - `run_final_qa(ctx, spec: Spec, commands: Commands, target_branch: str) -> Acceptance`
    - Checks out the target, runs the full suite (`test_runs` phase `final`) and lists the test names from the test files.
    - `LLM.json(agent="qa")` maps ACs to test names. It writes `acceptance.json`.
    - The orchestrator adds **one** `kind="test"` task covering all uncovered ACs, and only while the clock phase is `normal`.
  - `DeployResult(method: Literal["compose","dockerfile","run_cmd","none"], url: str|None, healthy: bool, detail: str)`
  - `run_deploy(ctx, commands: Commands) -> DeployResult`, trying in this order:
    1. `docker-compose.yml`/`compose.yaml` → `docker compose up -d --build`
    2. `Dockerfile` → `docker build -t autominds-<run> .` then `docker run -d -p <port>:<port>`
    3. `commands.run` → `Popen` detached with logs at `runs/<id>/deploy.log` and `PORT` in its env
    4. otherwise `none`
    - Health check: poll `http://127.0.0.1:<port>/` for up to 60s and accept any HTTP response below 500. If there is no port, accept the process being alive after 10s.
    - Writes `deploy.json`.
  - `run_report(ctx) -> Path`: writes `REPORT.md` from DB queries.
    - Sections: Summary (an LLM narrative of at most 150 words, from agent `reporter`), Tasks, Tests (baseline vs final), Acceptance, Commits, Tokens & Cost by agent and by model, Human inputs, Change requests, Decisions, Deploy, Timeline.
    - Every number comes from the DB.

- [ ] **Step 1: Write failing tests:**
```python
def test_final_qa_marks_uncovered(ctx_factory): ...  # FakeLLM maps AC-1 only → AC-2 "uncovered"; test_runs phase "final"
def test_deploy_run_cmd_healthy(ctx_factory): ...  # commands.run "python server.py", port free → healthy True, url "http://127.0.0.1:<port>"
def test_deploy_none_when_nothing_runnable(ctx_factory): ...
def test_report_numbers_match_db(ctx_factory, db): ...  # seed 3 llm_calls → REPORT.md total tokens equals sum; contains "## Decisions"
def test_orchestrator_adds_coverage_task_once(orch_env): ...  # uncovered AC → one extra "test" task executed; second QA uncovered → no second task
```
- [ ] **Step 2: Run** `uv run pytest tests/test_qa.py tests/test_deployer.py tests/test_reporter.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the three stations and wire them into `_run`.
- [ ] **Step 4: Run the tests.** Expected: all pass, and `uv run pytest -q` is green.
- [ ] **Step 5: Commit** `git commit -m "feat: final QA coverage matrix, local deployer, and run report"`

## Task 15: Freeze clock, run metrics and status reporter

**Files:**
- Create: `autominds/clock.py`, `autominds/metrics.py`, `autominds/status_reporter.py`, `tests/test_clock.py`, `tests/test_metrics.py`, `tests/test_status_reporter.py`
- Modify: `config/status.yaml` (default field templates), `autominds/orchestrator.py` (clock hooks; start a reporter per run)

**Interfaces:**
- Produces:
  - `FreezeClock(cfg: ClockCfg, now: Callable[[], datetime])`
    - `phase() -> Literal["normal","wind_down","final","frozen"]`. Times are parsed as *today* in `cfg.tz`. `freeze_at=None` means always `normal`.
    - `checkpoint_due() -> bool`: True once, at or after `checkpoint_at`.
    - `minutes_left() -> float|None`
  - Orchestrator clock hooks:
    - Emit `clock.phase` on every phase change.
    - `wind_down`: no new tasks, escalations or coverage tasks. A task in flight gets exactly one more gate attempt.
    - `final`: skip the remaining tasks (`decision` "freeze"), then run final QA (no task adds), the report, and the push.
    - `frozen`: stop.
    - On `checkpoint_due()`, push the target and emit `checkpoint`.
  - `RunMetrics`, a pydantic model with these fields:
    - Tasks: `tasks_total, tasks_done, tasks_blocked, current_task_index, current_task_title, percent_complete, station, phase, stuck_on`
    - Tests: `tests_passing, tests_failing, tests_total, tests_written`
    - Git: `commits, push_failing`
    - Usage: `tokens_in, tokens_out, cost_usd`
    - Inputs and time: `human_inputs, external_inputs, elapsed_s`
  - `compute_metrics(db: DB, run_id: str) -> RunMetrics`. The rules:
    - `percent_complete`: before the plan exists, station progress (scout 2, standards 4, analyst 6, planner 10). After that, `10 + 85*merged/total`, and 100 when the run is done.
    - Test counts come from the latest `test_runs` row of phase gate or final. `tests_written = latest.total - baseline.total`, never below 0.
    - `commits` = count of `commits` rows.
    - `cost_usd` is summed from `llm_calls`.
    - `stuck_on`: an open question (`"waiting for answer: <q>"`), else the latest blocked task (`"task <n>: <reason>"`), else `"nothing"`.
  - `StatusReporter(cfg: StatusCfg, db, bus, run_id: str, http: httpx.Client|None=None)`
    - `build_payload() -> dict`: renders each `fields` template with Jinja2, where `m` is `RunMetrics`.
    - `post_once() -> int|None`: inserts a `status_posts` row and emits `status.post`. It never raises.
    - `start() -> threading.Thread`: posts every `interval_s` while the run status is `running` or `paused`, plus one final post at the end.
  - Default `status.yaml` fields:
    - `team: "AutoMinds"`
    - `task: "{{ m.current_task_index }} of {{ m.tasks_total }} · {{ m.current_task_title }}"`
    - `station: "{{ m.station }}"`
    - `tests: "{{ m.tests_passing }} of {{ m.tests_total }} passing"`
    - `commits: "{{ m.commits }}"`
    - `cost: "${{ '%.2f'|format(m.cost_usd) }}"`
    - `stuck_on: "{{ m.stuck_on }}"`
    - `percent_complete: "{{ m.percent_complete|round|int }}"`

- [ ] **Step 1: Write failing tests:**
```python
@pytest.mark.parametrize("hhmm,phase", [("14:00","normal"),("15:00","wind_down"),("15:20","final"),("15:30","frozen")])
def test_clock_phases(hhmm, phase): ...  # freeze 15:30, wind 30, final 10, tz Asia/Kolkata
def test_checkpoint_due_once(): ...
def test_metrics_from_seeded_db(db): ...  # 4 tasks, 2 merged, gate test_run 14/16, 23 commits, cost 0.84 → percent_complete 52.5, tests "14 of 16", stuck_on "nothing"
def test_metrics_stuck_on_open_question(db): ...
def test_payload_renders_slide_example(db): ...  # task "3 of 7 · cleaning costs", tests "14 of 16 passing", cost "$0.84"
def test_post_failure_logged_not_raised(db, respx_mock): ...  # 500 → returns 500; status_posts row has http_status 500
def test_orchestrator_wind_down_blocks_new_tasks(orch_env): ...  # fake now at 15:05 after task1 → task2 "skipped" with decision "freeze"; run "done"
```
- [ ] **Step 2: Run** `uv run pytest tests/test_clock.py tests/test_metrics.py tests/test_status_reporter.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `clock.py` (`zoneinfo`), `metrics.py`, `status_reporter.py` and the orchestrator hooks.
- [ ] **Step 4: Run the tests.** Expected: all pass, and `uv run pytest -q` is green.
- [ ] **Step 5: Commit** `git commit -m "feat: freeze-aware clock, honest run metrics, status reporter"`

## Task 16: App assembly, CLI and watchdog

**Files:**
- Create: `autominds/app.py`, `autominds/cli.py`, `autominds/watchdog.py`, `tests/test_app.py`, `tests/test_watchdog.py`

**Interfaces:**
- Produces:
  - `create_app(cfg: AppConfig|None=None) -> FastAPI`
    - Sets `app.state.cfg/db/bus/gateway/orchestrator`.
    - Includes the gateway `router` (Task 3) and the `api_router` (Task 17, included when importable).
    - Mounts `autominds/static` at `/` with an SPA fallback to `index.html` for non-`/api` and non-`/g` paths.
    - On startup it resumes every run whose status is `running`. When the env `AUTOMINDS_RESTART_COUNT > 0`, it emits `watchdog.restart` per resumed run.
  - CLI (`typer`, `autominds`):
    - `serve [--port]`
    - `start`: the watchdog.
    - `run (--repo URL | --empty) --problem FILE [--standards FILE]... [--branch main] [--freeze HH:MM] [--checkpoint HH:MM]`: starts a server thread in-process, creates and starts a run, prints one line per event of type `station.*|task.status|gate.result|review.verdict|git.merge|run.*`, and exits 0 on `done` and 1 otherwise.
    - `resume RUN_ID`
    - `models test KEY`: one tiny chat through the gateway; prints latency and tokens.
    - `status test RUN_ID`: runs `StatusReporter.post_once()` once and prints the payload and the HTTP status.
  - `Watchdog(cmd: list[str], max_restarts: int=20, backoff_s: float=2.0, sleep=time.sleep)`: `run() -> int` restarts the child on a non-zero exit, with `AUTOMINDS_RESTART_COUNT` set, and returns when the child exits 0 or the restarts run out.

- [ ] **Step 1: Write failing tests:**
```python
def test_create_app_serves_gateway_and_spa(tmp_cfg): ...  # GET /g/r/-/-/v1/models 200; GET /some/route returns index.html when static exists
def test_startup_resumes_running_runs(tmp_cfg, monkeypatch): ...  # seed run status "running" → orchestrator.resume called with its id
def test_watchdog_restarts_until_success(tmp_path): ...  # child script fails twice then exits 0 → run() returns 0, 3 launches, env count 2 on last
def test_watchdog_gives_up(tmp_path): ...  # always fails, max_restarts 2 → returns non-zero after 3 launches
```
- [ ] **Step 2: Run** `uv run pytest tests/test_app.py tests/test_watchdog.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `app.py`, `watchdog.py` and `cli.py`.
- [ ] **Step 4: Run the tests.** Expected: all pass. Manual check: `uv run autominds serve` → `curl localhost:8100/g/x/-/-/v1/models` lists the models.
- [ ] **Step 5: Commit** `git commit -m "feat: app assembly, CLI (serve/start/run/resume) and watchdog"`

## Task 17: Portal API and live event stream

**Files:**
- Create: `autominds/api/__init__.py`, `autominds/api/schemas.py`, `autominds/api/routes.py`, `tests/test_api.py`, `tests/seed.py` (it seeds a realistic finished run with 5 tasks, about 40 events, 20 llm_calls, 2 status_posts and 1 open question, and is also used by the portal in dev via `uv run python -m tests.seed`)

**Interfaces:**
- Consumes: `DB`, `Orchestrator` (from `app.state`), `compute_metrics` (Task 15; a stub returning zeros is allowed until then), `HumanBroker.answer`, `submit_change_request`
- Produces: `api_router` with prefix `/api`, returning JSON. Schemas live in `schemas.py`, and their names are mirrored in `portal/src/types.ts`.

| Method & path | Response |
|---|---|
| `GET /runs` | `RunSummary[]` (id, created_at, status, repo_url, problem_title, percent_complete, cost_usd, tokens, duration_s) |
| `POST /runs` (multipart: `problem`, `repo_url?`, `empty: bool`, `target_branch`, `freeze_at?`, `checkpoint_at?`, files `standards[]`) | `{run_id}`, and the run is started |
| `GET /runs/{id}` | `RunDetail` (run row, `metrics: RunMetrics`, `stations[]`, `tasks[]`, `artifacts[]`) |
| `GET /runs/{id}/events?after=&type=&agent=&task=&limit=500` | `Event[]` |
| `GET /runs/{id}/stream?after=` | SSE: polls the DB once a second and sends `event: event` per new row; `event: metrics` every 2s; heartbeat comment every 15s |
| `GET /runs/{id}/agents` | `AgentCard[]`: the agent_state row plus `calls, tokens_in, tokens_out, cost_usd, avg_latency_ms, time_spent_s` (from `stations`) |
| `GET /runs/{id}/timeline` | `TimelineItem[]`: one per station row (name, agent, task_id, start, end, status) |
| `GET /runs/{id}/usage?group=agent\|model\|task` | `UsageRow[]` (key, calls, tokens_in, tokens_out, cost_usd) |
| `GET /runs/{id}/llm-calls?agent=&model=&task=` | `LlmCallSummary[]` (no bodies) |
| `GET /llm-calls/{call_id}` | `LlmCallDetail`, with request and response bodies |
| `GET /runs/{id}/artifacts/{name}` | `text/plain` content |
| `GET /runs/{id}/status-posts` | `StatusPost[]` |
| `GET /runs/{id}/questions`, `POST /questions/{qid}/answer {answer}` | questions / 204 |
| `POST /runs/{id}/change-requests {text}` | `{id}` (source `portal`) |
| `POST /runs/{id}/pause\|resume\|abort` | 204 |
| `GET /models`, `POST /models/{key}/test` | the models with allowed flag and role ladders / `{ok, latency_ms, tokens}` |
| `GET /probe/latest`, `POST /probe` | probe rows (Task 24) / 202 |
| `GET /bench` | `BenchResult[]` |
| `GET /runs/{id}/audit.json` | every event, as a download |

- [ ] **Step 1: Write failing tests** with `TestClient` on a seeded DB:
```python
def test_list_and_detail(client_seeded): ...  # 1 run; detail.tasks length 5; metrics.tests_total > 0
def test_events_filters(client_seeded): ...  # type=gate.result → all rows type gate.result; after=<id> → ids > id
def test_agents_aggregate_tokens(client_seeded): ...  # sum(card.tokens_in) == SUM(prompt_tokens) in llm_calls
def test_usage_group_by_model(client_seeded): ...
def test_llm_call_detail_has_bodies(client_seeded): ...
def test_stream_emits_new_events(client_seeded): ...  # open stream with after=max_id, insert event, read first "event: event" frame within 3s
def test_post_change_request_and_answer_question(client_seeded): ...  # external_inputs +1; question status "answered"
def test_create_run_multipart_starts_run(client_with_fake_orchestrator): ...  # returns run_id; fake orchestrator.start called; standards file saved under runs/<id>/inputs
```
- [ ] **Step 2: Run** `uv run pytest tests/test_api.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `schemas.py` and `routes.py`. SSE uses `StreamingResponse(media_type="text/event-stream")` with an async generator, and DB reads via `run_in_threadpool`.
- [ ] **Step 4: Run the tests.** Expected: all pass.
- [ ] **Step 5: Commit** `git commit -m "feat: portal API with filters, usage aggregates and SSE stream"`

## Task 18: Portal scaffold, brand shell and data layer

**Files:**
- Create: `portal/` via `npm create vite@latest portal -- --template react-ts`, then `portal/src/types.ts`, `portal/src/api.ts`, `portal/src/useRunStream.ts`, `portal/src/theme.css`, `portal/src/App.tsx` (layout + routes), `portal/src/components/{Nav,Tile,StationStrip,Badge}.tsx`, `portal/src/useRunStream.test.ts`
- Modify: `portal/vite.config.ts` (dev proxy `/api` and `/g` → `http://localhost:8100`; `build.outDir: "../autominds/static"`, `emptyOutDir: true`)

**Interfaces:**
- Consumes: the Task 17 endpoints and schema names
- Produces:
  - `types.ts`: TypeScript mirrors of every Task 17 schema, with the same names.
  - `api.ts`: `getRuns()`, `getRun(id)`, `createRun(form: FormData)`, `getEvents(id, q)`, `getAgents(id)`, `getTimeline(id)`, `getUsage(id, group)`, `getLlmCalls(id, q)`, `getLlmCall(callId)`, `getArtifact(id, name)`, `getStatusPosts(id)`, `getQuestions(id)`, `answerQuestion(qid, answer)`, `postChangeRequest(id, text)`, `control(id, "pause"|"resume"|"abort")`, `getModels()`, `testModel(key)`, `getProbe()`, `runProbe()`, `getBench()`
  - `useRunStream(runId: string): { events: Event[]; metrics: RunMetrics|null; connected: boolean }`
    - It wraps `EventSource('/api/runs/{id}/stream?after=<last>')`, keeps the last 2,000 events, and reconnects with `after` set to the last id.
    - The pure reducer `reduceStream(state, msg)` is exported for tests.
  - Routes: `/` (Runs), `/new` (New Run), `/runs/:id` (Factory Floor), `/runs/:id/observability`, `/models`, `/bench`.

- [ ] **Step 1: Load the `coditas-web` skill** and put its colour, type and spacing tokens into `theme.css` as CSS variables.
- [ ] **Step 2: Write the failing test** `useRunStream.test.ts`:
```ts
test("reduceStream appends events in id order and dedupes", ...)   // two msgs with same id → one event
test("reduceStream replaces metrics on metrics message", ...)
test("reduceStream caps buffer at 2000", ...)
```
- [ ] **Step 3: Run** `cd portal && npx vitest run`. Expected: FAIL.
- [ ] **Step 4: Implement** `types.ts`, `api.ts`, `useRunStream.ts`, the layout and the shared components. Use `@tanstack/react-query` for fetches.
- [ ] **Step 5: Run** `npx vitest run && npx tsc --noEmit && npm run build`. Expected: tests pass, there are no type errors, and `autominds/static/index.html` exists.
- [ ] **Step 6: Commit** `git commit -m "feat(portal): scaffold, Coditas theme, typed API client and live stream hook"`

## Task 19: Portal — New Run and Factory Floor

**Files:**
- Create: `portal/src/pages/NewRun.tsx`, `portal/src/pages/FactoryFloor.tsx`, `portal/src/components/{TaskList,QuestionBanner,ChangeRequestBox,ArtifactViewer,Controls}.tsx`, `portal/src/pages/FactoryFloor.test.tsx`

**Interfaces:**
- Consumes: `api.ts` and `useRunStream` (Task 18)
- Produces:
  - **New Run** form fields: repo URL, an "empty repo" toggle (it disables the URL field), target branch (default `main`), problem statement (textarea plus `.md`/`.txt` upload), standards and skills files (multi-upload), freeze and checkpoint times (defaults 15:30 and 13:30). On submit it calls `createRun` and navigates to `/runs/:id`.
  - **Factory Floor** page:
    - `StationStrip`: Scout → Standards → Analyst → Planner → Develop → Gate → Review → Merge → QA → Deploy → Report, with the current station highlighted.
    - Tiles from `metrics`: task `n of N · title`, tests `passing of total`, tests written, commits, cost, tokens, elapsed, human inputs, clock phase and minutes to freeze.
    - `TaskList`: status chips plus attempts and review rounds.
    - `QuestionBanner`: open question, countdown, options and answer box.
    - `ChangeRequestBox`
    - `ArtifactViewer`: tabs for spec.md, plan.md, context.md, review files, REPORT.md.
    - `Controls`: pause, resume and abort, with a confirm step for abort.
    - A live log: the last 200 events.

- [ ] **Step 1: Write failing tests** with mocked `api` and `useRunStream`:
```ts
test("shows '3 of 7 · cleaning costs' and '14 of 16 passing' from metrics", ...)
test("question banner answers via api.answerQuestion", ...)
test("change request box posts text and clears", ...)
test("highlights current station", ...)  // metrics.station "gate" → Gate chip has aria-current="step"
```
- [ ] **Step 2: Run** `npx vitest run`. Expected: FAIL.
- [ ] **Step 3: Implement** the pages and components.
- [ ] **Step 4: Run** `npx vitest run && npx tsc --noEmit`. Expected: pass. Manual check: `uv run python -m tests.seed && uv run autominds serve`, plus `npm run dev`; the Factory Floor renders the seeded run.
- [ ] **Step 5: Commit** `git commit -m "feat(portal): new run form and live factory floor"`

## Task 20: Portal — Observability page

**Files:**
- Create: `portal/src/pages/Observability.tsx`, `portal/src/components/{AgentCard,Timeline,UsageCharts,LlmCallExplorer,AuditLog,StatusPosts}.tsx`, `portal/src/pages/Observability.test.tsx`

**Interfaces:**
- Consumes: `getAgents`, `getTimeline`, `getUsage`, `getLlmCalls`, `getLlmCall`, `getEvents`, `getStatusPosts`, `useRunStream`
- Produces:
  - **Agents panel:** 9 cards (Scout, Standards, Analyst, Planner, Developer, Gate, Reviewer, QA, Deployer, plus Reporter when present). Each card shows status (idle, working or waiting, with a pulsing dot when working), current task and step, model, calls, tokens in/out, cost and time spent. Cards refresh on stream events.
  - **Timeline:** a horizontal Gantt of station rows, one lane per agent, coloured by status, with a hover showing duration and task.
  - **Usage charts** (recharts): stacked bars of tokens by agent, a cost-by-model bar, tokens by task, and a group switch. Load the `dataviz` skill before writing the charts.
  - **LLM call explorer:** a table with time, agent, task, model, tokens, cost, latency and status, filterable. Clicking a row opens a drawer with the full request messages and the response.
  - **Audit log:** a virtualised list (or paged, 200 per page) with filters for type, agent, task and text search, plus "Export JSON" (`/api/runs/{id}/audit.json`).
  - **Status posts:** time, HTTP status, and the payload pretty-printed.

- [ ] **Step 1: Write failing tests:**
```ts
test("renders one card per agent with tokens and model", ...)
test("audit log filters by type", ...)        // select gate.result → only those rows
test("llm call drawer shows prompt and reply", ...)
test("usage switch regroups by model", ...)
```
- [ ] **Step 2: Run** `npx vitest run`. Expected: FAIL.
- [ ] **Step 3: Implement** the page and components.
- [ ] **Step 4: Run** `npx vitest run && npx tsc --noEmit && npm run build`. Expected: pass. Manual check against the seeded run.
- [ ] **Step 5: Commit** `git commit -m "feat(portal): observability — agents, timeline, usage, LLM calls, audit log"`

## Task 21: Portal — Runs list, Models and Bench pages

**Files:**
- Create: `portal/src/pages/{Runs,Models,Bench}.tsx`, `portal/src/pages/Models.test.tsx`

**Interfaces:**
- Produces:
  - **Runs:** a table of `RunSummary` with links to the Floor and Observability pages.
  - **Models:** providers; models with an open-weight badge (closed ones greyed, with "refused in competition mode"); the role ladders; a "Test" button per model (`testModel`); the probe results grid (model × check scores), a "Run probe" button, and the suggested ladder.
  - **Bench:** a table of problem × profile with hidden pass rate, tokens, cost and duration.

- [ ] **Step 1: Write the failing test:** `test("closed model shows refused badge and Test button calls api", ...)`
- [ ] **Step 2: Run** `npx vitest run`. Expected: FAIL.
- [ ] **Step 3: Implement** the three pages.
- [ ] **Step 4: Run** `npx vitest run && npx tsc --noEmit && npm run build`. Expected: pass.
- [ ] **Step 5: Commit** `git commit -m "feat(portal): runs, models/probe and bench pages"`

## Task 22: Sample problems for the bench

**Files:**
- Create: `bench/problems/<name>/{problem.yaml, problem.md, change_request.md, repo/…, hidden_tests/…}` for these four:

| name | repo/ | problem (summary) | change request (minute) | hidden test cmd |
|---|---|---|---|---|
| `py-todo-api` | FastAPI + pytest todo API (CRUD, in-memory store; about 8 passing tests) | add tags: `POST /todos` accepts `tags: list[str]`; `GET /todos?tag=x` filters; `GET /tags` returns sorted unique tags with counts | min 20: tags are case-insensitive and stored lower-case | `.venv/bin/python -m pytest -q hidden_tests` |
| `node-notes-app` | Express + vitest notes service (about 6 tests) | add pagination `GET /notes?page=&size=` returning `{items,total,page,size}` with size ≤ 50 (default 10) | min 15: add `sort=created_at\|title` | `npx vitest run hidden_tests` |
| `greenfield-shortener` | empty (README only) | build a URL-shortener REST service: `POST /shorten {url}` → `{code}`; `GET /{code}` → 302; `GET /stats/{code}` → `{hits}`; any stack; must include tests and a run command | min 25: reject non-http(s) URLs with 400 | HTTP black-box tests (`hidden_tests/test_blackbox.py` using `requests` against `$BASE_URL`, started from the deploy result) |
| `java-inventory` | Spring Boot 3 + Maven wrapper (`mvnw` committed) inventory API (about 6 JUnit tests) | add low-stock alerts `GET /items/low-stock?threshold=` (default 5) | none (stress time) | `./mvnw -q -B test -Dtest='Hidden*'` after copying the hidden tests into `src/test/java/...` |

- `problem.yaml` keys: `name, repo_dir: repo, problem_file: problem.md, change_request_file, change_request_after_min, time_budget_min (60; java 90), hidden_tests_dir: hidden_tests, hidden_copy_to (path inside repo), hidden_cmd, needs_deploy (bool)`.

- [ ] **Step 1:** Build `py-todo-api` first, because it gates the Task 23 bake-off. Check that `repo/` tests pass and that `hidden_tests` fail on the starting code: run `cd bench/problems/py-todo-api/repo && python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt && .venv/bin/python -m pytest -q`. Expected: all pass. Copying in the hidden tests and running them must fail.
- [ ] **Step 2:** Build the remaining three problems with the same check: repo tests green, hidden tests red on the starting code. For Java, `./mvnw -q -B test` downloads Maven on first run (needs network); allow about 5 minutes.
- [ ] **Step 3: Commit** `git add bench && git commit -m "test: four bench problems with hidden acceptance tests"`

## Task 23: Coding-agent bake-off (decision by Thursday noon)

**Files:**
- Create: `scripts/bakeoff.py`, `docs/decisions.md`
- Modify: `config/factory.yaml` (`hands:` set to the winner)

**Interfaces:**
- Consumes: `create_app` (or `Gateway` plus the routes), `make_hands`, `build_brief` (with a synthetic single task made from `problem.md`), `parse_test_output`, and the Task 22 problem layout
- Produces: `scripts/bakeoff.py --problem DIR --hands opencode|miniswe --model KEY --repeat 2`
  - It copies `repo/` to a tmp dir, runs `git init`, commits, and starts the gateway on a free port.
  - It runs the hands once with the whole problem as one task, then copies the hidden tests in and runs `hidden_cmd`.
  - It prints one CSV line per repeat: `hands,model,repeat,ok,hidden_passed,hidden_total,llm_calls,tokens_in,tokens_out,cost_usd,duration_s`.

- [ ] **Step 1: Implement** `scripts/bakeoff.py`. It is a script, not product code, so it needs no unit tests. Verify it with Step 2.
- [ ] **Step 2: Run** the matrix on `py-todo-api`: both hands × `qwen3-coder` and `deepseek-v3.2` × 2 repeats (8 runs). Expected: 8 CSV lines.
- [ ] **Step 3: Record the decision** in `docs/decisions.md`. Choose by hidden pass rate first, then tokens, then time. Set `hands:` in `config/factory.yaml`.
- [ ] **Step 4: Commit** `git commit -am "docs: coding-agent bake-off results and decision"`

## Task 24: Model probe

**Files:**
- Create: `autominds/probe/__init__.py`, `autominds/probe/checks.py`, `autominds/probe/runner.py`, `tests/test_probe.py`
- Modify: `autominds/cli.py` (`probe` command), `autominds/api/routes.py` (wire `POST /probe` and `GET /probe/latest`)

**Interfaces:**
- Produces:
  - `ProbeCheck(name: str, role: str, run: Callable[[LLM, str], float])`, where `run` returns a score from 0 to 1. The four checks:
    - `json_plan`: produce a `Plan` for a tiny spec; 1 if it validates.
    - `bugfix`: given `def add(a,b): return a-b` and its failing pytest, return a fixed function; run pytest in tmp; 1 if it passes.
    - `review_catch`: given a diff with an off-by-one bug; 1 if a `must` item mentions the line.
    - `summarize`: summarise a 150-line module; the score is the fraction of 5 key terms present.
  - `run_probe(gateway: Gateway, models: ModelsConfig, keys: list[str]|None=None) -> list[dict]`. The run id is `probe-<ts>`. It inserts `probe_results` rows.
  - `suggest_ladders(results: list[dict], models: ModelsConfig) -> dict[str, list[str]]`
    - developer: `bugfix` then `json_plan`
    - planner and analyst: `json_plan` then `review_catch`
    - reviewer: `review_catch`, with a family different from the developer's top pick
    - scout, qa and reporter: `summarize` then lowest latency
  - It writes `config/models.suggested.yaml`.

- [ ] **Step 1: Write failing tests** with `FakeLLM`-backed checks:
```python
def test_bugfix_check_scores_one_for_correct_fix(tmp_path): ...
def test_json_plan_check_scores_zero_for_invalid(): ...
def test_suggest_ladders_orders_by_scores_and_splits_family(): ...  # developer top qwen → reviewer top not qwen
```
- [ ] **Step 2: Run** `uv run pytest tests/test_probe.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the checks, the runner, the CLI command `autominds probe [--keys a,b]` and the API wiring.
- [ ] **Step 4: Run the tests.** Expected: pass. Live run: `uv run autominds probe` finishes in under 10 minutes for 5 models and writes `config/models.suggested.yaml`.
- [ ] **Step 5: Commit** `git commit -m "feat: model probe and suggested role ladders"`

## Task 25: Bench runner

**Files:**
- Create: `autominds/bench.py`, `tests/test_bench.py`
- Modify: `autominds/cli.py` (`bench` command)

**Interfaces:**
- Consumes: `Orchestrator`, `submit_change_request`, `parse_test_output`, `run_deploy` result (`deploy.json`), the Task 22 layout
- Produces:
  - `load_problem(dir: Path) -> Problem` (the `problem.yaml` fields)
  - `run_problem(app_state, problem: Problem, profile: str) -> BenchResult`
    1. Copy `repo/` to `runs/bench-src/<name>-<ts>`, run `git init`, commit, and create a bare remote next to it so pushes work. The run's `repo_url` is the bare remote's path.
    2. Create a run with `freeze_at = now + time_budget_min` and `checkpoint_at=None`.
    3. A timer thread submits the change request (source `adapter`) at `change_request_after_min`.
    4. Wait for the run to finish, then check out the target branch in a fresh clone of the bare remote, copy `hidden_tests` to `hidden_copy_to`, and run `hidden_cmd`. For `needs_deploy`, it sets `BASE_URL` from `deploy.json`.
    5. Insert `bench_results` and `test_runs` (phase `hidden`).
  - `autominds bench [--problems GLOB] [--profile NAME]` prints a table: problem, hidden pass, tokens, cost, minutes.

- [ ] **Step 1: Write failing test** `test_bench_runs_problem_with_fakes(tmp_path)`. It builds a tiny problem dir (pyrepo, a one-test hidden suite) with `FakeLLM` and `FakeHands` scripted to pass, and expects `bench_results` hidden_passed == hidden_total == 1 and a change request applied.
- [ ] **Step 2: Run** `uv run pytest tests/test_bench.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `bench.py` and the CLI command.
- [ ] **Step 4: Run** the test. Expected: pass. Live run: `uv run autominds bench --problems 'bench/problems/py-todo-api'` completes and prints its row.
- [ ] **Step 5: Commit** `git commit -m "feat: bench runner with hidden tests and change-request injection"`

## Task 26: README and Saturday runbook

**Files:**
- Create: `README.md`, `docs/RUNBOOK.md`, `.env.example`

**Interfaces:**
- Produces:
  - **`README.md`:** what AutoMinds is (3 lines), prerequisites (Python 3.12, uv, Node 24, git, Docker optional), setup (`uv sync`, `cd portal && npm ci && npm run build`, `cp .env.example .env`), `autominds start`, `autominds run ...`, the config files explained, and the architecture diagram (copied from the spec, §5).
  - **`docs/RUNBOOK.md`**, the Saturday timeline:
    - **9:00–9:45:** read the problem. Collect the endpoints, the status format and the standards.
    - **9:45–10:30:**
      - Add the providers to `models.yaml` and set `competition_mode: true`.
      - Fill in `status.yaml` (url, fields) and test it with `autominds status test RUN_ID`.
      - Run `autominds probe`, then review and apply `models.suggested.yaml`.
      - Set the clock times and the change-request intake adapter if the organizers give a URL or file.
      - Do a dry run on `py-todo-api` (10 minutes) with Saturday's models.
    - **10:30:** fork the target repo, then `autominds start` and create the run in the portal.
    - **During the run:** humans only watch the Observability page. Restart only through the watchdog. A manual action is recorded as an intervention.
    - **13:30:** check the checkpoint event and the remote branch.
    - **15:00:** check that the wind-down event appeared.
    - **15:30:** freeze.
    - **Troubleshooting:** a model is down (the probe reorders the ladder), push is failing (check the token and remote), or a run has failed (`autominds resume`).
  - **`.env.example`:** `OPENROUTER_API_KEY=`, `OPENCODE_API_KEY=`, `GIT_PUSH_TOKEN=` (used by a credential helper note in the README).

- [ ] **Step 1: Write the files.**
- [ ] **Step 2: Verify** by following the README on a fresh clone in a tmp dir, through to `autominds serve` showing the portal at `http://localhost:8100`. Expected: it works without steps the README doesn't mention.
- [ ] **Step 3: Commit** `git commit -m "docs: README and Saturday runbook"`

---

## Friday exit criteria (whole team)

- `uv run pytest -q` and `cd portal && npx vitest run` are green.
- `autominds bench` over all four problems with the chosen profile shows, per problem:
  - the run reaches `done`
  - the change request is applied
  - hidden tests pass at ≥ 75%
  - the Observability page shows every agent's tokens
- Status posts work against a local test endpoint, e.g. `python -m http.server`-style echo.
- Killing the server mid-run with `kill -9` gets it restarted by the watchdog, which resumes the run to `done`.
