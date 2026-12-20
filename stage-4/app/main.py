import json
from typing import Any

from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import service
from .auth import get_caller, require_deployment_access, require_role
from .db import init_db, tx
from .idempotency import check_idempotency, store_idempotency
from .validation import ApiError, err, error_response, expect_object, parse_after, parse_as_of, parse_ecosystem_value, parse_known, parse_limit

app = FastAPI()


@app.on_event("startup")
def _startup() -> None:
    init_db()


@app.exception_handler(ApiError)
async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
    return error_response(exc)


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    return error_response(ApiError(422, "validation_failed", "request validation failed"))


@app.exception_handler(Exception)
async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
    return error_response(ApiError(500, "internal_error", "internal error"))


async def parse_json_body(request: Request) -> Any:
    try:
        raw = await request.body()
    except Exception:
        raise err(422, "validation_failed", "invalid body")
    if not raw:
        raise err(422, "validation_failed", "missing JSON body")
    try:
        return json.loads(raw)
    except Exception:
        raise err(422, "validation_failed", "malformed JSON")


def get_bearer(authorization: str | None) -> str | None:
    if authorization is None:
        return None
    if not authorization.startswith("Bearer "):
        return authorization
    return authorization[len("Bearer "):]


def require_idempotency_key(idempotency_key: str | None) -> str:
    if idempotency_key is None or not isinstance(idempotency_key, str) or len(idempotency_key) < 1 or len(idempotency_key) > 200:
        raise err(422, "validation_failed", "Idempotency-Key header required (1-200 chars)")
    return idempotency_key


def handle_idempotent(request_path: str, body: Any, caller: dict[str, Any], key: str, compute):
    with tx() as conn:
        replay = check_idempotency(conn, caller["caller_scope"], key, request_path, body)
        if replay is not None:
            return JSONResponse(status_code=replay["status"], content=replay["body"])
        status, resp_body = compute(conn)
        store_idempotency(conn, caller["caller_scope"], key, request_path, body, status, resp_body)
        return JSONResponse(status_code=status, content=resp_body)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Exposure Dashboard</title>
  <style>
    body { font-family: Arial, sans-serif; margin: 24px; color: #1a1a1a; background: #f7f7f5; }
    h1 { margin-top: 0; }
    .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 12px; }
    input, select, button { padding: 8px; font-size: 14px; }
    #summary { display: none; gap: 16px; margin: 16px 0; flex-wrap: wrap; }
    .card { background: #fff; border: 1px solid #ddd; padding: 12px 16px; border-radius: 6px; min-width: 120px; }
    .label { font-size: 12px; color: #555; display:block; }
    .value { font-size: 20px; font-weight: bold; }
    #dashboard-error { display: none; color: #a40000; background: #fff0f0; border: 1px solid #f2caca; padding: 10px; margin: 10px 0; border-radius: 4px; }
    table { border-collapse: collapse; width: 100%; background: #fff; }
    th, td { border: 1px solid #ddd; padding: 8px; text-align: left; font-size: 14px; }
    th { background: #f0f0ee; }
    #exposures-wrap { display: none; }
  </style>
</head>
<body>
  <h1>Exposure Dashboard</h1>
  <div class="row">
    <label>Ops token <input id="token" data-testid="dashboard-token" type="text" /></label>
    <button id="open" data-testid="dashboard-open">Open</button>
    <button id="refresh" data-testid="dashboard-refresh">Refresh</button>
    <label>Ecosystem
      <select id="ecosystem" data-testid="exposures-ecosystem">
        <option value="">All</option>
        <option value="plain">plain</option>
        <option value="wren">wren</option>
        <option value="heron">heron</option>
        <option value="crane">crane</option>
      </select>
    </label>
  </div>
  <div id="dashboard-error" data-testid="dashboard-error"></div>
  <div id="summary">
    <div class="card"><span class="label">Day</span><span class="value" id="summary-day" data-testid="summary-day"></span></div>
    <div class="card"><span class="label">Open exposures</span><span class="value" id="summary-open-exposures" data-testid="summary-open-exposures"></span></div>
    <div class="card"><span class="label">Overdue</span><span class="value" id="summary-overdue" data-testid="summary-overdue"></span></div>
    <div class="card"><span class="label">Exploited open</span><span class="value" id="summary-exploited-open" data-testid="summary-exploited-open"></span></div>
    <div class="card"><span class="label">Risk</span><span class="value" id="summary-risk" data-testid="summary-risk"></span></div>
  </div>
  <div id="exposures-wrap">
    <h2>Exposures</h2>
    <table>
      <thead><tr><th>Deployment</th><th>Advisory</th><th>Package</th><th>Version</th><th>Due</th><th>State</th></tr></thead>
      <tbody id="exposures" data-testid="exposures"></tbody>
    </table>
  </div>
<script>
(function(){
  const tokenEl = document.getElementById('token');
  const errEl = document.getElementById('dashboard-error');
  const summaryEl = document.getElementById('summary');
  const exposuresWrap = document.getElementById('exposures-wrap');
  const tbody = document.getElementById('exposures');
  const ecoEl = document.getElementById('ecosystem');
  let loaded = false;

  function showError(msg) {
    errEl.textContent = msg;
    errEl.style.display = 'block';
    summaryEl.style.display = 'none';
    exposuresWrap.style.display = 'none';
    tbody.innerHTML = '';
    ['summary-day','summary-open-exposures','summary-overdue','summary-exploited-open','summary-risk'].forEach(id => {
      const el = document.getElementById(id); el.textContent = '';
    });
    loaded = false;
  }
  function hideError() { errEl.textContent=''; errEl.style.display='none'; }

  async function loadFleet() {
    const token = tokenEl.value;
    const eco = ecoEl.value;
    hideError();
    const headers = { 'Authorization': 'Bearer ' + token };
    let sumRes;
    try {
      sumRes = await fetch('/summary', { headers });
    } catch (e) {
      showError('Network error');
      return;
    }
    if (sumRes.status === 401 || sumRes.status === 403) {
      let msg = 'Unauthorized';
      try { const j = await sumRes.json(); if (j && j.error && j.error.message) msg = j.error.message; } catch(_){}
      showError(msg);
      return;
    }
    if (!sumRes.ok) {
      showError('Failed to load summary');
      return;
    }
    const sum = await sumRes.json();
    let url = '/exposures?limit=50';
    if (eco) url += '&ecosystem=' + encodeURIComponent(eco);
    let expRes;
    try { expRes = await fetch(url, { headers }); } catch(e) { showError('Network error'); return; }
    if (expRes.status === 401 || expRes.status === 403) {
      let msg = 'Unauthorized';
      try { const j = await expRes.json(); if (j && j.error && j.error.message) msg = j.error.message; } catch(_){}
      showError(msg);
      return;
    }
    if (!expRes.ok) { showError('Failed to load exposures'); return; }
    const exp = await expRes.json();
    document.getElementById('summary-day').textContent = String(sum.day);
    document.getElementById('summary-open-exposures').textContent = String(sum.open_exposures);
    document.getElementById('summary-overdue').textContent = String(sum.overdue);
    document.getElementById('summary-exploited-open').textContent = String(sum.exploited_open);
    document.getElementById('summary-risk').textContent = String(sum.risk);
    summaryEl.style.display = 'flex';
    tbody.innerHTML = '';
    const items = (exp.exposures || []).slice(0, 50);
    for (const item of items) {
      const key = item.deployment_id + '/' + item.advisory_id;
      const tr = document.createElement('tr');
      tr.setAttribute('data-testid', 'exposure-' + key);
      function td(name, value) {
        const cell = document.createElement('td');
        cell.setAttribute('data-testid', 'exposure-' + key + '-' + name);
        cell.textContent = value;
        return cell;
      }
      const depTd = document.createElement('td'); depTd.textContent = item.deployment_id; tr.appendChild(depTd);
      const advTd = document.createElement('td'); advTd.textContent = item.advisory_id; tr.appendChild(advTd);
      tr.appendChild(td('package', item.ecosystem + ' ' + item.package));
      tr.appendChild(td('version', item.version));
      tr.appendChild(td('due', String(item.fix_by)));
      let state = 'open';
      if (item.exploited) state = 'exploited'; else if (item.overdue) state = 'overdue';
      tr.appendChild(td('state', state));
      tbody.appendChild(tr);
    }
    exposuresWrap.style.display = 'block';
    loaded = true;
  }

  document.getElementById('open').addEventListener('click', loadFleet);
  document.getElementById('refresh').addEventListener('click', loadFleet);
  ecoEl.addEventListener('change', function(){ if (loaded) loadFleet(); });
})();
</script>
</body>
</html>"""


@app.get("/dashboard")
def dashboard() -> HTMLResponse:
    return HTMLResponse(content=DASHBOARD_HTML, status_code=200)


@app.post("/_test/reset")
async def reset(request: Request) -> Response:
    body = await parse_json_body(request)
    obj = expect_object(body)
    with tx() as conn:
        service.reset_state(conn, obj)
    return Response(status_code=204)


@app.get("/_test/export")
def export_state() -> JSONResponse:
    with tx(immediate=False) as conn:
        doc = service.export_state(conn)
    return JSONResponse(status_code=200, content=doc)


@app.post("/_test/import")
async def import_state(request: Request) -> Response:
    body = await parse_json_body(request)
    obj = expect_object(body)
    with tx() as conn:
        service.import_state(conn, obj)
    return Response(status_code=204)


@app.post("/tokens")
async def post_tokens(request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"ops"})
    key = require_idempotency_key(idempotency_key)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        return service.rotate_token(conn, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.post("/releases")
async def post_releases(request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"feed"})
    key = require_idempotency_key(idempotency_key)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        return service.create_release(conn, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.post("/advisories")
async def post_advisories(request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"feed"})
    key = require_idempotency_key(idempotency_key)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        return service.create_advisory(conn, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.post("/advisories/{advisory_id}/exploited")
async def post_advisory_exploited(advisory_id: str, request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"feed"})
    key = require_idempotency_key(idempotency_key)
    with tx(immediate=False) as conn:
        service.ensure_advisory_exists(conn, advisory_id)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        service.ensure_advisory_exists(conn, advisory_id)
        return service.mark_exploited(conn, advisory_id, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.post("/advisories/{advisory_id}/amendments")
async def post_advisory_amendments(advisory_id: str, request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"feed"})
    key = require_idempotency_key(idempotency_key)
    with tx(immediate=False) as conn:
        service.ensure_advisory_exists(conn, advisory_id)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        service.ensure_advisory_exists(conn, advisory_id)
        return service.amend_advisory(conn, advisory_id, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.post("/advisories/{advisory_id}/withdrawal")
async def post_advisory_withdrawal(advisory_id: str, request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"feed"})
    key = require_idempotency_key(idempotency_key)
    with tx(immediate=False) as conn:
        service.ensure_advisory_exists(conn, advisory_id)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        service.ensure_advisory_exists(conn, advisory_id)
        return service.withdraw_advisory(conn, advisory_id, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.post("/acceptances")
async def post_acceptances(request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"team", "ops"})
    key = require_idempotency_key(idempotency_key)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        return service.create_acceptance(conn, caller, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.get("/advisories/{advisory_id}")
def get_advisory(advisory_id: str, authorization: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"ops"})
    with tx(immediate=False) as conn:
        adv = service.get_advisory(conn, advisory_id)
    return JSONResponse(status_code=200, content={"advisory": adv})


@app.post("/deployments/{deployment_id}/scans")
async def post_scan(deployment_id: str, request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"scanner"})
    key = require_idempotency_key(idempotency_key)
    with tx(immediate=False) as conn:
        service.ensure_deployment_exists(conn, deployment_id)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        service.ensure_deployment_exists(conn, deployment_id)
        return service.scan_deployment(conn, deployment_id, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.get("/deployments/{deployment_id}")
def get_deployment(deployment_id: str, authorization: str | None = Header(default=None), as_of: str | None = Query(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"team", "ops"})
    asof = parse_as_of(as_of)
    with tx(immediate=False) as conn:
        dep = service.get_deployment_row(conn, deployment_id)
        require_deployment_access(caller, dep)
        full = service.get_deployment(conn, deployment_id, as_of=asof)
    return JSONResponse(status_code=200, content={"deployment": full})


@app.post("/deployments/{deployment_id}/changes")
async def post_change(deployment_id: str, request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"ops"})
    key = require_idempotency_key(idempotency_key)
    with tx(immediate=False) as conn:
        service.ensure_deployment_exists(conn, deployment_id)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        service.ensure_deployment_exists(conn, deployment_id)
        return service.change_deployment(conn, deployment_id, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.get("/exposures")
def get_exposures(
    authorization: str | None = Header(default=None),
    deployment_id: str | None = Query(default=None),
    ecosystem: str | None = Query(default=None),
    limit: str | None = Query(default=None),
    after: str | None = Query(default=None),
    as_of: str | None = Query(default=None),
    known: str | None = Query(default=None),
) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"team", "ops"})
    lim = parse_limit(limit)
    aft = parse_after(after)
    eco = parse_ecosystem_value(ecosystem) if ecosystem is not None else None
    asof = parse_as_of(as_of)
    known_day = parse_known(known)
    with tx(immediate=False) as conn:
        if deployment_id is not None:
            dep = service.get_deployment_row(conn, deployment_id)
            require_deployment_access(caller, dep)
        items, has_more = service.list_exposures(conn, caller, deployment_id, eco, lim, aft, as_of=asof, known=known_day)
    return JSONResponse(status_code=200, content={"exposures": items, "has_more": has_more})


@app.post("/yanks")
async def post_yanks(request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"feed"})
    key = require_idempotency_key(idempotency_key)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        return service.create_yank(conn, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.post("/freezes")
async def post_freezes(request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"team", "ops"})
    key = require_idempotency_key(idempotency_key)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        return service.create_freeze(conn, caller, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.post("/plans")
async def post_plans(request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"ops"})
    key = require_idempotency_key(idempotency_key)
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        return service.create_plan(conn, obj)
    return handle_idempotent(request.url.path, obj, caller, key, compute)


@app.get("/summary")
def get_summary(authorization: str | None = Header(default=None), as_of: str | None = Query(default=None), known: str | None = Query(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"ops"})
    asof = parse_as_of(as_of)
    known_day = parse_known(known)
    with tx(immediate=False) as conn:
        s = service.get_summary(conn, as_of=asof, known=known_day)
    return JSONResponse(status_code=200, content=s)


@app.get("/_debug/db/amendments")
def debug_amendments(advisory: str | None = Query(default=None)) -> JSONResponse:
    # Developer-only debug endpoint: return advisory_amend request_events for an advisory
    with tx(immediate=False) as conn:
        if advisory is None:
            rows = [dict(r) for r in conn.execute("SELECT seq, day, path, payload_json FROM request_events WHERE kind='advisory_amend' ORDER BY day, seq").fetchall()]
        else:
            rows = [dict(r) for r in conn.execute("SELECT seq, day, path, payload_json FROM request_events WHERE kind='advisory_amend' AND path LIKE ? ORDER BY day, seq", (f"/advisories/{advisory}/%",)).fetchall()]
    # Coerce payload into JSON structure for easier reading
    out = []
    for r in rows:
        try:
            payload = json.loads(r['payload_json'])
        except Exception:
            payload = r['payload_json']
        out.append({"seq": r['seq'], "day": r['day'], "path": r['path'], "payload": payload})
    return JSONResponse(status_code=200, content={"request_events": out})
