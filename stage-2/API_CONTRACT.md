# API_CONTRACT.md — Exposure Stage 2

Base: `http://<host>:${PORT}`. JSON only. 204 has no body. Errors: `{"error":{"code":"<code>","message":"<text>"}}`.

## Auth (unchanged)
- `Authorization: Bearer <token>` required for all endpoints except `GET /health`, `POST /_test/reset`, `GET /_test/export`, `POST /_test/import`, `GET /dashboard`.
- Missing/unknown -> `401 unauthenticated`. Known but not allowed -> `403 forbidden`. Team accessing another team’s deployment -> `404 not_found`.

## Common validation (adds)
- Unknown field in any request body or nested object -> `422 validation_failed` (unchanged rule).
- `ecosystem` (when present): one of `plain`, `wren`, `heron`, `crane`; any other -> `422 validation_failed`. Omitted where optional => treated as `plain`.
- Version text length > 64 => `422 validation_failed`. Version format/order by ecosystem (see Versions).
- Day/stale_time/idempotency rules unchanged.

## Versions (summary)
- `plain`: `MAJOR.MINOR.PATCH` (same as stage-1).
- `wren`: `MAJOR.MINOR.PATCH` optional `-pre` (dot ids) optional `+build`; pre ids numeric-only must be numbers; compare: core then pre presence (no-pre newer), then pre ids (numeric<num>alnum by kind rules), then build ignored.
- `heron`: optional `epoch!` + release (1..5 numeric dot parts, missing tail zeros) + optional suffix (`a|b|rc<num>` or `.post<num>` or `.dev<num>`); compare epoch, release parts numeric, suffix order `.dev < a < b < rc < none < .post`, then suffix number.
- `crane`: optional `epoch:` + upstream + optional `-revision`; compare epoch, then upstream then revision by alternating non-digit/digit runs with stated character ordering (`~` oldest among run chars context, end older than letters, letters < `.` < `+`, letters string-compare).
- “Same version”: neither older than other (equal by compare). All comparisons use these rules.

## Endpoints (Stage-2 deltas)

### GET /health
Unchanged. -> `200`.

### GET /dashboard
No auth. Serves the operations dashboard page (HTML). Must load nothing from other hosts. Page must include `data-testid`s per Stage-2 spec: `dashboard-token`, `dashboard-open`, `dashboard-refresh`, `dashboard-error`, `summary-day`,`summary-open-exposures`,`summary-overdue`,`summary-exploited-open`,`summary-risk`, `exposures-ecosystem`, `exposures`, and row testids `exposure-{deployment_id}/{advisory_id}`, `...-package`, `...-version`, `...-due`, `...-state`. Before successful open, no `summary-*`/`exposure-*` visible. `dashboard-open` reads token from `dashboard-token`, fetches `GET /summary` and `GET /exposures` (with Bearer) using same origin; on 401/403 show `dashboard-error` with message and hide fleet. `dashboard-refresh` re-fetches keeping token and ecosystem filter. `exposures-ecosystem` options: `""` (all), `plain`, `wren`, `heron`, `crane`. Show first 50 exposures from `GET /exposures` for chosen filter in returned order. Row state: `exploited` if exploited else `overdue` if overdue else `open`. `-package` shows `"<ecosystem> <package>"`.

### POST /_test/reset
Body shape unchanged from Stage-1:
```json
{"teams":[{"team_id":"t1","token":"..."}],
 "deployments":[{"deployment_id":"d1","team_id":"t1","criticality":3,"windows":[0,3]}],
 "feed_token":"...","scanner_token":"...","ops_token":"..."}
```
Success `204`. After reset: highest accepted day 0, no releases/advisories/scans/plans/yanks/frees. Idempotency cleared.

### POST /releases (feed, Idempotency-Key)
Body:
```json
{"ecosystem":"plain","package":"libz","version":"1.2.0","day":0}
```
`ecosystem` optional (default `plain`), invalid => `422`. Version validated by ecosystem, length<=64. Duplicate same-version for (ecosystem,package) => `409 already_released`.
Success `201`:
```json
{"release":{"ecosystem":"plain","package":"libz","version":"1.2.0","day":0}}
```
(version is the stored/released form as written)

### POST /advisories (feed, Idempotency-Key)
Body:
```json
{"advisory_id":"A1","ecosystem":"heron","package":"libz",
 "ranges":[{"introduced":"1.0.0","fixed":"1.2.0"}],
 "severity":75,"likelihood":120,"day":3}
```
`ecosystem` optional (default `plain`). ranges 1-10, validated against ecosystem. Duplicate `advisory_id` => `409 already_exists`.
Success `201`:
```json
{"advisory":{"advisory_id":"A1","ecosystem":"heron","package":"libz","ranges":[...],"severity":75,"likelihood":120,"published_day":3,"exploited_day":null}}
```
Opens exposures for deployments running (ecosystem,package) at versions inside any range (by ecosystem compare), using request `day` for opened/fix_by timing rules as before.

### POST /advisories/{advisory_id}/exploited (feed, Idempotency-Key)
Unchanged behavior; returns full advisory including `ecosystem`.

### GET /advisories/{advisory_id} (ops)
Returns `{"advisory":{...,"ecosystem":..., ...}}`.

### POST /deployments/{deployment_id}/scans (scanner, Idempotency-Key)
Body:
```json
{"day":4,"packages":[{"ecosystem":"heron","package":"libz","version":"1.0"}]}
```
Each item may include `ecosystem` (default `plain`). Replaces entire running set across all ecosystems. Duplicate same (ecosystem,package) => `422 validation_failed`. Every (ecosystem,package,version) must be a released same-version => `409 unknown_release`. Unknown deployment => `404`.
Success `200 {"deployment":{...}}` with deployment.packages ordered by ecosystem asc, then package asc; each entry includes `ecosystem`, `package`, `version`.

### GET /deployments/{deployment_id} (team own, ops)
Response includes `packages` as `[{ "ecosystem":"...", "package":"...", "version":"..." }, ...]` ordered by ecosystem asc, package asc. `last_scan_day` null before first scan.

### POST /deployments/{deployment_id}/changes (ops, Idempotency-Key)
Unchanged fields/rules (`day`, at least one of `criticality`/`windows`). Returns deployment in same shape as GET.

### GET /exposures (team own-scope, ops)
Query params: `deployment_id` (optional), `ecosystem` (optional; if set must be one of the four else `422 validation_failed`), `limit` (1-500, default 100), `after` (`<deployment_id>/<advisory_id>`).
Ordering: by (`deployment_id`,`advisory_id`) string asc (unchanged). `after` means strictly after that pair.
Success `200`:
```json
{"exposures":[
  {"deployment_id":"d1","advisory_id":"A1","ecosystem":"heron","package":"libz","version":"1.0","opened_day":4,"fix_by":34,"exploited":false,"overdue":false}
], "has_more": false}
```
`version` is the deployment’s current running version for that (ecosystem,package) (raw). Other rules unchanged (404 for unknown/other-team deployment_id, 422 for bad limit/after).

### POST /yanks (feed, Idempotency-Key) — NEW
Body:
```json
{"ecosystem":"heron","package":"libz","version":"2.0.0","day":9}
```
`ecosystem` optional (default `plain`), invalid => `422`. `version` must name a released same-version for (ecosystem,package); if not released => `409 unknown_release`. If already yanked => `409 already_yanked`. Requires Idempotency-Key.
Success `200`:
```json
{"yank":{"ecosystem":"heron","package":"libz","version":"2.0","day":9}}
```
`version` is the released version’s stored raw text. From yank on, no plan upgrades to that yanked release; scans may still report it.

### POST /freezes (team on own deployments, or ops, Idempotency-Key) — NEW
Body:
```json
{"deployment_id":"d1","from":12,"until":15,"day":10}
```
`from>=day` (request day), `until>=from`, ints. Unknown deployment or team accessing another team’s deployment => `404 not_found`. Requires Idempotency-Key (scoped by caller).
Success `201`:
```json
{"freeze":{"deployment_id":"d1","from":12,"until":15,"day":10}}
```
Deployment is frozen on every day d in [from,until] for each freeze; on a frozen plan day, plans include no upgrades for that deployment.

### POST /plans (ops, Idempotency-Key)
Body: `{"day":7,"slots":12}`. One plan per day => `409 already_planned`.
Success `201`:
```json
{"plan":{"day":7,"slots":12,"upgrades":[{"deployment_id":"d1","ecosystem":"heron","package":"libz","version":"2.0"}]}}
```
Slot rules (Stage-2): for ecosystems `wren|heron|crane`, upgrades of the same (ecosystem,package) to the same target version (same-version) count as one slot across deployments; for `plain`, each upgrade is its own slot. A deployment frozen on plan day gets no upgrades. Only non-yanked released versions allowed as targets; targets must be newer than running (ecosystem compare) and close the exposure per advisory ranges (ecosystem). Upgrade version recorded as the released version’s raw text. Deterministic ranking: exposure candidates ranked by weight desc, deployment_id asc, advisory_id asc; for each, choose oldest closing (by ecosystem version order) released non-yanked newer-than-running version that fits slot budget under above rules; if none, pass over.

### GET /summary (ops)
Unchanged shape:
```json
{"day":41,"open_exposures":212,"overdue":9,"exploited_open":14,"risk":187400}
```
Weights use deployment current criticality and current open exposures (ecosystem-aware records).

### GET /_test/export / POST /_test/import
`GET /_test/export` returns JSON (service-owned) including: teams/deployments/tokens/token history, releases (with ecosystem), advisories (with ecosystem,ranges), current deployment_packages (with ecosystem), yanks, freezes, max_day, exposures (with ecosystem), plans (upgrades include ecosystem/version raw), idempotency records.  
`POST /_test/import` restores all; accepts Stage-1 documents (treat missing ecosystem as `plain` for all package-bearing entities). Invalid/foreign => `422 validation_failed` and no change. Success `204`.

## Idempotency (adds)
`POST /yanks` and `POST /freezes` require `Idempotency-Key` (1-200). Same replay/reuse/stale-time rules as other idempotent POSTs.