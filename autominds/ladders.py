"""Automatic role ladders: assign connected models to the factory's roles (pure, no I/O)."""
from __future__ import annotations

import math
import re
import statistics
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, Field

from autominds.config import ModelsConfig
from autominds.events import EventType
from autominds.probe.runner import LADDER_LEN

ROLES: tuple[str, ...] = ("scout", "standards", "analyst", "planner", "developer", "reviewer",
                          "qa", "reporter", "probe")

ROLE_DESCRIPTIONS: dict[str, str] = {
    "scout": "reads the repository and summarises it; detects install/test/run commands.",
    "standards": "turns the standards documents into a checklist for the reviewer.",
    "analyst": "turns the problem statement into a spec: acceptance criteria and the exact "
               "contract names.",
    "planner": "splits the spec into small tasks with dependencies.",
    "developer": "writes the code and tests for each task (through the coding agent).",
    "reviewer": "reviews each change against the acceptance criteria before merge.",
    "qa": "maps acceptance criteria to tests at the end.",
    "reporter": "writes the run summary.",
    "probe": "runs the model capability checks.",
}

LADDER_EXPLAINER = (
    "A role ladder is the ordered list of models one factory role may use. The first model does "
    "the role's work. If it fails or is unavailable, the gateway falls back to the next model on "
    "the ladder. The developer also moves up to the next model after 3 failed fix attempts. The "
    "reviewer prefers a model from a different family than the one that wrote the code, so every "
    "change gets a second opinion. Only open-weight models may be used in competition mode."
)

_FAMILIES = ("qwen", "deepseek", "glm", "llama", "mixtral", "mistral", "gemma", "phi", "kimi",
             "minimax")
_MISTRAL_ALIASES = ("codestral", "devstral")
_FAST_TOKENS = {"flash", "mini", "small", "lite", "nano", "8b", "7b", "3b"}
_LIGHT_ROLES = ("scout", "standards", "qa", "reporter", "probe")


def guess_family(model_id: str) -> str:
    name = model_id.lower()
    if "gpt-oss" in name:
        return "gpt-oss"
    if any(a in name for a in _MISTRAL_ALIASES):
        return "mistral"
    tokens = [t for t in re.split(r"[^a-z0-9]+", name) if t]
    for fam in _FAMILIES:
        if any(t.startswith(fam) for t in tokens):
            return fam
    return tokens[0] if tokens else name


class AutoLadders(BaseModel):
    roles: dict[str, list[str]]
    reasons: dict[str, str]
    warnings: list[str] = Field(default_factory=list)
    # "probe": scored from probe results (unprobed models get a prior); "heuristic": from names
    source: str = "heuristic"
    scores: dict[str, dict[str, float]] = Field(default_factory=dict)  # role -> model -> 0..1
    unavailable: dict[str, str] = Field(default_factory=dict)  # model -> why it ranks last


# Total parameters (billions) for popular models whose ids carry no `NNb` token.
KNOWN_SIZES_B: dict[str, float] = {
    "deepseek-v3": 671, "deepseek-r1": 671, "deepseek-v2": 236,
    "kimi-k2": 1000,
    "glm-4.5-air": 106, "glm-4.5": 355, "glm-4.6": 355, "glm-4.7": 355,
    "minimax-m1": 456, "minimax-m2": 230,
    "llama-4-maverick": 400, "llama-4-scout": 109,
    "qwen3-coder": 480, "qwen3-235b": 235,
    "devstral-small": 24, "devstral-medium": 120,
    "mistral-large": 123,
}
_UNKNOWN_SIZE_B = 100.0


def _explicit_size(model_id: str) -> float | None:
    """Largest explicit size in the id: `70b`, or `8x7b` read as 8*7."""
    name = model_id.lower()
    found = [float(s) for s in re.findall(r"(\d+(?:\.\d+)?)b", name)]
    found += [float(n) * float(m) for n, m in re.findall(r"(\d+)x(\d+(?:\.\d+)?)b", name)]
    return max(found, default=None)


def _known_size(model_id: str) -> float | None:
    explicit = _explicit_size(model_id)
    if explicit is not None:
        return explicit
    name = model_id.lower()
    for key in sorted(KNOWN_SIZES_B, key=len, reverse=True):
        if key in name:
            return float(KNOWN_SIZES_B[key])
    return None


def _sizes(ids: dict[str, str]) -> dict[str, float]:
    """Size per key; an unknown size is the median of the known ones (100 when none is known)."""
    known = {k: _known_size(i) for k, i in ids.items()}
    values = [v for v in known.values() if v is not None]
    fill = statistics.median(values) if values else _UNKNOWN_SIZE_B
    return {k: (v if v is not None else fill) for k, v in known.items()}


def _is_coder(model_id: str) -> bool:
    tokens = set(re.split(r"[^a-z0-9]+", model_id.lower()))
    return bool(tokens & {"coder", "code", "codestral", "devstral", "codellama"})


def _is_fast(model_id: str) -> bool:
    return bool(_FAST_TOKENS & set(re.split(r"[^a-z0-9.]+", model_id.lower())))


def _finish(ladders: dict[str, list[str]], reasons: dict[str, str],
            warnings: list[str]) -> AutoLadders:
    roles = {}
    for r in ROLES:
        seen: list[str] = []
        for k in ladders.get(r, []):
            if k not in seen:
                seen.append(k)
        roles[r] = seen[:LADDER_LEN]
    return AutoLadders(roles=roles, reasons={r: reasons[r] for r in ROLES}, warnings=warnings)


ONE_MODEL_WARNING = (
    "Only one model is connected: there is no fallback, the developer cannot move up to a "
    "stronger model, and the reviewer is the same model as the developer, so the cross-model "
    "check is lost. Add a second model if possible.")


def auto_ladders(models: ModelsConfig, probe_rows: list[dict] | None = None,
                 unavailable: dict[str, str] | None = None,
                 bench: dict[str, float] | None = None) -> AutoLadders:
    """Assign the connected models to the roles. With probe results (even partial ones) every
    model is scored per role (see ROLE_PROFILES); without any, the choice falls back to what
    the model names say (coding model, size, fast/small hints). `unavailable` (model -> why,
    e.g. a spent quota seen by the gateway) and `bench` (model -> hidden-test pass rate of the
    bench runs it developed) feed the scoring."""
    result = _assign(models, probe_rows, unavailable or {}, bench or {})
    allowed = [k for k, m in models.models.items() if models._allowed(m)]
    if len(allowed) == 1:
        result.warnings.append(ONE_MODEL_WARNING)
    return result


def _assign(models: ModelsConfig, probe_rows: list[dict] | None,
            unavailable: dict[str, str], bench: dict[str, float]) -> AutoLadders:
    allowed = sorted(k for k, m in models.models.items() if models._allowed(m))
    if not allowed:
        return _finish({}, {r: "no usable models connected." for r in ROLES},
                       ["No usable models: connect at least one open-weight model."])
    rows = [r for r in probe_rows or [] if r.get("model_key") in allowed]
    # an all-zero batch (e.g. a dead key) says nothing about the models: use the heuristics
    if (any((r.get("score") or 0) > 0 for r in rows) or bench or unavailable) and len(allowed) > 1:
        return _scored(models, allowed, rows, unavailable, bench)

    mid = {k: models.models[k].model_id for k in allowed}
    size = _sizes(mid)

    if len(allowed) == 1:
        only = allowed[0]
        return _finish(
            {r: [only] for r in ROLES},
            {r: "the only connected model." for r in ROLES},
            [])

    if len(allowed) == 2:
        a, b = allowed
        # tie -> the non-coder: order so the non-coder comes first when sizes are equal
        larger = max(allowed, key=lambda k: (size[k], not _is_coder(mid[k])))
        smaller = b if larger == a else a
        coder = next((k for k in allowed if _is_coder(mid[k])), larger)
        if all(_is_coder(mid[k]) for k in allowed):
            coder = larger
        other = b if coder == a else a
        fast_hinted = [k for k in allowed if _is_fast(mid[k])]
        fast = (fast_hinted[0] if len(fast_hinted) == 1
                else min(allowed, key=lambda k: (size[k], _is_coder(mid[k]))))
        fast_other = b if fast == a else a
        strong = larger
        strong_other = smaller
        ladders = {"developer": [coder, other], "reviewer": [other, coder],
                   "planner": [strong, strong_other], "analyst": [strong, strong_other]}
        reasons = {
            "developer": f"{coder} is the coding model (or the larger one); {other} is the fallback.",
            "reviewer": f"{other} first, so the review is a second opinion on {coder}'s code.",
            "planner": f"{strong} is the larger model; {strong_other} is the fallback.",
            "analyst": f"{strong} is the larger model; {strong_other} is the fallback.",
        }
        for r in _LIGHT_ROLES:
            ladders[r] = [fast, fast_other]
            reasons[r] = f"{fast} is the faster or smaller model, enough for this light role."
        return _finish(ladders, reasons, [])

    by_size = sorted(allowed, key=lambda k: (-size[k], k))
    dev = sorted(allowed, key=lambda k: (not _is_coder(mid[k]), -size[k], k))
    dev_family = models.models[dev[0]].family
    rev = sorted(allowed, key=lambda k: (models.models[k].family == dev_family, -size[k], k))
    light = sorted(allowed, key=lambda k: (not _is_fast(mid[k]), size[k], k))
    ladders = {"developer": dev, "reviewer": rev, "planner": by_size, "analyst": by_size}
    reasons = {
        "developer": "coding models first, then by size (largest first).",
        "reviewer": f"models from a different family than {dev[0]} ({dev_family}) first, "
                    "then by size.",
        "planner": "largest models first.",
        "analyst": "largest models first.",
    }
    for r in _LIGHT_ROLES:
        ladders[r] = light
        reasons[r] = "fast or small models first: this is a light role."
    return _finish(ladders, reasons, [])


# ---- scored assignment (probe results, latency, price, context, availability) ----------------

# What each role needs, as weights over a model's features (each in [0, 1]). Probe checks:
# tool_call (OpenAI-style function calling, which the coding agent depends on), bugfix (code),
# json_plan / long_json (strict JSON, short and ~7k-token input), review_catch, summarize.
# Derived: json (mean of the JSON checks), speed (fastest = 1), cheap (cheapest = 1),
# context (8k = 0 .. 128k+ = 1), bench (hidden-test pass rate of bench runs it developed).
_HEAVY_JSON = {"json": 3.0, "long_json": 2.0, "review_catch": 1.5, "context": 1.5,
               "speed": 0.5, "cheap": 0.5}
_LIGHT = {"json": 2.0, "summarize": 2.0, "speed": 2.0, "cheap": 2.0, "long_json": 1.0}
ROLE_PROFILES: dict[str, dict[str, float]] = {
    "developer": {"tool_call": 3.0, "bugfix": 3.0, "context": 2.0, "bench": 2.0, "json": 1.0,
                  "speed": 0.5, "cheap": 0.5},
    "reviewer": {"review_catch": 3.0, "json": 2.0, "bugfix": 1.0, "context": 1.0, "speed": 0.5},
    "analyst": _HEAVY_JSON,
    "planner": _HEAVY_JSON,
    **{r: _LIGHT for r in _LIGHT_ROLES},
}
_FEATURE_LABELS = {"tool_call": "tool calls", "bugfix": "bug fix", "json": "JSON",
                   "long_json": "long-input JSON", "review_catch": "review", "summarize": "summary",
                   "speed": "speed", "cheap": "price", "context": "context", "bench": "bench"}
_CODE_CHECKS = ("tool_call", "bugfix")
REVIEWER_FLOOR = 0.4  # another family reviews only if it scores at least this share of the best
UNAVAILABLE_FACTOR = 0.05  # an unavailable model keeps a place only as the last fallback
AVAILABILITY_FRESH = timedelta(hours=24)  # an old "unavailable" probe result is not believed
_CONTEXT_LOW, _CONTEXT_HIGH = 8_192, 131_072


def _fresh(ts: str | None, now: datetime) -> bool:
    try:
        when = datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return False
    if when is None:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return now - when <= AVAILABILITY_FRESH


def _context_feature(tokens: int) -> float:
    if tokens <= _CONTEXT_LOW:
        return 0.0
    return min(1.0, math.log2(tokens / _CONTEXT_LOW) / math.log2(_CONTEXT_HIGH / _CONTEXT_LOW))


_PROBE_CHECKS = ("tool_call", "bugfix", "json_plan", "long_json", "review_catch", "summarize")


def _features(models: ModelsConfig, allowed: list[str], rows: list[dict],
              unavailable: dict[str, str], bench: dict[str, float]
              ) -> tuple[dict[str, dict[str, float]], dict[str, str], dict[str, int],
                         dict[str, set[str]]]:
    """-> (features per model, unavailable model -> reason, context per model,
    checks guessed per model because the probe has not run them)."""
    now = datetime.now(UTC)
    mid = {k: models.models[k].model_id for k in allowed}
    size = _sizes(mid)
    lo, hi = math.log(min(size.values())), math.log(max(size.values()))
    checks: dict[str, dict[str, float]] = {k: {} for k in allowed}
    latency: dict[str, list[int]] = {k: [] for k in allowed}
    context = {k: models.models[k].context for k in allowed}
    down = dict(unavailable)
    for r in rows:
        k, name = r["model_key"], r.get("check_name")
        if r.get("context"):
            context[k] = int(r["context"])
        if name == "availability":
            if not (r.get("score") or 0) and _fresh(r.get("ts"), now) and k not in down:
                down[k] = r.get("error") or "unavailable in the last probe"
            continue
        if name:
            checks[k][name] = float(r.get("score") or 0.0)
        if (r.get("score") or 0) > 0 and r.get("latency_ms"):
            latency[k].append(int(r["latency_ms"]))
    mean_lat = {k: sum(v) / len(v) for k, v in latency.items() if v}
    fastest = min(mean_lat.values(), default=None)
    cost = {k: models.models[k].price_in_per_m + models.models[k].price_out_per_m
            for k in allowed}
    cheapest = min(cost.values())
    out: dict[str, dict[str, float]] = {}
    guessed: dict[str, set[str]] = {}
    for k in allowed:
        rel = (math.log(size[k]) - lo) / (hi - lo) if hi > lo else 0.5
        prior = 0.35 + 0.2 * rel  # an unprobed model: a guess from its size, below a passed check
        f: dict[str, float] = {}
        guessed[k] = {c for c in _PROBE_CHECKS if c not in checks[k]}
        for name in _PROBE_CHECKS:
            guess = prior + (0.1 if name in _CODE_CHECKS and _is_coder(mid[k]) else 0.0)
            f[name] = checks[k].get(name, guess)
        f["json"] = (f["json_plan"] + f["long_json"]) / 2
        f["speed"] = (fastest / mean_lat[k] if k in mean_lat and mean_lat[k] > 0
                      else (0.6 if _is_fast(mid[k]) else 0.4))
        f["cheap"] = 1.0 if cost[k] <= 0 else cheapest / cost[k]
        f["context"] = _context_feature(context[k])
        f["bench"] = bench.get(k, prior)
        out[k] = f
    return out, down, context, guessed


def _role_score(features: dict[str, float], profile: dict[str, float]) -> float:
    return sum(w * features[f] for f, w in profile.items()) / sum(profile.values())


def _strengths(features: dict[str, float], profile: dict[str, float], context: int,
               guessed: set[str]) -> str:
    top = sorted(profile, key=lambda f: (-profile[f] * features[f], f))[:3]
    parts = []
    for f in top:
        if f == "context":
            parts.append(f"context {context // 1000}k")
        elif f in guessed:
            parts.append(f"{_FEATURE_LABELS[f]} not probed")
        else:
            parts.append(f"{_FEATURE_LABELS[f]} {features[f]:.2f}")
    return ", ".join(parts)


def _scored(models: ModelsConfig, allowed: list[str], rows: list[dict],
            unavailable: dict[str, str], bench: dict[str, float]) -> AutoLadders:
    feats, down, context, guessed = _features(models, allowed, rows, unavailable, bench)
    family = {k: models.models[k].family for k in allowed}
    scores: dict[str, dict[str, float]] = {}
    ranked: dict[str, list[str]] = {}
    profiles = {r: {f: w for f, w in p.items() if f != "bench" or bench}  # no bench run: no say
                for r, p in ROLE_PROFILES.items()}
    for role in ROLES:
        profile = profiles[role]
        sc = {k: round(_role_score(feats[k], profile) * (UNAVAILABLE_FACTOR if k in down else 1.0),
                       4) for k in allowed}
        scores[role] = sc
        ranked[role] = sorted(allowed, key=lambda k: (-sc[k], k))
    # a second opinion: the reviewer's first choice is from another family than the developer's
    # model (else at least another model), unless that one is far weaker at reviewing
    dev0 = ranked["developer"][0]
    rev = ranked["reviewer"]
    floor = REVIEWER_FLOOR * scores["reviewer"][rev[0]]
    good = [k for k in rev if k not in down and scores["reviewer"][k] >= floor]
    pick = (next((k for k in good if family[k] != family[dev0]), None)
            or next((k for k in good if k != dev0), None) or rev[0])
    ranked["reviewer"] = [pick] + [k for k in rev if k != pick]

    ladders, reasons, warnings = {}, {}, []
    for role in ROLES:
        order = ranked[role]
        live = [k for k in order if k not in down]
        # unavailable models only as a tail, when needed for a fallback (>= 2 models)
        ladder = (live if len(live) >= 2 else live + [k for k in order if k in down])[:LADDER_LEN]
        ladders[role] = ladder
        top = ladder[0]
        strengths = _strengths(feats[top], profiles[role], context[top], guessed[top])
        why = f"{top} scores best for {role} ({strengths})"
        if role == "reviewer":
            if family[top] != family[dev0]:
                why = (f"{top} ({family[top]}) reviews: a different family from the developer's "
                       f"{dev0} ({family[dev0]}); {strengths}")
            elif top != dev0:
                why = (f"{top} reviews: no usable model of another family, but it is a different "
                       f"model from the developer's {dev0}")
            else:
                why = (f"{top} reviews its own code: no other model reviews well enough "
                       f"({strengths})")
        if top in down:
            why = f"{top}: the only choice, though it was unavailable ({down[top]})"
        rest = ladder[1:]
        reasons[role] = why + (f"; fallback: {', '.join(rest)}." if rest else ".")
    probed = {r["model_key"] for r in rows}
    unprobed = [k for k in allowed if k not in probed]
    if unprobed:
        warnings.append("Not probed yet, ranked by a guess from the name: " + ", ".join(unprobed)
                        + ". Run the probe for a better choice.")
    partly = sorted({c for k in allowed if k in probed for c in guessed[k]})
    if partly:
        warnings.append("The latest probe did not run " + ", ".join(partly) + " for every model: "
                        "those scores are guesses. Run the probe again.")
    if down:
        warnings.append("Unavailable, ranked last: " + "; ".join(f"{k} ({v})"
                                                             for k, v in sorted(down.items())))
    out = _finish(ladders, reasons, warnings)
    out.source = "probe" if rows else "heuristic"
    out.scores = scores
    out.unavailable = down
    return out


# ---- inputs from the database and live application -------------------------------------------

def latest_probe_rows(db) -> list[dict]:
    """Each model's rows from the latest probe batch that included it."""
    return db.query(
        "SELECT p.* FROM probe_results p JOIN (SELECT model_key, MAX(id) AS mid FROM probe_results "
        "GROUP BY model_key) l ON p.model_key = l.model_key "
        "AND p.run_id IS (SELECT run_id FROM probe_results WHERE id = l.mid) ORDER BY p.id")


def bench_scores(db) -> dict[str, float]:
    """Model -> mean hidden-test pass rate of the bench runs whose code it mostly wrote."""
    rates: dict[str, list[float]] = {}
    for b in db.query("SELECT run_id, hidden_passed, hidden_total FROM bench_results "
                      "WHERE run_id IS NOT NULL AND hidden_total > 0"):
        top = db.one("SELECT model_key, COUNT(*) AS n FROM llm_calls WHERE run_id=? AND "
                     "agent='developer' AND status='ok' GROUP BY model_key ORDER BY n DESC LIMIT 1",
                     (b["run_id"],))
        if top and top["model_key"]:
            rates.setdefault(top["model_key"], []).append(b["hidden_passed"] / b["hidden_total"])
    return {k: sum(v) / len(v) for k, v in rates.items()}


def suggestion(models: ModelsConfig, db, gateway=None) -> AutoLadders:
    """The automatic ladders for the current model set from everything known now."""
    unavailable = gateway.unavailable() if gateway is not None else {}
    return auto_ladders(models, latest_probe_rows(db), unavailable, bench_scores(db))


def apply_probe_contexts(models: ModelsConfig, rows: list[dict]) -> None:
    """Use the context window the probe read from the provider instead of the configured one."""
    for r in rows:
        model = models.models.get(r.get("model_key"))
        if model is not None and r.get("context") and model.context != r["context"]:
            model.context = int(r["context"])


def apply_auto_selection(models: ModelsConfig, db, gateway=None, bus=None,
                         run_id: str = "system") -> AutoLadders:
    """Replace the live role ladders with the automatic ones (in memory; the overlay is untouched)."""
    rows = latest_probe_rows(db)
    apply_probe_contexts(models, rows)
    auto = suggestion(models, db, gateway)
    roles = dict(models.roles)
    roles.update({r: v for r, v in auto.roles.items() if v})
    models.roles = roles
    if bus is not None:
        bus.emit(run_id, EventType.DECISION, "models",
                 "role ladders chosen automatically: " + "; ".join(
                     f"{r}: {' > '.join(v)}" for r, v in auto.roles.items() if v),
                 roles=auto.roles, reasons=auto.reasons, source=auto.source)
    return auto
