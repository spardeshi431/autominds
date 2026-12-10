# Portal Model Connection & Automatic Role Ladders Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Connect organizer-provided OpenAI-compatible models from the portal (replacing `config/models.yaml` live), assign them to role ladders automatically for 1, 2 or many models, and explain role ladders in the UI.

**Architecture:** A git-ignored overlay (`data/models.local.yaml` + `data/secrets.env`) replaces the YAML model config while it exists; a single shared `ModelsConfig` object is swapped in place so the gateway, orchestrator, LLM wrapper and hands all see changes immediately. A pure `auto_ladders()` function builds ladders from probe scores or name heuristics. New `/api/model-set` endpoints back a new "Connect models / Role ladders" section on the portal's Models page.

**Tech Stack:** Python 3.12, FastAPI, pydantic v2, httpx, PyYAML, pytest + respx; React + TS + react-query, vitest + Testing Library.

**Spec:** `docs/superpowers/specs/2026-12-10-portal-model-connect-design.md`

## Global Constraints
- API keys are never returned by any endpoint, never written to events, logs, `tool_commands`, `llm_calls`, or any git-tracked file; the browser only ever sees `key_set: bool` and `key_hint` (`"…" + last 4 chars`).
- `data/secrets.env` is written with mode `0600`; `data/` stays git-ignored.
- `competition_mode` always comes from `config/models.yaml`; the overlay cannot change it.
- Only allowed models (open-weight when `competition_mode: true`) may appear in ladders; every ladder has ≤ 3 entries, no duplicates, and is never empty while ≥ 1 allowed model exists.
- Role names (exact): `scout, standards, analyst, planner, developer, reviewer, qa, reporter, probe`.
- Changes apply live: no restart; a run in progress uses the new set from its next model call.
- Portal uses only `portal/src/theme.css` variables (Coditas brand); explainer and role descriptions use the exact copy in the spec's Appendix A.
- Tests stay offline (respx for discovery); `uv run pytest -q -W error` and `cd portal && npx vitest run && npx tsc --noEmit && npm run build` stay green.

## Review Focus
1. **Key leakage** — after a `PUT /model-set` with a key, the key string must not appear in any API response (`GET /model-set`, `GET /models`, errors), any `events` row, or the overlay YAML. Test asserts this.
2. **Discovery failures** — unreachable host, 401/404, non-JSON or a JSON without `data` from `GET {base}/models` → a readable 502 within ~10s; never a hang or a 500 with a traceback.
3. **Swap during a run** — a ladder/resolve call racing a swap never raises `KeyError`; `ladder()` skips keys missing from `models`. Test swaps while reading in a loop.
4. **Invalid model sets** — duplicate keys, a model referencing an unknown provider, zero allowed models, a role naming an unknown model → 422 with a message, and nothing is written or applied.
5. **Restart persistence and revert** — after `PUT`, a fresh `create_app` loads the overlay and secrets and shows `source: "portal"`; `DELETE` reverts live to the YAML set and a fresh app also starts from YAML.

---

### Task 1: Model-set store, secrets, and live swap

**Files:**
- Create: `autominds/modelset.py`
- Modify: `autominds/config.py` (`ModelsConfig.replace_with`, defensive `ladder`), `autominds/app.py` (load overlay + secrets at startup; store the shared object on `app.state`)
- Test: `tests/test_modelset.py`

**Interfaces:**
- Consumes: `ModelsConfig`, `ProviderCfg`, `ModelCfg`, `load_config`, `AppConfig.factory.data_dir`.
- Produces:
  - `ModelsConfig.replace_with(other: ModelsConfig) -> None` — in place, under a module-level `threading.Lock`, assigns `providers`, then `models`, then `roles` (keeps `competition_mode` of `self`).
  - `ModelsConfig.ladder(role)` skips keys absent from `models` (no `KeyError`).
  - `provider_env_name(name: str) -> str` → `"AUTOMINDS_KEY_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()`.
  - `load_secrets(data_dir: Path) -> None` — reads `data/secrets.env` (`KEY=VALUE` lines) into `os.environ`; sets `AUTOMINDS_KEY_*` names unconditionally, never touches other names.
  - `save_secret(data_dir: Path, env_name: str, value: str) -> None` — rewrites `secrets.env` with the entry updated, mode `0600`, and sets `os.environ[env_name]`.
  - `overlay_path(data_dir) -> Path` (`data/models.local.yaml`).
  - `load_overlay(data_dir, base: ModelsConfig) -> ModelsConfig | None` — parses the overlay with `competition_mode = base.competition_mode`; returns None if absent; raises `ValueError` with the pydantic message if invalid.
  - `write_overlay(data_dir, models: ModelsConfig) -> None` — YAML of `{providers, models, roles}` (no `competition_mode`, no keys).
  - `delete_overlay(data_dir) -> None`.
  - `key_hint(env_name) -> str | None` → `"…" + os.environ[env_name][-4:]` when set and ≥ 4 chars, else `"…set"` / None.

- [ ] **Step 1: Write failing tests** (`tests/test_modelset.py`)
```python
def test_replace_with_swaps_in_place_and_keeps_competition_mode(): ...  # same object id; new models/roles; competition_mode unchanged
def test_ladder_skips_unknown_keys(): ...  # roles {"developer": ["ghost", "m1"]} → ["m1"]
def test_swap_while_reading_never_keyerror(): ...  # thread swapping 200x between two configs while main thread calls ladder/resolve 2000x → no exception
def test_secrets_roundtrip_mode_0600_and_env(tmp_path, monkeypatch): ...  # save_secret → file mode 0o600, os.environ set; load_secrets in a fresh env restores it; non-AUTOMINDS names untouched
def test_overlay_roundtrip_without_keys(tmp_path): ...  # write_overlay then load_overlay equals; file text contains no secret value
def test_invalid_overlay_raises_value_error(tmp_path): ...  # model with unknown provider
def test_create_app_prefers_overlay(tmp_cfg): ...  # write overlay+secret, create_app → app.state.cfg.models has the overlay models; gateway/orchestrator share the same object (`is`)
```
- [ ] **Step 2: Run** `uv run pytest tests/test_modelset.py -v` — expect FAIL (module missing).
- [ ] **Step 3: Implement** `config.py` changes and `modelset.py`; in `create_app`, after `load_config`, call `load_secrets(data_dir)` and, if an overlay exists, `cfg.models.replace_with(load_overlay(...))` (an invalid overlay logs an `error` event under run id `system` and falls back to YAML — never crashes startup). Ensure `make_hands`, `Gateway`, `Orchestrator`, and `LLM` all receive the same `cfg.models` object (they already do — keep it that way; no copies).
- [ ] **Step 4: Run** the new tests and `uv run pytest -q -W error` — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(models): portal model-set overlay, secrets store, live in-place swap"`

### Task 2: Automatic role ladders

**Files:**
- Create: `autominds/ladders.py`
- Test: `tests/test_ladders.py`

**Interfaces:**
- Consumes: `ModelsConfig` (allowed models via `resolve`/the existing allowed check), `autominds.probe.runner.suggest_ladders` (for probe rows).
- Produces:
  - `ROLES: tuple[str, ...]` (exact order: scout, standards, analyst, planner, developer, reviewer, qa, reporter, probe).
  - `ROLE_DESCRIPTIONS: dict[str, str]` — the spec Appendix A one-liners (exact text).
  - `LADDER_EXPLAINER: str` — the spec Appendix A paragraph (exact text).
  - `guess_family(model_id: str) -> str` — table in the spec's "Left to the builder".
  - `AutoLadders(roles: dict[str, list[str]], reasons: dict[str, str], warnings: list[str])` (pydantic).
  - `auto_ladders(models: ModelsConfig, probe_rows: list[dict] | None = None) -> AutoLadders` — rules exactly as in the spec (1 / 2 / 3+ models; probe rows used when they cover every allowed model; ≤ 3 per ladder; no duplicates).

- [ ] **Step 1: Write failing tests** (`tests/test_ladders.py`)
```python
def test_one_model_every_role_same_and_warning(): ...  # all 9 roles == ["m"]; warnings mention "no fallback" and "same model"
def test_two_models_coder_and_general(): ...  # "qwen3-coder-480b" + "llama-3.3-70b": developer [coder, llama]; reviewer [llama, coder]; planner [coder(480b larger), llama]? → strong = larger = coder; analyst same; scout [llama(70b smaller), coder]
def test_two_models_flash_hint(): ...  # "deepseek-v3" + "gemini-flash-like-mini": fast = the mini one for light roles
def test_three_models_reviewer_prefers_other_family(): ...  # developer[0] family qwen → reviewer[0] not qwen
def test_ladders_capped_at_three_and_no_duplicates(): ...  # 5 models → every ladder len ≤ 3, unique
def test_closed_models_excluded_in_competition_mode(): ...  # open_weight False never appears
def test_probe_rows_take_precedence(): ...  # rows scoring model B best at bugfix → developer[0] == B
def test_reasons_cover_every_role(): ...
def test_guess_family_table(): ...  # "Qwen/Qwen3-Coder-480B" → qwen; "meta-llama/Llama-3.3-70B" → llama; "mistralai/Devstral" → mistral; "gpt-oss-120b" → gpt-oss
```
- [ ] **Step 2: Run** `uv run pytest tests/test_ladders.py -v` — expect FAIL.
- [ ] **Step 3: Implement** `ladders.py` (size parse: largest `(\d+(?:\.\d+)?)b` token, case-insensitive; coder/fast hints per the spec).
- [ ] **Step 4: Run** — expect PASS; full suite once.
- [ ] **Step 5: Commit** `git commit -m "feat(models): automatic role ladders for 1, 2 and many models"`

### Task 3: Model-set API

**Files:**
- Modify: `autominds/api/routes.py`, `autominds/api/schemas.py`
- Test: `tests/test_api_modelset.py`

**Interfaces:**
- Consumes: Task 1 (`modelset.*`, `replace_with`), Task 2 (`auto_ladders`, `ROLE_DESCRIPTIONS`, `LADDER_EXPLAINER`), `probe_results` rows (latest batch) for auto-assign, `EventBus`.
- Produces (prefix `/api`, schemas in `schemas.py`):
  - `GET /model-set` → `ModelSetView{source: "portal"|"config", competition_mode, providers: [ProviderView{name, base_url, key_set, key_hint}], models: [ModelInfo...existing shape], roles, reasons, warnings, role_descriptions, explainer}`.
  - `POST /model-set/discover` body `DiscoverRequest{base_url, api_key?: str, provider?: str}` → `{models: [str]}`; calls `GET {base_url.rstrip('/')}/models` with `Authorization: Bearer <key>` (key from body, else the stored key of `provider`), timeout 10s; non-2xx / network error / non-JSON / missing `data` → 502 `{detail: "<readable reason>"}` (no key in the message).
  - `POST /model-set/auto-assign` body `ModelSetDraft{providers: [ProviderIn{name, base_url, api_key?}], models: [ModelIn{key, provider, model_id, family?, open_weight=True, price_in_per_m=0, price_out_per_m=0, context=32768}]}` → `AutoLadders` (no save; family defaults to `guess_family(model_id)`).
  - `PUT /model-set` body `ModelSetDraft & {roles?: dict[str, list[str]]}` → validates (422 on any invalid set: duplicate keys, unknown provider, zero allowed models, unknown model in roles); writes secrets (only for providers whose `api_key` is given; existing stored key kept otherwise; a new provider without any key → 422), writes overlay, `replace_with` live, emits `decision` "model set updated" `{providers: n, models: n}` with run id `system`; returns `ModelSetView`.
  - `DELETE /model-set` → deletes overlay, swaps back to the YAML set (`load_config(config_dir()).models`), emits `decision` "model set reverted to config"; returns `ModelSetView`.
- [ ] **Step 1: Write failing tests** (`tests/test_api_modelset.py`, `TestClient(create_app(tmp_cfg))`, respx for discovery)
```python
def test_get_model_set_from_config(client): ...  # source "config", role_descriptions has 9 roles, explainer non-empty
def test_put_replaces_live_and_hides_key(client): ...  # PUT 2 models + key "sk-SECRET-1234" → GET source portal; app.state.gateway.cfg.models keys == the 2; "sk-SECRET-1234" absent from every response body, from events.payload_json, from models.local.yaml; key_hint "…1234"
def test_put_without_roles_auto_assigns(client): ...  # developer ladder per auto_ladders
def test_put_invalid_sets_422_and_nothing_written(client): ...  # parametrize: dup keys / unknown provider / all closed / unknown role model
def test_discover_lists_ids_and_reports_failures(client, respx_mock): ...  # 200 {"data":[{"id":"a"},{"id":"b"}]} → ["a","b"]; 401 → 502 readable; non-JSON → 502; ConnectError → 502
def test_auto_assign_preview_does_not_save(client): ...
def test_delete_reverts_live_and_after_restart(client, tmp_cfg): ...  # DELETE → source config; fresh create_app(tmp_cfg) → source config
def test_restart_keeps_portal_set(tmp_cfg): ...  # PUT then new app → source portal, key_set True
```
- [ ] **Step 2: Run** — expect FAIL.
- [ ] **Step 3: Implement** routes + schemas (sync DB/IO work in plain `def` routes or `run_in_threadpool`).
- [ ] **Step 4: Run** the new tests, then the full suite — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(api): model-set endpoints — discover, auto-assign, save/replace live, revert"`

### Task 4: Portal — Connect models, Role ladders, explainer

**Files:**
- Modify: `portal/src/types.ts`, `portal/src/api.ts`, `portal/src/pages/Models.tsx`
- Create: `portal/src/components/ConnectModels.tsx`, `portal/src/components/RoleLadders.tsx`, `portal/src/components/LadderExplainer.tsx`, `portal/src/pages/ModelsConnect.test.tsx`

**Interfaces:**
- Consumes: Task 3 endpoints and schema names.
- Produces: `api.ts` functions `getModelSet()`, `discoverModels(req)`, `autoAssign(draft)`, `saveModelSet(draft)`, `revertModelSet()`; TS mirrors `ModelSetView`, `ProviderView`, `DiscoverRequest`, `ModelSetDraft`, `ProviderIn`, `ModelIn`, `AutoLadders`.
- Behaviour:
  - Models page order: "Active model set" header (source badge "Portal" / "Config file"; "Use config file instead" with an inline confirm → `revertModelSet`), then **Connect models**, then **Role ladders** (with the explainer at its top, collapsible, open by default when the set has ≤ 2 models), then the existing models table, ladders table, probe grid.
  - Connect models: provider rows (name, base URL, password-type key input showing "key set …abcd" placeholder when stored; "Add provider"); "Discover models" per provider → checklist of ids (checked = include); "Add model id" free text; per included model: key (slug of id: lowercase, `/`→`-`, non `[a-z0-9.-]` → `-`), family (prefilled `guess`-equivalent from the server's auto-assign preview or editable text), open-weight checkbox (default checked; unchecked shows the existing "refused in competition mode" badge); "Preview ladders" calls `autoAssign`; "Save & use" calls `saveModelSet` and invalidates `model-set`, `models` queries; server 422/502 `detail` shown inline in the brand alert style.
  - Role ladders: one row per role in `ROLES` order with its description, ordered model chips with ↑ / ↓ / ✕ buttons (accessible labels), the auto reason under the row, warnings as alerts at the top (the 1-model warning); "Auto-assign" (preview) and "Save ladders" (`saveModelSet` with current providers/models and edited roles).
  - Explainer text and role descriptions come from `GET /model-set` (`explainer`, `role_descriptions`) — no duplicated copy in the portal.
- [ ] **Step 1: Write failing tests** (`ModelsConnect.test.tsx`, mock `../api`)
```ts
test("shows source badge and explainer with role descriptions", ...)
test("discover lists ids and save sends the draft without echoing the key back", ...)  // saveModelSet called with providers[0].api_key; after save the key input is cleared and shows "key set …1234"
test("one-model set shows the no-fallback warning", ...)
test("reorder a ladder with arrows and save", ...)  // ↓ on developer[0] → saveModelSet roles.developer reversed
test("revert asks for confirmation", ...)
```
- [ ] **Step 2: Run** `cd portal && npx vitest run` — expect FAIL.
- [ ] **Step 3: Implement** components and wiring (brand variables only; keyboard-operable buttons with `aria-label`s).
- [ ] **Step 4: Run** `npx vitest run && npx tsc --noEmit && npm run build` — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "feat(portal): connect models, role ladders editor and explainer"`

### Task 5: Docs

**Files:**
- Modify: `README.md`, `docs/RUNBOOK.md`

- [ ] **Step 1:** README "Configuration" gains a "Connect models from the portal" subsection (overlay replaces `config/models.yaml` while it exists; keys stored in `data/secrets.env`, mode 0600, never shown again; "Use config file instead" reverts; ladders auto-assigned for 1/2/many models, editable). RUNBOOK 9:45–10:30 step "Add the providers to `models.yaml`" becomes "Models page → Connect models → Discover → Save & use → check Role ladders → Test each model", with the YAML route kept as the fallback; troubleshooting row "a model is down → move it down its ladders on the Models page (applies live)".
- [ ] **Step 2: Verify** each claim against the code (endpoint names, file paths, behaviour).
- [ ] **Step 3: Commit** `git commit -m "docs: connecting models from the portal and role ladders"`
