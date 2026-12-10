# Portal model connection and automatic role ladders — design

**Date:** 2026-12-10 · **Status:** approved in conversation (user chose "Replace", "go with your pick")

## Intent
On Saturday the organizers hand over open-weight models (an OpenAI-compatible endpoint, a key, model names). The team must be able to connect them from the portal — no YAML editing, no restart — and the factory must assign them to its role ladders sensibly even when only one or two models are provided. The portal must also explain what a role ladder is.

## Goals
- Connect one or more OpenAI-compatible providers (name, base URL, API key) from the Models page; discover their models (`GET {base}/models`) or type model ids by hand.
- The portal-connected set **replaces** `config/models.yaml` while it exists ("Use only these models"); removing it reverts to the YAML.
- Changes apply live to every component (gateway, orchestrator, LLM wrapper, hands) — including a run already in progress (its next model call uses the new set).
- Automatic role ladders for 1, 2 and 3+ models (rules below), using probe scores when a probe batch exists for these models; manual per-role reorder/remove; "Auto-assign" resets.
- A "What is a role ladder?" explainer and a one-line description per role in the UI.

## Non-goals / anti-goals
- No database tables for models (config stays YAML). No multi-user auth. Keys are never returned to the browser, logged, or written to git-tracked files.
- Not a general model marketplace: only OpenAI-compatible chat-completions endpoints.

## Approaches (decided)
- A. Portal writes `config/models.yaml` — rejected: mixes day-of edits and secrets into a tracked file.
- **B. Portal-managed overlay in `data/` + secrets file + live reload — chosen.**
- C. DB tables — rejected: more moving parts, no gain.

## Design
**Storage (git-ignored `data/`):**
- `data/models.local.yaml` — `{providers, models, roles}` in the same schema as `config/models.yaml`; `competition_mode` always comes from `config/models.yaml`. Each portal provider gets `api_key_env: AUTOMINDS_KEY_<NAME>` (uppercased, non-alnum → `_`).
- `data/secrets.env` — `AUTOMINDS_KEY_<NAME>=<key>` lines, file mode 0600; loaded into `os.environ` at startup (overriding nothing already set by the shell, except its own `AUTOMINDS_KEY_*` names which it owns) and updated on save.
- Effective config = `models.local.yaml` if it exists (validated), else `config/models.yaml`.

**Live apply:** all components hold the same `ModelsConfig` object; a `ModelsConfig.replace_with(other)` swaps `providers`, `models`, `roles` in place under a lock (providers → models → roles, so a reader never sees a role pointing at a missing model); `ladder()` skips unknown keys defensively. OpenCode's per-run config is regenerated on each hands call, so it follows automatically.

**Auto-assignment (`autominds/ladders.py`, pure function `auto_ladders(models, probe_rows=None) -> dict[role, list[key]]`):**
Roles: scout, standards, analyst, planner, developer, reviewer, qa, reporter, probe. Only allowed models (open-weight in competition mode) are used; each ladder ≤ 3 entries, no duplicates, never empty when ≥1 model exists.
- With a probe batch covering these models → reuse `suggest_ladders` (scores), then fill any missing model at the end of each ladder.
- Otherwise heuristics from the model id: *coder* = id contains `coder|code|devstral|codestral`; *size* = largest `<n>b` in the id (e.g. `480b`, `70b`; unknown = 0); *fast* = id contains `flash|mini|small|lite|nano|8b|7b|3b` or smallest size.
  - **1 model M:** every role `[M]`. UI warning: no fallback, no developer escalation, reviewer = same model (cross-model check lost) — add a second model if possible.
  - **2 models:** coder = the coder-hinted one else the larger; strong = larger (tie → the non-coder); fast = the fast-hinted one else the smaller (tie → the non-coder).
    developer `[coder, other]` · reviewer `[other, coder]` · planner, analyst `[strong, other]` · scout, standards, qa, reporter, probe `[fast, other]`.
  - **3+ models:** developer ranked coder-first then by size; reviewer ranked with families different from developer[0]'s family first, then by size; planner/analyst by size desc; light roles by fast-first then size asc; truncate to 3.
- The assignment is returned with a short human-readable `reason` per role (shown in the UI).

**API (under `/api`):**
- `GET /model-set` → `{source: "portal"|"config", providers: [{name, base_url, key_set: bool, key_hint: "…abcd"}], models: [...], roles: {...}, competition_mode, warnings: [...]}` (never the key).
- `POST /model-set/discover` `{base_url, api_key?, provider?}` → `{models: [ids]}` (uses the given key, or the stored key of `provider`; 10s timeout; errors → 502 with a readable message).
- `POST /model-set/auto-assign` `{models: [...]}` (optional; default current set) → `{roles, reasons, warnings}` (no save).
- `PUT /model-set` `{providers: [{name, base_url, api_key?}], models: [...], roles?: {...}}` → validates (pydantic `ModelsConfig`, ≥1 allowed model, roles default to auto-assign), writes `models.local.yaml` + `secrets.env`, applies live, emits `decision` event "model set updated" (with counts, no keys) under run id `system`; returns the new `GET /model-set` view.
- `DELETE /model-set` → removes the overlay (keeps secrets), reverts to `config/models.yaml` live.
- Existing `GET /models`, `POST /models/{key}/test` keep working against the effective set.

**Portal (Models page):**
- "Active model set" header: source badge (Portal / config file), "Use config file instead" (DELETE) with confirm.
- "Connect models" panel: provider rows (name, base URL, key — password input; shows "key set …abcd" when stored), Discover → checklist of ids; manual id add; per model: key (slug of id), family (auto-guessed, editable), open-weight checkbox (checked by default; unchecked ⇒ shown "refused in competition mode"); "Test" per model after save; "Save & use".
- "Role ladders" panel: per role a row with its one-line description, the ordered model chips with ↑/↓/✕, the auto-assign reason; "Auto-assign" button; warnings (e.g. the 1-model warning) shown as alerts; "Save ladders".
- "What is a role ladder?" explainer (collapsible) — the text in Appendix A.

## Appendix A — explainer and role descriptions (UI copy)
"A role ladder is the ordered list of models one factory role may use. The first model does the role's work. If it fails or is unavailable, the gateway falls back to the next model on the ladder. The developer also moves up to the next model after 3 failed fix attempts. The reviewer prefers a model from a different family than the one that wrote the code, so every change gets a second opinion. Only open-weight models may be used in competition mode."
- scout — reads the repository and summarises it; detects install/test/run commands.
- standards — turns the standards documents into a checklist for the reviewer.
- analyst — turns the problem statement into a spec: acceptance criteria and the exact contract names.
- planner — splits the spec into small tasks with dependencies.
- developer — writes the code and tests for each task (through the coding agent).
- reviewer — reviews each change against the acceptance criteria before merge.
- qa — maps acceptance criteria to tests at the end.
- reporter — writes the run summary.
- probe — runs the model capability checks.

## Left to the builder
Exact component layout within the Models page; slug rules for model keys; family-guess table (qwen, deepseek, glm, llama, mistral, mixtral, gemma, phi, gpt-oss, kimi, minimax, codestral/devstral → mistral, else first token of the id).
