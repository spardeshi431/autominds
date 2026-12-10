from autominds.config import ModelsConfig
from autominds.ladders import (LADDER_EXPLAINER, ROLE_DESCRIPTIONS, ROLES, auto_ladders,
                               guess_family)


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
