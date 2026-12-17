import hashlib
from typing import Any

from .db import jdump, jload
from .validation import err


def canonical_hash(method: str, path: str, body: Any) -> str:
    payload = jdump({"method": method.upper(), "path": path, "body": body})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def check_idempotency(conn, caller_scope: str, key: str, path: str, body: Any) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT caller_scope, idem_key, path, body_hash, status, response_json FROM idempotency WHERE caller_scope=? AND idem_key=?",
        (caller_scope, key),
    ).fetchone()
    if row is None:
        return None
    req_hash = canonical_hash("POST", path, body)
    if row["path"] != path or row["body_hash"] != req_hash:
        raise err(409, "idempotency_key_reuse", "idempotency key reused with different request")
    return {"status": int(row["status"]), "body": jload(row["response_json"])}


def store_idempotency(conn, caller_scope: str, key: str, path: str, body: Any, status: int, response_body: Any) -> None:
    req_hash = canonical_hash("POST", path, body)
    conn.execute(
        """
        INSERT INTO idempotency(caller_scope, idem_key, path, body_hash, status, response_json)
        VALUES(?,?,?,?,?,?)
        ON CONFLICT(caller_scope, idem_key) DO NOTHING
        """,
        (caller_scope, key, path, req_hash, status, jdump(response_body)),
    )
