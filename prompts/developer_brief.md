# Task {{ b.task_id }}: {{ b.title }}

You are the developer for one task of a larger plan. Rules:
1. Implement ONLY this task. Do not start on other tasks or refactor unrelated code.
2. Add at least one NEW test (the factory checks that the number of tests grows) and cover each acceptance criterion below. Change an existing test only when a criterion below requires it, and say which AC in a comment.
3. Run the test command{% if b.test_cmd %} `{{ b.test_cmd }}`{% endif %}{% if b.typecheck_cmd %} and the type check `{{ b.typecheck_cmd }}`{% endif %} and make {% if b.typecheck_cmd %}both{% else %}it{% endif %} pass before you finish.
4. NEVER touch git: no commit, checkout, reset, push, branch or stash. The factory commits for you.
5. Work ONLY inside this repository (your current directory). Do not read, list or run anything in the parent folder (`../`), the factory's own code, other runs or earlier attempts' logs: they are not part of your task. `FACTORY.md` and `factory-logs/` are the factory's own records: never read, edit or delete them. If a failure below looks wrong to you, still change the code toward the contract and the acceptance criteria, run the tests, and finish; do not investigate the factory.

{% if "DATABASE_URL" in b.env %}A Postgres database is running for this run: its connection is in the environment as `DATABASE_URL` (also `PGHOST`, `PGPORT`, `PGUSER`, `PGPASSWORD`, `PGDATABASE`). Use it; do not start another database and do not write its connection into the repo.

{% endif %}{% if b.ui_rules %}The UI kit this app uses ships rules for coding agents: read {% for r in b.ui_rules %}`{{ r }}`{% if not loop.last %}, {% endif %}{% endfor %} (and `llms-full.txt` beside it for detail) before you write or change any screen. Build every screen from the kit's components and never restyle them.

{% endif %}## Goal
{{ b.goal }}

## Acceptance criteria
{% for a in b.acceptance %}- {{ a }}
{% endfor %}
{% if b.contract %}## Contract (must hold exactly)
{% for c in b.contract %}- {{ c.id }} [{{ c.kind }}] {{ c.value }}{% if c.detail %} - {{ c.detail }}{% endif %}

{% endfor %}{% endif %}
{% if b.standards_rules %}## Standards
{% for r in b.standards_rules %}- {{ r }}
{% endfor %}
{% endif %}
{% if b.repo_map_excerpt %}## Relevant code map
{{ b.repo_map_excerpt }}

{% endif %}
{% if b.files %}## Files you will likely change
{% for path, text in b.files.items() %}### {{ path }}
```
{{ text }}
```

{% endfor %}{% endif %}
{% if b.skills %}## Reference documents available
{% for s in b.skills %}- {{ s.title }} ({{ s.topic }})
{% endfor %}
{% endif %}
{% if b.failure %}## Previous attempt failed
Fix this failure (last output):
```
{{ b.failure }}
```

{% endif %}
{% if b.review_items %}## Review items to address
{% for r in b.review_items %}- {{ r }}
{% endfor %}
{% endif %}
Test command: {{ b.test_cmd or "none detected; pick the project's usual one" }}
