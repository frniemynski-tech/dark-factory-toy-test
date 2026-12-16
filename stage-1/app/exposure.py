from typing import Any

from .db import jload
from .validation import version_in_range, version_tuple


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


def advisory_matches_version(advisory: dict[str, Any], version: str) -> bool:
    for rng in advisory["ranges"]:
        if version_in_range(version, rng):
            return True
    return False


def exposure_is_open_for(version: str | None, advisory: dict[str, Any]) -> bool:
    if version is None:
        return False
    return advisory_matches_version(advisory, version)


def load_advisory_row(row: Any) -> dict[str, Any]:
    return {
        "advisory_id": row["advisory_id"],
        "package": row["package"],
        "ranges": jload(row["ranges_json"]),
        "severity": int(row["severity"]),
        "likelihood": int(row["likelihood"]),
        "published_day": int(row["published_day"]),
        "exploited_day": int(row["exploited_day"]) if row["exploited_day"] is not None else None,
    }


def load_deployment(conn, deployment_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT deployment_id, team_id, criticality, windows_json, last_scan_day FROM deployments WHERE deployment_id=?",
        (deployment_id,),
    ).fetchone()
    if row is None:
        return None
    pkgs = conn.execute(
        "SELECT package, version FROM deployment_packages WHERE deployment_id=? ORDER BY package ASC",
        (deployment_id,),
    ).fetchall()
    return {
        "deployment_id": row["deployment_id"],
        "team_id": row["team_id"],
        "criticality": int(row["criticality"]),
        "windows": jload(row["windows_json"]),
        "last_scan_day": int(row["last_scan_day"]) if row["last_scan_day"] is not None else None,
        "packages": [{"package": p["package"], "version": p["version"]} for p in pkgs],
    }


def recompute_exposures_for_deployment(conn, deployment_id: str, day: int) -> None:
    # current packages
    pkg_rows = conn.execute(
        "SELECT package, version FROM deployment_packages WHERE deployment_id=?",
        (deployment_id,),
    ).fetchall()
    current = {r["package"]: r["version"] for r in pkg_rows}
    # open exposures for deployment
    open_rows = conn.execute(
        "SELECT id, advisory_id, package FROM exposures WHERE deployment_id=? AND closed_day IS NULL",
        (deployment_id,),
    ).fetchall()
    open_by_adv = {r["advisory_id"]: r for r in open_rows}

    # close exposures that no longer hold
    for adv_id, ex in open_by_adv.items():
        pkg = ex["package"]
        version = current.get(pkg)
        adv_row = conn.execute(
            "SELECT advisory_id, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
            (adv_id,),
        ).fetchone()
        if adv_row is None:
            conn.execute("UPDATE exposures SET closed_day=? WHERE id=?", (day, ex["id"]))
            continue
        advisory = load_advisory_row(adv_row)
        if not exposure_is_open_for(version, advisory):
            conn.execute("UPDATE exposures SET closed_day=? WHERE id=?", (day, ex["id"]))

    # refresh open set after closures
    open_rows2 = conn.execute(
        "SELECT advisory_id FROM exposures WHERE deployment_id=? AND closed_day IS NULL",
        (deployment_id,),
    ).fetchall()
    still_open = {r["advisory_id"] for r in open_rows2}

    # open new exposures for advisories matching current packages
    for pkg, version in current.items():
        adv_rows = conn.execute(
            "SELECT advisory_id, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE package=?",
            (pkg,),
        ).fetchall()
        for arow in adv_rows:
            advisory = load_advisory_row(arow)
            if advisory["advisory_id"] in still_open:
                continue
            if exposure_is_open_for(version, advisory):
                fb = fix_by_for(day, advisory["severity"])
                conn.execute(
                    """
                    INSERT INTO exposures(deployment_id, advisory_id, package, opened_day, fix_by, closed_day)
                    VALUES(?,?,?,?,?,NULL)
                    """,
                    (deployment_id, advisory["advisory_id"], pkg, day, fb),
                )
                still_open.add(advisory["advisory_id"])


def open_exposures_for_new_advisory(conn, advisory: dict[str, Any], day: int) -> None:
    pkg = advisory["package"]
    dep_rows = conn.execute(
        "SELECT deployment_id, package, version FROM deployment_packages WHERE package=?",
        (pkg,),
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
        conn.execute(
            """
            INSERT INTO exposures(deployment_id, advisory_id, package, opened_day, fix_by, closed_day)
            VALUES(?,?,?,?,?,NULL)
            """,
            (dep["deployment_id"], advisory["advisory_id"], pkg, day, fb),
        )


def exposure_response(conn, row: Any, max_day: int) -> dict[str, Any]:
    dep_id = row["deployment_id"]
    adv_id = row["advisory_id"]
    pkg = row["package"]
    pkg_row = conn.execute(
        "SELECT version FROM deployment_packages WHERE deployment_id=? AND package=?",
        (dep_id, pkg),
    ).fetchone()
    version = pkg_row["version"] if pkg_row else None
    adv_row = conn.execute(
        "SELECT advisory_id, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
        (adv_id,),
    ).fetchone()
    exploited = False
    if adv_row is not None and adv_row["exploited_day"] is not None:
        exploited = True
    fix_by = int(row["fix_by"])
    overdue = max_day > fix_by
    return {
        "deployment_id": dep_id,
        "advisory_id": adv_id,
        "package": pkg,
        "version": version if version is not None else "",
        "opened_day": int(row["opened_day"]),
        "fix_by": fix_by,
        "exploited": exploited,
        "overdue": overdue,
    }


def compute_weight(criticality: int, severity: int, exploited_day: int | None, d: int, fix_by: int) -> int:
    w = criticality * severity
    if exploited_day is not None and exploited_day <= d:
        w *= 10
    if d > fix_by:
        w *= 5
    return w
