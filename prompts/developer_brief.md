# Task {{ b.task_id }}: {{ b.title }}

You are the developer for one task of a larger plan. Rules:
1. Implement ONLY this task. Do not start on other tasks or refactor unrelated code.
2. Add at least one NEW test (the factory checks that the number of tests grows) and cover each acceptance criterion below. Change an existing test only when a criterion below requires it, and say which AC in a comment.
3. Run the test command{% if b.test_cmd %} `{{ b.test_cmd }}`{% endif %} and make it pass before you finish.
4. NEVER touch git: no commit, checkout, reset, push, branch or stash. The factory commits for you.

## Goal
{{ b.goal }}

## Acceptance criteria
{% for a in b.acceptance %}- {{ a }}
{% endfor %}
{% if b.requirements %}## Requirements these criteria deliver (deliver them in full, on the named surface)
{% for r in b.requirements %}- {{ r }}
{% endfor %}
{% endif -%}
{% if b.contract %}## Contract (must hold exactly)
{% for c in b.contract %}- {{ c.id }} [{{ c.kind }}] {{ c.value }}{% if c.detail %} - {{ c.detail }}{% endif %}

{% endfor %}{% endif %}
{% if b.repo_rules %}## Repo rules (verbatim from the repo's docs; never break one unless a decision below overrides it)
{% for r in b.repo_rules %}- {{ r }}
{% endfor %}
{% endif -%}
{% if b.decisions %}## Decisions and assumptions of the spec
{% for d in b.decisions %}- {{ d }}
{% endfor %}
{% endif -%}
{% if b.standards_rules %}## Standards
{% for r in b.standards_rules %}- {{ r }}
{% endfor %}
{% endif %}
{% if b.commands %}## Commands
{% for k, v in b.commands.items() %}- {{ k }}: `{{ v }}`
{% endfor %}
{% endif -%}
{% if b.repo_map_excerpt %}## Relevant code map
{{ b.repo_map_excerpt }}

{% endif %}
{% if b.files %}## Files you will likely change
{% for path, text in b.files.items() %}### {{ path }}
```
{{ text }}
```

{% endfor %}{% endif %}
{% if b.other_files %}## Other files you will likely change (read them yourself)
{% for p in b.other_files %}- {{ p }}
{% endfor %}
{% endif -%}
{% if b.new_files %}## New files to create
{% for p in b.new_files %}- {{ p }}
{% endfor %}
{% endif -%}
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
