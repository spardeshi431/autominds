import { useEffect, useMemo, useState, type KeyboardEvent } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { forkGithubRepo, getGithubBranches, getGithubRepos, lookupGithubRepo } from "../api";
import type { GithubRepo } from "../types";

const MAX_OPTIONS = 100;
const SLUG = /^([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)$/;
const URL_RE = /github\.com[/:]([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+?)(?:\.git)?\/?$/i;

/** `owner/repo` or a github.com URL -> "owner/repo"; anything else -> null. */
export function parseRepoRef(text: string): string | null {
  const t = text.trim();
  const m = URL_RE.exec(t) ?? SLUG.exec(t);
  return m ? `${m[1]}/${m[2].replace(/\.git$/i, "")}` : null;
}

const errText = (e: unknown) => (e as { detail?: string })?.detail ?? (e as Error)?.message ?? "Something went wrong";

/** Repo combobox (filter yours, or look up owner/repo / URL with Enter), branch select and fork. */
export default function RepoPicker({ repo, branch, onRepo, onBranch }: {
  repo: GithubRepo | null;
  branch: string;
  onRepo: (r: GithubRepo | null) => void;
  onBranch: (b: string) => void;
}) {
  const [text, setText] = useState(repo?.full_name ?? "");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const [notice, setNotice] = useState("");

  const repos = useQuery({ queryKey: ["github", "repos"], queryFn: getGithubRepos, staleTime: 60_000 });
  const branches = useQuery({
    queryKey: ["github", "branches", repo?.full_name],
    queryFn: () => getGithubBranches(repo!.full_name),
    enabled: Boolean(repo),
  });

  const matches = useMemo(() => {
    const needle = text.trim().toLowerCase();
    return (repos.data ?? []).filter((r) => r.full_name.toLowerCase().includes(needle)).slice(0, MAX_OPTIONS);
  }, [repos.data, text]);

  const lookup = useMutation({
    mutationFn: (name: string) => lookupGithubRepo(name),
    onSuccess: (r) => pick(r),
  });
  const fork = useMutation({
    mutationFn: (name: string) => forkGithubRepo(name),
    onSuccess: (r) => {
      if (!r.ready) { setNotice("GitHub is still creating the fork — try again in a minute."); return; }
      setNotice("");
      pick({ full_name: r.full_name, default_branch: r.default_branch, private: repo?.private ?? false, can_push: true });
    },
  });

  function pick(r: GithubRepo) {
    setText(r.full_name);
    setOpen(false);
    setActive(-1);
    setNotice("");
    lookup.reset();
    onRepo(r);
    onBranch(r.default_branch ?? "main");
  }

  // Once branches load, keep the selection valid (a fork's default may be unknown).
  useEffect(() => {
    const list = branches.data;
    if (list?.length && !list.includes(branch)) {
      onBranch(repo?.default_branch && list.includes(repo.default_branch) ? repo.default_branch : list[0]);
    }
  }, [branches.data]); // eslint-disable-line react-hooks/exhaustive-deps

  function onKey(e: KeyboardEvent<HTMLInputElement>) {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setOpen(true);
      setActive((i) => Math.min(i + 1, matches.length - 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActive((i) => Math.max(i - 1, 0));
    } else if (e.key === "Escape") {
      setOpen(false);
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (active >= 0 && matches[active]) { pick(matches[active]); return; }
      const ref = parseRepoRef(text);
      if (!ref) return;
      const known = (repos.data ?? []).find((r) => r.full_name.toLowerCase() === ref.toLowerCase());
      if (known) pick(known);
      else lookup.mutate(ref);
    }
  }

  const options = branches.data ?? (branch ? [branch] : []);
  const listId = "repo-listbox";
  return (
    <div>
      <div className="field combo">
        <label htmlFor="repo-combobox">Repository</label>
        <input
          id="repo-combobox" className="input" role="combobox" aria-expanded={open} aria-controls={listId}
          aria-autocomplete="list" aria-activedescendant={active >= 0 ? `repo-opt-${active}` : undefined}
          autoComplete="off" value={text} placeholder="Filter your repos, or owner/repo or a GitHub URL, then Enter"
          onChange={(e) => {
            setText(e.target.value);
            setOpen(true);
            setActive(-1);
            if (repo) onRepo(null);
          }}
          onFocus={() => setOpen(true)}
          onBlur={() => setOpen(false)}
          onKeyDown={onKey}
        />
        {open ? (
          <ul id={listId} role="listbox" aria-label="Repositories" className="combo-list">
            {repos.isLoading ? <li className="combo-empty" role="presentation">Loading…</li> : null}
            {!repos.isLoading && matches.length === 0 ? (
              <li className="combo-empty" role="presentation">No repositories found</li>
            ) : null}
            {matches.map((r, i) => (
              <li key={r.full_name} id={`repo-opt-${i}`} role="option" aria-selected={i === active}
                className="combo-option" onMouseDown={(e) => { e.preventDefault(); pick(r); }}>
                {r.full_name}{r.private ? " (private)" : ""}
              </li>
            ))}
          </ul>
        ) : null}
      </div>
      {repos.isError ? <p role="alert" className="form-error">{errText(repos.error)}</p> : null}
      {lookup.isError ? <p role="alert" className="form-error">{errText(lookup.error)}</p> : null}

      {repo ? (
        <>
          <label className="field">
            <span>Branch</span>
            <select className="input" value={branch} onChange={(e) => onBranch(e.target.value)}>
              {options.map((b) => <option key={b} value={b}>{b}</option>)}
            </select>
          </label>
          {branches.isError ? <p role="alert" className="form-error">{errText(branches.error)}</p> : null}
          {!repo.can_push ? (
            <div className="row">
              <span>You can't push to {repo.full_name}.</span>
              <button type="button" className="btn btn-secondary" disabled={fork.isPending}
                onClick={() => fork.mutate(repo.full_name)}>
                {fork.isPending ? "Forking…" : "Fork to my account"}
              </button>
            </div>
          ) : null}
          {notice ? <p className="form-warn">{notice}</p> : null}
          {fork.isError ? <p role="alert" className="form-error">{errText(fork.error)}</p> : null}
        </>
      ) : null}
    </div>
  );
}
