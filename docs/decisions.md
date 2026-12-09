# Decisions

## Coding-agent bake-off

**Question:** which hands (OpenCode or mini-swe-agent) implements tasks better through our gateway.

**Method:** run each hands adapter on the `py-todo-api` bench problem as a single task (the whole
`problem.md` as one task), then run the hidden tests. Choose by hidden pass rate first, then total
tokens, then wall time. Matrix: hands (opencode, miniswe) x model (qwen3-coder, deepseek-v3.2) x 2 repeats.

**Command** (one cell; repeat per hands and model, appending with `--out`):

```
uv run python scripts/bakeoff.py --problem bench/problems/py-todo-api \
    --hands opencode --model qwen3-coder --repeat 2 --out bakeoff.csv
```

Columns: `hands,model,repeat,ok,hidden_passed,hidden_total,llm_calls,tokens_in,tokens_out,cost_usd,duration_s`.

**Known limits of the script (read the numbers with these in mind):**

- It gives the hands only `problem.md`, never `change_request.md`. The hidden tests of `py-todo-api`
  include three `test_cr_*` tests that cover the change request, so the best possible score for that
  problem is 7/10 (70%). Compare hands and models on the 7 non-CR tests; a score of 7/10 is a full pass.
- Each invocation uses a throwaway data dir, so the npm cache (`<data_dir>/npm-cache`, where OpenCode is
  downloaded with `npx -y opencode-ai@1.19.6`) starts empty every time. The first repeat of each
  invocation pays the download in `duration_s`. Compare duration across repeat 2 and later only, or
  pre-warm the download once before the matrix. The real factory uses the shared `data/npm-cache`.

**Result: PENDING — needs OPENROUTER_API_KEY**

| hands | model | repeat | ok | hidden_passed/total | tokens_in | tokens_out | duration_s |
|---|---|---|---|---|---|---|---|
| (pending) | | | | | | | |

**Current default:** `hands: opencode` in `config/factory.yaml` (from the Task 9 spike). It stays
unchanged until the matrix has been run.

Plumbing check without a key: `--hands miniswe --model qwen3-coder --repeat 1` yields a well-formed
row with `ok=False`, `hidden_passed=0` (the hands fail on authentication).
