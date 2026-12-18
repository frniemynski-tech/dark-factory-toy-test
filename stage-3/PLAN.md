# Stage 3 Fix Plan (planner)

## Context
- Repo: `C:\exposure-result`, active stage: `stage-3` (extends stage-1/2). Current HEAD: `18d863d3c6c80043ecf6191e70aab33001c7c89c`.
- Harness (`python -m harness run --track exposure --repo /mnt/c/exposure-result --stage 3 --mode isolated`) passes stage 1/2, fails stage 3 with:
  1. `POST /releases` => 422 `unknown field(s) in requires[0]: ['range']` (harness sends `requires[].range`).
  2. Historical `as_of` reads return current state instead of historical snapshots (e.g. version `1.1.0` instead of `1.0.0`, `criticality 4` instead of `1`).

## Required fixes (preserve stage-1/2 behavior)

### 1) `requires` accepts `range` (and remains backward-compatible)
- `app/validation.py::parse_requires`: allow each requires item fields `{ecosystem?, package, version? , range?}` (unknowns still 422). Require `package` and at least one of `version` or `range` (or accept the harness shape: package + range). If `range` present, validate as a range object using existing `parse_range` for the item's ecosystem (same introduced/fixed/null rules, introduced < fixed, ecosystem version validation). If `version` present, validate as before. Normalize stored/echoed requires to include the fields provided (ecosystem default `plain`; keep `version` when given; keep `range` when given). Duplicate detection remains same (ecosystem,package) pair.
- `app/service.create_release` / export/import must round-trip the normalized requires (including `range`). `import_state` stage-3 requires parsing must accept `range`.
- `app/exposure._build_via` and dependency planning (`_resolve_target_closure`, closure/plan logic) must treat a requirement as satisfied by a package version when: exact `version` matches (existing), OR `range` matches (`version_in_range`). For planning closure resolution over a `range` requirement, pick a deterministic satisfying released, non-yanked version (prefer the installed version if it satisfies; else the lowest/highest per existing deterministic ordering used for upgrades—use lowest version >= introduced that satisfies range and is released/non-yanked, consistent with existing sort key) so dependency-aware plans remain satisfiable/valid. Do not break existing exact-version requires behavior.

### 2) True `as_of` historical snapshots
- Persist history (add tables in `db.py` with migration/CREATE IF NOT EXISTS):
  - `deployment_scans(id INTEGER PK, deployment_id TEXT, day INTEGER, packages_json TEXT)` append one row per accepted scan (store normalized packages list).
  - `deployment_changes(id INTEGER PK, deployment_id TEXT, day INTEGER, criticality INTEGER, windows_json TEXT)` append on accepted change and on reset/import initial state.
- `scan_deployment`: after validating, insert scan snapshot (day, packages) in addition to updating current deployment_packages/last_scan_day; then recompute exposures as today.
- `change_deployment`: record change row (day, new criticality/windows reflecting full state after change) in addition to updating deployments.
- `reset_state` / `import_state`: rebuild history tables. For reset, insert an initial change row per deployment (day=0, initial criticality/windows) and no scans. For import, accept optional `deployment_scans`/`deployment_changes` arrays when present (stage-3 v3) but remain backward-compatible with stage-1/2/3 docs missing them by reconstructing minimal history: one change row per deployment using current criticality/windows at day 0 (or max_day) and one scan snapshot per deployment that has `last_scan_day` not null / packages non-empty using its current packages and `last_scan_day` (so as_of >= last_scan_day works; pre-scan as_of returns empty/null as before).
- `get_deployment(conn, id, as_of)`: when `as_of` given, select latest scan with `day <= as_of` for packages/last_scan_day (empty/null if none). Select latest change with `day <= as_of` (fallback to current row) for `criticality/windows`. Current (no as_of) behavior unchanged.
- `list_exposures` / `get_summary`: when `as_of` given, evaluate against deployment/package/criticality state as of `as_of` (use scan snapshot for package version; use change snapshot for criticality). Keep exposure open/closed filtering by opened_day/closed_day as now. Ensure version reported is the version from the as_of scan snapshot (not current). Summary risk/overdue/exploited_open must use as_of-criticality and as_of package context.
- Export (v3) should include `deployment_scans` and `deployment_changes` for fidelity; import must accept them. Bump no format name (still exposure-stage3 v3) but include the new arrays.

## Acceptance
- `POST /releases` accepts requires items with `range` (ecosystem defaults plain) and echoes/stores them; unknown fields still 422; duplicate (ecosystem,package) still 422.
- `GET /deployments/{id}?as_of=...`, `/exposures?as_of=...`, `/summary?as_of=...` reflect historical scan/change state (versions/criticality) at as_of; `as_of < as_of_floor` => 409 stale_time.
- Stage 1/2 regressions remain green; stage 3 harness passes.
- Real evidence: build/run logs, `python -m pytest`/targeted checks as available, and harness output. Commit all stage-3 fixes with a full 40-char SHA.

## Files to touch (minimum)
- `stage-3/app/validation.py`
- `stage-3/app/service.py`
- `stage-3/app/exposure.py` (if via/range matching needed)
- `stage-3/app/db.py` (history tables/migrations)
- `stage-3/app/main.py` only if needed (as_of plumbing already present)
- `stage-3/API_CONTRACT.md` (document range + history export fields)
- `stage-3/tests/` add/adjust focused tests if helpful
