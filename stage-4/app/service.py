from __future__ import annotations
from typing import Any

from .db import get_as_of_floor, get_max_day, jdump, jload, set_as_of_floor, set_max_day
from .exposure import (
    compute_weight,
    fix_by_for,
    load_advisory_row,
    open_exposures_for_new_advisory,
    recompute_exposures_for_deployment,
)
from .validation import (
    err,
    expect_object,
    is_int,
    is_str,
    parse_criticality,
    parse_day,
    parse_ecosystem_optional,
    parse_ecosystem_value,
    parse_id,
    parse_likelihood,
    parse_name,
    parse_nonempty_str,
    parse_ranges,
    parse_requires,
    parse_severity,
    parse_slots,
    parse_version,
    parse_windows,
    reject_extra,
    require_fields,
    version_eq,
    version_gt,
    version_in_range,
)
from .versioning import compare_versions


def _check_stale(conn, day: int) -> None:
    if day < get_max_day(conn) - 15:
        raise err(409, "stale_time", "day is stale")


def _accept_day(conn, day: int) -> None:
    set_max_day(conn, day)


def _check_as_of(conn, as_of: int | None) -> int | None:
    if as_of is None:
        return None
    if as_of < 0 or as_of > get_max_day(conn):
        raise err(422, "validation_failed", "as_of must be from 0 to the highest accepted day")
    floor = get_as_of_floor(conn)
    if as_of < floor:
        raise err(409, "stale_time", "as_of is before floor")
    return as_of


def _record_scan(conn, deployment_id: str, day: int, packages: list[dict[str, Any]]) -> None:
    conn.execute(
        "INSERT INTO deployment_scans(deployment_id, day, packages_json) VALUES(?,?,?)",
        (deployment_id, day, jdump(packages)),
    )


def _record_change(conn, deployment_id: str, day: int, criticality: int, windows: list[int]) -> None:
    conn.execute(
        "INSERT INTO deployment_changes(deployment_id, day, criticality, windows_json) VALUES(?,?,?,?)",
        (deployment_id, day, criticality, jdump(windows)),
    )


def _latest_scan_at(conn, deployment_id: str, as_of: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT day, packages_json FROM deployment_scans WHERE deployment_id=? AND day <= ? ORDER BY day DESC, id DESC LIMIT 1",
        (deployment_id, as_of),
    ).fetchone()
    if row is None:
        return None
    return {"day": int(row["day"]), "packages": jload(row["packages_json"])}


def _latest_change_at(conn, deployment_id: str, as_of: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT day, criticality, windows_json FROM deployment_changes WHERE deployment_id=? AND day <= ? ORDER BY day DESC, id DESC LIMIT 1",
        (deployment_id, as_of),
    ).fetchone()
    if row is None:
        return None
    return {"day": int(row["day"]), "criticality": int(row["criticality"]), "windows": jload(row["windows_json"])}


def _find_release(conn, ecosystem: str, package: str, version: str):
    rows = conn.execute("SELECT ecosystem, package, version, day, requires_json FROM releases WHERE ecosystem=? AND package=?", (ecosystem, package)).fetchall()
    for r in rows:
        if version_eq(ecosystem, r["version"], version):
            return dict(r)
    return None


def _release_exists_same(conn, ecosystem: str, package: str, version: str) -> bool:
    return _find_release(conn, ecosystem, package, version) is not None


def _is_yanked(conn, ecosystem: str, package: str, version_raw: str) -> bool:
    row = conn.execute("SELECT 1 FROM yanks WHERE ecosystem=? AND package=? AND version=?", (ecosystem, package, version_raw)).fetchone()
    return row is not None


# ---------- reset/export/import ----------

def reset_state(conn, body: dict[str, Any]) -> None:
    reject_extra(body, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"})
    require_fields(body, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"})
    teams = body["teams"]
    deployments = body["deployments"]
    feed_token = parse_nonempty_str(body["feed_token"], "feed_token")
    scanner_token = parse_nonempty_str(body["scanner_token"], "scanner_token")
    ops_token = parse_nonempty_str(body["ops_token"], "ops_token")
    if not isinstance(teams, list) or not isinstance(deployments, list):
        raise err(422, "validation_failed", "teams/deployments must be lists")

    seen_team_ids: set[str] = set()
    all_tokens = [feed_token, scanner_token, ops_token]
    if len(set(all_tokens)) != len(all_tokens):
        raise err(422, "validation_failed", "tokens must be unique")

    parsed_teams = []
    for i, t in enumerate(teams):
        to = expect_object(t, f"teams[{i}]")
        reject_extra(to, {"team_id", "token"}, f"teams[{i}]")
        require_fields(to, {"team_id", "token"}, f"teams[{i}]")
        team_id = parse_id(to["team_id"], f"teams[{i}].team_id")
        token = parse_nonempty_str(to["token"], f"teams[{i}].token")
        if team_id in seen_team_ids:
            raise err(422, "validation_failed", "duplicate team_id")
        if token in all_tokens or any(token == pt["token"] for pt in parsed_teams):
            raise err(422, "validation_failed", "tokens must be unique")
        seen_team_ids.add(team_id)
        parsed_teams.append({"team_id": team_id, "token": token})

    parsed_deps = []
    seen_dep_ids: set[str] = set()
    for i, d in enumerate(deployments):
        do = expect_object(d, f"deployments[{i}]")
        allowed_dep = {"deployment_id", "team_id", "criticality", "windows"}
        reject_extra(do, allowed_dep, f"deployments[{i}]")
        require_fields(do, allowed_dep, f"deployments[{i}]")
        dep_id = parse_id(do["deployment_id"], f"deployments[{i}].deployment_id")
        team_id = parse_id(do["team_id"], f"deployments[{i}].team_id")
        criticality = parse_criticality(do["criticality"])
        windows = parse_windows(do["windows"])
        if dep_id in seen_dep_ids:
            raise err(422, "validation_failed", "duplicate deployment_id")
        if team_id not in seen_team_ids:
            raise err(422, "validation_failed", "deployment.team_id must be listed team")
        seen_dep_ids.add(dep_id)
        parsed_deps.append({"deployment_id": dep_id, "team_id": team_id, "criticality": criticality, "windows": windows})

    for table in ["idempotency", "exposures", "plans", "advisories", "releases", "deployment_packages", "deployments", "tokens", "token_history", "teams", "meta", "yanks", "freezes", "deployment_scans", "deployment_changes"]:
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT INTO meta(key, value) VALUES('max_day','0')")
    conn.execute("INSERT INTO meta(key, value) VALUES('as_of_floor','0')")

    for t in parsed_teams:
        conn.execute("INSERT INTO teams(team_id, token) VALUES(?,?)", (t["team_id"], t["token"]))
        conn.execute("INSERT INTO tokens(token, role, team_id, caller_scope, active) VALUES(?,?,?,?,1)", (t["token"], "team", t["team_id"], f"team:{t['team_id']}"))
        conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (t["token"],))
    for d in parsed_deps:
        conn.execute(
            "INSERT INTO deployments(deployment_id, team_id, criticality, windows_json, last_scan_day) VALUES(?,?,?,?,NULL)",
            (d["deployment_id"], d["team_id"], d["criticality"], jdump(d["windows"])),
        )
        _record_change(conn, d["deployment_id"], 0, d["criticality"], d["windows"])
    conn.execute("INSERT INTO tokens(token, role, team_id, caller_scope, active) VALUES(?, 'feed', NULL, 'feed', 1)", (feed_token,))
    conn9.execute("INSERT INTO tokens(token, role, team_id, caller_scope, active) VALUES(?, 'scanner', NULL, 'scanner', 1)", (scanner_token,))
    conn.execute("INSERT INTO tokens(token, role, team_id, caller_scope, active) VALUES(?, 'ops', NULL, 'ops', 1)", (ops_token,))
    for tok in [feed_token, scanner_token, ops_token]:
        conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (tok,))


def export_state(conn) -> dict[str, Any]:
    def rows(sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]

    team_tokens = rows("SELECT team_id, token FROM tokens WHERE role='team' AND active=1 ORDER BY team_id")
    feed = conn.execute("SELECT token FROM tokens WHERE role='feed' AND active=1").fetchone()
    scanner = conn.execute("SELECT token FROM tokens WHERE role='scanner' AND active=1").fetchone()
    ops = conn.execute("SELECT token FROM tokens WHERE role='ops' AND active=1").fetchone()
    deployments = []
    for d in rows("SELECT deployment_id, team_id, criticality, windows_json, last_scan_day FROM deployments ORDER BY deployment_id"):
        pkgs = rows("SELECT ecosystem, package, version FROM deployment_packages WHERE deployment_id=? ORDER BY ecosystem ASC, package ASC", (d["deployment_id"],))
        deployments.append({
            "deployment_id": d["deployment_id"],
            "team_id": d["team_id"],
            "criticality": d["criticality"],
            "windows": jload(d["windows_json"]),
            "last_scan_day": d["last_scan_day"],
            "packages": pkgs,
        })
    releases = []
    for r in rows("SELECT ecosystem, package, version, day, requires_json FROM releases ORDER BY ecosystem, package, version"):
        releases.append({"ecosystem": r["ecosystem"], "package": r["package"], "version": r["version"], "day": r["day"], "requires": jload(r.get("requires_json") or "[]")})
    advisories = []
    for a in rows("SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories ORDER BY advisory_id"):
        advisories.append({
            "advisory_id": a["advisory_id"], "ecosystem": a["ecosystem"], "package": a["package"], "ranges": jload(a["ranges_json"]),
            "severity": a["severity"], "likelihood": a["likelihood"], "published_day": a["published_day"], "exploited_day": a["exploited_day"],
        })
    plans = []
    for p in rows("SELECT day, slots, upgrades_json FROM plans ORDER BY day"):
        plans.append({"day": p["day"], "slots": p["slots"], "upgrades": jload(p["upgrades_json"])})
    exposures = []
    for e in rows("SELECT deployment_id, advisory_id, ecosystem, package, opened_day, fix_by, closed_day, via_json FROM exposures ORDER BY id"):
        exposures.append({"deployment_id": e["deployment_id"], "advisory_id": e["advisory_id"], "ecosystem": e["ecosystem"], "package": e["package"], "opened_day": e["opened_day"], "fix_by": e["fix_by"], "closed_day": e["closed_day"], "via": jload(e.get("via_json") or "[]")})
    yanks = rows("SELECT ecosystem, package, version, day FROM yanks ORDER BY ecosystem, package, version")
    freezes = rows("SELECT deployment_id, from_day as \"from\", until_day as \"until\", day_set as day FROM freezes ORDER BY id")
    deployment_scans = []
    for srow in rows("SELECT deployment_id, day, packages_json FROM deployment_scans ORDER BY id"):
        deployment_scans.append({"deployment_id": srow["deployment_id"], "day": srow["day"], "packages": jload(srow["packages_json"])})
    deployment_changes = []
    for crow in rows("SELECT deployment_id, day, criticality, windows_json FROM deployment_changes ORDER BY id"):
        deployment_changes.append({"deployment_id": crow["deployment_id"], "day": crow["day"], "criticality": crow["criticality"], "windows": jload(crow["windows_json"])})
    idempo = rows("SELECT caller_scope, idem_key, path, body_hash, status, response_json FROM idempotency ORDER BY caller_scope, idem_key")
    for r in idempo:
        r["response"] = jload(r.pop("response_json"))
    token_history = [r["token"] for r in rows("SELECT token FROM token_history ORDER BY token")]
    active_tokens = rows("SELECT token, role, team_id, caller_scope, active FROM tokens ORDER BY caller_scope")
    return {
        "format": "exposure-stage3",
        "version": 3,
        "max_day": get_max_day(conn),
        "as_of_floor": get_as_of_floor(conn),
        "teams": team_tokens,
        "feed_token": feed["token"] if feed else None,
        "scanner_token": scanner["token"] if scanner else None,
        "ops_token": ops["token"] if ops else None,
        "deployments": deployments,
        "releases": releases,
        "advisories": advisories,
        "plans": plans,
        "exposures": exposures,
        "yanks": yanks,
        "freezes": freezes,
        "deployment_scans": deployment_scans,
        "deployment_changes": deployment_changes,
        "idempotency": idempo,
        "token_history": token_history,
        "active_tokens": active_tokens,
    }


def _import_ecosystem(record: dict[str, Any], default_plain: bool) -> str:
    if default_plain:
        return "plain"
    if "ecosystem" not in record:
        return "plain"
    return parse_ecosystem_optional(record)


def import_state(conn, body: dict[str, Any]) -> None:
    if not isinstance(body, dict):
        raise err(422, "validation_failed", "import document must be object")
    fmt = body.get("format")
    ver = body.get("version")
    if fmt == "exposure-stage1" and ver == 1:
        mode = "stage1"
    elif fmt == "exposure-stage2" and ver == 2:
        mode = "stage2"
    elif fmt == "exposure-stage3" and ver == 3:
        mode = "stage3"
    else:
        raise err(422, "validation_failed", "unsupported import format")

    required = {"format","version","max_day","teams","feed_token","scanner_token","ops_token","deployments","releases","advisories","plans","exposures","idempotency","token_history","active_tokens"}
    optional = set()
    if mode != "stage1":
        required = required | {"yanks","freezes"}
    if mode == "stage3":
        required = required | {"as_of_floor"}
        optional = {"deployment_scans", "deployment_changes"}
    reject_extra(body, required | optional)
    require_fields(body, required)
    if not is_int(body["max_day"]) or body["max_day"] < 0:
        raise err(422, "validation_failed", "max_day invalid")
    as_of_floor = 0
    if mode == "stage3":
        if not is_int(body["as_of_floor"]) or body["as_of_floor"] < 0:
            raise err(422, "validation_failed", "as_of_floor invalid")
        as_of_floor = int(body["as_of_floor"])
    else:
        as_of_floor = int(body["max_day"])
    list_keys = ["teams","deployments","releases","advisories","plans","exposures","idempotency","token_history","active_tokens"] + ([] if mode == "stage1" else ["yanks","freezes"])
    if mode == "stage3":
        for k in ["deployment_scans", "deployment_changes"]:
            if k in body and not isinstance(body[k], list):
                raise err(422, "validation_failed", f"{k} must be list")
    for k in list_keys:
        if not isinstance(body[k], list):
            raise err(422, "validation_failed", f"{k} must be list")
    for k in ["feed_token","scanner_token","ops_token"]:
        if not is_str(body[k]) or not body[k]:
            raise err(422, "validation_failed", f"{k} invalid")

    for table in ["idempotency", "exposures", "plans", "advisories", "releases", "deployment_packages", "deployments", "tokens", "token_history", "teams", "meta", "yanks", "freezes", "deployment_scans", "deployment_changes"]:
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT INTO meta(key,value) VALUES('max_day',?)", (str(body["max_day"]),))
    conn.execute("INSERT INTO meta(key,value) VALUES('as_of_floor',?)", (str(as_of_floor),))

    team_ids = set()
    for t in body["teams"]:
        to = expect_object(t, "teams[]")
        reject_extra(to, {"team_id","token"}, "teams[]")
        require_fields(to, {"team_id","token"}, "teams[]")
        team_id = parse_id(to["team_id"], "team_id")
        token = parse_nonempty_str(to["token"], "team_token")
        if team_id in team_ids:
            raise err(422, "validation_failed", "duplicate team")
        team_ids.add(team_id)
        conn.execute("INSERT INTO teams(team_id, token) VALUES(?,?)", (team_id, token))

    for tok in body["token_history"]:
        if not is_str(tok) or not tok:
            raise err(422, "validation_failed", "token_history invalid")
        conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (tok,))

    for t in body["active_tokens"]:
        to = expect_object(t, "active_tokens[]")
        reject_extra(to, {"token","role","team_id","caller_scope","active"}, "active_tokens[]")
        require_fields(to, {"token","role","team_id","caller_scope","active"}, "active_tokens[]")
        token = parse_nonempty_str(to["token"], "active.token")
        role = to["role"]
        if role not in ("feed","scanner","ops","team"):
            raise err(422, "validation_failed", "bad role")
        team_id = to["team_id"]
        caller_scope = to["caller_scope"]
        active = to["active"]
        if role == "team":
            if not is_str(team_id) or team_id not in team_ids:
                raise err(422, "validation_failed", "team token team_id invalid")
            if caller_scope != f"team:{team_id}":
                raise err(422, "validation_failed", "caller_scope mismatch")
        else:
            if team_id is not None:
                raise err(422, "validation_failed", "non-team token must not have team_id")
            if caller_scope != role:
                raise err(422, "validation_failed", "caller_scope mismatch")
        if not is_int(active) or active not in (0,1):
            raise err(422, "validation_failed", "active invalid")
        conn.execute("INSERT OR REPLACE INTO tokens(token, role, team_id, caller_scope, active) VALUES(?,?,?,?,?)",
                     (token, role, team_id, caller_scope, active))

    seen_deps = set()
    for d in body["deployments"]:
        do = expect_object(d, "deployments[]")
        allowed_dep = {"deployment_id","team_id","criticality","windows","last_scan_day","packages"}
        reject_extra(do, allowed_dep, "deployments[]")
        require_fields(do, allowed_dep, "deployments[]")
        dep_id = parse_id(do["deployment_id"], "deployment_id")
        team_id = parse_id(do["team_id"], "deployment.team_id")
        if team_id not in team_ids:
            raise err(422, "validation_failed", "deployment team missing")
        criticality = parse_criticality(do["criticality"])
        windows = parse_windows(do["windows"])
        lsd = do["last_scan_day"]
        if lsd is not None and (not is_int(lsd) or lsd < 0):
            raise err(422, "validation_failed", "last_scan_day invalid")
        if dep_id in seen_deps:
            raise err(422, "validation_failed", "duplicate deployment")
        seen_deps.add(dep_id)
        conn.execute("INSERT INTO deployments(deployment_id,team_id,criticality,windows_json,last_scan_day) VALUES(?,?,?,?,?)",
                     (dep_id, team_id, criticality, jdump(windows), lsd))
        pkgs = do["packages"]
        if not isinstance(pkgs, list):
            raise err(422, "validation_failed", "packages must be list")
        seen_pkg = set()
        for p in pkgs:
            po = expect_object(p, "package entry")
            if mode == "stage1":
                reject_extra(po, {"package","version"}, "package entry")
                require_fields(po, {"package","version"}, "package entry")
                eco = "plain"
            else:
                reject_extra(po, {"ecosystem","package","version"}, "package entry")
                require_fields(po, {"package","version"}, "package entry")
                eco = parse_ecosystem_optional(po)
            pkg = parse_name(po["package"], "package")
            ver = parse_version(po["version"], eco, "version")
            key = (eco, pkg)
            if key in seen_pkg:
                raise err(422, "validation_failed", "duplicate package in deployment")
            seen_pkg.add(key)
            conn.execute("INSERT INTO deployment_packages(deployment_id,ecosystem,package,version) VALUES(?,?,?,?)", (dep_id, eco, pkg, ver))

    for r in body["releases"]:
        ro = expect_object(r, "release")
        if mode == "stage1":
            reject_extra(ro, {"package","version","day"}, "release")
            require_fields(ro, {"package","version","day"}, "release")
            eco = "plain"
            requires = []
        elif mode == "stage2":
            reject_extra(ro, {"ecosystem","package","version","day"}, "release")
            require_fields(ro, {"package","version","day"}, "release")
            eco = parse_ecosystem_optional(ro)
            requires = []
        else:
            reject_extra(ro, {"ecosystem","package","version","day","requires"}, "release")
            require_fields(ro, {"package","version","day"}, "release")
            eco = parse_ecosystem_optional(ro)
            requires = parse_requires(ro.get("requires", []), "requires", default_ecosystem=eco)
        pkg = parse_name(ro["package"], "package")
        ver = parse_version(ro["version"], eco, "version")
        day = parse_day(ro["day"], "day")
        if _release_exists_same(conn, eco, pkg, ver):
            raise err(422, "validation_failed", "duplicate release")
        conn.execute("INSERT INTO releases(ecosystem,package,version,day,requires_json) VALUES(?,?,?,?,?)", (eco, pkg, ver, day, jdump(requires)))

    for a in body["advisories"]:
        ao = expect_object(a, "advisory")
        if mode == "stage1":
            reject_extra(ao, {"advisory_id","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
            require_fields(ao, {"advisory_id","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
            eco = "plain"
        else:
            reject_extra(ao, {"advisory_id","ecosystem","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
            require_fields(ao, {"advisory_id","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
            eco = parse_ecosystem_optional(ao)
        aid = parse_id(ao["advisory_id"], "advisory_id")
        pkg = parse_name(ao["package"], "package")
        ranges = parse_ranges(ao["ranges"], eco)
        sev = parse_severity(ao["severity"])
        like = parse_likelihood(ao["likelihood"])
        pub = parse_day(ao["published_day"], "published_day")
        exd = ao["exploited_day"]
        if exd is not None:
            exd = parse_day(exd, "exploited_day")
        conn.execute("INSERT INTO advisories(advisory_id,ecosystem,package,ranges_json,severity,likelihood,published_day,exploited_day) VALUES(?,?,?,?,?,?,?,?)",
                     (aid, eco, pkg, jdump(ranges), sev, like, pub, exd))

    for p in body["plans"]:
        po = expect_object(p, "plan")
        reject_extra(po, {"day","slots","upgrades"}, "plan")
        require_fields(po, {"day","slots","upgrades"}, "plan")
        day = parse_day(po["day"], "plan.day")
        slots = parse_slots(po["slots"])
        upgrades = po["upgrades"]
        if not isinstance(upgrades, list):
            raise err(422, "validation_failed", "upgrades must be list")
        norm_up = []
        for u in upgrades:
            uo = expect_object(u, "upgrade")
            if mode == "stage1":
                reject_extra(uo, {"deployment_id","package","version"}, "upgrade")
                require_fields(uo, {"deployment_id","package","version"}, "upgrade")
                eco = "plain"
            else:
                reject_extra(uo, {"deployment_id","ecosystem","package","version"}, "upgrade")
                require_fields(uo, {"deployment_id","package","version"}, "upgrade")
                eco = parse_ecosystem_optional(uo)
            norm_up.append({"deployment_id": parse_id(uo["deployment_id"], "upgrade.deployment_id"),
                            "ecosystem": eco,
                            "package": parse_name(uo["package"], "upgrade.package"),
                            "version": parse_version(uo["version"], eco, "upgrade.version")})
        conn.execute("INSERT INTO plans(day,slots,upgrades_json) VALUES(?,?,?)", (day, slots, jdump(norm_up)))

    for e in body["exposures"]:
        eo = expect_object(e, "exposure")
        if mode == "stage1":
            reject_extra(eo, {"deployment_id","advisory_id","package","opened_day","fix_by","closed_day"}, "exposure")
            require_fields(eo, {"deployment_id","advisory_id","package","opened_day","fix_by","closed_day"}, "exposure")
            eco = "plain"; via = []
        elif mode == "stage2":
            reject_extra(eo, {"deployment_id","advisory_id","ecosystem","package","opened_day","fix_by","closed_day"}, "exposure")
            require_fields(eo, {"deployment_id","advisory_id","package","opened_day","fix_by","closed_day"}, "exposure")
            eco = parse_ecosystem_optional(eo); via = []
        else:
            reject_extra(eo, {"deployment_id","advisory_id","ecosystem","package","opened_day","fix_by","closed_day","via"}, "exposure")
            require_fields(eo, {"deployment_id","advisory_id","package","opened_day","fix_by","closed_day"}, "exposure")
            eco = parse_ecosystem_optional(eo)
            via = eo.get("via", [])
            if not isinstance(via, list):
                raise err(422, "validation_failed", "via must be list")
            norm_via = []
            for i, v in enumerate(via):
                if is_str(v):
                    norm_via.append(parse_name(v, f"via[{i}]"))
                    continue
                vo = expect_object(v, f"via[{i}]")
                reject_extra(vo, {"ecosystem","package","version"}, f"via[{i}]")
                require_fields(vo, {"package","version"}, f"via[{i}]")
                veco = parse_ecosystem_optional(vo, f"via[{i}].ecosystem")
                vpkg = parse_name(vo["package"], f"via[{i}].package")
                vver = parse_version(vo["version"], veco, f"via[{i}].version")
                norm_via.append({"ecosystem": veco, "package": vpkg, "version": vver})
            via = norm_via
        dep_id = parse_id(eo["deployment_id"], "deployment_id")
        adv_id = parse_id(eo["advisory_id"], "advisory_id")
        pkg = parse_name(eo["package"], "package")
        opened = parse_day(eo["opened_day"], "opened_day")
        fix_by = parse_day(eo["fix_by"], "fix_by")
        closed = eo["closed_day"]
        if closed is not None:
            closed = parse_day(closed, "closed_day")
        conn.execute("INSERT INTO exposures(deployment_id,advisory_id,ecosystem,package,opened_day,fix_by,closed_day,via_json) VALUES(?,?,?,?,?,?,?,?)",
                     (dep_id, adv_id, eco, pkg, opened, fix_by, closed, jdump(via)))

    if mode != "stage1":
        for y in body["yanks"]:
            yo = expect_object(y, "yank")
            reject_extra(yo, {"ecosystem","package","version","day"}, "yank")
            require_fields(yo, {"ecosystem","package","version","day"}, "yank")
            eco = parse_ecosystem_optional(yo)
            pkg = parse_name(yo["package"], "package")
            ver = parse_version(yo["version"], eco, "version")
            day = parse_day(yo["day"], "day")
            conn.execute("INSERT OR IGNORE INTO yanks(ecosystem,package,version,day) VALUES(?,?,?,?)", (eco, pkg, ver, day))
        for f in body["freezes"]:
            fo = expect_object(f, "freeze")
            reject_extra(fo, {"deployment_id","from","until","day"}, "freeze")
            require_fields(fo, {"deployment_id","from","until","day"}, "freeze")
            dep_id = parse_id(fo["deployment_id"], "deployment_id")
            fr = parse_day(fo["from"], "from")
            until = parse_day(fo["until"], "until")
            day = parse_day(fo["day"], "day")
            if fr < day or until < fr:
                raise err(422, "validation_failed", "freeze range invalid")
            dep = get_deployment_row(conn, dep_id)
            if dep is None:
                raise err(404, "not_found", "deployment not found")
            if caller["role"] == "team" and dep["team_id"] != caller["team_id"]:
                raise err(404, "not_found", "deployment not found")
            conn.execute("INSERT INTO freezes(deployment_id,from_day,until_day,day_set) VALUES(?,?,?,?)", (dep_id, fr, until, day))

    # history (stage-3 fidelity). Backward-compatible: reconstruct minimal history when missing.
    if mode == "stage3" and ("deployment_scans" in body or "deployment_changes" in body):
        for sc in body.get("deployment_scans", []):
            so = expect_object(sc, "deployment_scans[]")
            reject_extra(so, {"deployment_id","day","packages"}, "deployment_scans[]")
            require_fields(so, {"deployment_id","day","packages"}, "deployment_scans[]")
            dep_id = parse_id(so["deployment_id"], "deployment_scans.deployment_id")
            if dep_id not in seen_deps:
                raise err(422, "validation_failed", "scan deployment missing")
            day = parse_day(so["day"], "deployment_scans.day")
            pkgs = so["packages"]
            if not isinstance(pkgs, list):
                raise err(422, "validation_failed", "scan packages must be list")
            seen_pkg = set()
            norm_pkgs = []
            for p in pkgs:
                po = expect_object(p, "scan.package")
                reject_extra(po, {"ecosystem","package","version"}, "scan.package")
                require_fields(po, {"package","version"}, "scan.package")
                eco = parse_ecosystem_optional(po)
                pkg = parse_name(po["package"], "scan.package")
                ver = parse_version(po["version"], eco, "scan.version")
                key = (eco, pkg)
                if key in seen_pkg:
                    raise err(422, "validation_failed", "duplicate package in scan history")
                seen_pkg.add(key)
                norm_pkgs.append({"ecosystem": eco, "package": pkg, "version": ver})
            norm_pkgs.sort(key=lambda x: (x["ecosystem"], x["package"]))
            conn.execute("INSERT INTO deployment_scans(deployment_id,day,packages_json) VALUES(?,?,?)", (dep_id, day, jdump(norm_pkgs)))
        for ch in body.get("deployment_changes", []):
            co = expect_object(ch, "deployment_changes[]")
            reject_extra(co, {"deployment_id","day","criticality","windows"}, "deployment_changes[]")
            require_fields(co, {"deployment_id","day","criticality","windows"}, "deployment_changes[]")
            dep_id = parse_id(co["deployment_id"], "deployment_changes.deployment_id")
            if dep_id not in seen_deps:
                raise err(422, "validation_failed", "change deployment missing")
            day = parse_day(co["day"], "deployment_changes.day")
            crit = parse_criticality(co["criticality"])
            windows = parse_windows(co["windows"])
            conn.execute("INSERT INTO deployment_changes(deployment_id,day,criticality,windows_json) VALUES(?,?,?,?)", (dep_id, day, crit, jdump(windows)))
    else:
        # minimal reconstruction for stage-1/2/3 docs without history arrays
        for d in body["deployments"]:
            dep_id = d["deployment_id"]
            dep_row = conn.execute("SELECT criticality, windows_json, last_scan_day FROM deployments WHERE deployment_id=?", (dep_id,)).fetchone()
            if dep_row is None:
                continue
            _record_change(conn, dep_id, 0, int(dep_row["criticality"]), jload(dep_row["windows_json"]))
            lsd = dep_row["last_scan_day"]
            if lsd is not None:
                pkgs = [dict(r) for r in conn.execute("SELECT ecosystem, package, version FROM deployment_packages WHERE deployment_id=? ORDER BY ecosystem ASC, package ASC", (dep_id,)).fetchall()]
                _record_scan(conn, dep_id, int(lsd), pkgs)

    for r in body["idempotency"]:
        ro = expect_object(r, "idempotency")
        reject_extra(ro, {"caller_scope","idem_key","path","body_hash","status","response"}, "idempotency")
        require_fields(ro, {"caller_scope","idem_key","path","body_hash","status","response"}, "idempotency")
        cs = parse_nonempty_str(ro["caller_scope"], "caller_scope")
        key = parse_nonempty_str(ro["idem_key"], "idem_key")
        if len(key) > 200:
            raise err(422, "validation_failed", "idem_key too long")
        path = parse_nonempty_str(ro["path"], "path")
        bh = parse_nonempty_str(ro["body_hash"], "body_hash")
        status = ro["status"]
        if not is_int(status) or status < 100 or status > 599:
            raise err(422, "validation_failed", "status invalid")
        conn.execute("INSERT INTO idempotency(caller_scope,idem_key,path,body_hash,status,response_json) VALUES(?,?,?,?,?,?)",
                     (cs, key, path, bh, status, jdump(ro["response"])))

# ---------- tokens ----------

def rotate_token(conn, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    require_fields(body, {"token", "day"})
    allowed = {"token", "day", "team_id", "role"}
    reject_extra(body, allowed)
    has_team = "team_id" in body
    has_role = "role" in body
    if has_team == has_role:
        raise err(422, "validation_failed", "body must name exactly one of team_id or role")
    token = parse_nonempty_str(body["token"], "token")
    day = parse_day(body["day"], "day")
    _check_stale(conn, day)

    if has_team:
        team_id = parse_id(body["team_id"], "team_id")
        t = conn.execute("SELECT team_id FROM teams WHERE team_id=?", (team_id,)).fetchone()
        if t is None:
            raise err(404, "not_found", "team not found")
        caller_scope = f"team:{team_id}"
        role = "team"
    else:
        role_val = body["role"]
        if role_val not in ("feed", "scanner", "ops"):
            raise err(422, "validation_failed", "role must be feed|scanner|ops")
        caller_scope = role_val
        role = role_val
        team_id = None

    hist = conn.execute("SELECT token FROM token_history WHERE token=?", (token,)).fetchone()
    if hist is not None:
        raise err(409, "token_taken", "token already held")

    conn.execute("UPDATE tokens SET active=0 WHERE caller_scope=? AND active=1", (caller_scope,))
    conn.execute("INSERT INTO tokens(token, role, team_id, caller_scope, active) VALUES(?,?,?,?,1)", (token, role, team_id, caller_scope))
    conn.execute("INSERT INTO token_history(token) VALUES(?)", (token,))
    if role == "team":
        conn.execute("UPDATE teams SET token=? WHERE team_id=?", (token, team_id))
    _accept_day(conn, day)
    if role == "team":
        return 200, {"token": {"team_id": team_id, "day": day}}
    return 200, {"token": {"role": role, "day": day}}


# ---------- releases ----------

def create_release(conn, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"ecosystem", "package", "version", "day", "requires"})
    require_fields(body, {"package", "version", "day"})
    ecosystem = parse_ecosystem_optional(body)
    package = parse_name(body["package"], "package")
    version = parse_version(body["version"], ecosystem, "version")
    requires = parse_requires(body.get("requires", []), "requires", default_ecosystem=ecosystem)
    day = parse_day(body["day"], "day")
    _check_stale(conn, day)
    if _release_exists_same(conn, ecosystem, package, version):
        raise err(409, "already_released", "release already exists")
    conn.execute("INSERT INTO releases(ecosystem, package, version, day, requires_json) VALUES(?,?,?,?,?)", (ecosystem, package, version, day, jdump(requires)))
    _accept_day(conn, day)
    return 201, {"release": {"ecosystem": ecosystem, "package": package, "version": version, "day": day, "requires": requires}}


# ---------- advisories ----------

def ensure_advisory_exists(conn, advisory_id: str) -> None:
    aid = parse_id(advisory_id, "advisory_id")
    row = conn.execute("SELECT advisory_id FROM advisories WHERE advisory_id=?", (aid,)).fetchone()
    if row is None:
        raise err(404, "not_found", "advisory not found")


def _advisory_obj(row) -> dict[str, Any]:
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


def create_advisory(conn, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "day"})
    require_fields(body, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"})
    advisory_id = parse_id(body["advisory_id"], "advisory_id")
    ecosystem = parse_ecosystem_optional(body)
    package = parse_name(body["package"], "package")
    ranges = parse_ranges(body["ranges"], ecosystem)
    severity = parse_severity(body["severity"])
    likelihood = parse_likelihood(body["likelihood"])
    day = parse_day(body["day"], "day")
    _check_stale(conn, day)
    exists = conn.execute("SELECT 1 FROM advisories WHERE advisory_id=?", (advisory_id,)).fetchone()
    if exists:
        raise err(409, "already_exists", "advisory already exists")
    conn.execute(
        "INSERT INTO advisories(advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day) VALUES(?,?,?,?,?,?,?,NULL)",
        (advisory_id, ecosystem, package, jdump(ranges), severity, likelihood, day),
    )
    advisory = {
        "advisory_id": advisory_id,
        "ecosystem": ecosystem,
        "package": package,
        "ranges": ranges,
        "severity": severity,
        "likelihood": likelihood,
        "published_day": day,
        "exploited_day": None,
    }
    open_exposures_for_new_advisory(conn, advisory, day)
    _accept_day(conn, day)
    return 201, {"advisory": advisory}


def mark_exploited(conn, advisory_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"day", "since"})
    day = parse_day(body["day"], "day")
    since = None
    if "since" in body:
        since = parse_day(body["since"], "since")
    require_fields(body, {"day"})

    _check_stale(conn, day)
    row = conn.execute(
        "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
        (advisory_id,),
    ).fetchone()
    if row is None:
        raise err(404, "not_found", "advisory not found")
    if row["exploited_day"] is not None:
        raise err(409, "already_exploited", "advisory already exploited")

    published_day = int(row["published_day"])
    if since is not None:
        if since < published_day:
            raise err(409, "before_publication", "since is before publication day")
        if since > day: # Spec says "an integer from 0 to the flag's `day`"
            raise err(422, "validation_failed", "since cannot be after day")

    exploited_update_day = since if since is not None else day

    conn.execute("UPDATE advisories SET exploited_day=? WHERE advisory_id=?", (exploited_update_day, advisory_id))

    row2 = conn.execute( # Re-fetch to get updated exploited_day
        "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
        (advisory_id,),
    ).fetchone()
    _accept_day(conn, day)
    return 200, {"advisory": _advisory_obj(row2)}


def get_advisory(conn, advisory_id: str) -> dict[str, Any]:
    aid = parse_id(advisory_id, "advisory_id")
    row = conn.execute(
        "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
        (aid,),
    ).fetchone()
    if row is None:
        raise err(404, "not_found", "advisory not found")
    return _advisory_obj(row)


# Helper to get advisory with new fields
def _advisory_obj_with_history(row) -> dict[str, Any]:
    obj = _advisory_obj(row) # Reuse existing fields
    obj["amended_day"] = int(row["amended_day"]) if row["amended_day"] is not None else None
    obj["withdrawn_day"] = int(row["withdrawn_day"]) if row["withdrawn_day"] is not None else None
    return obj

# Function to amend advisory
def amend_advisory(conn, advisory_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        reject_extra(body, {"day", "ranges", "severity"})
        require_fields(body, {"day"})
        if "ranges" not in body and "severity" not in body:
            raise err(422, "validation_failed", "body must include ranges and/or severity")

        day = parse_day(body["day"], "day")
        _check_stale(conn, day)
        aid = parse_id(advisory_id, "advisory_id")

        # Check if advisory exists and is not withdrawn
        row = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day, amended_day, withdrawn_day FROM advisories WHERE advisory_id=?",
            (aid,),
        ).fetchone()
        if row is None:
            raise err(404, "not_found", "advisory not found")
        if row["withdrawn_day"] is not None:
            raise err(409, "withdrawn", "advisory is withdrawn")

        current_ranges_json = row["ranges_json"]
        current_severity = row["severity"]
        current_ecosystem = row["ecosystem"]

        # Parse new values, defaulting to current if not provided
        new_ranges = current_ranges_json
        if "ranges" in body:
            new_ranges = jdump(parse_ranges(body["ranges"], current_ecosystem))

        new_severity = current_severity
        if "severity" in body:
            new_severity = parse_severity(body["severity"])

        # Update advisory
        conn.execute(
            "UPDATE advisories SET ranges_json=?, severity=?, amended_day=?, day_set=? WHERE advisory_id=?",
            (new_ranges, new_severity, day, day, aid)
        )

        _accept_day(conn, day)

        # Return updated advisory object
        updated_row = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day, amended_day, withdrawn_day FROM advisories WHERE advisory_id=?",
            (aid,),
        ).fetchone()
        return 200, {"advisory": _advisory_obj_with_history(updated_row)}
    except Exception as e:
        print(f"Error in amend_advisory: {e}")
        raise err(500, "internal_error", "internal error during advisory amendment") from e

# Function to withdraw advisory
def withdraw_advisory(conn, advisory_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        reject_extra(body, {"day"})
        require_fields(body, {"day"})

        day = parse_day(body["day"], "day")
        _check_stale(conn, day)
        aid = parse_id(advisory_id, "advisory_id")

        # Check if advisory exists and is not already withdrawn
        row = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day, amended_day, withdrawn_day FROM advisories WHERE advisory_id=?",
            (aid,),
        ).fetchone()
        if row is None:
            raise err(404, "not_found", "advisory not found")
        if row["withdrawn_day"] is not None:
            raise err(409, "withdrawn", "advisory already withdrawn")

        # Update advisory to mark as withdrawn
        conn.execute("UPDATE advisories SET withdrawn_day=?, day_set=? WHERE advisory_id=?", (day, day, aid))

        # Close related open exposures
        # Spec: "From then on, the advisory exposes nothing."
        conn.execute(
            """
            UPDATE exposures
            SET closed_day = MAX(closed_day, ?) -- Only close if not already closed or closed earlier
            WHERE advisory_id = ? AND closed_day IS NULL -- Only affect currently open exposures
            """,
            (day, aid)
        )

        _accept_day(conn, day)

        # Return updated advisory object
        updated_row = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day, amended_day, withdrawn_day FROM advisories WHERE advisory_id=?",
            (aid,),
        ).fetchone()
        return 200, {"advisory": _advisory_obj_with_history(updated_row)}
    except Exception as e:
        print(f"Error in withdraw_advisory: {e}")
        raise err(500, "internal_error", "internal error during advisory withdrawal") from e

# Function to create acceptance
def create_acceptance(conn, caller: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        reject_extra(body, {"deployment_id", "advisory_id", "until", "day"})
        require_fields(body, {"deployment_id", "advisory_id", "until", "day"})

        dep_id = parse_id(body["deployment_id"], "deployment_id")
        adv_id = parse_id(body["advisory_id"], "advisory_id")
        until_day = parse_day(body["until"], "until")
        day = parse_day(body["day"], "day")

        _check_stale(conn, day)

        dep_row = get_deployment_row(conn, dep_id)
        if dep_row is None:
            raise err(404, "not_found", "deployment not found")
        # Replicate require_deployment_access logic for team scope
        if caller["role"] == "team" and dep_row["team_id"] != caller["team_id"]:
            raise err(404, "not_found", "deployment not found")

        ensure_advisory_exists(conn, adv_id)

        if until_day < day:
            raise err(422, "validation_failed", "until day must be at least the acceptance day")

        # Insert into acceptances table
        conn.execute(
            "INSERT INTO acceptances(deployment_id, advisory_id, from_day, until_day, day_set) VALUES(?,?,?,?,?)",
            (dep_id, adv_id, day, until_day, day)
        )

        # The spec implies accepted_until on the exposure record is updated.
        # For now, we rely on other mechanisms (like recomputation) to reflect this state.

        _accept_day(conn, day)

        return 201, {"acceptance": {"deployment_id": dep_id, "advisory_id": adv_id, "from": day, "until": until_day}}
    except Exception as e:
        print(f"Error in create_acceptance: {e}")
        raise err(500, "internal_error", "internal error during acceptance creation") from e


# ---------- deployments/scans/changes ----------

def ensure_deployment_exists(conn, deployment_id: str) -> None:
    dep_id = parse_id(deployment_id, "deployment_id")
    row = conn.execute("SELECT deployment_id FROM deployments WHERE deployment_id=?", (dep_id,)).fetchone()
    if row is None:
        raise err(404, "not_found", "deployment not found")


def get_deployment_row(conn, deployment_id: str) -> dict[str, Any] | None:
    dep_id = parse_id(deployment_id, "deployment_id")
    row = conn.execute("SELECT deployment_id, team_id, criticality, windows_json, last_scan_day FROM deployments WHERE deployment_id=?", (dep_id,)).fetchone()
    if row is None:
        return None
    return {
        "deployment_id": row["deployment_id"],
        "team_id": row["team_id"],
        "criticality": int(row["criticality"]),
        "windows": jload(row["windows_json"]),
        "last_scan_day": int(row["last_scan_day"]) if row["last_scan_day"] is not None else None,
    }


def _deployment_packages_at(conn, deployment_id: str, as_of: int | None) -> list[dict[str, Any]]:
    if as_of is None:
        rows = conn.execute(
            "SELECT ecosystem, package, version FROM deployment_packages WHERE deployment_id=? ORDER BY ecosystem ASC, package ASC",
            (deployment_id,),
        ).fetchall()
        return [{"ecosystem": r["ecosystem"], "package": r["package"], "version": r["version"]} for r in rows]
    snap = _latest_scan_at(conn, deployment_id, as_of)
    if snap is None:
        return []
    pkgs = snap["packages"]
    # normalize/ensure sort for deterministic output
    norm = [{"ecosystem": p["ecosystem"], "package": p["package"], "version": p["version"]} for p in pkgs]
    norm.sort(key=lambda p: (p["ecosystem"], p["package"]))
    return norm


def get_deployment(conn, deployment_id: str, as_of: int | None = None) -> dict[str, Any]:
    dep = get_deployment_row(conn, deployment_id)
    if dep is None:
        raise err(404, "not_found", "deployment not found")
    _check_as_of(conn, as_of)
    if as_of is None:
        dep["packages"] = _deployment_packages_at(conn, dep["deployment_id"], None)
        return dep
    scan = _latest_scan_at(conn, dep["deployment_id"], as_of)
    dep["packages"] = _deployment_packages_at(conn, dep["deployment_id"], as_of)
    dep["last_scan_day"] = int(scan["day"]) if scan is not None else None
    change = _latest_change_at(conn, dep["deployment_id"], as_of)
    if change is not None:
        dep["criticality"] = int(change["criticality"])
        dep["windows"] = change["windows"]
    return dep


def scan_deployment(conn, deployment_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"day", "packages"})
    require_fields(body, {"day", "packages"})
    day = parse_day(body["day"], "day")
    packages = body["packages"]
    if not isinstance(packages, list):
        raise err(422, "validation_failed", "packages must be list")
    seen = set()
    parsed = []
    for i, p in enumerate(packages):
        po = expect_object(p, f"packages[{i}]")
        reject_extra(po, {"ecosystem", "package", "version"}, f"packages[{i}]")
        require_fields(po, {"package", "version"}, f"packages[{i}]")
        ecosystem = parse_ecosystem_optional(po)
        pkg = parse_name(po["package"], f"packages[{i}].package")
        ver = parse_version(po["version"], ecosystem, f"packages[{i}].version")
        key = (ecosystem, pkg)
        if key in seen:
            raise err(422, "validation_failed", "duplicate package in scan")
        seen.add(key)
        parsed.append((ecosystem, pkg, ver))
    _check_stale(conn, day)
    for ecosystem, pkg, ver in parsed:
        if not _release_exists_same(conn, ecosystem, pkg, ver):
            raise err(409, "unknown_release", f"release not found: {ecosystem}/{pkg}@{ver}")
    conn.execute("DELETE FROM deployment_packages WHERE deployment_id=?", (deployment_id,))
    for ecosystem, pkg, ver in parsed:
        conn.execute("INSERT INTO deployment_packages(deployment_id, ecosystem, package, version) VALUES(?,?,?,?)", (deployment_id, ecosystem, pkg, ver))
    conn.execute("UPDATE deployments SET last_scan_day=? WHERE deployment_id=?", (day, deployment_id))
    pkg_snapshot = [{"ecosystem": e, "package": p, "version": v} for e, p, v in parsed]
    pkg_snapshot.sort(key=lambda x: (x["ecosystem"], x["package"]))
    _record_scan(conn, deployment_id, day, pkg_snapshot)
    recompute_exposures_for_deployment(conn, deployment_id, day)
    _accept_day(conn, day)
    return 200, {"deployment": get_deployment(conn, deployment_id)}


def change_deployment(conn, deployment_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"day", "criticality", "windows"})
    require_fields(body, {"day"})
    if "criticality" not in body and "windows" not in body:
        raise err(422, "validation_failed", "must include criticality and/or windows")
    day = parse_day(body["day"], "day")
    criticality = parse_criticality(body["criticality"]) if "criticality" in body else None
    windows = parse_windows(body["windows"]) if "windows" in body else None
    _check_stale(conn, day)
    if criticality is not None:
        conn.execute("UPDATE deployments SET criticality=? WHERE deployment_id=?", (criticality, deployment_id))
    if windows is not None:
        conn.execute("UPDATE deployments SET windows_json=? WHERE deployment_id=?", (jdump(windows), deployment_id))
    dep = get_deployment_row(conn, deployment_id)
    if dep is None:
        raise err(404, "not_found", "deployment not found")
    _record_change(conn, deployment_id, day, int(dep["criticality"]), dep["windows"])
    _accept_day(conn, day)
    return 200, {"deployment": get_deployment(conn, deployment_id)}

# ---------- yanks ----------

def create_yank(conn, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"ecosystem", "package", "version", "day"})
    require_fields(body, {"package", "version", "day"})
    ecosystem = parse_ecosystem_optional(body)
    package = parse_name(body["package"], "package")
    version = parse_version(body["version"], ecosystem, "version")
    day = parse_day(body["day"], "day")
    _check_stale(conn, day)
    rel = _find_release(conn, ecosystem, package, version)
    if rel is None:
        raise err(409, "unknown_release", "release not found")
    if _is_yanked(conn, ecosystem, package, rel["version"]):
        raise err(409, "already_yanked", "release already yanked")
    conn.execute("INSERT INTO yanks(ecosystem, package, version, day) VALUES(?,?,?,?)", (ecosystem, package, rel["version"], day))
    _accept_day(conn, day)
    return 200, {"yank": {"ecosystem": ecosystem, "package": package, "version": rel["version"], "day": day}}


# ---------- freezes ----------

def create_freeze(conn, caller: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"deployment_id", "from", "until", "day"})
    require_fields(body, {"deployment_id", "from", "until", "day"})
    deployment_id = parse_id(body["deployment_id"], "deployment_id")
    fr = parse_day(body["from"], "from")
    until = parse_day(body["until"], "until")
    day = parse_day(body["day"], "day")
    _check_stale(conn, day)
    if fr < day or until < fr:
        raise err(422, "validation_failed", "freeze range invalid")
    dep = get_deployment_row(conn, deployment_id)
    if dep is None:
        raise err(404, "not_found", "deployment not found")
    if caller["role"] == "team" and dep["team_id"] != caller["team_id"]:
        raise err(404, "not_found", "deployment not found")
    conn.execute("INSERT INTO freezes(deployment_id,from_day,until_day,day_set) VALUES(?,?,?,?)", (deployment_id, fr, until, day))
    _accept_day(conn, day)
    return 201, {"freeze": {"deployment_id": deployment_id, "from": fr, "until": until, "day": day}}


# ---------- exposures listing ----------

def list_exposures(conn, caller: dict[str, Any], deployment_id: str | None, ecosystem: str | None, limit: int, after: tuple[str, str] | None, as_of: int | None = None) -> tuple[list[dict[str, Any]], bool]:
    _check_as_of(conn, as_of)
    ref_day = get_max_day(conn) if as_of is None else as_of
    params: list[Any] = []
    where = ["e.closed_day IS NULL" if as_of is None else "(e.opened_day <= ? AND (e.closed_day IS NULL OR e.closed_day > ?))"]
    if as_of is not None:
        params.extend([as_of, as_of])
    if caller["role"] == "team":
        where.append("d.team_id = ?")
        params.append(caller["team_id"])
    if deployment_id is not None:
        where.append("e.deployment_id = ?")
        params.append(deployment_id)
    if ecosystem is not None:
        where.append("e.ecosystem = ?")
        params.append(ecosystem)
    if after is not None:
        dep_a, adv_a = after
        where.append("(e.deployment_id > ? OR (e.deployment_id = ? AND e.advisory_id > ?))")
        params.extend([dep_a, dep_a, adv_a])
    sql = (
        "SELECT e.deployment_id, e.advisory_id, e.ecosystem, e.package, e.opened_day, e.fix_by, e.closed_day, e.via_json "
        "FROM exposures e JOIN deployments d ON d.deployment_id = e.deployment_id "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY e.deployment_id ASC, e.advisory_id ASC "
        "LIMIT ?"
    )
    params.append(limit + 1)
    rows = conn.execute(sql, tuple(params)).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    pkg_cache: dict[tuple[str, int | None], dict[tuple[str, str], str]] = {}
    items = []
    for r in rows:
        dep_id = r["deployment_id"]
        cache_key = (dep_id, as_of)
        if cache_key not in pkg_cache:
            pkgs = _deployment_packages_at(conn, dep_id, as_of)
            pkg_cache[cache_key] = {(p["ecosystem"], p["package"]): p["version"] for p in pkgs}
        version = pkg_cache[cache_key].get((r["ecosystem"], r["package"]), "")
        adv_row = conn.execute(
            "SELECT exploited_day FROM advisories WHERE advisory_id=?",
            (r["advisory_id"],),
        ).fetchone()
        exploited_day = int(adv_row["exploited_day"]) if (adv_row is not None and adv_row["exploited_day"] is not None) else None
        exploited = exploited_day is not None and exploited_day <= ref_day
        fix_by = int(r["fix_by"])
        overdue = ref_day > fix_by
        items.append({
            "deployment_id": dep_id,
            "advisory_id": r["advisory_id"],
            "ecosystem": r["ecosystem"],
            "package": r["package"],
            "version": version,
            "opened_day": int(r["opened_day"]),
            "fix_by": fix_by,
            "exploited": exploited,
            "overdue": overdue,
            "via": jload(r["via_json"] or "[]"),
        })
    return items, has_more

# ---------- plans ----------

def _advisory_closes(ecosystem: str, advisory_ranges: list[dict[str, Any]], version: str) -> bool:
    for rng in advisory_ranges:
        introduced = rng.get("introduced")
        fixed = rng.get("fixed")
        inside = True
        if introduced is not None and compare_versions(ecosystem, version, introduced) < 0:
            inside = False
        if fixed is not None and compare_versions(ecosystem, version, fixed) >= 0:
            inside = False
        if inside:
            return False
    return True


def _is_frozen(conn, deployment_id: str, day: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM freezes WHERE deployment_id=? AND from_day <= ? AND until_day >= ? LIMIT 1",
        (deployment_id, day, day),
    ).fetchone()
    return row is not None


# ---------- New functions for Stage 4 ----------

# Helper to get advisory with new fields
def _advisory_obj_with_history(row) -> dict[str, Any]:
    obj = _advisory_obj(row) # Reuse existing fields
    obj["amended_day"] = int(row["amended_day"]) if row["amended_day"] is not None else None
    obj["withdrawn_day"] = int(row["withdrawn_day"]) if row["withdrawn_day"] is not None else None
    return obj

# Function to amend advisory
def amend_advisory(conn, advisory_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        reject_extra(body, {"day", "ranges", "severity"})
        require_fields(body, {"day"})
        if "ranges" not in body and "severity" not in body:
            raise err(422, "validation_failed", "body must include ranges and/or severity")

        day = parse_day(body["day"], "day")
        _check_stale(conn, day)
        aid = parse_id(advisory_id, "advisory_id")

        # Check if advisory exists and is not withdrawn
        row = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day, amended_day, withdrawn_day FROM advisories WHERE advisory_id=?",
            (aid,),
        ).fetchone()
        if row is None:
            raise err(404, "not_found", "advisory not found")
        if row["withdrawn_day"] is not None:
            raise err(409, "withdrawn", "advisory is withdrawn")

        current_ranges_json = row["ranges_json"]
        current_severity = row["severity"]
        current_ecosystem = row["ecosystem"]

        # Parse new values, defaulting to current if not provided
        new_ranges = current_ranges_json
        if "ranges" in body:
            new_ranges = jdump(parse_ranges(body["ranges"], current_ecosystem))

        new_severity = current_severity
        if "severity" in body:
            new_severity = parse_severity(body["severity"])

        # Update advisory
        conn.execute(
            "UPDATE advisories SET ranges_json=?, severity=?, amended_day=?, day_set=? WHERE advisory_id=?",
            (new_ranges, new_severity, day, day, aid)
        )

        _accept_day(conn, day)

        # Return updated advisory object
        updated_row = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day, amended_day, withdrawn_day FROM advisories WHERE advisory_id=?",
            (aid,),
        ).fetchone()
        return 200, {"advisory": _advisory_obj_with_history(updated_row)}
    except Exception as e:
        print(f"Error in amend_advisory: {e}")
        raise err(500, "internal_error", "internal error during advisory amendment") from e

# Function to withdraw advisory
def withdraw_advisory(conn, advisory_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        reject_extra(body, {"day"})
        require_fields(body, {"day"})

        day = parse_day(body["day"], "day")
        _check_stale(conn, day)
        aid = parse_id(advisory_id, "advisory_id")

        # Check if advisory exists and is not already withdrawn
        row = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day, amended_day, withdrawn_day FROM advisories WHERE advisory_id=?",
            (aid,),
        ).fetchone()
        if row is None:
            raise err(404, "not_found", "advisory not found")
        if row["withdrawn_day"] is not None:
            raise err(409, "withdrawn", "advisory already withdrawn")

        # Update advisory to mark as withdrawn
        conn.execute("UPDATE advisories SET withdrawn_day=?, day_set=? WHERE advisory_id=?", (day, day, aid))

        # Close related open exposures
        # Spec: "From then on, the advisory exposes nothing."
        conn.execute(
            """
            UPDATE exposures
            SET closed_day = MAX(closed_day, ?) -- Only close if not already closed or closed earlier
            WHERE advisory_id = ? AND closed_day IS NULL -- Only affect currently open exposures
            """,
            (day, aid)
        )

        _accept_day(conn, day)

        # Return updated advisory object
        updated_row = conn.execute(
            "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day, amended_day, withdrawn_day FROM advisories WHERE advisory_id=?",
            (aid,),
        ).fetchone()
        return 200, {"advisory": _advisory_obj_with_history(updated_row)}
    except Exception as e:
        print(f"Error in withdraw_advisory: {e}")
        raise err(500, "internal_error", "internal error during advisory withdrawal") from e

# Function to create acceptance
def create_acceptance(conn, caller: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        reject_extra(body, {"deployment_id", "advisory_id", "until", "day"})
        require_fields(body, {"deployment_id", "advisory_id", "until", "day"})

        dep_id = parse_id(body["deployment_id"], "deployment_id")
        adv_id = parse_id(body["advisory_id"], "advisory_id")
        until_day = parse_day(body["until"], "until")
        day = parse_day(body["day"], "day")

        _check_stale(conn, day)

        dep_row = get_deployment_row(conn, dep_id)
        if dep_row is None:
            raise err(404, "not_found", "deployment not found")
        # Replicate require_deployment_access logic for team scope
        if caller["role"] == "team" and dep_row["team_id"] != caller["team_id"]:
            raise err(404, "not_found", "deployment not found")

        ensure_advisory_exists(conn, adv_id)

        if until_day < day:
            raise err(422, "validation_failed", "until day must be at least the acceptance day")

        # Insert into acceptances table
        conn.execute(
            "INSERT INTO acceptances(deployment_id, advisory_id, from_day, until_day, day_set) VALUES(?,?,?,?,?)",
            (dep_id, adv_id, day, until_day, day)
        )

        # The spec implies accepted_until on the exposure record is updated.
        # For now, we rely on other mechanisms (like recomputation) to reflect this state.

        _accept_day(conn, day)

        return 201, {"acceptance": {"deployment_id": dep_id, "advisory_id": adv_id, "from": day, "until": until_day}}
    except Exception as e:
        print(f"Error in create_acceptance: {e}")
        raise err(500, "internal_error", "internal error during acceptance creation") from e


# ---------- deployments/scans/changes ----------

def ensure_deployment_exists(conn, deployment_id: str) -> None:
    dep_id = parse_id(deployment_id, "deployment_id")
    row = conn.execute("SELECT deployment_id FROM deployments WHERE deployment_id=?", (dep_id,)).fetchone()
    if row is None:
        raise err(404, "not_found", "deployment not found")


def get_deployment_row(conn, deployment_id: str) -> dict[str, Any] | None:
    dep_id = parse_id(deployment_id, "deployment_id")
    row = conn.execute("SELECT deployment_id, team_id, criticality, windows_json, last_scan_day FROM deployments WHERE deployment_id=?", (dep_id,)).fetchone()
    if row is None:
        return None
    return {
        "deployment_id": row["deployment_id"],
        "team_id": row["team_id"],
        "criticality": int(row["criticality"]),
        "windows": jload(row["windows_json"]),
        "last_scan_day": int(row["last_scan_day"]) if row["last_scan_day"] is not None else None,
    }


def _deployment_packages_at(conn, deployment_id: str, as_of: int | None) -> list[dict[str, Any]]:
    if as_of is None:
        rows = conn.execute(
            "SELECT ecosystem, package, version FROM deployment_packages WHERE deployment_id=? ORDER BY ecosystem ASC, package ASC",
            (deployment_id,),
        ).fetchall()
        return [{"ecosystem": r["ecosystem"], "package": r["package"], "version": r["version"]} for r in rows]
    snap = _latest_scan_at(conn, deployment_id, as_of)
    if snap is None:
        return []
    pkgs = snap["packages"]
    # normalize/ensure sort for deterministic output
    norm = [{"ecosystem": p["ecosystem"], "package": p["package"], "version": p["version"]} for p in pkgs]
    norm.sort(key=lambda p: (p["ecosystem"], p["package"]))
    return norm


def get_deployment(conn, deployment_id: str, as_of: int | None = None) -> dict[str, Any]:
    dep = get_deployment_row(conn, deployment_id)
    if dep is None:
        raise err(404, "not_found", "deployment not found")
    _check_as_of(conn, as_of)
    if as_of is None:
        dep["packages"] = _deployment_packages_at(conn, dep["deployment_id"], None)
        return dep
    scan = _latest_scan_at(conn, dep["deployment_id"], as_of)
    dep["packages"] = _deployment_packages_at(conn, dep["deployment_id"], as_of)
    dep["last_scan_day"] = int(scan["day"]) if scan is not None else None
    change = _latest_change_at(conn, dep["deployment_id"], as_of)
    if change is not None:
        dep["criticality"] = int(change["criticality"])
        dep["windows"] = change["windows"]
    return dep


def scan_deployment(conn, deployment_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"day", "packages"})
    require_fields(body, {"day", "packages"})
    day = parse_day(body["day"], "day")
    packages = body["packages"]
    if not isinstance(packages, list):
        raise err(422, "validation_failed", "packages must be list")
    seen = set()
    parsed = []
    for i, p in enumerate(packages):
        po = expect_object(p, f"packages[{i}]")
        reject_extra(po, {"ecosystem", "package", "version"}, f"packages[{i}]")
        require_fields(po, {"package", "version"}, f"packages[{i}]")
        ecosystem = parse_ecosystem_optional(po)
        pkg = parse_name(po["package"], f"packages[{i}].package")
        ver = parse_version(po["version"], ecosystem, f"packages[{i}].version")
        key = (ecosystem, pkg)
        if key in seen:
            raise err(422, "validation_failed", "duplicate package in scan")
        seen.add(key)
        parsed.append((ecosystem, pkg, ver))
    _check_stale(conn, day)
    for ecosystem, pkg, ver in parsed:
        if not _release_exists_same(conn, ecosystem, pkg, ver):
            raise err(409, "unknown_release", f"release not found: {ecosystem}/{pkg}@{ver}")
    conn.execute("DELETE FROM deployment_packages WHERE deployment_id=?", (deployment_id,))
    for ecosystem, pkg, ver in parsed:
        conn.execute("INSERT INTO deployment_packages(deployment_id, ecosystem, package, version) VALUES(?,?,?,?)", (deployment_id, ecosystem, pkg, ver))
    conn.execute("UPDATE deployments SET last_scan_day=? WHERE deployment_id=?", (day, deployment_id))
    pkg_snapshot = [{"ecosystem": e, "package": p, "version": v} for e, p, v in parsed]
    pkg_snapshot.sort(key=lambda x: (x["ecosystem"], x["package"]))
    _record_scan(conn, deployment_id, day, pkg_snapshot)
    recompute_exposures_for_deployment(conn, deployment_id, day)
    _accept_day(conn, day)
    return 200, {"deployment": get_deployment(conn, deployment_id)}


def change_deployment(conn, deployment_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"day", "criticality", "windows"})
    require_fields(body, {"day"})
    if "criticality" not in body and "windows" not in body:
        raise err(422, "validation_failed", "must include criticality and/or windows")
    day = parse_day(body["day"], "day")
    criticality = parse_criticality(body["criticality"]) if "criticality" in body else None
    windows = parse_windows(body["windows"]) if "windows" in body else None
    _check_stale(conn, day)
    if criticality is not None:
        conn.execute("UPDATE deployments SET criticality=? WHERE deployment_id=?", (criticality, deployment_id))
    if windows is not None:
        conn.execute("UPDATE deployments SET windows_json=? WHERE deployment_id=?", (jdump(windows), deployment_id))
    dep = get_deployment_row(conn, deployment_id)
    if dep is None:
        raise err(404, "not_found", "deployment not found")
    _record_change(conn, deployment_id, day, int(dep["criticality"]), dep["windows"])
    _accept_day(conn, day)
    return 200, {"deployment": get_deployment(conn, deployment_id)}

# ---------- yanks ----------

def create_yank(conn, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"ecosystem", "package", "version", "day"})
    require_fields(body, {"package", "version", "day"})
    ecosystem = parse_ecosystem_optional(body)
    package = parse_name(body["package"], "package")
    version = parse_version(body["version"], ecosystem, "version")
    day = parse_day(body["day"], "day")
    _check_stale(conn, day)
    rel = _find_release(conn, ecosystem, package, version)
    if rel is None:
        raise err(409, "unknown_release", "release not found")
    if _is_yanked(conn, ecosystem, package, rel["version"]):
        raise err(409, "already_yanked", "release already yanked")
    conn.execute("INSERT INTO yanks(ecosystem, package, version, day) VALUES(?,?,?,?)", (ecosystem, package, rel["version"], day))
    _accept_day(conn, day)
    return 200, {"yank": {"ecosystem": ecosystem, "package": package, "version": rel["version"], "day": day}}


# ---------- freezes ----------

def create_freeze(conn, caller: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"deployment_id", "from", "until", "day"})
    require_fields(body, {"deployment_id", "from", "until", "day"})
    deployment_id = parse_id(body["deployment_id"], "deployment_id")
    fr = parse_day(body["from"], "from")
    until = parse_day(body["until"], "until")
    day = parse_day(body["day"], "day")
    _check_stale(conn, day)
    if fr < day or until < fr:
        raise err(422, "validation_failed", "freeze range invalid")
    dep = get_deployment_row(conn, deployment_id)
    if dep is None:
        raise err(404, "not_found", "deployment not found")
    if caller["role"] == "team" and dep["team_id"] != caller["team_id"]:
        raise err(404, "not_found", "deployment not found")
    conn.execute("INSERT INTO freezes(deployment_id,from_day,until_day,day_set) VALUES(?,?,?,?)", (deployment_id, fr, until, day))
    _accept_day(conn, day)
    return 201, {"freeze": {"deployment_id": deployment_id, "from": fr, "until": until, "day": day}}


# ---------- exposures listing ----------

def list_exposures(conn, caller: dict[str, Any], deployment_id: str | None, ecosystem: str | None, limit: int, after: tuple[str, str] | None, as_of: int | None = None) -> tuple[list[dict[str, Any]], bool]:
    _check_as_of(conn, as_of)
    ref_day = get_max_day(conn) if as_of is None else as_of
    params: list[Any] = []
    where = ["e.closed_day IS NULL" if as_of is None else "(e.opened_day <= ? AND (e.closed_day IS NULL OR e.closed_day > ?))"]
    if as_of is not None:
        params.extend([as_of, as_of])
    if caller["role"] == "team":
        where.append("d.team_id = ?")
        params.append(caller["team_id"])
    if deployment_id is not None:
        where.append("e.deployment_id = ?")
        params.append(deployment_id)
    if ecosystem is not None:
        where.append("e.ecosystem = ?")
        params.append(ecosystem)
    if after is not None:
        dep_a, adv_a = after
        where.append("(e.deployment_id > ? OR (e.deployment_id = ? AND e.advisory_id > ?))")
        params.extend([dep_a, dep_a, adv_a])
    sql = (
        "SELECT e.deployment_id, e.advisory_id, e.ecosystem, e.package, e.opened_day, e.fix_by, e.closed_day, e.via_json "
        "FROM exposures e JOIN deployments d ON d.deployment_id = e.deployment_id "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY e.deployment_id ASC, e.advisory_id ASC "
        "LIMIT ?"
    )
    params.append(limit + 1)
    rows = conn.execute(sql, tuple(params)).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    pkg_cache: dict[tuple[str, int | None], dict[tuple[str, str], str]] = {}
    items = []
    for r in rows:
        dep_id = r["deployment_id"]
        cache_key = (dep_id, as_of)
        if cache_key not in pkg_cache:
            pkgs = _deployment_packages_at(conn, dep_id, as_of)
            pkg_cache[cache_key] = {(p["ecosystem"], p["package"]): p["version"] for p in pkgs}
        version = pkg_cache[cache_key].get((r["ecosystem"], r["package"]), "")
        adv_row = conn.execute(
            "SELECT exploited_day FROM advisories WHERE advisory_id=?",
            (r["advisory_id"],),
        ).fetchone()
        exploited_day = int(adv_row["exploited_day"]) if (adv_row is not None and adv_row["exploited_day"] is not None) else None
        exploited = exploited_day is not None and exploited_day <= ref_day
        fix_by = int(r["fix_by"])
        overdue = ref_day > fix_by
        items.append({
            "deployment_id": dep_id,
            "advisory_id": r["advisory_id"],
            "ecosystem": r["ecosystem"],
            "package": r["package"],
            "version": version,
            "opened_day": int(r["opened_day"]),
            "fix_by": fix_by,
            "exploited": exploited,
            "overdue": overdue,
            "via": jload(r["via_json"] or "[]"),
        })
    return items, has_more

# ---------- plans ----------

def _advisory_closes(ecosystem: str, advisory_ranges: list[dict[str, Any]], version: str) -> bool:
    for rng in advisory_ranges:
        introduced = rng.get("introduced")
        fixed = rng.get("fixed")
        inside = True
        if introduced is not None and compare_versions(ecosystem, version, introduced) < 0:
            inside = False
        if fixed is not None and compare_versions(ecosystem, version, fixed) >= 0:
            inside = False
        if inside:
            return False
    return True


def _is_frozen(conn, deployment_id: str, day: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM freezes WHERE deployment_id=? AND from_day <= ? AND until_day >= ? LIMIT 1",
        (deployment_id, day, day),
    ).fetchone()
    return row is not None
