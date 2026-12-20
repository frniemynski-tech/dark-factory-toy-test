from __future__ import annotations
from typing import Any

from .db import get_as_of_floor, get_import_floor_day, get_max_day, jdump, jload, set_as_of_floor, set_import_floor_day, set_max_day
from .exposure import (
    compute_weight,
    exposure_is_open_for,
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
from . import stage4_engine


def _check_stale(conn, day: int) -> None:
    if day < get_max_day(conn):
        raise err(409, "stale_time", "day is stale")


def _check_scan_stale(conn, day: int) -> None:
    stage4_engine.check_scan_stale(conn, day)


def _accept_day(conn, day: int) -> None:
    set_max_day(conn, day)


def _record_event(conn, day: int, kind: str, path: str, payload: dict[str, Any]) -> int:
    return stage4_engine.record_event(conn, day, kind, path, payload)


def _has_open_exposure(conn, deployment_id: str, advisory_id: str) -> bool:
    row = conn.execute(
        "SELECT id FROM exposures WHERE deployment_id=? AND advisory_id=? AND closed_day IS NULL",
        (deployment_id, advisory_id),
    ).fetchone()
    return row is not None


def _check_as_of(conn, as_of: int | None) -> int | None:
    if as_of is None:
        return None
    if as_of < 0 or as_of > get_max_day(conn):
        raise err(422, "validation_failed", "as_of must be from 0 to the highest accepted day")
    floor = get_as_of_floor(conn)
    if as_of < floor:
        raise err(409, "stale_time", "as_of is before floor")
    return as_of


def _severity_as_of(conn, advisory_id: str, read_day: int) -> int:
    # Return the advisory severity as of read_day.
    # 1) Prefer the most recent amendment with a severity <= read_day.
    rows = conn.execute(
        "SELECT payload_json, day FROM request_events WHERE kind='advisory_amend' AND path=? AND day <= ? ORDER BY day DESC, seq DESC",
        (f"/advisories/{advisory_id}/amendments", read_day),
    ).fetchall()
    for ar in rows:
        payload = jload(ar["payload_json"] or "{}")
        sev_candidate = None
        if "severity" in payload:
            sev_candidate = payload.get("severity")
        elif isinstance(payload.get("advisory"), dict) and "severity" in payload.get("advisory"):
            sev_candidate = payload["advisory"]["severity"]
        if sev_candidate is not None:
            try:
                return int(str(sev_candidate))
            except Exception:
                try:
                    return int(sev_candidate)
                except Exception:
                    return 0
    # 2) No amendment <= read_day with severity: look for the first future amendment that carries prev_severity
    future_rows = conn.execute(
        "SELECT payload_json, day FROM request_events WHERE kind='advisory_amend' AND path=? AND day > ? ORDER BY day ASC, seq ASC",
        (f"/advisories/{advisory_id}/amendments", read_day),
    ).fetchall()
    for fr in future_rows:
        payload = jload(fr["payload_json"] or "{}")
        if "prev_severity" in payload:
            try:
                return int(str(payload["prev_severity"]))
            except Exception:
                try:
                    return int(payload["prev_severity"])
                except Exception:
                    return 0
    # 3) Fallback to the current advisories table severity (no amendments exist)
    adv_sev_row = conn.execute("SELECT severity FROM advisories WHERE advisory_id=?", (advisory_id,)).fetchone()
    return int(adv_sev_row["severity"]) if adv_sev_row is not None else 0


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


def _latest_scan_at(conn, deployment_id: str, as_of: int, known: int | None = None) -> dict[str, Any] | None:
    if known is not None:
        cutoff = stage4_engine.get_known_cutoff_seq(conn, known)
        if cutoff is not None:
            scan_path = f"/deployments/{deployment_id}/scans"
            ev = conn.execute(
                "SELECT day, payload_json FROM request_events WHERE kind='scan' AND path=? AND day <= ? AND seq < ? ORDER BY day DESC, seq DESC LIMIT 1",
                (scan_path, as_of, cutoff),
            ).fetchone()
            if ev is not None:
                pl = jload(ev["payload_json"])
                return {"day": int(ev["day"]), "packages": pl.get("packages", [])}
            late_ev = conn.execute(
                "SELECT 1 FROM request_events WHERE kind='scan' AND path=? AND day <= ? AND seq >= ? LIMIT 1",
                (scan_path, as_of, cutoff),
            ).fetchone()
            if late_ev is not None:
                return None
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

    for table in ["idempotency", "exposures", "plans", "advisories", "releases", "deployment_packages", "deployments", "tokens", "token_history", "teams", "meta", "yanks", "freezes", "deployment_scans", "deployment_changes", "request_events", "acceptances"]:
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
    releases = []
    for r in rows("SELECT ecosystem, package, version, day, requires_json FROM releases ORDER BY ecosystem, package, version"):
        releases.append({"ecosystem": r["ecosystem"], "package": r["package"], "version": r["version"], "day": r["day"], "requires": jload(r.get("requires_json") or "[]")})
    advisories = []
    for a in rows("SELECT * FROM advisories ORDER BY advisory_id"):
        advisories.append({
            "advisory_id": a["advisory_id"], "ecosystem": a["ecosystem"], "package": a["package"], "ranges": jload(a["ranges_json"]),
            "severity": a["severity"], "likelihood": a["likelihood"], "published_day": a["published_day"], "exploited_day": a["exploited_day"],
            "amended_day": a.get("amended_day"), "withdrawn_day": a.get("withdrawn_day"),
        })
    plans = []
    for p in rows("SELECT day, slots, upgrades_json FROM plans ORDER BY day"):
        plans.append({"day": p["day"], "slots": p["slots"], "upgrades": jload(p["upgrades_json"])})
    exposures = []
    for e in rows("SELECT deployment_id, advisory_id, ecosystem, package, opened_day, fix_by, closed_day, via_json FROM exposures ORDER BY id"):
        exposures.append({"deployment_id": e["deployment_id"], "advisory_id": e["advisory_id"], "ecosystem": e["ecosystem"], "package": e["package"], "opened_day": e["opened_day"], "fix_by": e["fix_by"], "closed_day": e["closed_day"], "via": jload(e.get("via_json") or "[]")})
    yanks = rows("SELECT ecosystem, package, version, day FROM yanks ORDER BY ecosystem, package, version")
    freezes = rows("SELECT deployment_id, from_day as \"from\", until_day as \"until\", day_set as day FROM freezes ORDER BY id")
    request_events = rows("SELECT seq, day, kind, path, payload_json FROM request_events ORDER BY seq")
    for ev in request_events:
        ev["payload"] = jload(ev.pop("payload_json"))
    acceptances = rows("SELECT id, deployment_id, advisory_id, from_day as \"from\", until_day as \"until\", day_set, acceptance_seq FROM acceptances ORDER BY id")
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
        "format": "exposure-stage4",
        "version": 4,
        "max_day": get_max_day(conn),
        "as_of_floor": get_as_of_floor(conn),
        "import_floor_day": get_import_floor_day(conn),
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
        "request_events": request_events,
        "acceptances": acceptances,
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
    elif fmt == "exposure-stage4" and ver == 4:
        mode = "stage4"
    else:
        raise err(422, "validation_failed", "unsupported import format")

    required = {"format","version","max_day","teams","feed_token","scanner_token","ops_token","deployments","releases","advisories","plans","exposures","idempotency","token_history","active_tokens"}
    optional = set()
    if mode != "stage1":
        required = required | {"yanks","freezes"}
    if mode == "stage3":
        required = required | {"as_of_floor"}
        optional = {"deployment_scans", "deployment_changes"}
    if mode == "stage4":
        required = required | {"as_of_floor", "import_floor_day"}
        optional = {"deployment_scans", "deployment_changes", "request_events", "acceptances"}
    reject_extra(body, required | optional)
    require_fields(body, required)
    if not is_int(body["max_day"]) or body["max_day"] < 0:
        raise err(422, "validation_failed", "max_day invalid")
    as_of_floor = 0
    import_floor_day = 0
    if mode in ("stage3", "stage4"):
        if not is_int(body["as_of_floor"]) or body["as_of_floor"] < 0:
            raise err(422, "validation_failed", "as_of_floor invalid")
        as_of_floor = int(body["as_of_floor"])
    else:
        as_of_floor = int(body["max_day"])
    if mode == "stage4":
        if not is_int(body["import_floor_day"]) or body["import_floor_day"] < 0:
            raise err(422, "validation_failed", "import_floor_day invalid")
        import_floor_day = int(body["import_floor_day"])
    elif mode == "stage3":
        import_floor_day = int(body["max_day"])
        as_of_floor = max(as_of_floor, import_floor_day)
    list_keys = ["teams","deployments","releases","advisories","plans","exposures","idempotency","token_history","active_tokens"] + ([] if mode == "stage1" else ["yanks","freezes"])
    if mode in ("stage3", "stage4"):
        for k in ["deployment_scans", "deployment_changes", "request_events", "acceptances"]:
            if k in body and not isinstance(body[k], list):
                raise err(422, "validation_failed", f"{k} must be list")
    for k in list_keys:
        if not isinstance(body[k], list):
            raise err(422, "validation_failed", f"{k} must be list")
    for k in ["feed_token","scanner_token","ops_token"]:
        if not is_str(body[k]) or not body[k]:
            raise err(422, "validation_failed", f"{k} invalid")

    for table in ["idempotency", "exposures", "plans", "advisories", "releases", "deployment_packages", "deployments", "tokens", "token_history", "teams", "meta", "yanks", "freezes", "deployment_scans", "deployment_changes", "request_events", "acceptances"]:
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT INTO meta(key,value) VALUES('max_day',?)", (str(body["max_day"]),))
    conn.execute("INSERT INTO meta(key,value) VALUES('as_of_floor',?)", (str(as_of_floor),))
    conn.execute("INSERT INTO meta(key,value) VALUES('import_floor_day',?)", (str(import_floor_day),))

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
            amended_day = None
            withdrawn_day = None
        elif mode in ("stage2", "stage3"):
            reject_extra(ao, {"advisory_id","ecosystem","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
            require_fields(ao, {"advisory_id","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
            eco = parse_ecosystem_optional(ao)
            amended_day = None
            withdrawn_day = None
        else:
            reject_extra(ao, {"advisory_id","ecosystem","package","ranges","severity","likelihood","published_day","exploited_day","amended_day","withdrawn_day"}, "advisory")
            require_fields(ao, {"advisory_id","package","ranges","severity","likelihood","published_day","exploited_day"}, "advisory")
            eco = parse_ecosystem_optional(ao)
            amended_day = ao.get("amended_day")
            withdrawn_day = ao.get("withdrawn_day")
            if amended_day is not None:
                amended_day = parse_day(amended_day, "amended_day")
            if withdrawn_day is not None:
                withdrawn_day = parse_day(withdrawn_day, "withdrawn_day")
        aid = parse_id(ao["advisory_id"], "advisory_id")
        pkg = parse_name(ao["package"], "package")
        ranges = parse_ranges(ao["ranges"], eco)
        sev = parse_severity(ao["severity"])
        like = parse_likelihood(ao["likelihood"])
        pub = parse_day(ao["published_day"], "published_day")
        exd = ao["exploited_day"]
        if exd is not None:
            exd = parse_day(exd, "exploited_day")
        conn.execute("INSERT INTO advisories(advisory_id,ecosystem,package,ranges_json,severity,likelihood,published_day,exploited_day,amended_day,withdrawn_day) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (aid, eco, pkg, jdump(ranges), sev, like, pub, exd, amended_day, withdrawn_day))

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

    for ev in body.get("request_events", []):
        eo = expect_object(ev, "request_events[]")
        reject_extra(eo, {"seq", "day", "kind", "path", "payload"}, "request_events[]")
        require_fields(eo, {"seq", "day", "kind", "path", "payload"}, "request_events[]")
        seq = parse_day(eo["seq"], "request_events.seq")
        ev_day = parse_day(eo["day"], "request_events.day")
        kind = parse_nonempty_str(eo["kind"], "request_events.kind")
        path = parse_nonempty_str(eo["path"], "request_events.path")
        payload = expect_object(eo["payload"], "request_events.payload")
        conn.execute("INSERT INTO request_events(seq,day,kind,path,payload_json) VALUES(?,?,?,?,?)", (seq, ev_day, kind, path, jdump(payload)))

    for ac in body.get("acceptances", []):
        ao = expect_object(ac, "acceptances[]")
        reject_extra(ao, {"id", "deployment_id", "advisory_id", "from", "until", "day_set", "acceptance_seq"}, "acceptances[]")
        require_fields(ao, {"deployment_id", "advisory_id", "from", "until", "day_set", "acceptance_seq"}, "acceptances[]")
        dep_id = parse_id(ao["deployment_id"], "acceptance.deployment_id")
        adv_id = parse_id(ao["advisory_id"], "acceptance.advisory_id")
        fr = parse_day(ao["from"], "acceptance.from")
        until = parse_day(ao["until"], "acceptance.until")
        day_set = parse_day(ao["day_set"], "acceptance.day_set")
        aseq = parse_day(ao["acceptance_seq"], "acceptance.acceptance_seq")
        conn.execute("INSERT INTO acceptances(deployment_id,advisory_id,from_day,until_day,day_set,acceptance_seq) VALUES(?,?,?,?,?,?)", (dep_id, adv_id, fr, until, day_set, aseq))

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
    seq = _record_event(conn, day, "release", "/releases", {"ecosystem": ecosystem, "package": package, "version": version, "day": day, "requires": requires})
    conn.execute("INSERT INTO releases(ecosystem, package, version, day, requires_json, acceptance_seq) VALUES(?,?,?,?,?,?)", (ecosystem, package, version, day, jdump(requires), seq))
    _accept_day(conn, day)
    return 201, {"release": {"ecosystem": ecosystem, "package": package, "version": version, "day": day, "requires": requires}}


# ---------- advisories ----------

def ensure_advisory_exists(conn, advisory_id: str) -> None:
    aid = parse_id(advisory_id, "advisory_id")
    row = conn.execute("SELECT advisory_id FROM advisories WHERE advisory_id=?", (aid,)).fetchone()
    if row is None:
        raise err(404, "not_found", "advisory not found")


def _advisory_obj(row) -> dict[str, Any]:
    return stage4_engine.advisory_obj(row)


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
        "INSERT INTO advisories(advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day, amended_day, withdrawn_day) VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL)",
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
        "amended_day": None,
        "withdrawn_day": None,
    }
    open_exposures_for_new_advisory(conn, advisory, day)
    stage4_engine.record_event(conn, day, "advisory", "/advisories", {"advisory_id": advisory_id, "ecosystem": ecosystem, "package": package, "ranges": ranges, "severity": severity, "likelihood": likelihood, "day": day})
    _accept_day(conn, day)
    return 201, {"advisory": advisory}


def mark_exploited(conn, advisory_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return stage4_engine.mark_exploited(conn, advisory_id, body)


def get_advisory(conn, advisory_id: str) -> dict[str, Any]:
    aid = parse_id(advisory_id, "advisory_id")
    row = conn.execute("SELECT * FROM advisories WHERE advisory_id=?", (aid,)).fetchone()
    if row is None:
        raise err(404, "not_found", "advisory not found")
    return _advisory_obj(row)


def amend_advisory(conn, advisory_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return stage4_engine.amend_advisory(conn, advisory_id, body)


def withdraw_advisory(conn, advisory_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return stage4_engine.withdraw_advisory(conn, advisory_id, body)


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


def _deployment_packages_at(conn, deployment_id: str, as_of: int | None, known: int | None = None) -> list[dict[str, Any]]:
    if as_of is None:
        rows = conn.execute(
            "SELECT ecosystem, package, version FROM deployment_packages WHERE deployment_id=? ORDER BY ecosystem ASC, package ASC",
            (deployment_id,),
        ).fetchall()
        return [{"ecosystem": r["ecosystem"], "package": r["package"], "version": r["version"]} for r in rows]
    snap = _latest_scan_at(conn, deployment_id, as_of, known=known)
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
    _check_scan_stale(conn, day)
    for ecosystem, pkg, ver in parsed:
        if not _release_exists_same(conn, ecosystem, pkg, ver):
            raise err(409, "unknown_release", f"release not found: {ecosystem}/{pkg}@{ver}")

    pkg_snapshot = [{"ecosystem": e, "package": p, "version": v} for e, p, v in parsed]
    pkg_snapshot.sort(key=lambda x: (x["ecosystem"], x["package"]))
    _record_scan(conn, deployment_id, day, pkg_snapshot)

    row = conn.execute("SELECT last_scan_day FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
    cur_last = int(row["last_scan_day"]) if row is not None and row["last_scan_day"] is not None else None
    if cur_last is None or day >= cur_last:
        conn.execute("DELETE FROM deployment_packages WHERE deployment_id=?", (deployment_id,))
        for ecosystem, pkg, ver in parsed:
            conn.execute("INSERT INTO deployment_packages(deployment_id, ecosystem, package, version) VALUES(?,?,?,?)", (deployment_id, ecosystem, pkg, ver))
        conn.execute("UPDATE deployments SET last_scan_day=? WHERE deployment_id=?", (day, deployment_id))
        recompute_exposures_for_deployment(conn, deployment_id, day)
    else:
        # late scan: keep current packages but refresh current-view exposures
        recompute_exposures_for_deployment(conn, deployment_id, get_max_day(conn))

    stage4_engine.record_event(conn, day, "scan", f"/deployments/{deployment_id}/scans", {"deployment_id": deployment_id, "day": day, "packages": pkg_snapshot})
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
    _record_event(conn, day, "change", f"/deployments/{deployment_id}/changes", {"deployment_id": deployment_id, "day": day, **({k: v for k, v in body.items() if k != "day"})})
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
    seq = _record_event(conn, day, "yank", "/yanks", {"ecosystem": ecosystem, "package": package, "version": rel["version"], "day": day})
    conn.execute("INSERT INTO yanks(ecosystem, package, version, day, acceptance_seq) VALUES(?,?,?,?,?)", (ecosystem, package, rel["version"], day, seq))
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
    seq = _record_event(conn, day, "freeze", "/freezes", {"deployment_id": deployment_id, "from": fr, "until": until, "day": day})
    conn.execute("INSERT INTO freezes(deployment_id, from_day, until_day, day_set, acceptance_seq) VALUES(?,?,?,?,?)", (deployment_id, fr, until, day, seq))
    _accept_day(conn, day)
    return 201, {"freeze": {"deployment_id": deployment_id, "from": fr, "until": until, "day": day}}


def create_acceptance(conn, caller: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return stage4_engine.create_acceptance(conn, caller, body, _has_open_exposure)


# ---------- exposures listing ----------

def _has_scan_acceptance_seq(conn) -> bool:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(deployment_scans)").fetchall()}
    return "acceptance_seq" in cols


def _late_scan_closed_at_known(conn, deployment_id: str, advisory_id: str, as_of: int, known: int | None) -> bool:
    if known is None or not _has_scan_acceptance_seq(conn):
        return False
    cutoff = stage4_engine.get_known_cutoff_seq(conn, known)
    if cutoff is None:
        return False
    row = conn.execute(
        "SELECT 1 FROM deployment_scans WHERE deployment_id=? AND day<=? AND acceptance_seq IS NOT NULL AND acceptance_seq>=? LIMIT 1",
        (deployment_id, as_of, cutoff),
    ).fetchone()
    if row is None:
        return False
    ev = conn.execute(
        "SELECT 1 FROM exposures WHERE deployment_id=? AND advisory_id=? AND closed_day IS NOT NULL AND closed_day<=? LIMIT 1",
        (deployment_id, advisory_id, as_of),
    ).fetchone()
    return ev is not None


def _late_scan_affected_deployments(conn, as_of: int, known: int | None) -> set[str]:
    if known is None:
        return set()
    cutoff = stage4_engine.get_known_cutoff_seq(conn, known)
    if cutoff is None:
        return set()
    rows = conn.execute(
        "SELECT payload_json FROM request_events WHERE kind='scan' AND day <= ? AND seq >= ?",
        (as_of, cutoff),
    ).fetchall()
    deps: set[str] = set()
    for r in rows:
        dep_id = jload(r["payload_json"]).get("deployment_id")
        if dep_id:
            deps.add(str(dep_id))
    return deps


def _replay_deployment_open_rows_at(
    conn,
    dep_ids: list[str],
    as_of: int,
    known: int,
    caller: dict[str, Any] | None,
    deployment_id: str | None,
    ecosystem: str | None,
) -> list[dict[str, Any]]:
    cutoff = stage4_engine.get_known_cutoff_seq(conn, known)
    if cutoff is None or not dep_ids:
        return []

    target_deps: list[str] = []
    for dep_id in sorted(set(dep_ids)):
        if deployment_id is not None and dep_id != deployment_id:
            continue
        dep = get_deployment_row(conn, dep_id)
        if dep is None:
            continue
        if caller is not None and caller["role"] == "team" and dep["team_id"] != caller["team_id"]:
            continue
        target_deps.append(dep_id)
    if not target_deps:
        return []

    # Build advisory history as of (as_of, cutoff)
    adv_meta: dict[str, tuple[str, str]] = {}
    adv_revs: dict[str, list[tuple[int, int, list[dict[str, Any]], int]]] = {}
    adv_gone: dict[str, tuple[int, int]] = {}

    adv_events = conn.execute(
        "SELECT seq, day, kind, payload_json FROM request_events "
        "WHERE kind IN ('advisory', 'advisory_amend', 'advisory_withdraw') AND day <= ? AND seq < ? "
        "ORDER BY seq ASC",
        (as_of, cutoff),
    ).fetchall()

    for ev in adv_events:
        if ev["kind"] != "advisory":
            continue
        pl = jload(ev["payload_json"])
        aid = str(pl["advisory_id"])
        eco = str(pl["ecosystem"])
        pkg = str(pl["package"])
        adv_meta[aid] = (eco, pkg)
        adv_revs.setdefault(aid, []).append((int(ev["day"]), int(ev["seq"]), pl["ranges"], int(pl["severity"])))

    # Seed any pre-import advisories absent from request_events
    for arow in conn.execute(
        "SELECT advisory_id, ecosystem, package, ranges_json, severity, published_day, withdrawn_day "
        "FROM advisories WHERE published_day <= ?",
        (as_of,),
    ).fetchall():
        aid = str(arow["advisory_id"])
        if aid not in adv_meta:
            adv_meta[aid] = (str(arow["ecosystem"]), str(arow["package"]))
            adv_revs[aid] = [(int(arow["published_day"]), 0, jload(arow["ranges_json"]), int(arow["severity"]))]
            if arow["withdrawn_day"] is not None and int(arow["withdrawn_day"]) <= as_of:
                adv_gone[aid] = (int(arow["withdrawn_day"]), 0)

    for ev in adv_events:
        kind = ev["kind"]
        if kind == "advisory":
            continue
        pl = jload(ev["payload_json"])
        aid = str(pl["advisory_id"])
        if kind == "advisory_amend":
            if aid not in adv_meta:
                continue
            eco = adv_meta[aid][0]
            prev_ranges = adv_revs[aid][-1][2] if adv_revs.get(aid) else []
            prev_sev = adv_revs[aid][-1][3] if adv_revs.get(aid) else 0
            new_ranges = parse_ranges(pl["ranges"], eco) if "ranges" in pl else prev_ranges
            new_sev = int(pl["severity"]) if "severity" in pl else prev_sev
            adv_revs.setdefault(aid, []).append((int(ev["day"]), int(ev["seq"]), new_ranges, new_sev))
        elif kind == "advisory_withdraw":
            adv_gone[aid] = (int(ev["day"]), int(ev["seq"]))

    by_package: dict[tuple[str, str], list[str]] = {}
    for aid, key in adv_meta.items():
        by_package.setdefault(key, []).append(aid)

    # Preload releases for via computation
    rel_by_pkg: dict[tuple[str, str], list[tuple[str, list[dict[str, Any]]]]] = {}
    for rrow in conn.execute("SELECT ecosystem, package, version, requires_json FROM releases").fetchall():
        rel_by_pkg.setdefault((str(rrow["ecosystem"]), str(rrow["package"])), []).append(
            (str(rrow["version"]), jload(rrow["requires_json"] or "[]"))
        )

    def _compute_via_map(running: dict[tuple[str, str], str]) -> dict[tuple[str, str], list[str]]:
        if not running:
            return {}
        edges: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for (eco, pkg), ver in running.items():
            deps: list[tuple[str, str]] = []
            for rver, reqs in rel_by_pkg.get((eco, pkg), ()):
                if compare_versions(eco, rver, ver) == 0:
                    for req in reqs:
                        dep_key = (req.get("ecosystem", "plain"), req["package"])
                        if dep_key in running:
                            deps.append(dep_key)
                    break
            edges[(eco, pkg)] = deps
        required = {dep for deps in edges.values() for dep in deps}
        tops_list = sorted(set(running) - required)
        via_map: dict[tuple[str, str], set[str]] = {k: set() for k in running}
        for top in tops_list:
            seen: set[tuple[str, str]] = set()
            stack = [top]
            while stack:
                node = stack.pop()
                if node in seen:
                    continue
                seen.add(node)
                via_map[node].add(top[1])
                stack.extend(edges[node])
        return {k: sorted(v) for k, v in via_map.items()}

    def _covering(aid: str, at: tuple[int, int]):
        gone_at = adv_gone.get(aid)
        if gone_at is not None and gone_at <= at:
            return None
        chosen = None
        for rev in adv_revs.get(aid, ()):
            if (rev[0], rev[1]) <= at:
                chosen = rev
        return chosen

    import_floor = get_import_floor_day(conn)
    out: list[dict[str, Any]] = []

    for dep_id in target_deps:
        scan_path = f"/deployments/{dep_id}/scans"
        scan_rows = conn.execute(
            "SELECT seq, day, payload_json FROM request_events "
            "WHERE kind='scan' AND path=? AND day <= ? AND seq < ? ORDER BY day ASC, seq ASC",
            (scan_path, as_of, cutoff),
        ).fetchall()
        scans: list[tuple[int, int, dict[tuple[str, str], str]]] = []
        for sr in scan_rows:
            pl = jload(sr["payload_json"])
            running = {(p["ecosystem"], p["package"]): p["version"] for p in pl.get("packages", [])}
            scans.append((int(sr["day"]), int(sr["seq"]), running))

        if import_floor > 0 and not any(d <= import_floor for d, _, _ in scans):
            pre_rows = conn.execute(
                "SELECT day, packages_json FROM deployment_scans WHERE deployment_id=? AND day <= ? ORDER BY day ASC, id ASC",
                (dep_id, min(as_of, import_floor)),
            ).fetchall()
            for pr in pre_rows:
                running = {(p["ecosystem"], p["package"]): p["version"] for p in jload(pr["packages_json"])}
                scans.append((int(pr["day"]), 0, running))

        if not scans:
            continue

        moments: list[tuple[int, int, dict[tuple[str, str], str] | None, str | None]] = [
            (d, sq, run, None) for d, sq, run in scans
        ]
        ran_keys: set[tuple[str, str]] = set()
        for _, _, run in scans:
            ran_keys.update(run.keys())
        for key in ran_keys:
            for aid in by_package.get(key, ()):
                for rday, rseq, _, _ in adv_revs.get(aid, ()):
                    moments.append((rday, rseq, None, aid))
                if aid in adv_gone:
                    moments.append((adv_gone[aid][0], adv_gone[aid][1], None, aid))

        moments.sort(key=lambda m: (m[0], m[1]))

        has_scanned = False
        live_running: dict[tuple[str, str], str] = {}
        live_via: dict[tuple[str, str], list[str]] = {}
        live_held: dict[str, dict[str, Any]] = {}

        for mday, mseq, running, adv_id in moments:
            if running is not None:
                has_scanned = True
                live_running = running
                live_via = _compute_via_map(live_running)
                check = {a for k in live_running for a in by_package.get(k, ())} | set(live_held.keys())
            else:
                if not has_scanned or adv_id is None:
                    continue
                check = {adv_id}

            for aid in sorted(check):
                eco, pkg = adv_meta[aid]
                ver = live_running.get((eco, pkg))
                rev = _covering(aid, (mday, mseq))
                rec = live_held.get(aid)
                is_open = (
                    ver is not None
                    and rev is not None
                    and any(version_in_range(eco, ver, rng) for rng in rev[2])
                )
                if not is_open:
                    if rec is not None:
                        del live_held[aid]
                    continue
                if rec is None:
                    rec = {
                        "deployment_id": dep_id,
                        "advisory_id": aid,
                        "ecosystem": eco,
                        "package": pkg,
                        "opened_day": mday,
                        "version": ver,
                        "via": live_via.get((eco, pkg), []),
                    }
                    live_held[aid] = rec
                else:
                    rec["version"] = ver
                    rec["via"] = live_via.get((eco, pkg), [])

        for aid, rec in sorted(live_held.items()):
            if ecosystem is not None and rec["ecosystem"] != ecosystem:
                continue
            sev_now = _severity_as_of(conn, aid, as_of)
            rec["severity"] = sev_now
            rec["fix_by"] = fix_by_for(int(rec["opened_day"]), sev_now)
            rec["via_json"] = jdump(rec["via"])
            out.append(rec)

    return out


def _exploited_day_known(conn, advisory_id: str, known: int | None) -> int | None:
    row = conn.execute(
        "SELECT exploited_day FROM advisories WHERE advisory_id=?",
        (advisory_id,),
    ).fetchone()
    if row is None or row["exploited_day"] is None:
        return None
    if known is None:
        return int(row["exploited_day"])
    ev = conn.execute(
        "SELECT seq FROM request_events WHERE kind='exploited' AND path=? ORDER BY seq ASC LIMIT 1",
        (f"/advisories/{advisory_id}/exploited",),
    ).fetchone()
    if ev is not None:
        cutoff = stage4_engine.get_known_cutoff_seq(conn, known)
        if cutoff is not None and int(ev["seq"]) >= cutoff:
            return None
    return int(row["exploited_day"])


def list_exposures(conn, caller: dict[str, Any], deployment_id: str | None, ecosystem: str | None, limit: int, after: tuple[str, str] | None, as_of: int | None = None, known: int | None = None) -> tuple[list[dict[str, Any]], bool]:
    _check_as_of(conn, as_of)
    as_of, known = stage4_engine.check_as_of_known(conn, as_of, known)
    ref_day = get_max_day(conn) if as_of is None else as_of
    affected_deps = (
        _late_scan_affected_deployments(conn, as_of, known)
        if (as_of is not None and known is not None)
        else set()
    )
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
    if affected_deps:
        placeholders = ",".join("?" for _ in affected_deps)
        where.append(f"e.deployment_id NOT IN ({placeholders})")
        params.extend(sorted(affected_deps))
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
    if not affected_deps:
        rows = rows[:limit]
    pkg_cache: dict[tuple[str, int | None], dict[tuple[str, str], str]] = {}
    items = []
    for r in rows:
        dep_id = r["deployment_id"]
        cache_key = (dep_id, as_of)
        if cache_key not in pkg_cache:
            pkgs = _deployment_packages_at(conn, dep_id, as_of, known=known)
            pkg_cache[cache_key] = {(p["ecosystem"], p["package"]): p["version"] for p in pkgs}
        version = pkg_cache[cache_key].get((r["ecosystem"], r["package"]), "")
        exploited_day = _exploited_day_known(conn, r["advisory_id"], known)
        exploited = exploited_day is not None and exploited_day <= ref_day
        read_day = as_of if as_of is not None else get_max_day(conn)
        sev_now = _severity_as_of(conn, r["advisory_id"], read_day)
        fix_by = fix_by_for(int(r["opened_day"]), sev_now)
        accepted_until = stage4_engine.acceptance_covering(conn, dep_id, r["advisory_id"], ref_day, known=known)
        overdue = (ref_day > fix_by) and accepted_until is None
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
            "accepted_until": accepted_until,
            "via": jload(r["via_json"] or "[]"),
        })
    if affected_deps and as_of is not None and known is not None:
        existing_keys = {(it["deployment_id"], it["advisory_id"]) for it in items}
        for r in _replay_deployment_open_rows_at(conn, sorted(affected_deps), as_of, known, caller, deployment_id, ecosystem):
            dep_id = r["deployment_id"]
            adv_id = r["advisory_id"]
            if (dep_id, adv_id) in existing_keys:
                continue
            if after is not None and (dep_id, adv_id) <= after:
                continue
            existing_keys.add((dep_id, adv_id))
            exploited_day = _exploited_day_known(conn, adv_id, known)
            exploited = exploited_day is not None and exploited_day <= ref_day
            sev_now = int(r["severity"])
            fix_by = fix_by_for(int(r["opened_day"]), sev_now)
            accepted_until = stage4_engine.acceptance_covering(conn, dep_id, adv_id, ref_day, known=known)
            overdue = (ref_day > fix_by) and accepted_until is None
            items.append({
                "deployment_id": dep_id,
                "advisory_id": adv_id,
                "ecosystem": r["ecosystem"],
                "package": r["package"],
                "version": r["version"],
                "opened_day": int(r["opened_day"]),
                "fix_by": fix_by,
                "exploited": exploited,
                "overdue": overdue,
                "accepted_until": accepted_until,
                "via": r["via"],
            })
        items.sort(key=lambda x: (x["deployment_id"], x["advisory_id"]))
        has_more = len(items) > limit
        items = items[:limit]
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


def _normalize_target_version_for_plan(upgrades: list[dict[str, Any]], ecosystem: str, package: str, version: str) -> str:
    if ecosystem == "plain":
        return version
    for u in upgrades:
        if u["ecosystem"] == ecosystem and u["package"] == package and version_eq(ecosystem, u["version"], version):
            return u["version"]
    return version


def _can_add_upgrade(plan_upgrades: list[dict[str, Any]], deployment_id: str, ecosystem: str, package: str, version: str, slots_limit: int) -> bool:
    for u in plan_upgrades:
        if u["deployment_id"] == deployment_id and u["ecosystem"] == ecosystem and u["package"] == package:
            return False
    candidate = list(plan_upgrades) + [{"deployment_id": deployment_id, "ecosystem": ecosystem, "package": package, "version": version}]
    return _plan_slots_used(candidate) <= slots_limit


def _requirement_satisfies(req: dict[str, Any], version: str) -> bool:
    eco = req.get("ecosystem", "plain")
    if "version" in req and req["version"] is not None:
        if compare_versions(eco, req["version"], version) != 0:
            return False
    if "range" in req and req["range"] is not None:
        if not version_in_range(eco, version, req["range"]):
            return False
    return True


def _pick_required_version(conn, req: dict[str, Any], installed: dict[tuple[str, str], str] | None = None) -> str | None:
    eco = req.get("ecosystem", "plain")
    pkg = req["package"]
    installed = installed or {}
    if "version" in req and req["version"] is not None:
        v = req["version"]
        rel = _find_release(conn, eco, pkg, v)
        if rel is None or _is_yanked(conn, eco, pkg, rel["version"]):
            return None
        if "range" in req and req["range"] is not None and not version_in_range(eco, rel["version"], req["range"]):
            return None
        return rel["version"]
    # range-only (or range present): prefer installed if satisfies, else lowest satisfying released non-yanked
    if "range" in req and req["range"] is not None:
        cur = installed.get((eco, pkg))
        if cur is not None and version_in_range(eco, cur, req["range"]):
            rel = _find_release(conn, eco, pkg, cur)
            if rel is not None and not _is_yanked(conn, eco, pkg, rel["version"]):
                return rel["version"]
        rows = conn.execute("SELECT version FROM releases WHERE ecosystem=? AND package=?", (eco, pkg)).fetchall()
        candidates = []
        for r in rows:
            ver = r["version"]
            if _is_yanked(conn, eco, pkg, ver):
                continue
            if version_in_range(eco, ver, req["range"]):
                candidates.append(ver)
        if not candidates:
            return None
        candidates.sort(key=lambda v: _CmpKey(eco, v))
        return candidates[0]
    return None


def _req_holds(req: dict[str, Any], version: str | None) -> bool:
    if version is None:
        return False
    eco = req.get("ecosystem", "plain")
    if "version" in req and req["version"] is not None:
        if compare_versions(eco, req["version"], version) != 0:
            return False
    if "range" in req and req["range"] is not None:
        if not version_in_range(eco, version, req["range"]):
            return False
    return True


def _release_requires(conn, ecosystem: str, package: str, version: str) -> list[dict[str, Any]] | None:
    rel = _find_release(conn, ecosystem, package, version)
    if rel is None:
        return None
    return jload(rel.get("requires_json") or "[]")


def _running_state(conn, deployment_id: str) -> dict[tuple[str, str], str]:
    rows = conn.execute("SELECT ecosystem, package, version FROM deployment_packages WHERE deployment_id=?", (deployment_id,)).fetchall()
    return {(r["ecosystem"], r["package"]): r["version"] for r in rows}


def _released_versions(conn, ecosystem: str, package: str) -> list[str]:
    return [r["version"] for r in conn.execute("SELECT version FROM releases WHERE ecosystem=? AND package=?", (ecosystem, package))]


def _replacement_safe(conn, deployment_id: str, eco: str, pkg: str, old_v: str, new_v: str, day: int) -> bool:
    rows = conn.execute(
        "SELECT advisory_id FROM exposures WHERE deployment_id=? AND ecosystem=? AND package=? AND closed_day IS NULL",
        (deployment_id, eco, pkg),
    ).fetchall()
    for r in rows:
        if stage4_engine.acceptance_covering(conn, deployment_id, r["advisory_id"], day) is not None:
            continue
        adv = conn.execute("SELECT ranges_json FROM advisories WHERE advisory_id=?", (r["advisory_id"],)).fetchone()
        if adv is None:
            continue
        ranges = jload(adv["ranges_json"])
        if _advisory_closes(eco, ranges, old_v) and not _advisory_closes(eco, ranges, new_v):
            return False
    return True


def _plan_compatible(conn, upgrades: list[dict[str, Any]]) -> bool:
    by_dep: dict[str, list[dict[str, Any]]] = {}
    for u in upgrades:
        by_dep.setdefault(u["deployment_id"], []).append(u)
    for dep_id, ups in by_dep.items():
        running = _running_state(conn, dep_id)
        moved: set[tuple[str, str]] = set()
        for u in ups:
            key = (u["ecosystem"], u["package"])
            running[key] = u["version"]
            moved.add(key)
        for (eco, pkg), ver in running.items():
            reqs = _release_requires(conn, eco, pkg, ver)
            if reqs is None:
                continue
            for req in reqs:
                dep = (req.get("ecosystem", "plain"), req["package"])
                if dep not in running:
                    continue
                if ((eco, pkg) in moved or dep in moved) and not _req_holds(req, running.get(dep)):
                    return False
    return True


def _requirements_problem(conn, running: dict[tuple[str, str], str], moved: set[tuple[str, str]]):
    for (eco, pkg), ver in running.items():
        reqs = _release_requires(conn, eco, pkg, ver)
        if reqs is None:
            continue
        for req in reqs:
            dep = (req.get("ecosystem", "plain"), req["package"])
            if dep in running and ((eco, pkg) in moved or dep in moved) and not _req_holds(req, running[dep]):
                return (eco, pkg), dep, req
    return None


def _search_closing_set(conn, running: dict[tuple[str, str], str], start: dict[tuple[str, str], str]) -> dict[tuple[str, str], str] | None:
    seen: set[frozenset] = set()

    def rec(chosen: dict[tuple[str, str], str]) -> dict[tuple[str, str], str] | None:
        sig = frozenset(chosen.items())
        if sig in seen:
            return None
        seen.add(sig)
        sim = dict(running)
        for k, v in chosen.items():
            sim[k] = v
        problem = _requirements_problem(conn, sim, set(chosen))
        if problem is None:
            return chosen
        holder, dep, req = problem
        options: list[tuple[tuple[str, str], str]] = []
        for v in _released_versions(conn, dep[0], dep[1]):
            if _is_yanked(conn, dep[0], dep[1], v):
                continue
            if (dep, v) not in chosen and dep in sim and compare_versions(dep[0], v, sim[dep]) > 0 and _req_holds(req, v):
                options.append((dep, v))
        for v in _released_versions(conn, holder[0], holder[1]):
            if _is_yanked(conn, holder[0], holder[1], v):
                continue
            if (holder, v) not in chosen and holder in sim and compare_versions(holder[0], v, sim[holder]) > 0:
                options.append((holder, v))
        for k, v in options:
            found = rec({**chosen, k: v})
            if found is not None:
                return found
        return None

    return rec(start)


def create_plan(conn, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reject_extra(body, {"day", "slots"})
    require_fields(body, {"day", "slots"})
    day = parse_day(body["day"], "day")
    slots = parse_slots(body["slots"])
    _check_stale(conn, day)
    existing = conn.execute("SELECT day FROM plans WHERE day=?", (day,)).fetchone()
    if existing:
        raise err(409, "already_planned", "plan already exists for day")

    dep_rows = conn.execute("SELECT deployment_id, criticality, windows_json FROM deployments").fetchall()
    candidates = []
    for dep in dep_rows:
        dep_id = dep["deployment_id"]
        if _is_frozen(conn, dep_id, day):
            continue
        windows = jload(dep["windows_json"])
        if day % 7 not in windows:
            continue
        criticality = int(dep["criticality"])
        running = _running_state(conn, dep_id)
        exp_rows = conn.execute(
            "SELECT advisory_id, ecosystem, package, opened_day, fix_by FROM exposures WHERE deployment_id=? AND closed_day IS NULL",
            (dep_id,),
        ).fetchall()
        for ex in exp_rows:
            if stage4_engine.acceptance_covering(conn, dep_id, ex["advisory_id"], day) is not None:
                continue
            eco, pkg = ex["ecosystem"], ex["package"]
            key = (eco, pkg)
            if key not in running:
                continue
            running_ver = running[key]
            adv_row = conn.execute(
                "SELECT advisory_id, ecosystem, package, ranges_json, severity, likelihood, published_day, exploited_day FROM advisories WHERE advisory_id=?",
                (ex["advisory_id"],),
            ).fetchone()
            if adv_row is None:
                continue
            advisory = load_advisory_row(adv_row)
            for v in _released_versions(conn, eco, pkg):
                if not version_gt(eco, v, running_ver):
                    continue
                if _is_yanked(conn, eco, pkg, v):
                    continue
                if not _advisory_closes(eco, advisory["ranges"], v):
                    continue
                closing = _search_closing_set(conn, running, {key: v})
                if closing is None:
                    continue
                adds = []
                for (keco, kpkg), kver in closing.items():
                    if (keco, kpkg) in running and version_eq(keco, running[(keco, kpkg)], kver):
                        continue
                    adds.append({"deployment_id": dep_id, "ecosystem": keco, "package": kpkg, "version": kver})
                if not adds or not any(a["ecosystem"] == eco and a["package"] == pkg for a in adds):
                    continue
                weight = compute_weight(criticality, advisory["severity"], advisory["exploited_day"], day, int(ex["fix_by"]))
                candidates.append({
                    "weight": weight,
                    "deployment_id": dep_id,
                    "advisory_id": ex["advisory_id"],
                    "ecosystem": eco,
                    "package": pkg,
                    "version": v,
                    "adds": adds,
                })

    candidates.sort(key=lambda c: (-c["weight"], c["deployment_id"], c["advisory_id"], _version_sort_key(c["ecosystem"], c["version"])))
    upgrades: list[dict[str, Any]] = []
    for c in candidates:
        new_upgrades = list(upgrades)
        pkg_index: dict[tuple[str, str, str], tuple[int, dict[str, Any]]] = {}
        for i, u in enumerate(new_upgrades):
            pkg_index[(u["deployment_id"], u["ecosystem"], u["package"])] = (i, u)
        ok = True
        for a in c["adds"]:
            key = (a["deployment_id"], a["ecosystem"], a["package"])
            if key in pkg_index:
                idx_old, existing = pkg_index[key]
                if version_eq(a["ecosystem"], existing["version"], a["version"]):
                    continue
                adv_row = conn.execute("SELECT ranges_json FROM advisories WHERE advisory_id=?", (c["advisory_id"],)).fetchone()
                if adv_row is None:
                    ok = False
                    break
                ranges = jload(adv_row["ranges_json"])
                if _advisory_closes(a["ecosystem"], ranges, existing["version"]):
                    continue
                if len(c["adds"]) != 1:
                    ok = False
                    break
                if not _replacement_safe(conn, a["deployment_id"], a["ecosystem"], a["package"], existing["version"], a["version"], day):
                    ok = False
                    break
                new_upgrades[idx_old] = a
                pkg_index[key] = (idx_old, a)
                continue
            if any(u["deployment_id"] == a["deployment_id"] and u["ecosystem"] == a["ecosystem"] and u["package"] == a["package"] for u in new_upgrades):
                ok = False
                break
            new_upgrades.append(a)
            pkg_index[key] = (len(new_upgrades) - 1, a)
        if not ok or _plan_slots_used(new_upgrades) > slots:
            continue
        if not _plan_compatible(conn, new_upgrades):
            continue
        upgrades = new_upgrades

    _record_event(conn, day, "plan", "/plans", {"day": day, "slots": slots})
    conn.execute("INSERT INTO plans(day, slots, upgrades_json) VALUES(?,?,?)", (day, slots, jdump(upgrades)))
    _accept_day(conn, day)
    return 201, {"plan": {"day": day, "slots": slots, "upgrades": upgrades}}


def _version_sort_key(ecosystem: str, v: str):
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


# ---------- summary ----------

def get_summary(conn, as_of: int | None = None, known: int | None = None) -> dict[str, Any]:
    _check_as_of(conn, as_of)
    as_of, known = stage4_engine.check_as_of_known(conn, as_of, known)
    max_day = get_max_day(conn) if as_of is None else as_of
    if as_of is None:
        open_rows = conn.execute(
            "SELECT e.deployment_id, e.advisory_id, e.ecosystem, e.package, e.opened_day, e.fix_by, d.criticality, a.severity, a.exploited_day "
            "FROM exposures e "
            "JOIN deployments d ON d.deployment_id = e.deployment_id "
            "JOIN advisories a ON a.advisory_id = e.advisory_id "
            "WHERE e.closed_day IS NULL"
        ).fetchall()
    else:
        open_rows = conn.execute(
            "SELECT e.deployment_id, e.advisory_id, e.ecosystem, e.package, e.opened_day, e.fix_by, a.severity, a.exploited_day "
            "FROM exposures e "
            "JOIN advisories a ON a.advisory_id = e.advisory_id "
            "WHERE e.opened_day <= ? AND (e.closed_day IS NULL OR e.closed_day > ?)",
            (as_of, as_of),
        ).fetchall()
    if as_of is not None and known is not None:
        affected_deps = _late_scan_affected_deployments(conn, as_of, known)
        if affected_deps:
            merged_rows = [dict(r) for r in open_rows if r["deployment_id"] not in affected_deps]
            seen_pairs = {(r["deployment_id"], r["advisory_id"]) for r in merged_rows}
            for er in _replay_deployment_open_rows_at(conn, sorted(affected_deps), as_of, known, None, None, None):
                key = (er["deployment_id"], er["advisory_id"])
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    merged_rows.append(dict(er))
            open_rows = merged_rows
    open_exposures = len(open_rows)
    overdue = 0
    exploited_open = 0
    risk = 0
    crit_cache: dict[str, int] = {}
    for r in open_rows:
        exploited_day = _exploited_day_known(conn, r["advisory_id"], known)
        accepted_until = stage4_engine.acceptance_covering(conn, r["deployment_id"], r["advisory_id"], max_day, known=known)
        # Determine severity as of max_day (when as_of provided) or current stored severity
        if as_of is None:
            severity_now = int(r["severity"])
        else:
            # prefer most recent amendment with severity up to as_of
            severity_now = _severity_as_of(conn, r["advisory_id"], as_of)
        fix_by = fix_by_for(int(r["opened_day"]) if "opened_day" in r.keys() else max_day, severity_now)
        # fallback: if opened_day not selected in this query, use stored fix_by
        if "opened_day" not in r.keys():
            fix_by = int(r["fix_by"])
        is_overdue = (max_day > fix_by) and accepted_until is None
        if is_overdue:
            overdue += 1
        if exploited_day is not None and exploited_day <= max_day:
            exploited_open += 1
        if as_of is None:
            criticality = int(r["criticality"])
        else:
            dep_id = r["deployment_id"]
            if dep_id not in crit_cache:
                change = _latest_change_at(conn, dep_id, as_of)
                if change is not None:
                    crit_cache[dep_id] = int(change["criticality"])
                else:
                    dep = get_deployment_row(conn, dep_id)
                    crit_cache[dep_id] = int(dep["criticality"]) if dep else 0
            criticality = crit_cache[dep_id]
        w = compute_weight(criticality, severity_now, exploited_day, max_day, fix_by)
        if accepted_until is not None:
            w = 0
        risk += w
    return {
        "day": max_day,
        "open_exposures": open_exposures,
        "overdue": overdue,
        "exploited_open": exploited_open,
        "risk": risk,
    }
