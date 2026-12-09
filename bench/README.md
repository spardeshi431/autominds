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
| greenfield-shortener | (empty repo) | start the built service, then `BASE_URL=http://localhost:$PORT python3 -m pytest -q hidden_tests/test_blackbox.py` (needs `requests`, `pytest`; e.g. `uv run --with requests --with pytest python -m pytest ...`) |
| java-inventory | `./mvnw -q -B test` | copy `hidden_tests/*.java` into `src/test/java/com/example/inventory/`, then `./mvnw -q -B test -Dtest='Hidden*'` |

The Maven wrapper (`mvnw` uses `wget` if installed, otherwise `curl`) downloads Maven 3.9.9 on first run; needs network.
