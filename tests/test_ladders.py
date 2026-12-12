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


def test_partial_probe_rows_are_used_and_unprobed_models_get_a_guess():
    m = mk(["qwen3-coder-480b", "llama-3.3-70b"])
    rows = [dict(model_key=keys(m, "llama-3.3-70b")[0], check_name=c, score=1.0,
                 latency_ms=1, run_id="r") for c in ("bugfix", "tool_call")]
    a = auto_ladders(m, rows)
    assert a.source == "probe"
    # a passed bug fix and tool call beat a guess from the name
    assert a.roles["developer"][0] == keys(m, "llama-3.3-70b")[0]
    assert any("Not probed yet" in w and keys(m, "qwen3-coder-480b")[0] in w for w in a.warnings)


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


def test_a_model_that_failed_every_check_ranks_last_but_stays_a_fallback():
    m = mk(["qwen3-coder-480b", "llama-3.3-70b"])
    a_key, b_key = keys(m, "qwen3-coder-480b")[0], keys(m, "llama-3.3-70b")[0]
    rows = [dict(model_key=k, check_name=chk, score=s, latency_ms=10, run_id="r")
            for k, s in ((a_key, 0.0), (b_key, 0.9))
            for chk in ("bugfix", "json_plan", "review_catch", "summarize")]
    a = auto_ladders(m, rows).roles
    for r in ("developer", "planner", "analyst", "scout"):
        assert a[r] == [b_key, a_key], r
    # the other family failed the review check: a weak reviewer is no second opinion
    assert a["reviewer"] == [b_key, a_key]


# ---- per-role scoring from probe results -----------------------------------------------------

FREE5 = ["nvidia/nemotron-3-ultra-550b-a55b:free", "recursive/flint-v1.1:free",
         "meta/muse-ember-1.1:free", "google/gemma-4-31b-it:free",
         "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"]


def _probe(m, table, ts=None):
    """table: model id -> {check: (score, latency_ms)}"""
    from datetime import UTC, datetime
    ts = ts or datetime.now(UTC).isoformat()
    out = []
    for mid, checks in table.items():
        k = keys(m, mid)[0]
        for chk, (score, lat) in checks.items():
            out.append(dict(model_key=k, check_name=chk, score=score, latency_ms=lat,
                            run_id="probe-1", ts=ts, error=None if score else "failed"))
    return out


def _five():
    m = mk(FREE5)
    full = {"availability": (1, 300), "json_plan": (1, 6000), "bugfix": (1, 2000),
            "review_catch": (1, 2500), "summarize": (1, 5000), "long_json": (1, 9000)}
    table = {
        FREE5[0]: {**full, "tool_call": (1, 3000)},  # all-rounder that calls tools
        FREE5[1]: {**full, "json_plan": (0, 75000), "tool_call": (0.5, 9000)},
        FREE5[2]: {**full, "tool_call": (0, 2000)},  # fast, but no tool calling
        FREE5[3]: {"availability": (0, 200)},  # daily quota spent
        FREE5[4]: {**full, "tool_call": (1, 1500), "review_catch": (1, 900)},
    }
    rows = _probe(m, table)
    for r in rows:
        if r["model_key"] == keys(m, FREE5[3])[0]:
            r["error"] = "unavailable: daily request quota spent (HTTP 429)"
    return m, rows


def test_five_free_models_each_role_gets_a_fitting_model_with_reasons():
    m, rows = _five()
    a = auto_ladders(m, rows)
    assert a.source == "probe"
    fam = {k: v.family for k, v in m.models.items()}
    dev, rev = a.roles["developer"], a.roles["reviewer"]
    # the developer needs tool calls: the model without them is not first
    assert m.models[dev[0]].model_id in (FREE5[0], FREE5[4])
    assert fam[rev[0]] != fam[dev[0]] and rev[0] != dev[0]
    gemma = keys(m, FREE5[3])[0]
    assert gemma in a.unavailable and "quota" in a.unavailable[gemma]
    for r in ROLES:
        assert 2 <= len(a.roles[r]) <= 3, r
        assert gemma not in a.roles[r], r  # enough available models: the dead one is left out
        assert a.reasons[r].startswith(a.roles[r][0]) and "fallback:" in a.reasons[r]
    assert "different family" in a.reasons["reviewer"]
    assert any("Unavailable" in w for w in a.warnings)
    assert a.scores["developer"][dev[0]] >= max(a.scores["developer"].values())


def test_a_stale_unavailable_probe_is_not_believed():
    m, rows = _five()
    gemma = keys(m, FREE5[3])[0]
    for r in rows:
        if r["model_key"] == gemma:
            r["ts"] = "2026-01-01T00:00:00+00:00"
    assert gemma not in auto_ladders(m, rows).unavailable


def test_unavailable_from_the_gateway_ranks_a_model_last():
    m, rows = _five()
    best = auto_ladders(m, rows).roles["developer"][0]
    a = auto_ladders(m, rows, unavailable={best: "request quota spent until 23:00 UTC"})
    assert best not in a.roles["developer"]
    assert a.unavailable[best].startswith("request quota spent")


def test_real_context_from_probe_rows_and_bench_results_count_for_the_developer():
    m = mk(["a-70b", "b-70b"])
    rows = [dict(model_key=k, check_name=c, score=1.0, latency_ms=100, run_id="p", ts=None,
                 context=ctx) for k, ctx in (("a-70b", 8192), ("b-70b", 131072))
            for c in ("bugfix", "tool_call", "json_plan")]
    assert auto_ladders(m, rows).roles["developer"][0] == "b-70b"  # 128k beats 8k
    flipped = auto_ladders(m, rows, bench={"a-70b": 1.0, "b-70b": 0.0})
    assert flipped.roles["developer"][0] == "a-70b"


def test_apply_auto_selection_from_the_db_per_model_latest_batch(db, bus):
    from autominds.ladders import apply_auto_selection, latest_probe_rows
    m = mk(["qwen3-coder-480b", "llama-3.3-70b"])
    q, l = keys(m, "qwen3-coder-480b")[0], keys(m, "llama-3.3-70b")[0]
    for run, k, score in (("p1", q, 1.0), ("p1", l, 0.0), ("p2", l, 0.0), ("p3", q, 0.0)):
        for c in ("bugfix", "tool_call", "review_catch", "json_plan", "summarize"):
            db.insert("probe_results", run_id=run, model_key=k, check_name=c, score=score,
                      latency_ms=5, ts="t", context=65536)
    rows = latest_probe_rows(db)
    assert {(r["model_key"], r["run_id"]) for r in rows} == {(q, "p3"), (l, "p2")}
    m.roles = {"developer": [q], "custom": [q]}
    auto = apply_auto_selection(m, db, bus=bus, run_id="r1")
    assert m.roles["developer"] == auto.roles["developer"] and m.roles["custom"] == [q]
    assert m.models[q].context == 65536
    ev = db.one("SELECT summary FROM events WHERE run_id='r1' AND type='decision'")
    assert ev["summary"].startswith("role ladders chosen automatically")


def test_roles_auto_in_config_turns_on_selection_and_the_gateway_builds_ladders(db, bus):
    from autominds.gateway.core import Gateway
    m = ModelsConfig(providers={"p": dict(base_url="http://x")}, roles="auto", models={
        k: dict(provider="p", model_id=k, open_weight=True, family=guess_family(k))
        for k in ("qwen3-coder-480b", "llama-3.3-70b")})
    assert m.selection == "auto" and m.roles == {}
    gw = Gateway(m, db, bus)
    assert m.ladder("developer") and m.ladder("reviewer")
    assert gw.refresh_auto_ladders("r9") is not None
    m.selection = "manual"
    assert gw.refresh_auto_ladders("r9") is None
