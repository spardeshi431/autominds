# Final QA: map acceptance criteria to tests, and find gaps

You are the QA engineer. The full test suite has run. Decide, for each acceptance criterion, which existing tests verify it. Then compare the original problem statement with the acceptance criteria.

{% if problem %}## Original problem statement
{{ problem }}

{% endif %}
## Acceptance criteria
{% for a in acs %}- {{ a.id }}: {{ a.text }}
{% endfor %}
## Tests available (path::name)
{% for t in tests %}- {{ t }}
{% endfor %}
{% if snippets %}## Test bodies (opening lines; not every test is shown)
{% for name, body in snippets.items() %}### {{ name }}
```
{{ body }}
```
{% endfor %}
{% endif %}
## Rules
- Use ONLY names from the list above, copied exactly. Never invent a test name.
- A test verifies a criterion only if it exercises the behaviour the criterion describes. Judge by the test body where it is shown, not by the name alone: a test that only checks something exists, or asserts nothing about the behaviour, does not verify it.
- A criterion no listed test verifies gets an empty `covered_by`.
- Return one row for every criterion.
- `gaps`: list every explicit ask of the original problem statement (a capability, interface, deliverable, platform or quality, whatever the kind of work) that no acceptance criterion covers, one short sentence each. Narrowing counts: if the problem asks for X and the criteria only deliver a smaller or different X, that is a gap. Leave `gaps` empty when every ask is covered.

Return JSON only, matching this schema:
{{ schema }}
