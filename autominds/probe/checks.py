"""The four tiny capability checks. Each returns a score in [0, 1]; a raise scores 0 upstream."""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from autominds.artifacts import Plan
from autominds.llm import extract_json
from autominds.stations.reviewer import Review

PYTEST_TIMEOUT_S = 60
MAX_TOKENS = 2048


@dataclass(frozen=True)
class ProbeCheck:
    name: str
    role: str
    run: Callable[[object, str], float]  # (llm, model_key) -> score in [0, 1]


def _ask(llm, model_key: str, prompt: str) -> str:
    return llm.text("probe", [{"role": "user", "content": prompt}], model_key=model_key,
                    max_tokens=MAX_TOKENS, temperature=0.0)


def json_plan(llm, model_key: str) -> float:
    reply = _ask(llm, model_key, (
        "Spec: build a CLI that prints 'hello world'. Reply with ONLY a JSON object "
        '{"version": 1, "tasks": [...]} where each task has: id (int), title, kind '
        "(scaffold|feature|test|deploy|fix), goal, acceptance (list of str), contract_items "
        "(list of str), files (list of str), new_files (list of str), tests_to_add (list of str), "
        "depends_on (list of int)."))
    try:
        plan = Plan.model_validate(extract_json(reply))
    except ValueError:  # JSON parse failure and pydantic ValidationError are both ValueErrors
        return 0.0
    return 1.0 if plan.tasks else 0.0


_TEST_ADD = "from solution import add\n\ndef test_add():\n    assert add(2, 3) == 5\n    assert add(-1, 1) == 0\n"
_CODE_FENCE = re.compile(r"```(?:python|py)?[ \t]*\n(.*?)```", re.DOTALL)


def bugfix(llm, model_key: str) -> float:
    reply = _ask(llm, model_key, (
        "This function is buggy:\n\n```python\ndef add(a, b):\n    return a - b\n```\n\n"
        f"It fails this test:\n\n```python\n{_TEST_ADD}```\n\n"
        "Reply with the complete fixed solution.py in one ```python block."))
    m = _CODE_FENCE.search(reply)
    code = m.group(1) if m else reply
    with tempfile.TemporaryDirectory(prefix="probe-bugfix-") as tmp:
        (Path(tmp) / "solution.py").write_text(code)
        (Path(tmp) / "test_solution.py").write_text(_TEST_ADD)
        try:
            proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                                  cwd=tmp, capture_output=True, text=True, timeout=PYTEST_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return 0.0
    return 1.0 if proc.returncode == 0 else 0.0


REVIEW_DIFF = """--- a/report.py
+++ b/report.py
@@ -1,6 +1,6 @@
 def total_prices(items):
     total = 0
-    for i in range(len(items)):
+    for i in range(1, len(items)):
         total += items[i].price
     return total
"""
_OFF_BY_ONE = re.compile(r"off[- ]by[- ]one|range\(1|skips?\b|first (item|element)|index 0|\[0\]|"
                         r"starts? (at|from) 1", re.IGNORECASE)


def review_catch(llm, model_key: str) -> float:
    reply = _ask(llm, model_key, (
        "Review this diff. It should sum the price of every item. Reply with ONLY JSON: "
        '{"verdict": "approve"|"changes_requested", "items": [{"severity": "must"|"should", '
        '"file": str, "text": str}], "summary": str}.\n\n' + REVIEW_DIFF))
    try:
        review = Review.model_validate(extract_json(reply))
    except ValueError:
        return 0.0
    return 1.0 if any(i.severity == "must" and _OFF_BY_ONE.search(i.text) for i in review.items) else 0.0


KEY_TERMS = ("cache", "ttl", "evict", "thread", "lock")


def _module_source() -> str:
    lines = ['"""A small thread-safe TTL cache with least-recently-used eviction."""',
             "import threading", "import time", "", "", "class TTLCache:",
             '    """Maps keys to values; entries expire after ttl seconds, oldest evicted when full."""',
             "", "    def __init__(self, capacity, ttl):",
             "        self.capacity, self.ttl = capacity, ttl", "        self._data = {}",
             "        self._lock = threading.Lock()", ""]
    for n in range(1, 18):
        lines += [f"    def op_{n}(self, key):",
                  f"        # step {n}: take the lock, drop expired entries, then touch key",
                  "        with self._lock:", "            self._expire()",
                  "            return self._data.get(key)", ""]
    lines += ["    def _expire(self):", "        now = time.monotonic()",
              "        for k in [k for k, (_, t) in self._data.items() if t < now]:",
              "            del self._data[k]"]
    return "\n".join(lines)


def summarize(llm, model_key: str) -> float:
    src = _module_source()
    reply = _ask(llm, model_key, "Summarise what this Python module does in 3-4 sentences.\n\n"
                 f"```python\n{src}\n```").lower()
    return sum(t in reply for t in KEY_TERMS) / len(KEY_TERMS)


CHECKS = [
    ProbeCheck("json_plan", "planner", json_plan),
    ProbeCheck("bugfix", "developer", bugfix),
    ProbeCheck("review_catch", "reviewer", review_catch),
    ProbeCheck("summarize", "scout", summarize),
]
