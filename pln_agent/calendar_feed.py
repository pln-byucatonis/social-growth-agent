"""The forward calendar: what's coming up per brand, so drafts can point at it ("Next up: …", timeliness score).

Sources, merged and de-duplicated on (date, brand, event name):
  1. config/content_calendar.csv (hand-kept; may be empty).
  2. The feed: JSON files any ops module drops in s3://<PLN_RENDER_BUCKET>/social-agent/calendar/ (FAST airings, live
     events, premieres). The worker refreshes it every 6 hours into settings_kv `calendar:feed`.

Feed file v1: {"version": 1, "source": "fast-airings"|"events"|..., "events": [
    {"date": "YYYY-MM-DD", "brand": "<brand id, show slug or name>", "event_name": "...", "type": "premiere|airing|live|...",
     "notes": "...", "url": "..."}]}
Contract: contracts/calendar_feed.v1.schema.json (a file whose envelope does not match is skipped; a single event
that does not match is dropped and counted in `invalid_events`).
Each file replaces its own events on the next refresh (a source owns one key), so a sender rewrites the whole forward list.
"""
from __future__ import annotations

import json
import os
from datetime import date, timedelta

from . import contracts
from .db import DB, now_iso
from .ingest import load_calendar

PREFIX = "social-agent/calendar/"
KV = "calendar:feed"
HORIZON_DAYS = 120


def _brand_id(v: str) -> str:
    from .ai_inbox import brand_for  # a brand id, show slug or name; unknown falls back to PLN
    return brand_for(v)["brand_id"]


def _clean(e: dict, source: str, today: date) -> dict | None:
    try:
        d = date.fromisoformat(str(e.get("date") or "")[:10])
    except ValueError:
        return None
    name = str(e.get("event_name") or "").strip()[:160]
    if not name or not e.get("brand") or not (today - timedelta(days=1) <= d <= today + timedelta(days=HORIZON_DAYS)):
        return None
    return {"date": d.isoformat(), "brand": str(e["brand"])[:60], "brand_id": _brand_id(str(e["brand"])),
            "event_name": name, "type": str(e.get("type") or "")[:30], "notes": str(e.get("notes") or "")[:300],
            "url": str(e.get("url") or "")[:300], "source": source}


def refresh(db: DB, bucket: str | None = None, lister=None, reader=None, today: date | None = None) -> dict:
    """Read every feed file and store the merged forward list. Returns {events, files, skipped}."""
    from .ai_inbox import _s3_list, _s3_read
    bucket = bucket or os.environ.get("PLN_RENDER_BUCKET")
    if not bucket:
        return {"events": 0, "files": 0, "skipped": ["needs PLN_RENDER_BUCKET"]}
    lister, reader, today = lister or _s3_list, reader or _s3_read, today or date.today()
    events, files, skipped, invalid = [], 0, [], 0
    for key in sorted(k for k in lister(bucket, PREFIX) if k.endswith(".json")):
        try:
            doc = json.loads(reader(bucket, key))
        except (ValueError, OSError) as e:
            skipped.append(f"{key}: {str(e)[:80]}")
            continue
        if not isinstance(doc, dict) or doc.get("version") != 1:
            skipped.append(f"{key}: not a v1 calendar file")
            continue
        envelope, bad = contracts.split("calendar_feed", doc, "events")
        if envelope:
            skipped.append(f"{key}: does not match the calendar feed contract: {envelope[0]}")
            continue
        files += 1
        invalid += len(bad)
        src = str(doc.get("source") or key.rsplit("/", 1)[-1][:-5])[:40]
        events += [c for i, e in enumerate(doc.get("events") or [])
                   if i not in bad and isinstance(e, dict) and (c := _clean(e, src, today))]
    db.kv_set(KV, json.dumps({"at": now_iso(), "events": events}), actor="calendar-feed")
    return {"events": len(events), "files": files, "skipped": skipped, **({"invalid_events": invalid} if invalid else {})}


def feed(db: DB) -> list[dict]:
    try:
        return json.loads(db.kv_get(KV) or "{}").get("events") or []
    except ValueError:
        return []


def calendar(db: DB, csv_path) -> list[dict]:
    """The hand-kept CSV plus the feed; the CSV wins on a duplicate (a person wrote it)."""
    out, seen = [], set()
    for c in list(load_calendar(csv_path)) + feed(db):
        k = (c.get("date"), c.get("brand_id"), (c.get("event_name") or "").lower())
        if c.get("date") and k not in seen:
            seen.add(k)
            out.append(c)
    return sorted(out, key=lambda c: c["date"])
