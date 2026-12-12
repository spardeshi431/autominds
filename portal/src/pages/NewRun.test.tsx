import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { vi } from "vitest";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  createRun: vi.fn(), getGithubStatus: vi.fn(), githubDisconnect: vi.fn(), getGithubRepos: vi.fn(),
  lookupGithubRepo: vi.fn(), getGithubBranches: vi.fn(), forkGithubRepo: vi.fn(),
  githubDeviceStart: vi.fn(), githubDevicePoll: vi.fn(), githubConnectToken: vi.fn(),
  getEnvironments: vi.fn(async () => [{ name: "local", kind: "local", description: "this machine", url: null, health_url: null, can_stop: true }]),
}));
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
const OFF = { connected: false, login: null, avatar_url: null, source: null, client_id_set: false };
const ON = { connected: true, login: "octo", avatar_url: null, source: "token", client_id_set: false };
const MINE = { full_name: "octo/app", default_branch: "main", private: false, can_push: true };
const THEIRS = { full_name: "acme/lib", default_branch: "dev", private: true, can_push: false };
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.getGithubStatus).mockResolvedValue(OFF);
  vi.mocked(api.getGithubRepos).mockResolvedValue([MINE, THEIRS]);
  vi.mocked(api.getGithubBranches).mockResolvedValue(["main", "dev", "x"]);
});

test("Empty repo hides the URL field; times start empty", async () => {
  renderPage();
  expect(screen.getByLabelText("Freeze time")).toHaveValue("");
  expect(screen.getByLabelText("Checkpoint time")).toHaveValue("");
  expect(screen.getByLabelText("Target branch")).toHaveValue("main");
  expect(screen.getByLabelText("Repository URL")).toBeEnabled();
  await userEvent.click(screen.getByLabelText("Empty repo"));
  expect(screen.queryByLabelText("Repository URL")).not.toBeInTheDocument();
});

test("validates problem, repo choice and time format", async () => {
  renderPage();
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  expect(await screen.findByText("Problem statement is required")).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Problem statement"), "Build X");
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  expect(await screen.findByText("Give a repository URL")).toBeInTheDocument();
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
    await userEvent.click(screen.getByLabelText("Push task branches (for GitHub review)"));
    await userEvent.click(screen.getByLabelText("Final QA"));
    await userEvent.click(screen.getByLabelText("Smoke run (start the app, check it, stop it)"));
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
    expect(screen.getByLabelText("Push task branches (for GitHub review)")).toBeEnabled();
    expect(screen.getByLabelText("Final QA")).toBeDisabled();
    expect(screen.getByLabelText("Smoke run (start the app, check it, stop it)")).toBeDisabled();
  });
  expect(form.get("stop_after")).toBe("merge");
});

test("Run until disables the options it excludes", async () => {
  renderPage();
  const sel = screen.getByLabelText("Run until");
  await userEvent.selectOptions(sel, "review");
  for (const n of ["Push task branches (for GitHub review)", "Final QA", "Smoke run (start the app, check it, stop it)"]) expect(screen.getByLabelText(n)).toBeDisabled();
  expect(screen.getByText("This run stops before merging.")).toBeInTheDocument();
  await userEvent.selectOptions(sel, "merge");
  expect(screen.getByLabelText("Push task branches (for GitHub review)")).toBeEnabled();
  expect(screen.getByLabelText("Final QA")).toBeDisabled();
  expect(screen.getByLabelText("Smoke run (start the app, check it, stop it)")).toBeDisabled();
  await userEvent.selectOptions(sel, "full");
  expect(screen.getByLabelText("Smoke run (start the app, check it, stop it)")).toBeEnabled();
});

// ---- GitHub source

async function connectedPage() {
  vi.mocked(api.getGithubStatus).mockResolvedValue(ON);
  renderPage();
  await screen.findByText("Connected as @octo");
}
async function pickRepo(name: string) {
  const box = screen.getByRole("combobox", { name: "Repository" });
  await userEvent.click(box);
  await userEvent.click(await screen.findByRole("option", { name: new RegExp(name) }));
}

test("source radios: Paste URL by default when not connected, GitHub when connected", async () => {
  renderPage();
  await waitFor(() => expect(screen.getByLabelText("Paste URL")).toBeChecked());
  expect(screen.getByLabelText("GitHub")).not.toBeChecked();
  expect(screen.getByLabelText("Empty repo")).not.toBeChecked();
  await userEvent.click(screen.getByLabelText("GitHub"));
  expect(screen.getByRole("button", { name: "Connect with GitHub" })).toBeInTheDocument();
});

test("connected: GitHub is the default and Disconnect works", async () => {
  await connectedPage();
  expect(screen.getByLabelText("GitHub")).toBeChecked();
  vi.mocked(api.githubDisconnect).mockResolvedValue(undefined);
  vi.mocked(api.getGithubStatus).mockResolvedValue(OFF);
  await userEvent.click(screen.getByRole("button", { name: "Disconnect" }));
  expect(await screen.findByRole("button", { name: "Connect with GitHub" })).toBeInTheDocument();
});

test("repo filter, branch defaults to default_branch", async () => {
  await connectedPage();
  const box = screen.getByRole("combobox", { name: "Repository" });
  await userEvent.type(box, "acme");
  await screen.findByRole("option", { name: /acme\/lib/ });
  expect(within(screen.getByRole("listbox")).getAllByRole("option")).toHaveLength(1);
  await userEvent.click(screen.getByRole("option", { name: /acme\/lib/ }));
  await waitFor(() => expect(screen.getByLabelText("Branch")).toHaveValue("dev"));
  expect(screen.getByText("You can't push to acme/lib.")).toBeInTheDocument();
});

test("Enter looks up owner/repo and a URL", async () => {
  await connectedPage();
  vi.mocked(api.lookupGithubRepo).mockResolvedValue({ ...MINE, full_name: "zed/tool" });
  const box = screen.getByRole("combobox", { name: "Repository" });
  await userEvent.type(box, "https://github.com/zed/tool.git{Enter}");
  await waitFor(() => expect(api.lookupGithubRepo).toHaveBeenCalledWith("zed/tool"));
  expect(box).toHaveValue("zed/tool");
});

test("picker: empty account and lookup 404 (test_picker_empty_and_errors)", async () => {
  vi.mocked(api.getGithubRepos).mockResolvedValue([]);
  await connectedPage();
  const box = screen.getByRole("combobox", { name: "Repository" });
  await userEvent.click(box);
  expect(await screen.findByText("No repositories found")).toBeInTheDocument();
  vi.mocked(api.lookupGithubRepo).mockRejectedValue(new api.ApiError(404, "repo not found or not visible to this account"));
  await userEvent.type(box, "no/such{Enter}");
  expect(await screen.findByRole("alert")).toHaveTextContent("repo not found or not visible to this account");
});

test("fork: Forking…, then the fork is selected", async () => {
  await connectedPage();
  await pickRepo("acme/lib");
  let done!: (v: { full_name: string; default_branch: string; ready: boolean }) => void;
  vi.mocked(api.forkGithubRepo).mockReturnValue(new Promise((r) => { done = r; }));
  await userEvent.click(screen.getByRole("button", { name: "Fork to my account" }));
  expect(await screen.findByRole("button", { name: "Forking…" })).toBeDisabled();
  done({ full_name: "octo/lib", default_branch: "dev", ready: true });
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("octo/lib"));
  expect(screen.queryByText(/You can't push/)).not.toBeInTheDocument();
});

test("fork not ready shows the wait message and keeps the repo", async () => {
  await connectedPage();
  await pickRepo("acme/lib");
  vi.mocked(api.forkGithubRepo).mockResolvedValue({ full_name: "octo/lib", default_branch: "dev", ready: false });
  await userEvent.click(screen.getByRole("button", { name: "Fork to my account" }));
  expect(await screen.findByText("GitHub is still creating the fork — try again in a minute.")).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("acme/lib");
});

const REVIEW = "Review on GitHub (pull requests)";

test("review checkbox: disabled with a reason until a repo is picked, then checked", async () => {
  await connectedPage();
  expect(screen.getByLabelText(REVIEW)).toBeDisabled();
  expect(screen.getByText("Pick a repository from GitHub to review on pull requests")).toBeInTheDocument();
  await pickRepo("octo/app");
  expect(screen.getByLabelText(REVIEW)).toBeEnabled();
  expect(screen.getByLabelText(REVIEW)).toBeChecked();
  await userEvent.click(screen.getByLabelText("Push task branches (for GitHub review)"));
  expect(screen.getByLabelText(REVIEW)).toBeDisabled();
  expect(screen.getByText("Turn on Push task branches to review on GitHub")).toBeInTheDocument();
  await userEvent.click(screen.getByLabelText("Push task branches (for GitHub review)"));
  await userEvent.selectOptions(screen.getByLabelText("Run until"), "plan");
  expect(screen.getByLabelText(REVIEW)).toBeDisabled();
  expect(screen.getByText("Not available when the run stops before development")).toBeInTheDocument();
});

test("review mode defaults the checkbox off with a hint", async () => {
  await connectedPage();
  await pickRepo("octo/app");
  await userEvent.selectOptions(screen.getByLabelText("Run until"), "review");
  expect(screen.getByLabelText(REVIEW)).toBeEnabled();
  expect(screen.getByLabelText(REVIEW)).not.toBeChecked();
  expect(screen.getByText("pushes each task's branch and opens stacked PRs; the target branch is never touched")).toBeInTheDocument();
  await userEvent.click(screen.getByLabelText(REVIEW));
  expect(screen.getByLabelText(REVIEW)).toBeChecked();
});

test("GitHub submit sends github_repo, target_branch and github_review", async () => {
  vi.mocked(api.createRun).mockResolvedValue({ run_id: "abc" });
  await connectedPage();
  await userEvent.type(screen.getByLabelText("Problem statement"), "Build X");
  await pickRepo("octo/app");
  await waitFor(() => expect(screen.getByLabelText("Branch")).toHaveValue("main"));
  await userEvent.selectOptions(screen.getByLabelText("Branch"), "x");
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  await waitFor(() => expect(api.createRun).toHaveBeenCalled());
  const form = vi.mocked(api.createRun).mock.calls[0][0];
  expect(form.get("github_repo")).toBe("octo/app");
  expect(form.get("target_branch")).toBe("x");
  expect(form.get("github_review")).toBe("true");
  expect(form.has("repo_url")).toBe(false);
  expect(form.has("empty")).toBe(false);
});

test("GitHub submit without review omits github_review; no repo is rejected", async () => {
  vi.mocked(api.createRun).mockResolvedValue({ run_id: "abc" });
  await connectedPage();
  await userEvent.type(screen.getByLabelText("Problem statement"), "Build X");
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  expect(await screen.findByText("Pick a repository from GitHub")).toBeInTheDocument();
  await pickRepo("octo/app");
  await userEvent.click(screen.getByLabelText(REVIEW));
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  await waitFor(() => expect(api.createRun).toHaveBeenCalled());
  expect(vi.mocked(api.createRun).mock.calls[0][0].has("github_review")).toBe(false);
});

// ---- fix round 1

test("token submit in the dialog does not submit the New Run form", async () => {
  const err = vi.spyOn(console, "error").mockImplementation(() => {});
  renderPage();
  await userEvent.click(await screen.findByLabelText("GitHub"));
  await userEvent.click(screen.getByRole("button", { name: "Connect with GitHub" }));
  vi.mocked(api.githubConnectToken).mockResolvedValue(ON);
  await userEvent.type(screen.getByLabelText("GitHub token"), "t0k{Enter}");
  await waitFor(() => expect(api.githubConnectToken).toHaveBeenCalledWith("t0k"));
  expect(api.createRun).not.toHaveBeenCalled();
  expect(screen.queryByText("Problem statement is required")).not.toBeInTheDocument();
  expect(err.mock.calls.flat().join(" ")).not.toMatch(/validateDOMNesting|cannot be a descendant/);
  err.mockRestore();
});

test("Escape closes the dialog and focus returns to the Connect button", async () => {
  renderPage();
  await userEvent.click(await screen.findByLabelText("GitHub"));
  const opener = screen.getByRole("button", { name: "Connect with GitHub" });
  await userEvent.click(opener);
  expect(screen.getByRole("dialog")).toContainElement(document.activeElement as HTMLElement);
  await userEvent.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(opener).toHaveFocus();
});

test("closing the dialog refetches the GitHub status", async () => {
  renderPage();
  await userEvent.click(await screen.findByLabelText("GitHub"));
  await userEvent.click(screen.getByRole("button", { name: "Connect with GitHub" }));
  const before = vi.mocked(api.getGithubStatus).mock.calls.length;
  await userEvent.keyboard("{Escape}");
  await waitFor(() => expect(vi.mocked(api.getGithubStatus).mock.calls.length).toBeGreaterThan(before));
});

test("the source default waits for the status instead of flipping", async () => {
  let done!: (v: typeof ON) => void;
  vi.mocked(api.getGithubStatus).mockReturnValue(new Promise((r) => { done = r; }));
  renderPage();
  expect(screen.getByLabelText("Paste URL")).not.toBeChecked();
  expect(screen.getByLabelText("GitHub")).not.toBeChecked();
  done(ON);
  await waitFor(() => expect(screen.getByLabelText("GitHub")).toBeChecked());
  expect(screen.getByLabelText("Paste URL")).not.toBeChecked();
});

test("Review mode: Push unchecked earlier no longer blocks review; push is not sent", async () => {
  vi.mocked(api.createRun).mockResolvedValue({ run_id: "abc" });
  await connectedPage();
  await userEvent.type(screen.getByLabelText("Problem statement"), "Build X");
  await pickRepo("octo/app");
  await userEvent.click(screen.getByLabelText("Push task branches (for GitHub review)"));
  await userEvent.selectOptions(screen.getByLabelText("Run until"), "review");
  expect(screen.getByLabelText(REVIEW)).toBeEnabled();
  await userEvent.click(screen.getByLabelText(REVIEW));
  await userEvent.click(screen.getByRole("button", { name: "Start run" }));
  await waitFor(() => expect(api.createRun).toHaveBeenCalled());
  const form = vi.mocked(api.createRun).mock.calls[0][0];
  expect(form.has("push")).toBe(false);
  expect(form.get("github_review")).toBe("true");
});

test("toggles excluded by Run until are never sent", async () => {
  const form = await submitWith(async () => {
    await userEvent.click(screen.getByLabelText("Final QA"));
    await userEvent.click(screen.getByLabelText("Smoke run (start the app, check it, stop it)"));
    await userEvent.selectOptions(screen.getByLabelText("Run until"), "merge");
  });
  expect(form.get("stop_after")).toBe("merge");
  expect(form.has("final_qa")).toBe(false);
  expect(form.has("deploy")).toBe(false);
});
