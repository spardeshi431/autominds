# Factory optimization, part 1: baseline, focused reviewer, sharper spec

Date: 2026-12-11 (the day before the Buildathon). Size: small change. Approved in conversation:
"go with your pick, start with 1-3".

## Why

The one finished run (r-20261210-194654-4c45, task-management API, 6 tasks, 96 min) spent
12.0M of ~12.2M input tokens in the developer, and 62% of that (7.5M tokens, ~44 min) in
review-fix passes. 5 of 6 tasks were sent back three times, hit `max_review_rounds` and merged
anyway. Two causes, both visible in the artifacts:

- **Overlapping acceptance criteria.** The planner gave the same ACs to several tasks (task 3
  got AC-5 "protected endpoints need a JWT" and AC-10 "tests cover registration, login, CRUD,
  auth, validation"). The reviewer then demanded later tasks' work in earlier tasks.
- **Moving goalposts.** Each round raised brand-new `must` items about code it had already
  seen (Dockerfile → conftest isolation → PyYAML; contract names → 72-byte bcrypt → racy
  IntegrityError), many speculative.

The analyst's ACs are also vague ("receive a successful response") where hidden tests check
exact status codes and fields, and nothing has ever been scored on the bench, so no change can
be shown to help.

Judging weights put "feature shipped with tests passing" far above cost and time, so the
goal is fewer wasted passes **without** losing real catches (a contract-name mismatch caught in
review is exactly what the hidden tests check).

## Goals / non-goals / anti-goals

- Goals: a bench baseline; reviews that judge only the task in front of them; later rounds
  that check fixes instead of inventing new demands; testable, task-owned ACs.
- Non-goals (later, steps 4–5): trimming opencode's tools, raising JSON token caps, reworking
  the probe, parallel tasks.
- Anti-goal: a reviewer that waves through contract mismatches, broken builds or missing tests
  for the task's own ACs.

## Approaches considered

1. **Prompt + context changes (picked).** Tell the reviewer which later tasks own which ACs,
   tighten what counts as `must`, restrict rounds 2+ to fixes and regressions, show more
   surrounding code. Sharpen analyst and planner prompts. Low risk the day before the event.
2. Cut `max_review_rounds` to 1. Halves fix passes mechanically but also drops real catches in
   round 2; treats the symptom.
3. Enforce one-task-per-AC in plan validation. Loses checks (e.g. 422 on auth routes would
   only be checked on the task routes); prompts plus reviewer context get the benefit without
   the loss.

## Design

1. **Baseline.** Run `autominds bench` on `py-todo-api` and `greenfield-shortener` (profile
   `baseline`) from a separate checkout of `f448205` with its own data folder (the user's
   portal holds the lock on `data/`). Re-run with profile `focused-review` after the change and
   compare hidden tests passed, tokens and minutes. One sample per problem: token and time
   differences of tens of percent are meaningful, small hidden-test differences are not.
   Bench fix: the shortener's `hidden_cmd` uses `uv run --no-project --with requests --with
   pytest`, since the system `python3` has neither (the bench README already suggests this).
2. **Reviewer.**
   - `run_reviewer` takes the plan (optional). The prompt lists each AC with the other tasks
     that share it, and a "Later tasks" list: "do not ask for their work here".
   - `must` only for: a contract item named or shaped differently from the contract; code that
     will not build, import or pass its tests; a part of this task's ACs that the goal covers
     and the diff does not implement or test; a concrete security hole. Hypotheticals, edge
     cases the spec does not mention, style, docs, logging and checklist items are `should`.
     "When unsure, it is a `should`."
   - Round 2 and later: new `must` items only for regressions introduced by the latest fixes or
     a failing gate; everything else noticed now is `should`. Open threads are still decided.
   - The reviewer's diff has 20 lines of context (`git diff -U20`), falling back to the normal
     diff when the wider one exceeds the 30k-character limit. (Call: wider context instead of
     dumping whole files, which a 30k limit would truncate anyway.)
3. **Analyst.** Each AC is one observable behaviour a test can check: method, path, exact
   status code and response fields for an API; command, output and exit code for a CLI. Where
   the problem gives no status code, use the conventional one and record it under assumptions.
   No project-wide ACs ("tests cover…", "follows standards"): tests and standards apply to
   every task already. Same AC rule in `analyst_change.md`.
4. **Planner.** Prefer vertical slices (one feature end to end: model, logic, route, tests).
   Give each AC to the one task that makes it pass end to end; a task that only builds a part
   describes that part in `goal` and `tests_to_add`. Same rule in `replan.md`.

## Calls made (for the user to check)

- Dropped "skip the final review that can't send the task back": that review also enforces the
  unapproved-test-modification rule, and it costs ~50 s per task, not the big money.
- Added the round 2+ rule (not in the first list): the artifacts showed it is the main driver
  of the third pass.
- Wider diff context instead of full file contents (see above).

## Left to the builder

Exact prompt wording; test names; where the "shared with task N" text is built.
