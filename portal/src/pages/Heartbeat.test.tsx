import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { vi } from "vitest";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  getHeartbeat: vi.fn(), getHeartbeatPosts: vi.fn(), getHeartbeatPreview: vi.fn(), getRuns: vi.fn(),
  putHeartbeatSettings: vi.fn(), sendHeartbeat: vi.fn(),
}));
import * as api from "../api";
import Heartbeat from "./Heartbeat";

const STAGES = ["scout", "standards", "analyst", "planner", "developer", "gate", "reviewer", "merge", "final_qa", "deploy", "report"];
const view = {
  enabled: true, server: "10.0.0.5", endpoint: "http://10.0.0.5:8787/v1/events", token: "set ...1234",
  run_id: null, interval_s: 60, following: "r1", reporter_running: true, stages: STAGES,
  state: { run_id: "r1", stage: "developer", status: "working", human_interventions: 0, pipeline_at: null, done_at: null, updated_at: null },
};
const hb = { type: "heartbeat", stage: "developer", status: "working", now: "Writing code for task 2/4: x" };

const wrap = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter><Heartbeat /></MemoryRouter>
  </QueryClientProvider>,
);

beforeEach(() => {
  vi.mocked(api.getHeartbeat).mockResolvedValue(view);
  vi.mocked(api.getRuns).mockResolvedValue([]);
  vi.mocked(api.getHeartbeatPreview).mockResolvedValue({ preview: {
    run_id: "r1", run_status: "running", stage: "developer", status: "working",
    pipeline: { type: "pipeline", stages: STAGES, stage: "developer" }, heartbeat: hb, done: { type: "done" },
  } });
  vi.mocked(api.getHeartbeatPosts).mockResolvedValue([
    { id: 2, ts: new Date().toISOString(), run_id: "r1", type: "heartbeat", trigger: "timer", url: view.endpoint, payload: hb, http_status: 202, response: {}, error: null, duration_ms: 5 },
    { id: 1, ts: new Date().toISOString(), run_id: "r1", type: "heartbeat", trigger: "stage", url: view.endpoint, payload: hb, http_status: 400, response: { problems: ["stage 'x' is not in your stages"] }, error: "HTTP 400", duration_ms: 5 },
  ]);
});

test("shows the endpoint, stage position, status and the server's problems", async () => {
  wrap();
  expect(await screen.findByText("POST http://10.0.0.5:8787/v1/events")).toBeInTheDocument();
  expect(await screen.findByText("developer 5/11")).toBeInTheDocument();
  expect(screen.getAllByText("working").length).toBeGreaterThan(0);
  expect(await screen.findByText(/not in your stages/, { selector: ".form-error" })).toBeInTheDocument();
  expect(screen.getByText("1 not accepted")).toBeInTheDocument();
});

test("saves settings without echoing the token and sends a heartbeat", async () => {
  vi.mocked(api.putHeartbeatSettings).mockResolvedValue(view);
  vi.mocked(api.sendHeartbeat).mockResolvedValue({ ts: "", run_id: "r1", type: "heartbeat", trigger: "manual", url: view.endpoint, payload: hb, http_status: 202, response: {}, error: null, duration_ms: 3 });
  wrap();
  const user = userEvent.setup();
  await screen.findByDisplayValue("10.0.0.5");
  await user.type(screen.getByLabelText("Team token"), "ft_secret");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(api.putHeartbeatSettings).toHaveBeenCalledWith(
    { enabled: true, server: "10.0.0.5", token: "ft_secret", run_id: "", interval_s: 60 }));
  await user.click(screen.getByRole("button", { name: "Send heartbeat" }));
  await waitFor(() => expect(api.sendHeartbeat).toHaveBeenCalledWith("heartbeat", undefined));
  expect(await screen.findByText("heartbeat: 202")).toBeInTheDocument();
});

test("done asks first", async () => {
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  wrap();
  const user = userEvent.setup();
  await screen.findByText("developer 5/11");
  await user.click(screen.getByRole("button", { name: "Send done" }));
  expect(confirm).toHaveBeenCalled();
  expect(api.sendHeartbeat).not.toHaveBeenCalledWith("done", undefined);
  confirm.mockRestore();
});
