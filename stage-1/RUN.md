# Exposure Stage 1 - Run

All commands run from the repository root `C:\exposure-result` via WSL2 Ubuntu.

## Build

```bash
wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result/stage-1 && docker build -t exposure-stage1 ."
```

## Run

```bash
wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && docker rm -f exposure1 >/dev/null 2>&1 || true; docker run -d --name exposure1 -e PORT=8080 -p 18080:8080 -v exposure1-data:/data exposure-stage1"
```

## Health check

```bash
wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && curl -s -o - -w '\nHTTP %{http_code}\n' http://localhost:18080/health"
```

## Smoke (reset + release)

```bash
wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && curl -s -X POST http://localhost:18080/_test/reset -H 'Content-Type: application/json' -d '{\"teams\":[{\"team_id\":\"t1\",\"token\":\"teamtok\"}],\"deployments\":[{\"deployment_id\":\"d1\",\"team_id\":\"t1\",\"criticality\":3,\"windows\":[0,3]}],\"feed_token\":\"feedtok\",\"scanner_token\":\"scantok\",\"ops_token\":\"opstok\"}' -w 'HTTP %{http_code}\n'"
```

## Stop

```bash
wsl -d Ubuntu -- bash -lc "cd /mnt/c/exposure-result && docker rm -f exposure1"
```

## Notes

- Service honors `PORT` env (default 8080).
- State is persisted in SQLite at `/data/exposure.db` (override with `DB_PATH`). The named volume `exposure1-data` preserves state across container restart.
- No outbound network required at runtime.
