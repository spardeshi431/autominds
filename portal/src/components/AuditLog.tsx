import { useEffect, useState } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { getEvents } from "../api";
import { clock, dash, prettyJson } from "../format";
import type { Event, EventQuery } from "../types";

export const AUDIT_PAGE = 200;

export function AuditLog({ runId, agents, streamEvents = [] }: { runId: string; agents: string[]; streamEvents?: Event[] }) {
  const [type, setType] = useState("");
  const [agent, setAgent] = useState("");
  const [task, setTask] = useState("");
  const [text, setText] = useState("");
  const [types, setTypes] = useState<string[]>([]);

  const filters: EventQuery = { ...(type && { type }), ...(agent && { agent }), ...(task && { task: Number(task) }) };
  const q = useInfiniteQuery({
    queryKey: ["events", runId, filters],
    initialPageParam: 0,
    queryFn: ({ pageParam }) => getEvents(runId, { ...filters, after: pageParam, limit: AUDIT_PAGE }),
    // Always continue from the newest loaded id, even after a short page: fetching the next page then
    // appends events that arrived since (the tail) without dropping the pages already loaded.
    getNextPageParam: (_last: Event[], all: Event[][]) => all.flat().at(-1)?.id ?? 0,
  });
  const pages = q.data?.pages ?? [];
  const rows = pages.flat();
  const more = (pages.at(-1)?.length ?? 0) >= AUDIT_PAGE; // the last page was full: older rows may remain
  const refresh = async () => {
    for (let guard = 0; guard < 50; guard++) {
      const r = await q.fetchNextPage();
      if ((r.data?.pages.at(-1)?.length ?? 0) < AUDIT_PAGE) break;
    }
  };

  // New events are never auto-refetched (that would re-request every loaded page): count the ones past the
  // loaded tail that match the filters and let the user reset to a fresh first page.
  const tail = rows.length ? rows[rows.length - 1].id : 0;
  const fresh = !q.isSuccess || more ? 0 : streamEvents.filter((e) =>
    e.id > tail && (!type || e.type === type) && (!agent || e.actor === agent) && (!task || e.task_id === Number(task))).length;

  // Type options accumulate from everything seen so a filtered view keeps the full list.
  useEffect(() => {
    if (!rows.length) return;
    setTypes((prev) => {
      const next = [...new Set([...prev, ...rows.map((r) => r.type)])].sort();
      return next.length === prev.length ? prev : next;
    });
  }, [rows]);
  const typeOptions = type && !types.includes(type) ? [...types, type].sort() : types;

  const needle = text.trim().toLowerCase();
  const shown = needle ? rows.filter((r) => (r.summary ?? "").toLowerCase().includes(needle)) : rows;

  return (
    <div>
      <div className="row filters">
        <label className="field">Type
          <select className="input" value={type} onChange={(e) => setType(e.target.value)}>
            <option value="">All types</option>
            {typeOptions.map((t) => <option key={t} value={t}>{t}</option>)}
          </select>
        </label>
        <label className="field">Agent
          <select className="input" value={agent} onChange={(e) => setAgent(e.target.value)}>
            <option value="">All agents</option>
            {agents.map((a) => <option key={a} value={a}>{a}</option>)}
          </select>
        </label>
        <label className="field">Task
          <input className="input" type="number" min={1} value={task} onChange={(e) => setTask(e.target.value)} placeholder="id" />
        </label>
        <label className="field grow">Search summary
          <input className="input" type="search" value={text} onChange={(e) => setText(e.target.value)} />
        </label>
        <a className="btn btn-secondary" href={`/api/runs/${encodeURIComponent(runId)}/audit.json`} download>Export JSON</a>
      </div>
      {fresh > 0 ? (
        <p role="status">
          {fresh} new {fresh === 1 ? "event" : "events"} —{" "}
          <button type="button" className="link-btn" disabled={q.isFetchingNextPage} onClick={() => void refresh()}>refresh</button>
        </p>
      ) : null}
      {q.isError ? <p role="alert" className="form-error">{(q.error as Error).message}</p> : null}
      <p className="muted">{shown.length} of {rows.length} loaded entries</p>
      <div className="table-scroll audit-scroll">
        <table className="data-table">
          <thead><tr><th>Time</th><th>Type</th><th>Actor</th><th>Task</th><th>Summary</th></tr></thead>
          <tbody>
            {shown.map((e) => (
              <tr key={e.id}>
                <td>{clock(e.ts)}</td>
                <td><code>{e.type}</code></td>
                <td>{e.actor ?? dash}</td>
                <td>{e.task_id ?? dash}</td>
                <td>
                  {e.summary ?? ""}
                  <details className="payload"><summary>Payload</summary><pre>{prettyJson(e.payload)}</pre></details>
                </td>
              </tr>
            ))}
            {!q.isLoading && shown.length === 0 ? <tr><td colSpan={5} className="muted">No audit entries match.</td></tr> : null}
          </tbody>
        </table>
      </div>
      {more ? (
        <button type="button" className="btn btn-secondary" disabled={q.isFetchingNextPage} onClick={() => void q.fetchNextPage()}>
          {q.isFetchingNextPage ? "Loading…" : "Load more"}
        </button>
      ) : null}
    </div>
  );
}
