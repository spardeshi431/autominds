import { useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createRun, getEnvironments, getGithubStatus, githubDisconnect } from "../api";
import type { DeliveryKind, GithubRepo, StopAfter } from "../types";
import GitHubConnect from "../components/GitHubConnect";
import RepoPicker from "../components/RepoPicker";
import { STOP_AFTER_LABEL, STOP_ORDER, excludedByStop } from "../runOptions";

type Source = "github" | "url" | "empty";
const SOURCES: [Source, string][] = [["github", "GitHub"], ["url", "Paste URL"], ["empty", "Empty repo"]];
const REVIEW_MODE_HINT = "pushes each task's branch and opens stacked PRs; the target branch is never touched";

const HHMM = /^([01]\d|2[0-3]):[0-5]\d$/;

const DELIVERIES: [DeliveryKind, string, string][] = [
  ["local", "Keep changes local", "Merged work stays on the target branch on this machine. Nothing is pushed or deployed."],
  ["push", "Commit and push to the Git remote", "When the run finishes, a push request waits for your approval on the run page."],
  ["deploy", "Deploy to an environment", "When the run finishes, a deploy request waits for your approval. Deploying never pushes."],
];

export default function NewRun() {
  const navigate = useNavigate();
  const [repoUrl, setRepoUrl] = useState("");
  const qc = useQueryClient();
  const status = useQuery({ queryKey: ["github", "status"], queryFn: getGithubStatus });
  const connected = Boolean(status.data?.connected);
  const [picked, setPicked] = useState<Source | null>(null);
  // No default until the status has loaded, so the selection never flips from url to github.
  const chosen: Source | null = picked ?? (status.isPending ? null : connected ? "github" : "url");
  const source: Source = chosen ?? "url";
  const [ghRepo, setGhRepo] = useState<GithubRepo | null>(null);
  const [ghBranch, setGhBranch] = useState("");
  const [connecting, setConnecting] = useState(false);
  const [reviewChoice, setReviewChoice] = useState<boolean | null>(null);
  const [branch, setBranch] = useState("main");
  const [problem, setProblem] = useState("");
  const [standards, setStandards] = useState<File[]>([]);
  const [freeze, setFreeze] = useState("");
  const [checkpoint, setCheckpoint] = useState("");
  const [stopAfter, setStopAfter] = useState<StopAfter>("full");
  const [push, setPush] = useState(true);
  const [finalQa, setFinalQa] = useState(true);
  const [deploy, setDeploy] = useState(true);
  const [delivery, setDelivery] = useState<DeliveryKind>("local");
  const [deployEnv, setDeployEnv] = useState("local");
  const envs = useQuery({ queryKey: ["environments"], queryFn: getEnvironments, retry: false });
  const [errors, setErrors] = useState<string[]>([]);

  const start = useMutation({
    mutationFn: createRun,
    onSuccess: (r) => navigate(`/runs/${r.run_id}`),
  });

  const disconnect = useMutation({
    mutationFn: githubDisconnect,
    onSuccess: () => {
      setGhRepo(null);
      setPicked("github");
      void qc.invalidateQueries({ queryKey: ["github"] });
    },
  });

  const reviewReason =
    source !== "github" || !ghRepo ? "Pick a repository from GitHub to review on pull requests"
    : !push && !excludedByStop(stopAfter, "push") ? "Turn on Push task branches to review on GitHub"
    : stopAfter === "spec" || stopAfter === "plan" ? "Not available when the run stops before development"
    : "";
  const reviewEnabled = !reviewReason;
  const reviewChecked = reviewEnabled && (reviewChoice ?? stopAfter !== "review");

  async function loadProblem(file: File | undefined) {
    if (file) setProblem(await file.text());
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    const found: string[] = [];
    if (!problem.trim()) found.push("Problem statement is required");
    if (source === "url" && !repoUrl.trim()) found.push("Give a repository URL");
    if (source === "github" && !ghRepo) found.push("Pick a repository from GitHub");
    if (freeze && !HHMM.test(freeze)) found.push("Freeze time must be HH:MM");
    if (checkpoint && !HHMM.test(checkpoint)) found.push("Checkpoint time must be HH:MM");
    setErrors(found);
    if (found.length) return;

    const form = new FormData();
    form.set("problem", problem);
    if (source === "empty") form.set("empty", "true");
    else if (source === "url") form.set("repo_url", repoUrl.trim());
    else form.set("github_repo", ghRepo!.full_name);
    form.set("target_branch", (source === "github" ? ghBranch : branch).trim() || "main");
    if (reviewChecked) form.set("github_review", "true");
    if (freeze) form.set("freeze_at", freeze);
    if (checkpoint) form.set("checkpoint_at", checkpoint);
    if (stopAfter !== "full") form.set("stop_after", stopAfter);
    // Toggles the chosen "Run until" excludes are never sent.
    if (!push && !excludedByStop(stopAfter, "push")) form.set("push", "false");
    if (!finalQa && !excludedByStop(stopAfter, "final_qa")) form.set("final_qa", "false");
    if (!deploy && !excludedByStop(stopAfter, "deploy")) form.set("deploy", "false");
    if (stopAfter === "full" || stopAfter === "merge") {
      form.set("delivery", delivery);
      if (delivery === "deploy") form.set("deploy_env", deployEnv);
    }
    for (const f of standards) form.append("standards", f);
    start.mutate(form);
  }

  return (
    <form className="card form" onSubmit={submit} noValidate>
      <h1>New Run</h1>

      <fieldset className="field">
        <legend>Repository source</legend>
        <div className="row">
          {SOURCES.map(([k, label]) => (
            <label key={k} className="check">
              <input type="radio" name="repo-source" checked={chosen === k} onChange={() => setPicked(k)} />
              <span>{label}</span>
            </label>
          ))}
        </div>
      </fieldset>
      {source === "github" ? (
        connected ? (
          <div>
            <p className="row">
              <span>Connected as @{status.data?.login}</span>
              <span aria-hidden="true">&middot;</span>
              <button type="button" className="btn btn-secondary btn-sm" disabled={disconnect.isPending}
                onClick={() => disconnect.mutate()}>Disconnect</button>
            </p>
            {disconnect.isError ? <p role="alert" className="form-error">{(disconnect.error as Error & { detail?: string }).detail ?? disconnect.error.message}</p> : null}
            <RepoPicker repo={ghRepo} branch={ghBranch} onRepo={setGhRepo} onBranch={setGhBranch} />
          </div>
        ) : (
          <div className="row">
            <button type="button" className="btn btn-secondary" disabled={status.isLoading} onClick={() => setConnecting(true)}>
              Connect with GitHub
            </button>
          </div>
        )
      ) : null}
      {source === "url" ? (
        <>
          <label className="field">
            <span>Repository URL</span>
            <input className="input" value={repoUrl} onChange={(e) => setRepoUrl(e.target.value)}
              placeholder="https://github.com/org/repo.git" />
          </label>
        </>
      ) : null}
      {source !== "github" ? (
        <label className="field">
          <span>Target branch</span>
          <input className="input" value={branch} onChange={(e) => setBranch(e.target.value)} />
        </label>
      ) : null}
      {connecting ? (
        <GitHubConnect clientIdSet={Boolean(status.data?.client_id_set)} onClose={() => { setConnecting(false); void qc.invalidateQueries({ queryKey: ["github"] }); }}
          onConnected={() => {
            setConnecting(false);
            void qc.invalidateQueries({ queryKey: ["github"] });
          }} />
      ) : null}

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
          <select className="input" value={stopAfter} onChange={(e) => { setStopAfter(e.target.value as StopAfter); setReviewChoice(null); }}>
            {STOP_ORDER.map((k) => <option key={k} value={k}>{STOP_AFTER_LABEL[k]}</option>)}
          </select>
        </label>
        {([
          ["Push task branches (for GitHub review)", "push", push, setPush],
          ["Final QA", "final_qa", finalQa, setFinalQa],
          ["Smoke run (start the app, check it, stop it)", "deploy", deploy, setDeploy],
        ] as const).map(([label, key, value, set]) => {
          const off = excludedByStop(stopAfter, key);
          return (
            <label key={key} className={`check${off ? " muted" : ""}`}>
              <input type="checkbox" checked={value} disabled={off} onChange={(e) => set(e.target.checked)} />
              <span>{label}</span>
            </label>
          );
        })}
        <label className={`check${reviewEnabled ? "" : " muted"}`}>
          <input type="checkbox" checked={reviewChecked} disabled={!reviewEnabled}
            onChange={(e) => setReviewChoice(e.target.checked)} />
          <span>Review on GitHub (pull requests)</span>
        </label>
        {!reviewEnabled ? <p className="muted">{reviewReason}</p> : null}
        {reviewEnabled && stopAfter === "review" ? <p className="muted">{REVIEW_MODE_HINT}</p> : null}
        {stopAfter !== "full" ? (
          <p className="muted">
            {stopAfter === "merge" ? "This run stops before final QA and deploy." : "This run stops before merging."}
          </p>
        ) : null}
      </fieldset>

      <fieldset className="field">
        <legend>Delivery</legend>
        {DELIVERIES.map(([key, label, hint]) => (
          <label key={key} className="check">
            <input type="radio" name="delivery" value={key} checked={delivery === key}
              disabled={stopAfter !== "full" && stopAfter !== "merge" && key !== "local"}
              onChange={() => setDelivery(key)} />
            <span>{label}<br /><span className="muted">{hint}</span></span>
          </label>
        ))}
        {delivery === "deploy" ? (
          <label className="field">
            <span>Environment</span>
            <select className="input" value={deployEnv} onChange={(e) => setDeployEnv(e.target.value)}>
              {(envs.data ?? [{ name: "local", description: "" }]).map((e) => (
                <option key={e.name} value={e.name}>{e.name}{e.description ? ` · ${e.description}` : ""}</option>
              ))}
            </select>
          </label>
        ) : null}
        {stopAfter !== "full" && stopAfter !== "merge" ? <p className="muted">This run does not merge, so it keeps everything local.</p> : null}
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
