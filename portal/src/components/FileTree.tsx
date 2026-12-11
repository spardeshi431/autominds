import { useState } from "react";
import { bytes } from "../format";
import type { RepoTreeEntry } from "../types";

// short type badge drawn by CSS from data-ext (no text in the DOM)
const ext = (name: string) => { const i = name.lastIndexOf("."); return (i > 0 ? name.slice(i + 1) : name).slice(0, 4).toLowerCase(); };

interface Node { name: string; path: string; size?: number | null; children?: Node[] }

function build(entries: RepoTreeEntry[]): Node[] {
  const root: Node = { name: "", path: "", children: [] };
  for (const e of entries) {
    const parts = e.path.split("/");
    let cur = root;
    parts.forEach((name, i) => {
      const path = parts.slice(0, i + 1).join("/");
      if (i === parts.length - 1) { cur.children!.push({ name, path, size: e.size }); return; }
      let next = cur.children!.find((c) => c.children && c.name === name);
      if (!next) { next = { name, path, children: [] }; cur.children!.push(next); }
      cur = next;
    });
  }
  const sort = (n: Node) => {
    n.children!.sort((a, b) => (a.children ? 0 : 1) - (b.children ? 0 : 1) || a.name.localeCompare(b.name));
    n.children!.forEach((c) => c.children && sort(c));
  };
  sort(root);
  return root.children!;
}

function Level({ nodes, selected, onSelect, open, toggle }: {
  nodes: Node[]; selected: string | null; onSelect: (p: string) => void; open: Set<string>; toggle: (p: string) => void;
}) {
  return (
    <ul className="ft-list">
      {nodes.map((n) => n.children ? (
        <li key={n.path}>
          <button type="button" className="ft-item ft-folder" aria-expanded={open.has(n.path)} onClick={() => toggle(n.path)}>
            <span aria-hidden="true">{open.has(n.path) ? "▾" : "▸"}</span> {n.name}
          </button>
          {open.has(n.path) ? <Level nodes={n.children} selected={selected} onSelect={onSelect} open={open} toggle={toggle} /> : null}
        </li>
      ) : (
        <li key={n.path}>
          <button type="button" className="ft-item" aria-current={n.path === selected ? "true" : undefined} onClick={() => onSelect(n.path)}>
            <span className="ft-icon" data-ext={ext(n.name)} aria-hidden="true" />
            <span className="ft-name">{n.name}</span>{n.size != null ? <span className="ft-size"> {bytes(n.size)}</span> : null}
          </button>
        </li>
      ))}
    </ul>
  );
}

export function FileTree({ entries, truncated, selected, onSelect }: {
  entries: RepoTreeEntry[]; truncated: boolean; selected: string | null; onSelect: (path: string) => void;
}) {
  const [open, setOpen] = useState<Set<string>>(new Set());
  const toggle = (p: string) => setOpen((prev) => { const n = new Set(prev); if (n.has(p)) n.delete(p); else n.add(p); return n; });
  return (
    <div className="ft">
      <Level nodes={build(entries)} selected={selected} onSelect={onSelect} open={open} toggle={toggle} />
      {truncated ? <p className="muted">Showing the first 5 000 files.</p> : null}
    </div>
  );
}
