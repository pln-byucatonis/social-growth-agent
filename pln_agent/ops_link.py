"""Mark the agent's own posts in the ops social store, so every factory post joins its daily numbers there.

The ops ingest (Instagram, Facebook, YouTube) stores every post it finds with origin 'ingested'. For each post the
agent published live, this sets origin 'growth-desk' and adds {"growth": {job_id, variant_id, account_id, brief_id,
autopilot}} to the post's `media` json (contract: contracts/ops_db.json "writes"). (social_post.publish_job_id is an
integer key and our job ids are text, so it stays empty.) Needs: GRANT SELECT, UPDATE (origin, media) ON social_post TO growth_agent. Without it, it reports
the error and changes nothing.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .db import DB

ORIGIN = "growth-desk"
DAYS = 60


def growth_tag(db: DB, job: dict) -> dict:
    """The value merged into social_post.media: {"growth": {...}} (contract: contracts/ops_db.json)."""
    v = db.get("variants", "variant_id", job["variant_id"]) or {}
    auto = bool(db.one("SELECT 1 AS x FROM approvals WHERE variant_id=? AND reviewer='policy:autopilot' AND decision='approve'",
                       [job["variant_id"]]))
    brief = ((v.get("treatment") or {}).get("brief") or {}).get("brief_id")
    return {"growth": {"job_id": job["job_id"], "variant_id": job["variant_id"], "account_id": job["account_id"],
                       "brief_id": str(brief) if brief else None, "autopilot": auto}}


def link(db: DB, ops: DB, days: int = DAYS) -> dict:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
    jobs = {j["platform_post_id"]: j for j in db.all("publish_jobs", "state='published' AND mode='live' AND updated_at >= ?", [since])
            if j.get("platform_post_id")}
    if not jobs:
        return {"linked": 0, "already": 0, "unseen": 0}
    ids = list(jobs)
    rows = ops.query(f"SELECT id, platform_post_id, origin FROM social_post WHERE platform_post_id IN ({','.join('?' for _ in ids)})", ids)
    linked = already = 0
    for r in rows:
        if r.get("origin") == ORIGIN:
            already += 1
            continue
        tag = growth_tag(db, jobs[r["platform_post_id"]])
        ops.execute("UPDATE social_post SET origin=?, media=COALESCE(media, CAST('{}' AS jsonb)) || CAST(? AS jsonb) WHERE id=?",
                    [ORIGIN, json.dumps(tag), r["id"]])
        linked += 1
    return {"linked": linked, "already": already, "unseen": len(ids) - len(rows)}
