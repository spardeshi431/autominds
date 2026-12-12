"""Run the checks per model, record probe_results, and suggest role ladders from the scores."""
from __future__ import annotations

import logging
import secrets
from datetime import datetime
from pathlib import Path

import yaml

from autominds.config import ModelsConfig
from autominds.db import now_iso
from autominds.llm import LLM
from autominds.probe.checks import AVAILABILITY, CHECKS, ProbeCheck, Unavailable

LADDER_LEN = 3
MODELS_LIST_TIMEOUT_S = 15.0
log = logging.getLogger(__name__)


def _measure(db, run_id: str, key: str) -> tuple[int, int, bool]:
    """(latency_ms, tokens, served_by_key) from the llm_calls this check wrote."""
    rows = db.query("SELECT model_key, status, latency_ms, prompt_tokens, completion_tokens "
                    "FROM llm_calls WHERE run_id=?", (run_id,))
    mine = [r for r in rows if r["model_key"] == key]
    latency = sum(r["latency_ms"] or 0 for r in mine)
    tokens = sum((r["prompt_tokens"] or 0) + (r["completion_tokens"] or 0) for r in mine)
    # the gateway falls back along the probe ladder; an answer from another model is not this model's
    foreign_ok = any(r["model_key"] != key and r["status"] == "ok" for r in rows)
    return latency, tokens, not foreign_ok


def _one(gateway, models: ModelsConfig, batch: str, key: str, check: ProbeCheck,
         context: int | None = None) -> dict:
    call_run = f"{batch}/{key}/{check.name}"
    score, error = 0.0, None
    try:
        score = float(check.run(LLM(gateway, call_run, models), key))
    except Unavailable as e:
        error = f"unavailable: {e}"
    except Exception as e:  # noqa: BLE001 - one failing model/check must never abort the probe
        error = f"{type(e).__name__}: {e}"
    latency, tokens, own = _measure(gateway.db, call_run, key)
    if not own:
        score, error = 0.0, error or "served by a fallback model, not the probed one"
    row = dict(model_key=key, check_name=check.name, score=max(0.0, min(1.0, score)),
               latency_ms=latency, tokens=tokens, ts=now_iso(), run_id=batch,
               error=error[:500] if error else None, context=context)
    gateway.db.insert("probe_results", **row)
    return row


def _context_length(item: dict) -> int | None:
    for value in (item.get("context_length"), (item.get("top_provider") or {}).get("context_length"),
                  item.get("max_context_length"), item.get("context_window")):
        if isinstance(value, int | float) and value > 0:
            return int(value)
    return None


def fetch_context_lengths(gateway, models: ModelsConfig, keys: list[str]) -> dict[str, int]:
    """Model key -> context window as the provider's model list states it (OpenRouter and most
    OpenAI-compatible servers: GET {base_url}/models, `context_length`). Best effort: a provider
    that does not answer, or does not say, leaves the configured value."""
    http = getattr(gateway, "http", None)
    if http is None:
        return {}
    out: dict[str, int] = {}
    wanted = {k: models.models[k] for k in keys if k in models.models}
    for name in sorted({m.provider for m in wanted.values()}):
        provider = models.providers.get(name)
        if provider is None:
            continue
        try:
            resp = http.get(provider.base_url.rstrip("/") + "/models",
                            headers=gateway._headers(provider), timeout=MODELS_LIST_TIMEOUT_S)
            items = resp.json().get("data") if resp.status_code == 200 else None
        except Exception as e:  # noqa: BLE001 - the probe goes on with the configured values
            log.info("model list of %s not read: %s", name, e)
            continue
        by_id = {i["id"]: _context_length(i) for i in items or []
                 if isinstance(i, dict) and isinstance(i.get("id"), str)}
        for k, m in wanted.items():
            if m.provider == name and by_id.get(m.model_id):
                out[k] = by_id[m.model_id]
    return out


def run_probe(gateway, models: ModelsConfig, keys: list[str] | None = None,
              config_dir: Path | None = None) -> list[dict]:
    """Per model: availability first (an unavailable model skips the other checks: they would
    only fail the same way), then every capability check. Rows carry the latency, the error and
    the model's real context window when the provider states it."""
    keys = gateway.allowed_models() if keys is None else keys
    batch = datetime.now().strftime("probe-%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    contexts = fetch_context_lengths(gateway, models, keys)
    results: list[dict] = []
    for key in keys:
        cfg = models.models.get(key)
        context = contexts.get(key) or (cfg.context if cfg else None)
        if cfg is not None and contexts.get(key):
            cfg.context = contexts[key]  # the real window from now on (output budgets use it)
        first = _one(gateway, models, batch, key, AVAILABILITY, context)
        results.append(first)
        if (first["error"] or "").startswith("unavailable:"):
            continue
        results += [_one(gateway, models, batch, key, check, context) for check in CHECKS]
    from autominds.ladders import auto_ladders  # lazy: ladders imports this module

    auto = auto_ladders(models, results)
    write_suggested(_with_configured(auto.roles, models), batch, config_dir, auto.reasons)
    refresh = getattr(gateway, "refresh_auto_ladders", None)
    if refresh is not None:
        refresh(batch)  # `selection: auto`: use the new results at once
    return results


# ---- suggestions -----------------------------------------------------------------------------

def _profile(results: list[dict], models: ModelsConfig) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in results:
        cfg = models.models.get(r["model_key"])
        if cfg is None or not models._allowed(cfg):
            continue
        p = out.setdefault(r["model_key"], {"scores": {}, "latency": [], "cost": cfg.price_in_per_m + cfg.price_out_per_m})
        p["scores"][r["check_name"]] = r["score"] or 0.0
        p["latency"].append(r["latency_ms"] or 0)
    for p in out.values():
        p["latency"] = sum(p["latency"]) / len(p["latency"])
    return out


def _with_configured(roles: dict[str, list[str]], models: ModelsConfig) -> dict[str, list[str]]:
    out = {r: list(v) for r, v in roles.items() if v}
    if models.ladder("probe"):  # the probe names its model on every call: keep the configured one
        out["probe"] = models.ladder("probe")
    for role in models.roles:  # e.g. a role the factory does not know: kept as configured
        out.setdefault(role, models.ladder(role))
    return out


def suggest_ladders(results: list[dict], models: ModelsConfig) -> dict[str, list[str]]:
    """Suggested role ladders from probe results (the per-role scoring in autominds.ladders)."""
    from autominds.ladders import auto_ladders  # lazy: ladders imports this module

    return _with_configured(auto_ladders(models, results).roles, models)


def rank_by_checks(results: list[dict], models: ModelsConfig) -> dict[str, list[str]]:
    """The first probe ranking (lexicographic on a few checks); kept for comparison."""
    prof = _profile(results, models)

    def rank(*checks: str) -> list[str]:
        def key(k: str):
            s = [-prof[k]["scores"].get(c, 0.0) for c in checks]
            return (*s, prof[k]["latency"], prof[k]["cost"], k)
        return sorted(prof, key=key)

    ladders = {
        "developer": rank("bugfix", "json_plan"),
        "planner": rank("json_plan", "review_catch"),
        "analyst": rank("json_plan", "review_catch"),
    }
    reviewers = rank("review_catch")
    dev_family = models.models[ladders["developer"][0]].family if ladders["developer"] else None
    reviewers.sort(key=lambda k: models.models[k].family == dev_family)  # stable: different family first
    ladders["reviewer"] = reviewers
    for role in ("scout", "standards", "qa", "reporter"):
        ladders[role] = rank("summarize")
    out = {role: ks[:LADDER_LEN] for role, ks in ladders.items()}
    for role in models.roles:  # e.g. `probe`: kept as configured, so a copy never empties it
        out.setdefault(role, models.ladder(role))
    return out


def write_suggested(roles: dict[str, list[str]], run_id: str, config_dir: Path | None = None,
                    reasons: dict[str, str] | None = None) -> Path:
    if config_dir is None:
        from autominds.app import config_dir as _config_dir
        config_dir = _config_dir()
    path = Path(config_dir) / "models.suggested.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    why = "".join(f"#   {r}: {t}\n" for r, t in (reasons or {}).items())
    path.write_text(f"# Suggested role ladders from {run_id}. Review, then copy into models.yaml"
                    " (or apply them on the portal's Models page).\n" + why
                    + yaml.safe_dump({"roles": roles}, sort_keys=False))
    return path
