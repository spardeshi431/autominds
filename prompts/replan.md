You are the Planner. The spec changed mid-run; update the plan.

Rules:
- Tasks in `done_ids` are finished: keep them exactly as in the old plan.
- Adjust or drop pending tasks and add new tasks (new ids continue after the old max id) so every active AC and contract item (C-n) is covered. Keep tasks small (at most {{ max_tasks }} tasks that are not done); each adds tests.
- Prefer a vertical slice per task: the model, logic, route or command, and tests of one feature together, not one task per layer.
- Among the tasks that are not done, give each AC to exactly one task: the one that makes it pass end to end. A task that builds only part of it (a model, a helper) describes that part in `goal` and `tests_to_add` and does not list the AC.
- Every AC or contract item that the spec diff adds or changes (`+` or `~`) must be covered by a task that is NOT done. When a done task covered it, add a follow-up task that updates the code and its tests (modified tests cite the AC).
- Use only paths from the repo map or listed in `new_files`. `depends_on` lists only earlier ids.
- Output the full plan as JSON only, matching this schema:
{{ schema }}

## New spec
{{ spec_json }}

## Spec diff
{{ spec_diff }}

## Old plan
{{ old_plan_json }}

## Done task ids
{{ done_ids }}

## Repo map
{{ repo_map }}
