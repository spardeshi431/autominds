import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { NavLink, useMatch } from "react-router-dom";

import { getMe, logout } from "../api";

const link = ({ isActive }: { isActive: boolean }) => `sidebar-link${isActive ? " active" : ""}`;

export function Nav() {
  const run = useMatch("/runs/:id/*");
  const id = run?.params.id;
  const me = useQuery({ queryKey: ["auth-me"], queryFn: getMe, staleTime: 60_000 });
  const user = me.data?.enabled ? me.data.user : null;
  const [signingOut, setSigningOut] = useState(false);
  const [signOutFailed, setSignOutFailed] = useState(false);
  const signOut = async () => {
    setSigningOut(true);
    setSignOutFailed(false);
    try {
      await logout();
    } catch {
      setSigningOut(false);
      setSignOutFailed(true);
      return;
    }
    window.location.assign("/auth/signed-out");
  };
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
            <li><NavLink to={`/runs/${id}/reporting`} className={link}>Reporting</NavLink></li>
          </ul>
        </>
      ) : null}
      {user ? (
        <div className="nav-user">
          {user.picture ? (
            <img className="nav-user-avatar" src={user.picture} alt="" />
          ) : (
            <span className="nav-user-avatar" aria-hidden="true">{(user.name || user.email).charAt(0).toUpperCase()}</span>
          )}
          <span className="nav-user-name" title={user.email}>{user.name || user.email}</span>
          <button type="button" className="nav-user-signout" onClick={signOut} disabled={signingOut}>Sign out</button>
          {signOutFailed ? <p role="alert" className="nav-user-error">Couldn't sign out — try again.</p> : null}
        </div>
      ) : null}
    </nav>
  );
}
