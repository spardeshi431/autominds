import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { vi } from "vitest";
import { Controls } from "./Controls";
import type { StopPending } from "../types";

vi.mock("../api", async (orig) => ({ ...(await orig<typeof import("../api")>()), control: vi.fn() }));

import * as api from "../api";

const renderControls = (stopPending: StopPending) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Controls runId="r1" status="running" stopPending={stopPending} />
    </QueryClientProvider>,
  );

beforeEach(() => { vi.resetAllMocks(); });

test("a pending abort shows 'Aborting…' and disables Pause and Abort", () => {
  renderControls("abort");
  expect(screen.getByText("Aborting… stopping the current step")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Pause" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Abort" })).toBeDisabled();
});

test("a pending pause shows 'Pausing…', disables Pause and keeps Abort for an upgrade", () => {
  renderControls("pause");
  expect(screen.getByText("Pausing… after the current step")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Pause" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Abort" })).toBeEnabled();
});

test("nothing pending: no stopping note, Pause and Abort enabled", () => {
  renderControls(null);
  expect(screen.queryByText(/Aborting…|Pausing…/)).toBeNull();
  expect(screen.getByRole("button", { name: "Pause" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Abort" })).toBeEnabled();
});

test("Confirm abort cannot be sent twice while the request is in flight", async () => {
  vi.mocked(api.control).mockReturnValue(new Promise(() => {}));
  renderControls(null);
  await userEvent.click(screen.getByRole("button", { name: "Abort" }));
  await userEvent.click(screen.getByRole("button", { name: "Confirm abort" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Confirm abort" })).toBeDisabled());
  expect(api.control).toHaveBeenCalledTimes(1);
});
