"""Pydantic models for the spec (analyst) and plan (planner) artifacts."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator
from pydantic.json_schema import SkipJsonSchema


class AcceptanceCriterion(BaseModel):
    id: str = Field(pattern=r"^AC-\d+$")
    text: str
    status: Literal["active", "added", "changed", "removed"] = "active"


class ContractItem(BaseModel):
    id: str = Field(pattern=r"^C-\d+$")
    kind: Literal["route", "symbol", "file", "cli_flag", "field", "response_shape", "other"]
    value: str  # copied verbatim from the problem
    detail: str = ""
    ac: list[str] = Field(default_factory=list)


class Ambiguity(BaseModel):
    question: str
    blocking: bool
    default: str
    options: list[str] = Field(default_factory=list)
    # why no safe default exists; a human is asked only when this is set (and blocking)
    critical: Literal["contradiction", "destructive", "unclear_goal"] | None = Field(
        default=None,
        description="Set only when no safe default exists: 'contradiction' (two explicit "
                    "requirements conflict), 'destructive' (meeting the problem deletes or breaks "
                    "existing data or behaviour the problem does not ask to change), "
                    "'unclear_goal' (the problem reads as two different products). Otherwise null.")


class Spec(BaseModel):
    version: int = 1
    summary: str
    acceptance: list[AcceptanceCriterion]
    contract: list[ContractItem]
    assumptions: list[str] = Field(default_factory=list)
    ambiguities: list[Ambiguity] = Field(default_factory=list)
    out_of_scope: list[str] = Field(default_factory=list)

    def active_acs(self) -> list[AcceptanceCriterion]:
        return [a for a in self.acceptance if a.status != "removed"]

    def to_markdown(self) -> str:
        out = [f"# Spec v{self.version}", "", self.summary, "", "## Acceptance criteria"]
        for a in self.acceptance:
            tag = "" if a.status == "active" else f" [{a.status}]"
            out.append(f"- **{a.id}**{tag}: {a.text}")
        out += ["", "## Contract"]
        for c in self.contract:
            acs = f" ({', '.join(c.ac)})" if c.ac else ""
            detail = f" - {c.detail}" if c.detail else ""
            out.append(f"- **{c.id}** [{c.kind}] `{c.value}`{detail}{acs}")
        if self.assumptions:
            out += ["", "## Assumptions", *[f"- {a}" for a in self.assumptions]]
        if self.out_of_scope:
            out += ["", "## Out of scope", *[f"- {a}" for a in self.out_of_scope]]
        return "\n".join(out) + "\n"


class PlanTask(BaseModel):
    id: int
    title: str
    kind: Literal["scaffold", "feature", "test", "deploy", "fix"]
    goal: str
    acceptance: list[str]
    contract_items: list[str]
    files: list[str]
    new_files: list[str] = Field(default_factory=list)
    tests_to_add: list[str]
    depends_on: list[int] = Field(default_factory=list)


class Plan(BaseModel):
    version: int = 1
    tasks: list[PlanTask]

    def to_markdown(self) -> str:
        out = [f"# Plan v{self.version}", ""]
        for t in self.tasks:
            deps = f" (after {', '.join(map(str, t.depends_on))})" if t.depends_on else ""
            out.append(f"## {t.id}. {t.title} [{t.kind}]{deps}")
            out.append(t.goal)
            if t.acceptance:
                out.append(f"- ACs: {', '.join(t.acceptance)}")
            if t.contract_items:
                out.append(f"- Contract: {', '.join(t.contract_items)}")
            if t.files:
                out.append(f"- Files: {', '.join(t.files)}")
            if t.new_files:
                out.append(f"- New files: {', '.join(t.new_files)}")
            if t.tests_to_add:
                out.append(f"- Tests: {'; '.join(t.tests_to_add)}")
            out.append("")
        return "\n".join(out)


REPLY_MAX_CHARS = 600
MAX_LINE = 1_000_000  # a review line beyond this is a model's mistake (and would overflow SQLite)
# how models spell the developer reply statuses (after lower-casing, dropping `'`, `-`/` ` -> `_`)
STATUS_ALIASES = {"not_yet": "not_addressed", "pending": "not_addressed", "done": "fixed",
                  "resolved": "fixed", "wontfix": "wont_fix"}


def _thread_id(v):
    """A thread id as models write it: 3, "3" or "#3"."""
    return v.strip().lstrip("#").strip() if isinstance(v, str) else v


class ReviewItem(BaseModel):
    severity: Literal["must", "should"]
    file: str | None = None
    line: int | None = Field(None, ge=1)  # a line number in the new version of the file
    text: str
    # set by the code, not the model: an unapproved test modification, never merged
    test_mod: SkipJsonSchema[bool] = False

    @field_validator("line", mode="before")
    @classmethod
    def _usable_line(cls, v):
        """A line the model got wrong ("10-12", 0, 2**63) is dropped, never a failed review."""
        if isinstance(v, str) and v.strip().isdigit():
            v = int(v.strip())
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        usable = isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= MAX_LINE
        return v if usable else None


class ThreadDecision(BaseModel):
    thread_id: int
    resolved: bool
    note: str = ""

    @field_validator("thread_id", mode="before")
    @classmethod
    def _id(cls, v):
        return _thread_id(v)

    @field_validator("note", mode="before")
    @classmethod
    def _note(cls, v):
        return "" if v is None else v


class TestModApproval(BaseModel):
    __test__ = False  # not a pytest class
    file: str
    approved: bool
    ac: str | None = None
    reason: str = ""


class Review(BaseModel):
    verdict: Literal["approve", "changes_requested"]
    items: list[ReviewItem] = Field(default_factory=list)
    test_modifications: list[TestModApproval] = Field(default_factory=list)
    summary: str = ""
    # review threads: one decision per open thread; the code applies them and sets the verdict
    thread_decisions: list[ThreadDecision] = Field(default_factory=list)

    @field_validator("thread_decisions", mode="before")
    @classmethod
    def _drop_bad_decisions(cls, v):
        """A malformed decision is dropped (its thread stays open), never a failed review."""
        if not isinstance(v, list):
            return []
        out = []
        for d in v:
            try:
                out.append(ThreadDecision.model_validate(d))
            except ValidationError:
                continue
        return out


class DeveloperReply(BaseModel):
    thread_id: int
    status: Literal["fixed", "wont_fix", "not_addressed"]
    reply: str = Field(max_length=REPLY_MAX_CHARS)

    @field_validator("thread_id", mode="before")
    @classmethod
    def _id(cls, v):
        return _thread_id(v)

    @field_validator("status", mode="before")
    @classmethod
    def _status(cls, v):
        """Spellings like `won't fix`, `not yet` or `done` are the statuses they mean."""
        if isinstance(v, str):
            v = v.strip().lower().replace("'", "").replace("-", "_").replace(" ", "_")
            v = STATUS_ALIASES.get(v, v)
        return v

    @field_validator("reply", mode="before")
    @classmethod
    def _cap(cls, v):
        return v[:REPLY_MAX_CHARS] if isinstance(v, str) else v


class DeveloperReplies(BaseModel):
    replies: list[DeveloperReply] = Field(default_factory=list)

    @field_validator("replies", mode="before")
    @classmethod
    def _drop_bad_replies(cls, v):
        """A malformed reply is dropped (its thread goes unanswered); the good ones are kept.
        A `replies` that is not a list stays an error, so the model is asked again."""
        if not isinstance(v, list):
            return v
        out = []
        for r in v:
            try:
                out.append(DeveloperReply.model_validate(r))
            except ValidationError:
                continue
        return out
