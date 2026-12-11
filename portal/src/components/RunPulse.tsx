import { useEffect, useState, type CSSProperties } from "react";
import { clock } from "../format";
import type { Event } from "../types";

// What each station is doing, rotated while it runs. The last real event is shown under it.
const LINES: Record<string, string[]> = {
  Scout: ["Mapping the repository…", "Reading build files and the README…", "Finding where the code lives…"],
  Standards: ["Loading the Coditas engineering standards…", "Matching the rules to this stack…"],
  Analyst: ["Breaking the problem statement down…", "Writing acceptance criteria…", "Spotting what's ambiguous…"],
  Planner: ["Slicing the work into tasks…", "Ordering tasks by dependency…", "Sizing each task…"],
  Develop: ["Writing code and tests…", "Running the test suite…", "Fixing what the tests caught…"],
  Gate: ["Running build, lint and tests…", "Checking the quality gate…"],
  Review: ["Reviewing the diff line by line…", "Checking it against the standards…"],
  Merge: ["Merging the reviewed branch…", "Keeping main green…"],
  QA: ["Running the full suite on main…", "Checking the feature end to end…"],
  Deploy: ["Packaging the build…", "Shipping it…"],
  Report: ["Writing the run report…", "Adding up tokens, time and cost…"],
};
const GENERIC = ["Spinning up the factory…", "Agents are taking their stations…"];
const AWAITING = ["Listening for change requests…", "The feature is built: send a change and it's applied…"];

export function RunPulse({ station, awaiting, percent, task, latest }: {
  station: string; awaiting: boolean; percent: number; task: string | null; latest: Event | undefined;
}) {
  const lines = awaiting ? AWAITING : LINES[station] ?? GENERIC;
  const [i, setI] = useState(0);
  useEffect(() => {
    setI(0);
    const t = setInterval(() => setI((n) => n + 1), 3200);
    return () => clearInterval(t);
  }, [station, awaiting]);
  const pct = Math.max(0, Math.min(100, Math.round(percent)));
  return (
    <section className="pulse" aria-label="Factory at work">
      <div className="pulse-core" aria-hidden="true"><span /><span /><span /></div>
      <div className="pulse-body">
        <div className="pulse-kicker">{awaiting ? "Standing by" : station || "Starting"}</div>
        <p key={`${station}-${awaiting}-${i}`} className="pulse-line">{lines[i % lines.length]}</p>
        {task ? <p className="pulse-task">{task}</p> : null}
        {latest ? (
          <p key={latest.id} className="pulse-event">
            {latest.actor ? `${latest.actor}: ` : ""}{latest.summary || latest.type} · {clock(latest.ts)}
          </p>
        ) : null}
      </div>
      <div className="pulse-ring" style={{ "--p": pct } as CSSProperties} role="img" aria-label={`${pct}% complete`}>
        <span>{pct}%</span>
      </div>
    </section>
  );
}
