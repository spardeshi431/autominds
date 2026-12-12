"""RunContext: the object every station receives."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from autominds.config import AppConfig
from autominds.db import DB, now_iso
from autominds.events import EventBus, EventType
from autominds.workspace.git import Git
from autominds.workspace.shell import Shell


@dataclass
class RunContext:
    run_id: str
    cfg: AppConfig
    db: DB
    bus: EventBus
    shell: Shell
    git: Git
    llm: Any
    workdir: Path
    art_dir: Path
    human: Any = None
    clock: Any = None
    station: str | None = None  # the station step being run; set by the orchestrator
    task_id: int | None = None

    def write_artifact(self, name: str, content: str | BaseModel) -> Path:
        self.art_dir.mkdir(parents=True, exist_ok=True)
        path = self.art_dir / name
        text = content.model_dump_json(indent=2) if isinstance(content, BaseModel) else content
        path.write_text(text, encoding="utf-8")
        self.db.execute(
            "INSERT OR REPLACE INTO artifacts(run_id, name, path, kind, updated_at) VALUES (?,?,?,?,?)",
            (self.run_id, name, str(path), path.suffix.lstrip("."), now_iso()),
        )
        self.bus.emit(self.run_id, EventType.ARTIFACT_WRITTEN, "system",
                      f"artifact written: {name}", task_id=self.task_id, name=name, path=str(path),
                      station=self.station)
        return path

    def read_artifact(self, name: str) -> str:
        return (self.art_dir / name).read_text(encoding="utf-8")

    def agent(self, name: str, status: str, step: str = "", task_id: int | None = None,
              model_key: str | None = None) -> None:
        self.bus.set_agent(self.run_id, name, status, step, task_id, model_key)
