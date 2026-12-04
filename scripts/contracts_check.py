#!/usr/bin/env python3
"""Check JSON files against the Growth Desk ↔ ops portal contracts (contracts/*.json, JSON Schema 2020-12).

    python scripts/contracts_check.py FILE_OR_S3 [...] [--contract NAME]
    python scripts/contracts_check.py s3://pln-dam/social-agent/calendar/ops-events.json
    python scripts/contracts_check.py s3://pln-dam/social-agent/media/inbox/          # every .json under the prefix
    python scripts/contracts_check.py sidecar.json --contract media_inbox_sidecar
    cat handles.json | python scripts/contracts_check.py - --contract talent_handles
    python scripts/contracts_check.py --list

Without --contract the contract is picked from the S3 key / path (media/inbox → media_inbox_sidecar, calendar/ →
calendar_feed, talent/handles.json → talent_handles, episodes/ or "schema": "pln-episode-clip/1" →
episode_clip_sidecar). S3 reads use the default AWS credentials (boto3). Exit status: 0 all valid, 1 any invalid,
2 usage / read errors. Needs `pip install jsonschema` (and boto3 for s3://).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
FILES = {
    "media_inbox_sidecar": "media_inbox_sidecar.v1.schema.json",
    "calendar_feed": "calendar_feed.v1.schema.json",
    "talent_handles": "talent_handles.v1.schema.json",
    "episode_clip_sidecar": "episode_clip_sidecar.v1.schema.json",
    "ops_db": "ops_db.json",
}


def guess(where: str, doc) -> str | None:
    if isinstance(doc, dict) and doc.get("schema") == "pln-episode-clip/1":
        return "episode_clip_sidecar"
    w = where.lower()
    for needle, name in (("/media/inbox/", "media_inbox_sidecar"), ("/calendar/", "calendar_feed"),
                         ("talent/handles", "talent_handles"), ("/episodes/", "episode_clip_sidecar")):
        if needle in w:
            return name
    base = w.rsplit("/", 1)[-1]
    return next((n for n in FILES if base.startswith(n)), None)


def _s3(url: str) -> list[tuple[str, bytes]]:
    import boto3
    bucket, _, key = url[5:].partition("/")
    s3 = boto3.client("s3")
    if key and not key.endswith("/"):
        return [(url, s3.get_object(Bucket=bucket, Key=key)["Body"].read())]
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=key):
        for o in page.get("Contents", []):
            if o["Key"].endswith(".json"):
                out.append((f"s3://{bucket}/{o['Key']}", s3.get_object(Bucket=bucket, Key=o["Key"])["Body"].read()))
    return out


def sources(arg: str) -> list[tuple[str, bytes]]:
    if arg == "-":
        return [("<stdin>", sys.stdin.buffer.read())]
    if arg.startswith("s3://"):
        return _s3(arg)
    p = Path(arg)
    if p.is_dir():
        return [(str(f), f.read_bytes()) for f in sorted(p.rglob("*.json"))]
    return [(str(p), p.read_bytes())]


def check(where: str, raw: bytes, contract: str | None, validators: dict) -> tuple[bool, str]:
    try:
        doc = json.loads(raw)
    except ValueError as e:
        return False, f"FAIL {where}: not JSON ({e})"
    name = contract or guess(where, doc)
    if not name:
        return False, f"FAIL {where}: which contract? pass --contract ({', '.join(FILES)})"
    errs = sorted(validators[name].iter_errors(doc), key=lambda e: list(map(str, e.absolute_path)))
    if not errs:
        return True, f"ok   {where} ({name} v{validators[name].schema.get('version')})"
    lines = [f"FAIL {where} ({name}): {len(errs)} problem(s)"]
    lines += [f"     {'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message[:200]}" for e in errs[:20]]
    return False, "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="*", help="files, folders, s3:// keys or prefixes, or - for stdin")
    ap.add_argument("--contract", choices=sorted(FILES))
    ap.add_argument("--list", action="store_true", help="list the contracts")
    a = ap.parse_args(argv)
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        print("needs: pip install jsonschema", file=sys.stderr)
        return 2
    schemas = {n: json.loads((CONTRACTS / f).read_text()) for n, f in FILES.items()}
    if a.list or not a.paths:
        for n, f in FILES.items():
            s = schemas[n]
            print(f"{n:<22} v{s.get('version')}  contracts/{f}  {s.get('x-location') or ''}")
        return 0 if a.list else 2
    validators = {n: Draft202012Validator(s) for n, s in schemas.items()}
    bad = 0
    for arg in a.paths:
        try:
            items = sources(arg)
        except Exception as e:  # noqa: BLE001
            print(f"FAIL {arg}: could not read ({type(e).__name__}: {e})", file=sys.stderr)
            return 2
        if not items:
            print(f"     {arg}: no .json files")
        for where, raw in items:
            ok, msg = check(where, raw, a.contract, validators)
            bad += not ok
            print(msg)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
