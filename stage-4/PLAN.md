# Stage 4 PLAN (Exposure) - written for builder/checker execution

## Scope / constraints
- Frozen: `stage-1/`, `stage-2/`, `stage-3/`, `stage-4/Dockerfile`. No edits/staging.
- No `git add -A` / raw `git add stage-4`. Commit only explicit stage-4 code/docs touched (exclude `SPEC_STAGE_*.md`, `__pycache__`).
- Keep `stage-4/app/db.py` as schema/connections/JSON helpers only (no business logic).
- Do NOT bulk-rewrite `stage-4/app/service.py` (1312 lines). Add focused Stage 4 module(s) and minimal surgical hooks in `main.py`, `db.py`, `validation.py`, `service.py`.

## Current codebase facts (read before coding)
- `app/main.py`: FastAPI routes; idempotency wrapper `handle_idempotent`; no advisory amendment/withdrawal/acceptance routes; `/exposures` and `/summary` accept only `as_of`.
- `app/db.py`: SQLite schema/migrations/helpers (`get_max_day`, `get_as_of_floor`, `set_*`, `jdump/jload`), `init_db()` creates tables.
- `app/service.py`: all business logic incl. stale/as_of checks, scans/changes/advisories/exposures/plans/summary/export/import.
- `app/exposure.py`: exposure recompute helpers (current-state model), weight/fix_by.
- `app/validation.py`: request validators; `parse_as_of`, `parse_day` etc.
- Existing state is current-snapshot oriented (`deployment_packages`, `exposures` rows, `last_scan_day`) plus history tables (`deployment_scans`, `deployment_changes`) added in stage 3.

## Architecture (mandated)
1. **Module split**
   - Add `stage-4/app/stage4_engine.py` (new, focused): Stage 4 timeline/replay/acceptance/amend-withdraw/exploited-since/late-scan/known-as_of logic.
   - `db.py` remains schema + connection + tx + json + small meta getters/setters only. Add schema columns/tables/helpers for storage only.
   - `service.py` keeps Stage 1-3 entrypoints but delegates Stage 4-specific behavior via small hooks/calls to `stage4_engine` (no bulk rewrite).
   - `main.py` adds only new endpoints/param plumbing.
   - `validation.py` adds only new validators.

2. **New persistent state (db.py schema; migration-safe)**
   - `advisories`: add columns `amended_day INTEGER` (nullable), `withdrawn_day INTEGER` (nullable). Backfill null.
   - New `acceptances` table:
     - `id INTEGER PRIMARY KEY AUTOINCREMENT`
     - `deployment_id TEXT NOT NULL`
     - `advisory_id TEXT NOT NULL`
     - `from_day INTEGER NOT NULL`  (request day)
     - `until_day INTEGER NOT NULL`
     - `day_set INTEGER NOT NULL`   (acceptance request day)
     - `acceptance_seq INTEGER NOT NULL`
     - unique/idempotency handled by existing idempotency table; store row per accepted request.
     - index on (deployment_id, advisory_id, from_day, until_day)
   - New `request_events` table for monotonic accepted mutating timeline (source for known replay):
     - `seq INTEGER PRIMARY KEY AUTOINCREMENT` (acceptance_seq)
     - `day INTEGER NOT NULL`
     - `kind TEXT NOT NULL` (scan/change/release/advisory/advisory_amend/advisory_withdraw/exploited/acceptance/yank/freeze/plan/token/reset-import not needed except accepted mutating API calls; include only accepted mutating requests)
     - `path TEXT NOT NULL`
     - `payload_json TEXT NOT NULL` (normalized request payload + path ids)
     - `created_at INTEGER` optional not required
     - index on (day, seq)
   - Meta: keep `max_day` (highest accepted day). Add `import_floor_day` (int, default 0) separate from `as_of_floor` semantics used by stage 3; Stage 3 import sets `import_floor_day = max_day_in_imported_doc` and also keeps `as_of_floor` compat as needed (`as_of_floor` may remain = imported max_day for old behavior; but Stage 4 checks use `import_floor_day`).
   - Keep existing tables (`deployment_scans`, `deployment_changes`, `exposures`, `idempotency`, etc.) for compatibility and export.

3. **Monotonic acceptance sequencing / timeline**
   - Every accepted mutating request (state-changing request accepted, not idempotent replay) gets next `acceptance_seq` from `request_events` insert (autoincrement) in same tx.
   - Record event only after validation/auth/idempotency-conflict checks pass and before commit; idempotent replay returns stored response and MUST NOT create new event/seq.
   - Ordering for evaluation: `(day, acceptance_seq)`.
   - `known` replay uses only events accepted before first event with `day > known` (i.e. seq < first_seq_where_day_gt_known; if none, all events with day <= known? spec states "before it first accepted a request with a day greater than known" - implement by cutoff seq).

## Endpoint / behavior changes

### A. Validation/helpers (validation.py / service/stage4_engine)
- Add `parse_known(v)` (strict int >=0) similar to `parse_as_of`.
- Add validation for `known`+`as_of` query pairing on `/exposures` and `/summary`:
  - if `known` provided and `as_of` missing => `422 validation_failed`.
  - parse/validate `as_of` first (existing rules) => 422 on bad as_of/future; then check floor rule as applicable.
  - then validate `known`: integer, `as_of <= known <= highest_accepted_day`, and `known >= import_floor_day`; else `422 validation_failed`.
- Add strict `since` validation for exploited endpoint: must be int (reject bool), `0 <= since <= day` else `422 validation_failed`.
- Add acceptance payload validation (`deployment_id`, `advisory_id`, `until`, `day`; unknown fields rejected).

### B. Main routes (main.py) - minimal
- Add `POST /advisories/{advisory_id}/amendments` (feed, Idempotency-Key). Use idempotent handler keyed by caller+key+path+body.
- Add `POST /advisories/{advisory_id}/withdrawal` (feed, Idempotency-Key).
- Add `POST /acceptances` (team or ops, Idempotency-Key). Auth: require role team/ops; team only own deployment.
- Change `/advisories/{advisory_id}/exploited`: accept optional `since`; pass through.
- Change `GET /exposures` to parse `known` query and pass `(as_of, known)`; enforce "known only together with as_of" after as_of validation per spec.
- Change `GET /summary` same (`as_of`, `known`).
- Keep all existing routes unchanged.

### C. Advisory amendments / withdrawals / exploited (stage4_engine.py + service hooks)
- Amendment (`POST /advisories/{advisory_id}/amendments`):
  - body allows `day` required and at least one of `ranges`, `severity`.
  - `ranges` validated per existing range rules (ecosystem from advisory record); `severity` 0-100.
  - stale check: `day >= highest_day` (normal mutating rule).
  - 404 if advisory missing.
  - 409 `withdrawn` if advisory already withdrawn.
  - apply: update advisory ranges/severity as provided, set `amended_day=day`.
  - record request event.
  - response 200 `{"advisory": {...full record incl ranges,severity,amended_day,withdrawn_day...}}`.
- Withdrawal (`POST /advisories/{advisory_id}/withdrawal`):
  - body `day` only.
  - stale check normal (`day >= highest_day`).
  - 404 missing, 409 `withdrawn` if already withdrawn.
  - set `withdrawn_day=day`; keep ranges/severity/amended_day as-is.
  - record request event.
  - response 200 `{"advisory": {...}}` (record still has ranges/severity/amended_day/withdrawn_day).
- Exploited:
  - accept optional `since`.
  - validate `since` strict int (reject bool), `0 <= since <= day` => else 422.
  - missing advisory => 404.
  - stale check normal (`day >= highest_day`).
  - withdrawn advisory => 409 `withdrawn`.
  - already exploited => 409 `already_exploited` (preserve stage 3 behavior).
  - if `since` provided and `since < published_day` => 409 `before_publication`.
  - set `exploited_day = since if provided else day`.
  - record event; response 200 advisory record.
- Advisory record shape everywhere (`GET /advisories`, create, amend, withdraw, exploit, export): always include `ranges`, `severity`, `amended_day`, `withdrawn_day`, `exploited_day`, existing fields.

### D. Late scans / deployment state over time
- `scan_deployment` stale rule changes:
  - compute `highest_day = get_max_day(conn)`.
  - `import_floor = get_import_floor_day(conn)` (new meta; default 0).
  - allow if `day >= highest_day - 14` else 409 `stale_time`.
  - EXCEPT after Stage-3 import (import_floor_day > 0 represents floor imported): if `day < import_floor_day` => 409 `stale_time` (this applies to scans too per spec).
  - other mutating requests keep existing `day >= highest_day` rule (409 stale_time).
- Apply scan to current deployment snapshot only when scan is latest by `(day, acceptance_seq)` / effectively when `day >= current_last_scan_day_value` and no later scan exists; simplest: if `day >= (last_scan_day or -1)` update `deployment_packages` and `last_scan_day = day` (max). If older late scan (`day < last_scan_day`) do NOT overwrite packages/last_scan_day but DO store scan history row and request event (and it may affect as_of/known replay).
- Always insert `deployment_scans` history row. Always recompute/refresh current exposure rows for current max-day view (use projection-at-current for correctness after late scan). 
- `deployment_changes` continue to be "latest change up to moment" source; `last_scan_day` is max scan day.

### E. Acceptances
- `POST /acceptances` (team own deployments, ops; Idempotency-Key):
  - body: `deployment_id`, `advisory_id`, `until`, `day`.
  - validate ints: `day` >=0, `until` strict int >= day else 422.
  - stale check normal (`day >= highest_day`).
  - deployment must exist; team caller may only act on own deployment else 404 not_found.
  - advisory/deployment exposure open check: "An advisory to which the deployment has no open exposure, including an unknown one, is `409 not_exposed`". Evaluate against current/open state at request day/moment? Use current effective exposure state (latest known state) at acceptance moment; simplest: compute exposure existence for (deployment, advisory) under current projection.
  - insert acceptance row with `from_day=day`, `until_day=until`, `day_set=day`, acceptance_seq.
  - response 201 `{"acceptance":{"deployment_id","advisory_id","from":day,"until":until}}`.
  - record event.

### F. Exposures/summary/plans over time semantics
- Add projection/read model in `stage4_engine.py`:
  - Build state as-of `(as_of_day, known_cutoff)` where `known_cutoff` limits accepted requests to those accepted before first request with day > known.
  - State includes: deployments (criticality/windows by last change <= moment), scans by latest scan day <= moment per deployment (late scans count), releases/yanks, advisories with latest amendment <= moment and not withdrawn <= moment / not published after moment, exploited_day effective (from exploited event; since may be before publication? reject on request), acceptances with from<=read_day<=until.
  - "Deployment state = last scan up to that moment; advisory state = last amendment up to that moment (none before publication or after withdrawal)."
  - Exposure open at moment when rule 2 holds at that moment.
  - `opened_day` = day of the latest opening moment (latest transition into open state up to read moment / by timeline evaluation). Compute by replaying moments in (day, acceptance_seq) order and tracking open segments; for open segment current at read day, opened_day is segment start day.
  - `fix_by` = opened_day + SLA days for advisory severity on the day read (`as_of` or highest accepted day reference) per spec: "for the advisory's severity on the day read: the highest accepted `day`, or `as_of`." Use severity as of read day in projection.
  - `accepted_until` on every exposure record = max covering until where from <= read_day <= until else null.
  - On accepted day: `overdue:false`, risk weight 0 in summary, excluded from Rule 4 / plans.
- `GET /exposures`:
  - support `known`+`as_of`.
  - when `known` provided, project state at end of day known, then answer for day as_of as known at end of known.
  - when only `as_of` provided (no known), preserve Stage 3 behavior but with Stage 4 semantics (includes late scans received afterwards? Spec: "Reading the past" shows each day as it is known now, including what a late scan received afterwards says about it.") => current-time projection for as_of day (all accepted requests, no known cutoff) .
  - include `accepted_until` in every exposure record; keep existing fields.
- `GET /summary`:
  - same `known`+`as_of` handling.
  - risk weight 0 for exposures accepted on read day.
- `POST /plans`:
  - exclude exposures accepted on plan day from candidates (Rule 4).
  - use Stage 4 projection/current state for deployment packages/advisories/exposures.
  - keep deterministic tie-break and dependency closure behavior.

### G. Export/import (stage4_engine.py + service hook)
- `export_state` returns Stage 4 document:
  - `format":"exposure-stage4"`, `version":4` (or compatible stage4 marker expected by harness; be permissive on import for known formats)
  - include all stage3 fields plus: `import_floor_day`, `request_events` (seq/day/kind/path/payload), `acceptances`, advisories with `amended_day`/`withdrawn_day`, exposure records may include accepted_until? (not required to persist; recomputable) but safer to include if present; include any new tables needed for fidelity.
  - preserve idempotency rows/responses verbatim.
- `import_state` accepts stage-1..4:
  - stage1/stage2/stage3 existing behavior preserved.
  - stage3 import: set `import_floor_day = highest day in imported doc` (`max_day`/document max). Also set `as_of_floor` compat = that day. Reconstruct history minimally as before. No acceptances/amendments/withdrawals/request events except maybe none.
  - stage4 import: full fidelity restore including request_events, acceptances, amended/withdrawn days, import_floor_day, idempotency cache verbatim.
  - after stage3 import, scans with `day < import_floor_day` => 409 stale_time (scan rule override); `known < import_floor_day` => 422 validation_failed.
- Keep `/plans`/summary/exposures behavior compatible for imported stage1-3 states.

## Minimal surgical hook points (service.py)
- Add `from . import stage4_engine` and small wrappers:
  - in `_check_stale`: keep for non-scan; add `_check_scan_stale`.
  - in `scan_deployment`: use scan stale rule and late-scan apply semantics; record event via engine.
  - in mutating endpoints: after success record event via engine helper (pass conn, day, kind, path, payload).
  - in create/mark advisory: delegate to engine for Stage 4 fields/withdrawn checks.
  - in `list_exposures`/`get_summary`/`create_plan`: delegate to engine when Stage 4 behavior needed (known provided or always for correctness).
  - in export/import/reset: delegate/extend.
- Avoid rewriting unrelated functions; insert small conditional/hooks.

## Implementation order
1. `db.py`: add columns/tables/meta helpers (`get/set_import_floor_day`), migration-safe.
2. `validation.py`: add `parse_known`, `parse_since_strict`, acceptance/amend/withdraw validators.
3. `stage4_engine.py`: event log, projection, acceptance, amend/withdraw/exploited-since, exposure computation, export/import helpers.
4. `service.py`: hook scan stale rule, wire event recording, delegate endpoints/reads.
5. `main.py`: add routes and known param plumbing.
6. Run compile/import gates.
7. Run local smoke checks with python against FastAPI TestClient (quick): amendments, withdrawal 409, exploited since cases, late scan behavior, known+as_of validation, acceptance effect on summary/plan/exposure.
8. Commit scoped files only.

## Local smoke (builder must run before commit)
- Compile/import:
  - `wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && python3 -m compileall -q stage-4/app && PYTHONPATH=stage-4 python3 -c 'import app.main; print(\"IMPORT_OK\")'"`
- Duplicate def guard:
  - `wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && python3 - <<'PY'\nfrom pathlib import Path\nimport re,collections\nfor p in sorted(Path('stage-4/app').glob('*.py')):\n    names=[m.group(2) for m in re.finditer(r'^(def|async def)\\s+([A-Za-z_][A-Za-z0-9_]*)\\s*\\(', p.read_text(), re.M)]\n    d=[n for n,c in collections.Counter(names).items() if c>1]\n    print(p, 'DUP', d)\nPY"`
- Frozen diff:
  - `wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && git diff --name-only 4d387c9 HEAD -- stage-1 stage-2 stage-3"`
- Quick API smoke (TestClient script in /tmp, not committed) covering: amend/withdraw/withdrawn-409, exploited since validation/409s, late scan accept+no overwrite+last_scan_day max, known+as_of validation and replay, acceptance 201/404/409 and summary/plan exclusion.

## Risks / notes
- Do not let late scans update max_day incorrectly; max_day remains highest accepted day seen.
- Idempotent replay must preserve stored response verbatim and must not add seq/event.
- Ensure `/plans` and summary use same acceptance/overdue semantics (accepted => overdue false, weight 0).
- Keep response shapes additive/compatible (existing fields preserved).
- Avoid touching stage-4/Dockerfile.
