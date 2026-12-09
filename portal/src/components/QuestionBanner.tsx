import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, answerQuestion, getQuestions } from "../api";
import { mmss } from "../format";

function useSecondsLeft(deadline: string | null): number | null {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!deadline) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [deadline]);
  if (!deadline) return null;
  const end = Date.parse(deadline);
  return Number.isNaN(end) ? null : Math.max(0, Math.ceil((end - now) / 1000));
}

export function QuestionBanner({ runId }: { runId: string }) {
  const client = useQueryClient();
  const questions = useQuery({ queryKey: ["questions", runId], queryFn: () => getQuestions(runId) });
  const open = (questions.data ?? []).filter((q) => q.status === "open").sort((a, b) => a.id - b.id)[0];
  const [text, setText] = useState("");
  const [closed, setClosed] = useState(false);
  const left = useSecondsLeft(open?.deadline ?? null);

  const answer = useMutation({
    mutationFn: ({ id, value }: { id: number; value: string }) => answerQuestion(id, value),
    onSuccess: () => { setText(""); setClosed(false); },
    onError: (e) => { if (e instanceof ApiError && e.status === 409) setClosed(true); },
    onSettled: () => client.invalidateQueries({ queryKey: ["questions", runId] }),
  });

  if (!open) return closed ? <p role="status" className="muted">question already closed</p> : null;
  const send = (value: string) => answer.mutate({ id: open.id, value });
  const failed = answer.error && !(answer.error instanceof ApiError && answer.error.status === 409);

  return (
    <section className="question-banner" aria-label="Open question">
      <div className="question-head">
        <strong>{open.asked_by ? `${open.asked_by} needs a human answer` : "Human answer needed"}</strong>
        {left !== null ? (
          <span className={`countdown${left <= 30 ? " urgent" : ""}`}>{mmss(left)} left</span>
        ) : null}
      </div>
      <p className="question-text">{open.question}</p>
      {open.default_answer ? <p className="muted">If nobody answers, the default is: {open.default_answer}</p> : null}
      {open.options.length ? (
        <div className="row">
          {open.options.map((o) => (
            <button key={o} type="button" className="btn btn-secondary" disabled={answer.isPending} onClick={() => send(o)}>{o}</button>
          ))}
        </div>
      ) : null}
      <form className="row" onSubmit={(e) => { e.preventDefault(); if (text.trim()) send(text.trim()); }}>
        <label className="grow">
          <span className="sr-only">Your answer</span>
          <input aria-label="Your answer" className="input" value={text} onChange={(e) => setText(e.target.value)} placeholder="Type an answer" />
        </label>
        <button type="submit" className="btn btn-primary" disabled={answer.isPending || !text.trim()}>Send answer</button>
      </form>
      {closed ? <p role="status" className="form-error">question already closed</p> : null}
      {failed ? <p role="alert" className="form-error">{(answer.error as Error).message}</p> : null}
    </section>
  );
}
