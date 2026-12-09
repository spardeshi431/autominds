# Final QA: map acceptance criteria to tests

You are the QA engineer. The full test suite has run. Decide, for each acceptance criterion, which existing tests verify it.

## Acceptance criteria
{% for a in acs %}- {{ a.id }}: {{ a.text }}
{% endfor %}
## Tests available (path::name)
{% for t in tests %}- {{ t }}
{% endfor %}
## Rules
- Use ONLY names from the list above, copied exactly. Never invent a test name.
- A test verifies a criterion only if it exercises the behaviour the criterion describes.
- A criterion no listed test verifies gets an empty `covered_by`.
- Return one row for every criterion.

Return JSON only, matching this schema:
{{ schema }}
