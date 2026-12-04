"""Make: briefs, the asset library and its rights, music beds, the asset inbox."""
from __future__ import annotations

import os

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...db import DB, now_iso
from ...editorial import generate_pack
from ...rights import evaluate
from ...workflow import WorkflowError
from .. import core
from ..core import _kick_team_tasks, back, bg_status, db, page, run_later, who

router = APIRouter()


@router.get("/assets", response_class=HTMLResponse)
def assets(request: Request, brand: str = "", rights: str = ""):
    d = db()
    rows = d.all("assets", "brand_id=?" if brand else "", [brand] if brand else [], order="ingested_at DESC")
    counts = {r["asset_id"]: r["n"] for r in d.query("SELECT asset_id, COUNT(*) AS n FROM variants GROUP BY asset_id")}
    out = []
    for a in rows:
        r = evaluate(a)
        if rights == "blocked" and r.ok or rights == "clear" and not r.ok:
            continue
        out.append({**a, "rights_eval": r.as_dict(), "variants": counts.get(a["asset_id"], 0)})
    brands = [r["brand_id"] for r in d.query("SELECT DISTINCT brand_id FROM assets ORDER BY brand_id")]
    return page(request, "assets.html", assets=out[:300], total=len(out), brand=brand, rights=rights, brands=brands)


@router.get("/asset/{aid}", response_class=HTMLResponse)
def asset_detail(request: Request, aid: str):
    d = db()
    a = d.get("assets", "asset_id", aid)
    if not a:
        raise HTTPException(404)
    return page(request, "asset.html", a=a, rights_eval=evaluate(a).as_dict(),
                rights_row=d.get("asset_rights", "asset_id", aid) or {},
                variants=d.all("variants", "asset_id=?", [aid], order="platform"),
                audit=d.all("audit_log", "entity_id=?", [aid], order="id DESC")[:30])


def _rights_fields(license: str, owner: str, territory: str, expires: str, rights_verified: str, people_verified: str,
                   music_cleared: str, sponsor_approved: str, note: str) -> dict:
    return {"license": license.strip(), "owner": owner.strip(),
            "territory": [t.strip().upper() for t in territory.split(",") if t.strip()],
            "rights_expires_at": expires.strip() or None, "rights_verified": rights_verified == "on",
            "people_verified": people_verified == "on", "music_cleared": music_cleared == "on",
            "sponsor_approved": sponsor_approved == "on", "note": note.strip()}


@router.post("/asset/{aid}/rights")
def asset_rights(request: Request, aid: str, actor: str = Form(""), license: str = Form(""), owner: str = Form(""),
                 territory: str = Form(""), expires: str = Form(""), rights_verified: str = Form(""),
                 people_verified: str = Form(""), music_cleared: str = Form(""), sponsor_approved: str = Form(""),
                 note: str = Form(""), regenerate: str = Form("")):
    from ...ops_sources import set_asset_rights
    try:
        name = who(request, actor)
        set_asset_rights(db(), aid, name, **_rights_fields(license, owner, territory, expires, rights_verified,
                                                           people_verified, music_cleared, sponsor_approved, note))
        msg = "Rights record saved"
        if regenerate:
            p = generate_pack(db(), aid, core.settings, actor=name)
            msg += f"; regenerated {len(p['variants'])} variants"
        return back(request, f"/asset/{aid}", msg)
    except (WorkflowError, ValueError, KeyError) as e:
        return back(request, f"/asset/{aid}", err=str(e))


@router.post("/asset/{aid}/people")
async def asset_people(request: Request, aid: str):
    """Confirm, correct, remove or add who is in a clip; optionally rewrite its drafts with the names."""
    from ... import people
    form = await request.form()
    back_to = str(form.get("back_to") or "")
    dest = back_to if back_to.startswith("/variant/") else f"/asset/{aid}"
    try:
        name = who(request, str(form.get("actor") or ""))
        idx = lambda k: [int(x) for x in form.getlist(k) if str(x).isdigit()]  # noqa: E731
        rename = {int(k[7:]): str(v) for k, v in form.items() if k.startswith("rename_") and k[7:].isdigit() and str(v).strip()}
        r = people.update(db(), aid, name, confirm=idx("confirm"), remove=idx("remove"), rename=rename, add=str(form.get("add") or ""))
    except WorkflowError as e:
        return back(request, dest, err=str(e))
    msg = (f"Confirmed: {', '.join(r['names'])}." if r["names"] else "Saved; not everyone on the clip is confirmed yet, so no names go into copy.")
    if form.get("rewrite") == "on" and r["names"]:
        n = people.rewrite_drafts(db(), aid, name)
        msg += f" {n} draft(s) are being rewritten with the names." if n else ""
        if n and os.environ.get("PLN_TASK_RUNNER_PROJECT"):
            _kick_team_tasks()
    return back(request, dest, msg)


@router.post("/assets/rights-bulk")
def assets_rights_bulk(request: Request, brand: str = Form(...), actor: str = Form(""), license: str = Form(...),
                       owner: str = Form(""), territory: str = Form(...), expires: str = Form(""),
                       rights_verified: str = Form(""), music_cleared: str = Form(""), note: str = Form("")):
    """Apply one rights record (e.g. 'PLN-owned production, WORLDWIDE') to every asset of a brand.
    People verification is deliberately NOT bulk-settable: identities are checked clip by clip."""
    from ...ops_sources import set_asset_rights
    try:
        name = who(request, actor)
        ids = [a["asset_id"] for a in db().all("assets", "brand_id=?", [brand])]
        fields = _rights_fields(license, owner, territory, expires, rights_verified, "", music_cleared, "", note)
        fields.pop("people_verified"), fields.pop("sponsor_approved")
        for aid in ids:
            set_asset_rights(db(), aid, name, **fields)
        return back(request, f"/assets?brand={brand}", f"Rights applied to {len(ids)} {brand} assets")
    except (WorkflowError, ValueError) as e:
        return back(request, f"/assets?brand={brand}", err=str(e))


@router.post("/assets/plan")
def assets_plan(request: Request, brand: str = Form("")):
    """(Re)generate editorial packs for rights-clear assets."""
    d = db()
    n = 0
    for a in d.all("assets", "brand_id=?" if brand else "", [brand] if brand else []):
        if evaluate(a).ok:
            generate_pack(d, a["asset_id"], core.settings, actor=request.state.user or "dashboard")
            n += 1
    return back(request, "/assets" + (f"?brand={brand}" if brand else ""), f"Planned {n} rights-clear assets")


@router.post("/ops/import")
def ops_import(request: Request, limit: int = Form(100), min_score: int = Form(60), property: str = Form("")):
    from ...ops_sources import import_ops_accounts, import_ops_clips
    if not core.settings.ops_database_url:
        return back(request, "/assets", err="PLN_OPS_DATABASE_URL is not configured")
    ops = DB(core.settings.ops_database_url, init=False)
    actor = request.state.user or "dashboard"
    a = import_ops_accounts(db(), ops, actor)
    c = import_ops_clips(db(), ops, core.settings.ops_assets_bucket, limit=limit, min_score=min_score,
                         properties=[property] if property else None, actor=actor)
    return back(request, "/assets", f"Accounts: {len(a['matched'])} matched, {len(a['added'])} added · "
                                    f"Clips imported: {c['imported']} ({len(c['skipped'])} skipped)")


@router.get("/briefs", response_class=HTMLResponse)
def briefs_page(request: Request, brand: str = ""):
    """Ask for posts in plain words; each brief becomes planned drafts, written to its goal."""
    from ... import brief
    from ...accounts import load_brands
    clips = brief.candidates(db(), brand, limit=40) if brand else []
    return page(request, "briefs.html", briefs=brief.listing(db()), brands=load_brands(), brand=brand, clips=clips,
                max_count=brief.MAX_COUNT, bg=None if (request.query_params.get("msg") or request.query_params.get("err")) else bg_status("brief"))


@router.post("/briefs")
def briefs_create(request: Request, brand: str = Form(...), goal: str = Form(...), due: str = Form(""), count: int = Form(3),
                  clip: list[str] = Form([]), actor: str = Form("")):
    from ... import brief
    try:
        b = brief.create(db(), brand, goal, who(request, actor), due=due, count=count, asset_ids=clip)
    except (ValueError, WorkflowError) as e:
        return back(request, f"/briefs?brand={brand}", err=str(e))

    def work(d):
        r = brief.plan(d, core.settings, b["brief_id"], b["created_by"])
        return f"Brief planned: {r['drafts']} drafts from {r['clips']} clips" + (f" ({r['note']})" if r["note"] else "") \
            + ". The writers' room writes them to your goal next; they land on the run sheet."
    run_later("brief", work, b["created_by"])
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, "/briefs", "Planning the brief… this page refreshes when the drafts are made.")


@router.post("/briefs/{brief_id}/close")
def briefs_close(request: Request, brief_id: str, actor: str = Form("")):
    db().update("briefs", "brief_id", brief_id, {"status": "closed", "updated_at": now_iso()})
    db().audit(request.state.user or actor or "dashboard", "brief_closed", "briefs", brief_id, {})
    return back(request, "/briefs", "Brief closed. Its drafts stay where they are.")


@router.get("/music", response_class=HTMLResponse)
def music_page(request: Request, view: str = "pending"):
    """Music library: listen, approve or reject; add a licensed track. Only approved, licence-cleared beds play."""
    from ... import music
    from ...media import resolve_media
    d = db()
    rows = d.all("music_beds", "status=?", [view if view in ("pending", "approved", "rejected") else "pending"],
                 order="created_at DESC", limit=200)
    for r in rows:
        r["url"] = resolve_media(r["path"]) if r.get("path") else ""
    counts = {r["status"]: r["n"] for r in d.query("SELECT status, COUNT(*) AS n FROM music_beds GROUP BY status")}
    approved = d.all("music_beds", "status='approved'")
    pol = music.policy()
    cover = {b: {p: sum(1 for x in approved if music.cleared(x, b, p)) for p in pol["platforms"]} for b in pol["moods"]}
    return page(request, "music.html", rows=rows, view=view, counts=counts, pol=pol, cover=cover)


@router.post("/music/import")
def music_import(request: Request):
    from ... import music
    try:
        r = music.import_inbox(db(), actor=request.state.user or "dashboard")
    except music.MusicError as e:
        return back(request, "/music", err=str(e))
    why = f" Skipped {len(r['skipped'])}: {r['skipped'][0]['why']}" if r["skipped"] else ""
    return back(request, "/music", f"{len(r['added'])} new bed(s) to listen to.{why}")


@router.post("/assets/inbox")
def assets_inbox(request: Request, back_to: str = Form("/assets")):
    """Import what ops modules sent to the Growth Desk now (the worker also does it every 6 h), and draft the clips
    that arrive rights-clear. JSON for the portal's Send to Growth Desk; a redirect for the Assets page button."""
    from ... import media_inbox
    actor = request.state.user or "dashboard"
    try:
        r = media_inbox.import_inbox(db(), actor=actor)
    except media_inbox.MediaInboxError as e:
        if "json" in (request.headers.get("accept") or ""):
            return JSONResponse({"error": str(e)}, status_code=500)
        return back(request, "/assets", err=str(e))
    drafted = []
    for aid in r["added"]:
        a = db().get("assets", "asset_id", aid)
        if a and evaluate(a).ok:
            try:
                p = generate_pack(db(), aid, core.settings, actor=actor)
                drafted.append({"asset_id": aid, "drafts": len(p["variants"])})
            except Exception as e:  # noqa: BLE001 — it stays in Assets for a retry
                drafted.append({"asset_id": aid, "error": str(e)[:160]})
    if "json" in (request.headers.get("accept") or ""):
        return JSONResponse({**r, "drafted": drafted})
    n = sum(d.get("drafts", 0) for d in drafted)
    return back(request, back_to if back_to.startswith("/assets") else "/assets",
                f"Imported {len(r['added'])} clip(s); {n} draft(s) made" + (f"; skipped {len(r['skipped'])}" if r["skipped"] else "") + ".")


@router.post("/assets/ai-import")
def assets_ai_import(request: Request):
    from ... import ai_inbox
    try:
        r = ai_inbox.import_inbox(db(), actor=request.state.user or "dashboard")
    except ai_inbox.AiInboxError as e:
        return back(request, "/assets", err=str(e))
    why = f" Skipped {len(r['skipped'])}: {r['skipped'][0]['why']}" if r["skipped"] else ""
    return back(request, "/assets", f"{len(r['added'])} AI video(s) added, rights clear and labelled AI-generated.{why}")


@router.post("/music/add")
async def music_add(request: Request):
    from ... import music
    f = await request.form()
    try:
        music.add_licensed(db(), (f.get("path") or "").strip(), (f.get("title") or "").strip(), f.get("provider") or "",
                           f.get("license") or "", f.getlist("platforms"), f.getlist("brands"), f.get("mood") or "",
                           request.state.user or "dashboard", (f.get("license_url") or "").strip())
    except music.MusicError as e:
        return back(request, "/music", err=str(e))
    return back(request, "/music", "Added: listen to it below and approve it.")


@router.post("/music/{bid}/review")
def music_review(request: Request, bid: str, decision: str = Form(...), note: str = Form("")):
    from ... import music
    try:
        music.review(db(), bid, decision == "approve", request.state.user or "dashboard", note)
    except music.MusicError as e:
        return back(request, "/music", err=str(e))
    return back(request, "/music", "Approved: posts can use it now." if decision == "approve" else "Rejected")
