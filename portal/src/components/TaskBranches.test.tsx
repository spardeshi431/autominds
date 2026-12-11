import { render, screen, within } from "@testing-library/react";
import { TaskBranches } from "./TaskBranches";
import type { Station, Task } from "../types";

let n = 0;
const st = (name: string, task_id: number | null, status = "done"): Station =>
  ({ id: ++n, name, task_id, status, started_at: null, ended_at: null, detail: null });
const task = (id: number, status: string, title = `task ${id}`): Task =>
  ({ id, title, kind: null, goal: null, status, attempts: 1, review_rounds: 0, model_key: null,
    branch: `autominds/task-${id}`, blocked_reason: null, merged_sha: null, pr_number: null, pr_url: null });

const lane = (title: RegExp) => screen.getByText(title).closest("li")!;
const steps = (li: HTMLElement) => [...li.querySelectorAll(".br-step")].map((e) => e.textContent);

test("one branch per task with every pass it made, in order, and a round marker on the second", () => {
  const stations = [
    st("scout", null), st("planner", null),
    st("developer", 1), st("gate", 1), st("reviewer", 1), st("merge", 1),
    st("developer", 2), st("gate", 2), st("reviewer", 2), st("developer", 2), st("gate", 2, "running"),
    st("final_qa", null, "superseded"),
  ];
  render(<TaskBranches stations={stations} tasks={[task(1, "merged"), task(2, "running"), task(3, "pending")]} />);
  expect(steps(lane(/#1 task 1/))).toEqual(["Develop", "Gate", "Review", "Merge"]);
  expect(within(lane(/#1 task 1/)).getByText("merged")).toBeInTheDocument();
  const two = lane(/#2 task 2/);
  expect(steps(two)).toEqual(["Develop", "Gate", "Review", "Develop", "Gate"]);
  expect(within(two).getByText("round 2")).toBeInTheDocument();
  expect(two).toHaveClass("is-live");
  expect(steps(lane(/#3 task 3/))).toEqual(["queued"]);
  expect(screen.getByText("1 of 3 merged")).toBeInTheDocument();
  expect(screen.getByText("QA · Deploy · Report")).toBeInTheDocument(); // a superseded QA is not shown as run
});

test("nothing before the planner has made tasks", () => {
  const { container } = render(<TaskBranches stations={[st("scout", null)]} tasks={[]} />);
  expect(container).toBeEmptyDOMElement();
});
