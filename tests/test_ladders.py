import random
import re
from pathlib import Path

from autominds.config import ModelsConfig
from autominds.ladders import (LADDER_EXPLAINER, ROLE_DESCRIPTIONS, ROLES, auto_ladders,
                               guess_family)


SPEC = Path(__file__).parent.parent / "docs/superpowers/specs/2026-12-10-portal-model-connect-design.md"

REALISTIC = ["Qwen/Qwen3-Coder-480B-A35B-Instruct", "meta-llama/Llama-3.3-70B-Instruct",
             "deepseek-ai/DeepSeek-V3", "openai/gpt-oss-120b", "mistralai/Devstral-Small-2505",
             "google/gemma-3-27b-it", "moonshotai/Kimi-K2-Instruct", "zai-org/GLM-4.6"]


def mk(ids, closed=(), competition=True):
    models = {}
    for i in ids:
        key = i.replace("/", "-").replace(".", "-").lower()
        models[key] = dict(provider="p", model_id=i, open_weight=i not in closed,
                           family=guess_family(i))
    return ModelsConfig(competition_mode=competition,
                        providers={"p": dict(base_url="http://x")}, models=models)


def keys(m, *ids):
    return [k for k, v in m.models.items() if v.model_id in ids]


def test_roles_and_copy():
    assert ROLES == ("scout", "standards", "analyst", "planner", "developer", "reviewer",
                     "qa", "reporter", "probe")
    assert set(ROLE_DESCRIPTIONS) == set(ROLES)
    assert ROLE_DESCRIPTIONS["probe"] == "runs the model capability checks."
    assert LADDER_EXPLAINER.startswith("A role ladder is the ordered list of models")
    assert LADDER_EXPLAINER.endswith("may be used in competition mode.")


def test_one_model_every_role_same_and_warning():
    m = mk(["solo-model"])
    a = auto_ladders(m)
    assert all(a.roles[r] == ["solo-model"] for r in ROLES)
    text = " ".join(a.warnings)
    assert "no fallback" in text and "same model" in text


def test_two_models_coder_and_general():
    m = mk(["qwen3-coder-480b", "llama-3.3-70b"])
    c, l = keys(m, "qwen3-coder-480b")[0], keys(m, "llama-3.3-70b")[0]
    a = auto_ladders(m).roles
    assert a["developer"] == [c, l]
    assert a["reviewer"] == [l, c]
    assert a["planner"] == [c, l] and a["analyst"] == [c, l]
    assert a["scout"] == [l, c]
    assert a["probe"] == [l, c]


def test_two_models_flash_hint():
    m = mk(["deepseek-v3", "gemini-flash-like-mini"])
    ds, fl = keys(m, "deepseek-v3")[0], keys(m, "gemini-flash-like-mini")[0]
    a = auto_ladders(m).roles
    for r in ("scout", "standards", "qa", "reporter", "probe"):
        assert a[r] == [fl, ds]


def test_three_models_reviewer_prefers_other_family():
    m = mk(["qwen3-coder-480b", "qwen3-32b", "llama-3.3-70b"])
    a = auto_ladders(m).roles
    dev0 = m.models[a["developer"][0]]
    assert dev0.family == "qwen"
    assert m.models[a["reviewer"][0]].family != "qwen"


def test_ladders_capped_at_three_and_no_duplicates():
    m = mk(["qwen3-coder-480b", "llama-3.3-70b", "glm-4.6", "kimi-k2-1000b", "gemma-3-4b"])
    for r, lad in auto_ladders(m).roles.items():
        assert 1 <= len(lad) <= 3 and len(set(lad)) == len(lad), r


def test_closed_models_excluded_in_competition_mode():
    m = mk(["qwen3-coder-480b", "llama-3.3-70b", "gpt-5"], closed=("gpt-5",))
    closed = keys(m, "gpt-5")[0]
    a = auto_ladders(m)
    assert all(closed not in lad for lad in a.roles.values())


def test_probe_rows_take_precedence():
    m = mk(["qwen3-coder-480b", "llama-3.3-70b"])
    a_key, b_key = keys(m, "qwen3-coder-480b")[0], keys(m, "llama-3.3-70b")[0]
    rows = []
    for k, score in ((a_key, 0.1), (b_key, 0.9)):
        for chk in ("bugfix", "json_plan", "review_catch", "summarize"):
            rows.append(dict(model_key=k, check_name=chk, score=score, latency_ms=10, run_id="r"))
    a = auto_ladders(m, rows)
    assert a.roles["developer"][0] == b_key
    assert set(a.roles["probe"]) == {a_key, b_key}
    assert all(r in a.reasons for r in ROLES)


def test_partial_probe_rows_fall_back_to_heuristics():
    m = mk(["qwen3-coder-480b", "llama-3.3-70b"])
    rows = [dict(model_key=keys(m, "llama-3.3-70b")[0], check_name="bugfix", score=1.0,
                 latency_ms=1, run_id="r")]
    assert auto_ladders(m, rows).roles["developer"][0] == keys(m, "qwen3-coder-480b")[0]


def test_reasons_cover_every_role():
    for ids in (["a"], ["qwen3-coder-480b", "llama-3.3-70b"], ["a-7b", "b-70b", "c-14b"]):
        a = auto_ladders(mk(ids))
        assert set(a.reasons) == set(ROLES) and all(a.reasons.values())


def test_guess_family_table():
    assert guess_family("Qwen/Qwen3-Coder-480B") == "qwen"
    assert guess_family("meta-llama/Llama-3.3-70B") == "llama"
    assert guess_family("mistralai/Devstral") == "mistral"
    assert guess_family("gpt-oss-120b") == "gpt-oss"
    assert guess_family("codestral-latest") == "mistral"
    assert guess_family("mixtral-8x7b") == "mixtral"
    assert guess_family("zephyr-7b") == "zephyr"


def _mid(m, lad):
    return [m.models[k].model_id for k in lad]


def test_copy_matches_spec_appendix_exactly():
    appendix = SPEC.read_text().split("## Appendix A", 1)[1]
    quoted = re.search(r'^"(A role ladder .*)"$', appendix, re.M).group(1)
    assert LADDER_EXPLAINER == quoted
    for role, line in re.findall(r"^- (\w+) \u2014 (.*)$", appendix, re.M):
        assert ROLE_DESCRIPTIONS[role] == line
    assert len(re.findall(r"^- \w+ \u2014 ", appendix, re.M)) == len(ROLES)


def test_large_models_without_size_token_rank_large():
    m = mk(REALISTIC)
    a = auto_ladders(m).roles
    assert _mid(m, a["planner"])[0] == "moonshotai/Kimi-K2-Instruct"
    assert _mid(m, a["analyst"])[0] == "moonshotai/Kimi-K2-Instruct"
    assert _mid(m, a["developer"])[0] == "Qwen/Qwen3-Coder-480B-A35B-Instruct"
    assert _mid(m, a["scout"])[0] in ("mistralai/Devstral-Small-2505", "google/gemma-3-27b-it")


def test_two_models_deepseek_and_llama():
    m = mk(["deepseek-ai/DeepSeek-V3", "meta-llama/Llama-3.3-70B-Instruct"])
    a = auto_ladders(m).roles
    assert _mid(m, a["planner"])[0] == "deepseek-ai/DeepSeek-V3"
    assert _mid(m, a["scout"])[0] == "meta-llama/Llama-3.3-70B-Instruct"


def test_size_helpers():
    from autominds.ladders import _known_size, _sizes
    assert _known_size("mixtral-8x7b-instruct") == 56
    assert _known_size("glm-4.5-air") == 106 and _known_size("zai/GLM-4.5") == 355
    assert _known_size("qwen3-coder-30b-a3b") == 30  # explicit number beats the table
    assert _known_size("mystery-model") is None
    assert _sizes({"a": "x-100b", "b": "x-300b", "c": "mystery"})["c"] == 200
    assert _sizes({"c": "mystery"})["c"] == 100


def test_one_model_warning_on_probe_path_too():
    m = mk(["solo-model"])
    k = keys(m, "solo-model")[0]
    rows = [dict(model_key=k, check_name=c, score=0.5, latency_ms=1, run_id="r")
            for c in ("bugfix", "json_plan", "review_catch", "summarize")]
    text = " ".join(auto_ladders(m, rows).warnings)
    assert "no fallback" in text and "same model" in text
    assert len(auto_ladders(m, rows).warnings) == 1


def test_deterministic_and_order_independent():
    ids = REALISTIC[:6]
    first = auto_ladders(mk(ids))
    assert auto_ladders(mk(ids)) == first
    shuffled = ids[:]
    random.Random(1).shuffle(shuffled)
    assert auto_ladders(mk(shuffled)) == first
    for pair in (["a-7b", "b-7b"], ["alpha", "beta"]):
        assert auto_ladders(mk(pair)) == auto_ladders(mk(pair[::-1]))


def test_closed_model_excluded_on_probe_path():
    m = mk(["qwen3-coder-480b", "llama-3.3-70b", "gpt-5"], closed=("gpt-5",))
    closed = keys(m, "gpt-5")[0]
    rows = [dict(model_key=k, check_name=c, score=0.5, latency_ms=1, run_id="r")
            for k in m.models for c in ("bugfix", "json_plan", "review_catch", "summarize")]
    a = auto_ladders(m, rows)
    assert all(closed not in lad for lad in a.roles.values())


def test_reviewer_family_beats_size():
    # a size-only reviewer ranking would put the larger qwen model first
    m = mk(["qwen3-coder-30b", "qwen3-235b", "llama-3.3-8b"])
    a = auto_ladders(m).roles
    assert _mid(m, a["developer"])[0] == "qwen3-coder-30b"
    assert _mid(m, a["reviewer"]) == ["llama-3.3-8b", "qwen3-235b", "qwen3-coder-30b"]


def test_coder_hint_matches_whole_tokens():
    from autominds.ladders import _is_coder
    assert _is_coder("Qwen3-Coder-480B") and _is_coder("codestral-latest")
    assert not _is_coder("decode-70b") and not _is_coder("encoder-large")


def test_all_zero_probe_rows_do_not_override_the_heuristics():
    m = mk(["qwen3-coder-480b", "llama-3.3-70b"])
    rows = [dict(model_key=k, check_name=chk, score=0.0, latency_ms=10, run_id="r")
            for k in m.models for chk in ("bugfix", "json_plan", "review_catch", "summarize")]
    assert auto_ladders(m, rows).roles == auto_ladders(m).roles


def test_a_model_with_no_positive_score_means_heuristics():
    m = mk(["qwen3-coder-480b", "llama-3.3-70b"])
    a_key, b_key = keys(m, "qwen3-coder-480b")[0], keys(m, "llama-3.3-70b")[0]
    rows = [dict(model_key=k, check_name=chk, score=s, latency_ms=10, run_id="r")
            for k, s in ((a_key, 0.0), (b_key, 0.9))
            for chk in ("bugfix", "json_plan", "review_catch", "summarize")]
    assert auto_ladders(m, rows).roles == auto_ladders(m).roles
