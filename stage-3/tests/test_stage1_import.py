import json
import os
import pathlib
import sys
import urllib.error
import urllib.request

BASE_URL = os.environ.get("BASE_URL", "http://localhost:18080")
FIXTURE = pathlib.Path(__file__).with_name("stage1_export.json")


def call(method, path, body=None, token=None, idem=None):
    headers = {}
    data = None
    if body is not None:
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    if idem:
        headers["Idempotency-Key"] = idem
    req = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, (json.loads(raw) if raw else None)


def check(label, condition):
    if not condition:
        raise AssertionError(label)
    print("PASS " + label)


def main():
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    check("fixture is a real stage-1 export", payload["format"] == "exposure-stage1" and payload["version"] == 1)

    status, body = call("POST", "/_test/import", payload)
    check("POST /_test/import returns 204", status == 204 and body is None)

    status, exported = call("GET", "/_test/export")
    check("GET /_test/export returns 200 stage-3 document", status == 200 and exported["format"] == "exposure-stage3" and exported["version"] == 3)

    records = []
    records.extend(exported["deployments"][0]["packages"])
    records.extend(exported["releases"])
    records.extend(exported["advisories"])
    records.extend(exported["plans"][0]["upgrades"])
    records.extend(exported["exposures"])
    check("all package-bearing records default to plain", all(r["ecosystem"] == "plain" for r in records))
    check("imported releases default requires=[]", all(r.get("requires") == [] for r in exported["releases"]))
    check("imported exposures default via=[]", all(r.get("via") == [] for r in exported["exposures"]))
    check("as_of_floor set from stage-1 import", exported.get("as_of_floor") == exported.get("max_day"))

    check("exposures preserved", exported["exposures"][0]["opened_day"] == 2 and exported["exposures"][0]["fix_by"] == 32)
    check("plans preserved", exported["plans"][0]["upgrades"][0]["version"] == "1.2.0")

    status, replay = call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 1},
                          token="feedtok1", idem="r1")
    expected = next(i["response"] for i in payload["idempotency"] if i["idem_key"] == "r1")
    check("pre-export response replayed exactly", status == 201 and replay == expected)

    status, roundtrip = call("POST", "/_test/import", exported)
    check("stage-3 round-trip still accepted", status == 204 and roundtrip is None)

    print("ALL STAGE-1 IMPORT REGRESSION CHECKS PASSED")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("FAIL", e)
        sys.exit(1)
