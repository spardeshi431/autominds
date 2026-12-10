import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { vi } from "vitest";
import type { Event, RunDetail, TranscriptAgent, TranscriptItem } from "../types";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  getRun: vi.fn(), getTranscript: vi.fn(), getTranscriptAgents: vi.fn(), getTranscriptCall: vi.fn(),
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
    messages: null, message_count: 3,
    reply: "The repo is small.",
    tool_calls: [{ function: { name: "read_file", arguments: { path: "a.py" } } }],
  }),
  base(2, { kind: "command", agent: "scout", cmd: "pytest -q", cwd: "/work", exit_code: 1, duration_ms: 1500, output_tail: "FAILED test_x", truncated: true }),
  base(3, { kind: "event", agent: "scout", event_type: "gate.result", summary: "gate failed" }),
  base(4, { kind: "llm_call", agent: "scout", model_key: "qwen3", prompt_name: null, messages: null, message_count: 0, reply: "", status: "error", error: "boom" }),
];
const fullCall: TranscriptItem = {
  ...scoutItems[0],
  messages: [{ role: "system", content: "You are a scout." }, { role: "user", content: "Summarise the repo" }, { role: "user", content: longText }],
};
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
  vi.mocked(api.getTranscriptCall).mockResolvedValue(fullCall);
});

test("agent list shows counts, first agent selected, its items load", async () => {
  renderPage();
  const dev = await screen.findByRole("button", { name: /developer/ });
  expect(dev).toHaveTextContent("4 calls · 2 commands · 40 steps");
  const scout = screen.getByRole("button", { name: /scout/ });
  expect(scout).toHaveTextContent("12 calls · 3 commands");
  expect(scout).not.toHaveTextContent("steps");
  expect(dev).toHaveAttribute("aria-pressed", "true");
  await waitFor(() => expect(api.getTranscript).toHaveBeenCalledWith("r1", expect.objectContaining({ agent: "developer", limit: 200, bodies: false })));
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

test("llm call shows template, header, reply, tool call and error without fetching the prompt", async () => {
  renderPage("/runs/r1/transcripts?agent=scout");
  expect(await screen.findByText("prompt template: scout_summary")).toBeInTheDocument();
  expect(screen.getByText("prompt template: (none)")).toBeInTheDocument();
  expect(screen.getByText("Prompt (3 messages)").closest("details")).not.toHaveAttribute("open");
  expect(screen.getByText("Prompt (0 messages)")).toBeInTheDocument();
  expect(screen.getByText("Reply")).toBeInTheDocument();
  expect(screen.getByText("The repo is small.")).toBeInTheDocument();
  expect(screen.getByText("read_file")).toBeInTheDocument();
  expect(screen.getByText(/"path": "a.py"/)).toBeInTheDocument();
  expect(screen.getByText("Error:").parentElement).toHaveTextContent("Error: boom");
  expect(api.getTranscriptCall).not.toHaveBeenCalled();
});

test("a call with one message says 'Prompt (1 message)'", async () => {
  vi.mocked(api.getTranscript).mockResolvedValue([{ ...scoutItems[0], message_count: 1 }]);
  renderPage("/runs/r1/transcripts?agent=scout");
  expect(await screen.findByText("Prompt (1 message)")).toBeInTheDocument();
});

test("opening the prompt fetches the one call and shows role-labelled messages", async () => {
  renderPage("/runs/r1/transcripts?agent=scout");
  await userEvent.click(await screen.findByText("Prompt (3 messages)"));
  await waitFor(() => expect(api.getTranscriptCall).toHaveBeenCalledWith("r1", 1));
  expect(api.getTranscriptCall).toHaveBeenCalledTimes(1);
  const sys = (await screen.findByText(/System/)).closest("details")!;
  expect(sys).not.toHaveAttribute("open");
  const user = screen.getAllByText(/Summarise the repo/)[0].closest("details")!;
  expect(user).toHaveAttribute("open");
  expect(screen.getAllByText(/^User/).length).toBe(2);
  expect(screen.getAllByText(/^User/)[1].closest("details")).not.toHaveAttribute("open");
  expect(screen.getByText("prompt template: scout_summary")).toBeInTheDocument();
});

test("the opened call shows the full reply and tool calls when the light ones were cut", async () => {
  const cut = { ...scoutItems[0], truncated: true, reply: "short…" };
  vi.mocked(api.getTranscript).mockResolvedValue([cut]);
  vi.mocked(api.getTranscriptCall).mockResolvedValue({ ...fullCall, reply: "the whole reply", messages: [{ role: "user", content: "hi" }] });
  renderPage("/runs/r1/transcripts?agent=scout");
  expect(await screen.findByText("short…")).toBeInTheDocument();
  await userEvent.click(screen.getByText("Prompt (3 messages)"));
  expect(await screen.findByText("the whole reply")).toBeInTheDocument();
  expect(screen.queryByText("short…")).toBeNull();
});

test("the prompt shows Loading prompt… while the call loads", async () => {
  let release: (v: TranscriptItem) => void = () => {};
  vi.mocked(api.getTranscriptCall).mockReturnValue(new Promise((r) => { release = r; }));
  renderPage("/runs/r1/transcripts?agent=scout");
  await userEvent.click(await screen.findByText("Prompt (3 messages)"));
  expect(await screen.findByText("Loading prompt…")).toBeInTheDocument();
  await act(async () => { release(fullCall); });
  await waitFor(() => expect(screen.queryByText("Loading prompt…")).toBeNull());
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
  const full = Array.from({ length: 200 }, (_, i) => base(i + 1, { kind: "event", agent: "scout", event_type: "e", summary: `s${i}` }));
  vi.mocked(api.getTranscript).mockImplementation(async (_id, q = {}) => (q.after ? [base(900, { summary: "page two", event_type: "e" })] : full));
  renderPage("/runs/r1/transcripts?agent=scout");
  await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
  await waitFor(() => expect(api.getTranscript).toHaveBeenCalledWith("r1", expect.objectContaining({ after: "c200" })));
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

const evItem = (id: number, summary = `item ${id}`) => base(id, { kind: "event", agent: "scout", event_type: "decision", summary });
const thirty = Array.from({ length: 30 }, (_, i) => evItem(i + 1));
const fire = (view: ReturnType<typeof renderPage>, events: Event[]) => {
  vi.mocked(useRunStream).mockReturnValue({ events, metrics: null, connected: true });
  view.rerenderTree();
};

test("a matching stream event re-reads only the last 20 items and appends new ones", async () => {
  // after = the item 21st from the end (c10), so the page holds items 11..30 again plus the new one
  vi.mocked(api.getTranscript).mockImplementation(async (_id, q = {}) =>
    (q.after === "c10" ? [...thirty.slice(10), evItem(31, "new item")] : thirty));
  const view = renderPage("/runs/r1/transcripts?agent=scout");
  await screen.findByText("item 30", { exact: false });
  const calls = () => vi.mocked(api.getTranscript).mock.calls;
  fire(view, [ev(1, "log")]);
  await new Promise((r) => setTimeout(r, 1000));
  expect(calls().length).toBe(1);
  fire(view, [ev(1, "log"), ev(2, "tool.command")]);
  expect(await screen.findByText("new item", { exact: false }, { timeout: 3000 })).toBeInTheDocument();
  expect(calls().length).toBe(2);
  expect(calls()[1][1]).toEqual(expect.objectContaining({ after: "c10", limit: 200, bodies: false }));
  for (const n of [1, 11, 30]) expect(screen.getAllByText(new RegExp(`item ${n}$`))).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
});

test("an item recorded late with an earlier time lands in order, with no duplicates", async () => {
  const late = evItem(99, "late item");
  vi.mocked(api.getTranscript).mockImplementation(async (_id, q = {}) =>
    (q.after === "c10" ? [...thirty.slice(10, 25), late, ...thirty.slice(25)] : thirty));
  const view = renderPage("/runs/r1/transcripts?agent=scout");
  await screen.findByText("item 30", { exact: false });
  fire(view, [ev(1, "llm.call")]);
  const lateEl = await screen.findByText("late item", { exact: false }, { timeout: 3000 });
  const after = screen.getByText("item 26", { exact: false });
  const before = screen.getByText("item 25", { exact: false });
  expect(before.compareDocumentPosition(lateEl) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(lateEl.compareDocumentPosition(after) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(screen.getAllByText("item 26", { exact: false })).toHaveLength(1);
});

test("with nothing loaded yet (an empty task filter), a live event fetches from the start", async () => {
  let ready = false;
  vi.mocked(api.getTranscript).mockImplementation(async () => (ready ? [evItem(1, "first item")] : []));
  const view = renderPage("/runs/r1/transcripts?agent=scout&task=2");
  expect(await screen.findByText("No transcript yet for this agent.")).toBeInTheDocument();
  ready = true;
  fire(view, [ev(1, "llm.call")]);
  expect(await screen.findByText("first item", { exact: false }, { timeout: 3000 })).toBeInTheDocument();
  const calls = vi.mocked(api.getTranscript).mock.calls;
  expect(calls[calls.length - 1][1]).toEqual(expect.objectContaining({ after: undefined, task: 2 }));
});
