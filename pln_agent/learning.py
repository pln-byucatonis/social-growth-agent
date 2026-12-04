"""Results that change the output: which hook angles win on each account, by what the posts actually did.

For each account, the angle the writers' room picked for every live post in the last LOOKBACK_DAYS is paired with that
post's headline result against the account's typical post (pln_agent/results.py: views, else reach, at the latest
checkpoint). An angle needs MIN_POSTS posts before anything is said. The writers get one line: lean on the angles that
beat typical, avoid the ones that trail it. Recomputed weekly into settings_kv `learning:angles:<account>`.

Controlled tests outrank this: a Growth Lab winner on `angle`, `caption` or `hook_style` (settings_kv
`learning:experiments:<account>`, written by growth_lab.feed) is told to the writers as tested, and where the
observational angle stats disagree with a tested angle, the test wins (`merge`).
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
        r = merge(angles(db, acc), _tests(db, acc))
        db.kv_set(KEY + acc, json.dumps(r), "learning")
        out[acc] = {"win": r["win"], "lose": r["lose"]}
    return out


def _tests(db: DB, account_id: str) -> dict:
    from .growth_lab import tested
    return {k: v for k, v in tested(db, account_id).items() if k in ("angle", "caption", "hook_style")}


def merge(obs: dict, tests: dict) -> dict:
    """Observational angle stats with experiment winners on top: a tested winner is never told to avoid,
    a tested loser is never told to lean on."""
    r = dict(obs)
    t = tests.get("angle")
    if t:
        r["win"] = [a for a in (r.get("win") or []) if a != t["loser"]]
        r["lose"] = [a for a in (r.get("lose") or []) if a != t["winner"]]
    r["tested"] = tests
    return r


def _pct(x: dict) -> str:
    return f"{x['lift']:.0%} (n={x['n_winner']} vs {x['n_loser']})"


def tested_line(tests: dict) -> str:
    parts = []
    if (t := tests.get("angle")):
        parts.append(f"the '{t['winner']}' angle beat '{t['loser']}' by {_pct(t)}")
    if (t := tests.get("caption")):
        parts.append(f"{t['winner'].replace('_', ' ')} captions beat {t['loser'].replace('_', ' ')} captions by {_pct(t)}")
    if (t := tests.get("hook_style")):
        parts.append(f"'{t['winner']}' hooks beat '{t['loser']}' hooks by {_pct(t)}")
    return ("Tested on this account (controlled experiments — follow these): " + "; ".join(parts) + ".") if parts else ""


def writer_line(db: DB, account_id: str) -> str:
    try:
        r = json.loads(db.kv_get(KEY + account_id) or "{}")
    except ValueError:
        r = {}
    r = merge(r, _tests(db, account_id))  # a test that concluded since the weekly refresh counts now
    st = r.get("angles") or {}
    fmt = lambda a: f"{a} ({st[a]['median_vs']}x typical over {st[a]['n']} posts)" if a in st else a  # noqa: E731
    parts = []
    if r.get("win"):
        parts.append("angles that beat this account's typical post: " + "; ".join(fmt(a) for a in r["win"]))
    if r.get("lose"):
        parts.append("angles that trail it, avoid unless the clip demands it: " + "; ".join(fmt(a) for a in r["lose"]))
    obs = ("What this account's results say — " + ". ".join(parts) + ".") if parts else ""
    return " ".join(x for x in (tested_line(r["tested"]), obs) if x)
