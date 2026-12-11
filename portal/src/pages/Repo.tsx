import { useParams, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { ApiError, getRepoFile, getRepoRefs, getRepoTree } from "../api";
import { useRunStream } from "../useRunStream";
import { useStreamInvalidation } from "../useStreamInvalidation";
import { RefSelect } from "../components/RefSelect";
import { FileTree } from "../components/FileTree";
import { FileViewer } from "../components/FileViewer";
import { Loading } from "../components/Loading";

const REPO_EVENTS = /^(task\.status|git\.merge|station\.enter|station\.exit|artifact\.written)$/;

export function errorText(e: unknown): string {
  return e instanceof ApiError && e.status === 504 ? "Git took too long — try again." : (e as Error).message;
}

export default function Repo() {
  const { id = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const stream = useRunStream(id);
  const refsQ = useQuery({
    queryKey: ["repo-refs", id],
    queryFn: async () => {
      try { return await getRepoRefs(id); } catch (e) {
        if (e instanceof ApiError && e.status === 404) return [];
        throw e;
      }
    },
  });
  const refs = refsQ.data ?? [];
  const ref = params.get("ref") ?? (refs.find((r) => r.kind === "target") ?? refs.find((r) => r.kind === "start") ?? refs[0])?.name ?? "";
  const path = params.get("path") ?? "";

  const tree = useQuery({ queryKey: ["repo-tree", id, ref], enabled: ref !== "", queryFn: () => getRepoTree(id, ref) });
  const file = useQuery({ queryKey: ["repo-file", id, ref, path], enabled: ref !== "" && path !== "", queryFn: () => getRepoFile(id, ref, path) });

  useStreamInvalidation(stream.events, [
    { match: (e) => REPO_EVENTS.test(e.type), keys: [["repo-refs", id], ["repo-tree", id], ["repo-file", id], ["repo-compare", id], ["stages", id]] },
  ]);

  const select = (next: Record<string, string | null>) => {
    const p = new URLSearchParams(params);
    for (const [k, v] of Object.entries(next)) { if (v) p.set(k, v); else p.delete(k); }
    setParams(p);
  };
  const error = refsQ.error ?? tree.error ?? file.error;

  return (
    <div className="floor">
      <div className="floor-head">
        <h1>Repo</h1>
        <code>{id}</code>
        <span className={`conn${stream.connected ? " is-live" : ""}`}>{stream.connected ? "live" : "reconnecting…"}</span>
      </div>
      {error ? <p role="alert" className="form-error">{errorText(error)}</p> : null}
      {!refsQ.isLoading && !refsQ.isError && refs.length === 0 ? <p className="muted">This run has no repository to show yet.</p> : null}
      {refs.length > 0 ? (
        <>
          <RefSelect label="Branch or commit" refs={refs} value={ref} onChange={(r) => select({ ref: r, path: null })} />
          <div className="repo-layout">
            <nav className="card repo-tree" aria-label="Files">
              {tree.isLoading ? <Loading text="Loading files…" hints={["Reading the repository tree…", "Big repos take a moment…"]} /> : null}
              {tree.data ? <FileTree entries={tree.data.entries} truncated={tree.data.truncated} selected={path || null} onSelect={(p) => select({ path: p })} /> : null}
            </nav>
            <section className="card repo-file" aria-label="File">
              {file.isLoading ? <Loading text="Loading file…" hints={[]} /> : <FileViewer file={path ? file.data : null} />}
            </section>
          </div>
        </>
      ) : null}
    </div>
  );
}
