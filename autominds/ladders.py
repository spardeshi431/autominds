"""Automatic role ladders: assign connected models to the factory's roles (pure, no I/O)."""
from __future__ import annotations

import re
import statistics

from pydantic import BaseModel, Field

from autominds.config import ModelsConfig
from autominds.probe.runner import LADDER_LEN, suggest_ladders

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


def _from_probe(allowed: list[str], rows: list[dict], models: ModelsConfig) -> AutoLadders:
    suggested = suggest_ladders(rows, models)
    light = suggested.get("scout", [])
    ladders = {}
    for r in ROLES:
        base = [k for k in suggested.get(r, []) if k in allowed]
        if r == "probe" and not base:
            base = list(light)
        ladders[r] = base + [k for k in allowed if k not in base]
    reasons = {
        "developer": "ranked by probe scores: bugfix, then json_plan.",
        "planner": "ranked by probe scores: json_plan, then review_catch.",
        "analyst": "ranked by probe scores: json_plan, then review_catch.",
        "reviewer": "ranked by probe review_catch score, models from a different family than the "
                    "developer's first choice first.",
    }
    for r in _LIGHT_ROLES:
        reasons[r] = "ranked by probe summarize score, then latency."
    return _finish(ladders, reasons, [])


ONE_MODEL_WARNING = (
    "Only one model is connected: there is no fallback, the developer cannot move up to a "
    "stronger model, and the reviewer is the same model as the developer, so the cross-model "
    "check is lost. Add a second model if possible.")


def auto_ladders(models: ModelsConfig, probe_rows: list[dict] | None = None) -> AutoLadders:
    result = _assign(models, probe_rows)
    allowed = [k for k, m in models.models.items() if models._allowed(m)]
    if len(allowed) == 1:
        result.warnings.append(ONE_MODEL_WARNING)
    return result


def _assign(models: ModelsConfig, probe_rows: list[dict] | None) -> AutoLadders:
    allowed = sorted(k for k, m in models.models.items() if models._allowed(m))
    if not allowed:
        return _finish({}, {r: "no usable models connected." for r in ROLES},
                       ["No usable models: connect at least one open-weight model."])
    scored = {r["model_key"] for r in probe_rows or [] if (r.get("score") or 0) > 0}
    if scored >= set(allowed):  # an all-zero batch (e.g. a dead key) says nothing: use the heuristics
        return _from_probe(allowed, probe_rows, models)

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
