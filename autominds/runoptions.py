"""Per-run pipeline options: how far a run goes and which side effects it may have."""
from __future__ import annotations

from typing import TYPE_CHECKING, Literal, get_args

from pydantic import BaseModel, model_validator

if TYPE_CHECKING:
    from autominds.config import AppConfig

StopAfter = Literal["spec", "plan", "review", "merge", "full"]
STOP_AFTER: tuple[str, ...] = get_args(StopAfter)
STOP_LABELS = {"spec": "spec", "plan": "plan", "review": "review (no merge)",
               "merge": "merge (no final QA or deploy)", "full": "everything"}
# the stations a run option can leave out, in pipeline order; `deploy` is the local smoke run
SKIPPABLE = ("planner", "developer", "gate", "reviewer", "merge", "final_qa", "deploy")
# what a run delivers once it is done: keep the work local, ask to push the target to its git
# remote, or ask to deploy it to an environment. Push and deploy always wait for a human approval.
Delivery = Literal["local", "push", "deploy"]
DELIVERIES: tuple[str, ...] = get_args(Delivery)
DELIVERY_LABELS = {"local": "keep local", "push": "push (awaits approval)",
                   "deploy": "deploy (awaits approval)"}


class RunOptions(BaseModel):
    """`stop_after`: spec (scout, standards, analyst), plan (+ planner), review (+ developer,
    gate and reviewer per task on stacked branches, no merge), merge (+ merges, no final QA or
    deploy) or full. The report always runs.

    `delivery` says what happens to the target branch after the report: `local` keeps the merges
    there, `push` requests a push of it and `deploy` a deployment to `deploy_env` (default
    `local`); both requests wait for a human approval in the portal (autominds.delivery). The run
    pushes its target by itself (after a merge, at the checkpoint, at the end) only once a push
    of it was approved.

    `push` (None follows `factory.push`) is the run's permission to push *task branches* for
    `github_review` pull requests during the run, an opt-in the user confirms when creating the
    run; it never pushes the target. A stored run with `push: true` and no `delivery` (created
    before deliveries existed) reads as `delivery: push`.

    `deploy` (name kept for compatibility) switches the in-run smoke run: start the app, probe
    it, stop it. It deploys nothing."""
    stop_after: StopAfter = "full"
    push: bool | None = None
    deploy: bool = True
    final_qa: bool = True
    github_review: bool = False
    delivery: Delivery = "local"
    deploy_env: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _legacy_push(cls, data):
        if isinstance(data, dict) and data.get("delivery") is None:
            data = {**data, "delivery": "push" if data.get("push") is True else "local"}
        return data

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
        """This run asks for a push of its target: only a run that merges into it, with delivery
        `push`. The push itself still waits for an approval (autominds.delivery)."""
        return self.merges and self.delivery == "push"

    def branch_push(self, cfg: AppConfig) -> bool:
        """Task branches may be pushed for pull requests (`push`, unset: `factory.push`)."""
        return cfg.factory.push if self.push is None else self.push

    @property
    def environment(self) -> str:
        """The environment a `deploy` delivery targets."""
        return self.deploy_env or "local"

    def skipped_stations(self) -> list[str]:
        """The stations these options leave out, in pipeline order."""
        runs = {"planner": self.stop_after != "spec", "developer": self.runs_tasks,
                "gate": self.runs_tasks, "reviewer": self.runs_tasks, "merge": self.merges,
                "final_qa": self.runs_final_qa, "deploy": self.runs_deploy}
        return [name for name in SKIPPABLE if not runs[name]]

    def summary(self, cfg: AppConfig) -> str:
        def on(flag: bool) -> str:
            return "on" if flag else "off"

        delivery = DELIVERY_LABELS[self.delivery]
        if self.delivery == "deploy":
            delivery = f"deploy to {self.environment} (awaits approval)"
        github = " | review on GitHub (task branches pushed)" if self.github_review else ""
        return (f"run until {STOP_LABELS[self.stop_after]} | delivery {delivery}{github} "
                f"| final QA {on(self.runs_final_qa)} | smoke run {on(self.runs_deploy)}")
