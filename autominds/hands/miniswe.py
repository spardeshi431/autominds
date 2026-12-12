"""mini-swe-agent adapter: runs autominds.hands.miniswe_runner in an isolated subprocess."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from autominds.config import ModelsConfig
from autominds.events import EventBus
from autominds.hands.base import (ABORTED, HandsResult, build_cache_env, child_env, gateway_base,
                                  run_streaming, was_aborted)
from autominds.hands.brief import TaskBrief

TAIL_LINES = 5


class MiniSweHands:
    name = "miniswe"

    def __init__(self, bus: EventBus, runs_dir: Path, models: ModelsConfig,
                 python: str = sys.executable):
        self.bus = bus
        self.runs_dir = Path(runs_dir)
        self.models = models
        self.python = python

    def run(self, brief: TaskBrief, workdir: Path, model_key: str, gateway_url: str,
            timeout_s: int, attempt: int,
            cancel: threading.Event | None = None) -> HandsResult:
        run_id, n = brief.run_id, brief.task_id
        hands_dir = (self.runs_dir / run_id / "hands").resolve()
        home = hands_dir / "home"
        home.mkdir(parents=True, exist_ok=True)
        brief_path = hands_dir / f"task-{n}-{attempt}.brief.json"
        traj = hands_dir / f"task-{n}-{attempt}.traj.json"
        brief_path.write_text(json.dumps({
            "brief": brief.to_json(), "text": brief.render(), "model_key": model_key,
            "api_base": gateway_base(gateway_url, run_id, n), "workdir": str(workdir),
            "timeout_s": timeout_s,
        }, indent=2), encoding="utf-8")
        argv = [self.python, "-m", "autominds.hands.miniswe_runner", str(brief_path), str(traj)]
        env = child_env({"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                         "XDG_DATA_HOME": str(home / ".local" / "share"),
                         **build_cache_env(), **brief.env})
        self.bus.set_agent(run_id, "developer", "working", step="mini-swe-agent running",
                           task_id=n, model_key=model_key)
        lines: list[str] = []
        code, timed_out = run_streaming(self.bus, run_id, n, argv, " ".join(argv), Path(workdir),
                                        env, timeout_s + 30, lines.append, cancel)
        error = None
        if was_aborted(code, cancel):
            error = ABORTED
        elif timed_out:
            error = f"timeout after {timeout_s}s"
        elif code != 0:
            error = f"mini-swe-agent exited with code {code}: " + " | ".join(lines[-TAIL_LINES:])
        steps, summary = _read_traj(traj)
        return HandsResult(ok=error is None, summary=summary, steps=steps,
                           transcript_path=traj, error=error)


def _read_traj(traj: Path) -> tuple[int, str]:
    try:
        messages = json.loads(traj.read_text(encoding="utf-8")).get("messages", [])
    except (OSError, ValueError):
        return 0, ""
    assistant = [m for m in messages if m.get("role") == "assistant"]
    last = assistant[-1].get("content") if assistant else ""
    return len(assistant), (last if isinstance(last, str) else "")[:300]
