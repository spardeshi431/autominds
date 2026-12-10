import { useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { useMutation } from "@tanstack/react-query";
import { createRun } from "../api";
import type { StopAfter } from "../types";
import { STOP_AFTER_LABEL, STOP_ORDER, excludedByStop } from "../runOptions";

const HHMM = /^([01]\d|2[0-3]):[0-5]\d$/;

export default function NewRun() {
  const navigate = useNavigate();
  const [repoUrl, setRepoUrl] = useState("");
  const [empty, setEmpty] = useState(false);
  const [branch, setBranch] = useState("main");
  const [problem, setProblem] = useState("");
  const [standards, setStandards] = useState<File[]>([]);
  const [freeze, setFreeze] = useState("");
  const [checkpoint, setCheckpoint] = useState("");
  const [stopAfter, setStopAfter] = useState<StopAfter>("full");
  const [push, setPush] = useState(true);
  const [finalQa, setFinalQa] = useState(true);
  const [deploy, setDeploy] = useState(true);
  const [errors, setErrors] = useState<string[]>([]);

  const start = useMutation({
    mutationFn: createRun,
    onSuccess: (r) => navigate(`/runs/${r.run_id}`),
  });

  async function loadProblem(file: File | undefined) {
    if (file) setProblem(await file.text());
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    const found: string[] = [];
    if (!problem.trim()) found.push("Problem statement is required");
    if (empty === Boolean(repoUrl.trim())) found.push("Give a repository URL or tick Empty repo");
    if (freeze && !HHMM.test(freeze)) found.push("Freeze time must be HH:MM");
    if (checkpoint && !HHMM.test(checkpoint)) found.push("Checkpoint time must be HH:MM");
    setErrors(found);
    if (found.length) return;

    const form = new FormData();
    form.set("problem", problem);
    if (empty) form.set("empty", "true");
    else form.set("repo_url", repoUrl.trim());
    form.set("target_branch", branch.trim() || "main");
    if (freeze) form.set("freeze_at", freeze);
    if (checkpoint) form.set("checkpoint_at", checkpoint);
    if (stopAfter !== "full") form.set("stop_after", stopAfter);
    if (!push) form.set("push", "false");
    if (!finalQa) form.set("final_qa", "false");
    if (!deploy) form.set("deploy", "false");
    for (const f of standards) form.append("standards", f);
    start.mutate(form);
  }

  return (
    <form className="card form" onSubmit={submit} noValidate>
      <h1>New Run</h1>

      <label className="field">
        <span>Repository URL</span>
        <input className="input" value={repoUrl} disabled={empty} onChange={(e) => setRepoUrl(e.target.value)}
          placeholder="https://github.com/org/repo.git" />
      </label>
      <label className="check">
        <input type="checkbox" checked={empty} onChange={(e) => setEmpty(e.target.checked)} />
        <span>Empty repo</span>
      </label>
      <label className="field">
        <span>Target branch</span>
        <input className="input" value={branch} onChange={(e) => setBranch(e.target.value)} />
      </label>

      <label className="field">
        <span>Problem statement</span>
        <textarea className="input" rows={10} value={problem} onChange={(e) => setProblem(e.target.value)} />
      </label>
      <label className="field">
        <span>Upload problem (.md or .txt)</span>
        <input type="file" accept=".md,.txt,text/markdown,text/plain" onChange={(e) => void loadProblem(e.target.files?.[0])} />
      </label>
      <label className="field">
        <span>Standards and skills files</span>
        <input type="file" multiple onChange={(e) => setStandards(Array.from(e.target.files ?? []))} />
      </label>

      <div className="row">
        <label className="field grow">
          <span>Freeze time</span>
          <input className="input" value={freeze} onChange={(e) => setFreeze(e.target.value)} placeholder="15:30" />
        </label>
        <label className="field grow">
          <span>Checkpoint time</span>
          <input className="input" value={checkpoint} onChange={(e) => setCheckpoint(e.target.value)} placeholder="13:30" />
        </label>
      </div>
      <p className="muted">Leave empty to use the event-day defaults (Sat 12 Dec); set times for a rehearsal.</p>

      <fieldset className="field">
        <legend>Pipeline</legend>
        <label className="field">
          <span>Run until</span>
          <select className="input" value={stopAfter} onChange={(e) => setStopAfter(e.target.value as StopAfter)}>
            {STOP_ORDER.map((k) => <option key={k} value={k}>{STOP_AFTER_LABEL[k]}</option>)}
          </select>
        </label>
        {([
          ["Push to remote", "push", push, setPush],
          ["Final QA", "final_qa", finalQa, setFinalQa],
          ["Deploy", "deploy", deploy, setDeploy],
        ] as const).map(([label, key, value, set]) => {
          const off = excludedByStop(stopAfter, key);
          return (
            <label key={key} className={`check${off ? " muted" : ""}`}>
              <input type="checkbox" checked={value} disabled={off} onChange={(e) => set(e.target.checked)} />
              <span>{label}</span>
            </label>
          );
        })}
        {stopAfter !== "full" ? (
          <p className="muted">
            {stopAfter === "merge" ? "This run stops before final QA and deploy." : "This run stops before merging."}
          </p>
        ) : null}
      </fieldset>

      {errors.length ? <ul role="alert" className="form-error">{errors.map((x) => <li key={x}>{x}</li>)}</ul> : null}
      {start.isError ? <p role="alert" className="form-error">{(start.error as Error & { detail?: string }).detail ?? start.error.message}</p> : null}

      <div className="row">
        <button type="submit" className="btn btn-primary" disabled={start.isPending}>
          {start.isPending ? "Starting…" : "Start run"}
        </button>
      </div>
    </form>
  );
}
