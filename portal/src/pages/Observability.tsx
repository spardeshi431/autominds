import { useEffect, useRef } from "react";
import { useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { getAgents, getTimeline } from "../api";
import { useRunStream } from "../useRunStream";
import { sortAgents } from "../agents";
import { AgentCard } from "../components/AgentCard";
import { Timeline } from "../components/Timeline";
import { UsageCharts } from "../components/UsageCharts";
import { LlmCallExplorer } from "../components/LlmCallExplorer";
import { AuditLog } from "../components/AuditLog";
import { StatusPosts } from "../components/StatusPosts";

// Which stream event types invalidate which query families (invalidate, never poll).
const AGENT_EVENTS = /^(llm\.call|hands\.step|station\.|task\.status)/;

export default function Observability() {
  const { id = "" } = useParams();
  const client = useQueryClient();
  const stream = useRunStream(id);
  const agents = useQuery({ queryKey: ["agents", id], queryFn: () => getAgents(id) });
  const timeline = useQuery({ queryKey: ["timeline", id], queryFn: () => getTimeline(id) });

  const seen = useRef(0);
  useEffect(() => { seen.current = 0; }, [id]);
  useEffect(() => {
    const fresh = stream.events.filter((e) => e.id > seen.current);
    if (!fresh.length) return;
    seen.current = fresh[fresh.length - 1].id;
    const inv = (key: string) => void client.invalidateQueries({ queryKey: [key, id] });
    inv("events");
    if (fresh.some((e) => AGENT_EVENTS.test(e.type))) { inv("agents"); inv("timeline"); }
    if (fresh.some((e) => e.type === "llm.call")) { inv("usage"); inv("llm-calls"); }
    if (fresh.some((e) => e.type.startsWith("status"))) inv("status-posts");
  }, [stream.events, client, id]);

  const cards = sortAgents(agents.data ?? [], (c) => c.agent);

  return (
    <div className="floor">
      <div className="floor-head">
        <h1>Observability</h1>
        <code>{id}</code>
        <span className="conn">{stream.connected ? "live" : "reconnecting…"}</span>
      </div>
      <section className="card" aria-labelledby="obs-agents">
        <h2 id="obs-agents">Agents</h2>
        {agents.isError ? <p role="alert" className="form-error">{(agents.error as Error).message}</p> : null}
        {!agents.isLoading && cards.length === 0 ? <p className="muted">No agent activity yet.</p> : null}
        <ul className="agent-grid">{cards.map((c) => <AgentCard key={c.agent} card={c} />)}</ul>
      </section>
      <section className="card" aria-labelledby="obs-timeline">
        <h2 id="obs-timeline">Timeline</h2>
        {timeline.isError ? <p role="alert" className="form-error">{(timeline.error as Error).message}</p> : null}
        <Timeline items={timeline.data ?? []} />
      </section>
      <section className="card" aria-labelledby="obs-usage">
        <h2 id="obs-usage">Usage</h2>
        <UsageCharts runId={id} />
      </section>
      <section className="card" aria-labelledby="obs-calls">
        <h2 id="obs-calls">LLM calls</h2>
        <LlmCallExplorer runId={id} />
      </section>
      <section className="card" aria-labelledby="obs-audit">
        <h2 id="obs-audit">Audit log</h2>
        <AuditLog runId={id} agents={cards.map((c) => c.agent)} />
      </section>
      <section className="card" aria-labelledby="obs-posts">
        <h2 id="obs-posts">Status posts</h2>
        <StatusPosts runId={id} />
      </section>
    </div>
  );
}
