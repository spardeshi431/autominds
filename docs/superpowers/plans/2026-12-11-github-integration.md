# GitHub Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Connect AutoMinds to GitHub from the portal (device flow, with a token fallback), pick a repo and branch from GitHub, clone and push with that connection, keep a review conversation (threads, developer replies, reviewer decisions) on every run, and optionally mirror it onto one pull request per task.

**Architecture:** A new package `autominds/github/` holds the REST/GraphQL client, the connection storage, the git authentication env, and the PR sync. Git commands that talk to github.com receive the token only through environment variables. A local `review_threads` store becomes the source of truth for reviews: the reviewer decides on open threads, and a new `developer_reply` LLM step answers them. In GitHub-review runs, a `PrSync` copies that conversation to the task's PR and never blocks the run. Merging stays the existing local `merge --no-ff` + push, which GitHub records as the PR merged.

**Tech Stack:** Python 3 / FastAPI / httpx / SQLite; React + TS + react-query; pytest with `httpx.MockTransport` and local bare git repos; vitest.

**Spec:** `docs/superpowers/specs/2026-12-11-github-integration-design.md`

## Global Constraints
- **Token storage.** The token is stored only as `AUTOMINDS_GITHUB_TOKEN` in `data/secrets.env`, via `autominds.modelset.save_secret`, and read back from that file only (never from a `GITHUB_TOKEN` in the user's environment). Non-secret metadata goes in `data/github.json`: `{login, avatar_url, source, scopes, connected_at}`.
- **Where the token must never appear:**
  - a command string or `tool_commands` row;
  - an event, a log line or an API response;
  - an artifact or a tracked file;
  - `.git/config` or a remote URL;
  - `untrusted_env()`, i.e. the coding agent's environment.
- **Git auth env.** Only remote git commands (`clone`/`fetch`/`push`/`ls-remote`) whose URL host is `github.com` get exactly these variables:
  - `GIT_CONFIG_COUNT=1`
  - `GIT_CONFIG_KEY_0=http.https://github.com/.extraheader`
  - `GIT_CONFIG_VALUE_0=AUTHORIZATION: basic <base64("x-access-token:" + token)>`
  - `GIT_TERMINAL_PROMPT=0`
  - `GIT_TRACE=0`, `GIT_TRACE_CURL=0`, `GIT_TRACE_PACKET=0`, `GIT_CURL_VERBOSE=0`
- **GitHub endpoints:**
  - API `https://api.github.com` and GraphQL `https://api.github.com/graphql`, with headers `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`, and a 10 s timeout.
  - Device flow: `https://github.com/login/device/code` and `https://github.com/login/oauth/access_token` (grant `urn:ietf:params:oauth:grant-type:device_code`), `Accept: application/json`, scope `repo`.
  - The client ID comes from `GITHUB_CLIENT_ID` in the env.
- **Branches.** Never force-push. Remote task branches are named `autominds/<run_id>/task-<N>` for attempt 1 and `autominds/<run_id>/task-<N>-a<k>` for attempt k ≥ 2.
- **Exact copy:**
  - PR title: `AutoMinds: task <N> — <title>`.
  - Reviewer comment: `**AutoMinds reviewer** (<must|should>): <text>`.
  - Developer reply: `**AutoMinds developer** (<fixed|won't fix|not yet>): <reply>`.
  - Reviewer follow-up: `**AutoMinds reviewer**: still open — <note>`.
  - Superseded: `Superseded by #<m> — the factory restarted this task from the latest target.`
- **Review limits:** at most 12 new review items per review, musts first. A developer reply is at most 600 chars. `factory.review_threads` defaults to `true`. With `false`, the reviewer prompt, the brief and the behaviour are byte-for-byte as they are today.
- **GitHub failures:** at most 1 GitHub mutation per second per run. `Retry-After` and secondary rate limits are honoured by deferring. A failed sync emits `github.sync_failed` (no token) and is retried at later round boundaries, up to 3 times. A GitHub failure never fails, pauses or stalls a task.
- **Off means today.** A run without `github_review`, and with `review_threads: false`, behaves exactly as it does today. All existing tests stay green.
- **Tests.** They are offline. `uv run pytest -q -W error`, then `cd portal && npx vitest run && npx tsc --noEmit && npm run build`. No new Python or npm dependencies.
- **Portal.** Brand tokens from `theme.css` only; react-query. The only polling is the device-flow poll, at the interval the server returns.

## Review Focus
1. **The user's shell has `GIT_TRACE=1` or `GIT_CURL_VERBOSE=1`.** Git would print the Authorization header into the command output. Expected: the auth env forces these to `0` and the output holds no token. Pinned in Task 2, `test_trace_env_cannot_leak_token`.
2. **A device flow is started and the dialog closed.** Nothing keeps polling GitHub, a new start replaces the old flow, and polling faster than the interval returns `pending` without calling GitHub. Pinned in Task 1, `test_device_flow_single_and_interval`.
3. **GitHub is disconnected mid-run (token removed).** Pushes fail as today (`push_failing`), the PR sync records failures, and the task still completes locally. Pinned in Task 4, `test_disconnect_mid_run_falls_back`.
4. **The reviewer gives a line that GitHub rejects.** One bad inline comment makes GitHub reject the whole review with 422. Expected: one retry with every comment in the review body, and the threads are still recorded. Pinned in Task 4, `test_review_422_retries_as_body`.
5. **A repo you can't see, an account with no repos, a fork that's slow to appear.** Expected: a clear 404 message, an empty picker state, and a fork that returns `ready: false` after 60 s instead of hanging. Pinned in Task 2, `test_repo_lookup_and_fork_edges`, and Task 5, `test_picker_empty_and_errors`.

---

### Task 1: GitHub client, connection storage, device flow, git auth env

**Files:**
- Create: `autominds/github/__init__.py`, `autominds/github/client.py`, `autominds/github/connection.py`, `autominds/github/git_auth.py`
- Test: `tests/test_github_core.py`

**Interfaces (Produces):**
```python
# client.py
class GitHubError(Exception): ...            # .status: int | None; str() never contains the token
class GitHubUnauthorized(GitHubError): ...   # 401
class GitHubNotFound(GitHubError): ...       # 404
class GitHubRateLimited(GitHubError): ...    # 429, or 403 with x-ratelimit-remaining: 0 / "secondary rate limit"; .retry_after: float | None
class GitHubUnavailable(GitHubError): ...    # network, timeout, 5xx, undecodable body
class GitHubClient:
    def __init__(self, token: str, transport: httpx.BaseTransport | None = None, timeout: float = 10.0) -> None
    def request(self, method: str, path: str, *, json: dict | None = None, params: dict | None = None) -> Any  # REST; 204 -> None
    def graphql(self, query: str, variables: dict) -> dict  # raises GitHubError when "errors" present
    def user(self) -> dict                                   # GET /user
    def list_repos(self, limit: int = 300) -> list[dict]    # /user/repos?per_page=100&sort=updated, ≤3 pages
    def repo(self, full_name: str) -> dict
    def branches(self, full_name: str, limit: int = 300) -> list[str]
    def fork(self, full_name: str) -> dict                   # POST /repos/{full_name}/forks
def repo_summary(r: dict) -> dict  # {"full_name","default_branch","private","can_push": r["permissions"]["push"]}
def device_start(client_id: str, transport=None) -> dict    # {"device_code","user_code","verification_uri","expires_in","interval"}
def device_poll(client_id: str, device_code: str, transport=None) -> dict
    # {"status": "pending"|"slow_down"|"expired"|"denied"|"connected", "access_token"?: str, "scope"?: str, "interval"?: int}

# connection.py
TOKEN_ENV = "AUTOMINDS_GITHUB_TOKEN"
@dataclass(frozen=True)
class Connection: login: str; avatar_url: str | None; source: Literal["oauth", "token"]; scopes: str | None; connected_at: str
def load_token(data_dir: Path) -> str | None                # from data/secrets.env only
def load_connection(data_dir: Path) -> Connection | None    # None unless token AND data/github.json exist
def save_connection(data_dir: Path, token: str, user: dict, source: str, scopes: str | None) -> Connection
def delete_connection(data_dir: Path) -> None               # removes the token line, os.environ entry and github.json
class DeviceFlows:                                           # one pending flow per app, thread-safe
    def __init__(self, client_id: str | None, data_dir: Path, transport=None, clock=time.monotonic) -> None
    def start(self) -> dict                                  # public fields only (no device_code); replaces any pending flow
    def poll(self) -> dict                                   # {"status": ...}; calls GitHub only when ≥ interval since the last call; "connected" saves the connection (source "oauth") and returns login/avatar_url

# git_auth.py
def is_github_url(url: str) -> bool                          # https://github.com/... (case-insensitive host)
def git_auth_env(token: str) -> dict[str, str]               # exactly the Global Constraints env
def remote_env_factory(data_dir: Path) -> Callable[[str], dict[str, str]]  # reads the token at call time; {} when no token or not github.com
```
`untrusted_env()` must exclude `AUTOMINDS_GITHUB_TOKEN`. Check `_SECRET_NAME` in `autominds/workspace/shell.py`, and add the name to `_NEVER` if needed.

- [ ] **Step 1: Write the failing tests** in `tests/test_github_core.py`, using a fake GitHub on `httpx.MockTransport`:
  - `test_client_headers_and_errors`:
    - requests carry the three headers, with `Bearer`;
    - 401 → `GitHubUnauthorized`, 404 → `GitHubNotFound`;
    - 429 and 403 with `x-ratelimit-remaining: 0` → `GitHubRateLimited`, with `retry_after` read from `Retry-After`;
    - 502, `ConnectError` and a non-JSON 200 → `GitHubUnavailable`;
    - `str(err)` never contains the token.
  - `test_list_repos_paginates_to_limit`: 3 pages of 100 are followed, a 4th page is not; `repo_summary` maps `can_push` from `permissions.push`.
  - `test_graphql_errors_raise`.
  - `test_connection_round_trip`:
    - after `save_connection`, the `data/secrets.env` mode is 0600 and the file holds `AUTOMINDS_GITHUB_TOKEN`;
    - `github.json` holds no token;
    - `load_connection(...).login` matches;
    - `delete_connection` removes the token line and `github.json`;
    - a `GITHUB_TOKEN` in `os.environ` is ignored by `load_token`.
  - `test_untrusted_env_excludes_token`.
  - `test_device_flow_states`: pending, then slow_down (interval raised by 5), then connected (connection saved with source `oauth`). Expired and denied are mapped. Without a `client_id`, `start` raises a `ValueError` saying sign-in needs `GITHUB_CLIENT_ID`.
  - `test_device_flow_single_and_interval` (Review Focus 2): a second `start` replaces the first; a `poll` sooner than the interval returns `pending` without a GitHub call; `start`'s result has no `device_code`.
  - `test_git_auth_env_exact`: the env dict equals the Global Constraints values for token `t0k`; `is_github_url("https://GitHub.com/a/b.git")` is True and `is_github_url("https://gitlab.com/a/b")` is False; `remote_env_factory` returns `{}` without a token or for non-GitHub URLs.
- [ ] **Step 2: Run** `uv run pytest tests/test_github_core.py -q`. Expected: FAIL, because `autominds.github` doesn't exist.
- [ ] **Step 3: Implement** the four modules with the signatures above. Reuse `autominds.modelset` secret helpers to save, read and delete. Add a `delete_secret(data_dir, env_name)` there if one doesn't exist.
- [ ] **Step 4: Run** `uv run pytest tests/test_github_core.py -q && uv run pytest -q -W error -p no:cacheprovider`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(github): client, connection storage, device flow and git auth env`

### Task 2: GitHub API routes, authenticated git, run creation from GitHub

**Files:**
- Create: `autominds/api/github_routes.py` (router `github_router`, prefix `/api/github`)
- Modify:
  - `autominds/app.py`: include `github_router` with the same dependencies as `api_router` (login protection when on); `app.state.github_flows = DeviceFlows(os.environ.get("GITHUB_CLIENT_ID"), data_dir, transport)`; `create_app(..., github_transport: httpx.BaseTransport | None = None)`.
  - `autominds/workspace/git.py`:
    - `Git.__init__(..., remote_env: Callable[[str], dict[str, str]] | None = None)`;
    - `_run(..., env=None)`;
    - `clone` and `push` pass `remote_env(url)`;
    - new `push_ref(local_branch: str, remote_branch: str) -> tuple[bool, str]`, a fast-forward push of `local:refs/heads/remote` that does not touch `runs.push_failing` and returns the output tail.
  - `autominds/orchestrator.py`: build `Git(..., remote_env=remote_env_factory(cfg.factory.data_dir))`.
  - `autominds/runoptions.py`: `RunOptions.github_review: bool = False`.
  - `autominds/db.py`: `("runs", "github_repo", "TEXT")`.
  - `autominds/api/routes.py`: `create_run` takes `github_repo` and `github_review` form fields; `RunDetail.github_repo`.
  - `autominds/api/schemas.py`.
- Test: `tests/test_github_api.py`

**Interfaces:**
- Consumes everything Task 1 produces.
- Produces (endpoints; all JSON; errors as `{"detail": ...}`):
  - `GET /api/github/status` → `{connected, login, avatar_url, source, client_id_set}`.
  - `POST /api/github/device/start` → `{user_code, verification_uri, expires_in, interval}`, or 400 `Sign in with GitHub needs GITHUB_CLIENT_ID; use a token instead`.
  - `POST /api/github/device/poll` → `{status, login?, avatar_url?, interval?}`.
  - `POST /api/github/token {token}` → status shape, or 422 `GitHub rejected this token`.
  - `DELETE /api/github/connection` → 204.
  - `GET /api/github/repos?q=` → `[repo_summary]`, filtered case-insensitively by `q` on `full_name`.
  - `GET /api/github/repos/{owner}/{repo}` → `repo_summary`, or 404 `repo not found or not visible to this account`.
  - `GET /api/github/repos/{owner}/{repo}/branches` → `[str]`.
  - `POST /api/github/repos/{owner}/{repo}/fork` → `{full_name, default_branch, ready}`. It polls `GET /repos/{login}/{repo}` every 2 s for up to 60 s, with the sleep injectable.
  - Endpoints that need a connection return 409 `GitHub is not connected` without one.
  - GitHub 401 → 409 `GitHub rejected the stored token — reconnect`.
  - Rate limit or unavailable → 503 with the error message.
- `create_run` rules, each a 422 with this exact message:
  - `github_review` without a connection → `Connect GitHub first to review on pull requests`.
  - `github_review` without `github_repo` → `Review on GitHub needs a repo picked from GitHub`.
  - `github_review` with the run's push setting off (`push` false, or `push` unset with `factory.push` false) → `Review on GitHub needs push on`.
  - `github_review` with `stop_after` in `spec`/`plan` → `Review on GitHub needs the run to reach review`.
  - With `github_repo`, `repo_url` defaults to `https://github.com/<github_repo>.git`. A different `repo_url` → `repo_url and github_repo disagree`.
  - `github_repo` must match `^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`.

- [ ] **Step 1: Write the failing tests** in `tests/test_github_api.py`, using a fake GitHub transport and the app fixtures from `tests/test_api.py`:
  - `test_status_never_contains_token`.
  - `test_device_endpoints`: start without a client ID returns 400 with the message; with one, start then poll moves pending → connected, and `/status` is then connected.
  - `test_token_connect_and_reject`.
  - `test_disconnect`.
  - `test_repos_filter_and_branches`.
  - `test_repo_lookup_and_fork_edges` (Review Focus 5): a lookup returning 404 gives our message; zero repos gives `[]`; a fork that never appears gives `ready: false` after the injected 60 s, without a real sleep.
  - `test_endpoints_need_connection`: 409.
  - `test_create_run_github_rules`: each of the five 422 messages; `repo_url` is derived; `options.github_review` and `github_repo` appear in the run detail.
  - `test_git_uses_remote_env_without_token_in_cmd`: with a fake `remote_env` that returns the auth env for a `github.com` URL, `clone` and `push` pass it to `Shell.run(env=...)`, the recorded `tool_commands.cmd` has no token, and `.git/config` has no token.
  - `test_trace_env_cannot_leak_token` (Review Focus 1): with `GIT_TRACE=1` and `GIT_CURL_VERBOSE=1` set in `os.environ`, the env passed for a remote command forces both to `0`. Assert on the merged env that `Shell.run` builds.
  - `test_push_ref_fast_forward_only`: push to a local bare repo succeeds; a non-fast-forward is rejected with `(False, tail)`, and `runs.push_failing` is unchanged.
- [ ] **Step 2: Run** `uv run pytest tests/test_github_api.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** All GitHub calls in routes are sync (`def`), so they run in the threadpool.
- [ ] **Step 4: Run** `uv run pytest tests/test_github_api.py -q && uv run pytest -q -W error -p no:cacheprovider`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(github): connect endpoints, repo and branch picker API, authenticated clone and push`

### Task 3: Review threads (local conversation for every run)

**Files:**
- Create: `autominds/review_threads.py`, `autominds/stations/developer_reply.py`, `prompts/developer_reply.md`
- Modify:
  - `autominds/db.py`: add these tables:
    - `review_threads(id INTEGER PRIMARY KEY, run_id, task_id, attempt, opened_round, severity, file, line, text, status, gh_comment_id, gh_thread_id, gh_url, updated_at)`
    - `review_replies(id INTEGER PRIMARY KEY, thread_id, author, round, text, status, gh_comment_id, gh_url, ts)`
  - `autominds/artifacts.py`: the review models (below).
  - `autominds/stations/reviewer.py`: `run_reviewer(..., open_threads: list[Thread] | None = None)` renders the threads into the prompt.
  - `prompts/reviewer.md`: an `{% if open_threads %}` section.
  - `prompts/developer_brief.md`: when threads exist, review items render as `- [#<id>] (<severity>) <file>:<line> — <text>`.
  - `autominds/config.py`: `FactoryConfig.review_threads: bool = True`.
  - `autominds/orchestrator.py`: wiring.
  - `autominds/api/routes.py` and `schemas.py`: `GET /api/runs/{run_id}/review-threads?task=`.
- Test: `tests/test_review_threads.py`

**Interfaces (Produces):**
```python
# artifacts.py
class ReviewItem(BaseModel): severity: Literal["must","should"]; file: str | None = None; line: int | None = Field(None, ge=1); text: str; test_mod: ... (unchanged)
class ThreadDecision(BaseModel): thread_id: int; resolved: bool; note: str = ""
class Review(BaseModel): ... + thread_decisions: list[ThreadDecision] = Field(default_factory=list)
class DeveloperReply(BaseModel): thread_id: int; status: Literal["fixed","wont_fix","not_addressed"]; reply: str = Field(max_length=600)
class DeveloperReplies(BaseModel): replies: list[DeveloperReply] = Field(default_factory=list)

# review_threads.py
MAX_NEW_ITEMS = 12
@dataclass
class Reply: id: int; author: Literal["developer","reviewer"]; round: int; text: str; status: str | None; gh_url: str | None; ts: str
@dataclass
class Thread: id: int; task_id: int; attempt: int; opened_round: int; severity: str; file: str | None; line: int | None; text: str; status: Literal["open","resolved","wont_fix"]; gh_comment_id: int | None; gh_thread_id: str | None; gh_url: str | None; replies: list[Reply]
class ThreadStore:
    def __init__(self, db: DB, run_id: str) -> None
    def open_threads(self, task_id: int, attempt: int) -> list[Thread]
    def add_items(self, task_id: int, attempt: int, round_no: int, items: list[ReviewItem]) -> list[Thread]  # musts first, at most 12
    def add_reply(self, thread_id: int, author: str, round_no: int, text: str, status: str | None = None) -> Reply
    def apply_decisions(self, task_id: int, attempt: int, round_no: int, decisions: list[ThreadDecision]) -> list[Thread]
        # resolved & latest developer reply status == "wont_fix" -> "wont_fix"; resolved -> "resolved";
        # not resolved -> stays open + reviewer reply with the note; ids not open in this attempt are ignored; returns changed threads
    def set_github(self, thread_id: int, *, comment_id: int | None = None, thread_node_id: str | None = None, url: str | None = None) -> None
    def set_reply_github(self, reply_id: int, *, comment_id: int | None = None, url: str | None = None) -> None
    def threads(self, task_id: int | None = None) -> list[Thread]
def verdict(threads: list[Thread]) -> Literal["approve","changes_requested"]  # changes_requested iff any open "must"

# stations/developer_reply.py
def run_developer_reply(ctx: RunContext, task: PlanTask, threads: list[Thread], diff: str, gate: GateResult,
                        model_key: str | None, round_no: int) -> list[DeveloperReply]
    # agent "developer", prompt "developer_reply", prompt_name="developer_reply", schema DeveloperReplies;
    # diff capped like the reviewer's (30 000 chars); replies for unknown ids dropped; LLMOutputError -> [] + error event
```

**Orchestrator wiring** (only when `cfg.factory.review_threads`; otherwise the current code path is untouched):
- The thread attempt key is `tr.attempts`.
- In the next round's brief, the open threads of this attempt replace `tr.review_items`.
- After the gate passes, if the attempt has open threads, run `run_developer_reply` with the full diff `base_ref..working tree` and store each reply with its `status`.
- Pass the open threads to the reviewer. Then:
  - `apply_decisions`;
  - `add_items` for the new items, where test-modification items from `_apply_rules` are included as must items;
  - set the review verdict to `verdict(open threads of this attempt)`.
- `review_<task>_<round>.json` gains the decisions.
- Round limits, wind-down rules and the merge "with open review items" event are unchanged. The open items come from the open threads.
- A fresh attempt starts with no open threads. Earlier threads stay as history.

`GET /api/runs/{run_id}/review-threads?task=` returns a list of the `Thread` shape, including `replies` and `gh_url`, ordered by task, attempt and id.

- [ ] **Step 1: Write the failing tests** in `tests/test_review_threads.py`:
  - **`ThreadStore`:**
    - `test_add_items_caps_and_orders`: 15 items (5 should, 10 must) store 12 threads, with all 10 musts first.
    - `test_apply_decisions`: resolved; wont_fix accepted; still open with a reviewer reply; unknown and other-attempt ids are ignored.
    - `test_verdict_open_must`.
  - **Developer replies:**
    - `test_developer_reply_drops_unknown_and_survives_bad_output`: an LLM fake returns an invalid shape, so the result is `[]` and an error event is emitted.
    - `test_reply_length_capped`: 600 chars.
  - **Orchestrator, with the scripted LLM/hands fakes from existing orchestrator tests:**
    - `test_conversation_round_trip`:
      - round 1: the reviewer gives 2 must items, giving 2 open threads and `changes_requested`;
      - round 2: the developer replies fixed to both, the reviewer resolves both, giving `approve` and a merge;
      - both threads end `resolved`, each with one developer reply.
    - `test_reviewer_sees_open_threads_and_replies`: the rendered prompt contains the thread ids, the texts and the developer replies.
    - `test_threads_off_is_identical`: with `review_threads: false`, the rendered reviewer prompt and the developer brief equal the current output for the same inputs (golden strings captured before the change), and no thread rows are written.
    - `test_fresh_attempt_starts_clean`.
  - **API:** `test_review_threads_api`.
- [ ] **Step 2: Run** `uv run pytest tests/test_review_threads.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Prompt wording is the builder's call. It must tell the reviewer to:
  - decide every open thread by id;
  - give `line` as a line number in the new file when it can;
  - add at most 12 new items.
- [ ] **Step 4: Run** `uv run pytest tests/test_review_threads.py -q && uv run pytest -q -W error -p no:cacheprovider`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(review): review threads with developer replies and reviewer decisions`

### Task 4: Pull-request review on GitHub (PrSync + orchestrator)

**Files:**
- Create: `autominds/github/pr_sync.py`
- Modify:
  - `autominds/github/client.py`: the PR methods listed below.
  - `autominds/db.py`: add `("tasks","pr_number","INT")`, `("tasks","pr_url","TEXT")` and `("tasks","remote_branch","TEXT")`.
  - `autominds/orchestrator.py`: wiring.
  - `autominds/api/schemas.py`: `Task.pr_number` and `Task.pr_url`.
  - `autominds/stations/reporter.py`: a "Pull requests" section in REPORT.md when any task has a `pr_url`.
- Test: `tests/test_github_pr.py`

**Interfaces:**
- Consumes:
  - Task 1: `GitHubClient`, `load_token`.
  - Task 2: `Git.push_ref`, `RunOptions.github_review`, `runs.github_repo`.
  - Task 3: `ThreadStore`, `Thread`, `Reply`.
- Produces:
```python
# client.py additions
def create_pr(self, full_name: str, head: str, base: str, title: str, body: str) -> dict   # {"number","html_url","head":{"sha"}}
def find_open_pr(self, full_name: str, head_owner: str, head_branch: str) -> dict | None
def close_pr(self, full_name: str, number: int) -> None
def comment_issue(self, full_name: str, number: int, body: str) -> dict
def pr_files(self, full_name: str, number: int) -> list[dict]                             # filename, patch (≤300 files)
def create_review(self, full_name: str, number: int, commit_id: str, body: str, comments: list[dict]) -> dict  # event "COMMENT"
def review_comments(self, full_name: str, number: int, review_id: int) -> list[dict]
def reply_to_comment(self, full_name: str, number: int, comment_id: int, body: str) -> dict
def review_threads(self, full_name: str, number: int) -> list[dict]   # GraphQL: [{"id","isResolved","first_comment_id"}]
def resolve_thread(self, thread_node_id: str) -> None                  # GraphQL resolveReviewThread

# pr_sync.py
def remote_branch_name(run_id: str, task_id: int, attempt: int) -> str   # attempt is 1-based
def diff_lines(patch: str) -> set[int]                                   # new-file line numbers present in a unified-diff patch
@dataclass
class PrRef: number: int; url: str; head_branch: str
class PrSync:
    def __init__(self, client: GitHubClient, db: DB, bus: EventBus, run_id: str, full_name: str,
                 owner: str, clock=time.monotonic, sleep=time.sleep) -> None
    def ensure_pr(self, task: PlanTask, attempt: int, base_branch: str, body: str) -> PrRef | None
        # reuses the open PR for this attempt's branch, else creates it; closes the previous attempt's PR with the
        # superseded comment; stores tasks.pr_number/pr_url/remote_branch; None (and github.sync_failed) on failure
    def post_review(self, pr: PrRef, commit_sha: str, threads: list[Thread], summary: str) -> None
        # inline when (file, line) in diff_lines(pr_files patch); file-level (subject_type "file") when the file is in the PR;
        # else a bullet in the body; 422 -> one retry with every comment as body bullets; records gh ids/urls on threads
    def post_reply(self, pr: PrRef, thread: Thread, reply: Reply) -> None
    def resolve(self, pr: PrRef, thread: Thread) -> None
    def flush(self) -> None   # retries failed operations recorded this run (≤3 tries each)
```
All mutations go through one throttle: at most 1 per second via the injected clock and sleep. `GitHubRateLimited` defers the operation to `flush`.

**Orchestrator wiring:** active when the run's `options.github_review` is set, `runs.github_repo` exists and `load_token` returns a token. Otherwise emit the decision `GitHub review off: not connected` once and run locally.
1. After the gate passes, call `commit_task(ctx, ctx.git, task, tr.branch)`, then `push_ref(tr.branch, remote_branch_name(run_id, task.id, tr.attempts + 1))`.
2. Call `ensure_pr`. The base is the target, or in review mode the newest reviewed task's `remote_branch`, falling back to the target.
3. After `run_developer_reply`, call `post_reply` for each reply. Push before the replies, so `fixed in <short sha>` refers to a pushed commit.
4. After the reviewer:
   - resolved or wont_fix threads → `resolve`;
   - kept-open threads → `post_reply` with the reviewer reply;
   - new threads → `post_review`.
5. Call `flush` at each round boundary.
6. Merge as today. In review mode, don't merge; the PR stays open.

If the PR can't be created, the task continues with the existing local flow, with the decision `GitHub unavailable — reviewed locally`.

- [ ] **Step 1: Write the failing tests** in `tests/test_github_pr.py`. Use a fake GitHub transport that records calls and keeps PR, review and thread state, a local bare remote, and the orchestrator fakes.
  - `test_remote_branch_names`.
  - `test_diff_lines`.
  - `test_review_placement`: inline / file-level / body.
  - `test_review_422_retries_as_body` (Review Focus 4).
  - `test_full_pr_flow`:
    - the branch is pushed fast-forward each round;
    - one PR per attempt, with the exact title;
    - the review is posted;
    - developer replies use the exact prefix and mention the pushed sha;
    - accepted threads are resolved via GraphQL;
    - a local `merge --no-ff` and target push happen;
    - REPORT.md lists the PR.
  - `test_new_attempt_new_branch_and_supersede`: the `-a2` branch gets a new PR, and the old PR is closed with the exact superseded comment.
  - `test_review_mode_stacks_and_never_merges`.
  - `test_github_failures_never_fail_the_task`: 500 / timeout / rate limit lead to `github.sync_failed`, the task still merges, and `flush` retries at most 3 times.
  - `test_throttle_one_per_second`.
  - `test_disconnect_mid_run_falls_back` (Review Focus 3).
  - `test_never_force_push`: no recorded git command contains `--force` or a `+` refspec.
- [ ] **Step 2: Run** `uv run pytest tests/test_github_pr.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/test_github_pr.py -q && uv run pytest -q -W error -p no:cacheprovider`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(github): one pull request per task with review threads mirrored and resolved`

### Task 5: Portal — connect GitHub and pick a repo on New Run

**Files:**
- Create: `portal/src/components/GitHubConnect.tsx` (dialog), `portal/src/components/RepoPicker.tsx`, tests
- Modify: `portal/src/api.ts`, `portal/src/types.ts`, `portal/src/pages/NewRun.tsx`, `portal/src/theme.css`

**Interfaces:**
- Consumes the Task 2 endpoints and the run-creation fields `github_repo` and `github_review`.

**New Run:**
- **Repository radios:** `GitHub` / `Paste URL` / `Empty repo`. GitHub is the default when `/api/github/status` says connected.
- **GitHub block when connected:**
  - "Connected as @login · Disconnect".
  - A Repo combobox: type to filter your repos, or type `owner/repo` or a GitHub URL and press Enter to look it up.
  - A Branch select, defaulting to the repo's `default_branch`.
  - When `can_push` is false: the text "You can't push to <full_name>." and a **Fork to my account** button. While forking it shows "Forking…". When done the fork is selected. `ready: false` shows "GitHub is still creating the fork — try again in a minute."
- **When not connected:** a **Connect with GitHub** button opens the dialog.
  - With `client_id_set`, it shows "Sign in with GitHub": the `user_code` large, a link to `verification_uri` (new tab), and "Waiting for approval…".
  - It polls `/device/poll` at the returned interval while open, and stops polling on close.
  - "Code expired — try again" and "Access denied" are shown on those statuses.
  - "Use a token instead" opens a password field, the hint `Fine-grained: Contents and Pull requests read/write, Metadata read · Classic: repo`, and **Connect**. Errors show in `role="alert"`.
  - Without `client_id_set`, only the token option is shown, plus the hint `Set GITHUB_CLIENT_ID to enable Sign in with GitHub`.
- **Pipeline section:** the "Review on GitHub (pull requests)" checkbox.
  - Enabled only when the source is GitHub with a repo picked, Push is on, and Run until isn't Spec/Plan.
  - Defaults to checked, except in "Review — no merge", where it defaults to unchecked with the hint "pushes each task's branch and opens stacked PRs; the target branch is never touched".
  - Disabled states show a one-line reason.
- **Submit:** for GitHub, send `github_repo`, `target_branch`, and `github_review` when checked. Paste URL and Empty repo behave as today.

- [ ] **Step 1: Write the failing tests:**
  - the source radios and their default;
  - the connect dialog: code shown; polls at the interval with fake timers; stops on close; expired/denied messages; the token fallback with success and 422;
  - repo filter, lookup on Enter, branches load with the default selected;
  - the fork flow, including `ready: false`;
  - the review checkbox enable/default rules, including review mode;
  - the submit fields;
  - `test_picker_empty_and_errors` (Review Focus 5): no repos → "No repositories found"; lookup 404 → the message in an alert.
- [ ] **Step 2: Run** `cd portal && npx vitest run src/pages/NewRun.test.tsx src/components/GitHubConnect.test.tsx src/components/RepoPicker.test.tsx`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `cd portal && npx vitest run && npx tsc --noEmit && npm run build`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(portal): connect GitHub, pick a repo and branch, review on GitHub option`

### Task 6: Portal — PR links and the review conversation

**Files:**
- Modify:
  - `portal/src/types.ts` and `api.ts`: `Task.pr_number` and `Task.pr_url`; `getReviewThreads(runId, task?)`.
  - `portal/src/components/TaskList.tsx`: a `PR #n` link when present.
  - `portal/src/pages/Changes.tsx`: a "Review" list per task card.
  - `portal/src/theme.css`.
- Test: extend `Changes.test.tsx`; add a TaskList test.

**Review list for each thread:**
- a status word (`open` / `resolved` / `won't fix`), the severity, `file:line` when present, and the comment text;
- the replies, each as `<Developer|Reviewer> · round <n>: <text>`, with the developer's `fixed` / `won't fix` / `not yet` shown;
- a "View on GitHub" link when `gh_url` is set.

The list refreshes through `useStreamInvalidation` on `review.verdict`, `task.status` and `decision` events.

- [ ] **Step 1: Write the failing tests:** the PR link renders with `href=pr_url`; the threads list shows status words, replies in order, and a GitHub link only when `gh_url` is set; an empty state reads "No review comments yet.".
- [ ] **Step 2: Run** the focused vitest files. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `cd portal && npx vitest run && npx tsc --noEmit && npm run build`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(portal): pull-request links and the review conversation per task`

### Task 7: Docs

**Files:** modify `README.md`, `docs/RUNBOOK.md`, `.env.example` (a commented `GITHUB_CLIENT_ID` line, with comments on their own lines), `docs/product/src/parts/*.html` (a short section, glossary entries and 2 FAQ entries), and rebuild `docs/product/AutoMinds-Product-Guide.{html,pdf}`.

The docs must cover the following. Verify every claim against the code.
- **Register a GitHub OAuth App:** GitHub → Settings → Developer settings → OAuth Apps → New. Any homepage and callback URL, e.g. `http://localhost:8100`. Tick **Enable Device Flow**. Copy the Client ID into `.env` as `GITHUB_CLIENT_ID`.
- **Token fallback permissions.**
- **Connecting from New Run.**
- **Forking the organizers' repo.**
- **What Review on GitHub does:** one PR per task, comments, replies and resolved threads. The PR is merged by the factory's push. Comments appear as the connected account.
- **Event-day advice:**
  - connect and fork on Friday;
  - if GitHub misbehaves, runs carry on locally;
  - `factory.review_threads: false` is the kill switch;
  - where to revoke the token.
- **The review conversation** in the portal's Changes page.

- [ ] **Step 1: Write**, verifying every claim against `autominds/github/*`, `autominds/api/github_routes.py`, `autominds/review_threads.py` and `portal/src/components/GitHubConnect.tsx`.
- [ ] **Step 2: Run** `bash docs/product/src/build.sh`. Render the changed pages with `pdftoppm -png -r 50` into the scratchpad and look at them.
- [ ] **Step 3: Commit** `docs: GitHub connection, pull-request review and the review conversation`
