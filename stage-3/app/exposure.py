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


def _build_via(conn, deployment_id: str, vulnerable_ecosystem: str, vulnerable_package: str, vulnerable_version: str) -> list[dict[str, Any]]:
    # direct vulnerable package first
    via: list[dict[str, Any]] = [{"ecosystem": vulnerable_ecosystem, "package": vulnerable_package, "version": vulnerable_version}]
    # include deterministic dependency cause path when dependency-sourced:
    # find packages installed on deployment that directly require this vulnerable package/version (same version)
    dep_rows = conn.execute(
        "SELECT ecosystem, package, version FROM deployment_packages WHERE deployment_id=? ORDER BY ecosystem ASC, package ASC",
        (deployment_id,),
    ).fetchall()
    for p in dep_rows:
        if p["ecosystem"] == vulnerable_ecosystem and p["package"] == vulnerable_package and p["version"] == vulnerable_version:
            continue
        rel = conn.execute(
            "SELECT requires_json FROM releases WHERE ecosystem=? AND package=? AND version=?",
            (p["ecosystem"], p["package"], p["version"]),
        ).fetchone()
        if rel is None:
            continue
        reqs = jload(rel["requires_json"] or "[]")
        for req in reqs:
            if req.get("ecosystem", "plain") == vulnerable_ecosystem and req.get("package") == vulnerable_package:
                # same-version match?
                if req.get("version") == vulnerable_version:
                    # path: requiring package then vulnerable package
                    candidate = [
                        {"ecosystem": p["ecosystem"], "package": p["package"], "version": p["version"]},
                        {"ecosystem": vulnerable_ecosystem, "package": vulnerable_package, "version": vulnerable_version},
                    ]
                    # prefer shortest/deterministic; keep first found
                    return candidate
    return via


def recompute_exposures_for_deployment(conn, deployment_id: str, day: int) -> None:
    pkg_rows = conn.execute(
        "SELECT ecosystem, package, version FROM deployment_packages WHERE deployment_id=?",
        (deployment_id,),
    ).fetchall()
    current = {(r["ecosystem"], r["package"]): r["version"] for r in pkg_rows}

    open_rows = conn.execute(
        "SELECT id, advisory_id, ecosystem, package FROM exposures WHERE deployment_id=? AND closed_day IS NULL",
        (deployment_id,),
    ).fetchall()
    open_by_adv = {r["advisory_id"]: r for r in open_rows}

    for adv_id, ex in open_by_adv.items():
        pkg_key = (ex["ecosystem"], ex["package"])
        version = current.get(pkg_key)
        adv_row = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
            (adv_id,),
        ).fetchone()
        if adv_row is None:
            conn.execute("UPDATE exposures SET closed_day=? WHERE id=?", (day, ex["id"]))
            continue
        advisory = load_advisory_row(adv_row)
        if not exposure_is_open_for(version, advisory):
            conn.execute("UPDATE exposures SET closed_day=? WHERE id=?", (day, ex["id"]))

    open_rows2 = conn.execute(
        "SELECT advisory_id FROM exposures WHERE deployment_id=? AND closed_day IS NULL",
        (deployment_id,),
    ).fetchall()
    still_open = {r["advisory_id"] for r in open_rows2}

    for (eco, pkg), version in current.items():
        adv_rows = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE ecosystem=? AND package=?",
            (eco, pkg),
        ).fetchall()
        for arow in adv_rows:
            advisory = load_advisory_row(arow)
            if advisory["advisory_id"] in still_open:
                continue
            if exposure_is_open_for(version, advisory):
                fb = fix_by_for(day, advisory["severity"])
                via = _build_via(conn, deployment_id, eco, pkg, version)
                conn.execute(
                    """
                    INSERT INTO exposures(deployment_id, advisory_id, ecosystem, package, opened_day, fix_by, closed_day, via_json)
                    VALUES(?,?,?,?,?,?,NULL,?)
                    """,
                    (deployment_id, advisory["advisory_id"], eco, pkg, day, fb, jdump(via)),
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
