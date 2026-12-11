import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { ApiError, githubConnectToken, githubDevicePoll, githubDeviceStart } from "../api";
import type { DeviceStart } from "../types";
import { Loading } from "./Loading";

const TOKEN_HINT = "Fine-grained: Contents and Pull requests read/write, Metadata read · Classic: repo";

type Phase = "starting" | "waiting" | "expired" | "denied" | "failed" | "unreachable";
const MAX_RETRIES = 3;
const FOCUSABLE = "a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled)";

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
  const dialog = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const opener = document.activeElement as HTMLElement | null;
    dialog.current?.querySelector<HTMLElement>(FOCUSABLE)?.focus();
    return () => opener?.focus?.();
  }, []);

  function trapTab(e: ReactKeyboardEvent<HTMLDivElement>) {
    if (e.key !== "Tab") return;
    const items = Array.from(dialog.current?.querySelectorAll<HTMLElement>(FOCUSABLE) ?? []);
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (e.shiftKey && (document.activeElement === first || document.activeElement === dialog.current)) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }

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
    let failures = 0;
    const schedule = (seconds: number) => { timer = setTimeout(() => void tick(), seconds * 1000); };
    const tick = async () => {
      try {
        const r = await githubDevicePoll();
        if (cancelled) return;
        failures = 0;
        if (r.status === "connected") { connected.current(); return; }
        if (r.status === "expired" || r.status === "denied") { setPhase(r.status); return; }
        schedule(r.interval ?? flow.interval);
      } catch (e) {
        if (cancelled) return;
        const transient = !(e instanceof ApiError) || e.status >= 500;
        if (transient && failures < MAX_RETRIES) { failures += 1; schedule(flow.interval); return; }
        setPhase(transient ? "unreachable" : "failed");
        setError(message(e));
      }
    };
    schedule(flow.interval);
    return () => { cancelled = true; if (timer) clearTimeout(timer); };
  }, [flow, phase]);

  async function submitToken(e: FormEvent) {
    e.preventDefault();
    e.stopPropagation(); // React bubbles portal events to the New Run form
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

  const restart = () => { setFlow(null); setAttempt((n) => n + 1); };
  return createPortal(
    <div className="modal-backdrop" onClick={onClose}>
      <div ref={dialog} className="modal" onKeyDown={trapTab} role="dialog" aria-modal="true" aria-label="Connect with GitHub" onClick={(e) => e.stopPropagation()}>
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
            {phase === "waiting" ? <Loading text="Waiting for approval…" hints={["Enter the code on GitHub, then approve", "We pick it up the moment you approve"]} /> : null}
            {phase === "expired" ? <p role="alert" className="form-error">Code expired — try again</p> : null}
            {phase === "denied" ? <p role="alert" className="form-error">Access denied</p> : null}
            {phase === "unreachable" ? <p role="alert" className="form-error">Couldn't reach the server</p> : null}
            {phase === "failed" ? <p role="alert" className="form-error">{error}</p> : null}
            {phase === "expired" || phase === "denied" || phase === "failed" || phase === "unreachable" ? (
              <button type="button" className="btn btn-secondary" onClick={restart}>Try again</button>
            ) : null}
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
    </div>,
    document.body,
  );
}
