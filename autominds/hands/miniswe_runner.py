"""Subprocess entry point: `python -m autominds.hands.miniswe_runner <brief.json> <out.traj.json>`."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import minisweagent
import yaml
from minisweagent.agents.default import DefaultAgent
from minisweagent.environments.local import LocalEnvironment
from minisweagent.models.litellm_model import LitellmModel

STEP_LIMIT = 40
COMMAND_TIMEOUT_S = 300  # one bash command: an install or a full test run fits
CONFIG = "mini.yaml"  # the tool-call variant: LitellmModel always sends the bash tool


def load_config() -> dict:
    path = Path(minisweagent.__file__).parent / "config" / CONFIG
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_templates() -> dict[str, str]:
    agent = load_config()["agent"]
    return {"system_template": agent["system_template"],
            "instance_template": agent["instance_template"]}


def build(payload: dict, traj_path: Path) -> DefaultAgent:
    cfg = load_config()
    model_cfg = cfg.get("model") or {}
    model = LitellmModel(
        model_name=f"openai/{payload['model_key']}",
        model_kwargs={**(model_cfg.get("model_kwargs") or {}),
                      "api_base": payload["api_base"], "api_key": "local"},
        cost_tracking="ignore_errors",
        observation_template=model_cfg["observation_template"],
        format_error_template=model_cfg["format_error_template"],
    )
    env = LocalEnvironment(cwd=payload["workdir"], timeout=COMMAND_TIMEOUT_S,
                           env=(cfg.get("environment") or {}).get("env") or {})
    return DefaultAgent(model, env, step_limit=STEP_LIMIT,
                        wall_time_limit_seconds=payload["timeout_s"],
                        output_path=Path(traj_path), **load_templates())


def main(brief_path: str, traj_path: str) -> int:
    payload = json.loads(Path(brief_path).read_text(encoding="utf-8"))
    result = build(payload, Path(traj_path)).run(payload["text"])
    print(json.dumps(result, default=str)[:2000])
    return 0 if result.get("exit_status") == "Submitted" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
