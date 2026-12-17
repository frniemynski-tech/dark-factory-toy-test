# Stage 3 Plan (Exposure)

## Scope
Extend `stage-2` into `stage-3` (same Python/FastAPI/SQLite stack, same Docker layout). No UI changes required; keep Stage-2 dashboard working. Stage-1/2 behavior remains unless explicitly extended below.

## Data/model changes
- `releases`: add `requires_json TEXT NOT NULL DEFAULT '[]'`. Each require is `{ "ecosystem":"plain|wren|heron|crane", "package":"<name>", "version":"<version-text>" }` (ecosystem optional on input => `plain`; version validated per ecosystem; same (ecosystem,package) duplicate in requires => 422).
- `exposures`: add `via_json TEXT NOT NULL DEFAULT '[]'` storing dependency path/cause objects for the open exposure: `[{ "ecosystem":..., "package":..., "version":... }]` (ordered deterministic: direct vulnerable package first, then required packages in declared order). Keep existing fields.
- `meta`: add `as_of_floor INTEGER NOT NULL DEFAULT 0` (max day observed in imported/exported state; also advanced by accepted writes as before via `max_day`).
- Export format becomes `exposure-stage3` v3 including new fields and `as_of_floor`. Import accepts stage-1, stage-2, and stage-3 exports:
  - stage-1: default ecosystem plain (existing), requires=[], via=[], as_of_floor=max_day from doc (or 0).
  - stage-2: requires/via default [], as_of_floor=max_day from doc (or 0).
  - stage-3: full fidelity. Imported idempotency replay stays exact.

## API deltas
- `POST /releases` body adds optional `requires` list (default `[]`). Stored release response includes `requires` normalized (ecosystem defaulted, versions as raw). Duplicate/same-version conflict remains 409.
- `GET /_test/export` includes `requires` on releases, `via` on exposures/plans as needed, and `as_of_floor`.
- `POST /_test/import` accepts stage-2 and stage-3 (and still stage-1) per above; rejects unknown/invalid with 422 and no state change.
- New query param `as_of` (integer day >=0) on `GET /exposures`, `GET /summary`, `GET /deployments/{deployment_id}`:
  - validate int >=0 else 422.
  - `as_of` < `as_of_floor` => 422 `stale_time` (or validation_failed only if spec says; choose 409 stale_time to align with time-floor semantics) with message "as_of is before floor".
  - response reflects state as known at day `as_of` (no mutation): exposures open/overdue/exploited evaluated against `as_of`; summary counts/weights use `as_of`; deployment `last_scan_day`/packages reflect latest scan with day <= as_of (if none, packages=[] and last_scan_day null). Existing endpoints without `as_of` keep current behavior (use max_day/current state).

## Dependency-aware validity & planning
- A release is install-eligible for planning only if every required (ecosystem,package,version-same) release exists and is not yanked, and requirements are recursively satisfiable (no missing/yanked requirement in closure). Cycles in required graph: treat as not satisfiable for planning.
- Exposure `via`: when scan/advisory makes a package vulnerable, exposure is direct (`via` starts with the vulnerable package itself). Additionally, if a deployment runs package P whose installed version requires vulnerable package V (same version resolution by same-version), record via chain showing P -> V; planner/checker acceptance uses direct-via minimum (include vulnerable package) and keeps deterministic serialization.
- Plan validity/slot rule (Stage 3): upgrades must form a dependency-valid set. For each planned upgrade target, include/ensure required dependency upgrades in same plan when current deployment versions do not satisfy them; slot counting follows Stage-2 ecosystem grouping rule (shared slot for same ecosystem/package/target same-version for wren/heron/crane; plain counts per upgrade). A candidate upgrade is invalid if any required release is missing/yanked or would violate frozen/yanked constraints. Planner selects deterministic oldest-closing feasible target set under slot cap; if cannot satisfy dependencies within cap, skip candidate.

## Starting policy update
- Apply Stage-2 policy but dependency-aware: when choosing an upgrade for an exposure, pick oldest closing released, non-yanked, dependency-satisfiable target whose full required upgrade closure fits remaining slots and respects freeze/window rules; never schedule yanked/missing dependency; prefer fewer added dependency upgrades only as tie-break after existing ranking (weight desc, deployment_id asc, advisory_id asc, target version asc, dependency-upgrade-count asc).

## Files to change
- `stage-3/app/db.py` (schema/migration columns + as_of_floor meta), `service.py`, `main.py`, `exposure.py`, `validation.py` as needed.
- `stage-3/API_CONTRACT.md`, `stage-3/RUN.md`, `stage-3/PLAN.md` (this file) updated for Stage 3.
- Docker image tag/names in RUN.md use `exposure-stage3` / container `exposure3` / volume `exposure3-data`.

## Acceptance (checker)
- Docker build/run on PORT=8080 works; `/health` 200.
- Stage-2 regression still passes (ecosystems/version rules, yanks/freezes, idempotency, dashboard).
- `POST /releases` accepts/stores/returns `requires`; validation rejects bad ecosystem/version/shape/duplicates.
- `as_of` supported on `/exposures`, `/summary`, `/deployments/{id}`; before floor rejected; historical view matches recorded state at as_of.
- Export/import: stage-2 export imports into stage-3 with defaults (`requires=[]`, `via` default, `as_of_floor` set) and idempotency replay preserved; stage-3 round-trip preserves new fields.
- Dependency-aware plans: no yanked/missing dependency targets; shared-slot grouping preserved; frozen deployments excluded; deterministic.
- Real evidence required: build logs, run/health, API transcripts/tests, and final git commit SHA.
