import json

import httpx
import pytest
import respx
import yaml

from autominds.config import ModelsConfig
from autominds.db import now_iso
from autominds.probe import run_probe, suggest_ladders
from autominds.probe.checks import REVIEW_DIFF, bugfix, json_plan, review_catch, summarize
from tests.fakes import FakeLLM
from tests.orch_helpers import orch_env  # noqa: F401

PLAN = {"version": 1, "tasks": [{
    "id": 1, "title": "t", "kind": "feature", "goal": "g", "acceptance": ["a"], "contract_items": [],
    "files": [], "tests_to_add": []}]}


def llm(*replies):
    return FakeLLM({"probe": list(replies)})


def test_bugfix_check_scores_one_for_correct_fix():
    fixed = "```python\ndef add(a, b):\n    return a + b\n```"
    assert bugfix(llm(fixed), "m") == 1.0


def test_bugfix_check_scores_zero_for_unfixed_or_broken():
    assert bugfix(llm("```python\ndef add(a, b):\n    return a - b\n```"), "m") == 0.0
    assert bugfix(llm("```python\ndef add(a, b) return\n```"), "m") == 0.0


def test_json_plan_check_scores_one_for_valid_plan():
    assert json_plan(llm("```json\n" + json.dumps(PLAN) + "\n```"), "m") == 1.0


def test_json_plan_check_scores_zero_for_invalid():
    assert json_plan(llm('{"tasks": [{"id": "x"}]}'), "m") == 0.0
    assert json_plan(llm("sorry, no plan"), "m") == 0.0


def test_review_catch_needs_a_must_item_about_the_off_by_one():
    assert "range(1" in REVIEW_DIFF
    hit = {"verdict": "changes_requested", "items": [
        {"severity": "must", "file": "report.py", "text": "Off-by-one: range(1, ...) skips the first item"}]}
    soft = {"verdict": "changes_requested", "items": [
        {"severity": "should", "text": "off-by-one in loop"}]}
    miss = {"verdict": "approve", "items": [{"severity": "must", "text": "rename variable"}]}
    assert review_catch(llm(json.dumps(hit)), "m") == 1.0
    assert review_catch(llm(json.dumps(soft)), "m") == 0.0
    assert review_catch(llm(json.dumps(miss)), "m") == 0.0


def test_summarize_scores_fraction_of_key_terms():
    assert summarize(llm("A thread-safe cache with TTL; uses a lock."), "m") == pytest.approx(0.8)
    assert summarize(llm("It does things."), "m") == 0.0


CFG = {
    "competition_mode": True,
    "providers": {"p": {"base_url": "http://x"}},
    "models": {
        "qwen-a": {"provider": "p", "model_id": "a", "open_weight": True, "family": "qwen"},
        "qwen-b": {"provider": "p", "model_id": "b", "open_weight": True, "family": "qwen"},
        "glm": {"provider": "p", "model_id": "c", "open_weight": True, "family": "glm"},
        "closed": {"provider": "p", "model_id": "d", "open_weight": False, "family": "x"},
    },
}


def rows(**per_model):
    return [dict(model_key=m, check_name=c, score=s, latency_ms=lat)
            for m, (checks, lat) in per_model.items() for c, s in checks.items()]


def test_suggest_ladders_orders_by_scores_and_splits_family():
    models = ModelsConfig(**CFG)
    res = rows(
        **{"qwen-a": ({"bugfix": 1, "json_plan": 1, "review_catch": 1, "summarize": 0.2}, 900),
           "qwen-b": ({"bugfix": 0, "json_plan": 1, "review_catch": 0.9, "summarize": 1}, 300),
           "glm": ({"bugfix": 0, "json_plan": 0, "review_catch": 0.5, "summarize": 1}, 100),
           "closed": ({"bugfix": 1, "json_plan": 1, "review_catch": 1, "summarize": 1}, 1)})
    out = suggest_ladders(res, models)
    assert out["developer"] == ["qwen-a", "qwen-b", "glm"]
    assert out["planner"][:2] == ["qwen-a", "qwen-b"]
    assert out["analyst"] == out["planner"]
    # developer top is qwen, so reviewer top is the best non-qwen even though qwen scores higher
    assert out["reviewer"][0] == "glm"
    # summarize ties (qwen-b, glm at 1.0) are broken by lower latency
    assert out["scout"][:2] == ["glm", "qwen-b"]
    assert out["qa"] == out["reporter"] == out["scout"]
    assert all("closed" not in v for v in out.values())


class StubGateway:
    """Serves chat() from a per-model reply, writing llm_calls like the real gateway."""

    def __init__(self, db, models, replies):
        self.db, self.cfg, self.replies = db, models, replies

    def allowed_models(self):
        return list(self.cfg.models)

    def chat(self, run_id, agent, task_id, body, **kw):
        key = body["model"]
        reply = self.replies[key]
        if isinstance(reply, Exception):
            self.db.insert("llm_calls", run_id=run_id, agent=agent, model_key=key, status="error",
                           latency_ms=5, prompt_tokens=0, completion_tokens=0, ts_start=now_iso())
            raise reply
        self.db.insert("llm_calls", run_id=run_id, agent=agent, model_key=key, status="ok",
                       latency_ms=40, prompt_tokens=10, completion_tokens=5, ts_start=now_iso())
        return {"choices": [{"message": {"content": reply}}]}


def test_run_probe_records_rows_survives_failures_and_writes_suggestions(db, tmp_path):
    models = ModelsConfig(**CFG)
    gw = StubGateway(db, models, {"qwen-a": "A thread-safe cache with ttl and lock and evict.",
                                  "glm": RuntimeError("boom")})
    out = run_probe(gw, models, ["qwen-a", "glm"], config_dir=tmp_path)
    # availability first, then every check; "boom" is no sign of an unavailable model
    assert len(out) == 14 and out[0]["check_name"] == "availability"
    assert len({r["run_id"] for r in out}) == 1 and out[0]["run_id"].startswith("probe-")
    by = {(r["model_key"], r["check_name"]): r for r in out}
    ok = by["qwen-a", "summarize"]
    assert ok["score"] == 1.0 and ok["latency_ms"] == 40 and ok["tokens"] == 15
    bad = by["glm", "summarize"]
    assert bad["score"] == 0.0 and "boom" in bad["error"] and bad["latency_ms"] == 5
    stored = db.query("SELECT * FROM probe_results WHERE run_id=?", (out[0]["run_id"],))
    assert len(stored) == 14 and all(r["context"] == 32768 for r in stored)
    assert "boom" in next(r for r in stored if r["model_key"] == "glm")["error"]
    doc = tmp_path / "models.suggested.yaml"
    assert out[0]["run_id"] in doc.read_text().splitlines()[0]
    assert set(yaml.safe_load(doc.read_text())) == {"roles"}


def _fix_reply(body: str) -> str:
    return f"```python\n{body}\n```"


def _bugfix_llm(db, models, tmp_path, reply):
    from autominds.llm import LLM
    gw = StubGateway(db, models, {"qwen-a": _fix_reply(reply)})
    return LLM(gw, "probe-x/qwen-a/bugfix", models)


def test_bugfix_subprocess_env_has_no_api_keys_and_is_audited(db, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-secret")
    models = ModelsConfig(**CFG)
    reply = ("import os\n"
             "def add(a, b):\n"
             "    if any(k.endswith('_API_KEY') for k in os.environ):\n"
             "        raise RuntimeError('secret visible')\n"
             "    return a + b")
    assert bugfix(_bugfix_llm(db, models, tmp_path, reply), "qwen-a") == 1.0
    rows = db.query("SELECT * FROM tool_commands WHERE agent='probe'")
    assert len(rows) == 1 and rows[0]["run_id"] == "probe-x" and rows[0]["exit_code"] == 0


def test_bugfix_timeout_scores_zero_and_kills_process_group(db, tmp_path, monkeypatch):
    import subprocess
    import time
    from autominds.probe import checks
    monkeypatch.setattr(checks, "PYTEST_TIMEOUT_S", 2)
    models = ModelsConfig(**CFG)
    reply = "import time\ntime.sleep(300)  # probe-sleeper\ndef add(a, b):\n    return a + b"
    t0 = time.monotonic()
    assert bugfix(_bugfix_llm(db, models, tmp_path, reply), "qwen-a") == 0.0
    assert time.monotonic() - t0 < 30
    row = db.one("SELECT * FROM tool_commands WHERE agent='probe'")
    assert row["timed_out"] == 1
    for _ in range(50):  # SIGKILL delivery is asynchronous
        if subprocess.run(["pgrep", "-f", "pytest -q -p no:cacheprovider"], capture_output=True).returncode == 1:
            break
        time.sleep(0.1)
    else:
        pytest.fail("probe pytest process survived the timeout")


def test_fallback_served_by_other_model_scores_zero_with_error(db, tmp_path):
    models = ModelsConfig(**CFG)

    class FallbackGateway(StubGateway):
        def chat(self, run_id, agent, task_id, body, **kw):
            self.db.insert("llm_calls", run_id=run_id, agent=agent, model_key="qwen-a", status="error",
                           latency_ms=5, prompt_tokens=0, completion_tokens=0, ts_start=now_iso())
            self.db.insert("llm_calls", run_id=run_id, agent=agent, model_key="glm", status="ok",
                           latency_ms=7, prompt_tokens=1, completion_tokens=1, ts_start=now_iso())
            return {"choices": [{"message": {"content": "thread-safe cache ttl lock evict"}}]}

    out = run_probe(FallbackGateway(db, models, {}), models, ["qwen-a"], config_dir=tmp_path)
    r = next(r for r in out if r["check_name"] == "summarize")
    assert r["score"] == 0.0 and "fallback" in r["error"]


def test_suggestions_cover_every_station_role_and_keep_probe():
    """A2-I9: a suggestion copied into models.yaml must not empty a station's ladder."""
    models = ModelsConfig(**{**CFG, "roles": {"probe": ["glm", "qwen-a", "qwen-b"]}})
    res = rows(**{"qwen-a": ({"bugfix": 1, "json_plan": 1, "review_catch": 1, "summarize": 0.2}, 9),
                  "glm": ({"bugfix": 0, "json_plan": 0, "review_catch": 0.5, "summarize": 1}, 1)})
    out = suggest_ladders(res, models)
    assert set(out) >= {"scout", "standards", "analyst", "planner", "developer", "reviewer",
                        "qa", "reporter", "probe"}
    assert out["standards"] == out["scout"] and out["scout"][0] == "glm"
    assert out["probe"] == ["glm", "qwen-a", "qwen-b"]  # kept as configured


def test_run_refuses_to_start_with_an_empty_station_ladder(orch_env):
    env = orch_env
    rid = env.orch.create_run("p", None)
    env.cfg.models.roles["standards"] = []
    with pytest.raises(ValueError, match="standards"):
        env.orch.start(rid)
    with pytest.raises(ValueError, match="standards"):
        env.orch.create_run("p", None)
    assert env.orch._run_row(rid)["status"] == "created"


# ---- tool calling, long-input JSON, availability, real context windows -----------------------

class RawGateway(StubGateway):
    """Replies are full response dicts or exceptions, per model; records every body."""

    def __init__(self, db, models, replies):
        super().__init__(db, models, replies)
        self.bodies = []

    def chat(self, run_id, agent, task_id, body, **kw):
        self.bodies.append((body, kw))
        reply = self.replies[body["model"]]
        if callable(reply):
            reply = reply(body)
        if isinstance(reply, Exception):
            raise reply
        self.db.insert("llm_calls", run_id=run_id, agent=agent, model_key=body["model"],
                       status="ok", latency_ms=30, prompt_tokens=1, completion_tokens=1,
                       ts_start=now_iso())
        return reply


def _llm_for(gw, models, key="qwen-a"):
    from autominds.llm import LLM
    return LLM(gw, f"probe-x/{key}/c", models)


def _tool_reply(name, args):
    return {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "1", "type": "function", "function": {"name": name, "arguments": args}}]}}]}


def test_tool_call_check_scores_the_call_not_prose(db):
    from autominds.probe.checks import TOOL_PATH, tool_call
    models = ModelsConfig(**CFG)
    cases = [(_tool_reply("read_file", json.dumps({"path": TOOL_PATH})), 1.0),
             (_tool_reply("read_file", json.dumps({"path": "./" + TOOL_PATH})), 1.0),
             (_tool_reply("read_file", json.dumps({"path": "other.py"})), 0.5),
             (_tool_reply("run_command", json.dumps({"command": "cat x"})), 0.0),
             ({"choices": [{"message": {"content": "I would read the file."}}]}, 0.0)]
    for reply, want in cases:
        gw = RawGateway(db, models, {"qwen-a": reply})
        assert tool_call(_llm_for(gw, models), "qwen-a") == want
        body, kw = gw.bodies[0]
        assert body["tools"][0]["function"]["name"] == "read_file"
        assert kw["fallback"] is False  # only the probed model may answer


def test_long_json_check_needs_strict_json_and_reading_the_whole_input(db):
    from autominds.probe.checks import _services, long_json
    models = ModelsConfig(**CFG)
    _, want = _services()

    def reply(text):
        return {"choices": [{"message": {"content": text}}]}

    def score(text):
        gw = RawGateway(db, models, {"qwen-a": reply(text)})
        out = long_json(_llm_for(gw, models), "qwen-a")
        body = gw.bodies[0][0]
        assert body["response_format"] == {"type": "json_object"}
        assert len(body["messages"][0]["content"]) > 20_000  # ~7k tokens of input
        return out

    assert score(json.dumps(want)) == 1.0
    assert score("```json\n" + json.dumps(want) + "\n```") == 0.8  # not strict
    assert score(json.dumps({**want, "count": 7})) == pytest.approx(0.8)
    assert score(json.dumps({"degraded": []})) == 0.0
    assert score("no json") == 0.0


def test_unavailable_model_skips_the_other_checks_with_a_reason(db, tmp_path):
    from autominds.gateway.core import GatewayError
    models = ModelsConfig(**CFG)
    quota = GatewayError("upstream HTTP 429: Rate limit exceeded: free-models-per-day", 429)
    gw = RawGateway(db, models, {"glm": quota})
    out = run_probe(gw, models, ["glm"], config_dir=tmp_path)
    assert [r["check_name"] for r in out] == ["availability"]
    assert out[0]["score"] == 0.0
    assert out[0]["error"] == "unavailable: daily request quota spent (HTTP 429)"


@respx.mock
def test_probe_reads_the_real_context_window_from_the_provider(db, tmp_path):
    from autominds.probe.runner import fetch_context_lengths
    models = ModelsConfig(**CFG)
    respx.get("http://x/models").respond(200, json={"data": [
        {"id": "a", "context_length": 262144}, {"id": "c", "top_provider": {"context_length": 65536}},
        {"id": "b"}]})

    class HttpGateway(RawGateway):
        http = httpx.Client()

        @staticmethod
        def _headers(provider):
            return {}

    gw = HttpGateway(db, models, {})
    assert fetch_context_lengths(gw, models, ["qwen-a", "qwen-b", "glm"]) == {
        "qwen-a": 262144, "glm": 65536}
    gw.replies = {"qwen-a": GatewayError_404()}
    out = run_probe(gw, models, ["qwen-a"], config_dir=tmp_path)
    assert out[0]["context"] == 262144 and models.models["qwen-a"].context == 262144
    assert out[0]["error"].startswith("unavailable: not served")


def GatewayError_404():
    from autominds.gateway.core import GatewayError
    return GatewayError("upstream HTTP 404: no endpoints", 404)


def test_fetch_context_lengths_survives_a_provider_that_fails(db):
    from autominds.probe.runner import fetch_context_lengths
    models = ModelsConfig(**CFG)

    class Broken:
        def get(self, *a, **kw):
            raise httpx.ConnectError("down")

    class G(RawGateway):
        http = Broken()

        @staticmethod
        def _headers(provider):
            return {}

    assert fetch_context_lengths(G(db, models, {}), models, ["qwen-a"]) == {}
