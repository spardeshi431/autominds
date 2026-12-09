import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { getRuns } from "../api";
import { Badge, type BadgeTone } from "../components/Badge";
import { dash, hms, money, num } from "../format";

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
            <tbody>
              {rows.map((r) => (
                <tr key={r.id}>
                  <td>{r.problem_title || r.id}<div className="muted"><code>{r.id}</code></div></td>
                  <td><Badge tone={TONES[r.status ?? ""] ?? "neutral"}>{r.status ?? dash}</Badge></td>
                  <td>{Math.round(r.percent_complete)}%</td>
                  <td>{money(r.cost_usd)}</td>
                  <td>{num(r.tokens)}</td>
                  <td>{hms(r.duration_s)}</td>
                  <td>{r.created_at ? r.created_at.replace("T", " ").slice(0, 16) : dash}</td>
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
