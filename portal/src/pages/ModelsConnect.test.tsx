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
  price_in_per_m: 0, price_out_per_m: 0, context: 32768, json_mode: true, roles,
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

test("the saved notice survives the config-to-portal remount", async () => {
  vi.mocked(api.getModelSet).mockResolvedValue(view({ source: "config" }));
  vi.mocked(api.saveModelSet).mockImplementation(async () => {
    vi.mocked(api.getModelSet).mockResolvedValue(view({ source: "portal" }));
    return view({ source: "portal" });
  });
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "Save & use" }));
  expect(await screen.findByText("Saved — the factory is now using these models")).toBeInTheDocument();
  await screen.findByRole("button", { name: "Use config file instead" }); // refetched as portal
  expect(screen.getByText("Saved — the factory is now using these models")).toBeInTheDocument();
});

test("typing in a model key keeps focus and accumulates", async () => {
  renderPage();
  const input = await screen.findByLabelText("Key for glm-4");
  await userEvent.clear(input);
  await userEvent.type(input, "abc");
  expect(screen.getByLabelText("Key for glm-4")).toBe(input);
  expect(input).toHaveFocus();
  expect(input).toHaveValue("abc");
});

test("changing the model list clears a preview", async () => {
  vi.mocked(api.autoAssign).mockResolvedValue({ roles: { scout: ["glm-4"] }, reasons: {}, warnings: [] });
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "Preview ladders" }));
  expect(await screen.findByText("Preview — not saved")).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Key for glm-4"), "x");
  expect(screen.queryByText("Preview — not saved")).toBeNull();
  expect(screen.getByText("Preview cleared — the model list changed")).toBeInTheDocument();
});

test("re-running discover does not re-add an unchecked id", async () => {
  vi.mocked(api.getModelSet).mockResolvedValue(view({ source: "config", providers: [], models: [], roles: {} }));
  vi.mocked(api.discoverModels).mockResolvedValue({ models: ["a-1", "b-2"] });
  renderPage();
  await userEvent.type(await screen.findByLabelText("Provider name"), "org");
  await userEvent.type(screen.getByLabelText("Base URL"), "https://api.org/v1");
  await userEvent.click(screen.getByRole("button", { name: "Discover models" }));
  await userEvent.click(await screen.findByLabelText("Include b-2"));
  await userEvent.click(screen.getByRole("button", { name: "Discover models" }));
  await screen.findByLabelText("Include a-1");
  expect(screen.getByLabelText("Include b-2")).not.toBeChecked();
  expect(screen.queryByLabelText("Key for b-2")).toBeNull();
});

test("a validation 422 with a list detail renders as readable lines", async () => {
  const body = JSON.stringify({ detail: [{ loc: ["body", "models", 0, "key"], msg: "Field required" }] });
  vi.mocked(api.saveModelSet).mockImplementation(async () => {
    const res = new Response(body, { status: 422 });
    const orig = await vi.importActual<typeof import("../api")>("../api");
    // reuse the real parsing path through http() with a stubbed fetch
    vi.stubGlobal("fetch", async () => res);
    try { return await orig.saveModelSet({ providers: [], models: [] }); } finally { vi.unstubAllGlobals(); }
  });
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "Save & use" }));
  expect(await screen.findByText("models.0.key: Field required")).toBeInTheDocument();
});

test("renaming a provider with a stored key asks for the key again", async () => {
  renderPage();
  const key = await screen.findByLabelText("API key");
  expect(key).toHaveAttribute("placeholder", "key set …1234");
  await userEvent.type(screen.getByLabelText("Provider name"), "2");
  expect(key).toHaveAttribute("placeholder", "enter the key for the renamed provider");
  vi.mocked(api.discoverModels).mockResolvedValue({ models: [] });
  await userEvent.click(screen.getByRole("button", { name: "Discover models" }));
  expect(api.discoverModels).toHaveBeenCalledWith({ base_url: "https://api.org/v1" });
  await screen.findByRole("button", { name: "Discover models" });
});

test("add-model select lists only absent models and is disabled when the ladder is full", async () => {
  vi.mocked(api.getModelSet).mockResolvedValue(view({
    roles: { scout: ["qwen3-coder"], developer: ["qwen3-coder", "deepseek-v3", "glm-4"], reviewer: ["deepseek-v3"] },
  }));
  renderPage();
  const scout = await screen.findByLabelText("Add model to scout");
  expect(within(scout).getAllByRole("option").map((o) => o.textContent)).toEqual(["Add model…", "deepseek-v3", "glm-4"]);
  expect(scout).toBeEnabled();
  expect(screen.getByLabelText("Add model to developer")).toBeDisabled();
  await userEvent.selectOptions(scout, "glm-4");
  expect(screen.getByRole("button", { name: "Remove glm-4 from scout" })).toBeInTheDocument();
});

test("unticking JSON mode is sent with the model", async () => {
  vi.mocked(api.saveModelSet).mockResolvedValue(view());
  renderPage();
  const box = await screen.findByLabelText("JSON mode glm-4");
  expect(box).toBeChecked();
  await userEvent.click(box);
  await userEvent.click(screen.getByRole("button", { name: "Save & use" }));
  const body = vi.mocked(api.saveModelSet).mock.calls[0][0];
  expect(body.models.find((m) => m.key === "glm-4")?.json_mode).toBe(false);
  expect(body.models.find((m) => m.key === "qwen3-coder")?.json_mode).toBe(true);
});

test("JSON mode is prefilled from the saved set", async () => {
  const v = view();
  v.models[2] = { ...v.models[2], json_mode: false };
  vi.mocked(api.getModelSet).mockResolvedValue(v);
  renderPage();
  expect(await screen.findByLabelText("JSON mode glm-4")).not.toBeChecked();
});

test("ladders from the config file cannot be saved here", async () => {
  vi.mocked(api.getModelSet).mockResolvedValue(view({ source: "config" }));
  renderPage();
  expect(await screen.findByRole("button", { name: "Save ladders" })).toBeDisabled();
  expect(screen.getByText(/These ladders come from config\/models.yaml: edit that file, or connect models above\./)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Auto-assign" })).toBeEnabled();
});

test("Save & use keeps hand-edited ladders when the model set is unchanged", async () => {
  vi.mocked(api.saveModelSet).mockResolvedValue(view());
  renderPage();
  await userEvent.click(await screen.findByLabelText("JSON mode glm-4"));
  await userEvent.click(screen.getByRole("button", { name: "Save & use" }));
  expect(vi.mocked(api.saveModelSet).mock.calls[0][0].roles).toEqual(view().roles);
});

test("Save & use after a model change lets the server auto-assign", async () => {
  vi.mocked(api.saveModelSet).mockResolvedValue(view());
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "Remove glm-4" }));
  await userEvent.click(screen.getByRole("button", { name: "Save & use" }));
  expect(vi.mocked(api.saveModelSet).mock.calls[0][0].roles).toBeUndefined();
});

test("discover never pre-ticks embedding, rerank, speech or guard models", async () => {
  vi.mocked(api.getModelSet).mockResolvedValue(view({ source: "config", providers: [], models: [], roles: {} }));
  vi.mocked(api.discoverModels).mockResolvedValue({
    models: ["qwen3-coder", "bge-m3-embed", "rerank-v2", "whisper-large", "orpheus-tts", "llama-guard-3", "omni-moderation", "glm-4"],
  });
  renderPage();
  await userEvent.type(await screen.findByLabelText("Provider name"), "org");
  await userEvent.type(screen.getByLabelText("Base URL"), "https://api.org/v1");
  await userEvent.click(screen.getByRole("button", { name: "Discover models" }));
  expect(await screen.findByLabelText("Include qwen3-coder")).toBeChecked();
  expect(screen.getByLabelText("Include glm-4")).toBeChecked();
  for (const id of ["bge-m3-embed", "rerank-v2", "whisper-large", "orpheus-tts", "llama-guard-3", "omni-moderation"]) {
    expect(screen.getByLabelText(`Include ${id}`)).not.toBeChecked();
  }
});

test("suggested ladders show the reason per role and Apply sends the selection mode", async () => {
  const suggestion = {
    roles: { scout: ["glm-4"], developer: ["qwen3-coder", "deepseek-v3"], reviewer: ["glm-4", "qwen3-coder"] },
    reasons: { scout: "glm-4 scores best for scout", developer: "qwen3-coder scores best for developer (tool calls 1.00)",
      reviewer: "glm-4 (glm) reviews: a different family from the developer's qwen3-coder (qwen)" },
    warnings: ["Unavailable, ranked last: deepseek-v3 (request quota spent)"],
    source: "probe", scores: {}, unavailable: { "deepseek-v3": "request quota spent" }, run_id: "probe-1",
    selection: "manual", current: view().roles, differs: true,
  };
  const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const body = String(input).endsWith("/api/model-set/suggestion") ? suggestion : view();
    void init;
    return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
  });
  try {
    renderPage();
    expect(await screen.findByText("Suggested ladders")).toBeInTheDocument();
    expect(screen.getByText(/different family from the developer's qwen3-coder/)).toBeInTheDocument();
    expect(screen.getByText(/Unavailable, ranked last/)).toBeInTheDocument();
    await userEvent.click(screen.getByLabelText("Pick automatically at every run start"));
    await userEvent.click(screen.getByRole("button", { name: "Apply suggestion" }));
    const post = fetchMock.mock.calls.find(([u, i]) => String(u).endsWith("/apply-suggestion") && i?.method === "POST");
    expect(post).toBeTruthy();
    expect(JSON.parse(String(post![1]!.body))).toEqual({ selection: "auto" });
    expect(await screen.findByText(/picked automatically at every run start/)).toBeInTheDocument();
  } finally { fetchMock.mockRestore(); }
});

test("discover fills the real context window from the provider", async () => {
  vi.mocked(api.getModelSet).mockResolvedValue(view({ source: "config", providers: [], models: [], roles: {} }));
  vi.mocked(api.discoverModels).mockResolvedValue({
    models: ["qwen3-coder"],
    details: { "qwen3-coder": { context: 262144, price_in_per_m: 0.3, price_out_per_m: 1 } },
  } as { models: string[] });
  vi.mocked(api.saveModelSet).mockResolvedValue(view());
  renderPage();
  await userEvent.type(await screen.findByLabelText("Provider name"), "org");
  await userEvent.type(screen.getByLabelText("Base URL"), "https://api.org/v1");
  await userEvent.type(screen.getByLabelText("API key"), "sk-1");
  await userEvent.click(screen.getByRole("button", { name: "Discover models" }));
  expect(await screen.findByLabelText("Context for qwen3-coder")).toHaveValue(262144);
  await userEvent.click(screen.getByRole("button", { name: "Save & use" }));
  const sent = vi.mocked(api.saveModelSet).mock.calls[0][0].models[0];
  expect(sent).toMatchObject({ context: 262144, price_in_per_m: 0.3, price_out_per_m: 1 });
});
