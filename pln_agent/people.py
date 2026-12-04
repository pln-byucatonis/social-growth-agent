"""Who is in a clip. Machine-detected names stay out of copy until a person confirms them, clip by clip; once
confirmed, the writers' room may name them in captions (never in the on-screen hook)."""
from __future__ import annotations

from .db import DB, now_iso
from .workflow import WorkflowError


def confirmed_names(asset: dict) -> list[str]:
    if not asset.get("people_verified"):
        return []
    return [p["name"].strip() for p in asset.get("people") or [] if p.get("verified") and (p.get("name") or "").strip()]


def update(db: DB, asset_id: str, actor: str, confirm: list[int] = (), remove: list[int] = (),
           rename: dict[int, str] | None = None, add: str = "") -> dict:
    """Confirm, correct, remove or add the people in one clip. The clip counts as people-verified once everyone
    left on it is confirmed by a person."""
    a = db.get("assets", "asset_id", asset_id)
    if not a:
        raise WorkflowError("no such clip")
    people = [dict(p) for p in a.get("people") or []]
    rename = rename or {}
    for i, name in rename.items():
        name = " ".join((name or "").split())[:80]
        if 0 <= i < len(people) and name and name != people[i].get("name"):
            people[i].setdefault("aliases", []).append(people[i].get("name") or "")
            people[i].update({"name": name, "verified": True, "verified_by": actor, "verified_at": now_iso()})
    for i in confirm:
        if 0 <= i < len(people):
            people[i].update({"verified": True, "verified_by": actor, "verified_at": now_iso()})
    people = [p for i, p in enumerate(people) if i not in set(remove)]
    for name in [" ".join(x.split())[:80] for x in (add or "").split(",") if x.strip()]:
        people.append({"name": name, "verified": True, "verified_by": actor, "verified_at": now_iso(), "detected_by": "person"})
    ok = bool(people) and all(p.get("verified") for p in people)
    db.update("assets", "asset_id", asset_id, {"people": people, "people_verified": ok})
    db.audit(actor, "people_confirmed", "assets", asset_id,
             {"people": [p.get("name") for p in people], "verified": ok, "removed": len(remove)})
    return {"people": people, "verified": ok, "names": confirmed_names({**a, "people": people, "people_verified": ok})}


def rewrite_drafts(db: DB, asset_id: str, actor: str) -> int:
    """Send the clip's open drafts back to the writers' room so the confirmed names can go into the captions."""
    n = 0
    for v in db.all("variants", "asset_id=? AND state IN ('in_review','needs_fix') AND COALESCE(post_type,'')=''", [asset_id]):
        db.update("variants", "variant_id", v["variant_id"], {"writers_status": "pending", "updated_at": now_iso()})
        n += 1
    if n:
        db.audit(actor, "rewrite_for_names", "assets", asset_id, {"drafts": n})
    return n
