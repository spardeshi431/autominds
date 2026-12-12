import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { vi } from "vitest";
import type { RepoFile, RepoRef, RepoTree } from "../types";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  getRepoRefs: vi.fn(), getRepoTree: vi.fn(), getRepoFile: vi.fn(),
}));
vi.mock("../useRunStream", () => ({ useRunStream: vi.fn() }));

import * as api from "../api";
import { useRunStream } from "../useRunStream";
import Repo from "./Repo";
import { RefSelect } from "../components/RefSelect";
import { FileTree } from "../components/FileTree";
import { FileViewer } from "../components/FileViewer";

const SHA = "a".repeat(40);
const refs: RepoRef[] = [
  { name: "c1", kind: "commit", sha: "1111111" + "0".repeat(33), label: "Before Task 1", task_id: 1, title: "Add health" },
  { name: "autominds/task-1", kind: "branch", sha: "2222222" + "0".repeat(33), label: "Task 1 branch", task_id: 1, title: "Add health" },
  { name: SHA, kind: "start", sha: SHA, label: "Run start" },
  { name: "main", kind: "target", sha: "3333333" + "0".repeat(33), label: "Target (main)" },
];
const tree: RepoTree = {
  ref: "main", sha: "3333333", truncated: false,
  entries: [{ path: "README.md", size: 12 }, { path: "src/app.py", size: 300 }, { path: "src/util/x.py", size: 5 }],
};
const file: RepoFile = { ref: "main", path: "src/app.py", size: 300, binary: false, text: "one\ntwo\nthree", truncated: false };

function renderPage(path = "/runs/r1/repo") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes><Route path="/runs/:id/repo" element={<Repo />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(useRunStream).mockReturnValue({ events: [], metrics: null, connected: true });
  vi.mocked(api.getRepoRefs).mockResolvedValue(refs);
  vi.mocked(api.getRepoTree).mockResolvedValue(tree);
  vi.mocked(api.getRepoFile).mockResolvedValue(file);
});

test("RefSelect groups branches and snapshots with labels, titles and short shas", () => {
  render(<RefSelect label="From" refs={refs} value="main" onChange={() => {}} />);
  const select = screen.getByLabelText("From");
  const groups = Array.from(select.querySelectorAll("optgroup"));
  expect(groups.map((g) => g.label)).toEqual(["Branches", "Snapshots"]);
  expect(Array.from(groups[0].querySelectorAll("option")).map((o) => o.textContent)).toEqual([
    `Target (main) · 3333333`, `Task 1 branch — Add health · 2222222`,
  ]);
  expect(Array.from(groups[1].querySelectorAll("option")).map((o) => o.textContent)).toEqual([
    `Run start · aaaaaaa`, `Before Task 1 — Add health · 1111111`,
  ]);
  expect((select as HTMLSelectElement).value).toBe("main");
});

test("default ref is the target and the tree is requested for it", async () => {
  renderPage();
  const select = await screen.findByLabelText("Branch or commit");
  await waitFor(() => expect(api.getRepoTree).toHaveBeenCalledWith("r1", "main"));
  expect((select as HTMLSelectElement).value).toBe("main");
});

test("no refs shows the empty notice; a 404 from refs is not an error", async () => {
  vi.mocked(api.getRepoRefs).mockRejectedValue(new api.ApiError(404, "the run has no repository yet"));
  renderPage();
  expect(await screen.findByText("This run has no repository to show yet.")).toBeInTheDocument();
  expect(screen.queryByRole("alert")).toBeNull();
});

test("selecting a file loads it and keeps ref and path in the URL state", async () => {
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: /^src/ }));
  await userEvent.click(await screen.findByRole("button", { name: /app\.py/ }));
  await waitFor(() => expect(api.getRepoFile).toHaveBeenCalledWith("r1", "main", "src/app.py"));
  expect(await screen.findByText("three")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /app\.py/ })).toHaveAttribute("aria-current", "true");
});

test("a 504 shows the friendly message", async () => {
  vi.mocked(api.getRepoTree).mockRejectedValue(new api.ApiError(504, "timeout"));
  renderPage();
  expect(await screen.findByRole("alert")).toHaveTextContent("Git took too long — try again.");
});

test("FileTree: folders first, collapsed, expand on click; truncated notice", async () => {
  render(<FileTree entries={tree.entries} truncated selected={null} onSelect={() => {}} />);
  const buttons = screen.getAllByRole("button");
  expect(buttons[0]).toHaveTextContent("src");
  expect(buttons[1]).toHaveTextContent("README.md");
  expect(buttons[1]).toHaveTextContent("12");
  const folder = screen.getByRole("button", { name: /^src/ });
  expect(folder).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByText("app.py")).toBeNull();
  await userEvent.click(folder);
  expect(folder).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByRole("button", { name: /app\.py/ })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /^util/ })).toBeInTheDocument();
  expect(screen.getByText("Showing the first 5 000 files.")).toBeInTheDocument();
});

test("FileViewer: line numbers, binary and truncated notices, empty state", () => {
  const { container, rerender } = render(<FileViewer file={file} />);
  expect(Array.from(container.querySelectorAll(".code-ln")).map((n) => n.textContent)).toEqual(["1", "2", "3"]);
  expect(screen.getByText("src/app.py")).toBeInTheDocument();
  rerender(<FileViewer file={{ ...file, binary: true, text: null, size: 2048 }} />);
  expect(screen.getByText("Binary file — not shown (2048 bytes).")).toBeInTheDocument();
  rerender(<FileViewer file={{ ...file, truncated: true }} />);
  expect(screen.getByText("Showing the first 200 KB of this file.")).toBeInTheDocument();
  rerender(<FileViewer file={null} />);
  expect(screen.getByText("Pick a file to view it.")).toBeInTheDocument();
  expect(within(document.body).queryByText("three")).toBeNull();
});
