// Mirrors autominds/api/schemas.py (and autominds/metrics.py RunMetrics). Keep names identical.

export interface RunMetrics {
  tasks_total: number;
  tasks_done: number;
  tasks_blocked: number;
  current_task_index: number;
  current_task_title: string;
  percent_complete: number;
  station: string;
  phase: string;
  stuck_on: string;
  tests_passing: number;
  tests_failing: number;
  tests_total: number;
  tests_written: number;
  commits: number;
  push_failing: boolean;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  human_inputs: number;
  external_inputs: number;
  elapsed_s: number;
}

export interface RunSummary {
  id: string;
  created_at: string | null;
  status: string | null;
  repo_url: string | null;
  problem_title: string;
  percent_complete: number;
  cost_usd: number;
  tokens: number;
  duration_s: number;
}

export interface RunRow {
  id: string;
  created_at: string | null;
  status: string | null;
  repo_url: string | null;
  target_branch: string | null;
  problem: string | null;
  current_station: string | null;
  freeze_at: string | null;
  checkpoint_at: string | null;
  human_inputs: number;
  external_inputs: number;
  push_failing: number;
  error: string | null;
}

export interface Station {
  id: number;
  name: string;
  task_id: number | null;
  status: string | null;
  started_at: string | null;
  ended_at: string | null;
  detail: string | null;
}

export interface Task {
  id: number;
  title: string | null;
  kind: string | null;
  goal: string | null;
  status: string | null;
  attempts: number;
  review_rounds: number;
  model_key: string | null;
  branch: string | null;
  blocked_reason: string | null;
  merged_sha: string | null;
  pr_number: number | null;
  pr_url: string | null;
}

export interface ReviewReply {
  id: number;
  author: string;
  round: number;
  text: string;
  status: string | null;
  gh_url: string | null;
  ts: string | null;
}

export interface ReviewThread {
  id: number;
  task_id: number;
  attempt: number;
  opened_round: number;
  severity: string;
  file: string | null;
  line: number | null;
  text: string;
  status: string;
  gh_comment_id: number | null;
  gh_thread_id: string | null;
  gh_url: string | null;
  replies: ReviewReply[];
}

export interface Artifact {
  name: string;
  kind: string | null;
  updated_at: string | null;
}

export type StopAfter = "spec" | "plan" | "review" | "merge" | "full";

export interface RunOptions {
  stop_after: StopAfter;
  push: boolean | null;
  deploy: boolean;
  final_qa: boolean;
}

// A pause or abort requested while the run works on toward it; null once it has stopped.
export type StopPending = "pause" | "abort" | null;

export interface RunDetail {
  run: RunRow;
  metrics: RunMetrics;
  stations: Station[];
  tasks: Task[];
  artifacts: Artifact[];
  options: RunOptions;
  stop_pending: StopPending;
}

export interface Event {
  id: number;
  ts: string;
  type: string;
  actor: string | null;
  summary: string | null;
  task_id: number | null;
  payload: Record<string, unknown>;
}

export interface AgentCard {
  agent: string;
  status: string | null;
  task_id: number | null;
  step: string | null;
  model_key: string | null;
  updated_at: string | null;
  calls: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  avg_latency_ms: number;
  time_spent_s: number;
}

export interface TimelineItem {
  name: string;
  agent: string;
  task_id: number | null;
  start: string | null;
  end: string | null;
  status: string | null;
}

export interface UsageRow {
  key: string;
  calls: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
}

export interface LlmCallSummary {
  id: number;
  agent: string | null;
  task_id: number | null;
  model_key: string | null;
  provider: string | null;
  ts_start: string | null;
  latency_ms: number | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  tokens_estimated: number | null;
  cost_usd: number | null;
  provider_cost_usd: number | null;
  status: string | null;
  error: string | null;
  stream: number | null;
}

export interface LlmCallDetail extends LlmCallSummary {
  run_id: string | null;
  request: unknown;
  response: unknown;
}

export interface StatusPost {
  id: number;
  ts: string | null;
  url: string | null;
  payload: unknown;
  http_status: number | null;
  error: string | null;
}

export interface Question {
  id: number;
  asked_by: string | null;
  question: string;
  options: string[];
  default_answer: string | null;
  status: string;
  answer: string | null;
  asked_at: string | null;
  deadline: string | null;
  answered_at: string | null;
}

export interface AnswerBody {
  answer: string;
}

export interface ChangeRequestBody {
  text: string;
}

export interface RunCreated {
  run_id: string;
}

export interface ChangeRequestCreated {
  id: number;
}

export interface ModelInfo {
  key: string;
  provider: string;
  model_id: string;
  family: string;
  open_weight: boolean;
  allowed: boolean;
  price_in_per_m: number;
  price_out_per_m: number;
  context: number;
  json_mode: boolean;
  roles: string[];
}

export interface ModelsResponse {
  models: ModelInfo[];
  roles: Record<string, string[]>;
}

export interface ModelTestResult {
  ok: boolean;
  latency_ms: number;
  tokens: number;
  error: string | null;
}

export interface ProbeResult {
  id: number;
  model_key: string | null;
  check_name: string | null;
  score: number | null;
  latency_ms: number | null;
  tokens: number | null;
  ts: string | null;
  run_id?: string | null;
}

export interface ProbeSuggested {
  run_id: string;
  roles: Record<string, string[]>;
}

export interface BenchResult {
  id: number;
  problem: string | null;
  profile: string | null;
  run_id: string | null;
  hidden_passed: number | null;
  hidden_total: number | null;
  tokens: number | null;
  cost_usd: number | null;
  duration_s: number | null;
  ts: string | null;
}

export type ControlAction = "pause" | "resume" | "abort";
export type UsageGroup = "agent" | "model" | "task";

export interface EventQuery {
  after?: number;
  type?: string;
  agent?: string;
  task?: number;
  limit?: number;
}

export interface LlmCallQuery {
  agent?: string;
  model?: string;
  task?: number;
}

export interface ProviderView {
  name: string;
  base_url: string;
  key_set: boolean;
  key_hint: string | null;
}

export interface ModelSetView {
  source: "portal" | "config";
  competition_mode: boolean;
  providers: ProviderView[];
  models: ModelInfo[];
  roles: Record<string, string[]>;
  reasons: Record<string, string>;
  warnings: string[];
  role_descriptions: Record<string, string>;
  explainer: string;
}

export interface DiscoverRequest {
  base_url: string;
  api_key?: string;
  provider?: string;
}

export interface ProviderIn {
  name: string;
  base_url: string;
  api_key?: string;
}

export interface ModelIn {
  key: string;
  provider: string;
  model_id: string;
  family?: string;
  open_weight: boolean;
  price_in_per_m?: number;
  price_out_per_m?: number;
  context?: number;
  json_mode?: boolean;
}

export interface ModelSetDraft {
  providers: ProviderIn[];
  models: ModelIn[];
  roles?: Record<string, string[]>;
}

export interface AutoLadders {
  roles: Record<string, string[]>;
  reasons: Record<string, string>;
  warnings: string[];
}

export interface TranscriptMessage {
  role: string;
  content: string;
}

export interface TranscriptItem {
  kind: "llm_call" | "command" | "agent_step" | "event";
  id: number;
  ts: string;
  cursor: string;
  ts_start?: string | null;
  agent?: string | null;
  task_id?: number | null;
  truncated?: boolean;
  model_key?: string | null;
  prompt_name?: string | null;
  messages?: TranscriptMessage[] | null;
  message_count?: number | null;
  reply?: string | null;
  tool_calls?: unknown[] | null;
  tokens_in?: number | null;
  tokens_out?: number | null;
  latency_ms?: number | null;
  status?: string | null;
  error?: string | null;
  cmd?: string | null;
  cwd?: string | null;
  exit_code?: number | null;
  duration_ms?: number | null;
  output_tail?: string | null;
  attempt?: number | null;
  step?: "text" | "tool_use" | "step_finish" | null;
  text?: string | null;
  tool?: string | null;
  input?: unknown;
  tokens_total?: number | null;
  event_type?: string | null;
  summary?: string | null;
}

export interface TranscriptAgent {
  agent: string;
  calls: number;
  commands: number;
  steps: number;
}

export interface TranscriptQuery {
  agent?: string;
  task?: number;
  after?: string;
  limit?: number;
  bodies?: boolean;
}

export interface RepoRef {
  name: string;
  kind: "target" | "start" | "branch" | "commit";
  sha: string;
  label: string;
  task_id?: number | null;
  title?: string | null;
  status?: string | null;
}

export interface RepoTreeEntry {
  path: string;
  size?: number | null;
}

export interface RepoTree {
  ref: string;
  sha: string;
  entries: RepoTreeEntry[];
  truncated: boolean;
}

export interface RepoFile {
  ref: string;
  path: string;
  size?: number | null;
  binary: boolean;
  text?: string | null;
  truncated: boolean;
}

export interface ChangedFile {
  path: string;
  status: string;
  additions?: number | null;
  deletions?: number | null;
}

export interface RepoCompare {
  base: string;
  head: string;
  files: ChangedFile[];
  truncated: boolean;
  path?: string | null;
  diff?: string | null;
  diff_truncated?: boolean;
}

export interface StageStation {
  name: string;
  task_id?: number | null;
  status?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
  artifacts: string[];
}

export interface StageTask {
  id: number;
  title?: string | null;
  status?: string | null;
  branch?: string | null;
  base_sha?: string | null;
  head_sha?: string | null;
  files: ChangedFile[];
  files_truncated: boolean;
}

export interface RunStages {
  stations: StageStation[];
  tasks: StageTask[];
}

export interface AuthMe {
  enabled: boolean;
  user: { email: string; name: string | null; picture: string | null } | null;
}

export interface GithubStatus {
  connected: boolean;
  login: string | null;
  avatar_url: string | null;
  source: string | null;
  client_id_set: boolean;
}

export interface DeviceStart {
  user_code: string;
  verification_uri: string;
  expires_in: number;
  interval: number;
}

export type DevicePollStatus = "pending" | "slow_down" | "expired" | "denied" | "connected";
export interface DevicePoll {
  status: DevicePollStatus;
  interval?: number;
  login?: string;
  avatar_url?: string | null;
}

export interface GithubRepo {
  full_name: string;
  default_branch: string | null;
  private: boolean;
  can_push: boolean;
}

export interface ForkResult {
  full_name: string;
  default_branch: string | null;
  ready: boolean;
}

/** Heartbeat: the reporter to the organizers' Factory Floor screen. */
export type HeartbeatKind = "pipeline" | "heartbeat" | "done" | "ping";

export interface HeartbeatState {
  run_id: string;
  stage: string | null;
  status: string | null;
  human_interventions: number | null;
  pipeline_at: string | null;
  done_at: string | null;
  updated_at: string | null;
}

export interface HeartbeatView {
  enabled: boolean;
  server: string;
  endpoint: string;
  token: string;
  run_id: string | null;
  interval_s: number;
  following: string | null;
  reporter_running: boolean;
  stages: string[];
  state: HeartbeatState | null;
}

export interface HeartbeatSettings {
  enabled?: boolean;
  server?: string;
  token?: string;
  run_id?: string;
  interval_s?: number;
}

export interface HeartbeatPreview {
  run_id: string;
  run_status: string | null;
  stage: string | null;
  status: string;
  pipeline: Record<string, unknown>;
  heartbeat: Record<string, unknown>;
  done: Record<string, unknown>;
}

export interface HeartbeatPost {
  id?: number;
  ts: string;
  run_id: string | null;
  type: string | null;
  trigger: string;
  url: string;
  payload: unknown;
  http_status: number | null;
  response: unknown;
  error: string | null;
  duration_ms: number | null;
}
