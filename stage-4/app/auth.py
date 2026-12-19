from typing import Any

from .db import _connect
from .validation import err


def get_caller(token: str | None) -> dict[str, Any]:
    if not token:
        raise err(401, "unauthenticated", "missing bearer token")
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT token, role, team_id, caller_scope, active FROM tokens WHERE token=? AND active=1",
            (token,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise err(401, "unauthenticated", "unknown token")
    return {
        "token": row["token"],
        "role": row["role"],
        "team_id": row["team_id"],
        "caller_scope": row["caller_scope"],
    }


def require_role(caller: dict[str, Any], allowed: set[str]) -> None:
    if caller["role"] not in allowed:
        raise err(403, "forbidden", "caller role not allowed")


def require_deployment_access(caller: dict[str, Any], deployment_row: dict[str, Any] | None) -> dict[str, Any]:
    if deployment_row is None:
        raise err(404, "not_found", "deployment not found")
    if caller["role"] == "team":
        if deployment_row["team_id"] != caller["team_id"]:
            raise err(404, "not_found", "deployment not found")
    return deployment_row
