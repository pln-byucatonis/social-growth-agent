"""Clipper: masters in, ranked clip candidates out."""
from __future__ import annotations

import os

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from ...workflow import WorkflowError
from ..core import _admin, _kick_team_tasks, back, db, page, who

router = APIRouter()


@router.get("/clipper", response_class=HTMLResponse)
def clipper_page(request: Request, master: str = ""):
    """Auto-clipper: long-form masters, the moments found in each (ranked), and what was cut and drafted."""
    from ... import clipper
    from ...accounts import load_brands
    from ...media import resolve_media
    masters = clipper.overview(db())
    for m in masters:
        m["rights_ok"] = clipper.rights_for(db(), m).ok
        for c in m["candidates"][:40]:
            try:
                c["thumb_url"] = resolve_media(c["thumb_path"], "image/jpeg") if c.get("thumb_path") else ""
            except Exception:  # noqa: BLE001 — a preview frame is a nice-to-have
                c["thumb_url"] = ""
    return page(request, "clipper.html", masters=masters, open_id=master, pol=clipper.policy(),
                brands=[b["brand_id"] for b in load_brands()])


@router.post("/clipper/add")
def clipper_add(request: Request, path: str = Form(...), brand: str = Form(...), event_name: str = Form(""),
                event_date: str = Form(""), pln_owned: str = Form(""), license: str = Form(""), owner: str = Form(""),
                people: str = Form(""), transcript_path: str = Form(""), actor: str = Form("")):
    from ... import clipper
    _admin(request)
    try:
        name = who(request, actor)
        m = clipper.register(db(), path, brand, event_name.strip(), event_date.strip() or None,
                             {"pln_owned": pln_owned == "1", "license": license.strip(), "owner": owner.strip(), "confirmed_by": name},
                             people, source="manual", actor=name, transcript_path=transcript_path.strip())
    except (clipper.ClipperError, WorkflowError) as e:
        return back(request, "/clipper", err=str(e))
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, f"/clipper?master={m['master_id']}", "Added: the runner looks for its moments in the next few minutes.")


@router.post("/clipper/{master_id}/rerun")
def clipper_rerun(request: Request, master_id: str, actor: str = Form("")):
    from ... import clipper
    _admin(request)
    try:
        clipper.rerun(db(), master_id, who(request, actor))
    except (clipper.ClipperError, WorkflowError) as e:
        return back(request, "/clipper", err=str(e))
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, f"/clipper?master={master_id}", "Looking again: cut and turned-down moments stay as they are.")


@router.post("/clipper/candidate/{candidate_id}/{action}")
def clipper_candidate(request: Request, candidate_id: str, action: str, master: str = Form(""), reason: str = Form(""),
                      actor: str = Form("")):
    from ... import clipper
    _admin(request)
    try:
        name = who(request, actor)
        if action == "promote":
            clipper.promote(db(), candidate_id, name)
        elif action == "reject":
            clipper.reject(db(), candidate_id, name, reason)
        else:
            raise clipper.ClipperError("unknown action")
    except (clipper.ClipperError, WorkflowError) as e:
        return back(request, f"/clipper?master={master}", err=str(e))
    if action == "promote" and os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, f"/clipper?master={master}", "Queued: it is cut and drafted on the next runner pass; the drafts land in Approvals."
                if action == "promote" else "Turned down: it won't be suggested again.")
