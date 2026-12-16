from typing import Any

from .db import get_max_day, jdump, jload, set_max_day
from .exposure import (
    advisory_matches_version,
    compute_weight,
    fix_by_for,
    load_advisory_row,
    load_deployment,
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
    version_gt,
    version_tuple,
)


def _check_stale(conn, day: int) -> None:
    if day < get_max_day(conn):
        raise err(409, "stale_time", "day is stale")


def _accept_day(conn, day: int) -> None:
    set_max_day(conn, day)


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
    seen_tokens: set[str] = {feed_token, scanner_token, ops_token}
    if len(seen_tokens) != 3:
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
        if token in seen_tokens:
            # token may conflict with others; check carefully
            pass
        if token in seen_tokens and not (token == feed_token or token == scanner_token or token == ops_token and token not in [x["token"] for x in parsed_teams]):
            # easier: track all
            pass
        seen_team_ids.add(team_id)
        parsed_teams.append({"team_id": team_id, "token": token})

    # validate token uniqueness across all
    all_tokens = [feed_token, scanner_token, ops_token] + [t["token"] for t in parsed_teams]
    if len(set(all_tokens)) != len(all_tokens):
        raise err(422, "validation_failed", "tokens must be unique")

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

    # clear all
    for table in ["idempotency", "exposures", "plans", "advisories", "releases", "deployment_packages", "deployments", "tokens", "token_history", "teams", "meta"]:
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
    # feed/scanner/ops
    conn.execute("INSERT INTO tokens(token, role, team_id, caller_scope, active) VALUES(?, 'feed', NULL, 'feed', 1)", (feed_token,))
    conn.execute("INSERT INTO tokens(token, role, team_id, caller_scope, active) VALUES(?, 'scanner', NULL, 'scanner', 1)", (scanner_token,))
    conn.execute("INSERT INTO tokens(token, role, team_id, caller_scope, active) VALUES(?, 'ops', NULL, 'ops', 1)", (ops_token,))
    for tok in [feed_token, scanner_token, ops_token]:
        conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (tok,))


def export_state(conn) -> dict[str, Any]:
    def rows(sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]

    teams = rows("SELECT team_id, token FROM teams ORDER BY team_id")
    # but team token in teams table is original? we need current tokens; teams table stores current per reset? easier store current in tokens
    # better export based on tokens table
    team_tokens = rows("SELECT team_id, token FROM tokens WHERE role='team' AND active=1 ORDER BY team_id")
    feed = conn.execute("SELECT token FROM tokens WHERE role='feed' AND active=1").fetchone()
    scanner = conn.execute("SELECT token FROM tokens WHERE role='scanner' AND active=1").fetchone()
    ops = conn.execute("SELECT token FROM tokens WHERE role='ops' AND active=1").fetchone()
    deployments = []
    for d in rows("SELECT deployment_id, team_id, criticality, windows_json, last_scan_day FROM deployments ORDER BY deployment_id"):
        pkgs = rows("SELECT package, version FROM deployment_packages WHERE deployment_id=? ORDER BY package", (d["deployment_id"],))
        deployments.append({
            "deployment_id": d["deployment_id"],
            "team_id": d["team_id"],
            "criticality": d["criticality"],
            "windows": jload(d["windows_json"]),
            "last_scan_day": d["last_scan_day"],
            "packages": pkgs,
        })
    releases = rows("SELECT package, version, day FROM releases ORDER BY package, version")
    advisories = []
    for a in rows("SELECT advisory_id, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories ORDER BY advisory_id"):
        advisories.append({
            "advisory_id": a["advisory_id"], "package": a["package"], "ranges": jload(a["ranges_json"]),
            "severity": a["severity"], "likelihood": a["likelihood"], "published_day": a["published_day"], "exploited_day": a["exploited_day"],
        })
    plans = []
    for p in rows("SELECT day, slots, upgrades_json FROM plans ORDER BY day"):
        plans.append({"day": p["day"], "slots": p["slots"], "upgrades": jload(p["upgrades_json"])})
    exposures = rows("SELECT deployment_id, advisory_id, package, opened_day, fix_by, closed_day FROM exposures ORDER BY id")
    idempo = rows("SELECT caller_scope, idem_key, path, body_hash, status, response_json FROM idempotency ORDER BY caller_scope, idem_key")
    for r in idempo:
        r["response"] = jload(r.pop("response_json"))
    token_history = [r["token"] for r in rows("SELECT token FROM token_history ORDER BY token")]
    active_tokens = rows("SELECT token, role, team_id, caller_scope, active FROM tokens ORDER BY caller_scope")
    return {
        "format": "exposure-stage1",
        "version": 1,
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
        "idempotency": idempo,
        "token_history": token_history,
        "active_tokens": active_tokens,
    }


def import_state(conn, body: dict[str, Any]) -> None:
    if not isinstance(body, dict):
        raise err(422, "validation_failed", "import document must be object")
    if body.get("format") != "exposure-stage1" or body.get("version") != 1:
        raise err(422, "validation_failed", "unsupported import format")
    # basic structural validation
    required = {"format","version","max_day","teams","feed_token","scanner_token","ops_token","deployments","releases","advisories","plans","exposures","idempotency","token_history","active_tokens"}
    reject_extra(body, required)
    require_fields(body, required)
    if not is_int(body["max_day"]) or body["max_day"] < 0:
        raise err(422, "validation_failed", "max_day invalid")
    # validate shape lightly but strictly enough
    for k in ["teams","deployments","releases","advisories","plans","exposures","idempotency","token_history","active_tokens"]:
        if not isinstance(body[k], list):
            raise err(422, "validation_failed", f"{k} must be list")
    for k in ["feed_token","scanner_token","ops_token"]:
        if not is_str(body[k]) or not body[k]:
            raise err(422, "validation_failed", f"{k} invalid")

    # wipe and restore
    for table in ["idempotency", "exposures", "plans", "advisories", "releases", "deployment_packages", "deployments", "tokens", "token_history", "teams", "meta"]:
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT INTO meta(key,value) VALUES('max_day',?)", (str(body["max_day"]),))

    # teams/tokens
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

    seen_active = set()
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
        if token in seen_active:
            # token primary key
            pass
        conn.execute("INSERT OR REPLACE INTO tokens(token, role, team_id, caller_scope, active) VALUES(?,?,?,?,?)",
                     (token, role, team_id, caller_scope, active))
        seen_active.add(token)

    # deployments
    seen_deps = set()
    for d in body["deployments"]:
        do = expect_object(d, "deployments[]")
        reject_extra(do, {"deployment_id","team_id","criticality","windows","last_scan_day","packages"}, "deployments[]")
        require_fields(do, {"deployment_id","team_id","criticality","windows","last_scan_day","packages"}, "deployments[]")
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
            reject_extra(po, {"package","version"}, "package entry")
            require_fields(po, {"package","version"}, "package entry")
            pkg = parse_name(po["package"], "package")
            ver = parse_version(po["version"], "version")
            if pkg in seen_pkg:
                raise err(422, "validation_failed", "duplicate package in deployment")
            seen_pkg.add(pkg)
            conn.execute("INSERT INTO deployment_packages(deployment_id,package,version) VALUES(?,?,?)", (dep_id, pkg, ver))

    # releases
    for r in body["releases"]:
        ro = expect_object(r, "release")
        reject_extra(ro, {"package","version","day"}, "release")
        require_fields(ro, {"package","version","day"}, "release")
        pkg = parse_name(ro["package"], "package")
        ver = parse_version(ro["version"], "version")
        day = parse_day(ro["day"], "day")
        conn.execute("INSERT INTO releases(package,version,day) VALUES(?,?,?)", (pkg, ver, day))

    # advisories
    for a in body["advisories"]:
        ao = expect_object(a, "advisory")
        reject_extra(ao, {"advisory_id","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
        require_fields(ao, {"advisory_id","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
        aid = parse_id(ao["advisory_id"], "advisory_id")
        pkg = parse_name(ao["package"], "package")
        ranges = parse_ranges(ao["ranges"])
        sev = parse_severity(ao["severity"])
        like = parse_likelihood(ao["likelihood"])
        pub = parse_day(ao["published_day"], "published_day")
        exd = ao["exploited_day"]
        if exd is not None:
            exd = parse_day(exd, "exploited_day")
        conn.execute("INSERT INTO advisories(advisory_id,package,ranges_json,severity,likelihood,published_day,exploited_day) VALUES(?,?,?,?,?,?,?)",
                     (aid, pkg, jdump(ranges), sev, like, pub, exd))

    # plans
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
            reject_extra(uo, {"deployment_id","package","version"}, "upgrade")
            require_fields(uo, {"deployment_id","package","version"}, "upgrade")
            norm_up.append({"deployment_id": parse_id(uo["deployment_id"], "upgrade.deployment_id"),
                            "package": parse_name(uo["package"], "upgrade.package"),
                            "version": parse_version(uo["version"], "upgrade.version")})
        conn.execute("INSERT INTO plans(day,slots,upgrades_json) VALUES(?,?,?)", (day, slots, jdump(norm_up)))

    # exposures
    for e in body["exposures"]:
        eo = expect_object(e, "exposure")
        reject_extra(eo, {"deployment_id","advisory_id","package","opened_day","fix_by","closed_day"}, "exposure")
        require_fields(eo, {"deployment_id","advisory_id","package","opened_day","fix_by","closed_day"}, "exposure")
        dep_id = parse_id(eo["deployment_id"], "deployment_id")
        adv_id = parse_id(eo["advisory_id"], "advisory_id")
        pkg = parse_name(eo["package"], "package")
        opened = parse_day(eo["opened_day"], "opened_day")
        fix_by = parse_day(eo["fix_by"], "fix_by")
        closed = eo["closed_day"]
        if closed is not None:
            closed = parse_day(closed, "closed_day")
        conn.execute("INSERT INTO exposures(deployment_id,advisory_id,package,opened_day,fix_by,closed_day) VALUES(?,?,?,?,?,?)",
                     (dep_id, adv_id, pkg, opened, fix_by, closed))

    # idempotency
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
    # selector is exactly one of role/feed/scanner/ops or team_id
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

    # token must not have ever been held
    hist = conn.execute("SELECT token FROM token_history WHERE token=?", (token,)).fetchone()
    if hist is not None:
        raise err(409, "token_taken", "token already held")

    # deactivate old token for this caller scope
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
    reject_extra(body, {"package", "version", "day"})
    require_fields(body, {"package", "version", "day"})
    package = parse_name(body["package"], "package")
    version = parse_version(body["version"], "version")
    day = parse_day(body["day"], "day")
    _check_stale(conn, day)
    exists = conn.execute("SELECT 1 FROM releases WHERE package=? AND version=?", (package, version)).fetchone()
    if exists:
        raise err(409, "already_released", "release already exists")
    conn.execute("INSERT INTO releases(package, version, day) VALUES(?,?,?)", (package, version, day))
    _accept_day(conn, day)
    return 201, {"release": {"package": package, "version": version, "day": day}}


# ---------- advisories ----------

def ensure_advisory_exists(conn, advisory_id: str) -> None:
    aid = parse_id(advisory_id, "advisory_id")
    row = conn.execute("SELECT advisory_id FROM advisories WHERE advisory_id=?", (aid,)).fetchone()
    if row is None:
        raise err(404, "not_found", "advisory not found")


def _advisory_obj(row) -> dict[str, Any]:
    return {
        "advisory_id": row["advisory_id"],
        "package": row["package"],
        "ranges": jload(row["ranges_json"]),
        "severity": int(row["severity"]),
        "likelihood": int(row["likelihood"]),
        "published_day": int(row["published_day"]),
        "exploited_day": int(row["exploited_day"]) if row["exploited_day"] is not None else None,
    }


def create_advisory(conn, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"})
    require_fields(body, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"})
    advisory_id = parse_id(body["advisory_id"], "advisory_id")
    package = parse_name(body["package"], "package")
    ranges = parse_ranges(body["ranges"])
    severity = parse_severity(body["severity"])
    likelihood = parse_likelihood(body["likelihood"])
    day = parse_day(body["day"], "day")
    _check_stale(conn, day)
    exists = conn.execute("SELECT 1 FROM advisories WHERE advisory_id=?", (advisory_id,)).fetchone()
    if exists:
        raise err(409, "already_exists", "advisory already exists")
    conn.execute(
        "INSERT INTO advisories(advisory_id, package, ranges_json, severity, likelihood, published_day, exploited_day) VALUES(?,?,?,?,?,?,NULL)",
        (advisory_id, package, jdump(ranges), severity, likelihood, day),
    )
    advisory = {
        "advisory_id": advisory_id,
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
        "SELECT advisory_id, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
        (advisory_id,),
    ).fetchone()
    if row is None:
        raise err(404, "not_found", "advisory not found")
    if row["exploited_day"] is not None:
        raise err(409, "already_exploited", "advisory already exploited")
    conn.execute("UPDATE advisories SET exploited_day=? WHERE advisory_id=?", (day, advisory_id))
    row2 = conn.execute(
        "SELECT advisory_id, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
        (advisory_id,),
    ).fetchone()
    _accept_day(conn, day)
    return 200, {"advisory": _advisory_obj(row2)}


def get_advisory(conn, advisory_id: str) -> dict[str, Any]:
    aid = parse_id(advisory_id, "advisory_id")
    row = conn.execute(
        "SELECT advisory_id, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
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
        "SELECT package, version FROM deployment_packages WHERE deployment_id=? ORDER BY package ASC",
        (dep["deployment_id"],),
    ).fetchall()
    dep["packages"] = [{"package": p["package"], "version": p["version"]} for p in pkgs]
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
        reject_extra(po, {"package", "version"}, f"packages[{i}]")
        require_fields(po, {"package", "version"}, f"packages[{i}]")
        pkg = parse_name(po["package"], f"packages[{i}].package")
        ver = parse_version(po["version"], f"packages[{i}].version")
        if pkg in seen:
            raise err(422, "validation_failed", "duplicate package in scan")
        seen.add(pkg)
        parsed.append((pkg, ver))
    _check_stale(conn, day)
    # ensure all releases exist
    for pkg, ver in parsed:
        rel = conn.execute("SELECT 1 FROM releases WHERE package=? AND version=?", (pkg, ver)).fetchone()
        if rel is None:
            raise err(409, "unknown_release", f"release not found: {pkg}@{ver}")
    # replace packages
    conn.execute("DELETE FROM deployment_packages WHERE deployment_id=?", (deployment_id,))
    for pkg, ver in parsed:
        conn.execute("INSERT INTO deployment_packages(deployment_id, package, version) VALUES(?,?,?)", (deployment_id, pkg, ver))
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

# ---------- exposures listing ----------

def list_exposures(conn, caller: dict[str, Any], deployment_id: str | None, limit: int, after: tuple[str, str] | None) -> tuple[list[dict[str, Any]], bool]:
    max_day = get_max_day(conn)
    params: list[Any] = []
    where = ["e.closed_day IS NULL"]
    if caller["role"] == "team":
        where.append("d.team_id = ?")
        params.append(caller["team_id"])
    if deployment_id is not None:
        where.append("e.deployment_id = ?")
        params.append(deployment_id)
    if after is not None:
        dep_a, adv_a = after
        where.append("(e.deployment_id > ? OR (e.deployment_id = ? AND e.advisory_id > ?))")
        params.extend([dep_a, dep_a, adv_a])
    sql = (
        "SELECT e.deployment_id, e.advisory_id, e.package, e.opened_day, e.fix_by, e.closed_day "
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
            "SELECT version FROM deployment_packages WHERE deployment_id=? AND package=?",
            (r["deployment_id"], r["package"]),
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
            "package": r["package"],
            "version": version,
            "opened_day": int(r["opened_day"]),
            "fix_by": fix_by,
            "exploited": exploited,
            "overdue": overdue,
        })
    return items, has_more


# ---------- plans ----------

def _advisory_closes(advisory_ranges: list[dict[str, Any]], version: str) -> bool:
    # closes exposure when ranges do not contain the version
    for rng in advisory_ranges:
        introduced = rng.get("introduced")
        fixed = rng.get("fixed")
        vt = version_tuple(version)
        inside = True
        if introduced is not None and vt < version_tuple(introduced):
            inside = False
        if fixed is not None and vt >= version_tuple(fixed):
            inside = False
        if inside:
            return False
    return True


def create_plan(conn, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"day", "slots"})
    require_fields(body, {"day", "slots"})
    day = parse_day(body["day"], "day")
    slots = parse_slots(body["slots"])
    _check_stale(conn, day)
    existing = conn.execute("SELECT day FROM plans WHERE day=?", (day,)).fetchone()
    if existing:
        raise err(409, "already_planned", "plan already exists for day")

    # gather open exposures on deployments whose windows include plan day
    dep_rows = conn.execute(
        "SELECT deployment_id, team_id, criticality, windows_json FROM deployments"
    ).fetchall()
    candidates = []
    for dep in dep_rows:
        windows = jload(dep["windows_json"])
        if day % 7 not in windows:
            continue
        dep_id = dep["deployment_id"]
        criticality = int(dep["criticality"])
        exp_rows = conn.execute(
            "SELECT advisory_id, package, opened_day, fix_by FROM exposures WHERE deployment_id=? AND closed_day IS NULL",
            (dep_id,),
        ).fetchall()
        for ex in exp_rows:
            pkg = ex["package"]
            pkg_row = conn.execute("SELECT version FROM deployment_packages WHERE deployment_id=? AND package=?", (dep_id, pkg)).fetchone()
            if pkg_row is None:
                continue
            running_ver = pkg_row["version"]
            adv_row = conn.execute(
                "SELECT advisory_id, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
                (ex["advisory_id"],),
            ).fetchone()
            if adv_row is None:
                continue
            advisory = load_advisory_row(adv_row)
            ranges = advisory["ranges"]
            # find if some released version newer than running would close this exposure
            rel_rows = conn.execute("SELECT version FROM releases WHERE package=? ORDER BY version ASC", (pkg,)).fetchall()
            # choose oldest released version newer than running that lies outside every range of THAT advisory
            chosen_ver = None
            # Need to sort releases by version tuple ascending
            rel_versions = sorted([r["version"] for r in rel_rows], key=version_tuple)
            for v in rel_versions:
                if not version_gt(v, running_ver):
                    continue
                if _advisory_closes(ranges, v):
                    chosen_ver = v
                    break
            if chosen_ver is None:
                continue
            weight = compute_weight(criticality, advisory["severity"], advisory["exploited_day"], day, int(ex["fix_by"]))
            candidates.append({
                "weight": weight,
                "deployment_id": dep_id,
                "advisory_id": ex["advisory_id"],
                "package": pkg,
                "version": chosen_ver,
            })

    # rank
    candidates.sort(key=lambda c: (-c["weight"], c["deployment_id"], c["advisory_id"]))
    upgrades = []
    used = set()
    for c in candidates:
        key = (c["deployment_id"], c["package"])
        if key in used:
            continue
        upgrades.append({"deployment_id": c["deployment_id"], "package": c["package"], "version": c["version"]})
        used.add(key)
        if len(upgrades) >= slots:
            break

    conn.execute("INSERT INTO plans(day, slots, upgrades_json) VALUES(?,?,?)", (day, slots, jdump(upgrades)))
    _accept_day(conn, day)
    return 201, {"plan": {"day": day, "slots": slots, "upgrades": upgrades}}


# ---------- summary ----------

def get_summary(conn) -> dict[str, Any]:
    max_day = get_max_day(conn)
    open_rows = conn.execute(
        "SELECT e.deployment_id, e.advisory_id, e.package, e.fix_by, d.criticality, a.severity, a.exploited_day "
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
