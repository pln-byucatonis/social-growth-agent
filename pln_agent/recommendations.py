"""Explainable strategy recommendations (home page, CGO brief, `pln recommend`).

Each recommendation cites its evidence; when there isn't enough data the recommendation is to collect it, not to guess.
Experiments themselves live in growth_lab.py (the old weekly planner that was here wrote 'planned' rows growth_lab
then treated as running, and is gone).
"""
from __future__ import annotations

import statistics
from datetime import datetime, timezone

from .db import DB
from .metrics import NORTH_STAR, post_performance


def _series_perf(db: DB) -> dict[tuple[str, str], list[tuple[str, float]]]:
    out: dict[tuple[str, str], list[tuple[str, float]]] = {}
    for v in db.all("variants", "state='published'", order="updated_at"):
        ns = NORTH_STAR.get(v["platform"], {}).get("metric")
        val = post_performance(db, v["variant_id"]).get(ns)
        if val is not None:
            out.setdefault((v["account_id"], v["series"]), []).append((v["updated_at"], val))
    return out


def recommendations(db: DB, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    recs = []
    if not db.one("SELECT id FROM metrics LIMIT 1"):
        recs.append({"type": "baseline", "priority": "P0",
                     "text": "No analytics imported. Export 30–90 days of native analytics for PLN, CarJitsu, Putt Tour and the "
                             "4 WPL accounts and run `pln metrics import <csv>` before judging any creative or migration choice.",
                     "evidence": "metrics table is empty"})
    for (acc, series), pts in _series_perf(db).items():
        if len(pts) >= 4:
            vals = [v for _, v in pts]
            prior, last = statistics.median(vals[:-3]) if len(vals) > 3 else vals[0], statistics.median(vals[-3:])
            if prior and last < prior * 0.75:
                recs.append({"type": "fatigue", "priority": "P1",
                             "text": f"'{series}' on {acc} is fatiguing: last-3 median {last:.2f} vs prior {prior:.2f}. "
                                     "Rest the series for a week or change the opening beat.",
                             "evidence": f"{len(vals)} measured posts"})
            elif prior and last > prior * 1.25:
                recs.append({"type": "scale", "priority": "P1",
                             "text": f"'{series}' on {acc} is improving ({last:.2f} vs {prior:.2f}); allocate more footage to it.",
                             "evidence": f"{len(vals)} measured posts"})
    # posting gaps on priority accounts (measured from the Creative Intelligence DB)
    for r in db.query("SELECT a.account_id, a.brand_id, a.platform, a.username_original, MAX(p.published_at) AS last "
                      "FROM accounts a LEFT JOIN posts p ON p.account_id = a.account_id "
                      "WHERE a.verification_status = 'oauth_connected' OR p.post_id IS NOT NULL "
                      "GROUP BY a.account_id, a.brand_id, a.platform, a.username_original"):
        if r["brand_id"] not in ("pln", "carjitsu", "putt_tour", "world_putting_league"):
            continue
        try:
            last = datetime.fromisoformat(str(r["last"]).replace("Z", "+00:00")) if r["last"] else None
        except ValueError:
            last = None
        if last and last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        gap = (now - last).days if last else None
        if gap is None or gap > 7:
            recs.append({"type": "posting_gap", "priority": "P0",
                         "text": f"{r['username_original'] or r['account_id']} ({r['platform']}) "
                                 + (f"hasn't posted in {gap} days (last {last.date().isoformat()})." if last
                                    else "has no posts on record in the last 90 days.")
                                 + " Approve drafts from the queue — the audience isn't hearing from us.",
                         "evidence": "posts table (platform ingest)"})
    nowiso = now.replace(microsecond=0).isoformat()
    for s in db.all("schedules", "state='planned' AND slot_at < ?", [nowiso]):
        recs.append({"type": "missed_post", "priority": "P1",
                     "text": f"Planned slot {s['slot_at']} for {s['variant_id']} passed without approval/scheduling.",
                     "evidence": "schedules.state=planned in the past"})
    for s in db.all("schedules", "state='missed'"):
        recs.append({"type": "missed_post", "priority": "P1", "text": f"{s['variant_id']} was blocked at publish time; see job error.",
                     "evidence": "schedules.state=missed"})
    partner: dict[str, int] = {}
    blocked: dict[str, tuple[list[str], int]] = {}
    for v in (db.decode("variants", r) for r in db.query(
            "SELECT asset_id, risk_flags FROM variants WHERE state IN ('in_review','needs_fix')")):
        rf = v.get("risk_flags") or {}
        if "paid_partnership" in rf.get("review_flags", []):
            partner[v["asset_id"]] = partner.get(v["asset_id"], 0) + 1
        if rf.get("blockers"):
            blocked[v["asset_id"]] = (rf["blockers"], blocked.get(v["asset_id"], ([], 0))[1] + 1)
    for aid, n in partner.items():
        recs.append({"type": "partnership_approval", "priority": "P0",
                     "text": f"{aid}: {n} pending variants carry a paid partnership — two-person signoff + platform disclosure toggle required.",
                     "evidence": "rights.review_flags"})
    for aid, (rb, n) in blocked.items():
        recs.append({"type": "rights_blocker", "priority": "P0", "text": f"{aid} ({n} variants blocked): {'; '.join(rb)}",
                     "evidence": "rights gate"})
    # supply: P0 brands with few ready assets
    for brand in ("pln", "carjitsu", "putt_tour"):
        n = db.one("SELECT COUNT(*) AS n FROM assets WHERE brand_id=? AND rights_verified=? AND media_present=?", [brand, True, True])["n"]
        if n < 5:
            recs.append({"type": "supply", "priority": "P0",
                         "text": f"{brand}: only {n} licensed assets with media on hand. Native short-video growth needs a "
                                 "steady clip supply: request ≥10 annotated moments/week from production.",
                         "evidence": "assets table"})
    return recs
