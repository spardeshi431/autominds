import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  approveDelivery, getDeliveries, getEnvironments, getGitStatus, rejectDelivery, requestDelivery, stopDelivery,
} from "../api";
import type { Delivery, GitStatus } from "../types";
import { Badge, type BadgeTone } from "./Badge";

const TONE: Record<string, BadgeTone> = {
  awaiting_approval: "warn", approved: "info", running: "info", succeeded: "ok",
  failed: "error", rejected: "neutral", stopped: "neutral",
};

/** What an approval will do, in plain words, for the confirm dialog. */
export function describe(d: Pick<Delivery, "kind" | "environment">, git: GitStatus | undefined): string {
  if (d.kind === "push") {
    const n = git ? `${git.ahead} commit${git.ahead === 1 ? "" : "s"}` : "the commits";
    const where = git?.remote_url ?? git?.remote ?? "the git remote";
    return `Push ${n} from ${git?.branch ?? "the target branch"} to ${where} (${git?.branch ?? "same branch"})?`;
  }
  return `Deploy ${git?.branch ?? "the target branch"}${git?.head_sha ? ` @ ${git.head_sha.slice(0, 8)}` : ""} to the "${d.environment ?? "local"}" environment? Nothing is pushed.`;
}

function resultLine(d: Delivery): string | null {
  const r = d.result ?? {};
  const url = typeof r.url === "string" ? r.url : null;
  const err = typeof r.error === "string" ? r.error : typeof r.stderr === "string" ? r.stderr : null;
  if (url) return url;
  if (d.status === "failed" && err) return err.slice(0, 300);
  if (d.kind === "push" && typeof r.sha === "string") return `pushed ${r.sha.slice(0, 8)}`;
  return null;
}

export default function DeliveryPanel({ runId, runStatus }: { runId: string; runStatus: string | null }) {
  const qc = useQueryClient();
  const live = (q: { state: { data?: Delivery[] } }) =>
    (q.state.data ?? []).some((d) => d.status === "approved" || d.status === "running") ? 2000 : 10000;
  const git = useQuery({ queryKey: ["git", runId], queryFn: () => getGitStatus(runId), retry: false });
  const deliveries = useQuery({ queryKey: ["deliveries", runId], queryFn: () => getDeliveries(runId), refetchInterval: live });
  const envs = useQuery({ queryKey: ["environments"], queryFn: getEnvironments, retry: false });
  const [env, setEnv] = useState("local");
  const [confirming, setConfirming] = useState<Delivery | null>(null);
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ["deliveries", runId] });
    void qc.invalidateQueries({ queryKey: ["git", runId] });
  };
  const create = useMutation({
    mutationFn: (v: { kind: "push" | "deploy"; environment?: string }) => requestDelivery(runId, v.kind, v.environment),
    onSuccess: (d) => { refresh(); setConfirming(d); },
  });
  const approve = useMutation({ mutationFn: (d: Delivery) => approveDelivery(runId, d.id), onSettled: () => { setConfirming(null); refresh(); } });
  const reject = useMutation({ mutationFn: (d: Delivery) => rejectDelivery(runId, d.id), onSettled: () => { setConfirming(null); refresh(); } });
  const stop = useMutation({ mutationFn: (d: Delivery) => stopDelivery(runId, d.id), onSettled: refresh });

  const g = git.data;
  const rows = deliveries.data ?? [];
  const pending = rows.filter((d) => d.status === "awaiting_approval");
  const error = [create, approve, reject, stop].find((m) => m.isError)?.error as (Error & { detail?: string }) | undefined;
  const busy = runStatus === "running" || runStatus === "created";

  return (
    <section className="card" aria-label="Delivery">
      <h3>Delivery</h3>
      {g ? (
        <dl className="kv">
          <dt>Branch</dt><dd><code>{g.branch}</code>{g.head_sha ? <> @ <code>{g.head_sha.slice(0, 8)}</code></> : null}{g.dirty ? <> <Badge tone="warn">uncommitted changes</Badge></> : null}</dd>
          <dt>Remote</dt><dd>{g.remote_url ?? g.remote ?? "none"}</dd>
          <dt>Not pushed</dt><dd>{g.ahead} commit{g.ahead === 1 ? "" : "s"}{g.behind ? ` · ${g.behind} behind` : ""}{g.push_failing ? <> <Badge tone="error">push failing</Badge></> : null}</dd>
          <dt>Last push</dt><dd>{g.last_push?.ts ? `${g.last_push.ts}${g.last_push.by ? ` by ${g.last_push.by}` : ""}` : "never"}</dd>
        </dl>
      ) : git.isError ? <p className="muted">Git status not available yet (the repository is cloned by the scout).</p> : <p className="muted">Loading git status…</p>}

      <p className="muted">Nothing is pushed or deployed without your approval. Push and deploy are separate.</p>
      <div className="row">
        <button type="button" className="btn btn-secondary btn-sm" disabled={!g || create.isPending}
          onClick={() => create.mutate({ kind: "push" })}>Push to remote…</button>
        <select className="input" aria-label="Environment" value={env} onChange={(e) => setEnv(e.target.value)}>
          {(envs.data ?? [{ name: "local", description: "" }]).map((e) => <option key={e.name} value={e.name}>{e.name}</option>)}
        </select>
        <button type="button" className="btn btn-secondary btn-sm" disabled={!g || create.isPending || busy}
          title={busy ? "Deploy after the run has finished" : undefined}
          onClick={() => create.mutate({ kind: "deploy", environment: env })}>Deploy…</button>
      </div>

      {pending.length ? (
        <div role="status" className="form-warn">
          {pending.map((d) => (
            <div key={d.id} className="row">
              <span>Awaiting your approval: {describe(d, g)}</span>
              <button type="button" className="btn btn-primary btn-sm" onClick={() => setConfirming(d)}>Review…</button>
            </div>
          ))}
        </div>
      ) : null}

      {error ? <p role="alert" className="form-error">{error.detail ?? error.message}</p> : null}

      {rows.length ? (
        <table className="data-table" aria-label="Delivery history">
          <thead><tr><th>#</th><th>Kind</th><th>Status</th><th>By</th><th>Result</th><th /></tr></thead>
          <tbody>
            {rows.map((d) => (
              <tr key={d.id}>
                <td>{d.id}</td>
                <td>{d.kind}{d.kind === "deploy" ? ` → ${d.environment ?? "local"}` : ""}</td>
                <td><Badge tone={TONE[d.status] ?? "neutral"}>{d.status.replace(/_/g, " ")}</Badge></td>
                <td>{d.decided_by ?? d.requested_by ?? ""}</td>
                <td>{(() => { const r = resultLine(d); return r && /^https?:\/\//.test(r) ? <a href={r} target="_blank" rel="noopener noreferrer">{r}</a> : r; })()}</td>
                <td>{d.kind === "deploy" && d.status === "succeeded" ? (
                  <button type="button" className="btn btn-danger-outline btn-sm" disabled={stop.isPending} onClick={() => stop.mutate(d)}>Stop</button>
                ) : null}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}

      {confirming ? (
        <div className="modal-backdrop" onClick={() => setConfirming(null)}>
          <div className="modal" role="dialog" aria-modal="true" aria-label="Confirm delivery" onClick={(e) => e.stopPropagation()}>
            <h3>{confirming.kind === "push" ? "Confirm push" : "Confirm deploy"}</h3>
            <p>{describe(confirming, g)}</p>
            <div className="row">
              <button type="button" className="btn btn-primary" disabled={approve.isPending} onClick={() => approve.mutate(confirming)}>
                {confirming.kind === "push" ? "Yes, push" : "Yes, deploy"}
              </button>
              <button type="button" className="btn btn-danger-outline" disabled={reject.isPending} onClick={() => reject.mutate(confirming)}>Reject request</button>
              <button type="button" className="btn btn-secondary" onClick={() => setConfirming(null)}>Decide later</button>
            </div>
          </div>
        </div>
      ) : null}
    </section>
  );
}
