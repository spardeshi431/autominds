export function LadderExplainer({ text, open }: { text: string; open: boolean }) {
  return (
    <details className="ladder-explainer" open={open}>
      <summary>What is a role ladder?</summary>
      <p>{text}</p>
      <p>
        Suggested ladders score every model per role from the probe: the developer needs tool
        calling, code and a long context; the reviewer, analyst and planner need reasoning and
        strict JSON; the light roles need cheap, fast JSON. Models that were unavailable (quota
        spent, not served) rank last, and during a run a model that keeps failing is moved to the
        end of its ladders.
      </p>
    </details>
  );
}
