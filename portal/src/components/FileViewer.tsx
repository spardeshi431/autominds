import { bytes } from "../format";
import type { RepoFile } from "../types";

export function FileViewer({ file }: { file: RepoFile | null | undefined }) {
  if (!file) return <div className="empty-state"><span className="empty-icon" aria-hidden="true" /><p className="muted">Pick a file to view it.</p></div>;
  const lines = (file.text ?? "").split("\n");
  if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
  return (
    <div className="fv">
      <div className="fv-head">
        <span className="fv-dots" aria-hidden="true"><i /><i /><i /></span>
        <code>{file.path}</code>
        <span className="fv-meta">{file.binary ? null : `${lines.length} lines · `}{file.size != null ? bytes(file.size) : null}</span>
      </div>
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
