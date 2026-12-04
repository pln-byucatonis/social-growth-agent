"""Media inbox: one contract for every ops portal module that sends footage to the Growth Desk.

Layout (bucket PLN_RENDER_BUCKET, prefix config/media_inbox.json `inbox_prefix`):

    social-agent/media/inbox/<source>/<id>.<mp4|mov|m4v|webm>   the media
    social-agent/media/inbox/<source>/<id>.json                 the sidecar, written last

Sidecar, version 1 (the contract: contracts/media_inbox_sidecar.v1.schema.json; a sidecar that does not match it is
skipped with the reason):

    {"version": 1,
     "source": "dam" | "clip-library" | "episodes" | "photos" | ...,   who sent it
     "source_id": "<the sending module's id>",                         stable: sending twice changes nothing
     "brand": "<agent brand id, show slug or brand name>",
     "title": "...", "description": "...",                             what happens: the writers may only use this
     "event_name": "...", "event_date": "YYYY-MM-DD",
     "people": [{"name": "...", "verified": true|false}],              verified = a person confirmed who it is
     "rights": {"pln_owned": true|false, "license": "...", "owner": "...", "territory": ["WORLDWIDE"],
                "music_cleared": true|false},
     "ideas": [{"platform": "...", "hook": "...", "caption": "..."}],   optional copy ideas for the writers' room
     "sent_by": "<portal user>", "sent_at": "<ISO time>"}

Long-form footage: `"kind": "master"` (or a video longer than config/clipper.json `master_min_duration_s`, from
`duration_s`) is registered with the auto-clipper (clipper.py), which finds, cuts and drafts its best moments; the
master itself is never drafted whole. Optional `"transcript_path"`: an .srt/.vtt for the whole master.

Rights: cleared only when the sender confirmed PLN owns the footage (`pln_owned`, recorded with who said so) or
named a licence and owner; anything else arrives blocked in Assets & rights until a person records the licence.
People: names reach copy only when every person is verified (people.py). Stills are skipped for now: the agent
drafts from video. Idempotent: the asset id comes from source + source_id."""
from __future__ import annotations

import json
import os
import re

from . import contracts
from .accounts import canonical_brand_id
from .ai_inbox import _s3_list, _s3_read, brand_for
from .config import CONFIG_DIR
from .db import DB, now_iso

VIDEO = (".mp4", ".mov", ".m4v", ".webm")
STILL = (".jpg", ".jpeg", ".png", ".webp")


class MediaInboxError(ValueError):
    pass


def policy() -> dict:
    return json.loads((CONFIG_DIR / "media_inbox.json").read_text())


def asset_id_for(meta: dict, stem: str) -> str:
    src = re.sub(r"[^a-z0-9-]+", "-", str(meta.get("source") or "inbox").lower()).strip("-")
    sid = re.sub(r"[^a-z0-9-]+", "-", str(meta.get("source_id") or stem.rsplit("/", 1)[-1]).lower()).strip("-")
    return f"in-{src}-{sid}"[:80]


def asset_row(meta: dict, path: str, aid: str, pol: dict) -> dict:
    brand = brand_for(str(meta.get("brand") or "pln"))
    r = meta.get("rights") or {}
    owned = bool(r.get("pln_owned"))
    licensed = bool((r.get("license") or "").strip() and (r.get("owner") or "").strip())
    people = [{"name": str(p.get("name")).strip()[:80], "verified": bool(p.get("verified")), "detected_by": meta.get("source"),
               **({"verified_by": meta.get("sent_by")} if p.get("verified") else {})}
              for p in meta.get("people") or [] if isinstance(p, dict) and str(p.get("name") or "").strip()]
    dur = meta.get("duration_s")
    dur = float(dur) if isinstance(dur, (int, float)) else None
    title = str(meta.get("title") or meta.get("source_id") or aid)[:120]
    who = meta.get("sent_by") or "ops portal"
    return {
        "asset_id": aid, "brand_id": canonical_brand_id(brand), "source_brand_name": brand["name"],
        "title": title, "description": str(meta.get("description") or "")[:2000],
        "media_path": path, "media_present": True, "sha256": str(meta.get("sha256") or ""),
        "content_id": str(meta.get("source_id") or "")[:80], "parent_asset_id": "",
        "provenance": f"sent from ops {meta.get('source')} ({meta.get('source_id')}) by {who} at {meta.get('sent_at', '')}",
        "owner": (pol.get("owner") if owned else r.get("owner")) or "",
        "license": ("PLN-owned (confirmed by " + who + ")") if owned else (r.get("license") or ""),
        "territory": r.get("territory") or (pol.get("territory") if owned else []) or [],
        "rights_expires_at": r.get("expires_at"), "rights_verified": owned or licensed,
        "people_verified": bool(people) and all(p["verified"] for p in people),
        "music_cleared": bool(r.get("music_cleared", owned)),
        "sponsors": [], "sponsor_approved": False, "people": people, "facts": [],
        "moments": [{"start": 0.0, "end": dur, "label": title, "kind": "payoff"}] if dur else [],
        "flags": {}, "series": str(meta.get("event_name") or ""), "event_name": str(meta.get("event_name") or ""),
        "event_date": meta.get("event_date") or None, "duration_s": dur,
        "width": int(meta.get("width") or 0) or None, "height": int(meta.get("height") or 0) or None, "has_audio": True,
        "probe": {"inbox": {"source": meta.get("source"), "source_id": meta.get("source_id"), "sent_by": who,
                            "sent_at": meta.get("sent_at"), "ideas": [i for i in meta.get("ideas") or [] if isinstance(i, dict)][:12]}},
        "transcript": [], "is_sample": False, "ingested_at": now_iso(),
    }


def import_inbox(db: DB, bucket: str | None = None, lister=_s3_list, reader=_s3_read, actor: str = "media-inbox") -> dict:
    bucket = bucket or os.environ.get("PLN_RENDER_BUCKET")
    if not bucket:
        raise MediaInboxError("needs PLN_RENDER_BUCKET")
    pol = policy()
    keys = lister(bucket, pol["inbox_prefix"])
    media = {k.rsplit(".", 1)[0]: k for k in keys if k.lower().endswith(VIDEO + STILL)}
    added, skipped, masters = [], [], []
    for side in (k for k in keys if k.endswith(".json")):
        stem = side[:-5]
        if stem not in media:
            skipped.append({"key": side, "why": "no media next to the sidecar"})
            continue
        if media[stem].lower().endswith(STILL):
            skipped.append({"key": side, "why": "a still: the Growth Desk drafts from video for now"})
            continue
        try:
            meta = json.loads(reader(bucket, side))
        except (ValueError, KeyError) as e:
            skipped.append({"key": side, "why": f"unreadable sidecar: {e}"})
            continue
        version = meta.get("version") if isinstance(meta, dict) else None
        if version != 1:
            skipped.append({"key": side, "why": f"unknown sidecar version {version!r}"})
            continue
        bad = contracts.errors("media_inbox_sidecar", meta)  # contracts/media_inbox_sidecar.v1.schema.json
        if bad:
            skipped.append({"key": side, "why": "sidecar does not match contract v1: " + "; ".join(bad[:3])})
            continue
        aid = asset_id_for(meta, stem)
        if db.get("assets", "asset_id", aid):
            continue
        row = asset_row(meta, f"s3://{bucket}/{media[stem]}", aid, pol)
        db.insert("assets", row, upsert_key="asset_id")
        db.audit(actor, "asset_ingested", "assets", aid, {"source": f"media-inbox/{meta.get('source')}", "sidecar": side,
                                                          "rights_cleared": row["rights_verified"]})
        added.append(aid)
        try:  # long-form footage ("kind": "master", or longer than the clipper's threshold) is clipped, not drafted whole
            from .clipper import register_from_inbox
            if register_from_inbox(db, meta, aid, row["media_path"], actor=actor):
                masters.append(aid)
        except Exception as e:  # noqa: BLE001 — the asset is in; clipping it can be started from the Clipper page
            skipped.append({"key": side, "why": f"imported, but not registered for clipping: {str(e)[:120]}"})
    if added or skipped:
        db.audit(actor, "media_inbox_imported", "assets", "", {"added": len(added), "skipped": skipped[:20]})
    return {"added": added, "skipped": skipped, **({"masters": masters} if masters else {})}
