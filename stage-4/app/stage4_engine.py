from __future__ import annotations

from typing import Any

from .db import get_import_floor_day, get_max_day, jdump, jload, set_max_day
from .validation import err, is_int, parse_day, parse_id, parse_ranges, parse_severity, reject_extra, require_fields


def record_event(conn, day: int, kind: str, path: str, payload: dict[str, Any]) -> int:
    cur = conn.execute(
        "INSERT INTO request_events(day, kind, path, payload_json) VALUES(?,?,?,?)",
        (day, kind, path, jdump(payload)),
    )
    return int(cur.lastrowid)


def get_known_cutoff_seq(conn, known: int) -> int | None:
    row = conn.execute(
        "SELECT MIN(seq) AS min_seq FROM request_events WHERE day > ?",
        (known,),
    ).fetchone()
    if row is None or row["min_seq"] is None:
        return None
    return int(row["min_seq"])


def check_as_of_known(conn, as_of: int | None, known: int | None) -> tuple[int | None, int | None]:
    if known is None:
        return as_of, None
    if as_of is None:
        raise err(422, "validation_failed", "known requires as_of")
    max_day = get_max_day(conn)
    if known < as_of or known > max_day:
        raise err(422, "validation_failed", "known must be from as_of to highest accepted day")
    import_floor = get_import_floor_day(conn)
    if known < import_floor:
        raise err(422, "validation_failed", "known is before import floor")
    return as_of, known


def check_scan_stale(conn, day: int) -> None:
    highest = get_max_day(conn)
    import_floor = get_import_floor_day(conn)
    if import_floor > 0 and day < import_floor:
        raise err(409, "stale_time", "day is stale")
    if day < highest - 14:
        raise err(409, "stale_time", "day is stale")


def advisory_obj(row: Any) -> dict[str, Any]:
    return {
        "advisory_id": row["advisory_id"],
        "ecosystem": row["ecosystem"],
        "package": row["package"],
        "ranges": jload(row["ranges_json"]),
        "severity": int(row["severity"]),
        "likelihood": int(row["likelihood"]),
        "published_day": int(row["published_day"]),
        "exploited_day": int(row["exploited_day"]) if row["exploited_day"] is not None else None,
        "amended_day": int(row["amended_day"]) if row["amended_day"] is not None else None,
        "withdrawn_day": int(row["withdrawn_day"]) if row["withdrawn_day"] is not None else None,
    }


def _ensure_advisory_row(conn, advisory_id: str):
    row = conn.execute("SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)).fetchone()
    if row is None:
        raise err(404, "not_found", "advisory not found")
    return row


def amend_advisory(conn, advisory_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"day", "ranges", "severity"})
    require_fields(body, {"day"})
    if "ranges" not in body and "severity" not in body:
        raise err(422, "validation_failed", "must include ranges and/or severity")
    day = parse_day(body["day"], "day")
    if day < get_max_day(conn):
        raise err(409, "stale_time", "day is stale")
    row = _ensure_advisory_row(conn, advisory_id)
    if row["withdrawn_day"] is not None:
        raise err(409, "withdrawn", "advisory withdrawn")
    ecosystem = row["ecosystem"]
    updates = []
    params: list[Any] = []
    if "ranges" in body:
        ranges = parse_ranges(body["ranges"], ecosystem)
        updates.append("ranges_json=?")
        params.append(jdump(ranges))
    prev_severity = int(row["severity"]) if row["severity"] is not None else 0
    if "severity" in body:
        severity = parse_severity(body["severity"])
        updates.append("severity=?")
        params.append(severity)
    updates.append("amended_day=?")
    params.append(day)
    params.append(advisory_id)
    conn.execute("UPDATE advisories SET " + ", ".join(updates) + " WHERE advisory_id=?", tuple(params))
    row2 = _ensure_advisory_row(conn, advisory_id)

    # Recompute exposures for this advisory across deployments carrying the package.
    advisory = advisory_obj(row2)
    from .exposure import advisory_matches_version, _build_via, fix_by_for
    dep_rows = conn.execute(
        "SELECT deployment_id, version FROM deployment_packages WHERE ecosystem=? AND package=?",
        (advisory["ecosystem"], advisory["package"]),
    ).fetchall()
    seen_deps = set()
    for dep in dep_rows:
        dep_id = dep["deployment_id"]
        seen_deps.add(dep_id)
        version = dep["version"]
        matches = advisory_matches_version(advisory, version)
        open_row = conn.execute(
            "SELECT id FROM exposures WHERE deployment_id=? AND advisory_id=? AND closed_day IS NULL",
            (dep_id, advisory_id),
        ).fetchone()
        if matches and open_row is None:
            # Do NOT retroactively change opened_day for existing exposures via amendment.
            # Only create a new exposure when an advisory newly covers a deployment at this moment.
            # The opened_day should be the first day the deployment had the vulnerable version
            # as seen by the scan; for an amendment we should use start_day from advisory_coverage_start_day
            # and the current scan `day` as the moment the deployment runs the version.
            # Compute opened_day as max(day, start_day_adv) where start_day_adv is derived below.
            # Find coverage start from advisory history
            from .exposure import advisory_coverage_start_day
            start_day_adv = advisory_coverage_start_day(conn, conn.execute("SELECT amended_day,published_day,ranges_json FROM advisories WHERE advisory_id=?", (advisory_id,)).fetchone(), advisory_id)
            opened_day = max(day, start_day_adv)
            fb = fix_by_for(opened_day, advisory["severity"])
            via = _build_via(conn, dep_id, advisory["ecosystem"], advisory["package"], version)
            conn.execute(
                """
                INSERT INTO exposures(deployment_id, advisory_id, ecosystem, package, opened_day, fix_by, closed_day, via_json)
                VALUES(?,?,?,?,?,?,NULL,?)
                """,
                (dep_id, advisory_id, advisory["ecosystem"], advisory["package"], opened_day, fb, jdump(via)),
            )
        elif (not matches) and open_row is not None:
            conn.execute("UPDATE exposures SET closed_day=? WHERE id=?", (day, open_row["id"]))

    # Also close any open exposures on deployments that no longer have this package.
    open_rows = conn.execute(
        "SELECT id, deployment_id FROM exposures WHERE advisory_id=? AND closed_day IS NULL",
        (advisory_id,),
    ).fetchall()
    for ex in open_rows:
        if ex["deployment_id"] in seen_deps:
            continue
        has_pkg = conn.execute(
            "SELECT 1 FROM deployment_packages WHERE deployment_id=? AND ecosystem=? AND package=?",
            (ex["deployment_id"], advisory["ecosystem"], advisory["package"]),
        ).fetchone()
        if has_pkg is None:
            conn.execute("UPDATE exposures SET closed_day=? WHERE id=?", (day, ex["id"]))

    amend_payload = {"advisory_id": advisory_id, **body}
    if "severity" in body:
        amend_payload["prev_severity"] = prev_severity
    record_event(conn, day, "advisory_amend", f"/advisories/{advisory_id}/amendments", amend_payload)
    set_max_day(conn, day)
    return 200, {"advisory": advisory_obj(row2)}


def withdraw_advisory(conn, advisory_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"day"})
    require_fields(body, {"day"})
    day = parse_day(body["day"], "day")
    if day < get_max_day(conn):
        raise err(409, "stale_time", "day is stale")
    row = _ensure_advisory_row(conn, advisory_id)
    if row["withdrawn_day"] is not None:
        raise err(409, "withdrawn", "advisory withdrawn")
    conn.execute("UPDATE advisories SET withdrawn_day=? WHERE advisory_id=?", (day, advisory_id))
    conn.execute("UPDATE exposures SET closed_day=? WHERE advisory_id=? AND closed_day IS NULL", (day, advisory_id))
    row2 = _ensure_advisory_row(conn, advisory_id)
    record_event(conn, day, "advisory_withdraw", f"/advisories/{advisory_id}/withdrawal", {"advisory_id": advisory_id, "day": day})
    set_max_day(conn, day)
    return 200, {"advisory": advisory_obj(row2)}


def mark_exploited(conn, advisory_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"day", "since"})
    require_fields(body, {"day"})
    day = parse_day(body["day"], "day")
    if day < get_max_day(conn):
        raise err(409, "stale_time", "day is stale")
    row = _ensure_advisory_row(conn, advisory_id)
    if row["withdrawn_day"] is not None:
        raise err(409, "withdrawn", "advisory withdrawn")
    if row["exploited_day"] is not None:
        raise err(409, "already_exploited", "advisory already exploited")
    exploited_day = day
    if "since" in body:
        since = body["since"]
        if not is_int(since) or since < 0 or since > day:
            raise err(422, "validation_failed", "since must be integer from 0 to day")
        if since < int(row["published_day"]):
            raise err(409, "before_publication", "since is before publication")
        exploited_day = since
    conn.execute("UPDATE advisories SET exploited_day=? WHERE advisory_id=?", (exploited_day, advisory_id))
    row2 = _ensure_advisory_row(conn, advisory_id)
    payload = {"advisory_id": advisory_id, "day": day}
    if "since" in body:
        payload["since"] = body["since"]
    record_event(conn, day, "exploited", f"/advisories/{advisory_id}/exploited", payload)
    set_max_day(conn, day)
    return 200, {"advisory": advisory_obj(row2)}


def acceptance_covering(conn, deployment_id: str, advisory_id: str, day: int, known: int | None = None) -> int | None:
    sql = "SELECT MAX(until_day) AS m FROM acceptances WHERE deployment_id=? AND advisory_id=? AND from_day <= ? AND until_day >= ?"
    params: list[Any] = [deployment_id, advisory_id, day, day]
    if known is not None:
        cutoff = get_known_cutoff_seq(conn, known)
        if cutoff is None:
            sql += " AND acceptance_seq > 0"
        else:
            sql += " AND acceptance_seq < ?"
            params.append(cutoff)
    row = conn.execute(sql, tuple(params)).fetchone()
    if row is None or row["m"] is None:
        return None
    return int(row["m"])


def create_acceptance(conn, caller: dict[str, Any], body: dict[str, Any], has_open_exposure_fn) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"deployment_id", "advisory_id", "until", "day"})
    require_fields(body, {"deployment_id", "advisory_id", "until", "day"})
    deployment_id = parse_id(body["deployment_id"], "deployment_id")
    advisory_id = parse_id(body["advisory_id"], "advisory_id")
    day = parse_day(body["day"], "day")
    until = body["until"]
    if not is_int(until) or until < day:
        raise err(422, "validation_failed", "until must be integer >= day")
    if day < get_max_day(conn):
        raise err(409, "stale_time", "day is stale")

    dep = conn.execute("SELECT deployment_id, team_id FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
    if dep is None:
        raise err(404, "not_found", "deployment not found")
    if caller["role"] == "team" and dep["team_id"] != caller["team_id"]:
        raise err(404, "not_found", "deployment not found")

    adv = conn.execute("SELECT advisory_id FROM advisories WHERE advisory_id=?", (advisory_id,)).fetchone()
    if adv is None:
        raise err(409, "not_exposed", "deployment has no open exposure to advisory")

    if not has_open_exposure_fn(conn, deployment_id, advisory_id):
        raise err(409, "not_exposed", "deployment has no open exposure to advisory")

    seq = record_event(conn, day, "acceptance", "/acceptances", {"deployment_id": deployment_id, "advisory_id": advisory_id, "until": until, "day": day})
    conn.execute(
        "INSERT INTO acceptances(deployment_id, advisory_id, from_day, until_day, day_set, acceptance_seq) VALUES(?,?,?,?,?,?)",
        (deployment_id, advisory_id, day, until, day, seq),
    )
    set_max_day(conn, day)
    return 201, {"acceptance": {"deployment_id": deployment_id, "advisory_id": advisory_id, "from": day, "until": until}}
