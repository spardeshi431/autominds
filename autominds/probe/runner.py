"""Run the checks per model, record probe_results, and suggest role ladders from the scores."""
from __future__ import annotations

import secrets
from datetime import datetime
from pathlib import Path

import yaml

from autominds.config import ModelsConfig
from autominds.db import now_iso
from autominds.llm import LLM
from autominds.probe.checks import CHECKS, ProbeCheck

LADDER_LEN = 3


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


def _one(gateway, models: ModelsConfig, batch: str, key: str, check: ProbeCheck) -> dict:
    call_run = f"{batch}/{key}/{check.name}"
    score, error = 0.0, None
    try:
        score = float(check.run(LLM(gateway, call_run, models), key))
    except Exception as e:  # noqa: BLE001 - one failing model/check must never abort the probe
        error = f"{type(e).__name__}: {e}"
    latency, tokens, own = _measure(gateway.db, call_run, key)
    if not own:
        score, error = 0.0, error or "served by a fallback model, not the probed one"
    row = dict(model_key=key, check_name=check.name, score=max(0.0, min(1.0, score)),
               latency_ms=latency, tokens=tokens, ts=now_iso(), run_id=batch)
    gateway.db.insert("probe_results", **row)
    return {**row, "error": error}


def run_probe(gateway, models: ModelsConfig, keys: list[str] | None = None,
              config_dir: Path | None = None) -> list[dict]:
    keys = gateway.allowed_models() if keys is None else keys
    batch = datetime.now().strftime("probe-%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    results = [_one(gateway, models, batch, key, check) for key in keys for check in CHECKS]
    write_suggested(suggest_ladders(results, models), batch, config_dir)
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


def suggest_ladders(results: list[dict], models: ModelsConfig) -> dict[str, list[str]]:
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


def write_suggested(roles: dict[str, list[str]], run_id: str, config_dir: Path | None = None) -> Path:
    if config_dir is None:
        from autominds.app import config_dir as _config_dir
        config_dir = _config_dir()
    path = Path(config_dir) / "models.suggested.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# Suggested role ladders from {run_id}. Review, then copy into models.yaml.\n"
                    + yaml.safe_dump({"roles": roles}, sort_keys=False))
    return path
