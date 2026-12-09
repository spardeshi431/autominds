"""Scripted stand-in for Hands: writes canned files for each (task_id, attempt)."""
from __future__ import annotations

from pathlib import Path

from autominds.hands.base import HandsResult
from autominds.hands.brief import TaskBrief


class SimulatedCrash(BaseException):
    """The factory thread dying mid-step; not an ordinary error, so not a failed attempt."""


class FakeHands:
    """`script[(task_id, attempt)]` maps repo-relative paths to file contents.

    A scripted entry is written into the workdir and returns ok; a missing entry returns
    ok=False. A key in `raise_on` raises RuntimeError (an error inside the attempt); a key in
    `crash_on` raises SimulatedCrash (the run thread dies).
    """

    name = "fake"

    def __init__(self, script: dict[tuple[int, int], dict[str, str]],
                 crash_on: set[tuple[int, int]] | None = None,
                 raise_on: set[tuple[int, int]] | None = None):
        self.script = dict(script)
        self.crash_on = set(crash_on or ())
        self.raise_on = set(raise_on or ())
        self.calls: list[dict] = []

    def run(self, brief: TaskBrief, workdir: Path, model_key: str, gateway_url: str,
            timeout_s: int, attempt: int) -> HandsResult:
        key = (brief.task_id, attempt)
        self.calls.append({"task_id": brief.task_id, "attempt": attempt,
                           "model_key": model_key, "brief": brief})
        transcript = Path(workdir) / ".autominds" / f"fake-hands-{brief.task_id}-{attempt}.log"
        if key in self.crash_on:
            raise SimulatedCrash(f"simulated crash: task {brief.task_id} attempt {attempt}")
        if key in self.raise_on:
            raise RuntimeError(f"hands error: task {brief.task_id} attempt {attempt}")
        files = self.script.get(key)
        if files is None:
            return HandsResult(ok=False, summary="", steps=0, transcript_path=transcript,
                               error=f"no scripted edit for task {brief.task_id} attempt {attempt}")
        for rel, text in files.items():
            path = Path(workdir) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return HandsResult(ok=True, summary=f"wrote {len(files)} files", steps=len(files),
                           transcript_path=transcript)
