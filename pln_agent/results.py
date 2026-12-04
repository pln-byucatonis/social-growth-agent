"""Results on the post card: what a published post did at 24 h, 72 h and 7 days, next to what's typical for its
account. Reads the `metrics` table (ops social import and the agent's own platform collectors), matching rows by
variant or by the platform post id the publisher recorded. Missing numbers stay missing; nothing is estimated."""
from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone

from .db import DB

CHECKPOINTS = ("24h", "72h", "7d")
SHOWN = ("views", "reach", "likes", "comments", "shares", "saves", "follows")


def _best(rows: list[dict]) -> dict[tuple[str, str], float]:
    """(checkpoint, family) -> value; counts are cumulative, so repeated captures keep the highest."""
    out: dict[tuple[str, str], float] = {}
    for r in rows:
        fam = r.get("canonical_metric") or r.get("metric")
        if r.get("checkpoint") not in CHECKPOINTS or fam not in SHOWN or r.get("value") is None:
            continue
        k = (r["checkpoint"], fam)
        out[k] = max(out.get(k, float("-inf")), float(r["value"]))
    return out


def _post_ids(db: DB, vid: str) -> list[str]:
    return [j["platform_post_id"] for j in db.all("publish_jobs", "variant_id=? AND state='published' AND mode='live'", [vid])
            if j.get("platform_post_id")]


def typical(db: DB, account_id: str, exclude: set[str] = frozenset()) -> dict[tuple[str, str], float]:
    """The account's median per (checkpoint, family) across its posts."""
    per_post: dict[str, list[dict]] = {}
    for r in db.all("metrics", "account_id=? AND platform_post_id IS NOT NULL AND platform_post_id <> ''", [account_id]):
        if r["platform_post_id"] not in exclude:
            per_post.setdefault(r["platform_post_id"], []).append(r)
    cols: dict[tuple[str, str], list[float]] = {}
    for rows in per_post.values():
        for k, v in _best(rows).items():
            cols.setdefault(k, []).append(v)
    return {k: statistics.median(v) for k, v in cols.items() if len(v) >= 3}


def for_post(db: DB, vid: str, base: dict | None = None) -> dict | None:
    """{'post_ids', 'grid': {checkpoint: {family: {'value', 'vs'}}}, 'latest', 'headline'} or None when not published."""
    pids = _post_ids(db, vid)
    v = db.get("variants", "variant_id", vid) or {}
    if not pids:
        return None
    rows = db.all("metrics", "variant_id=?", [vid])
    seen = {r["id"] for r in rows if r.get("id") is not None}
    for pid in pids:
        rows += [r for r in db.all("metrics", "platform_post_id=?", [pid]) if r.get("id") not in seen]
    best = _best(rows)
    base = typical(db, v.get("account_id") or "", exclude=set(pids)) if base is None else base
    grid: dict[str, dict] = {}
    for (ck, fam), val in best.items():
        t = base.get((ck, fam))
        grid.setdefault(ck, {})[fam] = {"value": val, "vs": round(val / t, 2) if t else None}
    latest = next((ck for ck in reversed(CHECKPOINTS) if ck in grid), None)
    head = None
    if latest:
        cell = grid[latest].get("views") or grid[latest].get("reach")
        if cell:
            head = {"checkpoint": latest, "metric": "views" if "views" in grid[latest] else "reach", **cell}
    job = db.all("publish_jobs", "variant_id=? AND state='published'", [vid], order="updated_at DESC", limit=1)
    return {"post_ids": pids, "grid": grid, "latest": latest, "headline": head,
            "permalink": (job[0].get("permalink") if job else "") or ""}


def recent(db: DB, days: int = 14, accounts: set[str] | None = None, limit: int = 20) -> list[dict]:
    """Our live posts from the last `days` days, newest first, each with its headline result."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    jobs = db.all("publish_jobs", "state='published' AND mode='live' AND updated_at >= ?", [since], order="updated_at DESC", limit=200)
    out, bases = [], {}
    for j in jobs:
        if accounts and j["account_id"] not in accounts:
            continue
        if j["account_id"] not in bases:
            bases[j["account_id"]] = typical(db, j["account_id"])
        r = for_post(db, j["variant_id"], bases[j["account_id"]]) or {}
        v = db.get("variants", "variant_id", j["variant_id"]) or {}
        out.append({"variant_id": j["variant_id"], "account_id": j["account_id"], "hook": v.get("hook") or "",
                    "posted_at": j["updated_at"], "permalink": j.get("permalink") or "", "headline": r.get("headline"),
                    "grid": r.get("grid") or {}})
        if len(out) >= limit:
            break
    return out
