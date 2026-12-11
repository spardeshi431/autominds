import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { vi } from "vitest";
import type { RepoCompare, RepoRef, ReviewThread, RunStages } from "../types";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  getRepoRefs: vi.fn(), getReviewThreads: vi.fn(), getStages: vi.fn(), getRepoCompare: vi.fn(), getArtifact: vi.fn(),
}));
vi.mock("../useRunStream", () => ({ useRunStream: vi.fn() }));

import * as api from "../api";
import { useRunStream } from "../useRunStream";
import Changes from "./Changes";
import { DiffView } from "../components/DiffView";

const START = "a".repeat(40);
const MAIN = "b".repeat(40);
const refsMoved: RepoRef[] = [
  { name: START, kind: "start", sha: START, label: "Run start" },
  { name: "main", kind: "target", sha: MAIN, label: "Target (main)" },
  { name: "t/1", kind: "branch", sha: "c".repeat(40), label: "Task 1 branch", task_id: 1 },
];
const refsReview: RepoRef[] = [
  { name: START, kind: "start", sha: START, label: "Run start" },
  { name: "main", kind: "target", sha: START, label: "Target (main)" },
  { name: "t/1", kind: "branch", sha: "c".repeat(40), label: "Task 1 branch", task_id: 1 },
  { name: "t/2", kind: "branch", sha: "d".repeat(40), label: "Task 2 branch", task_id: 2 },
];
const stages: RunStages = {
  stations: [
    { name: "intake", task_id: null, status: "done", started_at: null, ended_at: null, artifacts: ["spec.json"] },
    { name: "deploy", task_id: 1, status: "skipped", started_at: null, ended_at: null, artifacts: [] },
  ],
  tasks: [
    { id: 1, title: "Add health", status: "done", branch: "t/1", base_sha: START, head_sha: "c".repeat(40),
      files: [{ path: "src/app.py", status: "M", additions: 3, deletions: 1 }], files_truncated: true },
    { id: 2, title: "No shas", status: "done", branch: null, base_sha: null, head_sha: null,
      files: [{ path: "docs.md", status: "A", additions: 1, deletions: 0 }], files_truncated: false },
  ],
};
const DIFF = "diff --git a/src/app.py b/src/app.py\nindex 1..2 100644\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1,3 +1,3 @@\n keep\n-old\n+new\n tail\n";
const compare: RepoCompare = {
  base: START, head: "main", truncated: false,
  files: [
    { path: "src/app.py", status: "M", additions: 3, deletions: 1 },
    { path: "gone.txt", status: "D", additions: 0, deletions: 2 },
    { path: "img.png", status: "A", additions: null, deletions: null },
  ],
};

function renderPage(path = "/runs/r1/changes") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes><Route path="/runs/:id/changes" element={<Changes />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(useRunStream).mockReturnValue({ events: [], metrics: null, connected: true });
  vi.mocked(api.getRepoRefs).mockResolvedValue(refsMoved);
  vi.mocked(api.getStages).mockResolvedValue(stages);
  vi.mocked(api.getRepoCompare).mockImplementation(async (_i, _b, _h, path) =>
    (path ? { ...compare, path, diff: DIFF } : compare));
  vi.mocked(api.getArtifact).mockResolvedValue('{"a":1}');
  vi.mocked(api.getReviewThreads).mockResolvedValue([]);
});

test("stations show name, task, status text (skipped muted) and artifacts", async () => {
  renderPage();
  const list = await screen.findByRole("list", { name: "Stations" });
  const items = await within(list).findAllByRole("listitem");
  expect(items[0]).toHaveTextContent("intake");
  expect(items[0]).toHaveTextContent("done");
  expect(within(items[0]).getByRole("button", { name: "spec.json" })).toBeInTheDocument();
  expect(items[1]).toHaveTextContent("deploy");
  expect(items[1]).toHaveTextContent("#1");
  const skipped = within(items[1]).getByText("skipped");
  expect(skipped).toHaveClass("muted");
});

test("artifact click shows pretty JSON and Close hides it", async () => {
  renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "spec.json" }));
  expect(api.getArtifact).toHaveBeenCalledWith("r1", "spec.json");
  const pre = await screen.findByTestId("artifact-text");
  expect(pre.textContent).toBe('{\n  "a": 1\n}');
  await userEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.queryByTestId("artifact-text")).toBeNull();
});

test("task card lists files with status word and +a −d; truncated note", async () => {
  renderPage();
  const card = (await screen.findByText(/#1 Add health/)).closest("article")!;
  expect(card).toHaveTextContent("done");
  expect(card).toHaveTextContent("t/1");
  const btn = within(card).getByRole("button", { name: /src\/app\.py/ });
  expect(btn).toHaveTextContent("modified");
  expect(btn).toHaveTextContent("+3 −1");
  expect(within(card).getByText("more files not shown")).toBeInTheDocument();
  // task without shas: plain text, not clickable
  const plain = screen.getByText(/#2 No shas/).closest("article")!;
  expect(within(plain).queryByRole("button")).toBeNull();
  expect(plain).toHaveTextContent("docs.md");
});

test("task file click compares base_sha..head_sha with path", async () => {
  renderPage();
  const card = (await screen.findByText(/#1 Add health/)).closest("article")!;
  await userEvent.click(within(card).getByRole("button", { name: /src\/app\.py/ }));
  await waitFor(() => expect(api.getRepoCompare).toHaveBeenCalledWith("r1", START, "c".repeat(40), "src/app.py"));
  expect((screen.getByLabelText("From") as HTMLSelectElement).value).toBe(START);
});

test("compare defaults to Start -> target when the target moved", async () => {
  renderPage();
  await waitFor(() => expect(api.getRepoCompare).toHaveBeenCalledWith("r1", START, "main", undefined));
  expect((screen.getByLabelText("From") as HTMLSelectElement).value).toBe(START);
  expect((screen.getByLabelText("To") as HTMLSelectElement).value).toBe("main");
});

test("compare defaults to Start -> top task branch when target equals start", async () => {
  vi.mocked(api.getRepoRefs).mockResolvedValue(refsReview);
  renderPage();
  await waitFor(() => expect(api.getRepoCompare).toHaveBeenCalledWith("r1", START, "t/2", undefined));
  expect((screen.getByLabelText("To") as HTMLSelectElement).value).toBe("t/2");
});

test("review mode defaults To the highest reviewed task branch, not a blocked one", async () => {
  vi.mocked(api.getRepoRefs).mockResolvedValue([
    refsReview[0], refsReview[1],
    { ...refsReview[2], status: "reviewed" },
    { ...refsReview[3], status: "blocked" },
  ]);
  renderPage();
  await waitFor(() => expect(api.getRepoCompare).toHaveBeenCalledWith("r1", START, "t/1", undefined));
  expect((screen.getByLabelText("To") as HTMLSelectElement).value).toBe("t/1");
});

test("a binary file in Compare shows a message instead of an empty diff", async () => {
  renderPage("/runs/r1/changes?path=img.png");
  expect(await screen.findByText("Binary file — no text diff.")).toBeInTheDocument();
  expect(api.getRepoCompare).not.toHaveBeenCalledWith("r1", START, "main", "img.png");
});

test("a diff without hunks shows the binary message", async () => {
  vi.mocked(api.getRepoCompare).mockImplementation(async (_i, _b, _h, path) =>
    (path ? { ...compare, path, diff: "diff --git a/x b/x\nBinary files differ\n" } : compare));
  renderPage("/runs/r1/changes?path=src/app.py");
  expect(await screen.findByText("Binary file — no text diff.")).toBeInTheDocument();
});

test.each([
  ["diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n", "Only the file mode changed — no text diff."],
  ["diff --git a/empty.txt b/empty.txt\nnew file mode 100644\nindex 0000000..e69de29\n", "New empty file — no text diff."],
  ["diff --git a/empty.txt b/empty.txt\ndeleted file mode 100644\nindex e69de29..0000000\n", "Empty file deleted — no text diff."],
  ["diff --git a/x b/x\nindex 1..2\n", "No text changes to show."],
])("a diff without hunks says what changed: %s", async (text, note) => {
  vi.mocked(api.getRepoCompare).mockImplementation(async (_i, _b, _h, path) =>
    (path ? { ...compare, path, diff: text } : compare));
  renderPage("/runs/r1/changes?path=src/app.py");
  expect(await screen.findByText(note)).toBeInTheDocument();
  expect(screen.queryByText("Binary file — no text diff.")).toBeNull();
});

test("equal From and To shows the notice and does not fetch", async () => {
  renderPage(`/runs/r1/changes?base=main&head=main`);
  expect(await screen.findByText("Pick two different points to compare.")).toBeInTheDocument();
  expect(api.getRepoCompare).not.toHaveBeenCalled();
});

test("changed files: status word, counts, binary, View file link (none for deleted), file click fetches diff", async () => {
  renderPage();
  const list = await screen.findByRole("list", { name: "Changed files" });
  const items = await within(list).findAllByRole("listitem");
  expect(items[0]).toHaveTextContent("modified");
  expect(items[0]).toHaveTextContent("+3 −1");
  expect(within(items[0]).getByRole("link", { name: "View file" })).toHaveAttribute("href", "/runs/r1/repo?ref=main&path=src%2Fapp.py");
  expect(within(items[1]).queryByRole("link")).toBeNull();
  expect(items[2]).toHaveTextContent("binary");
  await userEvent.click(within(items[0]).getByRole("button", { name: "src/app.py" }));
  await waitFor(() => expect(api.getRepoCompare).toHaveBeenCalledWith("r1", START, "main", "src/app.py"));
  expect(await screen.findByText("new")).toBeInTheDocument();
});

test("truncated compare list shows the notice", async () => {
  vi.mocked(api.getRepoCompare).mockResolvedValue({ ...compare, truncated: true });
  renderPage();
  expect(await screen.findByText("Showing the first 5 000 changed files.")).toBeInTheDocument();
});

test("DiffView: signs, classes, hidden labels, gutters from hunk header, header lines dropped", () => {
  const { container } = render(<DiffView diff={DIFF} truncated />);
  expect(container.textContent).not.toContain("diff --git");
  expect(container.textContent).not.toContain("+++ b/");
  expect(screen.getByText("@@ -1,3 +1,3 @@")).toBeInTheDocument();
  const rows = Array.from(container.querySelectorAll("tr.diff-row"));
  const cells = (r: Element) => Array.from(r.querySelectorAll("td")).map((c) => c.textContent);
  expect(rows.length).toBe(4);
  expect(cells(rows[0])).toEqual(["1", "1", " ", "keep"]);
  expect(rows[1]).toHaveClass("diff-del");
  expect(cells(rows[1])).toEqual(["2", "", "−removed", "old"]);
  expect(rows[2]).toHaveClass("diff-add");
  expect(cells(rows[2])).toEqual(["", "2", "+added", "new"]);
  expect(rows[2].querySelector(".sr-only")).toHaveTextContent("added");
  expect(cells(rows[3])).toEqual(["3", "3", " ", "tail"]);
  expect(screen.getByText("Diff truncated at 300 KB.")).toBeInTheDocument();
});

const THREADS: ReviewThread[] = [
  { id: 1, task_id: 1, attempt: 1, opened_round: 1, severity: "must", file: "src/app.py", line: 12, text: "Handle None", status: "resolved",
    gh_comment_id: 5, gh_thread_id: "T", gh_url: "https://github.com/o/r/pull/3#discussion_r5",
    replies: [
      { id: 1, author: "developer", round: 1, text: "Added a guard", status: "fixed", gh_url: null, ts: null },
      { id: 2, author: "reviewer", round: 2, text: "Looks good", status: null, gh_url: null, ts: null },
    ] },
  { id: 2, task_id: 1, attempt: 1, opened_round: 1, severity: "should", file: null, line: null, text: "Rename it", status: "wont_fix",
    gh_comment_id: null, gh_thread_id: null, gh_url: null,
    replies: [{ id: 3, author: "developer", round: 1, text: "Out of scope", status: "wont_fix", gh_url: null, ts: null }] },
  { id: 3, task_id: 1, attempt: 1, opened_round: 2, severity: "must", file: null, line: null, text: "Still broken", status: "open",
    gh_comment_id: null, gh_thread_id: null, gh_url: null,
    replies: [{ id: 4, author: "developer", round: 2, text: "Tried", status: "not_addressed", gh_url: null, ts: null }] },
];

test("review list shows status, severity, file:line, replies in order, GitHub link only when mirrored", async () => {
  vi.mocked(api.getReviewThreads).mockImplementation(async (_i, task) => (task === 1 ? THREADS : []));
  renderPage();
  const card = (await screen.findByText(/#1 Add health/)).closest("article")!;
  const list = await within(card).findByRole("list", { name: "Review" });
  const items = within(list).getAllByRole("listitem", { name: "" }).filter((li) => li.className.includes("review-thread"));
  expect(items).toHaveLength(3);
  expect(items[0]).toHaveTextContent("resolved");
  expect(items[0]).toHaveTextContent("must");
  expect(items[0]).toHaveTextContent("src/app.py:12");
  expect(items[0]).toHaveTextContent("Handle None");
  const t = items[0].textContent!;
  expect(t.indexOf("Developer · round 1: Added a guard")).toBeGreaterThan(-1);
  expect(t.indexOf("Reviewer · round 2: Looks good")).toBeGreaterThan(t.indexOf("Developer · round 1"));
  expect(items[0]).toHaveTextContent("fixed");
  expect(within(items[0]).getByRole("link", { name: "View on GitHub" })).toHaveAttribute("href", "https://github.com/o/r/pull/3#discussion_r5");
  expect(within(items[0]).getByRole("link", { name: "View on GitHub" })).toHaveAttribute("rel", "noopener noreferrer");
  expect(items[1]).toHaveTextContent("won't fix");
  expect(within(items[1]).queryByRole("link")).toBeNull();
  expect(items[2]).toHaveTextContent("open");
  expect(items[2]).toHaveTextContent("not yet");
  expect(api.getReviewThreads).toHaveBeenCalledWith("r1", 1);
});

test("review list empty state", async () => {
  renderPage();
  const card = (await screen.findByText(/#1 Add health/)).closest("article")!;
  expect(await within(card).findByText("No review comments yet.")).toBeInTheDocument();
});

test("a non-https gh_url renders no link", async () => {
  const bad = THREADS.map((t) => ({ ...t, gh_url: "javascript:alert(1)" }));
  vi.mocked(api.getReviewThreads).mockImplementation(async (_i, task) => (task === 1 ? bad : []));
  renderPage();
  const card = (await screen.findByText(/#1 Add health/)).closest("article")!;
  await within(card).findByRole("list", { name: "Review" });
  expect(within(card).queryByRole("link")).toBeNull();
});

test("review list shows a fetch error in an alert", async () => {
  vi.mocked(api.getReviewThreads).mockRejectedValue(new Error("boom"));
  renderPage();
  const card = (await screen.findByText(/#1 Add health/)).closest("article")!;
  expect(await within(card).findByRole("alert")).toHaveTextContent("boom");
});

test("a task event refetches only that task's review list", async () => {
  vi.mocked(useRunStream).mockReturnValue({
    events: [{ id: 1, ts: "t", type: "review.verdict", actor: null, summary: null, task_id: 1, payload: {} }],
    metrics: null, connected: true,
  });
  renderPage();
  const n = (task: number) => vi.mocked(api.getReviewThreads).mock.calls.filter((c) => c[1] === task).length;
  await waitFor(() => expect(n(1)).toBe(2), { timeout: 3000 });
  expect(n(2)).toBe(1);
});
