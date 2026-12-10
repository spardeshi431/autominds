import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { vi } from "vitest";
import type { Event, RunDetail, TranscriptAgent, TranscriptItem } from "../types";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  getRun: vi.fn(), getTranscript: vi.fn(), getTranscriptAgents: vi.fn(),
}));
vi.mock("../useRunStream", () => ({ useRunStream: vi.fn() }));

import * as api from "../api";
import { useRunStream } from "../useRunStream";
import Transcripts from "./Transcripts";

const agents: TranscriptAgent[] = [
  { agent: "developer", calls: 4, commands: 2, steps: 40 },
  { agent: "scout", calls: 12, commands: 3, steps: 0 },
];
const TS = "2026-12-12T09:01:02+00:00";
const base = (id: number, over: Partial<TranscriptItem>): TranscriptItem =>
  ({ kind: "event", id, ts: TS, cursor: `c${id}`, ...over }) as TranscriptItem;
const longText = "x".repeat(700);
const scoutItems: TranscriptItem[] = [
  base(1, {
    kind: "llm_call", agent: "scout", model_key: "qwen3", prompt_name: "scout_summary", tokens_in: 120, tokens_out: 30,
    latency_ms: 900, status: "ok",
    messages: [{ role: "system", content: "You are a scout." }, { role: "user", content: "Summarise the repo" }, { role: "user", content: longText }],
    reply: "The repo is small.",
    tool_calls: [{ function: { name: "read_file", arguments: { path: "a.py" } } }],
  }),
  base(2, { kind: "command", agent: "scout", cmd: "pytest -q", cwd: "/work", exit_code: 1, duration_ms: 1500, output_tail: "FAILED test_x", truncated: true }),
  base(3, { kind: "event", agent: "scout", event_type: "gate.result", summary: "gate failed" }),
  base(4, { kind: "llm_call", agent: "scout", model_key: "qwen3", prompt_name: null, messages: [], reply: "", status: "error", error: "boom" }),
];
const devItems: TranscriptItem[] = [
  base(10, { kind: "agent_step", agent: "developer", task_id: 1, attempt: 2, step: "text", text: "Planning the edit" }),
  base(11, { kind: "agent_step", agent: "developer", task_id: 1, attempt: 2, step: "tool_use", tool: "write", input: { file: "b.py" } }),
  base(12, { kind: "agent_step", agent: "developer", task_id: 1, attempt: 2, step: "step_finish", tokens_total: 345 }),
  base(13, { kind: "agent_step", agent: "developer", task_id: 1, attempt: 3, step: "text", text: "Retry" }),
];
const run = { tasks: [{ id: 1, title: "Add health" }, { id: 2, title: "Docs" }] } as unknown as RunDetail;
const ev = (id: number, type: string): Event => ({ id, ts: TS, type, actor: null, summary: null, task_id: null, payload: {} });

function renderPage(path = "/runs/r1/transcripts") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = () => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes><Route path="/runs/:id/transcripts" element={<Transcripts />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(tree());
  return { ...view, rerenderTree: () => view.rerender(tree()) };
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(useRunStream).mockReturnValue({ events: [], metrics: null, connected: true });
  vi.mocked(api.getRun).mockResolvedValue(run);
  vi.mocked(api.getTranscriptAgents).mockResolvedValue(agents);
  vi.mocked(api.getTranscript).mockImplementation(async (_id, q = {}) => (q.agent === "developer" ? devItems : scoutItems));
});

test("agent list shows counts, first agent selected, its items load", async () => {
  renderPage();
  const dev = await screen.findByRole("button", { name: /developer/ });
  expect(dev).toHaveTextContent("4 calls · 2 commands · 40 steps");
  const scout = screen.getByRole("button", { name: /scout/ });
  expect(scout).toHaveTextContent("12 calls · 3 commands");
  expect(scout).not.toHaveTextContent("steps");
  expect(dev).toHaveAttribute("aria-pressed", "true");
  await waitFor(() => expect(api.getTranscript).toHaveBeenCalledWith("r1", expect.objectContaining({ agent: "developer", limit: 500 })));
});

test("clicking an agent fetches with agent= and renders items in order", async () => {
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: /scout/ }));
  expect(await screen.findByText("pytest -q", { exact: false })).toBeInTheDocument();
  expect(api.getTranscript).toHaveBeenCalledWith("r1", expect.objectContaining({ agent: "scout" }));
  expect(screen.getByRole("button", { name: /scout/ })).toHaveAttribute("aria-pressed", "true");
  const text = document.body.textContent ?? "";
  expect(text.indexOf("LLM call")).toBeLessThan(text.indexOf("pytest -q"));
  expect(text.indexOf("pytest -q")).toBeLessThan(text.indexOf("gate failed"));
});

test("llm call shows template, roles, collapsed system message, reply, tool call and error", async () => {
  renderPage("/runs/r1/transcripts?agent=scout");
  expect(await screen.findByText("prompt template: scout_summary")).toBeInTheDocument();
  expect(screen.getByText("prompt template: (none)")).toBeInTheDocument();
  const sys = screen.getByText(/System/).closest("details")!;
  expect(sys).not.toHaveAttribute("open");
  const user = screen.getAllByText(/Summarise the repo/)[0].closest("details")!;
  expect(user).toHaveAttribute("open");
  expect(screen.getAllByText(/^User/).length).toBe(2);
  const long = screen.getAllByText(/^User/)[1].closest("details")!;
  expect(long).not.toHaveAttribute("open");
  expect(screen.getByText("Reply")).toBeInTheDocument();
  expect(screen.getByText("The repo is small.")).toBeInTheDocument();
  expect(screen.getByText("read_file")).toBeInTheDocument();
  expect(screen.getByText(/"path": "a.py"/)).toBeInTheDocument();
  expect(screen.getByText("Error:").parentElement).toHaveTextContent("Error: boom");
});

test("command shows exit badge, truncated badge and collapsed output", async () => {
  renderPage("/runs/r1/transcripts?agent=scout");
  expect(await screen.findByText("$ pytest -q")).toBeInTheDocument();
  expect(screen.getByText("exit 1")).toBeInTheDocument();
  expect(screen.getByText("truncated")).toBeInTheDocument();
  const out = screen.getByText("Output").closest("details")!;
  expect(out).not.toHaveAttribute("open");
  expect(screen.getByText("gate.result")).toBeInTheDocument();
});

test("agent steps are grouped by task and attempt", async () => {
  renderPage();
  const g = (await screen.findByText("Task #1 · attempt 2")).closest("section")!;
  expect(within(g).getByText("Planning the edit")).toBeInTheDocument();
  expect(within(g).getByText("write")).toBeInTheDocument();
  expect(within(g).getByText("step finished · 345 tokens")).toBeInTheDocument();
  expect(within(g).queryByText("Retry")).toBeNull();
  expect(screen.getByText("Task #1 · attempt 3")).toBeInTheDocument();
});

test("task filter adds task= and keeps it in the URL", async () => {
  renderPage();
  await userEvent.selectOptions(await screen.findByLabelText("Task"), "2");
  await waitFor(() => expect(api.getTranscript).toHaveBeenCalledWith("r1", expect.objectContaining({ task: 2 })));
  expect(screen.getByRole("option", { name: "#1 Add health" })).toBeInTheDocument();
  expect(screen.getByRole("option", { name: "All tasks" })).toBeInTheDocument();
});

test("Load more requests after=<cursor> when a full page came back", async () => {
  const full = Array.from({ length: 500 }, (_, i) => base(i + 1, { kind: "event", agent: "scout", event_type: "e", summary: `s${i}` }));
  vi.mocked(api.getTranscript).mockImplementation(async (_id, q = {}) => (q.after ? [base(900, { summary: "page two", event_type: "e" })] : full));
  renderPage("/runs/r1/transcripts?agent=scout");
  await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
  await waitFor(() => expect(api.getTranscript).toHaveBeenCalledWith("r1", expect.objectContaining({ after: "c500" })));
  expect(await screen.findByText("page two")).toBeInTheDocument();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Load more" })).toBeNull());
});

test("states: loading, empty items, error", async () => {
  let release: (v: TranscriptItem[]) => void = () => {};
  vi.mocked(api.getTranscript).mockReturnValue(new Promise((r) => { release = r; }));
  const first = renderPage("/runs/r1/transcripts?agent=scout");
  expect(await screen.findByText("Loading transcript…")).toBeInTheDocument();
  await act(async () => { release([]); });
  expect(await screen.findByText("No transcript yet for this agent.")).toBeInTheDocument();
  first.unmount();
  vi.mocked(api.getTranscript).mockRejectedValue(new Error("nope"));
  renderPage("/runs/r1/transcripts?agent=scout");
  expect(await screen.findByRole("alert")).toHaveTextContent("nope");
});

test("empty agent list", async () => {
  vi.mocked(api.getTranscriptAgents).mockResolvedValue([]);
  renderPage();
  expect(await screen.findByText("No agent activity yet.")).toBeInTheDocument();
});

test("a matching stream event refetches after the debounce; a non-matching one does not", async () => {
  const view = renderPage("/runs/r1/transcripts?agent=scout");
  await screen.findByText("$ pytest -q");
  const calls = () => vi.mocked(api.getTranscript).mock.calls.length;
  const before = calls();
  vi.mocked(useRunStream).mockReturnValue({ events: [ev(1, "log")], metrics: null, connected: true });
  view.rerenderTree();
  await new Promise((r) => setTimeout(r, 1000));
  expect(calls()).toBe(before);
  vi.mocked(useRunStream).mockReturnValue({ events: [ev(1, "log"), ev(2, "tool.command")], metrics: null, connected: true });
  view.rerenderTree();
  await waitFor(() => expect(calls()).toBeGreaterThan(before), { timeout: 3000 });
});
