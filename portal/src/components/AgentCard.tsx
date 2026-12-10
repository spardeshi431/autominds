import { Link, useParams } from "react-router-dom";
import { agentColor } from "../agents";
import { compact, dash, durationS, money } from "../format";
import type { AgentCard as Card } from "../types";

export function AgentCard({ card }: { card: Card }) {
  const { id = "" } = useParams();
  const status = card.status ?? "idle";
  return (
    <li className="agent-card" style={{ borderLeftColor: agentColor(card.agent) }} aria-label={`${card.agent} agent`}>
      <div className="agent-head">
        <h4>{card.agent}</h4>
        <span className="agent-status">
          <span className={`dot dot-${status}`} aria-hidden="true" />
          {status}
        </span>
      </div>
      <p className="agent-task">
        {card.task_id != null ? `Task ${card.task_id}` : "No task"}{card.step ? ` · ${card.step}` : ""}
      </p>
      <dl className="agent-stats">
        <dt>Model</dt><dd>{card.model_key ?? dash}</dd>
        <dt>Calls</dt><dd>{card.calls}</dd>
        <dt>Tokens in / out</dt><dd>{compact(card.tokens_in)} / {compact(card.tokens_out)}</dd>
        <dt>Cost</dt><dd>{money(card.cost_usd)}</dd>
        <dt>Time</dt><dd>{durationS(card.time_spent_s)}</dd>
      </dl>
      <Link className="muted" to={`/runs/${encodeURIComponent(id)}/transcripts?agent=${encodeURIComponent(card.agent)}`}>Transcript</Link>
    </li>
  );
}
