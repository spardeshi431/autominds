import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { control } from "../api";
import type { ControlAction, StopPending } from "../types";

const ALLOWED: Record<ControlAction, string[]> = {
  pause: ["running"],
  resume: ["failed", "paused"],
  abort: ["created", "running", "paused", "failed"],
};
const STOPPING: Record<"pause" | "abort", string> = {
  abort: "Aborting… stopping the current step",
  pause: "Pausing… after the current step",
};

export function Controls({ runId, status, stopPending }: { runId: string; status: string | null; stopPending: StopPending }) {
  const client = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const act = useMutation({
    mutationFn: (a: ControlAction) => control(runId, a),
    onSettled: () => { setConfirming(false); return client.invalidateQueries({ queryKey: ["run", runId] }); },
  });
  // Already on its way: a pending abort blocks Pause and Abort, a pending pause blocks Pause
  // (Abort stays, to upgrade it).
  const pending = (a: ControlAction) => (a === "pause" && stopPending !== null) || (a === "abort" && stopPending === "abort");
  const can = (a: ControlAction) => !act.isPending && !pending(a) && status !== null && ALLOWED[a].includes(status);
  return (
    <div className="controls">
      <div className="row">
        <button type="button" className="btn btn-secondary" disabled={!can("pause")} onClick={() => act.mutate("pause")}>Pause</button>
        <button type="button" className="btn btn-secondary" disabled={!can("resume")} onClick={() => act.mutate("resume")}>Resume</button>
        {confirming ? (
          <>
            <button type="button" className="btn btn-danger" disabled={!can("abort")} onClick={() => act.mutate("abort")}>Confirm abort</button>
            <button type="button" className="btn btn-secondary" onClick={() => setConfirming(false)}>Cancel</button>
          </>
        ) : (
          <button type="button" className="btn btn-danger-outline" disabled={!can("abort")} onClick={() => setConfirming(true)}>Abort</button>
        )}
      </div>
      {stopPending ? <p role="status" className="form-warn">{STOPPING[stopPending]}</p> : null}
      <p className="muted">Manual controls are recorded as human interventions.</p>
      {act.isError ? <p role="alert" className="form-error">{(act.error as Error).message}</p> : null}
    </div>
  );
}
