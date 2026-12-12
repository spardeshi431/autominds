import type { RepoFile } from "../types";

export function FileViewer({ file }: { file: RepoFile | null | undefined }) {
  if (!file) return <p className="muted">Pick a file to view it.</p>;
  const lines = (file.text ?? "").split("\n");
  if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
  return (
    <div className="fv">
      <div className="fv-head"><code>{file.path}</code>{file.size != null ? <span className="muted">{file.size} bytes</span> : null}</div>
      {file.binary ? <p className="muted">{`Binary file — not shown (${file.size ?? 0} bytes).`}</p> : (
        <>
          {file.truncated ? <p className="muted">Showing the first 200 KB of this file.</p> : null}
          <div className="code-scroll">
            <table className="code"><tbody>
              {lines.map((l, i) => (
                <tr key={i}><td className="code-ln">{i + 1}</td><td className="code-text">{l}</td></tr>
              ))}
            </tbody></table>
          </div>
        </>
      )}
    </div>
  );
}
