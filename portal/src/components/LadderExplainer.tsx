export function LadderExplainer({ text, open }: { text: string; open: boolean }) {
  return (
    <details className="ladder-explainer" open={open}>
      <summary>What is a role ladder?</summary>
      <p>{text}</p>
    </details>
  );
}
