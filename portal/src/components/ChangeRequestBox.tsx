import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { postChangeRequest } from "../api";
import type { Event } from "../types";

export function ChangeRequestBox({ runId, events }: { runId: string; events: Event[] }) {
  const [text, setText] = useState("");
  const post = useMutation({
    mutationFn: (t: string) => postChangeRequest(runId, t),
    onSuccess: () => setText(""),
  });
  const history = events.filter((e) => e.type.startsWith("change_request.")).slice(-5);
  return (
    <section className="card" aria-label="Change requests">
      <h3>Change request</h3>
      <form onSubmit={(e) => { e.preventDefault(); if (text.trim()) post.mutate(text.trim()); }}>
        <label className="sr-only" htmlFor="cr-text">Change request</label>
        <textarea id="cr-text" className="input" rows={3} value={text} onChange={(e) => setText(e.target.value)}
          placeholder="Ask the factory to change scope mid-run" />
        <div className="row">
          <button type="submit" className="btn btn-primary" disabled={post.isPending || !text.trim()}>Submit change request</button>
          {post.isError ? <span role="alert" className="form-error">{(post.error as Error).message}</span> : null}
        </div>
      </form>
      {history.length ? (
        <ul className="plain-list">
          {history.map((e) => <li key={e.id}><span className="muted">{e.type.replace("change_request.", "")}</span> {e.summary}</li>)}
        </ul>
      ) : null}
    </section>
  );
}
