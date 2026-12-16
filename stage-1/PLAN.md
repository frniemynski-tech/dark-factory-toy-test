# PLAN.md — Exposure Stage 1 (Planner)

## 0. Scope & source of truth
- Implements `stage-1/SPEC_STAGE_1.md` exactly. No features beyond spec.
- Stage directory: `stage-1/` (all deliverables live here).
- Deliverables: runnable HTTP service, `Dockerfile`, `RUN.md`, this plan, `API_CONTRACT.md`.
- Runtime: HTTP only. No outbound network at runtime. State survives container restart/crash (disk-backed).

## 1. Stack (decisive)
- Language: Python 3.12 (stdlib + small deps).
- Framework: FastAPI + uvicorn.
- Storage: SQLite (`/data/exposure.db` by default, override `DB_PATH` env). WAL mode, `synchronous=FULL`, `foreign_keys=ON`, `busy_timeout=5000`. All mutating operations in explicit transactions. Idempotency responses stored transactionally so a committed response survives crash.
- Container: `python:3.12-slim`, installs deps at build, runs `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}`. Exposes no hardcoded port; honors `PORT`.
- Why: fast to implement, strong request validation, SQLite gives durable single-file state across restarts.

## 2. Module layout (builder must create)
```
stage-1/
  PLAN.md
  API_CONTRACT.md
  RUN.md
  Dockerfile
  requirements.txt          # fastapi, uvicorn
  app/
    __init__.py
    main.py                 # FastAPI app, routes, error handler, auth dependency
    db.py                   # connection, migrations/init, transaction helpers
    models.py               # SQL schema/init
    auth.py                 # token lookup, caller identity/scope, role checks
    validation.py           # version/name/id/day/range validation, canonicalization
    idempotency.py          # key scope/lookup/store/reuse detection
    service.py              # business logic (releases/advisories/scans/changes/plans/tokens/reset)
    exposure.py             # exposure recompute/open/close, weight/risk/summary, plan algorithm
    state_transfer.py       # export/import document
  tests/ (optional, not required by spec)
```

## 3. Data model (SQLite)
- `meta(key TEXT PRIMARY KEY, value TEXT)` — `max_day` (int, default 0).
- `teams(team_id TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE)`.
- `deployments(deployment_id TEXT PRIMARY KEY, team_id TEXT NOT NULL REFERENCES teams(team_id), criticality INT NOT NULL, windows_json TEXT NOT NULL, last_scan_day INT NULL)`.
- `deployment_packages(deployment_id TEXT NOT NULL, package TEXT NOT NULL, version TEXT NOT NULL, PRIMARY KEY(deployment_id, package))` — current running set.
- `tokens(token TEXT PRIMARY KEY, role TEXT NOT NULL, team_id TEXT NULL, caller_scope TEXT NOT NULL, active INT NOT NULL)` — active token per caller; `caller_scope` is stable (`feed`, `scanner`, `ops`, `team:<team_id>`).
- `token_history(token TEXT PRIMARY KEY)` — every token ever issued/held (for `token_taken`); seeded on reset.
- `releases(package TEXT NOT NULL, version TEXT NOT NULL, day INT NOT NULL, PRIMARY KEY(package, version))`.
- `advisories(advisory_id TEXT PRIMARY KEY, package TEXT NOT NULL, ranges_json TEXT NOT NULL, severity INT NOT NULL, likelihood INT NOT NULL, published_day INT NOT NULL, exploited_day INT NULL)`.
- `plans(day INT PRIMARY KEY, slots INT NOT NULL, upgrades_json TEXT NOT NULL)` — one plan per day.
- `exposures(id INTEGER PRIMARY KEY AUTOINCREMENT, deployment_id TEXT NOT NULL, advisory_id TEXT NOT NULL, package TEXT NOT NULL, opened_day INT NOT NULL, fix_by INT NOT NULL, closed_day INT NULL)` — open when `closed_day IS NULL`. Unique partial/index for open exposure per (deployment_id, advisory_id). `version` is NOT stored; response uses current deployment package version.
- `idempotency(caller_scope TEXT NOT NULL, idem_key TEXT NOT NULL, path TEXT NOT NULL, body_hash TEXT NOT NULL, status INT NOT NULL, response_json TEXT NOT NULL, PRIMARY KEY(caller_scope, idem_key))`.
- Indexes: `releases(package, version)`, `advisories(package)`, `exposures(deployment_id, advisory_id, closed_day)`, `exposures(advisory_id, closed_day)`, `deployments(team_id)`.

## 4. Core invariants / decision rules
- **Auth order**: token present/known -> 401 else; role allowed -> 403 else (team accessing other team's deployment -> 404, not 403). Then path ids existence/visibility, then body validation, then repeated key check (idempotency), then stale_time, then state preconditions. First failure wins.
- **Validation**: malformed JSON/missing/wrong type/out of range -> 422. Any unknown field in request body or nested object -> 422 `validation_failed`. Version strict `MAJOR.MINOR.PATCH` (0-9 digits each, no leading zero except `0`). Range: introduced/fixed null or version; if both versions introduced < fixed. Names/ids regex per spec. `windows` non-empty distinct ints 0-6. `criticality` 1-5. `severity` 0-100, `likelihood` 0-1000. `slots` 0-1000. `limit` 1-500 default 100. `after` format `<deployment_id>/<advisory_id>`.
- **Day/stale_time**: request carries `day` (int >=0). If `day < max_day_accepted` -> 409 `stale_time` (no change). On 200/201 success of a request that carries `day`, set `max_day_accepted = max(max_day_accepted, day)`. Idempotent replay returns stored response BEFORE stale_time check and does NOT advance day again.
- **Idempotency (scoped to caller, not token)**: endpoints requiring `Idempotency-Key` (1-200 chars, missing/invalid -> 422): POST /releases, /advisories, /advisories/{id}/exploited, /deployments/{id}/scans, /deployments/{id}/changes, /tokens, /plans. Key = (caller_scope, idem_key). Store canonical request hash (method+path+normalized JSON body). Same key+same body+same path => return stored status/body, no side effects. Same key with different body OR different path => 409 `idempotency_key_reuse`. Recognised after restart. Recognised before stale_time. A first response that was a refusal is also replayed.
- **Releases**: package name valid; version valid; day valid/not stale. Duplicate (package,version) => 409 `already_released`. On success 201 store release.
- **Advisories**: validate id/name/ranges/severity/likelihood/day. Package need not exist. ranges 1-10. Duplicate advisory_id => 409 `already_exists`. On publish (201): store advisory; then open exposures for any deployment currently running the package at a version inside any range (opened_day=request day, fix_by per severity). Exploit flag: POST /advisories/{id}/exploited sets exploited_day (409 if already exploited). GET returns advisory.
- **Scans**: scanner only. Body: day, packages list (each has package, version). Empty list means runs nothing. Duplicate package in list => 422. Every (package,version) must be released else 409 `unknown_release`. On success (200): replace deployment_packages for deployment; set last_scan_day=day; recompute exposures for that deployment (close open exposures no longer holding; open new ones that now hold, including newly matching advisories). Return deployment record.
- **Changes**: ops only. Body carries day and at least one of criticality/windows. Apply from day on (update deployment). Does NOT move fix_by of existing open exposures. 200 returns deployment.
- **Exposures**: open while rule 2 holds. Open on scan or advisory publication day. Close on day it stops holding (scan that removes package / changes to non-affected version / advisory not involved except ranges fixed by advisory definition - ranges don't change). Reopen => new exposure row with new opened_day/fix_by. fix_by = opened_day + 7/30/90/180 by severity (>=90, 70-89, 40-69, <40). `exploited` true once advisory has exploited_day. `overdue` true when max_day_accepted > fix_by. Version in response = current version deployment runs for that package. GET /exposures filters: team sees own only; other team's deployment_id => 404. Ordering (deployment_id, advisory_id) string compare. Pagination: limit default 100 (1-500), after cursor `<deployment_id>/<advisory_id>` means strictly after that pair.
- **Plans**: ops only. slots int 0-1000. One per day => 409 `already_planned`. Plan day is the request day (subject to stale_time). Algorithm (deterministic, satisfies rules 3/4): consider open exposures on deployments whose windows include plan day (`day % 7 in windows`) and for which some released version newer than the one the deployment runs would close THAT exposure (lies outside every range of that advisory). Rank candidates by weight on plan day desc, then deployment_id asc, then advisory_id asc. Iterate in order: skip if plan already has an upgrade for (deployment_id, package) or deployment already used? (spec: "at most one per deployment and package"; also "at most `slots` upgrades"). Use a set for (deployment_id, package) and count total slots. For chosen candidate pick oldest released version newer than running version that lies outside every range of THAT advisory (version compare). Add upgrade {deployment_id, package, version}. Stop at slots or list end. Plan stores upgrades in the order added (deterministic). Plan changes nothing. 201.
- **Summary**: ops only. day=max_day_accepted, open_exposures count, overdue count (open & max_day_accepted > fix_by), exploited_open count (open & advisory exploited_day not null), risk=sum weights of open exposures on max_day_accepted. Weight = criticality * severity * (10 if exploited_day != null and exploited_day <= d else 1) * (5 if d > fix_by else 1), using deployment's current criticality.
- **Tokens rotation**: POST /tokens (ops). Body names exactly one of role/feed/scanner and team_id? Spec: "The body names exactly one of `role`, `feed` or `scanner`, and `team_id`; anything else is `422 validation_failed`." Interpreted decisively as: body has `team_id`? No - read carefully.
- **Tokens rotation (decisive interpretation)**: POST /tokens (ops, idempotent). Body must include `token` (non-empty string) and `day` (int>=0). Caller selector is EXACTLY ONE of:
  - `{"team_id":"<id>", "token":"...", "day":N}` -> rotates that team's token (team must exist else 404).
  - `{"role":"feed", "token":"...", "day":N}` -> rotates feed token.
  - `{"role":"scanner", "token":"...", "day":N}` -> rotates scanner token.
  - `{"role":"ops", "token":"...", "day":N}` -> rotates ops token.
  Any other combination / extra fields / missing selector / unknown role -> 422 `validation_failed`. Token already held/ever held by any caller -> 409 `token_taken`. On success old token becomes unknown; new token acts as that caller; response 200 `{"token":{"team_id":"..."| "role":"...", "day":N}}` (never echo token). Caller scope identity for idempotency is the logical caller (feed/scanner/ops/team:<id>), so keys survive rotation.
- **Export/import**: GET /_test/export returns JSON with format owned by service (include `format`+`version` marker). Must include: reset seed (teams/deployments/tokens), all releases, advisories (incl exploited_day), scans-as-current-state + last_scan_day per deployment, deployment changes (current criticality/windows), token rotations/current tokens + token_history + active scopes, max_day, exposures (open/closed with opened/fix_by/closed_day), plans, and idempotency records (key, scope, path, body_hash, status, response). POST /_test/import restores exactly. Invalid/foreign doc -> 422 and no change. After import behavior identical to exporting service.
- **Restart durability**: SQLite on disk (`/data/exposure.db`); fsync via FULL sync; single transaction per mutating request; idempotency stored in same DB. Container restart preserves file (docker volume not required by spec but file kept across restart; we use /data and document).

## 5. Error/response rules
- Error shape always: `{"error":{"code":"<code>","message":"<text>"}}`.
- Codes used: `unauthenticated`(401), `forbidden`(403), `not_found`(404), `stale_time`(409), `already_released`(409), `already_exists`(409), `already_exploited`(409), `already_planned`(409), `token_taken`(409), `idempotency_key_reuse`(409), `unknown_release`(409), `validation_failed`(422).
- 404 for unknown path ids (and for team accessing another team's deployment). 405/415 etc. not specified; use 404/422/401 as appropriate but prefer spec codes.

## 6. Concurrency
- SQLite serializes writes; use `BEGIN IMMEDIATE` for mutating endpoints. Read endpoints use consistent snapshot. Idempotency insert is atomic (PRIMARY KEY) to handle races; on conflict re-read and apply replay/reuse rule.

## 7. Acceptance checklist (checker must verify)
- Build: `docker build -t exposure-stage1 .` in `stage-1/` succeeds.
- Run: `docker run -d --rm --name exposure1 -e PORT=8080 -p 18080:8080 exposure-stage1` then GET /health -> 200.
- Reset works; auth enforced (401/403/404-for-other-team).
- Release/advisory/scan/change/token/plan happy paths + all specified 409/422 cases.
- Stale_time (409) on lower day; max_day advances only on 200/201; replay before stale_time.
- Idempotency: same key+same body replays (incl refusals); different body/path -> 409; survives restart.
- Exposure logic: opens on scan/advisory publish, closes when no longer holds, reopens as new; fix_by from severity at open; exploited/overdue flags; team scoping and pagination.
- Plan: only window-matching deployments, only running packages, only newer released version, at most slots, at most one per deployment+package, closes an exposure, deterministic ranking/choice per policy; 409 already_planned.
- Summary/risk/overdue/exploited_open counts and weight formula (current criticality).
- Export/import round-trip preserves state and idempotency; invalid import -> 422 no change.
- Restart durability: after `docker kill` + restart same container/data, prior responses remain true.

## 8. Handoff notes
- Builder owns implementation + Dockerfile + RUN.md + git commit. Follow API_CONTRACT.md exactly.
- Checker owns black-box verification via real curl/docker commands; no code edits.
- All shell commands run via: `wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && <command>"`
