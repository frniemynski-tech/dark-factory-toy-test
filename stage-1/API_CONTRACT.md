# API_CONTRACT.md — Exposure Stage 1

Base: `http://<host>:${PORT}`. JSON only. All responses are JSON (except 204 has no body).
Error (all non-2xx except 204): `{"error":{"code":"<code>","message":"<text>"}}`.

## Auth
- Header: `Authorization: Bearer <token>` required for all endpoints except `GET /health`, `POST /_test/reset`, `GET /_test/export`, `POST /_test/import`.
- Missing/unknown token -> `401 {"error":{"code":"unauthenticated","message":"..."}}`.
- Known token but not allowed -> `403 {"error":{"code":"forbidden","message":"..."}}`.
- Team calling another team's deployment -> `404 {"error":{"code":"not_found","message":"..."}}` (not 403).

## Common validation
- Malformed JSON / missing field / wrong type / out-of-range value -> `422 validation_failed`.
- Request body (or any nested object) with a field not named for it -> `422 validation_failed`.
- Unknown id in path -> `404 not_found`.
- Version: `MAJOR.MINOR.PATCH`, each 0-9 digits, no leading zero (`0` allowed). Compare numerically by component.
- Name (`package`): `^[a-z0-9][a-z0-9-]{0,63}$`.
- Ids (`team_id`,`deployment_id`,`advisory_id`): `^[A-Za-z0-9_.:-]{1,64}$`.
- String ordering is lexicographic character-by-character.
- Day: integer >= 0. Stale: if request `day` < highest accepted day -> `409 stale_time` (no change). Highest accepted day rises only on 200/201 responses carrying a `day`. `POST /_test/reset` sets highest accepted day to 0.

## Endpoints

### GET /health
- Auth: none. -> `200` (body may be `{"status":"ok"}` or similar JSON) once ready.

### POST /_test/reset
- Auth: none.
- Body:
```json
{"teams":[{"team_id":"t1","token":"..."}],
 "deployments":[{"deployment_id":"d1","team_id":"t1","criticality":3,"windows":[0,3]}],
 "feed_token":"...","scanner_token":"...","ops_token":"..."}
```
- Rules: ids/tokens unique non-empty strings; criticality int 1-5; windows non-empty list of distinct ints 0-6; every deployment.team_id listed. No extra fields.
- Success: `204` (empty). Invalid body -> `422 validation_failed` and no change.
- Effect: replaces ALL state; highest accepted day = 0; no releases/advisories/scans/plans; clears idempotency history.

### POST /tokens (ops, Idempotency-Key required)
- Body (exactly one selector + token + day; no extra fields):
  - team: `{"team_id":"t1","token":"new","day":12}`
  - feed: `{"role":"feed","token":"new","day":12}`
  - scanner: `{"role":"scanner","token":"new","day":12}`
  - ops: `{"role":"ops","token":"new","day":12}`
- `role` only `feed`|`scanner`|`ops`. Unknown team -> `404 not_found`. Token ever held by any caller -> `409 token_taken`.
- Success: `200 {"token":{"team_id":"t1","day":12}}` or `{"token":{"role":"feed","day":12}}` (token value NOT returned).
- Effect: old token becomes unknown; new token acts as that caller. Idempotency scope is the logical caller (survives rotation).

### POST /releases (feed, Idempotency-Key required)
- Body: `{"package":"libz","version":"1.2.0","day":0}`
- Duplicate (package,version) -> `409 already_released`.
- Success: `201 {"release":{"package":"libz","version":"1.2.0","day":0}}`.

### POST /advisories (feed, Idempotency-Key required)
- Body:
```json
{"advisory_id":"A1","package":"libz",
 "ranges":[{"introduced":"1.0.0","fixed":"1.2.0"}],
 "severity":75,"likelihood":120,"day":3}
```
- ranges: 1-10 items. each range `{"introduced": <version|null>, "fixed": <version|null>}`; no extra fields. version inside when (introduced null or v>=introduced) and (fixed null or v < fixed). if both versions, introduced < fixed. severity int 0-100. likelihood int 0-1000.
- Known advisory_id -> `409 already_exists`. Package need not exist.
- Success: `201 {"advisory":{"advisory_id":"A1","package":"libz","ranges":[...],"severity":75,"likelihood":120,"published_day":3,"exploited_day":null}}`
- Side effect: opens exposures for deployments currently running package at a version inside any range (opened_day = request day).

### POST /advisories/{advisory_id}/exploited (feed, Idempotency-Key required)
- Body: `{"day":9}`
- Unknown advisory -> `404 not_found`. Already exploited -> `409 already_exploited`.
- Success: `200 {"advisory":{...,"exploited_day":9}}` (full advisory object).

### GET /advisories/{advisory_id} (ops)
- Success: `200 {"advisory":{...}}`. Unknown -> `404`.

### POST /deployments/{deployment_id}/scans (scanner, Idempotency-Key required)
- Body: `{"day":4,"packages":[{"package":"libz","version":"1.0.0"}]}`
- Replaces full running set; empty list = runs nothing. Duplicate package in list -> `422 validation_failed`.
- Package/version not released -> `409 unknown_release`. Unknown deployment -> `404`.
- Success: `200 {"deployment":{<deployment object>}}` (see deployment shape). Updates last_scan_day and recomputes exposures for this deployment.

### GET /deployments/{deployment_id} (team own, ops)
- Team may read only own deployment; other team's -> `404 not_found`.
- Success: `200 {"deployment":{"deployment_id":"d1","team_id":"t1","criticality":3,"windows":[0,3],"packages":[{"package":"libz","version":"1.0.0"}],"last_scan_day":4}}`
- `packages` sorted by package name (string). `last_scan_day` is null before first scan.

### POST /deployments/{deployment_id}/changes (ops, Idempotency-Key required)
- Body: `{"day":20,"criticality":5,"windows":[1,4]}` — carries `day` and at least one of `criticality`/`windows`; no extra fields.
- Applies from change day onward (record/weights/future plans use new values). Does NOT move fix_by of already-open exposures.
- Success: `200 {"deployment":{...}}`.

### GET /exposures (team own-scope, ops)
- Query: `deployment_id` (optional), `limit` (optional, int 1-500, default 100), `after` (optional, `<deployment_id>/<advisory_id>`).
- Bad limit/after format -> `422 validation_failed`. Unknown deployment_id or other team's (to team) -> `404 not_found`.
- Returns open exposures only, ordered by (`deployment_id`, `advisory_id`) string-asc. `after` means strictly after that pair.
- Success: `200 {"exposures":[<exposure>...],"has_more":bool}`
- Exposure object:
```json
{"deployment_id":"d1","advisory_id":"A1","package":"libz","version":"1.0.0",
 "opened_day":4,"fix_by":34,"exploited":false,"overdue":false}
```
- `version` = version deployment currently runs for that package. `fix_by = opened_day + delta` (severity>=90:+7, 70-89:+30, 40-69:+90, <40:+180). `exploited` true once advisory has exploited_day. `overdue` true when highest accepted day > fix_by.

### POST /plans (ops, Idempotency-Key required)
- Body: `{"day":7,"slots":12}` (`slots` int 0-1000).
- Day already has plan -> `409 already_planned`.
- Success: `201 {"plan":{"day":7,"slots":12,"upgrades":[{"deployment_id":"d1","package":"libz","version":"1.2.0"}]}}`
- Algorithm (normative per spec): consider open exposures on deployments whose windows include plan day and for which some released version newer than the running version would close that exposure. Rank by weight on plan day desc, tie deployment_id asc, then advisory_id asc. Iterate: if no upgrade yet for (deployment_id,package) add upgrade to oldest released version newer than running version that lies outside every range of that advisory. Stop at `slots` or end. At most 1 per (deployment,package). Plan changes nothing.

### GET /summary (ops)
- Success: `200 {"day":<max_day>,"open_exposures":N,"overdue":N,"exploited_open":N,"risk":N}`
- `risk` = sum of weights of open exposures on max_day. Weight = criticality * severity * (10 if advisory.exploited_day != null and exploited_day <= d else 1) * (5 if d > fix_by else 1). Use deployment's current criticality.

### GET /_test/export
- Auth: none. Returns `200` JSON document (service-owned format) sufficient for import.

### POST /_test/import
- Auth: none. Body: previously exported document.
- Success: `204`. Invalid/foreign document -> `422 validation_failed` and no change. Restores full state incl. max_day, idempotency records, token history, exposures, plans.

## Idempotency (all listed POSTs)
- Header: `Idempotency-Key` (1-200 chars). Missing/invalid -> `422 validation_failed`.
- Scope: per logical caller (survives token rotation), not per token value.
- Same key + same body + same path => replay stored response (status+body), no side effects. Includes refusal responses.
- Same key + different body OR different path => `409 idempotency_key_reuse`.
- Replay is recognized before `stale_time`. Persisted across restart.
