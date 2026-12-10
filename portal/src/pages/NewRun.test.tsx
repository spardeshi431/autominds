import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { vi } from "vitest";

vi.mock("../api", async (orig) => ({ ...(await orig<typeof import("../api")>()), createRun: vi.fn() }));
import * as api from "../api";
import NewRun from "./NewRun";

function renderPage() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/new"]}>
        <Routes>
          <Route path="/new" element={<NewRun />} />
          <Route path="/runs/:id" element={<div>floor of run</div>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}
beforeEach(() => vi.resetAllMocks());

test("empty repo toggle disables the URL field; times start empty", () => {
  renderPage();
  expect(screen.getByLabelText("Freeze time")).toHaveValue("");
  expect(screen.getByLabelText("Checkpoint time")).toHaveValue("");
  expect(screen.getByLabelText("Target branch")).toHaveValue("main");
  const url = screen.getByLabelText("Repository URL");
  expect(url).toBeEnabled();
  return userEvent.click(screen.getByLabelText("Empty repo")).then(() => expect(url).toBeDisabled());
});

test("validates problem, repo choice and time format", async () => {
  renderPage();
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  expect(await screen.findByText("Problem statement is required")).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Problem statement"), "Build X");
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  expect(await screen.findByText("Give a repository URL or tick Empty repo")).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Repository URL"), "https://git.example/x.git");
  await userEvent.type(screen.getByLabelText("Freeze time"), "3pm");
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  expect(await screen.findByText("Freeze time must be HH:MM")).toBeInTheDocument();
  expect(api.createRun).not.toHaveBeenCalled();
});

test("submits multipart, omits empty times, navigates to the floor", async () => {
  vi.mocked(api.createRun).mockResolvedValue({ run_id: "abc" });
  renderPage();
  await userEvent.type(screen.getByLabelText("Problem statement"), "Build X");
  await userEvent.click(screen.getByLabelText("Empty repo"));
  await userEvent.upload(screen.getByLabelText("Standards and skills files"),
    new File(["rules"], "std.md", { type: "text/markdown" }));
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  await waitFor(() => expect(api.createRun).toHaveBeenCalled());
  const form = vi.mocked(api.createRun).mock.calls[0][0];
  expect(form.get("problem")).toBe("Build X");
  expect(form.get("empty")).toBe("true");
  expect(form.get("target_branch")).toBe("main");
  expect(form.has("freeze_at")).toBe(false);
  expect(form.has("checkpoint_at")).toBe(false);
  expect(form.getAll("standards")).toHaveLength(1);
  expect(await screen.findByText("floor of run")).toBeInTheDocument();
});

test("shows the server 422 detail inline", async () => {
  vi.mocked(api.createRun).mockRejectedValue(new api.ApiError(422, "bad repo"));
  renderPage();
  await userEvent.type(screen.getByLabelText("Problem statement"), "Build X");
  await userEvent.click(screen.getByLabelText("Empty repo"));
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  expect(await screen.findByText("bad repo")).toBeInTheDocument();
});

test("a .md upload fills the problem textarea", async () => {
  renderPage();
  await userEvent.upload(screen.getByLabelText("Upload problem (.md or .txt)"),
    new File(["# From file"], "p.md", { type: "text/markdown" }));
  await waitFor(() => expect(screen.getByLabelText("Problem statement")).toHaveValue("# From file"));
});

async function submitWith(setup: () => Promise<void>) {
  vi.mocked(api.createRun).mockResolvedValue({ run_id: "abc" });
  renderPage();
  await userEvent.type(screen.getByLabelText("Problem statement"), "Build X");
  await userEvent.click(screen.getByLabelText("Empty repo"));
  await setup();
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  await waitFor(() => expect(api.createRun).toHaveBeenCalled());
  return vi.mocked(api.createRun).mock.calls[0][0];
}

test("defaults send none of the pipeline fields", async () => {
  const form = await submitWith(async () => {});
  for (const k of ["stop_after", "push", "deploy", "final_qa"]) expect(form.has(k)).toBe(false);
});

test("toggles send push/final_qa/deploy=false and stop_after", async () => {
  const form = await submitWith(async () => {
    await userEvent.selectOptions(screen.getByLabelText("Run until"), "full");
    await userEvent.click(screen.getByLabelText("Push to remote"));
    await userEvent.click(screen.getByLabelText("Final QA"));
    await userEvent.click(screen.getByLabelText("Deploy"));
  });
  expect(form.get("push")).toBe("false");
  expect(form.get("final_qa")).toBe("false");
  expect(form.get("deploy")).toBe("false");
  expect(form.has("stop_after")).toBe(false);
});

test("Run until lists options in order", () => {
  renderPage();
  const labels = Array.from(screen.getByLabelText("Run until").querySelectorAll("option")).map((o) => o.textContent);
  expect(labels).toEqual(["Spec only", "Plan", "Review — no merge", "Merge — no QA or deploy", "Everything"]);
});

test("Run until sends stop_after", async () => {
  const form = await submitWith(async () => {
    await userEvent.selectOptions(screen.getByLabelText("Run until"), "review");
  });
  expect(form.get("stop_after")).toBe("review");
});

test("Merge sends stop_after=merge and disables only Final QA and Deploy", async () => {
  const form = await submitWith(async () => {
    await userEvent.selectOptions(screen.getByLabelText("Run until"), "merge");
    expect(screen.getByLabelText("Push to remote")).toBeEnabled();
    expect(screen.getByLabelText("Final QA")).toBeDisabled();
    expect(screen.getByLabelText("Deploy")).toBeDisabled();
  });
  expect(form.get("stop_after")).toBe("merge");
});

test("Run until disables the options it excludes", async () => {
  renderPage();
  const sel = screen.getByLabelText("Run until");
  await userEvent.selectOptions(sel, "review");
  for (const n of ["Push to remote", "Final QA", "Deploy"]) expect(screen.getByLabelText(n)).toBeDisabled();
  expect(screen.getByText("This run stops before merging.")).toBeInTheDocument();
  await userEvent.selectOptions(sel, "merge");
  expect(screen.getByLabelText("Push to remote")).toBeEnabled();
  expect(screen.getByLabelText("Final QA")).toBeDisabled();
  expect(screen.getByLabelText("Deploy")).toBeDisabled();
  await userEvent.selectOptions(sel, "full");
  expect(screen.getByLabelText("Deploy")).toBeEnabled();
});
