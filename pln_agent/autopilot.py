"""Autopilot lanes: routine posts go out without a person; people review only the exceptions.

A lane is one account x one format (e.g. carjitsu Instagram reels). A lane may post on its own when ALL of:
  * a person has switched the lane on (nothing is on by default), and the global autopilot switch is on;
  * the lane's last STREAK_BAR human decisions were all approvals (any reject or pull-back breaks the streak);
and each post on its own clears the bar:
  * the writers' room critic scored it CRITIC_BAR/10 or better (4 of 5);
  * none of the exceptions below, which always go to a person.

Exceptions: sponsor content, any rights blocker or review flag, people named but not confirmed, a market/PREDCT
(gambling-flagged) clip, validation errors, a post the writers' room hasn't scored, a lane with no history, and a
post in an arm of a running Growth Lab test that changes the copy (caption, angle, hook style): its words are the
untested side of a test, not a known-good variant, so a person reads them.

Every autopilot approval is recorded with reviewer `policy:autopilot`, booked into the next open slot, listed on
the Autopilot page and can be pulled back until it publishes. A pull-back counts as a reject, so the lane's
streak resets and it stops posting on its own until people have approved STREAK_BAR in a row again.
Publishing still needs every live gate (dry-run off, publishing on, account authorized, kill switch off).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .db import DB, now_iso

STREAK_BAR = 20      # human approvals in a row before a lane may post on its own (owner's decision, Dec 2026)
CRITIC_BAR = 8.0     # writers' room critic, 0-10 (4 of 5)
REVIEWER = "policy:autopilot"
SWITCH = "autopilot:on"          # global switch, off unless a person turns it on
LANE = "autopilot:lane:"         # + account_id|format -> {"on": bool, "by", "at"}
MAX_PER_RUN = 20


def lane_of(v: dict) -> str:
    return f"{v['account_id']}|{v.get('format') or 'post'}"


def _decisions(db: DB, lane: str, limit: int) -> list[dict]:
    acct, fmt = lane.split("|", 1)
    return db.query("SELECT a.decision, a.reviewer, a.at FROM approvals a JOIN variants v ON v.variant_id=a.variant_id "
                    "WHERE v.account_id=? AND COALESCE(NULLIF(v.format, ''), 'post')=? AND a.reviewer NOT LIKE 'policy:%' "
                    "ORDER BY a.at DESC", [acct, fmt])[:limit]


def streak(db: DB, lane: str) -> int:
    """Human approvals in a row, newest first, until a reject or pull-back."""
    n = 0
    for d in _decisions(db, lane, STREAK_BAR + 50):
        if d["decision"] != "approve":
            break
        n += 1
    return n


def critic_score(v: dict) -> float | None:
    room = (v.get("treatment") or {}).get("writers_room") or {}
    drafts, i = room.get("drafts") or [], room.get("pick", -1)
    if room.get("status") != "done" or not 0 <= i < len(drafts):
        return None
    s = drafts[i].get("score")
    return float(s) if s is not None else None


def exceptions(db: DB, v: dict) -> list[str]:
    """Why this post needs a person (empty: autopilot may take it)."""
    from .rights import evaluate
    a = db.get("assets", "asset_id", v["asset_id"]) or {}
    why = []
    if a.get("sponsors"):
        why.append("sponsor content")
    r = evaluate(a)
    if r.blockers or r.review_flags:
        why.append("rights: " + "; ".join((r.blockers or []) + (r.review_flags or []))[:120])
    if a.get("people") and not a.get("people_verified"):
        why.append("names not confirmed")
    if (a.get("flags") or {}).get("gambling"):
        why.append("market (PREDCT) clip")
    if (v.get("validation") or {}).get("errors"):
        why.append("validation errors")
    test = in_copy_test(db, v["variant_id"])
    if test:
        why.append(f"copy under test ({test['variable']} experiment {test['experiment_id']}, arm {test['arm']})")
    s = critic_score(v)
    if s is None:
        why.append("not scored by the writers' room")
    elif s < CRITIC_BAR:
        why.append(f"critic {s:g} < {CRITIC_BAR:g}")
    return why


def in_copy_test(db: DB, vid: str) -> dict | None:
    from .growth_lab import COPY_VARIABLES
    qs = ",".join("?" for _ in COPY_VARIABLES)
    return db.one("SELECT a.arm, e.experiment_id, e.variable FROM experiment_arms a JOIN experiments e ON e.experiment_id=a.experiment_id "
                  f"WHERE a.variant_id=? AND e.status='running' AND e.variable IN ({qs})", [vid, *COPY_VARIABLES])


def is_on(db: DB) -> bool:
    return (db.kv_get(SWITCH, "") or "") == "on"


def lane_on(db: DB, lane: str) -> bool:
    try:
        return bool(json.loads(db.kv_get(LANE + lane, "") or "{}").get("on"))
    except ValueError:
        return False


def set_lane(db: DB, lane: str, on: bool, actor: str) -> None:
    db.kv_set(LANE + lane, json.dumps({"on": bool(on), "by": actor, "at": now_iso()}), actor)
    db.audit(actor, "autopilot_lane_" + ("on" if on else "off"), "lanes", lane, {})


def set_switch(db: DB, on: bool, actor: str) -> None:
    db.kv_set(SWITCH, "on" if on else "off", actor)
    db.audit(actor, "autopilot_" + ("on" if on else "off"), "settings_kv", SWITCH, {})


def lanes(db: DB) -> list[dict]:
    """Every lane with drafts or history: streak, whether it qualifies, whether a person switched it on."""
    seen: dict[str, dict] = {}
    for v in db.query("SELECT account_id, format, state FROM variants WHERE state IN ('in_review','approved','scheduled','published')"):
        lane = lane_of(v)
        seen.setdefault(lane, {"lane": lane, "account_id": v["account_id"], "format": v.get("format") or "post", "waiting": 0})
        if v["state"] == "in_review":
            seen[lane]["waiting"] += 1
    for k in db.kv_prefix(LANE):
        lane = k["key"][len(LANE):]
        acct, fmt = lane.split("|", 1)
        seen.setdefault(lane, {"lane": lane, "account_id": acct, "format": fmt, "waiting": 0})
    out = []
    for L in seen.values():
        s = streak(db, L["lane"])
        out.append({**L, "streak": s, "qualifies": s >= STREAK_BAR, "on": lane_on(db, L["lane"])})
    return sorted(out, key=lambda x: (not x["on"], not x["qualifies"], -x["streak"], x["lane"]))


def run(db: DB, settings, actor: str = REVIEWER) -> dict:
    """Approve and book what the switched-on, qualifying lanes may post. Returns {approved, held}."""
    if not is_on(db):
        return {"approved": [], "held": [], "off": True}
    from .runsheet import approve_and_book
    from .workflow import WorkflowError, kill_switch_on
    if kill_switch_on(db):
        return {"approved": [], "held": [], "off": True}
    ok_lanes: dict[str, bool] = {}
    approved, held = [], []
    for v in db.all("variants", "state='in_review'", order="updated_at"):
        lane = lane_of(v)
        if lane not in ok_lanes:
            ok_lanes[lane] = lane_on(db, lane) and streak(db, lane) >= STREAK_BAR
        if not ok_lanes[lane]:
            continue
        why = exceptions(db, v)
        if why:
            held.append({"variant_id": v["variant_id"], "why": why})
            continue
        try:
            r = approve_and_book(db, settings, v["variant_id"], REVIEWER, "autopilot: " + lane)
        except WorkflowError as e:
            held.append({"variant_id": v["variant_id"], "why": [str(e)[:160]]})
            continue
        approved.append({"variant_id": v["variant_id"], "booked": bool(r.get("booked")), "slot": str(r.get("slot") or "")})
        if len(approved) >= MAX_PER_RUN:
            break
    return {"approved": approved, "held": held}


def recent(db: DB, days: int = 7) -> list[dict]:
    """What autopilot approved lately, with where each post is now."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
    rows = db.query("SELECT a.variant_id, a.at, v.account_id, v.format, v.hook, v.state, v.render_path "
                    "FROM approvals a JOIN variants v ON v.variant_id=a.variant_id "
                    "WHERE a.reviewer=? AND a.decision='approve' AND a.at>=? ORDER BY a.at DESC", [REVIEWER, since])
    out = []
    for r in rows:
        sch = db.all("schedules", "variant_id=? AND state='scheduled'", [r["variant_id"]], order="slot_at", limit=1)
        out.append({**r, "slot_at": sch[0]["slot_at"] if sch else None, "can_pull": r["state"] in ("approved", "scheduled")})
    return out


def pull_back(db: DB, vid: str, actor: str, note: str = "") -> None:
    """Take an autopilot post back before it publishes: unschedule, back to review, and break the lane's streak."""
    from .runsheet import unschedule
    v = db.get("variants", "variant_id", vid)
    if not v or v["state"] not in ("approved", "scheduled"):
        raise ValueError("only a post that hasn't published can be pulled back")
    if v["state"] == "scheduled":
        unschedule(db, vid, actor)
    db.insert("approvals", {"variant_id": vid, "decision": "reject", "reviewer": actor,
                            "note": ("pulled back from autopilot: " + note).strip(": "), "caption_hash": v.get("caption_hash"),
                            "at": now_iso()})
    db.update("variants", "variant_id", vid, {"state": "in_review", "updated_at": now_iso()})
    db.audit(actor, "autopilot_pull_back", "variants", vid, {"lane": lane_of(v), "note": note})
