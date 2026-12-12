"""Response models of the portal API; names are mirrored in portal/src/types.ts."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, field_validator

from autominds.metrics import RunMetrics
from autominds.runoptions import RunOptions


class RunSummary(BaseModel):
    id: str
    created_at: str | None = None
    status: str | None = None
    repo_url: str | None = None
    problem_title: str = ""
    percent_complete: float = 0.0
    cost_usd: float = 0.0
    tokens: int = 0
    duration_s: float = 0.0


class RunRow(BaseModel):
    id: str
    created_at: str | None = None
    status: str | None = None
    repo_url: str | None = None
    target_branch: str | None = None
    problem: str | None = None
    current_station: str | None = None
    freeze_at: str | None = None
    checkpoint_at: str | None = None
    human_inputs: int = 0
    external_inputs: int = 0
    push_failing: int = 0
    error: str | None = None


class Station(BaseModel):
    id: int
    name: str
    task_id: int | None = None
    status: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    detail: str | None = None


class Task(BaseModel):
    id: int
    title: str | None = None
    kind: str | None = None
    goal: str | None = None
    status: str | None = None
    attempts: int = 0
    review_rounds: int = 0
    model_key: str | None = None
    branch: str | None = None
    blocked_reason: str | None = None
    merged_sha: str | None = None
    pr_number: int | None = None  # review on GitHub: the task's pull request
    pr_url: str | None = None


class Artifact(BaseModel):
    name: str
    kind: str | None = None
    updated_at: str | None = None


class RunDetail(BaseModel):
    run: RunRow
    metrics: RunMetrics
    stations: list[Station]
    tasks: list[Task]
    artifacts: list[Artifact]
    options: RunOptions
    github_repo: str | None = None


class Event(BaseModel):
    id: int
    ts: str
    type: str
    actor: str | None = None
    summary: str | None = None
    task_id: int | None = None
    payload: dict[str, Any] = {}


class AgentCard(BaseModel):
    agent: str
    status: str | None = None
    task_id: int | None = None
    step: str | None = None
    model_key: str | None = None
    updated_at: str | None = None
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    avg_latency_ms: float = 0.0
    time_spent_s: float = 0.0


class TimelineItem(BaseModel):
    name: str
    agent: str
    task_id: int | None = None
    start: str | None = None
    end: str | None = None
    status: str | None = None


class UsageRow(BaseModel):
    key: str
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0


class LlmCallSummary(BaseModel):
    id: int
    agent: str | None = None
    task_id: int | None = None
    model_key: str | None = None
    provider: str | None = None
    ts_start: str | None = None
    latency_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    tokens_estimated: int | None = None
    cost_usd: float | None = None
    provider_cost_usd: float | None = None
    status: str | None = None
    error: str | None = None
    stream: int | None = None


class LlmCallDetail(LlmCallSummary):
    run_id: str | None = None
    request: Any = None
    response: Any = None


class TranscriptMessage(BaseModel):
    role: str
    content: str = ""


class TranscriptItem(BaseModel):
    """One row of an agent transcript; the fields set depend on `kind`."""
    kind: Literal["llm_call", "command", "agent_step", "event"]
    id: int
    ts: str
    cursor: str
    ts_start: str | None = None
    agent: str | None = None
    task_id: int | None = None
    truncated: bool = False
    # llm_call
    model_key: str | None = None
    prompt_name: str | None = None
    messages: list[TranscriptMessage] | None = None
    message_count: int | None = None
    reply: str | None = None
    tool_calls: list[Any] | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    latency_ms: int | None = None
    status: str | None = None
    error: str | None = None
    # command
    cmd: str | None = None
    cwd: str | None = None
    exit_code: int | None = None
    duration_ms: int | None = None
    output_tail: str | None = None
    # agent_step
    attempt: int | None = None
    step: Literal["text", "tool_use", "step_finish"] | None = None
    text: str | None = None
    tool: str | None = None
    input: Any = None
    tokens_total: int | None = None
    # event
    event_type: str | None = None
    summary: str | None = None


class TranscriptAgent(BaseModel):
    agent: str
    calls: int = 0
    commands: int = 0
    steps: int = 0


class StatusPost(BaseModel):
    id: int
    ts: str | None = None
    url: str | None = None
    payload: Any = None
    http_status: int | None = None
    error: str | None = None


class ReviewReply(BaseModel):
    id: int
    author: str
    round: int
    text: str
    status: str | None = None  # the developer's fixed | wont_fix | not_addressed
    gh_url: str | None = None
    ts: str | None = None


class ReviewThread(BaseModel):
    id: int
    task_id: int
    attempt: int
    opened_round: int
    severity: str
    file: str | None = None
    line: int | None = None
    text: str
    status: str  # open | resolved | wont_fix
    gh_comment_id: int | None = None
    gh_thread_id: str | None = None
    gh_url: str | None = None
    replies: list[ReviewReply] = []


class Question(BaseModel):
    id: int
    asked_by: str | None = None
    question: str
    options: list[str] = []
    default_answer: str | None = None
    status: str
    answer: str | None = None
    asked_at: str | None = None
    deadline: str | None = None
    answered_at: str | None = None


class AnswerBody(BaseModel):
    answer: str


class ChangeRequestBody(BaseModel):
    text: str


class RunCreated(BaseModel):
    run_id: str


class ChangeRequestCreated(BaseModel):
    id: int


class ModelInfo(BaseModel):
    key: str
    provider: str
    model_id: str
    family: str
    open_weight: bool
    allowed: bool
    price_in_per_m: float
    price_out_per_m: float
    context: int
    json_mode: bool
    roles: list[str]


class ModelsResponse(BaseModel):
    models: list[ModelInfo]
    roles: dict[str, list[str]]


class ModelTestResult(BaseModel):
    ok: bool
    latency_ms: int = 0
    tokens: int = 0
    error: str | None = None


class ProbeResult(BaseModel):
    id: int
    model_key: str | None = None
    check_name: str | None = None
    score: float | None = None
    latency_ms: int | None = None
    tokens: int | None = None
    ts: str | None = None
    run_id: str | None = None
    error: str | None = None  # e.g. "unavailable: daily request quota spent (HTTP 429)"
    context: int | None = None  # the model's context window (from the provider when it says)


class ApplySuggestion(BaseModel):
    # "auto": also re-pick the ladders at every run start and after every probe
    selection: Literal["manual", "auto"] | None = None


class BenchResult(BaseModel):
    id: int
    problem: str | None = None
    profile: str | None = None
    run_id: str | None = None
    hidden_passed: int | None = None
    hidden_total: int | None = None
    tokens: int | None = None
    cost_usd: float | None = None
    duration_s: float | None = None
    ts: str | None = None


class ProviderView(BaseModel):
    name: str
    base_url: str
    key_set: bool
    key_hint: str | None = None


class ModelSetView(BaseModel):
    source: Literal["portal", "config"]
    competition_mode: bool
    providers: list[ProviderView]
    models: list[ModelInfo]
    roles: dict[str, list[str]]
    reasons: dict[str, str]
    warnings: list[str]
    role_descriptions: dict[str, str]
    explainer: str


class DiscoverRequest(BaseModel):
    base_url: str
    api_key: str | None = None
    provider: str | None = None


class ProviderIn(BaseModel):
    name: str
    base_url: str
    api_key: str | None = None

    @field_validator("api_key")
    @classmethod
    def _strip_key(cls, v: str | None) -> str | None:
        return (v.strip() or None) if v is not None else None


class ModelIn(BaseModel):
    key: str
    provider: str
    model_id: str
    family: str | None = None
    open_weight: bool = True
    price_in_per_m: float = 0
    price_out_per_m: float = 0
    context: int | None = None  # None: keep the live value, or 32768 for a new key
    json_mode: bool | None = None  # None: keep the live value, or True for a new key


class ModelSetDraft(BaseModel):
    providers: list[ProviderIn]
    models: list[ModelIn]
    roles: dict[str, list[str]] | None = None


class RepoRef(BaseModel):
    name: str
    kind: Literal["target", "start", "branch", "commit"]
    sha: str
    label: str
    task_id: int | None = None
    title: str | None = None
    status: str | None = None


class RepoTreeEntry(BaseModel):
    path: str
    size: int | None = None


class RepoTree(BaseModel):
    ref: str
    sha: str
    entries: list[RepoTreeEntry]
    truncated: bool = False


class RepoFile(BaseModel):
    ref: str
    path: str
    size: int | None = None
    binary: bool = False
    text: str | None = None
    truncated: bool = False


class ChangedFile(BaseModel):
    path: str
    status: str
    additions: int | None = None
    deletions: int | None = None


class RepoCompare(BaseModel):
    base: str
    head: str
    files: list[ChangedFile]
    truncated: bool = False
    path: str | None = None
    diff: str | None = None
    diff_truncated: bool = False


class StageStation(BaseModel):
    name: str
    task_id: int | None = None
    status: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    artifacts: list[str] = []


class StageTask(BaseModel):
    id: int
    title: str | None = None
    status: str | None = None
    branch: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    files: list[ChangedFile] = []
    files_truncated: bool = False


class RunStages(BaseModel):
    stations: list[StageStation]
    tasks: list[StageTask]


# ---- delivery: git status, push and deploy requests, environments

class GitCommit(BaseModel):
    sha: str
    subject: str
    author: str
    date: str


class LastPush(BaseModel):
    ts: str
    branch: str | None = None
    remote: str | None = None
    by: str | None = None  # the delivery's approver, when the push was a delivery


class GitStatus(BaseModel):
    branch: str
    head_sha: str | None = None
    current_branch: str | None = None
    remote: str | None = None
    remote_url: str | None = None  # credentials stripped
    remote_sha: str | None = None
    ahead: int = 0
    behind: int = 0
    dirty: bool = False
    push_failing: bool = False
    push_approved: bool = False  # the run may push its target by itself from now on
    commits: list[GitCommit] = []
    last_push: LastPush | None = None


class Delivery(BaseModel):
    id: int
    run_id: str
    kind: Literal["push", "deploy"]
    environment: str | None = None
    status: str
    requested_at: str | None = None
    requested_by: str | None = None
    decided_at: str | None = None
    decided_by: str | None = None
    detail: dict[str, Any] = {}
    result: dict[str, Any] = {}


class DeliveryCreate(BaseModel):
    kind: Literal["push", "deploy"]
    environment: str | None = None


class DeliveryDecision(BaseModel):
    """An approval must say `confirm: true`: a click in the confirm dialog, never a default."""
    confirm: Literal[True]


class Environment(BaseModel):
    name: str
    kind: Literal["local", "command"]
    description: str = ""
    url: str | None = None
    health_url: str | None = None
    can_stop: bool = False
