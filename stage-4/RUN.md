# Exposure Stage 3 - Run

All commands run from the repository root `C:\exposure-result` via WSL2 Ubuntu.

## Build

```bash
wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result/stage-3 && docker build -t exposure-stage3 ."
```

## Run

```bash
wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && docker rm -f exposure3 >/dev/null 2>&1 || true; docker run -d --name exposure3 -e PORT=8080 -p 18080:8080 -v exposure3-data:/data exposure-stage3"
```

## Health check

```bash
wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && curl -s -o - -w '\nHTTP %{http_code}\n' http://localhost:18080/health"
```

## Smoke (reset)

```bash
wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && curl -s -X POST http://localhost:18080/_test/reset -H 'Content-Type: application/json' -d '{\"teams\":[{\"team_id\":\"t1\",\"token\":\"teamtok\"}],\"deployments\":[{\"deployment_id\":\"d1\",\"team_id\":\"t1\",\"criticality\":3,\"windows\":[0,3]}],\"feed_token\":\"feedtok\",\"scanner_token\":\"scantok\",\"ops_token\":\"opstok\"}' -w 'HTTP %{http_code}\n'"
```

## Stage-1 import regression test (compatibility)

```bash
wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && BASE_URL=http://localhost:18080 python3 stage-3/tests/test_stage1_import.py"
```

## Stop

```bash
wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && docker rm -f exposure3"
```

## Notes

- Service honors `PORT` env (default 8080).
- State is persisted in SQLite at `/data/exposure.db` (override with `DB_PATH`). Use a named volume (e.g. `exposure3-data`) to preserve state across restarts.
- No outbound network required at runtime.
- Dashboard: open `http://localhost:18080/dashboard` (no token). Enter ops token to load summary/exposures.
- Stage 3 adds: `requires` on releases, `via` on exposures, `as_of` on `GET /exposures`, `GET /summary`, `GET /deployments/{deployment_id}`, and import/export format `exposure-stage3` v3 (accepts stage-1/2/3 imports).
