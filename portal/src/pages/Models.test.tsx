import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { vi } from "vitest";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  getModels: vi.fn(), testModel: vi.fn(), getProbe: vi.fn(), getProbeSuggested: vi.fn(), runProbe: vi.fn(),
}));
import * as api from "../api";
import Models from "./Models";

const models = {
  models: [
    { key: "qwen", provider: "together", model_id: "Qwen/Qwen3", family: "qwen", open_weight: true, allowed: true, price_in_per_m: 0.5, price_out_per_m: 1.5, context: 32768, json_mode: true, roles: ["coder"] },
    { key: "gpt", provider: "openai", model_id: "gpt-5", family: "gpt", open_weight: false, allowed: false, price_in_per_m: 2, price_out_per_m: 8, context: 32768, json_mode: true, roles: ["planner"] },
  ],
  roles: { coder: ["qwen"], planner: ["gpt"] },
};

function renderPage() {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter><Models /></MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.getModels).mockResolvedValue(models);
  vi.mocked(api.getProbe).mockResolvedValue([]);
  vi.mocked(api.getProbeSuggested).mockRejectedValue(new api.ApiError(404, "none"));
});

test("closed model shows refused badge and Test button calls api", async () => {
  vi.mocked(api.testModel).mockResolvedValue({ ok: false, latency_ms: 0, tokens: 0, error: "refused in competition mode" });
  renderPage();
  const row = (await screen.findByText("gpt-5")).closest("tr") as HTMLElement;
  expect(within(row).getByText("refused in competition mode")).toBeInTheDocument();
  const qrow = screen.getByText("Qwen/Qwen3").closest("tr") as HTMLElement;
  expect(within(qrow).getByText("open weight")).toBeInTheDocument();
  await userEvent.click(within(row).getByRole("button", { name: "Test gpt" }));
  expect(api.testModel).toHaveBeenCalledWith("gpt");
  expect(await within(row).findByRole("alert")).toHaveTextContent("refused in competition mode");
});

test("successful test shows latency and tokens", async () => {
  vi.mocked(api.testModel).mockResolvedValue({ ok: true, latency_ms: 420, tokens: 12, error: null });
  renderPage();
  const qrow = (await screen.findByText("Qwen/Qwen3")).closest("tr") as HTMLElement;
  await userEvent.click(within(qrow).getByRole("button", { name: "Test qwen" }));
  expect(await within(qrow).findByText(/420 ms/)).toBeInTheDocument();
});

test("suggested ladder 404 shows hint; run probe handles 202, 409 and 501", async () => {
  renderPage();
  expect(await screen.findByText("No suggestion yet — run the probe")).toBeInTheDocument();
  const run = screen.getByRole("button", { name: "Run probe" });
  vi.mocked(api.runProbe).mockResolvedValueOnce(undefined);
  await userEvent.click(run);
  expect(await screen.findByText(/probe started/)).toBeInTheDocument();
  vi.mocked(api.runProbe).mockRejectedValueOnce(new api.ApiError(409, "x"));
  await userEvent.click(run);
  expect(await screen.findByText("a probe is already running")).toBeInTheDocument();
  vi.mocked(api.runProbe).mockRejectedValueOnce(new api.ApiError(501, "x"));
  await userEvent.click(run);
  expect(await screen.findByText("probe not available")).toBeInTheDocument();
});

test("probe grid prints scores and suggested ladder renders", async () => {
  vi.mocked(api.getProbe).mockResolvedValue([
    { id: 1, model_key: "qwen", check_name: "json", score: 0.75, latency_ms: 300, tokens: 10, ts: null, run_id: "p1" },
    { id: 2, model_key: "qwen", check_name: "tools", score: 1, latency_ms: 500, tokens: 10, ts: null, run_id: "p1" },
  ]);
  vi.mocked(api.getProbeSuggested).mockResolvedValue({ run_id: "p1", roles: { coder: ["qwen", "gpt"] } });
  renderPage();
  expect(await screen.findByText("0.75")).toBeInTheDocument();
  expect(screen.getByText("1.00")).toBeInTheDocument();
  expect(await screen.findByText("qwen → gpt")).toBeInTheDocument();
});
