"""The capability checks. Each returns a score in [0, 1]; a raise scores 0 upstream (its message
becomes the row's error)."""
from __future__ import annotations

import json
import random
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from autominds.artifacts import Plan
from autominds.db import now_iso
from autominds.hands.base import _kill_group, child_env
from autominds.llm import extract_json
from autominds.stations.reviewer import Review

PYTEST_TIMEOUT_S = 60
MAX_TOKENS = 2048


@dataclass(frozen=True)
class ProbeCheck:
    name: str
    role: str
    run: Callable[[object, str], float]  # (llm, model_key) -> score in [0, 1]


def _ask(llm, model_key: str, prompt: str, check: str = "") -> str:
    return llm.text("probe", [{"role": "user", "content": prompt}], model_key=model_key,
                    max_tokens=MAX_TOKENS, temperature=0.0,
                    prompt_name=f"probe:{check}" if check else "probe")


def json_plan(llm, model_key: str) -> float:
    reply = _ask(llm, model_key, (
        "Spec: build a CLI that prints 'hello world'. Reply with ONLY a JSON object "
        '{"version": 1, "tasks": [...]} where each task has: id (int), title, kind '
        "(scaffold|feature|test|deploy|fix), goal, acceptance (list of str), contract_items "
        "(list of str), files (list of str), new_files (list of str), tests_to_add (list of str), "
        "depends_on (list of int)."), "json_plan")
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
        "Reply with the complete fixed solution.py in one ```python block."), "bugfix")
    m = _CODE_FENCE.search(reply)
    code = m.group(1) if m else reply
    with tempfile.TemporaryDirectory(prefix="probe-bugfix-") as tmp:
        (Path(tmp) / "solution.py").write_text(code)
        (Path(tmp) / "test_solution.py").write_text(_TEST_ADD)
        code_, timed_out, tail, ms = _run_pytest(Path(tmp))
    db = getattr(getattr(llm, "gateway", None), "db", None)
    if db is not None:  # one audit row per run, like Shell.run
        db.insert("tool_commands", run_id=str(llm.run_id).split("/")[0], agent="probe", task_id=None,
                  ts=now_iso(), cmd="pytest -q (probe bugfix)", cwd=tmp, exit_code=code_,
                  duration_ms=ms, timed_out=int(timed_out), output_tail=tail[-20_000:])
    return 1.0 if code_ == 0 and not timed_out else 0.0


def _run_pytest(tmp: Path) -> tuple[int, bool, str, int]:
    """Model-written code: scrubbed env (no API keys), own process group, killed on timeout."""
    env = child_env({"HOME": str(tmp), "PYTHONDONTWRITEBYTECODE": "1"})
    start = time.monotonic()
    proc = subprocess.Popen([sys.executable, "-I", "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                            cwd=tmp, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=PYTEST_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_group(proc)
        out, _ = proc.communicate()
    finally:
        _kill_group(proc)
    code = 124 if timed_out else proc.returncode
    return code, timed_out, (out or b"").decode("utf-8", errors="replace"), int((time.monotonic() - start) * 1000)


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
        '"file": str, "text": str}], "summary": str}.\n\n' + REVIEW_DIFF), "review_catch")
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
                 f"```python\n{src}\n```", "summarize").lower()
    return sum(t in reply for t in KEY_TERMS) / len(KEY_TERMS)


# ---- checks that call the gateway directly: this model only, the raw response ----------------

class Unavailable(Exception):
    """The model cannot be used right now (quota spent, not served, key refused)."""


_UNAVAILABLE = {401: "API key refused (HTTP 401)", 402: "no credits left (HTTP 402)",
                403: "access refused (HTTP 403)", 404: "not served by the provider (HTTP 404)",
                410: "no longer served (HTTP 410)", 429: "rate limit or request quota spent (HTTP 429)"}


def _raw(llm, model_key: str, body: dict, check: str) -> dict:
    """One completion from exactly this model (no fallback: another model's answer would be
    scored as this one's). Transient errors are still retried by the gateway."""
    gateway = getattr(llm, "gateway", None)
    if gateway is None:  # an LLM without a gateway (a test double): a plain text completion
        text = llm.text("probe", body.get("messages", []), model_key=model_key,
                        max_tokens=body.get("max_tokens", 0) or 0, temperature=0,
                        prompt_name=f"probe:{check}")
        return {"choices": [{"message": {"content": text}}]}
    return gateway.chat(llm.run_id, "probe", None, {"model": model_key, **body},
                        fallback=False, prompt_name=f"probe:{check}")


def _message(resp: dict) -> dict:
    try:
        msg = resp["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return {}
    return msg if isinstance(msg, dict) else {}


def availability(llm, model_key: str) -> float:
    """1 when the model answers at all; a quota, 404 or refused key raises Unavailable."""
    from autominds.gateway.core import GatewayError

    try:
        _raw(llm, model_key, {"messages": [{"role": "user", "content": "Reply with: ok"}],
                              "max_tokens": 16}, "availability")
    except GatewayError as e:
        why = _UNAVAILABLE.get(e.status)
        if why is None:
            raise
        detail = str(e)
        if "per-day" in detail or "quota" in detail.lower():
            why = "daily request quota spent (HTTP 429)"
        raise Unavailable(why) from e
    return 1.0


TOOLS = [
    {"type": "function", "function": {
        "name": "read_file", "description": "Read a file from the repository.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path relative to the repository root."}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "run_command", "description": "Run a shell command in the repository.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                       "required": ["command"]}}},
]
TOOL_PATH = "src/app/settings.py"


def tool_call(llm, model_key: str) -> float:
    """OpenAI-style function calling, as the coding agent uses it: 1 for the right tool with the
    right arguments, 0.5 for the right tool with other arguments, 0 for prose or a wrong tool."""
    resp = _raw(llm, model_key, {
        "messages": [
            {"role": "system", "content": "You are a coding agent. Use the tools to act; do not "
                                          "describe what you would do."},
            {"role": "user", "content": f"Show me what is in {TOOL_PATH}."}],
        "tools": TOOLS, "tool_choice": "auto", "max_tokens": 1024, "temperature": 0}, "tool_call")
    best = 0.0
    for call in _message(resp).get("tool_calls") or []:
        fn = call.get("function") if isinstance(call, dict) else None
        if not isinstance(fn, dict) or fn.get("name") != "read_file":
            continue
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except ValueError:
            args = {}
        path = str(args.get("path", "")).lstrip("./") if isinstance(args, dict) else ""
        best = max(best, 1.0 if path == TOOL_PATH else 0.5)
    return best


LONG_JSON_SERVICES = 420  # ~7k tokens of input


def _services() -> tuple[str, dict]:
    """A long inventory and the answers a careful reader finds in it."""
    rng = random.Random(7)
    teams = ["payments", "search", "identity", "billing", "growth", "infra"]
    lines, degraded, owner = [], [], {}
    for n in range(LONG_JSON_SERVICES):
        name, team, port = f"svc-{n:03d}", rng.choice(teams), 8000 + n
        status = "degraded" if n in (41, 177, 333) else "ok"
        if status == "degraded":
            degraded.append(name)
        owner[port] = team
        lines.append(f"{name}: owner={team} port={port} status={status} "
                     f"replicas={rng.randint(1, 9)} region={rng.choice(['eu', 'us', 'ap'])}")
    return "\n".join(lines), {"degraded": degraded, "count": LONG_JSON_SERVICES,
                              "owner_of_port_8250": owner[8250]}


def long_json(llm, model_key: str) -> float:
    """Strict JSON for a long input: 0.4 for a reply that is exactly one JSON object with the
    keys, plus up to 0.6 for the right answers (found anywhere in the input)."""
    inventory, want = _services()
    body = {"messages": [{"role": "user", "content": (
        "Here is a service inventory, one service per line.\n\n" + inventory + "\n\n"
        'Reply with ONLY a JSON object, no prose and no code fence: {"degraded": [names of the '
        'services with status=degraded, sorted], "count": number of services, '
        '"owner_of_port_8250": owner of the service on port 8250}.')}],
        "max_tokens": 4096, "temperature": 0}
    model = llm.models.models.get(model_key) if getattr(llm, "models", None) else None
    if model is None or model.json_mode:
        body["response_format"] = {"type": "json_object"}
    text = (_message(_raw(llm, model_key, body, "long_json")).get("content") or "").strip()
    try:
        got = json.loads(text)
        strict = True
    except ValueError:
        try:
            got, strict = extract_json(text), False
        except ValueError:
            return 0.0
    if not isinstance(got, dict) or not set(want) <= set(got):
        return 0.0
    right = sum(got.get(k) == v or (k == "degraded" and isinstance(got.get(k), list)
                                    and sorted(got[k]) == v) for k, v in want.items())
    return round((0.4 if strict else 0.2) + 0.6 * right / len(want), 3)


AVAILABILITY = ProbeCheck("availability", "probe", availability)
CHECKS = [
    ProbeCheck("json_plan", "planner", json_plan),
    ProbeCheck("bugfix", "developer", bugfix),
    ProbeCheck("review_catch", "reviewer", review_catch),
    ProbeCheck("summarize", "scout", summarize),
    ProbeCheck("tool_call", "developer", tool_call),
    ProbeCheck("long_json", "analyst", long_json),
]
