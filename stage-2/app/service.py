from __future__ import annotations
from typing import Any

from .db import get_max_day, jdump, jload, set_max_day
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
    parse_severity,
    parse_slots,
    parse_version,
    parse_windows,
    reject_extra,
    require_fields,
    version_eq,
    version_gt,
)
from .versioning import compare_versions


def _check_stale(conn, day: int) -> None:
    if day < get_max_day(conn):
        raise err(409, "stale_time", "day is stale")


def _accept_day(conn, day: int) -> None:
    set_max_day(conn, day)


def _find_release(conn, ecosystem: str, package: str, version: str):
    rows = conn.execute("SELECT ecosystem, package, version, day FROM releases WHERE ecosystem=? AND package=?", (ecosystem, package)).fetchall()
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
        reject_extra(do, {"deployment_id", "team_id", "criticality", "windows"}, f"deployments[{i}]")
        require_fields(do, {"deployment_id", "team_id", "criticality", "windows"}, f"deployments[{i}]")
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

    for table in ["idempotency", "exposures", "plans", "advisories", "releases", "deployment_packages", "deployments", "tokens", "token_history", "teams", "meta", "yanks", "freezes"]:
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT INTO meta(key, value) VALUES('max_day','0')")

    for t in parsed_teams:
        conn.execute("INSERT INTO teams(team_id, token) VALUES(?,?)", (t["team_id"], t["token"]))
        conn.execute("INSERT INTO tokens(token, role, team_id, caller_scope, active) VALUES(?,?,?,?,1)", (t["token"], "team", t["team_id"], f"team:{t['team_id']}"))
        conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (t["token"],))
    for d in parsed_deps:
        conn.execute(
            "INSERT INTO deployments(deployment_id, team_id, criticality, windows_json, last_scan_day) VALUES(?,?,?,?,NULL)",
            (d["deployment_id"], d["team_id"], d["criticality"], jdump(d["windows"])),
        )
    conn.execute("INSERT INTO tokens(token, role, team_id, caller_scope, active) VALUES(?, 'feed', NULL, 'feed', 1)", (feed_token,))
    conn.execute("INSERT INTO tokens(token, role, team_id, caller_scope, active) VALUES(?, 'scanner', NULL, 'scanner', 1)", (scanner_token,))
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
    releases = rows("SELECT ecosystem, package, version, day FROM releases ORDER BY ecosystem, package, version")
    advisories = []
    for a in rows("SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories ORDER BY advisory_id"):
        advisories.append({
            "advisory_id": a["advisory_id"], "ecosystem": a["ecosystem"], "package": a["package"], "ranges": jload(a["ranges_json"]),
            "severity": a["severity"], "likelihood": a["likelihood"], "published_day": a["published_day"], "exploited_day": a["exploited_day"],
        })
    plans = []
    for p in rows("SELECT day, slots, upgrades_json FROM plans ORDER BY day"):
        plans.append({"day": p["day"], "slots": p["slots"], "upgrades": jload(p["upgrades_json"])})
    exposures = rows("SELECT deployment_id, advisory_id, ecosystem, package, opened_day, fix_by, closed_day FROM exposures ORDER BY id")
    yanks = rows("SELECT ecosystem, package, version, day FROM yanks ORDER BY ecosystem, package, version")
    freezes = rows("SELECT deployment_id, from_day as \"from\", until_day as \"until\", day_set as day FROM freezes ORDER BY id")
    idempo = rows("SELECT caller_scope, idem_key, path, body_hash, status, response_json FROM idempotency ORDER BY caller_scope, idem_key")
    for r in idempo:
        r["response"] = jload(r.pop("response_json"))
    token_history = [r["token"] for r in rows("SELECT token FROM token_history ORDER BY token")]
    active_tokens = rows("SELECT token, role, team_id, caller_scope, active FROM tokens ORDER BY caller_scope")
    return {
        "format": "exposure-stage2",
        "version": 2,
        "max_day": get_max_day(conn),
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
        "idempotency": idempo,
        "token_history": token_history,
        "active_tokens": active_tokens,
    }


def _import_ecosystem(record: dict[str, Any], stage1: bool) -> str:
    if stage1:
        return "plain"
    return parse_ecosystem_optional(record)


def import_state(conn, body: dict[str, Any]) -> None:
    if not isinstance(body, dict):
        raise err(422, "validation_failed", "import document must be object")
    fmt = body.get("format")
    ver = body.get("version")
    if fmt == "exposure-stage1" and ver == 1:
        stage1 = True
    elif fmt == "exposure-stage2" and ver == 2:
        stage1 = False
    else:
        raise err(422, "validation_failed", "unsupported import format")

    required = {"format","version","max_day","teams","feed_token","scanner_token","ops_token","deployments","releases","advisories","plans","exposures","idempotency","token_history","active_tokens"}
    if not stage1:
        required = required | {"yanks","freezes"}
    reject_extra(body, required)
    require_fields(body, required)
    if not is_int(body["max_day"]) or body["max_day"] < 0:
        raise err(422, "validation_failed", "max_day invalid")
    list_keys = ["teams","deployments","releases","advisories","plans","exposures","idempotency","token_history","active_tokens"] + ([] if stage1 else ["yanks","freezes"])
    for k in list_keys:
        if not isinstance(body[k], list):
            raise err(422, "validation_failed", f"{k} must be list")
    for k in ["feed_token","scanner_token","ops_token"]:
        if not is_str(body[k]) or not body[k]:
            raise err(422, "validation_failed", f"{k} invalid")

    for table in ["idempotency", "exposures", "plans", "advisories", "releases", "deployment_packages", "deployments", "tokens", "token_history", "teams", "meta", "yanks", "freezes"]:
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT INTO meta(key,value) VALUES('max_day',?)", (str(body["max_day"]),))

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
            if stage1:
                reject_extra(po, {"package","version"}, "package entry")
                require_fields(po, {"package","version"}, "package entry")
            else:
                reject_extra(po, {"ecosystem","package","version"}, "package entry")
                require_fields(po, {"package","version"}, "package entry")
            eco = _import_ecosystem(po, stage1)
            pkg = parse_name(po["package"], "package")
            ver = parse_version(po["version"], eco, "version")
            key = (eco, pkg)
            if key in seen_pkg:
                raise err(422, "validation_failed", "duplicate package in deployment")
            seen_pkg.add(key)
            conn.execute("INSERT INTO deployment_packages(deployment_id,ecosystem,package,version) VALUES(?,?,?,?)", (dep_id, eco, pkg, ver))

    for r in body["releases"]:
        ro = expect_object(r, "release")
        if stage1:
            reject_extra(ro, {"package","version","day"}, "release")
            require_fields(ro, {"package","version","day"}, "release")
        else:
            reject_extra(ro, {"ecosystem","package","version","day"}, "release")
            require_fields(ro, {"package","version","day"}, "release")
        eco = _import_ecosystem(ro, stage1)
        pkg = parse_name(ro["package"], "package")
        ver = parse_version(ro["version"], eco, "version")
        day = parse_day(ro["day"], "day")
        if _release_exists_same(conn, eco, pkg, ver):
            raise err(422, "validation_failed", "duplicate release")
        conn.execute("INSERT INTO releases(ecosystem,package,version,day) VALUES(?,?,?,?)", (eco, pkg, ver, day))

    for a in body["advisories"]:
        ao = expect_object(a, "advisory")
        if stage1:
            reject_extra(ao, {"advisory_id","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
            require_fields(ao, {"advisory_id","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
        else:
            reject_extra(ao, {"advisory_id","ecosystem","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
            require_fields(ao, {"advisory_id","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
        eco = _import_ecosystem(ao, stage1)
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
            if stage1:
                reject_extra(uo, {"deployment_id","package","version"}, "upgrade")
                require_fields(uo, {"deployment_id","package","version"}, "upgrade")
            else:
                reject_extra(uo, {"deployment_id","ecosystem","package","version"}, "upgrade")
                require_fields(uo, {"deployment_id","package","version"}, "upgrade")
            eco = _import_ecosystem(uo, stage1)
            norm_up.append({"deployment_id": parse_id(uo["deployment_id"], "upgrade.deployment_id"),
                            "ecosystem": eco,
                            "package": parse_name(uo["package"], "upgrade.package"),
                            "version": parse_version(uo["version"], eco, "upgrade.version")})
        conn.execute("INSERT INTO plans(day,slots,upgrades_json) VALUES(?,?,?)", (day, slots, jdump(norm_up)))

    for e in body["exposures"]:
        eo = expect_object(e, "exposure")
        if stage1:
            reject_extra(eo, {"deployment_id","advisory_id","package","opened_day","fix_by","closed_day"}, "exposure")
            require_fields(eo, {"deployment_id","advisory_id","package","opened_day","fix_by","closed_day"}, "exposure")
        else:
            reject_extra(eo, {"deployment_id","advisory_id","ecosystem","package","opened_day","fix_by","closed_day"}, "exposure")
            require_fields(eo, {"deployment_id","advisory_id","package","opened_day","fix_by","closed_day"}, "exposure")
        eco = _import_ecosystem(eo, stage1)
        dep_id = parse_id(eo["deployment_id"], "deployment_id")
        adv_id = parse_id(eo["advisory_id"], "advisory_id")
        pkg = parse_name(eo["package"], "package")
        opened = parse_day(eo["opened_day"], "opened_day")
        fix_by = parse_day(eo["fix_by"], "fix_by")
        closed = eo["closed_day"]
        if closed is not None:
            closed = parse_day(closed, "closed_day")
        conn.execute("INSERT INTO exposures(deployment_id,advisory_id,ecosystem,package,opened_day,fix_by,closed_day) VALUES(?,?,?,?,?,?,?)",
                     (dep_id, adv_id, eco, pkg, opened, fix_by, closed))

    if not stage1:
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
            conn.execute("INSERT INTO freezes(deployment_id,from_day,until_day,day_set) VALUES(?,?,?,?)", (dep_id, fr, until, day))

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
    reject_extra(body, {"ecosystem", "package", "version", "day"})
    require_fields(body, {"package", "version", "day"})
    ecosystem = parse_ecosystem_optional(body)
    package = parse_name(body["package"], "package")
    version = parse_version(body["version"], ecosystem, "version")
    day = parse_day(body["day"], "day")
    _check_stale(conn, day)
    if _release_exists_same(conn, ecosystem, package, version):
        raise err(409, "already_released", "release already exists")
    conn.execute("INSERT INTO releases(ecosystem, package, version, day) VALUES(?,?,?,?)", (ecosystem, package, version, day))
    _accept_day(conn, day)
    return 201, {"release": {"ecosystem": ecosystem, "package": package, "version": version, "day": day}}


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
    reject_extra(body, {"day"})
    require_fields(body, {"day"})
    day = parse_day(body["day"], "day")
    _check_stale(conn, day)
    row = conn.execute(
        "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
        (advisory_id,),
    ).fetchone()
    if row is None:
        raise err(404, "not_found", "advisory not found")
    if row["exploited_day"] is not None:
        raise err(409, "already_exploited", "advisory already exploited")
    conn.execute("UPDATE advisories SET exploited_day=? WHERE advisory_id=?", (day, advisory_id))
    row2 = conn.execute(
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


def get_deployment(conn, deployment_id: str) -> dict[str, Any]:
    dep = get_deployment_row(conn, deployment_id)
    if dep is None:
        raise err(404, "not_found", "deployment not found")
    pkgs = conn.execute(
        "SELECT ecosystem, package, version FROM deployment_packages WHERE deployment_id=? ORDER BY ecosystem ASC, package ASC",
        (dep["deployment_id"],),
    ).fetchall()
    dep["packages"] = [{"ecosystem": p["ecosystem"], "package": p["package"], "version": p["version"]} for p in pkgs]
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
    # team only own
    if caller["role"] == "team" and dep["team_id"] != caller["team_id"]:
        raise err(404, "not_found", "deployment not found")
    conn.execute("INSERT INTO freezes(deployment_id, from_day, until_day, day_set) VALUES(?,?,?,?)", (deployment_id, fr, until, day))
    _accept_day(conn, day)
    return 201, {"freeze": {"deployment_id": deployment_id, "from": fr, "until": until, "day": day}}


# ---------- exposures listing ----------

def list_exposures(conn, caller: dict[str, Any], deployment_id: str | None, ecosystem: str | None, limit: int, after: tuple[str, str] | None) -> tuple[list[dict[str, Any]], bool]:
    max_day = get_max_day(conn)
    params: list[Any] = []
    where = ["e.closed_day IS NULL"]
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
        "SELECT e.deployment_id, e.advisory_id, e.ecosystem, e.package, e.opened_day, e.fix_by, e.closed_day "
        "FROM exposures e JOIN deployments d ON d.deployment_id = e.deployment_id "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY e.deployment_id ASC, e.advisory_id ASC "
        "LIMIT ?"
    )
    params.append(limit + 1)
    rows = conn.execute(sql, tuple(params)).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    items = []
    for r in rows:
        pkg_row = conn.execute(
            "SELECT version FROM deployment_packages WHERE deployment_id=? AND ecosystem=? AND package=?",
            (r["deployment_id"], r["ecosystem"], r["package"]),
        ).fetchone()
        version = pkg_row["version"] if pkg_row else ""
        adv_row = conn.execute(
            "SELECT exploited_day FROM advisories WHERE advisory_id=?",
            (r["advisory_id"],),
        ).fetchone()
        exploited = bool(adv_row is not None and adv_row["exploited_day"] is not None)
        fix_by = int(r["fix_by"])
        overdue = max_day > fix_by
        items.append({
            "deployment_id": r["deployment_id"],
            "advisory_id": r["advisory_id"],
            "ecosystem": r["ecosystem"],
            "package": r["package"],
            "version": version,
            "opened_day": int(r["opened_day"]),
            "fix_by": fix_by,
            "exploited": exploited,
            "overdue": overdue,
        })
    return items, has_more


# ---------- plans ----------

def _advisory_closes(ecosystem: str, advisory_ranges: list[dict[str, Any]], version: str) -> bool:
    # closes exposure when ranges do not contain the version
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


def _plan_slots_used(upgrades: list[dict[str, Any]]) -> int:
    slots = 0
    seen_groups: list[tuple[str, str, str]] = []
    for u in upgrades:
        eco = u["ecosystem"]
        if eco == "plain":
            slots += 1
        else:
            found = False
            for geco, gpkg, gver in seen_groups:
                if geco == eco and gpkg == u["package"] and version_eq(eco, gver, u["version"]):
                    found = True
                    break
            if not found:
                seen_groups.append((eco, u["package"], u["version"]))
                slots += 1
    return slots


def _can_add_upgrade(plan_upgrades: list[dict[str, Any]], deployment_id: str, ecosystem: str, package: str, version: str, slots_limit: int) -> bool:
    # at most one upgrade per deployment and package
    for u in plan_upgrades:
        if u["deployment_id"] == deployment_id and u["ecosystem"] == ecosystem and u["package"] == package:
            return False
    candidate = list(plan_upgrades) + [{"deployment_id": deployment_id, "ecosystem": ecosystem, "package": package, "version": version}]
    return _plan_slots_used(candidate) <= slots_limit


def create_plan(conn, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"day", "slots"})
    require_fields(body, {"day", "slots"})
    day = parse_day(body["day"], "day")
    slots = parse_slots(body["slots"])
    _check_stale(conn, day)
    existing = conn.execute("SELECT day FROM plans WHERE day=?", (day,)).fetchone()
    if existing:
        raise err(409, "already_planned", "plan already exists for day")

    dep_rows = conn.execute(
        "SELECT deployment_id, team_id, criticality, windows_json FROM deployments"
    ).fetchall()
    candidates = []
    for dep in dep_rows:
        dep_id = dep["deployment_id"]
        if _is_frozen(conn, dep_id, day):
            continue
        windows = jload(dep["windows_json"])
        if day % 7 not in windows:
            continue
        criticality = int(dep["criticality"])
        exp_rows = conn.execute(
            "SELECT advisory_id, ecosystem, package, opened_day, fix_by FROM exposures WHERE deployment_id=? AND closed_day IS NULL",
            (dep_id,),
        ).fetchall()
        for ex in exp_rows:
            eco = ex["ecosystem"]
            pkg = ex["package"]
            pkg_row = conn.execute("SELECT version FROM deployment_packages WHERE deployment_id=? AND ecosystem=? AND package=?", (dep_id, eco, pkg)).fetchone()
            if pkg_row is None:
                continue
            running_ver = pkg_row["version"]
            adv_row = conn.execute(
                "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
                (ex["advisory_id"],),
            ).fetchone()
            if adv_row is None:
                continue
            advisory = load_advisory_row(adv_row)
            ranges = advisory["ranges"]
            rel_rows = conn.execute("SELECT version FROM releases WHERE ecosystem=? AND package=?", (eco, pkg)).fetchall()
            rel_versions = [r["version"] for r in rel_rows]
            # feasible closing versions: released, not yanked, newer than running, closes exposure
            feasible = []
            for v in rel_versions:
                if not version_gt(eco, v, running_ver):
                    continue
                if _is_yanked(conn, eco, pkg, v):
                    continue
                if _advisory_closes(eco, ranges, v):
                    feasible.append(v)
            if not feasible:
                continue
            # oldest by eco order
            feasible.sort(key=lambda x: _version_sort_key(eco, x))
            chosen_ver = feasible[0]
            weight = compute_weight(criticality, advisory["severity"], advisory["exploited_day"], day, int(ex["fix_by"]))
            candidates.append({
                "weight": weight,
                "deployment_id": dep_id,
                "advisory_id": ex["advisory_id"],
                "ecosystem": eco,
                "package": pkg,
                "version": chosen_ver,
                "feasible_versions": feasible,  # sorted oldest first
            })

    candidates.sort(key=lambda c: (-c["weight"], c["deployment_id"], c["advisory_id"]))
    upgrades: list[dict[str, Any]] = []
    for c in candidates:
        # skip if already has upgrade for dep+eco+pkg
        if any(u["deployment_id"] == c["deployment_id"] and u["ecosystem"] == c["ecosystem"] and u["package"] == c["package"] for u in upgrades):
            continue
        picked = None
        for v in c["feasible_versions"]:
            # but need to consider that for wren/heron/crane, using same-version group might share slot; use same raw as existing group member if same-version
            # normalize version to existing group raw if same-version present
            v_use = _normalize_target_version_for_plan(upgrades, c["ecosystem"], c["package"], v)
            if _can_add_upgrade(upgrades, c["deployment_id"], c["ecosystem"], c["package"], v_use, slots):
                picked = v_use
                break
        if picked is None:
            continue
        upgrades.append({"deployment_id": c["deployment_id"], "ecosystem": c["ecosystem"], "package": c["package"], "version": picked})
        # no break on slots; maybe can still fit shared-slot upgrades

    conn.execute("INSERT INTO plans(day, slots, upgrades_json) VALUES(?,?,?)", (day, slots, jdump(upgrades)))
    _accept_day(conn, day)
    return 201, {"plan": {"day": day, "slots": slots, "upgrades": upgrades}}


def _version_sort_key(ecosystem: str, v: str):
    # produce a sortable key by comparing via functools.cmp_to_key equivalent
    return _CmpKey(ecosystem, v)


class _CmpKey:
    def __init__(self, ecosystem: str, v: str):
        self.ecosystem = ecosystem
        self.v = v
    def __lt__(self, other):
        return compare_versions(self.ecosystem, self.v, other.v) < 0
    def __gt__(self, other):
        return compare_versions(self.ecosystem, self.v, other.v) > 0
    def __eq__(self, other):
        return compare_versions(self.ecosystem, self.v, other.v) == 0
    def __le__(self, other):
        return compare_versions(self.ecosystem, self.v, other.v) <= 0
    def __ge__(self, other):
        return compare_versions(self.ecosystem, self.v, other.v) >= 0


def _normalize_target_version_for_plan(upgrades: list[dict[str, Any]], ecosystem: str, package: str, version: str) -> str:
    if ecosystem == "plain":
        return version
    for u in upgrades:
        if u["ecosystem"] == ecosystem and u["package"] == package and version_eq(ecosystem, u["version"], version):
            return u["version"]
    return version


# ---------- summary ----------

def get_summary(conn) -> dict[str, Any]:
    max_day = get_max_day(conn)
    open_rows = conn.execute(
        "SELECT e.deployment_id, e.advisory_id, e.ecosystem, e.package, e.fix_by, d.criticality, a.severity, a.exploited_day "
        "FROM exposures e "
        "JOIN deployments d ON d.deployment_id = e.deployment_id "
        "JOIN advisories a ON a.advisory_id = e.advisory_id "
        "WHERE e.closed_day IS NULL"
    ).fetchall()
    open_exposures = len(open_rows)
    overdue = 0
    exploited_open = 0
    risk = 0
    for r in open_rows:
        fix_by = int(r["fix_by"])
        exploited_day = int(r["exploited_day"]) if r["exploited_day"] is not None else None
        is_overdue = max_day > fix_by
        if is_overdue:
            overdue += 1
        if exploited_day is not None:
            exploited_open += 1
        risk += compute_weight(int(r["criticality"]), int(r["severity"]), exploited_day, max_day, fix_by)
    return {
        "day": max_day,
        "open_exposures": open_exposures,
        "overdue": overdue,
        "exploited_open": exploited_open,
        "risk": risk,
    }
