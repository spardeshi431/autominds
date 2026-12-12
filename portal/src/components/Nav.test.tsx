import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { vi } from "vitest";
import * as api from "../api";
import { Nav } from "./Nav";

vi.mock("../api");
const assign = vi.fn();

beforeEach(() => {
  vi.mocked(api.getMe).mockResolvedValue({ enabled: false, user: null });
  vi.mocked(api.logout).mockResolvedValue(undefined);
  assign.mockReset();
  vi.stubGlobal("location", { ...window.location, assign });
});
afterEach(() => vi.unstubAllGlobals());

function renderNav(path: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}><MemoryRouter initialEntries={[path]}><Nav /></MemoryRouter></QueryClientProvider>,
  );
}

test("run-scoped nav lists the five run pages in order", () => {
  renderNav("/runs/r1/repo");
  const names = screen.getAllByRole("link").map((a) => a.textContent);
  expect(names.slice(-6)).toEqual(["Floor", "Observability", "Transcripts", "Repo", "Changes", "Reporting"]);
  expect(screen.getByRole("link", { name: "Transcripts" })).toHaveAttribute("href", "/runs/r1/transcripts");
});

test("no run links outside a run", () => {
  renderNav("/models");
  expect(screen.queryByRole("link", { name: "Transcripts" })).toBeNull();
});

test("shows the signed-in user with avatar and sign out", async () => {
  vi.mocked(api.getMe).mockResolvedValue({
    enabled: true, user: { email: "a@coditas.com", name: "Ada L", picture: "https://x/p.png" },
  });
  const { container } = renderNav("/");
  const name = await screen.findByText("Ada L");
  expect(name).toHaveAttribute("title", "a@coditas.com");
  expect(container.querySelector(".nav-user img")).toHaveAttribute("src", "https://x/p.png");
  expect(screen.getByRole("button", { name: "Sign out" })).toBeInTheDocument();
});

test("falls back to email and initials without name or picture", async () => {
  vi.mocked(api.getMe).mockResolvedValue({ enabled: true, user: { email: "bo@coditas.com", name: null, picture: null } });
  const { container } = renderNav("/");
  expect(await screen.findByText("bo@coditas.com")).toBeInTheDocument();
  expect(container.querySelector(".nav-user img")).toBeNull();
  expect(container.querySelector(".nav-user-avatar")).toHaveTextContent("B");
});

test("shows no user block when login is disabled", async () => {
  const { container } = renderNav("/");
  await waitFor(() => expect(api.getMe).toHaveBeenCalled());
  expect(container.querySelector(".nav-user")).toBeNull();
  expect(screen.queryByRole("button", { name: "Sign out" })).toBeNull();
});

test("sign out calls logout then goes to the signed-out page", async () => {
  vi.mocked(api.getMe).mockResolvedValue({ enabled: true, user: { email: "a@coditas.com", name: "Ada", picture: null } });
  renderNav("/");
  await userEvent.click(await screen.findByRole("button", { name: "Sign out" }));
  await waitFor(() => expect(assign).toHaveBeenCalledWith("/auth/signed-out"));
  expect(api.logout).toHaveBeenCalled();
});

test("failed sign out stays put and shows an alert", async () => {
  vi.mocked(api.getMe).mockResolvedValue({ enabled: true, user: { email: "a@coditas.com", name: "Ada", picture: null } });
  vi.mocked(api.logout).mockRejectedValue(new Error("boom"));
  renderNav("/");
  await userEvent.click(await screen.findByRole("button", { name: "Sign out" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't sign out — try again.");
  expect(assign).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Sign out" })).toBeEnabled();
});
