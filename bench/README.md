# Bench problems

Four rehearsal problems, each `bench/problems/<name>/`:

- `problem.yaml` (keys: name, repo_dir, problem_file, change_request_file, change_request_after_min, time_budget_min, hidden_tests_dir, hidden_copy_to, hidden_cmd, needs_deploy)
- `problem.md`, `change_request.md` (shown to the factory; hidden tests cover both)
- `repo/` a complete starting project (own README, `.gitignore`, passing tests); `hidden_tests/` acceptance tests that fail on the starting code.

Do manual checks in a tmp copy, never inside `repo/`.

| problem | green check (in copy of repo/) | red check (copy hidden_tests to `hidden_copy_to`, then) |
|---|---|---|
| py-todo-api | `python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt && .venv/bin/python -m pytest -q` | `.venv/bin/python -m pytest -q hidden_tests` |
| node-notes-app | `npm ci && npm test` | `npx vitest run hidden_tests` |
| greenfield-shortener | (empty repo) | start the built service, then `BASE_URL=http://localhost:$PORT uv run --no-project --with requests --with pytest python -m pytest -q hidden_tests/test_blackbox.py` (the bench runs the same command, so no system `pytest` or `requests` is needed) |
| java-inventory | `./mvnw -q -B test` | copy `hidden_tests/*.java` into `src/test/java/com/example/inventory/`, then `./mvnw -q -B test -Dtest='Hidden*'` |
| ts-pnpm-notes | start a Postgres and `export DATABASE_URL=...`, then `pnpm install && pnpm run db:migrate && pnpm run typecheck && pnpm test` | copy `hidden_tests/*` into `src/hidden/`, then `npx vitest run src/hidden` |

The Maven wrapper (`mvnw` uses `wget` if installed, otherwise `curl`) downloads Maven 3.9.9 on first run; needs network.

`ts-pnpm-notes` checks pnpm, Postgres and the type check: the factory sees the `pg` dependency, starts a throwaway Postgres in Docker for the run (`factory.postgres_image`, default `postgres:15`) and gives its `DATABASE_URL` to every repo command, the developer and the deployed app; the hidden tests get a database of their own. It needs Docker and network for the first `pnpm install`.

A problem with no change request sets both `change_request_file` and `change_request_after_min` to `null` (and has no change_request.md).

`reference.patch` (where present) is a known-good solution of problem + change request: `git apply` it to a committed copy of `repo/` to re-check the hidden tests.

## mvnw download and wget/TLS
`mvnw` prefers `wget` when installed. On machines where `wget` fails TLS verification (unknown CA, e.g. behind a proxy) the first `./mvnw` fails with "wget: Failed to fetch". Either fix wget's CA config, or pre-warm `~/.m2/wrapper` once by running `./mvnw -v` with a wget-to-curl shim on PATH (curl verifies TLS properly):

    mkdir -p /tmp/shim && cat > /tmp/shim/wget <<'EOF'
    #!/bin/bash
    url=""; out=""
    while [ $# -gt 0 ]; do case "$1" in -O) out="$2"; shift 2;; -*) shift;; *) url="$1"; shift;; esac; done
    exec curl -fsSL -o "$out" "$url"
    EOF
    chmod +x /tmp/shim/wget
    PATH=/tmp/shim:$PATH ./mvnw -v

After pre-warming, plain `./mvnw` finds the cached Maven and does not download again.

## Running the bench
`uv run autominds bench [--problems GLOB]` [--profile NAME] [--models PATH]` (GLOB may be absolute, so a bench lane in its own worktree can run another checkout's problems) runs matching problems sequentially (default glob `bench/problems/*`), copying each repo into an isolated git repo with a bare remote under `runs/bench-src/`, injecting the change request mid-run, and scoring the hidden tests in a fresh clone. `--profile` is only a label stored on the `bench_results` rows; `--models PATH` loads an alternate `models.yaml` for that session. Needs `OPENROUTER_API_KEY`.
