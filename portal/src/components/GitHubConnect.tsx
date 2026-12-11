import { useEffect, useRef, useState, type FormEvent } from "react";
import { githubConnectToken, githubDevicePoll, githubDeviceStart } from "../api";
import type { DeviceStart } from "../types";

const TOKEN_HINT = "Fine-grained: Contents and Pull requests read/write, Metadata read · Classic: repo";

type Phase = "starting" | "waiting" | "expired" | "denied" | "failed";

function message(e: unknown): string {
  const d = (e as { detail?: string })?.detail;
  return d ?? (e as Error)?.message ?? "Something went wrong";
}

/** Modal: device-flow sign-in (polled at the server's interval while open) or a pasted token. */
export default function GitHubConnect({ clientIdSet, onClose, onConnected }: {
  clientIdSet: boolean;
  onClose: () => void;
  onConnected: () => void;
}) {
  const [flow, setFlow] = useState<DeviceStart | null>(null);
  const [phase, setPhase] = useState<Phase>("starting");
  const [error, setError] = useState("");
  const [tokenMode, setTokenMode] = useState(!clientIdSet);
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const connected = useRef(onConnected);
  connected.current = onConnected;

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  useEffect(() => {
    if (!clientIdSet) return;
    let cancelled = false;
    setPhase("starting");
    setError("");
    githubDeviceStart().then((f) => {
      if (cancelled) return;
      setFlow(f);
      setPhase("waiting");
    }, (e) => {
      if (cancelled) return;
      setPhase("failed");
      setError(message(e));
    });
    return () => { cancelled = true; };
  }, [clientIdSet, attempt]);

  useEffect(() => {
    if (!flow || phase !== "waiting") return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const schedule = (seconds: number) => { timer = setTimeout(() => void tick(), seconds * 1000); };
    const tick = async () => {
      try {
        const r = await githubDevicePoll();
        if (cancelled) return;
        if (r.status === "connected") { connected.current(); return; }
        if (r.status === "expired" || r.status === "denied") { setPhase(r.status); return; }
        schedule(r.interval ?? flow.interval);
      } catch (e) {
        if (cancelled) return;
        setPhase("failed");
        setError(message(e));
      }
    };
    schedule(flow.interval);
    return () => { cancelled = true; if (timer) clearTimeout(timer); };
  }, [flow, phase]);

  async function submitToken(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await githubConnectToken(token);
      onConnected();
    } catch (err) {
      setError(message(err));
      setBusy(false);
    }
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" role="dialog" aria-modal="true" aria-label="Connect with GitHub" onClick={(e) => e.stopPropagation()}>
        <h3>Connect with GitHub</h3>
        {clientIdSet ? (
          <section aria-label="Sign in with GitHub">
            <h4>Sign in with GitHub</h4>
            {flow ? (
              <>
                <p className="muted">Enter this code on GitHub:</p>
                <p className="device-code" aria-label="Device code">{flow.user_code}</p>
                <p><a href={flow.verification_uri} target="_blank" rel="noreferrer">{flow.verification_uri}</a></p>
              </>
            ) : null}
            {phase === "starting" ? <p className="muted">Starting…</p> : null}
            {phase === "waiting" ? <p className="muted">Waiting for approval…</p> : null}
            {phase === "expired" ? <p role="alert" className="form-error">Code expired — try again</p> : null}
            {phase === "denied" ? <p role="alert" className="form-error">Access denied</p> : null}
            {phase === "expired" || phase === "denied" ? (
              <button type="button" className="btn btn-secondary" onClick={() => { setFlow(null); setAttempt((n) => n + 1); }}>Try again</button>
            ) : null}
            {phase === "failed" && !tokenMode ? <p role="alert" className="form-error">{error}</p> : null}
          </section>
        ) : <p className="muted">Set GITHUB_CLIENT_ID to enable Sign in with GitHub</p>}

        {clientIdSet && !tokenMode ? (
          <div className="row">
            <button type="button" className="btn btn-secondary" onClick={() => setTokenMode(true)}>Use a token instead</button>
          </div>
        ) : null}
        {tokenMode ? (
          <form onSubmit={(e) => void submitToken(e)}>
            <label className="field">
              <span>GitHub token</span>
              <input className="input" type="password" autoComplete="off" value={token} onChange={(e) => setToken(e.target.value)} />
            </label>
            <p className="muted">{TOKEN_HINT}</p>
            {error ? <p role="alert" className="form-error">{error}</p> : null}
            <button type="submit" className="btn btn-primary" disabled={busy || !token.trim()}>Connect</button>
          </form>
        ) : null}
        <div className="row">
          <button type="button" className="btn btn-secondary" onClick={onClose}>Close</button>
        </div>
      </div>
    </div>
  );
}
