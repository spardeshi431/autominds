import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { vi } from "vitest";
import * as api from "../api";
import DeliveryPanel, { describe as describeDelivery } from "./DeliveryPanel";
import type { Delivery, GitStatus } from "../types";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  getGitStatus: vi.fn(), getDeliveries: vi.fn(), getEnvironments: vi.fn(),
  requestDelivery: vi.fn(), approveDelivery: vi.fn(), rejectDelivery: vi.fn(), stopDelivery: vi.fn(),
}));

const git: GitStatus = {
  branch: "main", head_sha: "abcdef1234", current_branch: "main", remote: "origin",
  remote_url: "https://github.com/org/repo.git", remote_sha: null, ahead: 3, behind: 0, dirty: false,
  push_failing: false, push_approved: false, commits: [], last_push: null,
};
const pending: Delivery = {
  id: 7, run_id: "r1", kind: "push", environment: null, status: "awaiting_approval",
  requested_at: null, requested_by: "factory", decided_at: null, decided_by: null, detail: {}, result: {},
};

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}><DeliveryPanel runId="r1" runStatus="done" /></QueryClientProvider>);
}

beforeEach(() => {
  vi.mocked(api.getGitStatus).mockResolvedValue(git);
  vi.mocked(api.getDeliveries).mockResolvedValue([pending]);
  vi.mocked(api.getEnvironments).mockResolvedValue([]);
  vi.mocked(api.approveDelivery).mockResolvedValue({ ...pending, status: "approved" });
});

test("describe says exactly what a push or deploy will do", () => {
  expect(describeDelivery(pending, git)).toBe("Push 3 commits from main to https://github.com/org/repo.git (main)?");
  expect(describeDelivery({ kind: "deploy", environment: "staging" }, git))
    .toBe('Deploy main @ abcdef12 to the "staging" environment? Nothing is pushed.');
});

test("a pending push is approved only from the confirm dialog", async () => {
  renderPanel();
  expect(await screen.findByText(/Awaiting your approval: Push 3 commits/)).toBeInTheDocument();
  expect(api.approveDelivery).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Review…" }));
  const dialog = await screen.findByRole("dialog", { name: "Confirm delivery" });
  expect(dialog).toHaveTextContent("Push 3 commits from main to https://github.com/org/repo.git (main)?");
  await userEvent.click(screen.getByRole("button", { name: "Decide later" }));
  expect(api.approveDelivery).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Review…" }));
  await userEvent.click(await screen.findByRole("button", { name: "Yes, push" }));
  await waitFor(() => expect(api.approveDelivery).toHaveBeenCalledWith("r1", 7));
});
