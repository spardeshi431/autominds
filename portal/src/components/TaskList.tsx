import type { Task } from "../types";
import { safeHref } from "../format";
import { Badge, type BadgeTone } from "./Badge";

function tone(status: string | null): BadgeTone {
  switch (status) {
    case "merged": case "done": case "reviewed": return "ok";
    case "blocked": case "failed": return "error";
    case "in_progress": case "developing": case "reviewing": case "running": return "info";
    case "pending": case null: return "neutral";
    default: return "warn";
  }
}
const plural = (n: number, w: string) => `${n} ${w}${n === 1 ? "" : "s"}`;

export function TaskList({ tasks }: { tasks: Task[] }) {
  if (!tasks.length) return <p className="muted">No tasks planned yet.</p>;
  return (
    <ul className="task-list">
      {tasks.map((t) => (
        <li key={t.id} className="task-row">
          <Badge tone={tone(t.status)}>{t.status ?? "pending"}</Badge>
          <span className="task-title">{t.title ?? `Task ${t.id}`}</span>
          <span className="task-meta">
            {plural(t.attempts, "attempt")} · {plural(t.review_rounds, "review round")}
          </span>
          {t.pr_number != null ? (
            safeHref(t.pr_url)
              ? <a className="task-pr" href={safeHref(t.pr_url)!} target="_blank" rel="noopener noreferrer">{`PR #${t.pr_number}`}</a>
              : <span className="task-pr">{`PR #${t.pr_number}`}</span>
          ) : null}
          {t.blocked_reason ? <span className="task-blocked">{t.blocked_reason}</span> : null}
        </li>
      ))}
    </ul>
  );
}
