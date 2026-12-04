"""The dropped tray: drafts the editor, the critic, a reviewer or a clean-up took out of review lately, each with
its reason, so a person can see what was thrown away and put any of it back."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .db import DB, now_iso
from .workflow import WorkflowError, refresh_validation

DAYS = 14
LIMIT = 300


def _who_why(v: dict, audits: dict, bulk: dict, notes: dict) -> tuple[str, str]:
    rc = (v.get("treatment") or {}).get("recut") or {}
    if v["state"] == "rejected":
        return "reviewer", notes.get(v["variant_id"]) or "rejected in review (no note)"
    if rc.get("status") == "dropped" and rc.get("why"):
        why = rc["why"]
        by, _, rest = why.partition(": ")
        return (by, rest) if by in ("editor", "critic") and rest else ("editor", why)
    a = audits.get(v["variant_id"])
    if a:
        d = a.get("detail") or {}
        return a.get("actor") or "agent", d.get("reason") or d.get("why") or a["action"].replace("_", " ")
    b = bulk.get(v["variant_id"])
    if b:
        d = b.get("detail") or {}
        return b.get("actor") or "clean-up", d.get("reason") or b["action"].replace("_", " ")
    return "agent", "archived (no reason recorded)"


def dropped(db: DB, days: int = DAYS, by: str = "", account: str = "") -> list[dict]:
    """Archived and rejected drafts touched in the last `days` days, newest first."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = db.all("variants", "state IN ('archived','rejected') AND updated_at >= ?", [since], order="updated_at DESC", limit=LIMIT)
    if not rows:
        return []
    audits, bulk = {}, {}
    for a in db.all("audit_log", "entity='variants' AND at >= ?", [since], order="at DESC", limit=5000):
        d = a.get("detail") or {}
        if a.get("entity_id"):
            if a["action"] in ("recut_dropped", "archived_for_test", "variant_archived", "variant_rejected"):
                audits.setdefault(a["entity_id"], a)
        for x in d.get("variant_ids") or []:
            bulk.setdefault(x, a)
    notes = {}
    ids = [v["variant_id"] for v in rows if v["state"] == "rejected"]
    if ids:
        for r in db.query(f"SELECT variant_id, note, reviewer FROM approvals WHERE decision='reject' AND variant_id IN "
                          f"({', '.join('?' for _ in ids)}) ORDER BY at", ids):
            notes[r["variant_id"]] = (r.get("note") or "").strip() or f"rejected by {r.get('reviewer')}"
    out = []
    for v in rows:
        who, why = _who_why(v, audits, bulk, notes)
        if by and who != by:
            continue
        if account and v.get("account_id") != account:
            continue
        t = v.get("treatment") or {}
        c = t.get("critic") or {}
        out.append({"variant_id": v["variant_id"], "account_id": v.get("account_id"), "state": v["state"],
                    "hook": v.get("hook") or "", "caption": v.get("caption") or "", "post_type": v.get("post_type") or "",
                    "updated_at": v.get("updated_at"), "by": who, "why": why,
                    "verdict": c.get("verdict"), "total": c.get("total"), "problems": (c.get("problems") or [])[:4],
                    "attempts": ((t.get("recut") or {}).get("attempts")), "render_status": v.get("render_status"),
                    "can_recut": v["state"] == "archived"})
    return out


def restore(db: DB, vid: str, actor: str) -> None:
    """One dropped or rejected draft back to review (its checks re-run)."""
    v = db.get("variants", "variant_id", vid)
    if not v or v["state"] not in ("archived", "rejected"):
        raise WorkflowError(f"{vid} isn't in the dropped tray")
    t = dict(v.get("treatment") or {})
    if t.get("recut"):
        t["recut"] = {**t["recut"], "status": "restored", "restored_by": actor, "updated_at": now_iso()}
    db.update("variants", "variant_id", vid, {"state": "in_review", "treatment": t, "updated_at": now_iso()})
    refresh_validation(db, vid)
    db.audit(actor, "draft_restored", "variants", vid, {"from": v["state"]})
