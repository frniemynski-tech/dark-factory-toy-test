import re
from typing import Any

from fastapi.responses import JSONResponse

from .versioning import ECOSYSTEMS, VersionError, compare_versions, validate_version, version_in_range as vrange

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        self.message = message


def err(status: int, code: str, message: str) -> ApiError:
    return ApiError(status, code, message)


def error_response(e: ApiError) -> JSONResponse:
    return JSONResponse(status_code=e.status, content={"error": {"code": e.code, "message": e.message}})


def is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def is_str(v: Any) -> bool:
    return isinstance(v, str)


def expect_object(v: Any, ctx: str = "body") -> dict[str, Any]:
    if not isinstance(v, dict):
        raise err(422, "validation_failed", f"{ctx} must be an object")
    return v


def reject_extra(obj: dict[str, Any], allowed: set[str], ctx: str = "body") -> None:
    extra = set(obj.keys()) - allowed
    if extra:
        raise err(422, "validation_failed", f"unknown field(s) in {ctx}: {sorted(extra)}")


def require_fields(obj: dict[str, Any], required: set[str], ctx: str = "body") -> None:
    missing = required - set(obj.keys())
    if missing:
        raise err(422, "validation_failed", f"missing field(s) in {ctx}: {sorted(missing)}")


def parse_day(v: Any, ctx: str = "day") -> int:
    if not is_int(v) or v < 0:
        raise err(422, "validation_failed", f"{ctx} must be integer >= 0")
    return v


def parse_ecosystem_optional(obj: dict[str, Any], ctx: str = "ecosystem") -> str:
    if "ecosystem" not in obj:
        return "plain"
    v = obj["ecosystem"]
    if not is_str(v) or v not in ECOSYSTEMS:
        raise err(422, "validation_failed", f"{ctx} must be one of plain|wren|heron|crane")
    return v


def parse_ecosystem_value(v: Any, ctx: str = "ecosystem") -> str:
    if not is_str(v) or v not in ECOSYSTEMS:
        raise err(422, "validation_failed", f"{ctx} must be one of plain|wren|heron|crane")
    return v


def parse_version(v: Any, ecosystem: str, ctx: str = "version") -> str:
    try:
        return validate_version(ecosystem, v)
    except VersionError as e:
        raise err(422, "validation_failed", f"{ctx} invalid: {e}")


def version_in_range(ecosystem: str, version: str, rng: dict[str, Any]) -> bool:
    return vrange(ecosystem, version, rng)


def version_gt(ecosystem: str, a: str, b: str) -> bool:
    return compare_versions(ecosystem, a, b) > 0


def version_lt(ecosystem: str, a: str, b: str) -> bool:
    return compare_versions(ecosystem, a, b) < 0


def version_eq(ecosystem: str, a: str, b: str) -> bool:
    return compare_versions(ecosystem, a, b) == 0


def parse_name(v: Any, ctx: str = "package") -> str:
    if not is_str(v) or not NAME_RE.match(v):
        raise err(422, "validation_failed", f"{ctx} is invalid")
    return v


def parse_id(v: Any, ctx: str = "id") -> str:
    if not is_str(v) or not ID_RE.match(v):
        raise err(422, "validation_failed", f"{ctx} is invalid")
    return v


def parse_nonempty_str(v: Any, ctx: str = "field") -> str:
    if not is_str(v) or not v:
        raise err(422, "validation_failed", f"{ctx} must be non-empty string")
    return v


def parse_criticality(v: Any) -> int:
    if not is_int(v) or v < 1 or v > 5:
        raise err(422, "validation_failed", "criticality must be integer 1-5")
    return v


def parse_severity(v: Any) -> int:
    if not is_int(v) or v < 0 or v > 100:
        raise err(422, "validation_failed", "severity must be integer 0-100")
    return v


def parse_likelihood(v: Any) -> int:
    if not is_int(v) or v < 0 or v > 1000:
        raise err(422, "validation_failed", "likelihood must be integer 0-1000")
    return v


def parse_slots(v: Any) -> int:
    if not is_int(v) or v < 0 or v > 1000:
        raise err(422, "validation_failed", "slots must be integer 0-1000")
    return v


def parse_windows(v: Any) -> list[int]:
    if not isinstance(v, list) or len(v) == 0:
        raise err(422, "validation_failed", "windows must be non-empty list")
    out: list[int] = []
    seen: set[int] = set()
    for item in v:
        if not is_int(item) or item < 0 or item > 6:
            raise err(422, "validation_failed", "windows entries must be integers 0-6")
        if item in seen:
            raise err(422, "validation_failed", "windows must be distinct")
        seen.add(item)
        out.append(item)
    return out


def parse_range(obj: Any, ecosystem: str, ctx: str = "range") -> dict[str, Any]:
    r = expect_object(obj, ctx)
    reject_extra(r, {"introduced", "fixed"}, ctx)
    require_fields(r, {"introduced", "fixed"}, ctx)
    introduced = r["introduced"]
    fixed = r["fixed"]
    if introduced is not None:
        parse_version(introduced, ecosystem, f"{ctx}.introduced")
    if fixed is not None:
        parse_version(fixed, ecosystem, f"{ctx}.fixed")
    if introduced is not None and fixed is not None:
        if not version_lt(ecosystem, introduced, fixed):
            raise err(422, "validation_failed", f"{ctx}.introduced must be < fixed")
    return {"introduced": introduced, "fixed": fixed}


def parse_ranges(v: Any, ecosystem: str) -> list[dict[str, Any]]:
    if not isinstance(v, list) or len(v) < 1 or len(v) > 10:
        raise err(422, "validation_failed", "ranges must be list of 1-10 items")
    return [parse_range(item, ecosystem, f"ranges[{i}]") for i, item in enumerate(v)]


def parse_limit(v: str | None) -> int:
    if v is None:
        return 100
    if not re.fullmatch(r"[0-9]+", v):
        raise err(422, "validation_failed", "limit must be integer")
    n = int(v)
    if n < 1 or n > 500:
        raise err(422, "validation_failed", "limit must be 1-500")
    return n


def parse_as_of(v: str | None) -> int | None:
    if v is None:
        return None
    if not re.fullmatch(r"[0-9]+", v):
        raise err(422, "validation_failed", "as_of must be integer >= 0")
    n = int(v)
    if n < 0:
        raise err(422, "validation_failed", "as_of must be integer >= 0")
    return n


def parse_known(v: str | None) -> int | None:
    if v is None:
        return None
    if not re.fullmatch(r"[0-9]+", v):
        raise err(422, "validation_failed", "known must be integer >= 0")
    n = int(v)
    if n < 0:
        raise err(422, "validation_failed", "known must be integer >= 0")
    return n


def parse_since_strict(v: Any, day: int, ctx: str = "since") -> int:
    if not is_int(v):
        raise err(422, "validation_failed", f"{ctx} must be integer")
    if v < 0 or v > day:
        raise err(422, "validation_failed", f"{ctx} must be from 0 to day")
    return v


def parse_requires(v: Any, ctx: str = "requires", default_ecosystem: str = "plain") -> list[dict[str, Any]]:
    if v is None:
        return []
    if not isinstance(v, list):
        raise err(422, "validation_failed", f"{ctx} must be a list")
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    if default_ecosystem not in ECOSYSTEMS:
        raise err(422, "validation_failed", "invalid default ecosystem")
    for i, item in enumerate(v):
        ro = expect_object(item, f"{ctx}[{i}]")
        reject_extra(ro, {"ecosystem", "package", "version", "range"}, f"{ctx}[{i}]")
        require_fields(ro, {"package"}, f"{ctx}[{i}]")
        if "version" not in ro and "range" not in ro:
            raise err(422, "validation_failed", f"{ctx}[{i}] must include version or range")
        ecosystem = parse_ecosystem_value(ro["ecosystem"], f"{ctx}[{i}].ecosystem") if "ecosystem" in ro else default_ecosystem
        package = parse_name(ro["package"], f"{ctx}[{i}].package")
        key = (ecosystem, package)
        if key in seen:
            raise err(422, "validation_failed", f"duplicate require in {ctx}: {ecosystem}/{package}")
        seen.add(key)
        norm: dict[str, Any] = {"ecosystem": ecosystem, "package": package}
        if "version" in ro:
            norm["version"] = parse_version(ro["version"], ecosystem, f"{ctx}[{i}].version")
        if "range" in ro:
            norm["range"] = parse_range(ro["range"], ecosystem, f"{ctx}[{i}].range")
        out.append(norm)
    return out


def parse_after(v: str | None) -> tuple[str, str] | None:
    if v is None:
        return None
    if not is_str(v) or "/" not in v:
        raise err(422, "validation_failed", "after must be <deployment_id>/<advisory_id>")
    parts = v.split("/")
    if len(parts) != 2:
        raise err(422, "validation_failed", "after must be <deployment_id>/<advisory_id>")
    dep, adv = parts[0], parts[1]
    if not ID_RE.match(dep) or not ID_RE.match(adv):
        raise err(422, "validation_failed", "after ids invalid")
    return (dep, adv)
