import { useEffect, useRef } from "react";
import { useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { getRun } from "../api";
import { useRunStream } from "../useRunStream";
import { useStreamInvalidation } from "../useStreamInvalidation";
import { clock, compact, dash, hms, money } from "../format";
import { Tile } from "../components/Tile";
import DeliveryPanel from "../components/DeliveryPanel";
import { Badge } from "../components/Badge";
import { StationStrip } from "../components/StationStrip";
import { TaskList } from "../components/TaskList";
import { QuestionBanner } from "../components/QuestionBanner";
import { ChangeRequestBox } from "../components/ChangeRequestBox";
import { ArtifactViewer } from "../components/ArtifactViewer";
import { Controls } from "../components/Controls";
import { optionSkipped, optionsSummary } from "../runOptions";
import type { Event } from "../types";

const STATIONS = ["Scout", "Standards", "Analyst", "Planner", "Develop", "Gate", "Review", "Merge", "QA", "Deploy", "Report"];
const STATION_LABEL: Record<string, string> = {
  scout: "Scout", standards: "Standards", analyst: "Analyst", planner: "Planner", developer: "Develop",
  gate: "Gate", reviewer: "Review", merge: "Merge", final_qa: "QA", final_qa_recheck: "QA",
  deploy: "Deploy", report: "Report",
};
const REFRESH = /^(task\.status|git\.merge|station\.|artifact\.written|change_request\.|run\.|human\.)/;
const LOG_LINES = 200;
// Time portion of the ISO string, in its own offset (no browser timezone conversion).
const freezeClock = (iso: string) => /[T ](\d{2}:\d{2})/.exec(iso)?.[1] ?? iso;

function LiveLog({ events }: { events: Event[] }) {
  const ref = useRef<HTMLDivElement>(null);
  const atBottom = useRef(true);
  const shown = events.slice(-LOG_LINES);
  // Follow by the newest event id: once 200 lines are shown the count no longer changes.
  const lastId = shown.at(-1)?.id;
  useEffect(() => {
    const el = ref.current;
    if (el && atBottom.current) el.scrollTop = el.scrollHeight;
  }, [lastId]);
  return (
    <section className="card" aria-label="Live log">
      <h3>Live log</h3>
      <div
        ref={ref}
        className="log"
        onScroll={(e) => {
          const el = e.currentTarget;
          atBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
        }}
      >
        {shown.length === 0 ? <p className="muted">Waiting for events…</p> : shown.map((e) => (
          <div key={e.id} className="log-line">
            <span className="log-ts">{clock(e.ts)}</span>
            <span className="log-type">{e.type}</span>
            <span>{e.actor ? `${e.actor}: ` : ""}{e.summary ?? ""}</span>
          </div>
        ))}
      </div>
    </section>
  );
}

const OUTCOME_LABEL: Record<string, string> = {
  complete: "Complete: every task merged, QA verified, smoke run healthy",
  complete_with_issues: "Finished with issues",
  incomplete: "Incomplete",
};

export default function FactoryFloor() {
  const { id = "" } = useParams();
  const run = useQuery({ queryKey: ["run", id], queryFn: () => getRun(id) });
  const stream = useRunStream(id);
  const m = stream.metrics ?? run.data?.metrics ?? null;

  useStreamInvalidation(stream.events, [
    { match: (e) => REFRESH.test(e.type), keys: [["run", id], ["questions", id]] },
    { match: (e) => e.type === "artifact.written", keys: [["artifact", id]] },
    { match: (e) => /^(delivery\.|git\.)/.test(e.type), keys: [["deliveries", id], ["git", id]] },
  ]);

  const detail = run.data;
  const status = detail?.run.status ?? null;
  const awaiting = status === "running" && (m?.station ?? detail?.run.current_station) === "awaiting_change_requests";
  const skipped = [...new Set([
    ...(detail ? optionSkipped(detail.options) : []),
    ...(detail?.stations ?? []).filter((r) => r.status === "skipped").map((r) => STATION_LABEL[r.name]).filter(Boolean),
  ])];
  const summary = detail ? optionsSummary(detail.options) : "";
  const taskTile = m ? `${m.current_task_index} of ${m.tasks_total}${m.current_task_title ? ` · ${m.current_task_title}` : ""}` : dash;

  return (
    <div className="floor">
      <div className="floor-head">
        <h1>Factory Floor</h1>
        <code>{id}</code>
        {status ? <Badge tone={status === "running" ? "info" : status === "done" ? "ok" : status === "paused" ? "warn" : status === "created" ? "neutral" : "error"}>{awaiting ? "awaiting change requests" : status}</Badge> : null}
        <span className="conn">{stream.connected ? "live" : "reconnecting…"}</span>
      </div>
      {summary ? <p className="muted">{summary}</p> : null}
      {run.isError ? <p role="alert" className="form-error">{(run.error as Error).message}</p> : null}

      <StationStrip current={m ? (STATION_LABEL[m.station] ?? "") : ""} stations={STATIONS} allDone={status === "done"} skipped={skipped} />
      {m?.stuck_on && m.stuck_on !== "nothing" ? <p role="status" className="form-warn">Stuck on: {m.stuck_on}</p> : null}
      {awaiting ? <p role="status" className="muted">Awaiting change requests until the wind-down. A change request sent now is still applied.</p> : null}

      <QuestionBanner runId={id} />

      {m?.outcome && m.outcome !== "in_progress" ? (
        <section className={m.outcome === "complete" ? "card" : "card form-warn"} aria-label="Outcome">
          <strong>{OUTCOME_LABEL[m.outcome] ?? m.outcome}</strong> · {Math.round(m.percent_complete)}%
          {m.completion_issues?.length ? (
            <ul className="issues">{m.completion_issues.map((x) => <li key={x}>{x}</li>)}</ul>
          ) : null}
        </section>
      ) : null}

      <div className="tiles">
        <Tile label="Task" value={taskTile} />
        <Tile label="Tests" value={m ? `${m.tests_passing} of ${m.tests_total} passing` : dash} />
        <Tile label="Tests written" value={m ? m.tests_written : dash} />
        <Tile label="Commits" value={m ? <>{m.commits}{m.push_failing ? <> <Badge tone="warn">push failing</Badge></> : null}</> : dash} />
        <Tile label="Cost" value={m ? money(m.cost_usd) : dash} />
        <Tile label="Tokens" value={m ? compact(m.tokens_in + m.tokens_out) : dash} />
        <Tile label="Elapsed" value={m ? hms(m.elapsed_s) : dash} />
        <Tile label="Human inputs" value={m ? m.human_inputs : dash} />
        <Tile label="Clock" value={m ? (m.phase || dash) : dash}
          hint={detail?.run.freeze_at ? `freeze at ${freezeClock(detail.run.freeze_at)}` : undefined} />
      </div>

      <div className="floor-cols">
        <section className="card" aria-label="Tasks">
          <h3>Tasks</h3>
          <TaskList tasks={detail?.tasks ?? []} />
        </section>
        <div className="stack">
          <section className="card" aria-label="Run controls">
            <h3>Controls</h3>
            <Controls runId={id} status={status} />
          </section>
          <ChangeRequestBox runId={id} events={stream.events} />
          <DeliveryPanel runId={id} runStatus={status} />
        </div>
      </div>

      <ArtifactViewer runId={id} artifacts={detail?.artifacts ?? []} />
      <LiveLog events={stream.events} />
    </div>
  );
}
