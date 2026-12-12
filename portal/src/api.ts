import type {
  AgentCard, BenchResult, ControlAction, Event, EventQuery, LlmCallDetail, LlmCallQuery,
  LlmCallSummary, ReviewThread, ModelsResponse, ModelSetView, DiscoverRequest, ModelSetDraft, AutoLadders, ModelTestResult, ProbeResult, ProbeSuggested, Question, RunCreated, RunDetail, Delivery, Environment, GitStatus,
  AuthMe, RunSummary, RunStages, RepoCompare, RepoFile, RepoRef, RepoTree, StatusPost, TranscriptAgent, TranscriptItem, TranscriptQuery, TimelineItem, UsageGroup, UsageRow, ChangeRequestCreated,
  GithubStatus, DeviceStart, DevicePoll, GithubRepo, ForkResult,
} from "./types";

export class ApiError extends Error {
  constructor(public status: number, public detail: string) {
    super(`${status}: ${detail}`);
    this.name = "ApiError";
  }
}

/** FastAPI validation errors: one "loc: msg" line each; anything else falls back to JSON. */
function validationLines(items: unknown[]): string {
  return items.map((it) => {
    if (it && typeof it === "object" && "msg" in it) {
      const { loc, msg } = it as { loc?: unknown[]; msg: unknown };
      const where = (loc ?? []).filter((x) => x !== "body").join(".");
      return where ? `${where}: ${String(msg)}` : String(msg);
    }
    return JSON.stringify(it);
  }).join("\n");
}

let redirecting = false;
/** Test-only: allow the sign-in redirect to fire again. */
export function __resetLoginRedirect() { redirecting = false; }

async function failure(res: Response): Promise<ApiError> {
  let detail = res.statusText;
  let login: unknown;
  try {
    const body = await res.text();
    try {
      const parsed = JSON.parse(body);
      const d = parsed?.detail;
      login = parsed?.login;
      detail = typeof d === "string" ? d : Array.isArray(d) ? validationLines(d) : d !== undefined ? JSON.stringify(d) : body || detail;
    } catch {
      detail = body || detail;
    }
  } catch {
    /* keep statusText */
  }
  if (res.status === 401 && typeof login === "string" && login && !redirecting) {
    redirecting = true;
    window.location.assign(`${login}?next=${encodeURIComponent(window.location.pathname + window.location.search)}`);
  }
  return new ApiError(res.status, detail);
}

async function send(path: string, init?: RequestInit): Promise<Response> {
  const res = await fetch(path, init);
  if (!res.ok) throw await failure(res);
  return res;
}

export async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await send(path, init);
  if (res.status === 204) return undefined as T;
  const type = res.headers.get("content-type") ?? "";
  return (type.includes("json") ? res.json() : res.text()) as Promise<T>;
}

function qs(params: object): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null) sp.set(k, String(v));
  const s = sp.toString();
  return s ? `?${s}` : "";
}

const enc = encodeURIComponent;
const json = (method: string, body: unknown): RequestInit => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

export const getMe = () => http<AuthMe>("/api/auth/me");
export const logout = () => http<void>("/auth/logout", { method: "POST" });
export const getRuns = () => http<RunSummary[]>("/api/runs");
export const getRun = (id: string) => http<RunDetail>(`/api/runs/${enc(id)}`);
// Multipart: the browser sets Content-Type with the boundary, so it is deliberately not set here.
export const createRun = (form: FormData) => http<RunCreated>("/api/runs", { method: "POST", body: form });
export const getEvents = (id: string, q: EventQuery = {}) =>
  http<Event[]>(`/api/runs/${enc(id)}/events${qs(q)}`);
export const getAgents = (id: string) => http<AgentCard[]>(`/api/runs/${enc(id)}/agents`);
export const getTimeline = (id: string) => http<TimelineItem[]>(`/api/runs/${enc(id)}/timeline`);
export const getUsage = (id: string, group: UsageGroup = "agent") =>
  http<UsageRow[]>(`/api/runs/${enc(id)}/usage${qs({ group })}`);
export const getLlmCalls = (id: string, q: LlmCallQuery = {}) =>
  http<LlmCallSummary[]>(`/api/runs/${enc(id)}/llm-calls${qs(q)}`);
export const getTranscriptAgents = (id: string) =>
  http<TranscriptAgent[]>(`/api/runs/${enc(id)}/transcript/agents`);
export const getTranscript = (id: string, q: TranscriptQuery = {}) =>
  http<TranscriptItem[]>(`/api/runs/${enc(id)}/transcript${qs(q)}`);
export const getTranscriptCall = (id: string, callId: number) =>
  http<TranscriptItem>(`/api/runs/${enc(id)}/transcript/llm-calls/${callId}`);
export const getLlmCall = (callId: number) => http<LlmCallDetail>(`/api/llm-calls/${callId}`);
export const getArtifact = (id: string, name: string) =>
  http<string>(`/api/runs/${enc(id)}/artifacts/${enc(name)}`);
export const getRepoRefs = (id: string) => http<RepoRef[]>(`/api/runs/${enc(id)}/repo/refs`);
export const getRepoTree = (id: string, ref: string) =>
  http<RepoTree>(`/api/runs/${enc(id)}/repo/tree${qs({ ref })}`);
export const getRepoFile = (id: string, ref: string, path: string) =>
  http<RepoFile>(`/api/runs/${enc(id)}/repo/file${qs({ ref, path })}`);
export const getRepoCompare = (id: string, base: string, head: string, path?: string) =>
  http<RepoCompare>(`/api/runs/${enc(id)}/repo/compare${qs({ base, head, path })}`);
export const getStages = (id: string) => http<RunStages>(`/api/runs/${enc(id)}/stages`);
export const getReviewThreads = (id: string, task?: number) =>
  http<ReviewThread[]>(`/api/runs/${enc(id)}/review-threads${qs({ task })}`);
export const getStatusPosts = (id: string) => http<StatusPost[]>(`/api/runs/${enc(id)}/status-posts`);
export const getQuestions = (id: string) => http<Question[]>(`/api/runs/${enc(id)}/questions`);
export const answerQuestion = (qid: number, answer: string) =>
  http<void>(`/api/questions/${qid}/answer`, json("POST", { answer }));
export const postChangeRequest = (id: string, text: string) =>
  http<ChangeRequestCreated>(`/api/runs/${enc(id)}/change-requests`, json("POST", { text }));
export const control = (id: string, action: ControlAction) =>
  http<void>(`/api/runs/${enc(id)}/${action}`, { method: "POST" });
export const getEnvironments = () => http<Environment[]>("/api/environments");
export const getGitStatus = (id: string) => http<GitStatus>(`/api/runs/${enc(id)}/git`);
export const getDeliveries = (id: string) => http<Delivery[]>(`/api/runs/${enc(id)}/deliveries`);
export const requestDelivery = (id: string, kind: "push" | "deploy", environment?: string) =>
  http<Delivery>(`/api/runs/${enc(id)}/deliveries`, json("POST", { kind, environment: environment ?? null }));
/** The explicit approval: only ever called from a confirm dialog's button. */
export const approveDelivery = (id: string, did: number) =>
  http<Delivery>(`/api/runs/${enc(id)}/deliveries/${did}/approve`, json("POST", { confirm: true }));
export const rejectDelivery = (id: string, did: number) =>
  http<Delivery>(`/api/runs/${enc(id)}/deliveries/${did}/reject`, { method: "POST" });
export const stopDelivery = (id: string, did: number) =>
  http<Delivery>(`/api/runs/${enc(id)}/deliveries/${did}/stop`, { method: "POST" });
export const getModels = () => http<ModelsResponse>("/api/models");
export const testModel = (key: string) =>
  http<ModelTestResult>(`/api/models/${enc(key)}/test`, { method: "POST" });
export const getProbe = () => http<ProbeResult[]>("/api/probe/latest");
export const getProbeSuggested = () => http<ProbeSuggested>("/api/probe/suggested");
export const runProbe = () => http<void>("/api/probe", { method: "POST" });
export const getBench = () => http<BenchResult[]>("/api/bench");
export const getModelSet = () => http<ModelSetView>("/api/model-set");
export const discoverModels = (req: DiscoverRequest) =>
  http<{ models: string[] }>("/api/model-set/discover", json("POST", req));
export const autoAssign = (draft: ModelSetDraft) =>
  http<AutoLadders>("/api/model-set/auto-assign", json("POST", draft));
export const saveModelSet = (draft: ModelSetDraft) => http<ModelSetView>("/api/model-set", json("PUT", draft));
export const revertModelSet = () => http<ModelSetView>("/api/model-set", { method: "DELETE" });

export const getGithubStatus = () => http<GithubStatus>("/api/github/status");
export const githubDeviceStart = () => http<DeviceStart>("/api/github/device/start", { method: "POST" });
export const githubDevicePoll = () => http<DevicePoll>("/api/github/device/poll", { method: "POST" });
export const githubConnectToken = (token: string) =>
  http<GithubStatus>("/api/github/token", json("POST", { token }));
export const githubDisconnect = () => http<void>("/api/github/connection", { method: "DELETE" });
export const getGithubRepos = () => http<GithubRepo[]>("/api/github/repos");
export const lookupGithubRepo = (fullName: string) => http<GithubRepo>(`/api/github/repos/${fullName}`);
export const getGithubBranches = (fullName: string) => http<string[]>(`/api/github/repos/${fullName}/branches`);
export const forkGithubRepo = (fullName: string) =>
  http<ForkResult>(`/api/github/repos/${fullName}/fork`, { method: "POST" });
