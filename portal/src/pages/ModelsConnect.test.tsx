import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { vi } from "vitest";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  getModels: vi.fn(), testModel: vi.fn(), getProbe: vi.fn(), getProbeSuggested: vi.fn(), runProbe: vi.fn(),
  getModelSet: vi.fn(), discoverModels: vi.fn(), autoAssign: vi.fn(), saveModelSet: vi.fn(), revertModelSet: vi.fn(),
}));
import * as api from "../api";
import type { ModelInfo, ModelSetView } from "../types";
import Models from "./Models";

const mi = (key: string, model_id: string, roles: string[]): ModelInfo => ({
  key, provider: "org", model_id, family: "qwen", open_weight: true, allowed: true,
  price_in_per_m: 0, price_out_per_m: 0, roles,
});
const ROLE_NAMES = ["scout", "developer", "reviewer"];
const descriptions = { scout: "reads the repository", developer: "writes the code", reviewer: "reviews each change" };

function view(over: Partial<ModelSetView> = {}): ModelSetView {
  const a = mi("qwen3-coder", "Qwen/Qwen3-Coder", ROLE_NAMES);
  const b = mi("deepseek-v3", "deepseek-v3", ["developer"]);
  const c = mi("glm-4", "glm-4", []);
  return {
    source: "portal", competition_mode: true,
    providers: [{ name: "org", base_url: "https://api.org/v1", key_set: true, key_hint: "…1234" }],
    models: [a, b, c],
    roles: { scout: ["qwen3-coder"], developer: ["qwen3-coder", "deepseek-v3"], reviewer: ["deepseek-v3"] },
    reasons: { developer: "strongest first" },
    warnings: [], role_descriptions: descriptions,
    explainer: "A role ladder is the ordered list of models.",
    ...over,
  };
}

function renderPage() {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter><Models /></MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.getModels).mockResolvedValue({ models: [], roles: {} });
  vi.mocked(api.getProbe).mockResolvedValue([]);
  vi.mocked(api.getProbeSuggested).mockRejectedValue(new api.ApiError(404, "none"));
  vi.mocked(api.getModelSet).mockResolvedValue(view());
});

test("shows source badge and explainer with role descriptions", async () => {
  vi.mocked(api.getModelSet).mockResolvedValue(view({ source: "config" }));
  renderPage();
  expect(await screen.findByText("Config file")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Use config file instead" })).toBeNull();
  expect(screen.getByText("What is a role ladder?")).toBeInTheDocument();
  expect(screen.getByText("A role ladder is the ordered list of models.")).toBeInTheDocument();
  expect(screen.getByText("writes the code")).toBeInTheDocument();
});

test("discover lists ids and save sends the draft without echoing the key back", async () => {
  vi.mocked(api.getModelSet).mockResolvedValue(view({ source: "config", providers: [], models: [], roles: {} }));
  vi.mocked(api.discoverModels).mockResolvedValue({ models: ["Qwen/Qwen3-Coder", "meta-llama/Llama-3.3"] });
  vi.mocked(api.saveModelSet).mockResolvedValue(view());
  renderPage();
  const panel = (await screen.findByRole("heading", { name: "Connect models" })).closest("section") as HTMLElement;
  await userEvent.type(within(panel).getByLabelText("Provider name"), "org");
  await userEvent.type(within(panel).getByLabelText("Base URL"), "https://api.org/v1");
  const key = within(panel).getByLabelText("API key");
  expect(key).toHaveAttribute("type", "password");
  expect(key).toHaveAttribute("autocomplete", "off");
  await userEvent.type(key, "sk-secret-1234");
  await userEvent.click(within(panel).getByRole("button", { name: "Discover models" }));
  expect(api.discoverModels).toHaveBeenCalledWith({ base_url: "https://api.org/v1", api_key: "sk-secret-1234" });
  expect(await within(panel).findByLabelText("Include Qwen/Qwen3-Coder")).toBeChecked();
  expect(within(panel).getByDisplayValue("qwen-qwen3-coder")).toBeInTheDocument();
  await userEvent.click(within(panel).getByLabelText("Include meta-llama/Llama-3.3"));
  await userEvent.click(within(panel).getByRole("button", { name: "Save & use" }));
  expect(api.saveModelSet).toHaveBeenCalledTimes(1);
  const body = vi.mocked(api.saveModelSet).mock.calls[0][0];
  expect(body.providers).toEqual([{ name: "org", base_url: "https://api.org/v1", api_key: "sk-secret-1234" }]);
  expect(body.models.map((m) => m.key)).toEqual(["qwen-qwen3-coder"]);
  expect(body.roles).toBeUndefined();
  expect(await screen.findByText("Saved — the factory is now using these models")).toBeInTheDocument();
  expect(within(panel).getByLabelText("API key")).toHaveValue("");
  expect(within(panel).getByLabelText("API key")).toHaveAttribute("placeholder", "key set …1234");
  expect(document.body.innerHTML).not.toContain("sk-secret-1234");
});

test("one-model set shows the no-fallback warning", async () => {
  vi.mocked(api.getModelSet).mockResolvedValue(view({ warnings: ["Only one model: no fallback if it fails."] }));
  renderPage();
  expect(await screen.findByText("Only one model: no fallback if it fails.")).toBeInTheDocument();
});

test("reorder a ladder with arrows and save", async () => {
  vi.mocked(api.saveModelSet).mockResolvedValue(view());
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "Move qwen3-coder down in developer" }));
  await userEvent.click(screen.getByRole("button", { name: "Save ladders" }));
  const body = vi.mocked(api.saveModelSet).mock.calls[0][0];
  expect(body.roles?.developer).toEqual(["deepseek-v3", "qwen3-coder"]);
  expect(body.providers).toEqual([{ name: "org", base_url: "https://api.org/v1" }]);
  expect(body.models.map((m) => m.key)).toEqual(["qwen3-coder", "deepseek-v3", "glm-4"]);
});

test("revert asks for confirmation", async () => {
  vi.mocked(api.revertModelSet).mockResolvedValue(view({ source: "config" }));
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "Use config file instead" }));
  expect(api.revertModelSet).not.toHaveBeenCalled();
  expect(screen.getByText(/switches the factory back to config\/models.yaml now/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Confirm switch" }));
  expect(api.revertModelSet).toHaveBeenCalledTimes(1);
});

test("auto-assign previews without saving", async () => {
  vi.mocked(api.autoAssign).mockResolvedValue({
    roles: { scout: ["glm-4"], developer: ["glm-4"], reviewer: ["glm-4"] }, reasons: { scout: "cheapest" }, warnings: [],
  });
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "Auto-assign" }));
  expect(await screen.findByText("Preview — not saved")).toBeInTheDocument();
  expect(screen.getByText("cheapest")).toBeInTheDocument();
  expect(api.saveModelSet).not.toHaveBeenCalled();
});

test("a 422 detail renders inline on save", async () => {
  vi.mocked(api.saveModelSet).mockRejectedValue(new api.ApiError(422, "provider org needs an API key"));
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "Save & use" }));
  expect(await screen.findByText("provider org needs an API key")).toBeInTheDocument();
});

test("a discover 502 shows under the provider row", async () => {
  vi.mocked(api.discoverModels).mockRejectedValue(new api.ApiError(502, "provider returned HTTP 401"));
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "Discover models" }));
  expect(api.discoverModels).toHaveBeenCalledWith({ base_url: "https://api.org/v1", provider: "org" });
  expect(await screen.findByText("provider returned HTTP 401")).toBeInTheDocument();
});

test("the last chip's remove button is disabled", async () => {
  renderPage();
  expect(await screen.findByRole("button", { name: "Remove qwen3-coder from scout" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Remove qwen3-coder from developer" })).toBeEnabled();
});
