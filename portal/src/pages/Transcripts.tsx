import { useParams, useSearchParams } from "react-router-dom";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { getRun, getTranscript, getTranscriptAgents } from "../api";
import { useRunStream } from "../useRunStream";
import { useStreamInvalidation } from "../useStreamInvalidation";
import { TranscriptStream } from "../components/TranscriptItem";
import type { TranscriptAgent } from "../types";

const PAGE = 500;
const TRANSCRIPT_EVENTS = /^(llm\.call|tool\.command|hands\.step|station\.|gate\.result|review\.verdict|decision|error|escalation|fallback|task\.status|human\.|git\.merge|change_request\.)/;

function counts(a: TranscriptAgent): string {
  const parts = [`${a.calls} calls`, `${a.commands} commands`];
  if (a.agent === "developer" || a.steps > 0) parts.push(`${a.steps} steps`);
  return parts.join(" · ");
}

export default function Transcripts() {
  const { id = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const stream = useRunStream(id);
  const agents = useQuery({ queryKey: ["transcript-agents", id], queryFn: () => getTranscriptAgents(id) });
  const run = useQuery({ queryKey: ["run", id], queryFn: () => getRun(id) });

  const list = agents.data ?? [];
  const agent = params.get("agent") ?? list[0]?.agent ?? "";
  const taskParam = params.get("task");
  const task = taskParam && Number.isFinite(Number(taskParam)) ? Number(taskParam) : undefined;

  const items = useInfiniteQuery({
    queryKey: ["transcript", id, agent, task ?? null],
    enabled: agent !== "",
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) => getTranscript(id, { agent, task, after: pageParam, limit: PAGE }),
    getNextPageParam: (last) => (last.length === PAGE ? last[last.length - 1].cursor : undefined),
  });

  useStreamInvalidation(stream.events, [
    { match: (e) => TRANSCRIPT_EVENTS.test(e.type), keys: [["transcript", id], ["transcript-agents", id]] },
  ]);

  const select = (next: Record<string, string | null>) => {
    const p = new URLSearchParams(params);
    for (const [k, v] of Object.entries(next)) { if (v) p.set(k, v); else p.delete(k); }
    setParams(p);
  };
  const all = (items.data?.pages ?? []).flat();

  return (
    <div className="floor">
      <div className="floor-head">
        <h1>Transcripts</h1>
        <code>{id}</code>
        <span className="conn">{stream.connected ? "live" : "reconnecting…"}</span>
      </div>
      {agents.isError ? <p role="alert" className="form-error">{(agents.error as Error).message}</p> : null}
      {!agents.isLoading && !agents.isError && list.length === 0 ? <p className="muted">No agent activity yet.</p> : null}
      {list.length > 0 ? (
        <div className="tx-layout">
          <nav className="card tx-agents" aria-label="Agents">
            {list.map((a) => (
              <button key={a.agent} type="button" className="tx-agent" aria-pressed={a.agent === agent}
                onClick={() => select({ agent: a.agent })}>
                <strong>{a.agent}</strong>
                <span className="muted">{counts(a)}</span>
              </button>
            ))}
          </nav>
          <section className="card tx-main" aria-label="Transcript">
            <label className="tx-filter">Task{" "}
              <select value={task ?? ""} onChange={(e) => select({ task: e.target.value || null })}>
                <option value="">All tasks</option>
                {(run.data?.tasks ?? []).map((t) => <option key={t.id} value={t.id}>{`#${t.id} ${t.title ?? ""}`.trim()}</option>)}
              </select>
            </label>
            {items.isLoading ? <p className="muted">Loading transcript…</p> : null}
            {items.isError ? <p role="alert" className="form-error">{(items.error as Error).message}</p> : null}
            {!items.isLoading && !items.isError && all.length === 0 ? <p className="muted">No transcript yet for this agent.</p> : null}
            <TranscriptStream items={all} />
            {items.hasNextPage ? (
              <button type="button" className="btn" disabled={items.isFetchingNextPage} onClick={() => void items.fetchNextPage()}>Load more</button>
            ) : null}
          </section>
        </div>
      ) : null}
    </div>
  );
}
