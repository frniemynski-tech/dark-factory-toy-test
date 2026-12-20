from typing import Any

from .db import jdump, jload
from .validation import version_in_range
from .versioning import compare_versions


def fix_by_for(opened_day: int, severity: int) -> int:
    if severity >= 90:
        delta = 7
    elif severity >= 70:
        delta = 30
    elif severity >= 40:
        delta = 90
    else:
        delta = 180
    return opened_day + delta


def advisory_coverage_start_day(conn, advisory_row: Any, advisory_id: str) -> int:
    published = int(advisory_row["published_day"])
    path = f"/advisories/{advisory_id}/amendments"
    rows = conn.execute(
        "SELECT day, payload_json FROM request_events WHERE kind='advisory_amend' AND path=? ORDER BY seq DESC",
        (path,),
    ).fetchall()
    for r in rows:
        payload = jload(r["payload_json"] or "{}")
        if "ranges" in payload:
            return max(published, int(r["day"]))
    amended = advisory_row["amended_day"]
    return max(published, int(amended)) if amended is not None else published


def advisory_matches_version(advisory: dict[str, Any], version: str) -> bool:
    eco = advisory["ecosystem"]
    for rng in advisory["ranges"]:
        if version_in_range(eco, version, rng):
            return True
    return False


def exposure_is_open_for(version: str | None, advisory: dict[str, Any]) -> bool:
    if version is None:
        return False
    return advisory_matches_version(advisory, version)


def load_advisory_row(row: Any) -> dict[str, Any]:
    return {
        "advisory_id": row["advisory_id"],
        "ecosystem": row["ecosystem"],
        "package": row["package"],
        "ranges": jload(row["ranges_json"]),
        "severity": int(row["severity"]),
        "likelihood": int(row["likelihood"]),
        "published_day": int(row["published_day"]),
        "exploited_day": int(row["exploited_day"]) if row["exploited_day"] is not None else None,
    }


def _find_exact_release(conn, ecosystem: str, package: str, version: str) -> Any | None:
    rows = conn.execute("SELECT ecosystem, package, version, requires_json FROM releases WHERE ecosystem=? AND package=?", (ecosystem, package)).fetchall()
    for row in rows:
        if compare_versions(ecosystem, row["version"], version) == 0:
            return row
    return None


def _build_via(conn, deployment_id: str, vulnerable_ecosystem: str, vulnerable_package: str, vulnerable_version: str) -> list[str]:
    dep_rows = conn.execute(
        "SELECT ecosystem, package, version FROM deployment_packages WHERE deployment_id=? ORDER BY ecosystem ASC, package ASC",
        (deployment_id,),
    ).fetchall()
    running = {(r["ecosystem"], r["package"]): r["version"] for r in dep_rows}
    if not running:
        return []
    edges: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for (eco, pkg), ver in running.items():
        rel = _find_exact_release(conn, eco, pkg, ver)
        deps: list[tuple[str, str]] = []
        if rel is not None:
            for req in jload(rel["requires_json"] or "[]"):
                req_eco = req.get("ecosystem", "plain")
                dep_key = (req_eco, req["package"])
                if dep_key in running:
                    deps.append(dep_key)
        edges[(eco, pkg)] = deps
    required = {dep for deps in edges.values() for dep in deps}
    target = (vulnerable_ecosystem, vulnerable_package)
    via: set[str] = set()
    for top in sorted(set(running) - required):
        seen: set[tuple[str, str]] = set()
        stack = [top]
        reached = False
        while stack:
            key = stack.pop()
            if key in seen:
                continue
            seen.add(key)
            if key == target:
                reached = True
            stack.extend(edges[key])
        if reached:
            via.add(top[1])
    return sorted(via)


def recompute_exposures_for_deployment(conn, deployment_id: str, day: int) -> None:
    pkg_rows = conn.execute(
        "SELECT ecosystem, package, version FROM deployment_packages WHERE deployment_id=?",
        (deployment_id,),
    ).fetchall()
    current = {(r["ecosystem"], r["package"]): r["version"] for r in pkg_rows}

    open_rows = conn.execute(
        "SELECT id, advisory_id, ecosystem, package, opened_day FROM exposures WHERE deployment_id=? AND closed_day IS NULL",
        (deployment_id,),
    ).fetchall()
    open_by_adv = {r["advisory_id"]: r for r in open_rows}

    for adv_id, ex in open_by_adv.items():
        pkg_key = (ex["ecosystem"], ex["package"])
        version = current.get(pkg_key)
        adv_row = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day, amended_day FROM advisories WHERE advisory_id=?",
            (adv_id,),
        ).fetchone()
        if adv_row is None:
            conn.execute("UPDATE exposures SET closed_day=? WHERE id=?", (day, ex["id"]))
            continue
        advisory = load_advisory_row(adv_row)
        start_day = advisory_coverage_start_day(conn, adv_row, adv_id)
        # Per SPEC_STAGE_4 replay semantics, do not move an existing exposure's opened_day
        # forward when advisories are amended or late scans arrive. The opened_day must
        # record the first moment the exposure held. Leave stored opened_day unchanged.
        if not exposure_is_open_for(version, advisory):
            conn.execute("UPDATE exposures SET closed_day=? WHERE id=?", (day, ex["id"]))

    open_rows2 = conn.execute(
        "SELECT advisory_id FROM exposures WHERE deployment_id=? AND closed_day IS NULL",
        (deployment_id,),
    ).fetchall()
    still_open = {r["advisory_id"] for r in open_rows2}

    for (eco, pkg), version in current.items():
        adv_rows = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day, amended_day FROM advisories WHERE ecosystem=? AND package=?",
            (eco, pkg),
        ).fetchall()
        for arow in adv_rows:
            advisory = load_advisory_row(arow)
            if advisory["advisory_id"] in still_open:
                continue
            if exposure_is_open_for(version, advisory):
                start_day_adv = advisory_coverage_start_day(conn, arow, advisory["advisory_id"])
                opened_day = max(day, start_day_adv)
                fb = fix_by_for(opened_day, advisory["severity"])
                via = _build_via(conn, deployment_id, eco, pkg, version)
                conn.execute(
                    """
                    INSERT INTO exposures(deployment_id, advisory_id, ecosystem, package, opened_day, fix_by, closed_day, via_json)
                    VALUES(?,?,?,?,?,?,NULL,?)
                    """,
                    (deployment_id, advisory["advisory_id"], eco, pkg, opened_day, fb, jdump(via)),
                )
                still_open.add(advisory["advisory_id"])


def open_exposures_for_new_advisory(conn, advisory: dict[str, Any], day: int) -> None:
    eco = advisory["ecosystem"]
    pkg = advisory["package"]
    dep_rows = conn.execute(
        "SELECT deployment_id, ecosystem, package, version FROM deployment_packages WHERE ecosystem=? AND package=?",
        (eco, pkg),
    ).fetchall()
    for dep in dep_rows:
        if not exposure_is_open_for(dep["version"], advisory):
            continue
        existing = conn.execute(
            "SELECT id FROM exposures WHERE deployment_id=? AND advisory_id=? AND closed_day IS NULL",
            (dep["deployment_id"], advisory["advisory_id"]),
        ).fetchone()
        if existing:
            continue
        fb = fix_by_for(day, advisory["severity"])
        via = _build_via(conn, dep["deployment_id"], eco, pkg, dep["version"])
        conn.execute(
            """
            INSERT INTO exposures(deployment_id, advisory_id, ecosystem, package, opened_day, fix_by, closed_day, via_json)
            VALUES(?,?,?,?,?,?,NULL,?)
            """,
            (dep["deployment_id"], advisory["advisory_id"], eco, pkg, day, fb, jdump(via)),
        )


def compute_weight(criticality: int, severity: int, exploited_day: int | None, d: int, fix_by: int) -> int:
    w = criticality * severity
    if exploited_day is not None and exploited_day <= d:
        w *= 10
    if d > fix_by:
        w *= 5
    return w
