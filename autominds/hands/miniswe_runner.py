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


def load_templates() -> dict[str, str]:
    cfg = yaml.safe_load(
        (Path(minisweagent.__file__).parent / "config" / "default.yaml").read_text(encoding="utf-8"))
    agent = cfg["agent"]
    return {"system_template": agent["system_template"],
            "instance_template": agent["instance_template"]}


def main(brief_path: str, traj_path: str) -> int:
    payload = json.loads(Path(brief_path).read_text(encoding="utf-8"))
    model = LitellmModel(
        model_name=f"openai/{payload['model_key']}",
        model_kwargs={"api_base": payload["api_base"], "api_key": "local"},
        cost_tracking="ignore_errors",
    )
    env = LocalEnvironment(cwd=payload["workdir"])
    agent = DefaultAgent(model, env, step_limit=STEP_LIMIT,
                         wall_time_limit_seconds=payload["timeout_s"],
                         output_path=Path(traj_path), **load_templates())
    result = agent.run(payload["text"])
    print(json.dumps(result, default=str)[:2000])
    return 0 if result.get("exit_status") == "Submitted" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
