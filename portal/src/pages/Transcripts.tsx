import { useEffect, useRef, type CSSProperties } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { useInfiniteQuery, useQuery, useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { getRun, getTranscript, getTranscriptAgents } from "../api";
import { useRunStream } from "../useRunStream";
import { useStreamInvalidation } from "../useStreamInvalidation";
import { TranscriptStream } from "../components/TranscriptItem";
import type { TranscriptAgent, TranscriptItem } from "../types";
import { Loading } from "../components/Loading";

const PAGE = 200;
const LIVE_DEBOUNCE_MS = 750;
// live updates re-read this many trailing items, so an item recorded a moment late with an earlier time
// still lands in its place (the server returns them in order; the re-read tail replaces ours)
const OVERLAP = 20;
const TRANSCRIPT_EVENTS = /^(llm\.call|tool\.command|hands\.step|station\.|gate\.result|review\.verdict|decision|error|escalation|fallback|task\.status|human\.|git\.merge|change_request\.)/;

// a stable colour per agent for its avatar
const hue = (s: string) => [...s].reduce((h, c) => (h * 31 + c.charCodeAt(0)) % 360, 7);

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
    queryFn: ({ pageParam }) => getTranscript(id, { agent, task, after: pageParam, limit: PAGE, bodies: false }),
    // the cursor of the last item loaded, so fetchNextPage appends whatever came after it (an empty page is fine)
    getNextPageParam: (_last, pages) => {
      for (let i = pages.length - 1; i >= 0; i--) { const p = pages[i]; if (p.length) return p[p.length - 1].cursor; }
      return undefined;
    },
  });

  useStreamInvalidation(stream.events, [
    { match: (e) => TRANSCRIPT_EVENTS.test(e.type), keys: [["transcript-agents", id]] },
  ]);

  // Live updates: re-read only the tail (the last OVERLAP items and whatever came after them) and replace
  // ours with it, instead of refetching every page. With nothing loaded yet it reads from the start.
  const client = useQueryClient();
  const fetchRef = useRef(items);
  fetchRef.current = items;
  const scope = useRef({ id, agent, task });
  scope.current = { id, agent, task };
  const busy = useRef(false);
  const refreshTail = async () => {
    const { id: rid, agent: a, task: t } = scope.current;
    const key = ["transcript", rid, a, t ?? null];
    const data = client.getQueryData<InfiniteData<TranscriptItem[], string | undefined>>(key);
    if (!data) return;
    const loaded = data.pages.flat();
    const keep = Math.max(0, loaded.length - OVERLAP);
    const after = keep > 0 ? loaded[keep - 1].cursor : undefined;
    busy.current = true;
    try {
      const tail = await getTranscript(rid, { agent: a, task: t, after, limit: PAGE, bodies: false });
      client.setQueryData<InfiniteData<TranscriptItem[], string | undefined>>(key, (old) => {
        if (!old) return old;
        const cur = old.pages.flat();
        const cut = after === undefined ? 0 : cur.findIndex((i) => i.cursor === after) + 1;
        if (after !== undefined && cut === 0) return old; // the list was reloaded meanwhile: the next event retries
        const head = cur.slice(0, cut);
        return head.length ? { pages: [head, tail], pageParams: [undefined, after] } : { pages: [tail], pageParams: [undefined] };
      });
    } catch {
      // a failed live read changes nothing; the next event tries again
    } finally {
      busy.current = false;
    }
  };
  const refreshRef = useRef(refreshTail);
  refreshRef.current = refreshTail;
  const lastEvent = useRef(0);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => {
    const evs = stream.events;
    if (!evs.length) { lastEvent.current = 0; return; }
    const fresh = evs.filter((e) => e.id > lastEvent.current);
    if (!fresh.length) return;
    lastEvent.current = fresh[fresh.length - 1].id;
    if (!fresh.some((e) => TRANSCRIPT_EVENTS.test(e.type))) return;
    const tick = () => {
      const q = fetchRef.current;
      if (!q.data) return; // the first page is not loaded yet: it will include these items
      if (q.isFetching || busy.current) { timer.current = setTimeout(tick, LIVE_DEBOUNCE_MS); return; }
      const ps = q.data.pages;
      if (ps.length && ps[ps.length - 1].length === PAGE) return; // older items are still unloaded: "Load more" reaches the new ones
      void refreshRef.current();
    };
    clearTimeout(timer.current);
    timer.current = setTimeout(tick, LIVE_DEBOUNCE_MS);
  }, [stream.events]);
  useEffect(() => () => clearTimeout(timer.current), []);

  const select = (next: Record<string, string | null>) => {
    const p = new URLSearchParams(params);
    for (const [k, v] of Object.entries(next)) { if (v) p.set(k, v); else p.delete(k); }
    setParams(p);
  };
  const pages = items.data?.pages ?? [];
  const all = pages.flat();
  const moreHistory = pages.length > 0 && pages[pages.length - 1].length === PAGE; // the last fetch came back full

  return (
    <div className="floor">
      <div className="floor-head">
        <h1>Transcripts</h1>
        <code>{id}</code>
        <span className={`conn${stream.connected ? " is-live" : ""}`}>{stream.connected ? "live" : "reconnecting…"}</span>
      </div>
      {agents.isError ? <p role="alert" className="form-error">{(agents.error as Error).message}</p> : null}
      {!agents.isLoading && !agents.isError && list.length === 0 ? <p className="muted">No agent activity yet.</p> : null}
      {list.length > 0 ? (
        <div className="tx-layout">
          <nav className="card tx-agents" aria-label="Agents">
            {list.map((a) => (
              <button key={a.agent} type="button" className="tx-agent" aria-pressed={a.agent === agent}
                data-initials={a.agent.slice(0, 2).toUpperCase()} style={{ "--hue": hue(a.agent) } as CSSProperties}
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
            {items.isLoading ? <Loading text="Loading transcript…" hints={["Replaying the agent's conversation…", "Long runs have long transcripts…"]} /> : null}
            {items.isError ? <p role="alert" className="form-error">{(items.error as Error).message}</p> : null}
            {!items.isLoading && !items.isError && all.length === 0 ? <p className="muted">No transcript yet for this agent.</p> : null}
            <TranscriptStream items={all} runId={id} />
            {moreHistory ? (
              <button type="button" className="btn" disabled={items.isFetchingNextPage} onClick={() => void items.fetchNextPage()}>Load more</button>
            ) : null}
          </section>
        </div>
      ) : null}
    </div>
  );
}
