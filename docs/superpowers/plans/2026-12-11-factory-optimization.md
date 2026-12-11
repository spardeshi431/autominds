# Factory Optimization Part 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fewer wasted review-fix passes and testable, task-owned acceptance criteria, measured on the bench.

**Architecture:** Prompt and context changes only: the reviewer learns which later tasks own which ACs, gets a stricter `must` rule and a follow-up-round rule, and sees a wider diff; the analyst and planner prompts ask for testable, single-owner ACs. One bench fix so the shortener's hidden tests can run.

**Tech Stack:** Python 3.12, Jinja prompts in `prompts/`, pytest (`uv run pytest`).

**Spec:** `docs/superpowers/specs/2026-12-11-factory-optimization-design.md`

## Global Constraints

- `review_threads: false` must keep working: every new reviewer input is optional.
- The test-modification rule (`_apply_rules`) and the 30,000-character `DIFF_LIMIT` stay as they are.
- No change to `max_review_rounds`, plan validation or the gate.

## Review Focus

- A plan of one task (no later tasks, no shared ACs): the prompt has no empty "Later tasks" heading. Test in Task 2.
- `plan=None` (old callers, tests): the prompt renders as today plus the new rules. Test in Task 2.
- A wide diff larger than `DIFF_LIMIT`: the normal diff is used instead, not a truncated wide one. Test in Task 3.
- First review in threads mode (`open_threads=[]`): no follow-up rule. Test in Task 2.

---

### Task 1: Shortener hidden tests run without a system pytest

**Files:**
- Modify: `bench/problems/greenfield-shortener/problem.yaml` (`hidden_cmd`)
- Modify: `bench/README.md` (the greenfield row's red check)

- [ ] **Step 1:** Set `hidden_cmd: "uv run --no-project --with requests --with pytest python -m pytest -q hidden_tests/test_blackbox.py"`; update the README row to name the same command.
- [ ] **Step 2:** Run `uv run pytest -q tests/test_bench.py`. Expected: all pass.
- [ ] **Step 3:** Commit `fix(bench): shortener hidden tests bring their own requests and pytest`.

### Task 2: Reviewer judges only its own task

**Files:**
- Modify: `autominds/stations/reviewer.py` (`run_reviewer`)
- Modify: `prompts/reviewer.md`
- Modify: `autominds/orchestrator.py:1372` (pass `plan=st.plan`)
- Test: `tests/test_reviewer.py`

**Interfaces:**
- Produces: `run_reviewer(ctx, task, spec, diff, gate, checklist, developer_model_key, round_no, open_threads=None, on_review=None, plan: Plan | None = None) -> Review`
- Template variables added: `later: list[str]` (`"5: Task routes"`), `followup: bool`. Each `acs` line gains ` (shared with task 5: judge only this task's part)` when other tasks list the same AC (ids comma-joined, ascending).
- `followup = bool(open_threads) if open_threads is not None else round_no > 1`

- [ ] **Step 1: Write failing tests**

```python
def _plan():
    return Plan(tasks=[_task(), PlanTask(id=2, title="Task routes", kind="feature", goal="g",
                acceptance=["AC-1"], contract_items=[], files=[], tests_to_add=[])])

def test_reviewer_prompt_names_later_tasks_and_shared_acs(ctx_factory):
    ctx = ctx_factory(); ctx.llm.script["reviewer"] = [Review(verdict="approve", summary="")]
    run_reviewer(ctx, _task(), _spec(), "+x", _gate(), "", "qwen3-coder", 1, plan=_plan())
    p = ctx.llm.calls[0]["messages"][0]["content"]
    assert "AC-1: adds (shared with task 2: judge only this task's part)" in p
    assert "- 2: Task routes" in p and "Later tasks" in p
    assert "When unsure, use `should`" in p and "already reviewed this change" not in p

def test_reviewer_prompt_without_plan_has_no_later_tasks(ctx_factory):
    # plan=None and a one-task plan both: no "Later tasks" heading, plain "AC-1: adds" line

def test_reviewer_followup_rule_only_on_followup_rounds(ctx_factory):
    # open_threads=[] round 1 -> no "already reviewed this change"
    # open_threads=[one Thread] -> present; open_threads=None, round_no=2 -> present
```

- [ ] **Step 2:** Run `uv run pytest -q tests/test_reviewer.py`. Expected: the three new tests FAIL (unexpected keyword `plan` / missing text).
- [ ] **Step 3:** Implement in `run_reviewer`; in `prompts/reviewer.md` add the "Later tasks (not this change's job)" section after the contract (only when `later`), and replace the first `## Rules` bullet with:
  - Judge only what this task's goal covers; work of a later task listed above is not missing here.
  - A `must` item is only: (1) a contract item above missing, misspelled or shaped differently; (2) code that will not build, import or start, or makes tests fail; (3) a part of this task's acceptance criteria the diff does not implement, or implements without a test; (4) a concrete security hole (auth bypass, secret in code, injection).
  - Everything else is `should`: hypothetical scenarios, edge cases the spec does not mention, style, names not in the contract, docs, logging, the review checklist. When unsure, use `should`.
  - When `followup`: "You already reviewed this change. A NEW `must` item is allowed only for a defect the latest fixes introduced; anything else you notice now is `should`."
- [ ] **Step 4:** Pass `plan=st.plan` from the orchestrator's reviewer `partial`.
- [ ] **Step 5:** Run `uv run pytest -q tests/test_reviewer.py tests/test_orchestrator.py tests/test_review_threads.py`. Expected: all pass.
- [ ] **Step 6:** Commit `feat(review): judge only the task's own scope, stricter must, follow-up rounds check fixes`.

### Task 3: Reviewer sees 20 lines of context

**Files:**
- Modify: `autominds/workspace/git.py` (`Git.diff`)
- Modify: `autominds/stations/reviewer.py` (new `review_diff`)
- Modify: `autominds/orchestrator.py` (reviewer gets `review_diff(...)`; developer replies keep the plain diff)
- Test: `tests/test_git.py`, `tests/test_reviewer.py`

**Interfaces:**
- Produces: `Git.diff(base: str, head: str | None = "HEAD", context: int | None = None) -> str` (`-U{context}` when given); `review_diff(git: Git, base: str) -> str` in `reviewer.py`, `REVIEW_CONTEXT_LINES = 20`.

- [ ] **Step 1: Write failing tests**
  - `test_diff_with_context_shows_more_lines` (test_git): a 30-line file, change line 15; `git.diff(base, None, context=20)` contains line 1 and line 30, the default diff does not.
  - `test_review_diff_falls_back_when_too_wide` (test_reviewer): a fake git whose `diff(..., context=20)` returns `"w" * 30_001` and plain `diff` returns `"+x"`; `review_diff` returns `"+x"`. Under the limit it returns the wide one.
- [ ] **Step 2:** Run them. Expected: FAIL (`context` unexpected / `review_diff` missing).
- [ ] **Step 3:** Implement; in the orchestrator, pass `review_diff(ctx.git, tr.base_ref)` to `run_reviewer` only.
- [ ] **Step 4:** Run `uv run pytest -q tests/test_git.py tests/test_reviewer.py tests/test_orchestrator.py`. Expected: all pass.
- [ ] **Step 5:** Commit `feat(review): reviewer diff carries 20 lines of context when it fits`.

### Task 4: Testable, single-owner acceptance criteria

**Files:**
- Modify: `prompts/analyst.md`, `prompts/analyst_change.md`, `prompts/planner.md`, `prompts/replan.md`
- Test: `tests/test_analyst.py`, `tests/test_planner.py`

- [ ] **Step 1: Write failing tests** asserting the rendered prompts contain the key phrases:
  - analyst and analyst_change: `"exact status code"` and `"No project-wide criteria"`.
  - planner and replan: `"vertical slice"` and `"exactly one task"`.
- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Add to both analyst prompts: each AC is one observable behaviour a test can check (API: method, path, exact status code, response fields; CLI: command, output, exit code); use the problem's numbers and names; where the problem gives no status code, use the conventional one and record it under `assumptions`; no project-wide criteria such as "tests cover …" or "follows the standards" (tests and standards apply to every task already). Add to both planner prompts: prefer a vertical slice per task (model, logic, route and tests of one feature); give each AC to exactly one task, the one that makes it pass end to end; a task that builds only a part describes it in `goal` and `tests_to_add` and lists no AC for it.
- [ ] **Step 4:** Run `uv run pytest -q`. Expected: all pass.
- [ ] **Step 5:** Commit `feat(spec): testable ACs with exact codes, one owning task per AC`.

### Task 5: Measure

- [ ] **Step 1:** When the baseline bench finishes, run the same two problems from the main checkout's code (own data folder, port 8102) with profile `focused-review`.
- [ ] **Step 2:** Compare per problem: hidden passed/total, tokens, minutes, review rounds per task, developer passes. Report to the user with the one-sample caveat.
