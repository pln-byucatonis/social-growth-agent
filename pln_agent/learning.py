"""Results that change the output: which hook angles win on each account, by what the posts actually did.

For each account, the angle the writers' room picked for every live post in the last LOOKBACK_DAYS is paired with that
post's headline result against the account's typical post (pln_agent/results.py: views, else reach, at the latest
checkpoint). An angle needs MIN_POSTS posts before anything is said. The writers get one line: lean on the angles that
beat typical, avoid the ones that trail it. Recomputed weekly into settings_kv `learning:angles:<account>`.
"""
from __future__ import annotations

import json
import statistics
from datetime import datetime, timedelta, timezone

from .db import DB, now_iso

LOOKBACK_DAYS = 90
MIN_POSTS = 3
WIN, LOSE = 1.15, 0.85  # median vs-typical ratio above / below which an angle is called out
KEY = "learning:angles:"
EVERY_DAYS = 7


def _angle(v: dict) -> str | None:
    room = (v.get("treatment") or {}).get("writers_room") or {}
    i, drafts = room.get("pick", -1), room.get("drafts") or []
    if 0 <= i < len(drafts):
        a = (drafts[i].get("angle") or "").split(":")[0].strip().lower()
        return a or None
    return None


def angles(db: DB, account_id: str, now: datetime | None = None) -> dict:
    from .results import for_post, typical
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=LOOKBACK_DAYS)).replace(microsecond=0).isoformat()
    jobs = db.all("publish_jobs", "state='published' AND mode='live' AND account_id=? AND updated_at >= ?", [account_id, since])
    base = typical(db, account_id)
    by: dict[str, list[float]] = {}
    for j in jobs:
        v = db.get("variants", "variant_id", j["variant_id"]) or {}
        a = _angle(v)
        res = for_post(db, j["variant_id"], base=base) if a else None
        vs = ((res or {}).get("headline") or {}).get("vs")
        if a and vs is not None:
            by.setdefault(a, []).append(float(vs))
    stats = {a: {"n": len(x), "median_vs": round(statistics.median(x), 2)} for a, x in by.items() if len(x) >= MIN_POSTS}
    return {"account_id": account_id, "at": now_iso(), "angles": stats,
            "win": sorted([a for a, s in stats.items() if s["median_vs"] >= WIN], key=lambda a: -stats[a]["median_vs"]),
            "lose": sorted([a for a, s in stats.items() if s["median_vs"] <= LOSE], key=lambda a: stats[a]["median_vs"])}


def refresh(db: DB, force: bool = False) -> dict:
    out = {}
    for acc in {j["account_id"] for j in db.query("SELECT DISTINCT account_id FROM publish_jobs WHERE state='published' AND mode='live'")}:
        raw = db.kv_get(KEY + acc)
        if raw and not force:
            try:
                at = datetime.fromisoformat(json.loads(raw)["at"])
                if datetime.now(timezone.utc) - (at if at.tzinfo else at.replace(tzinfo=timezone.utc)) < timedelta(days=EVERY_DAYS):
                    continue
            except (ValueError, KeyError):
                pass
        r = angles(db, acc)
        db.kv_set(KEY + acc, json.dumps(r), "learning")
        out[acc] = {"win": r["win"], "lose": r["lose"]}
    return out


def writer_line(db: DB, account_id: str) -> str:
    try:
        r = json.loads(db.kv_get(KEY + account_id) or "{}")
    except ValueError:
        return ""
    st = r.get("angles") or {}
    fmt = lambda a: f"{a} ({st[a]['median_vs']}x typical over {st[a]['n']} posts)"  # noqa: E731
    parts = []
    if r.get("win"):
        parts.append("angles that beat this account's typical post: " + "; ".join(fmt(a) for a in r["win"]))
    if r.get("lose"):
        parts.append("angles that trail it, avoid unless the clip demands it: " + "; ".join(fmt(a) for a in r["lose"]))
    return ("What this account's results say — " + ". ".join(parts) + ".") if parts else ""
