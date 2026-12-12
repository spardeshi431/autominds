# GitHub integration: connect, pick a repo, review on pull requests (design)

## Intent
Starting a run should not require pasting a URL. Running one should not fail to push for lack of credentials. Review should read like a real code-review conversation that people can follow on GitHub.

The user connects AutoMinds to GitHub once from the portal. "Sign in with GitHub" uses the OAuth device flow, and pasting a token is the fallback. After that, New Run offers a repo and branch picker, including forking the organizers' repo.

The factory then:
- clones and pushes with that connection;
- opens one pull request per task and posts the reviewer's comments on it;
- has the developer agent reply to each comment ("fixed in abc123" / "won't fix, because…");
- has the reviewer re-check the replies and resolve the threads it accepts;
- merges.

The user chose to build all of it at once, the day before the event.

## Goals
1. **Connect from the portal.** "Sign in with GitHub" (device flow, needs `GITHUB_CLIENT_ID`) or "Use a token instead" (fine-grained or classic personal access token). There is one connected GitHub account per AutoMinds instance, and you can disconnect it.
2. **New Run repo source.** Choose GitHub (picker), Paste URL (today's field) or Empty repo. The picker covers:
   - your repos, searchable;
   - looking up any `owner/repo` or GitHub URL;
   - choosing a branch;
   - **Fork to my account** when you can't push to the chosen repo.
3. **Authenticated git.** Every clone, fetch and push to `github.com` uses the connection when one exists. This covers pasted github.com URLs too. The push failure in the last real run goes away.
4. **Review threads for every run (local).** Each reviewer comment becomes a thread. After each fix round the developer agent replies to every open thread. The next review decides, per thread, resolved or still open, and adds any new comments. The verdict is "approve" when no `must` thread is open. Threads, replies and decisions are stored in AutoMinds and shown in the portal.
5. **Review on GitHub (per-run option).** When the repo comes from GitHub:
   - the factory pushes the task branch and opens a PR into the target;
   - review comments go on the PR, inline on the line when the reviewer gives one, otherwise file-level, otherwise a PR comment;
   - developer and reviewer replies are posted to their threads, and accepted threads are resolved;
   - after approval the factory merges as today (`merge --no-ff` and push), which GitHub shows as the PR merged;
   - the Floor shows each task's PR link.

## Non-goals
- Reading or acting on comments humans write on the PR. Humans read the conversation; change requests still come through the portal or intake.
- GitHub App / bot identity. Comments appear as the connected user, labelled "AutoMinds reviewer" / "AutoMinds developer".
- Organisation policy management. If an organisation restricts OAuth apps, the token fallback or an org approval is the user's step.
- Webhooks, GitHub Actions, issues.
- Revoking the OAuth grant on disconnect. That needs the client secret. The docs tell the user where to revoke it.

## Anti-goals (a failure even if it "works")
- A GitHub problem (outage, rate limit, permission, bad token) stops, pauses or loses a run. It must degrade to local review plus a plain push.
- The token appears in a command line, the command audit (`tool_commands`), `.git/config`, a remote URL, an event, a log line, an API response or a tracked file, or is visible to the coding agent.
- A force-push of any branch.
- Default runs change behaviour when GitHub review is off. The only exception is the deliberate review-threads change (goal 4), which can be switched off with config.

## Constraints (from the code)
- **Merge.** `run_merge` commits the task (`commit_task`), then `merge_no_ff(branch, target)`, then `git.push(target)`. Before the merge, a task's changes are uncommitted: the gate and reviewer see the working tree against `base_ref`.
- **Retries.** `_fresh_branch` recreates the local task branch at a new start when an attempt restarts. Pushing that would need a force-push, and the shell deny-list forbids `git push … --force`.
- **Shell.** `Shell.run(..., env=...)` merges extra env vars into the command's process. The command string, but not the env, goes to `tool_commands` and events. The coding agent ("hands") runs with an allow-listed environment.
- **Secrets.** They live in `data/secrets.env` (0600) via `autominds/modelset.save_secret`.
- **ReviewItem** today is `{severity: must|should, file?, text, test_mod}` with no line. A review is `Review{verdict, items, test_modifications}`. Prompts live in `prompts/*.md`, rendered by `autominds.prompts.render`, and LLM calls carry `prompt_name`.
- **Limits.** `max_review_rounds` is 2 (3 reviews per attempt) and `max_fix_attempts` is 3.
- **Potato login** (already built) protects `/api/*` when on, which covers the new GitHub endpoints.
- **Tests.** They stay offline. The GitHub API is faked with `httpx.MockTransport`, and git remotes are local bare repos.

## Approaches
- **Connection** (user chose B with A as fallback):
  - A. Paste a token.
  - B. OAuth device flow ("Sign in with GitHub").
  - C. GitHub App bot.
- **Build order** (user chose all at once over two phases):
  - Two phases would have shipped connect, picker and push first, then pull-request review behind a switch.
  - All at once delivers everything together, accepting more risk the day before the event. It is mitigated by a per-run switch and a config kill switch.
- **Merging PRs:**
  - Merge through the GitHub API, then fetch and reset local state.
  - Or keep today's local `merge --no-ff` and push, which GitHub recognises as the PR merged.
  - **Chosen: keep the local merge.** It is proven, tested, works when GitHub is flaky, and adds no fetch/reset logic.
- **Retried attempts:**
  - Force-push the task branch, which is forbidden.
  - Or push each attempt to a new remote branch and open a new PR, closing the old one as superseded.
  - **Chosen: the new branch and PR.**

## Design

### Configuration
| Setting | Where | Meaning |
|---|---|---|
| `GITHUB_CLIENT_ID` | `.env` | Client ID of a GitHub OAuth App with **Device Flow enabled**. Unset means only the token option is offered. |
| `factory.review_threads` | `config/factory.yaml` | Default `true`. `false` restores today's review behaviour: each review starts fresh and there are no developer replies. |
| `GITHUB_TOKEN` | `data/secrets.env` (written by the portal) | The connection's token. Never typed by hand into tracked files. |
| `data/github.json` | written by the portal | Non-secret connection metadata: `{login, avatar_url, source: "oauth"|"token", scopes, connected_at}`. |

### Connecting (backend `autominds/github/` + `/api/github/*`)
- `POST /api/github/device/start`:
  - Calls `https://github.com/login/device/code` with `client_id` and `scope=repo`, Accept JSON.
  - Keeps `device_code` server-side.
  - Returns `{user_code, verification_uri, expires_in, interval}`.
- `POST /api/github/device/poll` polls `https://github.com/login/oauth/access_token` (grant type `urn:ietf:params:oauth:grant-type:device_code`):
  - `authorization_pending` returns `{status: "pending"}`.
  - `slow_down` returns `{status: "pending", interval}`.
  - `expired_token` returns `{status: "expired"}`.
  - `access_denied` returns `{status: "denied"}`.
  - A token is validated with `GET /user` and stored, then `{status: "connected", login, avatar_url}` is returned.
  - The portal polls at the given interval and never faster.
- `POST /api/github/token {token}`: validate with `GET /user` and store. A 401 from GitHub becomes 422 "GitHub rejected this token".
- `GET /api/github/status` returns `{connected, login, avatar_url, source, client_id_set}`. It never includes the token.
- `DELETE /api/github/connection` removes the token and metadata.
- `GET /api/github/repos?q=` returns up to 300 of your repos (`/user/repos?per_page=100&sort=updated`, at most 3 pages), filtered by `q`, as `{full_name, default_branch, private, can_push}`.
- `GET /api/github/repos/{owner}/{repo}` looks up any repo (404 becomes 404 "repo not found or not visible to this account").
- `GET /api/github/repos/{owner}/{repo}/branches` returns up to 300 branches.
- `POST /api/github/repos/{owner}/{repo}/fork`:
  - `POST /repos/{o}/{r}/forks`.
  - Then polls `GET /repos/{me}/{r}` every 2 s for up to 60 s.
  - Returns `{full_name, default_branch, ready}`.
- All GitHub HTTP calls go through one client: httpx, a 10 s timeout, `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`.
  - Failures map to: 401 → "not connected / token rejected"; 403 or 429 with rate-limit headers → back off; network → unreachable.
  - Errors never echo the token.

### Authenticated git
- When a token exists and the remote URL's host is `github.com`, every git command that talks to the remote (`clone`, `fetch`, `push`, `ls-remote`) gets these env vars:
  - `GIT_CONFIG_COUNT=1`
  - `GIT_CONFIG_KEY_0=http.https://github.com/.extraheader`
  - `GIT_CONFIG_VALUE_0=AUTHORIZATION: basic <base64("x-access-token:" + token)>`
  - `GIT_TERMINAL_PROMPT=0`
- Passed through `Shell.run(env=...)`. The token is never in the command string, `.git/config` or the remote URL.
- The coding agent's environment never contains it.

### New Run
- Repository source radios: **GitHub**, **Paste URL**, **Empty repo**.
  - GitHub is the default when connected; otherwise "Connect with GitHub" is shown in its place.
- **GitHub block:**
  - "Connected as @login · Disconnect".
  - A Repo combobox (search your repos, or type `owner/repo` or paste a URL to look it up).
  - A Branch select, defaulting to the repo's default branch.
  - When `can_push` is false: "You can't push to owner/repo. **Fork to my account**". The fork is then selected.
- **Connect dialog:**
  - "Sign in with GitHub" shows the code in large type, a link to the verification URI, and "Waiting for approval…". It closes on connect, with "Code expired — try again" or "Access denied" on failure.
  - "Use a token instead" opens a password field plus a hint listing the required permissions:
    - fine-grained: Contents RW, Pull requests RW, Metadata R;
    - classic: `repo`.
  - Without `GITHUB_CLIENT_ID`, only the token option appears, with a one-line hint on enabling sign-in.
- **Pipeline section:** a "Review on GitHub (pull requests)" checkbox.
  - Default on when the source is GitHub.
  - Disabled with a hint when the source isn't GitHub, when push is off, or when Run until is Spec or Plan.
- **Run creation** sends `repo_url=https://github.com/<full_name>.git`, `target_branch`, `github_repo=<full_name>` and `github_review=true|false`.
  - Stored in the new column `runs.github_repo` and in `RunOptions.github_review: bool = False`, which is in `options_json`.
  - The API rejects `github_review=true` without a connection, without `github_repo`, with push off, or with stop_after spec/plan (422 with a clear message).

### Review threads (all runs unless `factory.review_threads: false`)
- **Storage:**
  - Table `review_threads(id, run_id, task_id, attempt, opened_round, severity, file, line, text, status open|resolved|wont_fix, gh_comment_id, gh_thread_id, updated_at)`.
  - Table `review_replies(id, thread_id, author developer|reviewer, round, text, gh_comment_id, ts)`.
  - Threads belong to one attempt; a fresh attempt starts with none.
- **Reviewer** (prompt `reviewer`):
  - Additionally gets the attempt's open threads with their developer replies.
  - Returns:
    - `items`: new comments, each `{severity, file?, line?, text}`. `line` is a line number in the new version of the file.
    - `thread_decisions`: one `{thread_id, resolved: bool, note}` per open thread given.
  - The code applies the decisions: resolved → `resolved`; a `wont_fix` reply that the reviewer accepts → `wont_fix`; anything else stays open with a reviewer reply (the note).
  - **Verdict, computed in code:** `approve` when no `must` thread is open after decisions and new items. The test-change rule stays enforced in code exactly as today.
  - **Caps:** at most 12 new items per review, musts first. Decisions for unknown thread ids are ignored. An open thread with no decision stays open.
- **Developer replies** (new prompt `developer_reply`, role `developer`, `prompt_name="developer_reply"`):
  - Runs after the coding agent's fix round has passed the gate, and only when the attempt has open threads.
  - Input: the open threads, the diff of this round (from the previous review's state to now), and the gate summary.
  - Output: one `{thread_id, status: fixed|wont_fix|not_addressed, reply}` per thread, with a reply of at most 600 chars.
  - Stored as developer replies.
  - A malformed or failed reply call leaves the threads without replies, and the review still re-checks them. It never fails the task.
- **Round limits unchanged.** When the cap is reached, the task merges "with open review items" as today, and the open threads stay open (visible on GitHub).
- **Off** (`review_threads: false`): exactly today's behaviour (no threads, no replies, the reviewer gets no thread input).

### Review on GitHub (runs with `github_review`)
**Which pushes are allowed.** Task-branch pushes for PRs follow the run's push setting: `RunOptions.push`, or `factory.push` when that is unset. They do not follow `effective_push`, which keeps governing the target and is always off in review mode. The target branch is never pushed, merged or touched in review mode.

**Review mode with GitHub review.** In review mode (`stop_after=review`) the checkbox defaults to off but can be ticked. Its hint reads: "pushes each task's branch and opens stacked PRs; the target branch is never touched". The API's push-off rejection uses the run's push setting described above.

**Remote branch names** are unique per run: `autominds/<run_id>/task-N` for attempt 1 and `autominds/<run_id>/task-N-a<k>` for later attempts. The attempt number comes from the persisted task row, so a resumed run keeps the same names. If a push is still rejected (for example, non-fast-forward), it is a GitHub failure under the failure policy below: the task falls back to local review and the existing merge path, and a decision event says so.

Per attempt `k` of task `N`:
1. After the gate passes, commit the task (`commit_task`). Then push the local branch to its remote branch name as a normal fast-forward push (`git push origin <local>:<remote name>`).
2. Open a PR when none exists for this attempt:
   - head = that remote branch;
   - base = the target, or in review mode the previous task's remote branch (stacked);
   - title `AutoMinds: task N — <title>`;
   - body: task goal, acceptance criteria and a link back to the run.
   - When a newer attempt opens a PR, close the older attempt's PR with a comment "Superseded by #m — the factory restarted this task from the latest target."
3. **Post the review** as one PR review (`POST /pulls/{n}/reviews`, event `COMMENT`):
   - each new item with a file and a line inside the PR diff becomes an inline comment;
   - a file in the diff without a usable line becomes a file-level comment;
   - anything else becomes a bullet in the review body.
   - Comment text: `**AutoMinds reviewer** (must|should): <text>`.
   - Record `gh_comment_id`. Look up review thread ids with GraphQL (`pullRequest.reviewThreads { id comments(first:1){ nodes { databaseId } } }`) and record `gh_thread_id`.
4. **Developer replies:** `POST /pulls/{n}/comments/{gh_comment_id}/replies` with `**AutoMinds developer** (fixed|won't fix|not yet): <reply>`. The fix commit is pushed first and mentioned as `fixed in <short sha>`.
5. **Reviewer decisions:**
   - resolved → GraphQL `resolveReviewThread(threadId)`;
   - still open → reply `**AutoMinds reviewer**: still open — <note>`.
6. **Approval / cap reached:**
   - merge locally as today (`merge --no-ff`, push target). GitHub marks the PR merged.
   - In review mode the PR stays open, stacked, and is never merged.
   - The Floor task row shows `PR #n` (link), and REPORT.md lists the PR links.

**Failure policy:** every GitHub call is best-effort.
- GitHub mutations are throttled to at most 1 per second per run, and `Retry-After` / secondary rate limits are honoured by deferring.
- A failed call is recorded as a `github.sync_failed` event (no token) and retried at the next round boundary, up to 3 times.
- If the PR can't be created, the task continues with local threads and the existing merge and push. A decision event says "GitHub unavailable — reviewed locally".
- The run never waits on GitHub beyond the 10 s timeouts.

### Portal views
- **Floor:** a PR link per task when one exists.
- **Changes page:** each task card gains a "Review" list. Each thread shows status, severity, `file:line`, the comment, its replies (author and round), and a GitHub link when mirrored.

## Tests (offline)
- **Connection:**
  - device flow: start, pending, slow_down interval, expired, denied, connected;
  - token validate, both good and 401;
  - status never contains the token;
  - disconnect removes it.
- **Repos and forks:** repos, branches, lookup and fork polling against a fake GitHub (`httpx.MockTransport`).
- **Authenticated git:**
  - clone and push against a local bare repo still work;
  - the token appears in no `tool_commands.cmd` row, event payload, log line, `.git/config` or remote URL;
  - the coding agent's env has no token.
- **Run creation:** the validation rules for `github_review`.
- **Review threads:**
  - items become threads;
  - developer replies are stored;
  - reviewer decisions resolve or keep threads;
  - the verdict is computed from open musts;
  - the 12-item cap;
  - unknown ids are ignored;
  - a malformed `developer_reply` output still lets the review run;
  - `review_threads: false` gives exactly today's prompts and behaviour.
- **GitHub review flow** against a fake GitHub and a local bare remote:
  - branch pushed fast-forward per round;
  - PR opened once per attempt;
  - review posted with inline, file-level and body placement;
  - replies posted;
  - threads resolved via GraphQL;
  - a new attempt opens a new PR on `-a2` and closes the old one;
  - the local merge and push happen;
  - in review mode, stacked bases and no merge;
  - GitHub 500, timeout or rate limit falls back to local without failing the task;
  - throttling respects 1/s (with a fake clock);
  - no force-push is ever issued.
- **Portal:**
  - New Run source radios;
  - connect dialog (code shown, polling at the interval, denied/expired messages, token fallback);
  - repo search, branches and fork flow;
  - the review checkbox enable/disable rules;
  - Floor PR link;
  - Changes review threads list.

## Left to the builder
- Module layout under `autominds/github/`.
- The exact prompt wording.
- How the throttle is held per run.
- The GraphQL query details.
- Combobox implementation (no new npm dependencies).
- Test fixtures.

## Calls made by Claude (user may correct)
- Local merge and push instead of merging through the GitHub API.
- A new remote branch and PR per retried attempt, never a force-push.
- Review threads for every run, with a `factory.review_threads` kill switch.
- At most 12 new review items per round, musts first, to help reviews converge.
- `line` refers to the new version of the file; unusable lines fall back to file-level, then the PR body.
- "Review on GitHub" defaults on when the repo comes from GitHub.
- One connected account per AutoMinds; comments appear as that user, labelled by agent.
- OAuth scope `repo`. Fine-grained tokens need Contents RW, Pull requests RW, Metadata R.
- Up to 300 repos and 300 branches listed; any repo can be looked up by name.
- In review mode GitHub review is off by default but allowed. Task branches are pushed per the run's push setting, not `effective_push`, and the target is never touched.
- Remote task branch names include the run id, so a second run on the same repo never collides. A rejected push falls back to local review.
- The spec was checked by a separate builder-check reviewer. Its two questions (review-mode pushing, remote branch collisions) are settled above as calls.
