from __future__ import annotations

import re
from typing import Any

VERSION_TEXT_MAX = 64
ECOSYSTEMS = {"plain", "wren", "heron", "crane"}

_NUM_RE = re.compile(r"^(0|[1-9][0-9]{0,8})$")
_PLAIN_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$")
_WREN_ID_RE = re.compile(r"^[0-9A-Za-z-]+$")
_WREN_NUM_ID_RE = re.compile(r"^(0|[1-9][0-9]{0,8})$")
_HERON_NUM_RE = re.compile(r"^(0|[1-9][0-9]{0,8})$")


class VersionError(ValueError):
    pass


def _is_num(s: str) -> bool:
    return bool(_NUM_RE.match(s))


def parse_plain(v: str) -> tuple[int, int, int]:
    m = _PLAIN_RE.match(v)
    if not m:
        raise VersionError("invalid plain version")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def parse_wren(v: str) -> dict[str, Any]:
    # MAJOR.MINOR.PATCH[-pre][+build]
    core = v
    build = None
    pre = None
    # split build first? build is after +, pre after - but + can appear? spec: optionally followed by - prerelease, optionally followed by + build metadata: 1.4.0-rc.2+exp.7
    # so order is -pre then +build
    if "+" in core:
        core, build = core.split("+", 1)
        if build == "":
            raise VersionError("empty build")
    if "-" in core:
        core, pre = core.split("-", 1)
        if pre == "":
            raise VersionError("empty prerelease")
    m = _PLAIN_RE.match(core)
    if not m:
        raise VersionError("invalid wren core")
    nums = (int(m.group(1)), int(m.group(2)), int(m.group(3)))

    def parse_ids(s: str, kind: str) -> list[dict[str, Any]]:
        parts = s.split(".")
        if any(p == "" for p in parts):
            raise VersionError(f"empty {kind} identifier")
        out = []
        for p in parts:
            if not _WREN_ID_RE.match(p):
                raise VersionError(f"invalid {kind} identifier")
            if p.isdigit():
                if not _WREN_NUM_ID_RE.match(p):
                    raise VersionError(f"invalid numeric {kind} identifier")
                out.append({"kind": "num", "n": int(p), "raw": p})
            else:
                out.append({"kind": "alnum", "s": p, "raw": p})
        return out

    pre_ids = parse_ids(pre, "pre") if pre is not None else None
    build_ids = parse_ids(build, "build") if build is not None else None
    return {"core": nums, "pre": pre_ids, "build": build_ids}


def parse_heron(v: str) -> dict[str, Any]:
    s = v
    epoch = 0
    if "!" in s:
        ep, rest = s.split("!", 1)
        if not _HERON_NUM_RE.match(ep):
            raise VersionError("invalid epoch")
        epoch = int(ep)
        s = rest
        if s == "":
            raise VersionError("missing release")
    # release + optional suffix
    # suffix is one of aN, bN, rcN, .postN, .devN and nothing else may follow release
    # find where release ends
    # release is 1-5 numbers separated by dots
    m = re.match(r"^((?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){0,4})(.*)$", s)
    if not m:
        raise VersionError("invalid heron release")
    rel_s = m.group(1)
    suffix_s = m.group(2)
    rel_parts = [int(x) for x in rel_s.split(".")]
    if len(rel_parts) < 1 or len(rel_parts) > 5:
        raise VersionError("invalid release length")
    suffix = None
    if suffix_s != "":
        m2 = re.match(r"^(a|b|rc)(0|[1-9][0-9]{0,8})$", suffix_s)
        m3 = re.match(r"^\.(post|dev)(0|[1-9][0-9]{0,8})$", suffix_s)
        if m2:
            suffix = {"kind": m2.group(1), "n": int(m2.group(2))}
        elif m3:
            suffix = {"kind": m3.group(1), "n": int(m3.group(2))}
        else:
            raise VersionError("invalid heron suffix")
    return {"epoch": epoch, "release": rel_parts, "suffix": suffix}


def _split_runs(s: str) -> list[tuple[str, str]]:
    # alternating non-digit, digit runs from left
    runs: list[tuple[str, str]] = []
    i = 0
    n = len(s)
    while i < n:
        j = i
        while j < n and not s[j].isdigit():
            j += 1
        nd = s[i:j]
        k = j
        while k < n and s[k].isdigit():
            k += 1
        d = s[j:k]
        runs.append((nd, d))
        i = k
    if not runs:
        runs.append(("", ""))
    return runs


def parse_crane(v: str) -> dict[str, Any]:
    s = v
    epoch = 0
    if ":" in s:
        ep, rest = s.split(":", 1)
        if not _HERON_NUM_RE.match(ep):
            raise VersionError("invalid epoch")
        epoch = int(ep)
        s = rest
    if s == "":
        raise VersionError("missing upstream")
    # optional -revision; revision is last '-' ? spec: optional '-' and a revision. upstream starts with digit.
    # but upstream/revision chars include '-'? no, allowed chars are 0-9 A-Z a-z . + ~ ; hyphen separates revision
    # so split on last '-' ? but there can be only one revision separator; upstream may not contain '-'
    if "-" in s:
        # revision is after last '-' but upstream must start with digit and contain no '-'
        upstream, revision = s.rsplit("-", 1)
        if revision == "":
            raise VersionError("empty revision")
    else:
        upstream, revision = s, "0"
    if not upstream or not upstream[0].isdigit():
        raise VersionError("upstream must start with digit")
    allowed = re.compile(r"^[0-9A-Za-z.+~]+$")
    if not allowed.match(upstream) or not allowed.match(revision):
        raise VersionError("invalid crane chars")
    # digit runs max 9 digits
    for part in (upstream, revision):
        for m in re.finditer(r"[0-9]+", part):
            if len(m.group(0)) > 9:
                raise VersionError("digit run too long")
    return {"epoch": epoch, "upstream": upstream, "revision": revision}


def validate_version(ecosystem: str, v: Any) -> str:
    if not isinstance(v, str):
        raise VersionError("version must be string")
    if len(v) > VERSION_TEXT_MAX:
        raise VersionError("version too long")
    if ecosystem == "plain":
        parse_plain(v)
    elif ecosystem == "wren":
        parse_wren(v)
    elif ecosystem == "heron":
        parse_heron(v)
    elif ecosystem == "crane":
        parse_crane(v)
    else:
        raise VersionError("unknown ecosystem")
    return v


def _cmp_int(a: int, b: int) -> int:
    return -1 if a < b else (1 if a > b else 0)


def _cmp_plain(a: str, b: str) -> int:
    pa, pb = parse_plain(a), parse_plain(b)
    return -1 if pa < pb else (1 if pa > pb else 0)


def _cmp_wren(a: str, b: str) -> int:
    pa, pb = parse_wren(a), parse_wren(b)
    if pa["core"] != pb["core"]:
        return -1 if pa["core"] < pb["core"] else 1
    apre, bpre = pa["pre"], pb["pre"]
    # version without prerelease is newer than one with prerelease
    if apre is None and bpre is None:
        return 0
    if apre is None:
        return 1
    if bpre is None:
        return -1
    # compare identifier by identifier
    n = max(len(apre), len(bpre))
    for i in range(n):
        if i >= len(apre):
            # a shorter (all equal so far) is older than longer
            return -1
        if i >= len(bpre):
            return 1
        ai, bi = apre[i], bpre[i]
        if ai["kind"] == "num" and bi["kind"] == "num":
            if ai["n"] != bi["n"]:
                return _cmp_int(ai["n"], bi["n"])
            continue
        if ai["kind"] == "alnum" and bi["kind"] == "alnum":
            if ai["s"] != bi["s"]:
                return -1 if ai["s"] < bi["s"] else 1
            continue
        # numeric identifier is newer than alphanumeric one
        if ai["kind"] == "num" and bi["kind"] == "alnum":
            return 1
        if ai["kind"] == "alnum" and bi["kind"] == "num":
            return -1
    return 0


def _cmp_heron(a: str, b: str) -> int:
    pa, pb = parse_heron(a), parse_heron(b)
    if pa["epoch"] != pb["epoch"]:
        return _cmp_int(pa["epoch"], pb["epoch"])
    ra, rb = pa["release"], pb["release"]
    n = max(len(ra), len(rb))
    for i in range(n):
        va = ra[i] if i < len(ra) else 0
        vb = rb[i] if i < len(rb) else 0
        if va != vb:
            return _cmp_int(va, vb)
    # suffix order: .dev < a < b < rc < none < .post
    order = {"dev": 0, "a": 1, "b": 2, "rc": 3, None: 4, "post": 5}
    sa, sb = pa["suffix"], pb["suffix"]
    ka = sa["kind"] if sa else None
    kb = sb["kind"] if sb else None
    if order[ka] != order[kb]:
        return _cmp_int(order[ka], order[kb])
    if sa is None and sb is None:
        return 0
    # same kind
    return _cmp_int(sa["n"], sb["n"])


def _cmp_crane_part(a: str, b: str) -> int:
    ra, rb = _split_runs(a), _split_runs(b)
    n = max(len(ra), len(rb))
    for i in range(n):
        nda, da = ra[i] if i < len(ra) else ("", "")
        ndb, db = rb[i] if i < len(rb) else ("", "")
        # non-digit run
        c = _cmp_crane_nondigit(nda, ndb)
        if c != 0:
            return c
        # digit run compare as numbers; empty run is 0
        na = int(da) if da != "" else 0
        nb = int(db) if db != "" else 0
        if na != nb:
            return _cmp_int(na, nb)
    return 0


def _crane_char_order(ch: str | None) -> tuple[int, Any]:
    # ~ is older than end of run, which is older than any letter; letters older than '.' older than '+'
    # letters compare as strings among themselves
    if ch is None:
        return (1, "")  # end of run
    if ch == "~":
        return (0, "~")
    if ch.isalpha():
        return (2, ch)  # letters compare as strings
    if ch == ".":
        return (3, ".")
    if ch == "+":
        return (4, "+")
    # digits shouldn't appear here; other chars not allowed
    return (2, ch)


def _cmp_crane_nondigit(a: str, b: str) -> int:
    # compare character by character; when one ends, end-of-run token applies
    n = max(len(a), len(b))
    for i in range(n):
        ca = a[i] if i < len(a) else None
        cb = b[i] if i < len(b) else None
        if ca == cb:
            continue
        oa, va = _crane_char_order(ca)
        ob, vb = _crane_char_order(cb)
        if oa != ob:
            return _cmp_int(oa, ob)
        # same class (letters)
        if va != vb:
            return -1 if va < vb else 1
    return 0


def _cmp_crane(a: str, b: str) -> int:
    pa, pb = parse_crane(a), parse_crane(b)
    if pa["epoch"] != pb["epoch"]:
        return _cmp_int(pa["epoch"], pb["epoch"])
    c = _cmp_crane_part(pa["upstream"], pb["upstream"])
    if c != 0:
        return c
    return _cmp_crane_part(pa["revision"], pb["revision"])


def compare_versions(ecosystem: str, a: str, b: str) -> int:
    if ecosystem == "plain":
        return _cmp_plain(a, b)
    if ecosystem == "wren":
        return _cmp_wren(a, b)
    if ecosystem == "heron":
        return _cmp_heron(a, b)
    if ecosystem == "crane":
        return _cmp_crane(a, b)
    raise VersionError("unknown ecosystem")


def versions_equal(ecosystem: str, a: str, b: str) -> bool:
    return compare_versions(ecosystem, a, b) == 0


def version_lt(ecosystem: str, a: str, b: str) -> bool:
    return compare_versions(ecosystem, a, b) < 0


def version_gt(ecosystem: str, a: str, b: str) -> bool:
    return compare_versions(ecosystem, a, b) > 0


def version_in_range(ecosystem: str, version: str, rng: dict[str, Any]) -> bool:
    introduced = rng.get("introduced")
    fixed = rng.get("fixed")
    if introduced is not None and compare_versions(ecosystem, version, introduced) < 0:
        return False
    if fixed is not None and compare_versions(ecosystem, version, fixed) >= 0:
        return False
    return True
