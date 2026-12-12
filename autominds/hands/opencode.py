"""OpenCode adapter: runs `opencode run` headless against the gateway with an isolated HOME."""
from __future__ import annotations

import json
import threading
from pathlib import Path

from autominds.config import ModelNotAllowed, ModelsConfig, UnknownModel
from autominds.events import EventBus, EventType
from autominds.hands.base import (ABORTED, HandsResult, build_cache_env, child_env, gateway_base,
                                  run_streaming, was_aborted)
from autominds.hands.brief import TaskBrief
from autominds.prompts import PROMPTS_DIR
from autominds.stations.standards import _read_doc

SUMMARY_CHARS = 300
SKILL_CHARS = 20_000
DEFAULT_COMMAND = ["npx", "-y", "opencode-ai@1.19.6"]
DENIED_BASH = ["git push*", "git commit*", "git checkout*", "git reset*", "sudo *"]
# every tool definition rides along on every call (~8k chars for these four); a factory task never
# spawns sub-agents or fetches the web, and todo lists cost a model round trip each
OUTPUT_TOKENS = 8192
DISABLED_TOOLS = {"task": False, "todowrite": False, "todoread": False, "webfetch": False}


class OpenCodeHands:
    name = "opencode"

    def __init__(self, bus: EventBus, runs_dir: Path, models: ModelsConfig, data_dir: Path,
                 command: list[str] | None = None):
        self.bus = bus
        self.runs_dir = Path(runs_dir)
        self.models = models
        self.data_dir = Path(data_dir)
        self.command = list(command or DEFAULT_COMMAND)

    def _allowed_models(self) -> dict[str, dict]:
        allowed = {}
        for key in self.models.models:
            try:
                self.models.resolve(key)
            except (ModelNotAllowed, UnknownModel):
                continue
            ctx = self.models.models[key].context
            # without a limit opencode never compacts and asks 32000 output tokens per call
            allowed[key] = {"name": key, "limit": {"context": ctx, "output": min(OUTPUT_TOKENS, ctx // 4)}}
        return allowed

    def _write_config(self, hands_dir: Path, base_url: str) -> Path:
        config = {
            "$schema": "https://opencode.ai/config.json",
            "provider": {"autominds": {
                "npm": "@ai-sdk/openai-compatible", "name": "AutoMinds Gateway",
                "options": {"baseURL": base_url, "apiKey": "local"},
                "models": self._allowed_models(),
            }},
            "permission": {
                "bash": {"*": "allow", **{p: "deny" for p in DENIED_BASH}},
                "edit": "allow",
                # the coding agent works inside its repo: no reading the factory, other runs or data/
                "external_directory": "deny",
            },
            "tools": DISABLED_TOOLS,
            # replaces opencode's interactive-chat system prompt (~10k chars, sent on every call)
            "agent": {"build": {"prompt": (PROMPTS_DIR / "developer_system.md")
                                .read_text(encoding="utf-8").strip()}},
            "autoupdate": False,
            "share": "disabled",
        }
        path = hands_dir / "opencode.json"
        path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        return path

    def _install_skills(self, brief: TaskBrief, home: Path) -> None:
        for n, skill in enumerate(brief.skills, 1):
            name = f"{skill.topic}-{n}"
            try:
                body = _read_doc(Path(skill.path))[:SKILL_CHARS]
            except Exception as e:
                self.bus.emit(brief.run_id, EventType.ERROR, "developer",
                              f"skill {skill.path} unreadable: {e}", task_id=brief.task_id)
                continue
            target = home / ".claude" / "skills" / name
            target.mkdir(parents=True, exist_ok=True)
            title = " ".join(skill.title.split())
            (target / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: {json.dumps(title)}\n---\n\n{body}\n",
                encoding="utf-8")

    def run(self, brief: TaskBrief, workdir: Path, model_key: str, gateway_url: str,
            timeout_s: int, attempt: int,
            cancel: threading.Event | None = None) -> HandsResult:
        run_id, n = brief.run_id, brief.task_id
        hands_dir = (self.runs_dir / run_id / "hands").resolve()
        home = hands_dir / "home"
        for d in (home / ".config", home / ".local" / "share"):
            d.mkdir(parents=True, exist_ok=True)
        cache = (self.data_dir / "opencode-cache").resolve()
        cache.mkdir(parents=True, exist_ok=True)
        config = self._write_config(hands_dir, gateway_base(gateway_url, run_id, n))
        self._install_skills(brief, home)
        transcript = hands_dir / f"task-{n}-{attempt}.jsonl"
        npm_cache = (self.data_dir / "npm-cache").resolve()
        npm_cache.mkdir(parents=True, exist_ok=True)
        env = child_env({
            "OPENCODE_CONFIG": str(config), "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_CACHE_HOME": str(cache),
            "npm_config_cache": str(npm_cache),
            **build_cache_env(),
        })
        tail = [*self.command, "run", "--pure", "--auto", "-m", f"autominds/{model_key}",
                "--format", "json", "--title", f"task-{n}", "--dir", str(workdir)]
        argv = [*tail, brief.render()]
        counts = {"steps": 0}
        summary = {"text": ""}

        with open(transcript, "w", encoding="utf-8") as out:
            def on_line(line: str) -> None:
                out.write(line + "\n")
                out.flush()
                step = self._step_summary(line, summary)
                if step is None:
                    return
                counts["steps"] += 1
                self.bus.emit(run_id, EventType.HANDS_STEP, "developer", step, task_id=n,
                              attempt=attempt, model_key=model_key)
                self.bus.set_agent(run_id, "developer", "working", step=step, task_id=n,
                                   model_key=model_key)

            code, timed_out = run_streaming(
                self.bus, run_id, n, argv, " ".join([*tail, "<brief>"]), Path(workdir), env,
                timeout_s, on_line, cancel)
        error = None
        if was_aborted(code, cancel):
            error = ABORTED
        elif timed_out:
            error = f"timeout after {timeout_s}s"
        elif code != 0:
            error = f"opencode exited with code {code}"
        return HandsResult(ok=error is None, summary=summary["text"], steps=counts["steps"],
                           transcript_path=transcript, error=error)

    @staticmethod
    def _step_summary(line: str, summary: dict[str, str]) -> str | None:
        try:
            event = json.loads(line)
        except ValueError:
            return None
        if not isinstance(event, dict):
            return None
        part = event.get("part") or {}
        kind = event.get("type")
        if kind == "text":
            text = str(part.get("text", ""))[:SUMMARY_CHARS]
            summary["text"] = text
            return text
        if kind == "tool_use":
            args = json.dumps((part.get("state") or {}).get("input", {}), separators=(",", ":"))
            return f"{part.get('tool', 'tool')}: {args}"[:SUMMARY_CHARS]
        if kind == "step_finish":
            total = (part.get("tokens") or {}).get("total", 0)
            return f"step done ({total} tokens)"[:SUMMARY_CHARS]
        return None
