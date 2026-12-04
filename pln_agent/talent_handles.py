"""Athletes' social handles, from the ops portal (s3://<PLN_RENDER_BUCKET>/social-agent/talent/handles.json, v1:
{"version": 1, "people": [{"person_id", "name", "aliases": [...], "handles": {"instagram": "@x", ...}}]}).
Contract: contracts/talent_handles.v1.schema.json (a person entry that does not match it is dropped).
Refreshed every 6 hours into settings_kv `talent:handles`. The writers may tag a person only when a person confirmed
they're in the clip (pln_agent/people.py) and only on a platform where that person has a handle."""
from __future__ import annotations

import json
import os

KEY_S3 = "social-agent/talent/handles.json"
KV = "talent:handles"


def _norm(s: str) -> str:
    return " ".join((s or "").lower().split())


def refresh(db, bucket: str | None = None, reader=None) -> dict:
    from .ai_inbox import _s3_read
    bucket = bucket or os.environ.get("PLN_RENDER_BUCKET")
    if not bucket:
        return {"people": 0, "skipped": "needs PLN_RENDER_BUCKET"}
    try:
        doc = json.loads((reader or _s3_read)(bucket, KEY_S3))
    except Exception as e:  # noqa: BLE001: no file yet is normal
        return {"people": 0, "skipped": str(e)[:120]}
    if not isinstance(doc, dict) or doc.get("version") != 1:
        return {"people": 0, "skipped": "not a v1 handles file"}
    from . import contracts
    envelope, bad = contracts.split("talent_handles", doc, "people")
    if envelope:
        return {"people": 0, "skipped": f"does not match the talent handles contract: {envelope[0]}"}
    people = [p for i, p in enumerate(doc.get("people") or [])
              if i not in bad and isinstance(p, dict) and p.get("name") and isinstance(p.get("handles"), dict)]
    db.kv_set(KV, json.dumps(people), "talent-handles")
    return {"people": len(people), **({"invalid": len(bad)} if bad else {})}


def handle_for(db, name: str, platform: str) -> str:
    try:
        people = json.loads(db.kv_get(KV) or "[]")
    except ValueError:
        return ""
    n = _norm(name)
    for p in people:
        if n in {_norm(p["name"]), *(_norm(a) for a in p.get("aliases") or [])}:
            h = str((p.get("handles") or {}).get(platform) or "").strip()
            return ("@" + h.lstrip("@")) if h else ""
    return ""
