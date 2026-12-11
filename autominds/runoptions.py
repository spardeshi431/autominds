"""Per-run pipeline options: how far a run goes and which side effects it may have."""
from __future__ import annotations

from typing import TYPE_CHECKING, Literal, get_args

from pydantic import BaseModel

if TYPE_CHECKING:
    from autominds.config import AppConfig

StopAfter = Literal["spec", "plan", "review", "merge", "full"]
STOP_AFTER: tuple[str, ...] = get_args(StopAfter)
STOP_LABELS = {"spec": "spec", "plan": "plan", "review": "review (no merge)",
               "merge": "merge (no final QA or deploy)", "full": "everything"}
# the stations a run option can leave out, in pipeline order
SKIPPABLE = ("planner", "developer", "gate", "reviewer", "merge", "final_qa", "deploy")


class RunOptions(BaseModel):
    """`stop_after`: spec (scout, standards, analyst), plan (+ planner), review (+ developer,
    gate and reviewer per task on stacked branches, no merge), merge (+ merges, no final QA or
    deploy) or full. The report always runs. `push` None follows `factory.push`."""
    stop_after: StopAfter = "full"
    push: bool | None = None
    deploy: bool = True
    final_qa: bool = True
    github_review: bool = False

    @classmethod
    def from_json(cls, text: str | None) -> RunOptions:
        """A run row's `options_json`; a run created before the column existed has the defaults."""
        return cls.model_validate_json(text) if text else cls()

    @property
    def runs_tasks(self) -> bool:
        return self.stop_after in ("review", "merge", "full")

    @property
    def merges(self) -> bool:
        return self.stop_after in ("merge", "full")

    @property
    def runs_final_qa(self) -> bool:
        return self.stop_after == "full" and self.final_qa

    @property
    def runs_deploy(self) -> bool:
        return self.stop_after == "full" and self.deploy

    def effective_push(self, cfg: AppConfig) -> bool:
        """The target is pushed only by a run that merges into it, and when `push` (or, unset,
        `factory.push`) allows it."""
        if not self.merges:
            return False
        return cfg.factory.push if self.push is None else self.push

    def skipped_stations(self) -> list[str]:
        """The stations these options leave out, in pipeline order."""
        runs = {"planner": self.stop_after != "spec", "developer": self.runs_tasks,
                "gate": self.runs_tasks, "reviewer": self.runs_tasks, "merge": self.merges,
                "final_qa": self.runs_final_qa, "deploy": self.runs_deploy}
        return [name for name in SKIPPABLE if not runs[name]]

    def summary(self, cfg: AppConfig) -> str:
        def on(flag: bool) -> str:
            return "on" if flag else "off"

        return (f"run until {STOP_LABELS[self.stop_after]} | push {on(self.effective_push(cfg))} "
                f"| final QA {on(self.runs_final_qa)} | deploy {on(self.runs_deploy)}")
