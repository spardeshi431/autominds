import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, getModels, getProbe, getProbeSuggested, runProbe, testModel } from "../api";
import { Badge } from "../components/Badge";
import { dash, money } from "../format";
import type { ModelInfo, ModelTestResult, ProbeResult } from "../types";

function heat(score: number): string {
  return `heat-${Math.min(4, Math.floor(score * 5))}`;
}

function ModelRow({ m }: { m: ModelInfo }) {
  const [result, setResult] = useState<ModelTestResult | { error: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    try { setResult(await testModel(m.key)); }
    catch (e) { setResult({ error: (e as Error).message }); }
    finally { setBusy(false); }
  };
  const failed = result && ("ok" in result ? !result.ok : true);
  return (
    <tr className={m.allowed ? "" : "model-closed"}>
      <td><code>{m.key}</code></td>
      <td>{m.model_id}</td>
      <td>{m.family}</td>
      <td>{money(m.price_in_per_m)} / {money(m.price_out_per_m)}</td>
      <td>
        {m.roles.map((r) => <span key={r} className="strip-chip role-chip">{r}</span>)}
      </td>
      <td>
        {m.open_weight ? <Badge tone="ok">open weight</Badge> : <Badge tone="neutral">closed</Badge>}
        {!m.allowed ? <> <Badge tone="error">refused in competition mode</Badge></> : null}
      </td>
      <td>
        <button type="button" className="btn btn-secondary btn-sm" disabled={busy} aria-label={`Test ${m.key}`} onClick={run}>
          {busy ? "Testing…" : "Test"}
        </button>
        {result && !failed && "ok" in result ? <div className="muted">{result.latency_ms} ms · {result.tokens} tokens</div> : null}
        {result && failed ? <div role="alert" className="form-error test-error">{result.error ?? "test failed"}</div> : null}
      </td>
    </tr>
  );
}

function ProbeGrid({ rows, models }: { rows: ProbeResult[]; models: ModelInfo[] }) {
  const checks = [...new Set(rows.map((r) => r.check_name).filter((c): c is string => !!c))].sort();
  const keys = [...new Set(rows.map((r) => r.model_key).filter((k): k is string => !!k))];
  const order = models.map((m) => m.key);
  keys.sort((a, b) => (order.indexOf(a) + 1 || 999) - (order.indexOf(b) + 1 || 999) || a.localeCompare(b));
  if (keys.length === 0) return <p className="muted">No probe results yet.</p>;
  return (
    <div className="table-scroll">
      <table className="data-table probe-grid">
        <caption className="muted">Score 0 to 1 per check; darker is better. Average latency per model.</caption>
        <thead><tr><th>Model</th>{checks.map((c) => <th key={c}>{c}</th>)}<th>Latency</th></tr></thead>
        <tbody>
          {keys.map((k) => {
            const mine = rows.filter((r) => r.model_key === k);
            const lats = mine.map((r) => r.latency_ms).filter((l): l is number => l != null);
            return (
              <tr key={k}>
                <th scope="row"><code>{k}</code></th>
                {checks.map((c) => {
                  const s = mine.find((r) => r.check_name === c)?.score;
                  return s == null
                    ? <td key={c} className="heat-none">{dash}</td>
                    : <td key={c} className={`heat ${heat(s)}`}>{s.toFixed(2)}</td>;
                })}
                <td>{lats.length ? `${Math.round(lats.reduce((a, b) => a + b, 0) / lats.length)} ms` : dash}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

const PROBE_MESSAGES: Record<number, string> = { 409: "a probe is already running", 501: "probe not available" };

export default function Models() {
  const qc = useQueryClient();
  const models = useQuery({ queryKey: ["models"], queryFn: getModels });
  const probe = useQuery({ queryKey: ["probe"], queryFn: getProbe });
  const suggested = useQuery({ queryKey: ["probe-suggested"], queryFn: getProbeSuggested, retry: false });
  const [probeMsg, setProbeMsg] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);

  const start = async () => {
    setStarting(true);
    try {
      await runProbe();
      setProbeMsg("probe started — refresh in a few minutes");
    } catch (e) {
      setProbeMsg(e instanceof ApiError ? (PROBE_MESSAGES[e.status] ?? e.message) : (e as Error).message);
    } finally { setStarting(false); }
  };
  const refresh = () => { void qc.invalidateQueries({ queryKey: ["probe"] }); void qc.invalidateQueries({ queryKey: ["probe-suggested"] }); };

  const list = models.data?.models ?? [];
  const providers = [...new Set(list.map((m) => m.provider))].sort();
  const roles = Object.entries(models.data?.roles ?? {});
  const noSuggestion = suggested.error instanceof ApiError && (suggested.error.status === 404 || suggested.error.status === 501);

  return (
    <div className="floor">
      <h1>Models</h1>
      <section className="card" aria-labelledby="m-list">
        <h2 id="m-list">Providers and models</h2>
        {models.isError ? <p role="alert" className="form-error">{(models.error as Error).message}</p> : null}
        {providers.map((p) => (
          <div key={p}>
            <h3>{p}</h3>
            <div className="table-scroll">
              <table className="data-table">
                <thead><tr><th>Key</th><th>Model</th><th>Family</th><th>Price in / out per M</th><th>Roles</th><th>Licence</th><th>Test</th></tr></thead>
                <tbody>{list.filter((m) => m.provider === p).map((m) => <ModelRow key={m.key} m={m} />)}</tbody>
              </table>
            </div>
          </div>
        ))}
      </section>
      <section className="card" aria-labelledby="m-roles">
        <h2 id="m-roles">Role ladders</h2>
        <table className="data-table">
          <thead><tr><th>Role</th><th>Ladder (first choice first)</th></tr></thead>
          <tbody>{roles.map(([r, keys]) => <tr key={r}><td>{r}</td><td>{keys.join(" → ")}</td></tr>)}</tbody>
        </table>
      </section>
      <section className="card" aria-labelledby="m-probe">
        <h2 id="m-probe">Probe</h2>
        <div className="row">
          <button type="button" className="btn btn-primary" disabled={starting} onClick={start}>Run probe</button>
          <button type="button" className="btn btn-secondary" onClick={refresh}>Refresh</button>
          {probeMsg ? <span role="status">{probeMsg}</span> : null}
        </div>
        {probe.isError ? <p role="alert" className="form-error">{(probe.error as Error).message}</p> : null}
        <ProbeGrid rows={probe.data ?? []} models={list} />
        <h3>Suggested ladder</h3>
        {noSuggestion ? <p className="muted">No suggestion yet — run the probe</p> : null}
        {suggested.isError && !noSuggestion ? <p role="alert" className="form-error">{(suggested.error as Error).message}</p> : null}
        {suggested.data ? (
          <table className="data-table">
            <caption className="muted">From probe batch {suggested.data.run_id}</caption>
            <thead><tr><th>Role</th><th>Ladder</th></tr></thead>
            <tbody>{Object.entries(suggested.data.roles).map(([r, keys]) => <tr key={r}><td>{r}</td><td>{keys.join(" → ")}</td></tr>)}</tbody>
          </table>
        ) : null}
      </section>
    </div>
  );
}
