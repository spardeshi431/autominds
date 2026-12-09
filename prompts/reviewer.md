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
{% if checklist %}## Review checklist
{{ checklist }}

{% endif %}
## Gate result
- lint: {{ lint }}

{% if modified_existing %}## Existing tests modified in this change
{% for f in modified_existing %}- {{ f }}
{% endfor %}
For EVERY file above, add an entry to `test_modifications`: set `approved` true and `ac` to the active AC id that requires the change, or set `approved` false with a reason. A modified existing test with no approval will be rejected.

{% endif %}
## Rules
- List a `must` item only for a real defect: an unmet acceptance criterion, a broken contract item, a bug, or a security problem. Use `should` for style or minor suggestions.
- Use verdict `changes_requested` if there is any `must` item, otherwise `approve`.

## Diff
```diff
{{ diff }}
```

Reply with JSON only:
{"verdict": "approve" | "changes_requested",
 "items": [{"severity": "must" | "should", "file": "path or null", "text": "..."}],
 "test_modifications": [{"file": "path", "approved": true, "ac": "AC-1", "reason": "..."}],
 "summary": "one or two sentences"}
