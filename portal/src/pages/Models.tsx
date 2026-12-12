import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, getModels, getModelSet, getProbe, getProbeSuggested, revertModelSet, runProbe, testModel } from "../api";
import { Badge } from "../components/Badge";
import { ConnectModels } from "../components/ConnectModels";
import { RoleLadders, type Proposal } from "../components/RoleLadders";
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
        <caption className="muted">Score 0 to 1 per check; darker is better (hover a cell for its error). Average latency per model.</caption>
        <thead><tr><th>Model</th>{checks.map((c) => <th key={c}>{c}</th>)}<th>Latency</th></tr></thead>
        <tbody>
          {keys.map((k) => {
            const mine = rows.filter((r) => r.model_key === k);
            const lats = mine.map((r) => r.latency_ms).filter((l): l is number => l != null);
            return (
              <tr key={k}>
                <th scope="row"><code>{k}</code></th>
                {checks.map((c) => {
                  const row = mine.find((r) => r.check_name === c) as (ProbeResult & { error?: string | null }) | undefined;
                  const s = row?.score;
                  return s == null
                    ? <td key={c} className="heat-none">{dash}</td>
                    : <td key={c} className={`heat ${heat(s)}`} title={row?.error ?? undefined}>
                      {s.toFixed(2)}{row?.error?.startsWith("unavailable") ? <div className="muted">{row.error.slice(13)}</div> : null}
                    </td>;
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

function ActiveSetHeader({ source, onReverted }: { source: "portal" | "config"; onReverted: () => void }) {
  const [confirm, setConfirm] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const revert = async () => {
    try {
      await revertModelSet();
      setConfirm(false);
      setError(null);
      onReverted();
    } catch (e) { setError(e instanceof ApiError ? e.detail : (e as Error).message); }
  };
  return (
    <section className="card" aria-labelledby="m-active">
      <h2 id="m-active">Active model set</h2>
      <div className="row">
        <Badge tone={source === "portal" ? "info" : "neutral"}>{source === "portal" ? "Portal" : "Config file"}</Badge>
        {source === "portal" && !confirm ? (
          <button type="button" className="btn btn-secondary btn-sm" onClick={() => setConfirm(true)}>Use config file instead</button>
        ) : null}
      </div>
      {confirm ? (
        <div className="form-warn" role="group" aria-label="Confirm switch to config file">
          <p>This switches the factory back to config/models.yaml now. Stored keys are kept.</p>
          <div className="row">
            <button type="button" className="btn btn-primary btn-sm" onClick={revert}>Confirm switch</button>
            <button type="button" className="btn btn-secondary btn-sm" onClick={() => setConfirm(false)}>Cancel</button>
          </div>
        </div>
      ) : null}
      {error ? <p role="alert" className="form-error">{error}</p> : null}
    </section>
  );
}

const PROBE_MESSAGES: Record<number, string> = { 409: "a probe is already running", 501: "probe not available" };

export default function Models() {
  const qc = useQueryClient();
  const models = useQuery({ queryKey: ["models"], queryFn: getModels });
  const probe = useQuery({ queryKey: ["probe"], queryFn: getProbe });
  const suggested = useQuery({ queryKey: ["probe-suggested"], queryFn: getProbeSuggested, retry: false });
  const modelSet = useQuery({ queryKey: ["model-set"], queryFn: getModelSet });
  const [proposal, setProposal] = useState<Proposal | null>(null);
  const [edits, setEdits] = useState<Record<string, string[]> | null>(null);
  // lives here, not in the panels: saving a config-sourced set remounts Connect models
  const [notice, setNotice] = useState<{ tone: "ok" | "warn"; text: string } | null>(null);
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

  const saved = (text: string) => { setProposal(null); setEdits(null); setNotice({ tone: "ok", text }); };
  const modelsChanged = () => {
    if (!proposal && !edits) return;
    setProposal(null); setEdits(null);
    setNotice({ tone: "warn", text: "Preview cleared — the model list changed" });
  };
  const showProposal = (p: Proposal | null) => { setProposal(p); if (p) setNotice(null); };
  const list = models.data?.models ?? [];
  const providers = [...new Set(list.map((m) => m.provider))].sort();
  const noSuggestion = suggested.error instanceof ApiError && (suggested.error.status === 404 || suggested.error.status === 501);

  return (
    <div className="floor">
      <h1>Models</h1>
      {modelSet.isError ? <p role="alert" className="form-error">{(modelSet.error as Error).message}</p> : null}
      {modelSet.data ? (
        <>
          <ActiveSetHeader source={modelSet.data.source} onReverted={() => {
            setProposal(null); setEdits(null); setNotice(null);
            void qc.invalidateQueries({ queryKey: ["model-set"] });
            void qc.invalidateQueries({ queryKey: ["models"] });
          }} />
          {notice ? <p role="status" className={notice.tone === "ok" ? "form-ok" : "form-warn"}>{notice.text}</p> : null}
          <ConnectModels key={modelSet.data.source} view={modelSet.data} edits={edits} proposal={proposal}
            setProposal={showProposal} setEdits={setEdits} onModelsChanged={modelsChanged} onSaved={saved} />
          <RoleLadders view={modelSet.data} proposal={proposal} edits={edits}
            setProposal={showProposal} setEdits={setEdits} onSaved={saved} />
        </>
      ) : null}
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
            <thead><tr><th>Role</th><th>Ladder</th><th>Why</th></tr></thead>
            <tbody>{Object.entries(suggested.data.roles).map(([r, keys]) => (
              <tr key={r}><td>{r}</td><td>{keys.join(" → ")}</td>
                <td className="muted">{(suggested.data as { reasons?: Record<string, string> }).reasons?.[r] ?? ""}</td></tr>
            ))}</tbody>
          </table>
        ) : null}
      </section>
    </div>
  );
}
