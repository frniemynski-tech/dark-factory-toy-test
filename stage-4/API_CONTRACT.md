# API_CONTRACT.md - Exposure Stage 3

Base: `http://<host>:${PORT}`. JSON only. 204 has no body. Errors: `{"error":{"code":"<code>","message":"<text>"}}`.

Stage 3 extends Stage 2 in place. All Stage-1/2 rules remain unless noted.

## Auth
- `Authorization: Bearer <token>` required for all endpoints except `GET /health`, `POST /_test/reset`, `GET /_test/export`, `POST /_test/import`, `GET /dashboard`.
- Missing/unknown -> `401 unauthenticated`. Known but not allowed -> `403 forbidden`. Team accessing another team deployment -> `404 not_found`.

## Common validation
- Unknown field in any request body or nested object -> `422 validation_failed`.
- `ecosystem` (when present): one of `plain`, `wren`, `heron`, `crane`; any other -> `422 validation_failed`. Omitted where optional => treated as `plain`.
- Version text length > 64 => `422 validation_failed`. Version format/order by ecosystem per Stage 2 rules.
- `as_of` query (where supported): integer from 0 to the highest accepted day. Invalid (including a future day) => `422 validation_failed`. If `as_of < as_of_floor` => `409 stale_time` with message `as_of is before floor`.

## New in Stage 3

### POST /releases (feed, Idempotency-Key)
Body adds optional `requires` (default `[]`):
```json
{"ecosystem":"plain","package":"app","version":"1.0.0","day":0,
 "requires":[{"ecosystem":"plain","package":"libz","version":"1.0.0","range":{"introduced":"1.0.0","fixed":"2.0.0"}}]}
```
- `requires` must be a list. Each item: object with optional `ecosystem` (default `plain`), required `package` (name rules), and `version` and/or `range` (at least one). Unknown fields rejected.
- `version`, when present, is validated per the item's ecosystem. `range`, when present, is a range object (`introduced`/`fixed`, null or valid version; if both present `introduced < fixed`) validated per the item's ecosystem.
- Duplicate same (ecosystem,package) within `requires` => `422 validation_failed`.
- Versions stored as raw text. Duplicate same-version release for (ecosystem,package) => `409 already_released`.
Success `201` echoes normalized requires (including provided `range`/`version` fields):
```json
{"release":{"ecosystem":"plain","package":"app","version":"1.0.0","day":0,
 "requires":[{"ecosystem":"plain","package":"libz","version":"1.0.0","range":{"introduced":"1.0.0","fixed":"2.0.0"}}]}}
```

### GET /exposures (team own-scope, ops)
Adds optional `as_of=<day>` query. When present, returns exposures that were open at `as_of` (`opened_day <= as_of` and (`closed_day` is null or `> as_of`)), with `overdue`/`exploited` evaluated against `as_of`. Without `as_of`, behavior unchanged (current state, evaluated against max_day).
Each exposure record now includes `via` (top-level package names):
```json
{"deployment_id":"d1","advisory_id":"A1","ecosystem":"wren","package":"libz","version":"1.0.0",
 "opened_day":4,"fix_by":34,"exploited":false,"overdue":false,
 "via":["api","worker"]}
```
`via` is the deterministic sorted list of top-level package names from which the vulnerable package can be reached by following requirements between packages the deployment runs; it includes the package itself when top-level and is empty when no top-level package reaches it.

### GET /summary (ops)
Adds optional `as_of=<day>` query. When present, summary counts/weights/overdue/exploited_open reflect state as of `as_of` (and `day` in response is `as_of`). Without `as_of`, unchanged.

### GET /deployments/{deployment_id} (team own, ops)
Adds optional `as_of=<day>` query. When present, `packages`/`last_scan_day` reflect latest scan with day <= `as_of`; if none, `packages` is empty and `last_scan_day` is null. Without `as_of`, unchanged.

### POST /plans (ops, Idempotency-Key)
Dependency-aware validity (Stage 3): selected upgrade targets must be released, non-yanked, and dependency-satisfiable recursively (no missing/yanked requirement in closure; cycles invalid). A selected plan must include required dependency upgrades needed by chosen targets when current deployment versions do not satisfy them. Slot rule unchanged (wren/heron/crane same ecosystem+package+same-version share 1 slot across deployments; plain 1 each). Frozen deployments and yanked targets excluded.
Deterministic choice: weight desc, deployment_id asc, advisory_id asc, target version asc, fewer extra dependency upgrades asc; pick oldest closing feasible target whose full closure fits remaining slots.

### GET /_test/export
Returns Stage-3 document:
```json
{"format":"exposure-stage3","version":3,"max_day":...,"as_of_floor":..., "deployment_scans":[...], "deployment_changes":[...], ...}
```
Includes `requires` on releases, `via` on exposures, `as_of_floor`, and history arrays `deployment_scans`/`deployment_changes` for as_of fidelity.

### POST /_test/import
Accepts `exposure-stage1` v1, `exposure-stage2` v2, and `exposure-stage3` v3.
- stage-1: ecosystem defaults to plain, requires=[], via=[], as_of_floor=max_day; history reconstructed minimally (initial change row per deployment, scan snapshot from current packages when `last_scan_day` present).
- stage-2: requires=[], via=[], as_of_floor=max_day; history reconstructed minimally as above.
- stage-3: full fidelity including requires/via/as_of_floor and optional `deployment_scans`/`deployment_changes` (validated when present; missing => minimal reconstruction).
Invalid/unknown => `422 validation_failed` with no state change. Idempotency replay preserved exactly.

## Endpoints (unchanged semantics)
`GET /health`, `GET /dashboard`, `POST /_test/reset`, `POST /tokens`, `POST /advisories`, `POST /advisories/{id}/exploited`, `GET /advisories/{id}`, `POST /deployments/{id}/scans`, `POST /deployments/{id}/changes`, `POST /yanks`, `POST /freezes` retain Stage-2 behavior (with Stage-3 field additions where applicable in responses/exports).
