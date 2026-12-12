import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { vi } from "vitest";
import type { Event, RunDetail, RunMetrics } from "../types";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  getRun: vi.fn(),
  getQuestions: vi.fn(),
  answerQuestion: vi.fn(),
  postChangeRequest: vi.fn(),
  control: vi.fn(),
  getArtifact: vi.fn(),
  getFloor: vi.fn(() => new Promise(() => {})),
}));
vi.mock("../useRunStream", () => ({ useRunStream: vi.fn() }));

import * as api from "../api";
import { useRunStream } from "../useRunStream";
import FactoryFloor from "./FactoryFloor";

const metrics: RunMetrics = {
  tasks_total: 7, tasks_done: 2, tasks_blocked: 0, current_task_index: 3,
  current_task_title: "cleaning costs", percent_complete: 40, station: "gate", phase: "build",
  stuck_on: "", tests_passing: 14, tests_failing: 2, tests_total: 16, tests_written: 20, commits: 5,
  push_failing: false, tokens_in: 10000, tokens_out: 2300, cost_usd: 1.234, human_inputs: 1,
  external_inputs: 0, elapsed_s: 3725,
};
const detail: RunDetail = {
  run: {
    id: "r1", created_at: null, status: "running", repo_url: null, target_branch: "main", problem: "p",
    current_station: "gate", freeze_at: null, checkpoint_at: null, human_inputs: 1, external_inputs: 0,
    push_failing: 0, error: null,
  },
  metrics,
  stations: [],
  tasks: [{ id: 1, title: "parse csv", kind: "feature", goal: null, status: "merged", attempts: 2,
    review_rounds: 1, model_key: null, branch: null, blocked_reason: null, merged_sha: null, pr_number: null, pr_url: null }],
  artifacts: [{ name: "spec.md", kind: "spec", updated_at: null }],
  options: { stop_after: "full", push: null, deploy: true, final_qa: true },
  stop_pending: null,
};
const ev = (id: number, type = "log"): Event => ({ id, ts: "2026-12-09T10:00:00Z", type, actor: "a",
  summary: `event ${id}`, task_id: null, payload: {} });

let client: QueryClient;
const floorTree = (c: QueryClient) => (
  <QueryClientProvider client={c}>
    <MemoryRouter initialEntries={["/runs/r1"]}>
      <Routes><Route path="/runs/:id" element={<FactoryFloor />} /></Routes>
    </MemoryRouter>
  </QueryClientProvider>
);

function renderFloor(stream: { events?: Event[]; metrics?: RunMetrics | null } = {}) {
  vi.mocked(useRunStream).mockReturnValue({ events: stream.events ?? [], metrics: stream.metrics === undefined ? metrics : stream.metrics, connected: true });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(floorTree(client));
}

afterEach(() => { vi.useRealTimers(); });

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.getRun).mockResolvedValue(detail);
  vi.mocked(api.getQuestions).mockResolvedValue([]);
  vi.mocked(api.getArtifact).mockResolvedValue("# Spec body");
});

test("shows '3 of 7 · cleaning costs' and '14 of 16 passing' from metrics", async () => {
  renderFloor();
  expect(await screen.findByText("3 of 7 · cleaning costs")).toBeInTheDocument();
  expect(screen.getByText("14 of 16 passing")).toBeInTheDocument();
  expect(screen.getByText("$1.23")).toBeInTheDocument();
  expect(screen.getByText("12.3k")).toBeInTheDocument();
  expect(screen.getByText("1:02:05")).toBeInTheDocument();
});

test("highlights current station", async () => {
  renderFloor();
  const chip = await screen.findByText("Gate", { selector: "li" });
  expect(chip).toHaveAttribute("aria-current", "step");
  expect(screen.getByText("Review", { selector: "li" })).not.toHaveAttribute("aria-current");
});

test("maps final_qa_recheck to the QA chip", async () => {
  renderFloor({ metrics: { ...metrics, station: "final_qa_recheck" } });
  expect(await screen.findByText("QA", { selector: "li" })).toHaveAttribute("aria-current", "step");
});

test("shows dashes while metrics are missing", async () => {
  vi.mocked(api.getRun).mockReturnValue(new Promise(() => {}));
  renderFloor({ metrics: null });
  expect((await screen.findAllByText("—")).length).toBeGreaterThan(3);
});

test("renders tasks with attempts and review rounds", async () => {
  renderFloor();
  const row = (await screen.findByText("parse csv")).closest("li")!;
  expect(within(row).getByText("merged")).toBeInTheDocument();
  expect(within(row).getByText(/2 attempts/)).toBeInTheDocument();
  expect(within(row).getByText(/1 review round/)).toBeInTheDocument();
});

test("question banner answers via api.answerQuestion", async () => {
  vi.mocked(api.getQuestions).mockResolvedValue([
    { id: 9, asked_by: "analyst", question: "Which database?", options: ["sqlite", "postgres"],
      default_answer: "sqlite", status: "open", answer: null, asked_at: null,
      deadline: new Date(Date.now() + 90_000).toISOString(), answered_at: null },
  ]);
  vi.mocked(api.answerQuestion).mockResolvedValue(undefined);
  renderFloor();
  expect(await screen.findByText("Which database?")).toBeInTheDocument();
  expect(screen.getByText(/1:[23]\d left/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "postgres" }));
  await waitFor(() => expect(api.answerQuestion).toHaveBeenCalledWith(9, "postgres"));
  await userEvent.type(screen.getByLabelText("Your answer"), "mysql");
  await userEvent.click(screen.getByRole("button", { name: "Send answer" }));
  await waitFor(() => expect(api.answerQuestion).toHaveBeenCalledWith(9, "mysql"));
});

test("question banner reports an already closed question on 409", async () => {
  vi.mocked(api.getQuestions).mockResolvedValue([
    { id: 9, asked_by: null, question: "Q?", options: [], default_answer: null, status: "open",
      answer: null, asked_at: null, deadline: null, answered_at: null },
  ]);
  vi.mocked(api.answerQuestion).mockRejectedValue(new api.ApiError(409, "closed"));
  renderFloor();
  await userEvent.type(await screen.findByLabelText("Your answer"), "x");
  await userEvent.click(screen.getByRole("button", { name: "Send answer" }));
  expect(await screen.findByText("question already closed")).toBeInTheDocument();
});

test("change request box posts text and clears", async () => {
  vi.mocked(api.postChangeRequest).mockResolvedValue({ id: 1 });
  renderFloor();
  const box = await screen.findByLabelText("Change request");
  await userEvent.type(box, "add a CSV export");
  await userEvent.click(screen.getByRole("button", { name: "Submit change request" }));
  await waitFor(() => expect(api.postChangeRequest).toHaveBeenCalledWith("r1", "add a CSV export"));
  await waitFor(() => expect(box).toHaveValue(""));
});

test("abort needs an inline confirm", async () => {
  vi.mocked(api.control).mockResolvedValue(undefined);
  renderFloor();
  await userEvent.click(await screen.findByRole("button", { name: "Abort" }));
  expect(api.control).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Confirm abort" }));
  await waitFor(() => expect(api.control).toHaveBeenCalledWith("r1", "abort"));
  expect(screen.getByRole("button", { name: "Resume" })).toBeDisabled();
});

test("a pending abort in the run detail shows on the controls", async () => {
  vi.mocked(api.getRun).mockResolvedValue({ ...detail, stop_pending: "abort" });
  renderFloor();
  expect(await screen.findByText("Aborting… stopping the current step")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Abort" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Pause" })).toBeDisabled();
});

test("artifact viewer shows the selected artifact", async () => {
  renderFloor();
  await userEvent.click(await screen.findByRole("tab", { name: "spec.md" }));
  expect(await screen.findByText("# Spec body")).toBeInTheDocument();
  expect(api.getArtifact).toHaveBeenCalledWith("r1", "spec.md");
});

test("live log shows the last 200 events", async () => {
  renderFloor({ events: Array.from({ length: 250 }, (_, i) => ev(i + 1)) });
  expect(await screen.findByText(/event 250$/)).toBeInTheDocument();
  expect(screen.queryByText(/event 50$/)).toBeNull();
  expect(screen.getByText(/event 51$/)).toBeInTheDocument();
});

const settle = () => act(async () => { await vi.advanceTimersByTimeAsync(800); });

test("refetches the run (debounced) when a task.status event arrives", async () => {
  const { rerender } = renderFloor({ events: [ev(1)] });
  await screen.findByText("parse csv");
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const before = vi.mocked(api.getRun).mock.calls.length;
  vi.mocked(useRunStream).mockReturnValue({ events: [ev(1), ev(2, "task.status")], metrics, connected: true });
  rerender(floorTree(client));
  expect(vi.mocked(api.getRun).mock.calls.length).toBe(before);
  await settle();
  await waitFor(() => expect(vi.mocked(api.getRun).mock.calls.length).toBe(before + 1));
  vi.useRealTimers();
});

test("a pause or abort request (a decision event) refetches the run", async () => {
  const { rerender } = renderFloor({ events: [ev(1)] });
  await screen.findByText("parse csv");
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const before = vi.mocked(api.getRun).mock.calls.length;
  const other = { ...ev(2, "decision"), summary: "task 1 skipped: dependency 2 blocked" };
  vi.mocked(useRunStream).mockReturnValue({ events: [ev(1), other], metrics, connected: true });
  rerender(floorTree(client));
  await settle();
  expect(vi.mocked(api.getRun).mock.calls.length).toBe(before); // an ordinary decision: no refetch
  const asked = { ...ev(3, "decision"), summary: "abort requested — stopping the current step" };
  vi.mocked(useRunStream).mockReturnValue({ events: [ev(1), other, asked], metrics, connected: true });
  rerender(floorTree(client));
  await settle();
  await waitFor(() => expect(vi.mocked(api.getRun).mock.calls.length).toBe(before + 1));
  vi.useRealTimers();
});

test("artifact.written refetches the open artifact; unrelated events do not refetch", async () => {
  const { rerender } = renderFloor({ events: [ev(1)] });
  await userEvent.click(await screen.findByRole("tab", { name: "spec.md" }));
  await screen.findByText("# Spec body");
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const art = vi.mocked(api.getArtifact).mock.calls.length;
  const runCalls = vi.mocked(api.getRun).mock.calls.length;
  vi.mocked(useRunStream).mockReturnValue({ events: [ev(1), ev(2, "hands.step"), ev(3, "llm.call")], metrics, connected: true });
  rerender(floorTree(client));
  await settle();
  expect(vi.mocked(api.getArtifact).mock.calls.length).toBe(art);
  expect(vi.mocked(api.getRun).mock.calls.length).toBe(runCalls);
  vi.mocked(useRunStream).mockReturnValue({ events: [ev(1), ev(2, "hands.step"), ev(3, "llm.call"), ev(4, "artifact.written")], metrics, connected: true });
  rerender(floorTree(client));
  await settle();
  await waitFor(() => expect(vi.mocked(api.getArtifact).mock.calls.length).toBeGreaterThan(art));
  vi.useRealTimers();
});

test("clock tile shows freeze time as HH:MM in the timestamp's own offset", async () => {
  vi.mocked(api.getRun).mockResolvedValue({ ...detail, run: { ...detail.run, freeze_at: "2026-12-12T15:30:00+05:30" } });
  renderFloor();
  expect(await screen.findByText("freeze at 15:30")).toBeInTheDocument();
});

test("a done run renders every station as done with none current", async () => {
  vi.mocked(api.getRun).mockResolvedValue({ ...detail, run: { ...detail.run, status: "done" } });
  renderFloor({ metrics: { ...metrics, station: "report" } });
  await waitFor(() => expect(screen.getByText("Report", { selector: "li" })).not.toHaveAttribute("aria-current"));
  const chips = screen.getAllByRole("listitem").filter((li) => li.classList.contains("strip-chip"));
  expect(chips).toHaveLength(11);
  expect(chips.every((c) => c.classList.contains("done"))).toBe(true);
});

test("'Stuck on' shows only for a real blocker, as a warning", async () => {
  renderFloor({ metrics: { ...metrics, stuck_on: "nothing" } });
  await screen.findByText("3 of 7 · cleaning costs");
  expect(screen.queryByText(/Stuck on/)).toBeNull();
  cleanup();
  renderFloor({ metrics: { ...metrics, stuck_on: "task 3: gate failing" } });
  const note = await screen.findByText("Stuck on: task 3: gate failing");
  expect(note).toHaveClass("form-warn");
  expect(note).not.toHaveClass("form-error");
});

test("live log keeps following once 200 lines are shown", async () => {
  const scroll = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(5000);
  const first = Array.from({ length: 200 }, (_, i) => ev(i + 1));
  const { rerender, container } = renderFloor({ events: first });
  await screen.findByText(/event 200$/);
  const log = container.querySelector(".log") as HTMLDivElement;
  log.scrollTop = 0;
  scroll.mockReturnValue(9000);
  vi.mocked(useRunStream).mockReturnValue({ events: [...first, ev(201)], metrics, connected: true });
  rerender(floorTree(client));
  await screen.findByText(/event 201$/);
  expect(log.scrollTop).toBe(9000);
  scroll.mockRestore();
});

test("shows 'awaiting change requests' for the waiting state", async () => {
  renderFloor({ metrics: { ...metrics, station: "awaiting_change_requests" } });
  expect(await screen.findByText("awaiting change requests", { selector: ".badge" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Pause" })).toBeEnabled();
});

test("strip marks skipped stations from rows and from options, with a text label", async () => {
  vi.mocked(api.getRun).mockResolvedValue({
    ...detail, run: { ...detail.run, status: "done" },
    stations: [{ id: 1, name: "gate", task_id: null, status: "skipped", started_at: null, ended_at: null, detail: null }],
    options: { stop_after: "review", push: false, deploy: true, final_qa: true },
  });
  renderFloor({ metrics: { ...metrics, station: "report" } });
  expect(await screen.findByLabelText("Merge skipped")).toHaveTextContent("skipped");
  expect(screen.getByLabelText("Gate skipped")).toBeInTheDocument();
  expect(screen.getByLabelText("QA skipped")).toBeInTheDocument();
  expect(screen.getByLabelText("Deploy skipped")).toBeInTheDocument();
  expect(screen.queryByLabelText("Scout skipped")).toBeNull();
  expect(screen.getByText("Report", { selector: "li" })).toHaveClass("done");
});

test("a station row marked skipped shows skipped even with default options", async () => {
  vi.mocked(api.getRun).mockResolvedValue({
    ...detail,
    stations: [{ id: 1, name: "deploy", task_id: null, status: "skipped", started_at: null, ended_at: null, detail: null }],
  });
  renderFloor();
  expect(await screen.findByLabelText("Deploy skipped")).toBeInTheDocument();
});

test("options summary shows only for non-default options", async () => {
  renderFloor();
  await screen.findByText("parse csv");
  expect(screen.queryByText(/Runs until/)).toBeNull();
  cleanup();
  vi.mocked(api.getRun).mockResolvedValue({ ...detail, options: { stop_after: "review", push: false, deploy: true, final_qa: true } });
  renderFloor();
  expect(await screen.findByText("Runs until: Review — no merge · Push off")).toBeInTheDocument();
});

test("a reviewed task shows the reviewed badge", async () => {
  vi.mocked(api.getRun).mockResolvedValue({ ...detail, tasks: [{ ...detail.tasks[0], status: "reviewed" }] });
  renderFloor();
  expect(await screen.findByText("reviewed")).toBeInTheDocument();
});
