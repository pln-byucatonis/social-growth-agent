"""Factory gauge: one page that says whether the factory is running.

Posts a day (live), the share approved by autopilot, hours from footage arriving to its first post, what's waiting,
and followers per brand now vs a week ago, and cost per post: model calls and render minutes recorded in the window
(pln_agent/cost.py, at the estimated prices in config/costs.json) over the live posts in it. Only recorded numbers;
anything missing shows as missing."""
from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone

from .db import DB


def _t(x) -> datetime | None:
    if not x:
        return None
    t = x if isinstance(x, datetime) else datetime.fromisoformat(str(x).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def build(db: DB, days: int = 14, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).replace(microsecond=0).isoformat()
    jobs = db.all("publish_jobs", "state='published' AND mode='live' AND updated_at >= ?", [since], order="updated_at")
    per_day: dict[str, int] = {}
    for d in range(days):
        per_day[(now - timedelta(days=days - 1 - d)).date().isoformat()] = 0
    for j in jobs:
        k = _t(j["updated_at"]).date().isoformat()
        if k in per_day:
            per_day[k] += 1
    auto = {r["variant_id"] for r in db.query("SELECT DISTINCT variant_id FROM approvals WHERE reviewer='policy:autopilot' "
                                                "AND decision='approve'")}
    lag = []
    for j in jobs:
        v = db.get("variants", "variant_id", j["variant_id"]) or {}
        a = db.get("assets", "asset_id", v.get("asset_id") or "") or {}
        t0, t1 = _t(a.get("ingested_at")), _t(j["updated_at"])
        if t0 and t1 and t1 >= t0:
            lag.append((t1 - t0).total_seconds() / 3600)
    week = (now - timedelta(days=7)).replace(microsecond=0).isoformat()
    followers = []
    accs = {a["account_id"]: a for a in db.all("accounts")}
    for aid in sorted({r["account_id"] for r in db.query(
            "SELECT DISTINCT account_id FROM metrics WHERE COALESCE(canonical_metric, metric)='followers'")}):
        rows = db.query("SELECT value, captured_at FROM metrics WHERE account_id=? AND COALESCE(canonical_metric, metric)='followers' "
                        "ORDER BY captured_at", [aid])
        if not rows:
            continue
        cur = rows[-1]["value"]
        then = next((r["value"] for r in reversed(rows) if str(r["captured_at"]) <= week), None)
        followers.append({"account_id": aid, "brand_id": (accs.get(aid) or {}).get("brand_id", ""), "now": cur,
                          "week_ago": then, "change": (cur - then) if then is not None and cur is not None else None})
    n = len(jobs)
    from .cost import summary
    try:
        spend = summary(db, since, now.replace(microsecond=0).isoformat())
    except Exception:  # noqa: BLE001 — a missing table never takes the gauge down
        spend = None
    return {
        "cost": spend, "cost_per_post": round(spend["total_usd"] / n, 3) if spend and n else None,
        "days": days, "per_day": per_day, "posts": n, "avg_per_day": round(n / days, 1),
        "last7": sum(list(per_day.values())[-7:]),
        "autopilot_share": round(sum(1 for j in jobs if j["variant_id"] in auto) / n, 2) if n else None,
        "lag_hours_median": round(statistics.median(lag), 1) if lag else None, "lag_n": len(lag),
        "waiting": (db.one("SELECT COUNT(*) AS n FROM variants WHERE state='in_review'") or {}).get("n", 0),
        "scheduled": (db.one("SELECT COUNT(*) AS n FROM schedules WHERE state='scheduled' AND slot_at >= ?",
                             [now.replace(microsecond=0).isoformat()]) or {}).get("n", 0),
        "followers": sorted(followers, key=lambda f: -(f["now"] or 0)),
    }
