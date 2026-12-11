import { Fragment, type CSSProperties } from "react";
import type { Station, Task } from "../types";

const LABEL: Record<string, string> = {
  scout: "Scout", standards: "Standards", analyst: "Analyst", planner: "Planner",
  developer: "Develop", gate: "Gate", reviewer: "Review", merge: "Merge",
  final_qa: "QA", final_qa_recheck: "QA recheck", deploy: "Deploy", report: "Report",
};
const START = ["scout", "standards", "analyst", "planner"];
const FINISH = ["final_qa", "final_qa_recheck", "deploy", "report"];
const LANE_COLOURS = 8; // --series-1 … --series-8

const label = (name: string) => LABEL[name] ?? name;
const state = (s: string | null) => s ?? "pending";

/** The latest row of each shared station, in pipeline order (a superseded run of it is ignored). */
function shared(stations: Station[], names: string[]): Station[] {
  const latest = new Map<string, Station>();
  for (const s of stations) {
    if (s.task_id == null && names.includes(s.name) && s.status !== "superseded") latest.set(s.name, s);
  }
  return names.flatMap((n) => (latest.has(n) ? [latest.get(n)!] : []));
}

function Step({ s }: { s: Station }) {
  return <span className={`br-step st-${state(s.status)}`} title={`${label(s.name)}: ${state(s.status)}`}>{label(s.name)}</span>;
}

function Lane({ task, steps, index }: { task: Task; steps: Station[]; index: number }) {
  const live = steps.some((s) => s.status === "running");
  const merged = task.status === "merged" || steps.some((s) => s.name === "merge" && s.status === "done");
  const blocked = task.status === "blocked" || task.status === "failed";
  let round = 0;
  return (
    <li className={`br-lane${live ? " is-live" : ""}${merged ? " is-merged" : ""}${blocked ? " is-blocked" : ""}${steps.length === 0 ? " is-queued" : ""}`}
      style={{ "--lane": `var(--series-${(index % LANE_COLOURS) + 1})` } as CSSProperties}>
      <div className="br-label">
        <strong title={task.title ?? undefined}>{`#${task.id} ${task.title ?? ""}`.trim()}</strong>
        {task.branch ? <code>{task.branch}</code> : null}
      </div>
      <div className="br-steps">
        {steps.length === 0 ? <span className="br-step st-queued">queued</span> : steps.map((s) => {
          const again = s.name === "developer" && round++ > 0; // a second pass: review or gate sent it back
          return (
            <Fragment key={s.id}>
              {again ? <span className="br-round">{`round ${round}`}</span> : null}
              <Step s={s} />
            </Fragment>
          );
        })}
        {merged ? <span className="br-end br-merged">merged</span> : null}
        {blocked ? <span className="br-end br-blocked">{task.status}</span> : null}
      </div>
    </li>
  );
}

/** The pipeline drawn as a git graph: shared stations, one branch per task (every pass it made),
 *  then the shared finish. Nothing until the planner has made tasks. */
export function TaskBranches({ stations, tasks }: { stations: Station[]; tasks: Task[] }) {
  if (tasks.length === 0) return null;
  const start = shared(stations, START);
  const finish = shared(stations, FINISH);
  const merged = tasks.filter((t) => t.status === "merged").length;
  return (
    <section className="card branches" aria-label="Task branches">
      <div className="br-head">
        <h3>Task branches</h3>
        <span className="muted">{`${merged} of ${tasks.length} merged`}</span>
      </div>
      <div className="br-graph">
        <div className="br-trunk">
          <span className="br-trunk-label">main</span>
          {start.map((s) => <Step key={s.id} s={s} />)}
        </div>
        <ol className="br-lanes">
          {tasks.map((t, i) => <Lane key={t.id} task={t} index={i} steps={stations.filter((s) => s.task_id === t.id)} />)}
        </ol>
        <div className="br-trunk br-finish">
          <span className="br-trunk-label">main</span>
          {finish.length ? finish.map((s) => <Step key={s.id} s={s} />) : <span className="br-step st-queued">QA · Deploy · Report</span>}
        </div>
      </div>
    </section>
  );
}
