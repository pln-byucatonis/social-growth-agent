#!/usr/bin/env python3
"""Post-deploy smoke test for the agent service (stdlib only).

Checks, retrying for up to --timeout seconds (App Runner can take a moment to route to new instances):
  1. GET  /healthz          -> 200 with JSON {"ok": true} (also exercises the database: healthz reads the kill switch)
  2. POST /internal/tick    -> 401 without a key (auth middleware is in front of the app; nothing runs)

Usage: python scripts/smoke.py https://mrcgdq8d2e.us-east-1.awsapprunner.com [--timeout 180]
Exit 0 when every check passes, 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def fetch(url: str, method: str = "GET") -> tuple[int, bytes]:
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None,
                                 headers={"User-Agent": "pln-smoke/1"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def check_health(base: str) -> str | None:
    status, body = fetch(f"{base}/healthz")
    if status != 200:
        return f"/healthz returned {status}"
    try:
        data = json.loads(body)
    except ValueError:
        return "/healthz did not return JSON"
    if data.get("ok") is not True:
        return f"/healthz ok != true: {data}"
    print(f"  /healthz: {data}")
    return None


def check_auth(base: str) -> str | None:
    status, _ = fetch(f"{base}/internal/tick", method="POST")
    return None if status == 401 else f"POST /internal/tick without a key returned {status}, expected 401"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("base_url")
    ap.add_argument("--timeout", type=float, default=180)
    a = ap.parse_args(argv)
    base = a.base_url.rstrip("/")
    deadline = time.monotonic() + a.timeout
    attempt = 0
    while True:
        attempt += 1
        try:
            errors = [e for e in (check_health(base), check_auth(base)) if e]
        except (urllib.error.URLError, OSError) as e:
            errors = [f"request failed: {e}"]
        if not errors:
            print(f"smoke OK: {base} (attempt {attempt})")
            return 0
        print(f"attempt {attempt}: " + "; ".join(errors), flush=True)
        if time.monotonic() >= deadline:
            print(f"smoke FAILED: {base}", file=sys.stderr)
            return 1
        time.sleep(10)


if __name__ == "__main__":
    sys.exit(main())
