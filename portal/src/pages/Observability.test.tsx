import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { vi } from "vitest";
import type { AgentCard, Event, LlmCallDetail, LlmCallSummary, UsageRow } from "../types";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  getAgents: vi.fn(), getTimeline: vi.fn(), getUsage: vi.fn(), getLlmCalls: vi.fn(),
  getLlmCall: vi.fn(), getEvents: vi.fn(), getStatusPosts: vi.fn(),
}));
vi.mock("../useRunStream", () => ({ useRunStream: vi.fn() }));

import * as api from "../api";
import { useRunStream } from "../useRunStream";
import Observability from "./Observability";

const card = (agent: string, over: Partial<AgentCard> = {}): AgentCard => ({
  agent, status: "idle", task_id: null, step: null, model_key: "qwen3-coder", updated_at: null,
  calls: 3, tokens_in: 12000, tokens_out: 2500, cost_usd: 0.12, avg_latency_ms: 900, time_spent_s: 75, ...over,
});
const agents = [card("developer", { status: "working", task_id: 2, step: "editing" }), card("scout", { model_key: "deepseek-v3.2" }), card("zeta")];
const ev = (id: number, type: string, summary: string): Event => ({ id, ts: "2026-12-12T09:00:00+00:00", type, actor: "gate", summary, task_id: 1, payload: { k: id } });
const events = [ev(1, "run.started", "run started"), ev(2, "gate.result", "gate passed"), ev(3, "gate.result", "gate failed"), ev(4, "log", "hello")];
const call = (id: number, agent: string, model: string): LlmCallSummary => ({
  id, agent, task_id: 1, model_key: model, provider: "p", ts_start: "2026-12-12T09:01:02+00:00", latency_ms: 1500,
  prompt_tokens: 100, completion_tokens: 50, tokens_estimated: 0, cost_usd: 0.01, provider_cost_usd: null,
  status: "ok", error: null, stream: 0,
});
const detail: LlmCallDetail = { ...call(7, "developer", "qwen3-coder"), run_id: "r1",
  request: { messages: [{ role: "system", content: "You are a careful developer." }, { role: "user", content: "Add a health endpoint" }] },
  response: { choices: [{ message: { content: "Done: added /health" } }] } };
const usage: Record<string, UsageRow[]> = {
  agent: [{ key: "developer", calls: 3, tokens_in: 9000, tokens_out: 1000, cost_usd: 0.5 }],
  model: [{ key: "qwen3-coder", calls: 3, tokens_in: 8000, tokens_out: 900, cost_usd: 0.4 }, { key: "deepseek-v3.2", calls: 1, tokens_in: 100, tokens_out: 10, cost_usd: 0.01 }],
  task: [{ key: "1", calls: 4, tokens_in: 100, tokens_out: 10, cost_usd: 0.01 }],
};

function renderPage() {
  vi.mocked(useRunStream).mockReturnValue({ events: [], metrics: null, connected: true });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/runs/r1/observability"]}>
        <Routes><Route path="/runs/:id/observability" element={<Observability />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.getAgents).mockResolvedValue(agents);
  vi.mocked(api.getTimeline).mockResolvedValue([
    { name: "scout", agent: "scout", task_id: null, start: "2026-12-12T09:01:00+00:00", end: "2026-12-12T09:02:00+00:00", status: "done" },
  ]);
  vi.mocked(api.getUsage).mockImplementation(async (_id, group = "agent") => usage[group]);
  vi.mocked(api.getLlmCalls).mockImplementation(async (_id, q = {}) =>
    [call(7, "developer", "qwen3-coder"), call(8, "scout", "deepseek-v3.2")].filter((c) => (!q.agent || c.agent === q.agent) && (!q.model || c.model_key === q.model)));
  vi.mocked(api.getLlmCall).mockResolvedValue(detail);
  vi.mocked(api.getEvents).mockImplementation(async (_id, q = {}) => events.filter((e) => !q.type || e.type === q.type));
  vi.mocked(api.getStatusPosts).mockResolvedValue([
    { id: 1, ts: "2026-12-12T09:05:00+00:00", url: "u", payload: { pct: 40 }, http_status: 200, error: null },
    { id: 2, ts: "2026-12-12T09:06:00+00:00", url: "u", payload: {}, http_status: 500, error: "boom" },
  ]);
});

test("each agent card links to its transcript", async () => {
  renderPage();
  await screen.findByLabelText("scout agent");
  const link = within(screen.getByLabelText("scout agent")).getByRole("link", { name: "Transcript" });
  expect(link).toHaveAttribute("href", "/runs/r1/transcripts?agent=scout");
});

test("renders one card per agent with tokens and model", async () => {
  renderPage();
  const dev = await screen.findByLabelText("developer agent");
  expect(within(dev).getByText("working")).toBeInTheDocument();
  expect(within(dev).getByText("Task 2 · editing")).toBeInTheDocument();
  expect(within(dev).getByText("12.0k / 2.5k")).toBeInTheDocument();
  expect(within(dev).getByText("qwen3-coder")).toBeInTheDocument();
  const names = screen.getAllByRole("heading", { level: 4 }).map((h) => h.textContent).slice(0, 3);
  expect(names).toEqual(["scout", "developer", "zeta"]); // fixed order, unknown last
  expect(screen.getAllByLabelText(/ agent$/)).toHaveLength(3);
});

test("audit log filters by type", async () => {
  const user = userEvent.setup();
  renderPage();
  const section = (await screen.findByRole("heading", { name: "Audit log" })).closest("section")!;
  await within(section).findByText("gate failed");
  expect(within(section).getByText("hello")).toBeInTheDocument();
  await user.selectOptions(within(section).getByLabelText("Type"), "gate.result");
  await waitFor(() => expect(within(section).queryByText("hello")).not.toBeInTheDocument());
  expect(within(section).getByText("gate passed")).toBeInTheDocument();
  expect(api.getEvents).toHaveBeenLastCalledWith("r1", expect.objectContaining({ type: "gate.result", after: 0 }));
  expect(within(section).getByRole("link", { name: "Export JSON" })).toHaveAttribute("href", "/api/runs/r1/audit.json");
  await user.type(within(section).getByLabelText("Search summary"), "failed");
  expect(within(section).queryByText("gate passed")).not.toBeInTheDocument();
});

test("llm call drawer shows prompt and reply, Esc closes", async () => {
  const user = userEvent.setup();
  renderPage();
  await user.click(await screen.findByRole("button", { name: "Open call 7" }));
  const dlg = await screen.findByRole("dialog");
  expect(await within(dlg).findByText("You are a careful developer.")).toBeInTheDocument();
  expect(within(dlg).getByText("Add a health endpoint")).toBeInTheDocument();
  expect(within(dlg).getByText("Done: added /health")).toBeInTheDocument();
  expect(api.getLlmCall).toHaveBeenCalledWith(7);
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
});

test("usage switch regroups by model", async () => {
  const user = userEvent.setup();
  renderPage();
  const section = (await screen.findByRole("heading", { name: "Usage" })).closest("section")!;
  expect(await within(section).findByText("Tokens by agent")).toBeInTheDocument();
  await user.click(within(section).getByRole("radio", { name: "Model" }));
  expect(await within(section).findByText("Tokens by model")).toBeInTheDocument();
  expect(api.getUsage).toHaveBeenCalledWith("r1", "model");
  await user.click(within(section).getAllByRole("button", { name: "Show table" })[0]);
  expect(await within(section).findAllByText("deepseek-v3.2")).not.toHaveLength(0);
});

test("status posts show http badge, error and payload", async () => {
  renderPage();
  const section = (await screen.findByRole("heading", { name: "Status posts" })).closest("section")!;
  expect(await within(section).findByText("200")).toBeInTheDocument();
  expect(within(section).getByText("500")).toBeInTheDocument();
  expect(within(section).getByText(/boom/)).toBeInTheDocument();
});

test("timeline bar exposes name, task and duration", async () => {
  renderPage();
  expect(await screen.findByLabelText("scout · no task · 1:00 · ✓ done")).toBeInTheDocument();
});

test("drawer: Esc still closes after clicking non-focusable text; focus returns to the opener", async () => {
  const user = userEvent.setup();
  renderPage();
  const opener = await screen.findByRole("button", { name: "Open call 7" });
  await user.click(opener);
  const dlg = await screen.findByRole("dialog");
  await user.click(await within(dlg).findByText("Add a health endpoint"));
  await user.click(within(dlg).getByRole("heading", { name: "Request" }));
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(opener).toHaveFocus();
});

test("drawer: focus starts on the dialog, Tab wraps last to first and Shift+Tab first to last, page is inert", async () => {
  const user = userEvent.setup();
  const { container } = renderPage();
  await user.click(await screen.findByRole("button", { name: "Open call 7" }));
  const dlg = await screen.findByRole("dialog");
  expect(dlg).toHaveFocus();
  expect(container).toHaveAttribute("inert");
  const close = within(dlg).getByRole("button", { name: "Close" });
  const last = await within(dlg).findByLabelText("Response text");
  last.focus();
  await user.tab();
  expect(close).toHaveFocus();
  await user.tab({ shift: true });
  expect(last).toHaveFocus();
  await user.click(close);
  expect(container).not.toHaveAttribute("inert");
});

test("audit log: Load more passes after=<last id> and appends rows", async () => {
  const user = userEvent.setup();
  const page1 = Array.from({ length: 200 }, (_, i) => ev(i + 1, "log", `row ${i + 1}`));
  vi.mocked(api.getEvents).mockImplementation(async (_id, q = {}) => (q.after === 200 ? [ev(201, "log", "row 201")] : page1));
  renderPage();
  const section = (await screen.findByRole("heading", { name: "Audit log" })).closest("section")!;
  await within(section).findByText("row 200");
  await user.click(within(section).getByRole("button", { name: "Load more" }));
  await within(section).findByText("row 201");
  expect(vi.mocked(api.getEvents).mock.calls[1][1]).toMatchObject({ after: 200, limit: 200 });
  expect(within(section).queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
});

test("audit log: new stream events offer a refresh instead of refetching every page", async () => {
  const user = userEvent.setup();
  const stream = { events: [] as Event[], metrics: null, connected: true };
  vi.mocked(useRunStream).mockImplementation(() => stream);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = () => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/runs/r1/observability"]}>
        <Routes><Route path="/runs/:id/observability" element={<Observability />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const { rerender } = render(tree());
  const section = (await screen.findByRole("heading", { name: "Audit log" })).closest("section")!;
  await within(section).findByText("gate failed");
  const calls = vi.mocked(api.getEvents).mock.calls.length;
  stream.events = [...events, ev(5, "log", "fresh one"), ev(6, "log", "fresh two")];
  rerender(tree());
  expect(await within(section).findByText(/2 new events/)).toBeInTheDocument();
  expect(vi.mocked(api.getEvents).mock.calls.length).toBe(calls);
  await user.click(within(section).getByRole("button", { name: "refresh" }));
  await waitFor(() => expect(vi.mocked(api.getEvents).mock.calls.length).toBe(calls + 1));
});

test("llm call drawer renders tool calls in the request and in a streamed response", async () => {
  const user = userEvent.setup();
  vi.mocked(api.getLlmCall).mockResolvedValue({ ...detail,
    request: { messages: [{ role: "user", content: "fix it" },
      { role: "assistant", content: null, tool_calls: [{ id: "c1", type: "function", function: { name: "read_file", arguments: "{\"path\":\"a.py\"}" } }] }] },
    response: { content: "", tool_calls: [{ id: "c2", type: "function", function: { name: "write_file", arguments: "{\"path\":\"b.py\"}" } }] } });
  renderPage();
  await user.click(await screen.findByRole("button", { name: "Open call 7" }));
  const dlg = await screen.findByRole("dialog");
  const req = await within(dlg).findByLabelText("Tool calls");
  expect(req.textContent).toContain("read_file(");
  expect(req.textContent).toContain('"path": "a.py"');
  const res = within(dlg).getByLabelText("Response tool calls");
  expect(res.textContent).toContain("write_file(");
  expect(res.textContent).toContain('"path": "b.py"');
});

test("audit log: refresh appends events from the tail and keeps the loaded pages", async () => {
  const user = userEvent.setup();
  const stream = { events: [] as Event[], metrics: null, connected: true };
  vi.mocked(useRunStream).mockImplementation(() => stream);
  const all = [...events];
  vi.mocked(api.getEvents).mockImplementation(async (_id, q = {}) => all.filter((e) => e.id > (q.after ?? 0)));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = () => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/runs/r1/observability"]}>
        <Routes><Route path="/runs/:id/observability" element={<Observability />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const { rerender } = render(tree());
  const section = (await screen.findByRole("heading", { name: "Audit log" })).closest("section")!;
  await within(section).findByText("gate failed");
  all.push(ev(5, "log", "fresh one"));
  stream.events = [...all];
  rerender(tree());
  await user.click(await within(section).findByRole("button", { name: "refresh" }));
  await within(section).findByText("fresh one");
  expect(within(section).getByText("run started")).toBeInTheDocument();
  expect(vi.mocked(api.getEvents).mock.calls.at(-1)![1]).toMatchObject({ after: 4 });
});
