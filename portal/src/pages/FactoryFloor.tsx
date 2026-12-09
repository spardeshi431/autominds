import { useEffect, useRef } from "react";
import { useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { getRun } from "../api";
import { useRunStream } from "../useRunStream";
import { compact, dash, hms } from "../format";
import { Tile } from "../components/Tile";
import { Badge } from "../components/Badge";
import { StationStrip } from "../components/StationStrip";
import { TaskList } from "../components/TaskList";
import { QuestionBanner } from "../components/QuestionBanner";
import { ChangeRequestBox } from "../components/ChangeRequestBox";
import { ArtifactViewer } from "../components/ArtifactViewer";
import { Controls } from "../components/Controls";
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
  useEffect(() => {
    const el = ref.current;
    if (el && atBottom.current) el.scrollTop = el.scrollHeight;
  }, [shown.length]);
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
            <span className="log-ts">{new Date(e.ts).toLocaleTimeString([], { hour12: false })}</span>
            <span className="log-type">{e.type}</span>
            <span>{e.actor ? `${e.actor}: ` : ""}{e.summary ?? ""}</span>
          </div>
        ))}
      </div>
    </section>
  );
}

export default function FactoryFloor() {
  const { id = "" } = useParams();
  const client = useQueryClient();
  const run = useQuery({ queryKey: ["run", id], queryFn: () => getRun(id) });
  const stream = useRunStream(id);
  const m = stream.metrics ?? run.data?.metrics ?? null;

  const seen = useRef(0);
  useEffect(() => { seen.current = 0; }, [id]);
  useEffect(() => {
    const fresh = stream.events.filter((e) => e.id > seen.current);
    if (!fresh.length) return;
    seen.current = fresh[fresh.length - 1].id;
    if (fresh.some((e) => REFRESH.test(e.type))) {
      void client.invalidateQueries({ queryKey: ["run", id] });
      void client.invalidateQueries({ queryKey: ["questions", id] });
    }
    if (fresh.some((e) => e.type === "artifact.written")) {
      void client.invalidateQueries({ queryKey: ["artifact", id] });
    }
  }, [stream.events, client, id]);

  const detail = run.data;
  const status = detail?.run.status ?? null;
  const taskTile = m ? `${m.current_task_index} of ${m.tasks_total}${m.current_task_title ? ` · ${m.current_task_title}` : ""}` : dash;

  return (
    <div className="floor">
      <div className="floor-head">
        <h1>Factory Floor</h1>
        <code>{id}</code>
        {status ? <Badge tone={status === "running" ? "info" : status === "done" ? "ok" : status === "paused" ? "warn" : status === "created" ? "neutral" : "error"}>{status}</Badge> : null}
        <span className="conn">{stream.connected ? "live" : "reconnecting…"}</span>
      </div>
      {run.isError ? <p role="alert" className="form-error">{(run.error as Error).message}</p> : null}

      <StationStrip current={m ? (STATION_LABEL[m.station] ?? "") : ""} stations={STATIONS} allDone={status === "done"} />
      {m?.stuck_on ? <p role="status" className="form-error">Stuck on: {m.stuck_on}</p> : null}

      <QuestionBanner runId={id} />

      <div className="tiles">
        <Tile label="Task" value={taskTile} />
        <Tile label="Tests" value={m ? `${m.tests_passing} of ${m.tests_total} passing` : dash} />
        <Tile label="Tests written" value={m ? m.tests_written : dash} />
        <Tile label="Commits" value={m ? <>{m.commits}{m.push_failing ? <> <Badge tone="warn">push failing</Badge></> : null}</> : dash} />
        <Tile label="Cost" value={m ? `$${m.cost_usd.toFixed(2)}` : dash} />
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
        </div>
      </div>

      <ArtifactViewer runId={id} artifacts={detail?.artifacts ?? []} />
      <LiveLog events={stream.events} />
    </div>
  );
}
