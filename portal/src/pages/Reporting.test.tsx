import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { vi } from "vitest";
import type { FloorView } from "../types";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  getFloor: vi.fn(), sendFloor: vi.fn(), getStatusPosts: vi.fn(),
}));

import * as api from "../api";
import Reporting from "./Reporting";

const view = (over: Partial<FloorView> = {}): FloorView => ({
  enabled: true, run_status: "running", url: "http://floor.test:8787/v1/events", token_env: "FACTORY_TOKEN",
  token_set: true, interval_s: 60, stall_s: 180,
  stages: ["scout", "standards", "analyst", "planner", "developer", "gate", "reviewer", "merge", "final_qa", "deploy", "report"],
  preview: {
    type: "heartbeat", stage: "gate", status: "working", now: "Running the test gate · task 3/7: cleaning costs",
    progress: { done: 2, total: 7 }, tests: { passed: 14, failed: 2 }, agents_active: 1, human_interventions: 1,
    links: { repo: "https://github.com/t/f", deploy: "https://app.test" },
    usage: { llm_calls: 40, by_model: [{ model: "qwen", input_tokens: 1000, output_tokens: 200 }] },
  },
  sent: 2, failed: 1, last_sent_at: new Date().toISOString(), last_ok_at: new Date().toISOString(),
  last_http: 202, last_error: null, finished_at: null, ...over,
});

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/runs/r1/reporting"]}>
        <Routes><Route path="/runs/:id/reporting" element={<Reporting />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(api.getFloor).mockResolvedValue(view());
  vi.mocked(api.getStatusPosts).mockResolvedValue([
    { id: 1, ts: "2026-12-12T09:05:00+00:00", url: "u", payload: { type: "pipeline", stage: "scout", status: "working" }, http_status: 202, error: null },
    { id: 2, ts: "2026-12-12T09:06:00+00:00", url: "u", payload: { type: "heartbeat", stage: "gate" }, http_status: 400, error: "HTTP 400: stage not in stages" },
  ]);
  vi.mocked(api.sendFloor).mockResolvedValue({ http_status: 202, error: null });
});

test("the tile preview shows stage position, status, now line and LIVE", async () => {
  renderPage();
  const tile = await screen.findByLabelText("Big-screen tile preview");
  expect(within(tile).getByText("gate")).toBeInTheDocument();
  expect(within(tile).getByText(/6\/11/)).toBeInTheDocument();
  expect(within(tile).getByText("Working")).toBeInTheDocument();
  expect(within(tile).getByText(/cleaning costs/)).toBeInTheDocument();
  expect(within(tile).getByText("LIVE")).toBeInTheDocument();
  expect(within(tile).getByText("2/7")).toBeInTheDocument();
  expect(screen.getAllByText(/Factory Floor: live/).length).toBeGreaterThan(0);
});

test("messages sent list type, stage and the server's problems", async () => {
  renderPage();
  const section = (await screen.findByRole("heading", { name: "Messages sent" })).closest("section")!;
  expect(await within(section).findByText("pipeline")).toBeInTheDocument();
  expect(within(section).getByText(/stage not in stages/)).toBeInTheDocument();
});

test("done needs a confirm, then is sent", async () => {
  const user = userEvent.setup();
  renderPage();
  await user.click(await screen.findByRole("button", { name: "Send done…" }));
  expect(api.sendFloor).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Confirm: send done" }));
  expect(api.sendFloor).toHaveBeenCalledWith("r1", "done");
  expect(await screen.findByText(/done: HTTP 202/)).toBeInTheDocument();
});

test("reporting off: setup steps, missing token, buttons disabled", async () => {
  vi.mocked(api.getFloor).mockResolvedValue(view({ enabled: false, token_set: false, sent: 0, last_ok_at: null, last_http: null }));
  renderPage();
  expect(await screen.findByText(/Reporting is off\./)).toBeInTheDocument();
  expect(screen.getByText(/missing: add FACTORY_TOKEN/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Send heartbeat now" })).toBeDisabled();
});
