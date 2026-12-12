import json

import jinja2
import pytest
from pydantic import BaseModel

from autominds import prompts
from autominds.config import ModelsConfig
from autominds.llm import LLM, LLMOutputError, extract_json
from tests.fakes import FakeLLM


class Out(BaseModel):
    name: str
    count: int


def _models():
    return ModelsConfig.model_validate({
        "providers": {"p": {"base_url": "http://x", "api_key_env": "K"}},
        "models": {k: {"provider": "p", "model_id": k, "open_weight": True, "family": "f"}
                   for k in ("m1", "m2")},
        "roles": {"analyst": ["m1", "m2"]},
    })


class StubGateway:
    def __init__(self, bus, replies):
        self.bus, self.replies, self.requests = bus, list(replies), []

    def chat(self, run_id, agent, task_id, body, **kw):
        self.requests.append(body)
        return {"choices": [{"message": {"role": "assistant", "content": self.replies.pop(0)}}]}


@pytest.fixture(autouse=True)
def _fresh_learned_budget():
    from autominds import llm as llm_mod
    llm_mod.LEARNED_BUDGET.clear()
    yield
    llm_mod.LEARNED_BUDGET.clear()


@pytest.fixture
def fake_gateway(bus):
    def make(*replies):
        return StubGateway(bus, replies)
    return make


GOOD = '{"name": "a", "count": 1}'
BAD = '{"name": "a"}'


def test_extract_json_handles_fences_and_prose():
    assert extract_json('Sure!\n```json\n{"a":1}\n```') == {"a": 1}
    assert extract_json('x {"a":{"b":2}} y') == {"a": {"b": 2}}
    assert extract_json('here: [1, {"s": "}"}] done') == [1, {"s": "}"}]


def test_extract_json_raises_on_garbage():
    with pytest.raises(ValueError):
        extract_json("no json here")
    with pytest.raises(ValueError):
        extract_json("{broken")


def test_json_retries_once_with_validation_error(fake_gateway):
    gw = fake_gateway(BAD, GOOD)
    out = LLM(gw, "r1", _models()).json("analyst", [{"role": "user", "content": "go"}], Out)
    assert out == Out(name="a", count=1)
    assert len(gw.requests) == 2
    assert gw.requests[1]["model"] == "m1"
    msgs = gw.requests[1]["messages"]
    assert msgs[-2] == {"role": "assistant", "content": BAD}
    assert "count: Field required" in msgs[-1]["content"]
    assert "pydantic.dev" not in msgs[-1]["content"]
    assert gw.requests[0]["response_format"] == {"type": "json_object"}
    assert gw.requests[0]["temperature"] == 0.2


def test_json_escalates_to_next_model_then_raises(fake_gateway, db, bus):
    gw = fake_gateway(BAD, BAD, "not json", BAD)
    with pytest.raises(LLMOutputError) as ei:
        LLM(gw, "r1", _models()).json("analyst", [{"role": "user", "content": "go"}], Out)
    assert [r["model"] for r in gw.requests] == ["m1", "m1", "m2", "m2"]
    assert len(gw.requests[2]["messages"]) == 1  # escalation restarts from the original messages
    assert ei.value.raw == BAD and ei.value.errors == ["count: Field required"]
    row = db.query("SELECT actor, payload_json FROM events WHERE type='escalation'")
    assert len(row) == 1 and row[0]["actor"] == "analyst"
    assert '"from": "m1"' in row[0]["payload_json"] and '"to": "m2"' in row[0]["payload_json"]


def test_json_escalated_model_can_succeed(fake_gateway):
    gw = fake_gateway(BAD, BAD, GOOD)
    assert LLM(gw, "r1", _models()).json("analyst", [], Out).count == 1


def test_text_returns_content_and_none_is_empty(fake_gateway):
    gw = fake_gateway("hi", None)
    llm = LLM(gw, "r1", _models())
    assert llm.text("analyst", [], model_key="m2", max_tokens=5, temperature=0.5) == "hi"
    assert gw.requests[0]["model"] == "m2" and gw.requests[0]["max_tokens"] == 5
    assert gw.requests[0]["temperature"] == 0.5
    assert llm.text("analyst", []) == ""


def test_render_strict_undefined(tmp_path, monkeypatch):
    (tmp_path / "t.md").write_text("Hello {{ who }}", encoding="utf-8")
    monkeypatch.setattr(prompts, "PROMPTS_DIR", tmp_path)
    assert prompts.render("t", who="x") == "Hello x"
    with pytest.raises(jinja2.UndefinedError):
        prompts.render("t")


def test_prompts_are_the_ones_the_process_started_with(tmp_path, monkeypatch):
    """A `git pull` during a run must not pair the running code with newer templates."""
    (tmp_path / "t.md").write_text("Hello {{ who }}", encoding="utf-8")
    monkeypatch.setattr(prompts, "PROMPTS_DIR", tmp_path)
    assert prompts.render("t", who="x") == "Hello x"
    (tmp_path / "t.md").write_text("Hello {{ who }} {{ added_later }}", encoding="utf-8")
    (tmp_path / "new.md").write_text("new", encoding="utf-8")
    assert prompts.render("t", who="x") == "Hello x"
    assert prompts.prompt_text("t.md") == "Hello {{ who }}"
    with pytest.raises(FileNotFoundError):
        prompts.render("new")


def test_fake_llm_script_and_calls():
    f = FakeLLM({"analyst": ["t", Out(name="z", count=2), GOOD]})
    assert f.text("analyst", []) == "t"
    assert f.json("analyst", [], Out).name == "z"
    assert f.json("analyst", [], Out, task_id=3).count == 1
    assert [c["kind"] for c in f.calls] == ["text", "json", "json"]
    assert f.calls[2]["task_id"] == 3
    with pytest.raises(AssertionError, match="analyst"):
        f.text("analyst", [])


def test_empty_ladder_raises_clear_error(fake_gateway):
    models = _models()
    models.roles["analyst"] = []
    llm = LLM(fake_gateway(), "r1", models)
    for call in (lambda: llm.text("analyst", []), lambda: llm.json("analyst", [], Out)):
        with pytest.raises(LLMOutputError, match="no model available for role analyst") as ei:
            call()
        assert ei.value.raw == "" and ei.value.errors == ["no model available for role analyst"]


def test_json_without_second_model_raises_after_two_calls(fake_gateway):
    models = _models()
    models.roles["analyst"] = ["m1"]
    gw = fake_gateway(BAD, BAD)
    with pytest.raises(LLMOutputError) as ei:
        LLM(gw, "r1", models).json("analyst", [], Out)
    assert len(gw.requests) == 2
    assert ei.value.errors == ["count: Field required"]


def test_reply_without_message_content_is_an_invalid_reply_not_a_crash(bus):
    class Odd(StubGateway):
        def chat(self, run_id, agent, task_id, body, **kw):
            self.requests.append(body)
            reply = self.replies.pop(0)
            return reply if isinstance(reply, dict) else {
                "choices": [{"message": {"content": reply}}]}

    gw = Odd(bus, [{"choices": [{"message": None}]}, {"choices": []}, '{"name": "a", "count": 1}'])
    llm = LLM(gw, "r1", _models())
    assert llm.text("analyst", [{"role": "user", "content": "x"}]) == ""
    assert llm.json("analyst", [{"role": "user", "content": "x"}], Out) == Out(name="a", count=1)


def test_json_with_stale_pinned_model_key_does_not_raise(bus, fake_gateway):
    gw = fake_gateway(GOOD)
    llm = LLM(gw, "r1", _models())
    out = llm.json("analyst", [{"role": "user", "content": "x"}], Out, model_key="gone")
    assert out.count == 1
    assert gw.requests[0]["model"] == "gone"
    assert gw.requests[0]["response_format"] == {"type": "json_object"}


def test_pinned_closed_model_still_raises_model_not_allowed(bus, fake_gateway):
    from autominds.config import ModelNotAllowed
    mc = _models()
    mc.models["closed"] = mc.models["m1"].model_copy(update={"key": "closed", "open_weight": False})
    llm = LLM(fake_gateway(GOOD), "r1", mc)
    with pytest.raises(ModelNotAllowed):
        llm.json("analyst", [{"role": "user", "content": "x"}], Out, model_key="closed")


class CutGateway(StubGateway):
    """Replies are (content, finish_reason) pairs, like a reasoning model that ran out of budget."""

    def chat(self, run_id, agent, task_id, body, **kw):
        self.requests.append(body)
        content, finish = self.replies.pop(0)
        return {"choices": [{"message": {"role": "assistant", "content": content},
                             "finish_reason": finish}]}


def test_json_cut_off_reply_retries_with_a_doubled_budget(bus):
    gw = CutGateway(bus, [("", "length"), (GOOD, "stop")])
    out = LLM(gw, "r1", _models()).json("analyst", [{"role": "user", "content": "go"}], Out)
    assert out == Out(name="a", count=1)
    assert [r["max_tokens"] for r in gw.requests] == [8192, 16384]
    # the same question again, only with room to finish: an empty assistant turn and a note about
    # "the required schema" made nemotron reply with the schema itself
    assert gw.requests[1]["messages"] == [{"role": "user", "content": "go"}]


def test_a_reply_that_is_the_schema_itself_is_told_so(bus):
    echo = json.dumps(Out.model_json_schema())
    gw = CutGateway(bus, [(echo, "stop"), (GOOD, "stop")])
    out = LLM(gw, "r1", _models()).json("analyst", [{"role": "user", "content": "go"}], Out)
    assert out == Out(name="a", count=1)
    retry = gw.requests[1]["messages"][-1]["content"]
    assert "the JSON schema itself" in retry and "not the schema" in retry


def test_json_raised_budget_stays_inside_the_model_context(bus):
    models = _models()
    models.models["m1"].context = 12000
    gw = CutGateway(bus, [('{"name": "a"', "length"), (GOOD, "stop")])
    LLM(gw, "r1", models).json("analyst", [{"role": "user", "content": "x" * 3500}], Out)
    first, second = (r["max_tokens"] for r in gw.requests)
    assert first == 8192 and 8192 < second <= 12000 - 1000


def test_json_normal_invalid_reply_keeps_the_budget(bus):
    gw = CutGateway(bus, [(BAD, "stop"), (GOOD, "stop")])
    LLM(gw, "r1", _models()).json("analyst", [], Out)
    assert [r["max_tokens"] for r in gw.requests] == [8192, 8192]


def test_text_empty_cut_off_reply_is_asked_again_with_a_doubled_budget(bus):
    gw = CutGateway(bus, [("", "length"), ("summary", "stop")])
    assert LLM(gw, "r1", _models()).text("analyst", [{"role": "user", "content": "x"}]) == "summary"
    assert [r["max_tokens"] for r in gw.requests] == [4096, 8192]


def test_text_partial_cut_off_reply_is_kept(bus):
    gw = CutGateway(bus, [("half a summ", "length")])
    assert LLM(gw, "r1", _models()).text("analyst", []) == "half a summ"
    assert len(gw.requests) == 1


def test_a_model_that_was_cut_off_starts_later_calls_with_the_raised_budget(bus):
    from autominds import llm as llm_mod
    llm_mod.LEARNED_BUDGET.clear()
    gw = CutGateway(bus, [("", "length"), (GOOD, "stop"), (GOOD, "stop"), ("ok", "stop")])
    client = LLM(gw, "r1", _models())
    client.json("analyst", [{"role": "user", "content": "go"}], Out)
    client.json("analyst", [{"role": "user", "content": "again"}], Out)
    client.text("analyst", [{"role": "user", "content": "x"}], max_tokens=4096)
    assert [r["max_tokens"] for r in gw.requests] == [8192, 16384, 16384, 16384]
    llm_mod.LEARNED_BUDGET.clear()
