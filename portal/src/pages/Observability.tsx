import { useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { getAgents, getTimeline } from "../api";
import { useRunStream } from "../useRunStream";
import { useStreamInvalidation } from "../useStreamInvalidation";
import { sortAgents } from "../agents";
import { AgentCard } from "../components/AgentCard";
import { Timeline } from "../components/Timeline";
import { UsageCharts } from "../components/UsageCharts";
import { LlmCallExplorer } from "../components/LlmCallExplorer";
import { AuditLog } from "../components/AuditLog";
import { StatusPosts } from "../components/StatusPosts";

// Which stream event types invalidate which query families (debounced; the audit log shows a refresh affordance instead).
const AGENT_EVENTS = /^(llm\.call|hands\.step|station\.|task\.status|human\.|retry|fallback|error)/;

export default function Observability() {
  const { id = "" } = useParams();
  const stream = useRunStream(id);
  const agents = useQuery({ queryKey: ["agents", id], queryFn: () => getAgents(id) });
  const timeline = useQuery({ queryKey: ["timeline", id], queryFn: () => getTimeline(id) });

  useStreamInvalidation(stream.events, [
    { match: (e) => AGENT_EVENTS.test(e.type), keys: [["agents", id], ["timeline", id]] },
    { match: (e) => e.type === "llm.call", keys: [["usage", id], ["llm-calls", id]] },
    { match: (e) => e.type.startsWith("status"), keys: [["status-posts", id]] },
  ]);

  const cards = sortAgents(agents.data ?? [], (c) => c.agent);

  return (
    <div className="floor">
      <div className="floor-head">
        <h1>Observability</h1>
        <code>{id}</code>
        <span className={`conn${stream.connected ? " is-live" : ""}`}>{stream.connected ? "live" : "reconnecting…"}</span>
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
        <AuditLog runId={id} agents={cards.map((c) => c.agent)} streamEvents={stream.events} />
      </section>
      <section className="card" aria-labelledby="obs-posts">
        <h2 id="obs-posts">Status posts</h2>
        <StatusPosts runId={id} />
      </section>
    </div>
  );
}
