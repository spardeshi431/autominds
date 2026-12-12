# Review task {{ task.id }}: {{ task.title }}

You are the code reviewer. You did not write this change. Review the diff against the acceptance criteria and the contract.

## Goal
{{ task.goal }}

## Acceptance criteria
{% for a in acs %}- {{ a }}
{% endfor %}
{% if contract %}## Contract (must hold exactly)
{% for c in contract %}- {{ c }}
{% endfor %}
{% endif %}
{% if later %}## Later tasks (not this change's job)
These tasks come after this one. Do not ask for their work here.
{% for t in later %}- {{ t }}
{% endfor %}
{% endif %}{% if checklist %}## Review checklist
{{ checklist }}

{% endif %}
## Gate result
- lint: {{ lint }}
{% if tests_line %}- tests: {{ tests_line }}
{% endif %}{% if verified %}- contract items found in the code: {{ verified }}
{% endif %}{% if already_built %}- this change edits only test files: the code its goal describes is already in the repository (an earlier task built it; every contract item above was found and the whole suite passes). Judge whether the new tests check this task's acceptance criteria; never ask for code that is already there.
{% endif %}
{% if modified_existing %}## Existing tests modified in this change
{% for f in modified_existing %}- {{ f }}
{% endfor %}
For EVERY file above, add an entry to `test_modifications`: set `approved` true and `ac` to the id of the active AC or of the contract item above that requires the change (a changed signature has to update the tests that call it). Set `approved` false only when the change weakens or removes an existing check that no AC or contract item asks to change, and give the reason; new tests added to an existing file are approved, whichever task they cover. A modified existing test with no approval will be rejected.

{% endif %}
{% if open_threads %}## Open review threads
You opened these threads in earlier rounds of this change; the replies since are listed under each. Decide EVERY thread below by its id in `thread_decisions`:
- `"resolved": true` when the diff now fixes it, or when you accept the developer's `wont_fix` reason;
- `"resolved": false` with a `note` that says exactly what is still missing.
Do not repeat an open thread as a new item.

{% for t in open_threads %}- #{{ t.id }} ({{ t.severity }}){% if t.file %} {{ t.file }}{% if t.line %}:{{ t.line }}{% endif %}{% endif %}: {{ t.text }}
{% for r in t.replies %}  - {{ r.author }}, round {{ r.round }}{% if r.status %} ({{ r.status }}){% endif %}: {{ r.text }}
{% endfor %}{% endfor %}
{% endif %}## Rules
- Judge only what this task's goal covers. Work that belongs to a later task is not missing here, and work done early for a later task is not a defect: never ask to remove working code or its tests because a later task covers them.
- The diff shows only this change; the rest of the repository already exists (the starting code and earlier tasks), and the gate ran the whole test suite on it. Something absent from the diff is not missing: never ask for a file or symbol to appear in the diff, and never request changes only because the change is small or adds only tests.
- A `must` item is only one of:
  1. a contract item above that is missing, misspelled, or shaped differently from the contract;
  2. code that will not build, import or start, or that makes tests fail;
  3. a part of this task's acceptance criteria that the diff implements differently (another status code, field or output) or without a test, or that is neither in the diff nor among the contract items found in the code;
  4. a concrete security hole: a way around authentication, a secret in the code, an injection.
- The gate's lint decides lint and formatting (unused imports, import order, line length): when lint is `ok`, such a finding is never `must`, and an open thread about one is resolved.
- Everything else is `should`: hypothetical scenarios, edge cases the spec does not mention, style, names that are not in the contract, docs, logging, and the review checklist. When unsure, use `should`.
{% if followup %}- You already reviewed this change. A NEW `must` item is allowed only for a defect that the latest fixes introduced, or one under rule 1 or 2 above; anything else you notice now is `should`.
{% endif %}- Use verdict `changes_requested` if there is any `must` item, otherwise `approve`.
{% if threads %}- `items` are NEW problems only, not already covered by an open thread: at most 12 new items, `must` items first.
- Give `line` as the line number in the NEW version of the file when you can, otherwise null.
- Every open `must` thread blocks the merge until you resolve it.
{% endif %}
## Diff
```diff
{{ diff }}
```

Reply with JSON only:
{"verdict": "approve" | "changes_requested",
 "items": [{"severity": "must" | "should", "file": "path or null", {% if threads %}"line": 12 | null, {% endif %}"text": "..."}],
 "test_modifications": [{"file": "path", "approved": true, "ac": "AC-1", "reason": "..."}],
{% if threads %} "thread_decisions": [{"thread_id": 3, "resolved": true | false, "note": "what is still missing"}],
{% endif %} "summary": "one or two sentences"}
