import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { getBench } from "../api";
import { dash, money, num } from "../format";

export default function Bench() {
  const bench = useQuery({ queryKey: ["bench"], queryFn: getBench });
  const rows = [...(bench.data ?? [])].sort((a, b) =>
    (a.problem ?? "").localeCompare(b.problem ?? "") || (a.profile ?? "").localeCompare(b.profile ?? ""));
  return (
    <section className="card" aria-labelledby="bench-h">
      <h1 id="bench-h">Bench</h1>
      {bench.isError ? <p role="alert" className="form-error">{(bench.error as Error).message}</p> : null}
      {bench.isSuccess && rows.length === 0 ? (
        <p className="muted">No bench results yet. Run <code>autominds bench</code> to score each problem under each profile.</p>
      ) : (
        <div className="table-scroll">
          <table className="data-table">
            <thead>
              <tr><th>Problem</th><th>Profile</th><th>Hidden pass rate</th><th>Tokens</th><th>Cost</th><th>Duration</th><th>Run</th></tr>
            </thead>
            <tbody>
              {rows.map((r) => {
                const total = r.hidden_total ?? 0;
                const pct = r.hidden_passed != null && total > 0 ? Math.round((r.hidden_passed / total) * 100) : null;
                return (
                  <tr key={r.id}>
                    <td>{r.problem ?? dash}</td>
                    <td>{r.profile ?? dash}</td>
                    <td>{pct == null ? dash : `${r.hidden_passed}/${total} (${pct}%)`}</td>
                    <td>{num(r.tokens)}</td>
                    <td>{money(r.cost_usd)}</td>
                    <td>{r.duration_s == null ? dash : `${(r.duration_s / 60).toFixed(1)} min`}</td>
                    <td>{r.run_id ? <Link to={`/runs/${r.run_id}`}>{r.run_id}</Link> : dash}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
