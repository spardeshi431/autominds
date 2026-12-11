import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { getRuns } from "../api";
import { Skeleton } from "@coditas-ai/sunset-ui";
import { Badge, type BadgeTone } from "../components/Badge";
import { dash, dateTime, hms, money, num } from "../format";

const TONES: Record<string, BadgeTone> = { running: "info", done: "ok", completed: "ok", failed: "error", aborted: "error", paused: "warn" };

export default function Runs() {
  const runs = useQuery({ queryKey: ["runs"], queryFn: getRuns, refetchOnWindowFocus: true });
  const rows = [...(runs.data ?? [])].sort((a, b) => (b.created_at ?? "").localeCompare(a.created_at ?? ""));
  return (
    <section className="card" aria-labelledby="runs-h">
      <h1 id="runs-h">Runs</h1>
      {runs.isError ? <p role="alert" className="form-error">{(runs.error as Error).message}</p> : null}
      {runs.isSuccess && rows.length === 0 ? (
        <p className="muted">No runs yet. <Link to="/new">New Run</Link></p>
      ) : (
        <div className="table-scroll">
          <table className="data-table">
            <thead>
              <tr><th>Title</th><th>Status</th><th>Complete</th><th>Cost</th><th>Tokens</th><th>Duration</th><th>Created</th><th>Pages</th></tr>
            </thead>
            <tbody aria-busy={runs.isLoading || undefined}>
              {runs.isLoading ? [0, 1, 2, 3].map((i) => (
                <tr key={`sk-${i}`} className="sk-row" aria-hidden="true">
                  {[0, 1, 2, 3, 4, 5, 6, 7].map((c) => <td key={c}><div className={`sk sk-${c}`}><Skeleton /></div></td>)}
                </tr>
              )) : null}
              {rows.map((r) => (
                <tr key={r.id} className={r.status === "running" ? "row-live" : undefined}>
                  <td>{r.problem_title || r.id}<div className="muted"><code>{r.id}</code></div></td>
                  <td><Badge tone={TONES[r.status ?? ""] ?? "neutral"}>{r.status ?? dash}</Badge></td>
                  <td>
                    <div className="pct">
                      <span>{Math.round(r.percent_complete)}%</span>
                      <span className={`pct-bar${r.status === "running" ? " live" : ""}`} aria-hidden="true"><i style={{ width: `${Math.min(100, Math.max(0, r.percent_complete))}%` }} /></span>
                    </div>
                  </td>
                  <td>{money(r.cost_usd)}</td>
                  <td>{num(r.tokens)}</td>
                  <td>{hms(r.duration_s)}</td>
                  <td>{dateTime(r.created_at)}</td>
                  <td className="row-links">
                    <Link to={`/runs/${r.id}`}>Floor</Link>{" · "}
                    <Link to={`/runs/${r.id}/observability`}>Observability</Link>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
