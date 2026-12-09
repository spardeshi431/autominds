import { useQuery } from "@tanstack/react-query";
import { getStatusPosts } from "../api";
import { clock, dash, prettyJson } from "../format";
import { Badge } from "./Badge";

export function StatusPosts({ runId }: { runId: string }) {
  const q = useQuery({ queryKey: ["status-posts", runId], queryFn: () => getStatusPosts(runId) });
  if (q.isError) return <p role="alert" className="form-error">{(q.error as Error).message}</p>;
  const posts = q.data ?? [];
  if (!q.isLoading && posts.length === 0) return <p className="muted">No status posts yet.</p>;
  return (
    <div className="table-scroll">
      <table className="data-table">
        <thead><tr><th>Time</th><th>HTTP</th><th>Payload</th></tr></thead>
        <tbody>
          {posts.map((p) => {
            const ok = p.http_status != null && p.http_status >= 200 && p.http_status < 300;
            return (
              <tr key={p.id}>
                <td>{clock(p.ts)}</td>
                <td>
                  <Badge tone={ok ? "ok" : "error"}>{p.http_status ?? dash}</Badge>
                  {!ok && p.error ? <span className="form-error"> {p.error}</span> : null}
                </td>
                <td><details className="payload"><summary>Payload</summary><pre>{prettyJson(p.payload)}</pre></details></td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
