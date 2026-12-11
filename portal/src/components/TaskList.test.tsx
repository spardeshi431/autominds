import { render, screen } from "@testing-library/react";
import { TaskList } from "./TaskList";
import type { Task } from "../types";

const base: Task = {
  id: 1, title: "A", kind: null, goal: null, status: "done", attempts: 1, review_rounds: 1,
  model_key: null, branch: null, blocked_reason: null, merged_sha: null, pr_number: null, pr_url: null,
};

test("a PR link renders when the task has a pull request", () => {
  render(<TaskList tasks={[{ ...base, pr_number: 7, pr_url: "https://github.com/o/r/pull/7" }]} />);
  expect(screen.getByRole("link", { name: "PR #7" })).toHaveAttribute("href", "https://github.com/o/r/pull/7");
  expect(screen.getByRole("link", { name: "PR #7" })).toHaveAttribute("rel", "noopener noreferrer");
});

test("no PR link without a pull request", () => {
  render(<TaskList tasks={[base]} />);
  expect(screen.queryByRole("link")).toBeNull();
});

test("a non-https pr_url renders plain text, no link", () => {
  for (const url of ["javascript:alert(1)", "data:text/html,x"]) {
    const { unmount } = render(<TaskList tasks={[{ ...base, pr_number: 7, pr_url: url }]} />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText("PR #7")).toBeInTheDocument();
    unmount();
  }
});
