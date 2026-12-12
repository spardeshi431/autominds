interface Row { kind: "hunk" | "add" | "del" | "ctx" | "note"; old?: number; neu?: number; text: string }

function parse(diff: string): Row[] {
  const rows: Row[] = [];
  const lines = diff.split("\n");
  if (lines[lines.length - 1] === "") lines.pop();
  let inHunk = false;
  let o = 0, n = 0;
  for (const line of lines) {
    if (line.startsWith("diff --git ")) { inHunk = false; continue; }
    const h = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (h) { inHunk = true; o = Number(h[1]); n = Number(h[2]); rows.push({ kind: "hunk", text: line }); continue; }
    if (!inHunk) continue;
    if (line.startsWith("+")) rows.push({ kind: "add", neu: n++, text: line.slice(1) });
    else if (line.startsWith("-")) rows.push({ kind: "del", old: o++, text: line.slice(1) });
    else if (line.startsWith("\\")) rows.push({ kind: "note", text: line });
    else rows.push({ kind: "ctx", old: o++, neu: n++, text: line.slice(1) });
  }
  return rows;
}

/** What a file diff with no hunks means (git prints only headers for these). */
export function noHunkNote(diff: string): string {
  if (/^(Binary files |GIT binary patch)/m.test(diff)) return "Binary file — no text diff.";
  if (/^old mode /m.test(diff)) return "Only the file mode changed — no text diff.";
  if (/^new file mode /m.test(diff)) return "New empty file — no text diff.";
  if (/^deleted file mode /m.test(diff)) return "Empty file deleted — no text diff.";
  return "No text changes to show.";
}

export function DiffView({ diff, truncated }: { diff: string; truncated?: boolean }) {
  const rows = parse(diff);
  return (
    <div className="diff">
      <div className="code-scroll">
        <table className="code"><tbody>
          {rows.map((r, i) => r.kind === "hunk" || r.kind === "note" ? (
            <tr key={i} className="diff-hunk"><td colSpan={4} className="muted">{r.text}</td></tr>
          ) : (
            <tr key={i} className={`diff-row ${r.kind === "add" ? "diff-add" : r.kind === "del" ? "diff-del" : ""}`}>
              <td className="code-ln">{r.old ?? ""}</td>
              <td className="code-ln">{r.neu ?? ""}</td>
              <td className="diff-sign">
                {r.kind === "add" ? <>+<span className="sr-only">added</span></> : r.kind === "del" ? <>−<span className="sr-only">removed</span></> : " "}
              </td>
              <td className="code-text">{r.text}</td>
            </tr>
          ))}
        </tbody></table>
      </div>
      {truncated ? <p className="muted">Diff truncated at 300 KB.</p> : null}
    </div>
  );
}
