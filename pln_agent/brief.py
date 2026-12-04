"""Briefs: a person says what they want in plain words (brand, goal, date, clips, how many) and gets planned drafts.

Each chosen clip gets an editorial pack. The pack's drafts for accounts the team works carry the brief: the goal goes to
the writers' room as notes, so the copy is written to it, and the run sheet shows which brief a draft came from."""
from __future__ import annotations

import uuid
from datetime import date, datetime

from .config import Settings
from .db import DB, now_iso
from .rights import evaluate

MAX_COUNT = 20
DONE = ("scheduled", "publishing", "published", "simulated")


def candidates(db: DB, brand_id: str, limit: int = 60) -> list[dict]:
    """Rights-clear clips for the brand, freshest first; those already drafted recently sink."""
    rows = [a for a in db.all("assets", "brand_id=? AND media_present", [brand_id], order="event_date DESC", limit=400)
            if evaluate(a).ok]
    used = {r["asset_id"] for r in db.query("SELECT DISTINCT asset_id FROM variants WHERE brand_id=? AND state IN "
                                            "('in_review','needs_fix','approved','scheduled')", [brand_id])}
    rows.sort(key=lambda a: a["asset_id"] in used)
    return rows[:limit]


def create(db: DB, brand_id: str, goal: str, actor: str, due: str = "", count: int = 3, asset_ids: list[str] | None = None) -> dict:
    goal = " ".join((goal or "").split())[:600]
    if not goal:
        raise ValueError("Say what the posts are for.")
    if due:
        date.fromisoformat(due)  # raises ValueError on a mangled date
    count = max(1, min(int(count or 1), MAX_COUNT))
    b = {"brief_id": f"brief-{uuid.uuid4().hex[:8]}", "brand_id": brand_id, "goal": goal, "due": due, "count": count,
         "asset_ids": list(asset_ids or [])[:MAX_COUNT], "variant_ids": [], "status": "planning", "note": "",
         "created_by": actor, "created_at": now_iso(), "updated_at": now_iso()}
    db.insert("briefs", b)
    db.audit(actor, "brief_created", "briefs", b["brief_id"], {"brand": brand_id, "goal": goal, "count": count})
    return b


def plan(db: DB, settings: Settings, brief_id: str, actor: str, make_pack=None) -> dict:
    """Make the drafts for a brief: one pack per clip, up to `count` clips."""
    from .accounts import focus
    from .editorial import generate_pack
    make_pack = make_pack or (lambda aid: generate_pack(db, aid, settings, actor=actor))
    b = db.get("briefs", "brief_id", brief_id)
    picks = [a for a in (b.get("asset_ids") or []) if (x := db.get("assets", "asset_id", a)) and evaluate(x).ok]
    if not picks:
        picks = [a["asset_id"] for a in candidates(db, b["brand_id"])]
    picks = picks[:b["count"]]
    worked = set(focus().get("worked") or []) | set(focus().get("curated") or [])
    vids, notes = [], []
    for aid in picks:
        try:
            pack = make_pack(aid)
        except Exception as e:  # noqa: BLE001 — one bad clip doesn't sink the brief
            notes.append(f"{aid}: {str(e)[:120]}")
            continue
        for v in pack.get("variants") or []:
            if worked and v["account_id"] not in worked:
                continue
            row = db.get("variants", "variant_id", v["variant_id"])
            t = dict(row.get("treatment") or {})
            t["brief"] = {"brief_id": brief_id, "goal": b["goal"], "due": b.get("due") or ""}
            if not row.get("post_type"):
                t["writers_notes"] = {"text": f"This post is for a brief: {b['goal']}" + (f" (post by {b['due']})" if b.get("due") else ""),
                                      "by": b["created_by"], "at": now_iso()}
            db.update("variants", "variant_id", v["variant_id"],
                      {"treatment": t, **({} if row.get("post_type") else {"writers_status": "pending"}), "updated_at": now_iso()})
            vids.append(v["variant_id"])
    status = "planned" if vids else "failed"
    note = "; ".join(notes)[:500] or ("" if vids else "no rights-clear clips for this brand" if not picks else "no drafts for worked accounts")
    db.update("briefs", "brief_id", brief_id, {"variant_ids": vids, "asset_ids": picks, "status": status, "note": note,
                                              "updated_at": now_iso()})
    db.audit(actor, "brief_planned", "briefs", brief_id, {"drafts": len(vids), "clips": len(picks)})
    return {"drafts": len(vids), "clips": len(picks), "note": note}


def progress(db: DB, b: dict) -> dict:
    states = [(db.get("variants", "variant_id", v) or {}).get("state") for v in b.get("variant_ids") or []]
    return {"drafts": len(states), "writing": sum(1 for v in b.get("variant_ids") or []
                                                   if ((db.get("variants", "variant_id", v) or {}).get("writers_status") == "pending")),
            "review": sum(s in ("in_review", "needs_fix", "recut") for s in states),
            "approved": sum(s == "approved" for s in states), "booked": sum(s in DONE for s in states),
            "dropped": sum(s in ("archived", "rejected") for s in states)}


def listing(db: DB, limit: int = 30) -> list[dict]:
    out = []
    for b in db.all("briefs", "COALESCE(status,'') <> 'closed'", order="created_at DESC", limit=limit):
        out.append({**b, "progress": progress(db, b),
                    "late": bool(b.get("due")) and b["due"] < datetime.now().date().isoformat()})
    return out
