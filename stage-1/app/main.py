import json
from typing import Any

from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import service
from .auth import get_caller, require_deployment_access, require_role
from .db import get_conn, init_db, tx
from .idempotency import check_idempotency, store_idempotency
from .validation import ApiError, err, error_response, expect_object, parse_after, parse_limit, reject_extra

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
        # treat as unknown/missing token per spec? better unauthenticated
        return authorization
    return authorization[len("Bearer ") :]


def require_idempotency_key(idempotency_key: str | None) -> str:
    if idempotency_key is None or not isinstance(idempotency_key, str) or len(idempotency_key) < 1 or len(idempotency_key) > 200:
        raise err(422, "validation_failed", "Idempotency-Key header required (1-200 chars)")
    return idempotency_key


def idem_response_or_store(conn, caller_scope: str, key: str, path: str, body: Any, status: int, resp_body: Any) -> JSONResponse:
    store_idempotency(conn, caller_scope, key, path, body, status, resp_body)
    return JSONResponse(status_code=status, content=resp_body)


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


@app.post("/_test/reset")
async def reset(request: Request) -> JSONResponse:
    body = await parse_json_body(request)
    obj = expect_object(body)
    with tx() as conn:
        service.reset_state(conn, obj)
    return JSONResponse(status_code=204, content=None)


@app.get("/_test/export")
def export_state() -> JSONResponse:
    with tx(immediate=False) as conn:
        doc = service.export_state(conn)
    return JSONResponse(status_code=200, content=doc)


@app.post("/_test/import")
async def import_state(request: Request) -> JSONResponse:
    body = await parse_json_body(request)
    obj = expect_object(body)
    with tx() as conn:
        service.import_state(conn, obj)
    return JSONResponse(status_code=204, content=None)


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
    # path id existence check before body? order: token, role, path ids, body...
    with tx() as conn:
        # we need to check advisory exists before body per order; but also idempotency replay must work even if? 
        # safer: check existence outside compute? but compute is transactional.
        pass
    body = await parse_json_body(request)
    obj = expect_object(body)
    def compute(conn):
        service.ensure_advisory_exists(conn, advisory_id)
        return service.mark_exploited(conn, advisory_id, obj)
    # But need to check path existence before body validation? The global order says "ids in the path, the body..."
    # We'll handle inside compute but also do a pre-check for existence? For idempotent replay, we must return replay before stale_time but after body/idempotency.
    # Easiest: pre-check advisory existence in a read tx, then validate body, then idem.
    with tx(immediate=False) as conn:
        service.ensure_advisory_exists(conn, advisory_id)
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
def get_deployment(deployment_id: str, authorization: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"team", "ops"})
    with tx(immediate=False) as conn:
        dep = service.get_deployment_row(conn, deployment_id)
        require_deployment_access(caller, dep)
        full = service.get_deployment(conn, deployment_id)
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
    limit: str | None = Query(default=None),
    after: str | None = Query(default=None),
) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"team", "ops"})
    lim = parse_limit(limit)
    aft = parse_after(after)
    with tx(immediate=False) as conn:
        if deployment_id is not None:
            dep = service.get_deployment_row(conn, deployment_id)
            require_deployment_access(caller, dep)
        items, has_more = service.list_exposures(conn, caller, deployment_id, lim, aft)
    return JSONResponse(status_code=200, content={"exposures": items, "has_more": has_more})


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
def get_summary(authorization: str | None = Header(default=None)) -> JSONResponse:
    caller = get_caller(get_bearer(authorization))
    require_role(caller, {"ops"})
    with tx(immediate=False) as conn:
        s = service.get_summary(conn)
    return JSONResponse(status_code=200, content=s)
