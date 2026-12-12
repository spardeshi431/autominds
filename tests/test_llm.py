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


class LengthGateway(StubGateway):
    """Replies are (content, finish_reason) pairs."""

    def chat(self, run_id, agent, task_id, body, **kw):
        self.requests.append(body)
        content, reason = self.replies.pop(0)
        return {"choices": [{"message": {"content": content}, "finish_reason": reason}]}


def test_json_default_budget_is_16k(fake_gateway):
    gw = fake_gateway(GOOD)
    LLM(gw, "r1", _models()).json("analyst", [{"role": "user", "content": "go"}], Out)
    assert gw.requests[0]["max_tokens"] == 16384


def test_cut_off_reply_is_asked_again_with_a_bigger_budget_not_replayed(bus):
    gw = LengthGateway(bus, [('{"name": "a", "cou', "length"), (GOOD, "stop")])
    out = LLM(gw, "r1", _models()).json("analyst", [{"role": "user", "content": "go"}], Out)
    assert out.count == 1
    first, second = gw.requests
    assert (first["max_tokens"], second["max_tokens"]) == (16384, 24576)  # 3/4 of a 32k context
    assert all(m["role"] == "user" for m in second["messages"])  # the cut reply is not replayed
    assert second["messages"][0] == {"role": "user", "content": "go"}
    assert "cut off" in second["messages"][-1]["content"]


def test_cut_off_twice_reports_the_cut_and_escalates(bus):
    gw = LengthGateway(bus, [("{", "length"), ("{", "length"), (GOOD, "stop")])
    out = LLM(gw, "r1", _models()).json("analyst", [{"role": "user", "content": "go"}], Out)
    assert out.count == 1
    assert [r["model"] for r in gw.requests] == ["m1", "m1", "m2"]
    assert gw.requests[2]["max_tokens"] == 16384  # the next model starts from the base budget


def test_json_budget_is_capped_by_a_small_context(bus):
    mc = _models()
    mc.models["m1"] = mc.models["m1"].model_copy(update={"context": 8192})
    gw = StubGateway(bus, [GOOD])
    LLM(gw, "r1", mc).json("analyst", [{"role": "user", "content": "go"}], Out)
    assert gw.requests[0]["max_tokens"] == 6144


class FallbackGateway(StubGateway):
    """Every call is answered by `answered_by`, as when the gateway fell back."""

    def __init__(self, bus, replies, answered_by):
        super().__init__(bus, replies)
        self.answered_by = answered_by

    def chat(self, run_id, agent, task_id, body, served=None, **kw):
        if served is not None:
            served["model_key"] = self.answered_by
        return super().chat(run_id, agent, task_id, body, **kw)


def _three():
    mc = _models()
    mc.models["m3"] = mc.models["m1"].model_copy(update={"key": "m3", "model_id": "m3"})
    mc.roles["analyst"] = ["m1", "m2", "m3"]
    return mc


def test_json_reasks_the_model_that_answered_and_never_escalates_to_it(fake_gateway, bus):
    gw = FallbackGateway(bus, [BAD, BAD, GOOD], answered_by="m2")
    out = LLM(gw, "r1", _three()).json("analyst", [{"role": "user", "content": "go"}], Out)
    assert out.count == 1
    # m1 was down (the gateway served m2): the re-ask goes to m2, the escalation to m3
    assert [r["model"] for r in gw.requests] == ["m1", "m2", "m3"]


def test_output_budget_leaves_room_for_a_long_prompt(fake_gateway):
    mc = _models()
    mc.models["m1"] = mc.models["m1"].model_copy(update={"context": 32768})
    gw = fake_gateway(GOOD)
    prompt = "x" * 80_000  # ~20k tokens
    LLM(gw, "r1", mc).json("analyst", [{"role": "user", "content": prompt}], Out)
    assert 11_000 < gw.requests[0]["max_tokens"] < 12_300
