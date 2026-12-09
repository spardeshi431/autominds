import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { vi } from "vitest";

vi.mock("../api", async (orig) => ({ ...(await orig<typeof import("../api")>()), getRuns: vi.fn() }));
import * as api from "../api";
import Runs from "./Runs";

const wrap = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter><Runs /></MemoryRouter>
  </QueryClientProvider>,
);

test("rows link to Floor and Observability, newest first", async () => {
  vi.mocked(api.getRuns).mockResolvedValue([
    { id: "old", created_at: "2026-12-01T10:00:00", status: "done", repo_url: null, problem_title: "Old one", percent_complete: 100, cost_usd: 1.5, tokens: 12000, duration_s: 3725 },
    { id: "new", created_at: "2026-12-08T10:00:00", status: "running", repo_url: null, problem_title: "New one", percent_complete: 40, cost_usd: 0, tokens: 5, duration_s: 61 },
  ]);
  wrap();
  const floors = await screen.findAllByRole("link", { name: "Floor" });
  expect(floors[0]).toHaveAttribute("href", "/runs/new");
  expect(screen.getAllByRole("link", { name: "Observability" })[1]).toHaveAttribute("href", "/runs/old/observability");
  expect(screen.getByText("1:02:05")).toBeInTheDocument();
  expect(screen.getByText("12.0k")).toBeInTheDocument();
});

test("empty state links to New Run", async () => {
  vi.mocked(api.getRuns).mockResolvedValue([]);
  wrap();
  expect(await screen.findByRole("link", { name: "New Run" })).toHaveAttribute("href", "/new");
});
