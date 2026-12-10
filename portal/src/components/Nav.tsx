import { NavLink, useMatch } from "react-router-dom";

const link = ({ isActive }: { isActive: boolean }) => `sidebar-link${isActive ? " active" : ""}`;

export function Nav() {
  const run = useMatch("/runs/:id/*");
  const id = run?.params.id;
  return (
    <nav className="sidebar" aria-label="Primary">
      <ul>
        <li><NavLink to="/" end className={link}>Runs</NavLink></li>
        <li><NavLink to="/new" className={link}>New Run</NavLink></li>
        <li><NavLink to="/models" className={link}>Models</NavLink></li>
        <li><NavLink to="/bench" className={link}>Bench</NavLink></li>
      </ul>
      {id ? (
        <>
          <div className="sidebar-title">Run {id}</div>
          <ul>
            <li><NavLink to={`/runs/${id}`} end className={link}>Floor</NavLink></li>
            <li><NavLink to={`/runs/${id}/observability`} className={link}>Observability</NavLink></li>
            <li><NavLink to={`/runs/${id}/transcripts`} className={link}>Transcripts</NavLink></li>
            <li><NavLink to={`/runs/${id}/repo`} className={link}>Repo</NavLink></li>
            <li><NavLink to={`/runs/${id}/changes`} className={link}>Changes</NavLink></li>
          </ul>
        </>
      ) : null}
    </nav>
  );
}
