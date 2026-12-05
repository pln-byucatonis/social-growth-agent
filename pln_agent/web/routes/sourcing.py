"""Sourcing raw moments: PREDCT clips, curation, trend cards and the viral scout."""
from __future__ import annotations

import os
import re

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from ...db import DB
from .. import core
from ..core import _admin, _kick_team_tasks, _ops_db, back, bg_status, db, page, run_later, who

router = APIRouter()


@router.get("/predct", response_class=HTMLResponse)
def predct_page(request: Request, show: str = "", view: str = "new"):
    """PREDCT curation queue: watch the footage, pick the moments, write what happens. Nothing posts without a pick."""
    from ... import predct
    from ...media import resolve_media
    d = db()
    where = {"new": "status IN ('new','picked')", "picked": "status='picked'", "dismissed": "status='dismissed'"}.get(view, "status IN ('new','picked')")
    params: list = []
    if show:
        where += " AND show=?"
        params.append(show)
    rows = d.all("predct_candidates", where, params, order="recorded_at DESC", limit=60)
    for r in rows:
        r["preview_url"] = resolve_media(r["preview_path"], "video/mp4") if r.get("preview_path") else ""
        r["thumb_url"] = resolve_media(r["thumb_path"], "image/jpeg") if r.get("thumb_path") else ""
    pol = predct.policy()
    accts = [d.get("accounts", "account_id", a) or {"account_id": a, "verification_status": "missing"} for a in pol["accounts"]]
    counts = {r["status"]: r["n"] for r in d.query("SELECT status, COUNT(*) AS n FROM predct_candidates GROUP BY status")}
    return page(request, "predct.html", rows=rows, shows=pol["shows"], show=show, view=view, accts=accts, counts=counts,
                never_say=pol.get("never_say") or [], voice=pol.get("voice", ""))


@router.post("/predct/scan")
def predct_scan(request: Request):
    from ... import predct
    r = predct.scan(db(), actor=request.state.user or "dashboard")
    if r["new"] and os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, "/predct", f"Found {len(r['new'])} new — previews in a few minutes." if r["new"] else "Nothing new.")


@router.post("/predct/add")
async def predct_add(request: Request):
    """Upload a show file (stored in the render bucket's PREDCT inbox) or register an s3:// link."""
    import tempfile
    import uuid

    from ... import predct
    form = await request.form()
    show, link, title = form.get("show") or "other", (form.get("link") or "").strip(), (form.get("title") or "").strip()
    f = form.get("file")
    try:
        if f is not None and getattr(f, "filename", ""):
            bucket = os.environ.get("PLN_RENDER_BUCKET")
            if not bucket:
                raise predct.CurationError("uploads need PLN_RENDER_BUCKET (paste an s3:// link instead)")
            name = re.sub(r"[^A-Za-z0-9._-]+", "-", f.filename)[-80:]
            key = f"social-agent/predct/inbox/{show}/{uuid.uuid4().hex[:8]}-{name}"
            with tempfile.NamedTemporaryFile() as tmp:
                size = 0
                while chunk := await f.read(1 << 20):
                    size += len(chunk)
                    if size > 1_500_000_000:
                        raise predct.CurationError("over 1.5 GB: trim it first")
                    tmp.write(chunk)
                tmp.flush()
                import boto3
                boto3.client("s3").upload_file(tmp.name, bucket, key, ExtraArgs={"ContentType": f.content_type or "video/mp4"})
            link = f"s3://{bucket}/{key}"
        cid = predct.add_file(db(), link, show, title or (getattr(f, "filename", "") or ""), request.state.user or "dashboard")
    except predct.CurationError as e:
        return back(request, "/predct", err=str(e))
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, f"/predct#{cid}", "Added — the preview is being made.")


@router.post("/predct/{cid}/pick")
def predct_pick(request: Request, cid: str, start: float = Form(...), end: float = Form(...), note: str = Form(...),
                payoff_at: str = Form("")):
    from ... import predct
    try:
        r = predct.pick(db(), cid, start, end, note, request.state.user or "dashboard",
                        float(payoff_at) if payoff_at.strip() else None)
    except (predct.CurationError, ValueError) as e:
        return back(request, f"/predct#{cid}", err=str(e))
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, f"/predct#{cid}", f"Picked ({r['pick_id']}) — cutting it and drafting the posts; they'll be in Approvals.")


@router.post("/predct/{cid}/dismiss")
def predct_dismiss(request: Request, cid: str):
    from ... import predct
    predct.dismiss(db(), cid, request.state.user or "dashboard")
    return back(request, "/predct", "Dismissed")


@router.get("/curation", response_class=HTMLResponse)
def curation_page(request: Request, brand: str = "carjitsu", view: str = "new"):
    """Hand-picked moments: a person picks from the league's library clips; the team makes the posts."""
    from ... import curation
    from ...media import resolve_media
    d = db()
    where = {"picked": "status='picked'", "dismissed": "status='dismissed'"}.get(view, "status='new'")
    rows = d.all("curation_clips", f"brand_id=? AND {where}", [brand], order="media_path, score DESC", limit=120)
    for r in rows:
        r["preview_url"] = resolve_media(r["preview_path"], "video/mp4") if r.get("preview_path") else ""
        r["thumb_url"] = resolve_media(r["thumb_path"], "image/jpeg") if r.get("thumb_path") else ""
    counts = {r["status"]: r["n"] for r in d.query("SELECT status, COUNT(*) AS n FROM curation_clips WHERE brand_id=? GROUP BY status", [brand])}
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault(r["source_title"] or r["media_path"], []).append(r)
    return page(request, "curation.html", brand=brand, brands=curation.BRANDS, view=view, groups=groups, counts=counts,
                pad=curation.PAD_S)


@router.post("/curation/fill")
def curation_fill(request: Request, brand: str = Form("carjitsu")):
    from ... import curation
    if not core.settings.ops_database_url:
        return back(request, f"/curation?brand={brand}", err="the ops database isn't configured")
    r = curation.fill(db(), DB(core.settings.ops_database_url, init=False), brand, actor=request.state.user or "dashboard")
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, f"/curation?brand={brand}", f"{len(r['added'])} clips added from {r['recordings']} recordings — previews in a few minutes.")


@router.post("/curation/{clip_id:path}/pick")
def curation_pick(request: Request, clip_id: str, start: float = Form(...), end: float = Form(...), payoff_at: float = Form(...),
                  note: str = Form(...), brand: str = Form("carjitsu")):
    from ... import curation
    try:
        curation.pick(db(), clip_id, start, end, payoff_at, note, request.state.user or "dashboard")
    except (curation.CurationError, ValueError) as e:
        return back(request, f"/curation?brand={brand}", err=str(e))
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, f"/curation?brand={brand}", "Picked: the team is making the posts; they'll be in Approvals.")


@router.post("/curation/{clip_id:path}/dismiss")
def curation_dismiss(request: Request, clip_id: str, brand: str = Form("carjitsu")):
    from ... import curation
    curation.dismiss(db(), clip_id, request.state.user or "dashboard")
    return back(request, f"/curation?brand={brand}", "Dismissed")


@router.get("/trends", response_class=HTMLResponse)
def trends_page(request: Request, show: str = ""):
    from ... import trend_scout
    from ...accounts import load_brands
    d = db()
    cards = trend_scout.active(d) if show != "all" else d.all("trend_cards", order="updated_at DESC")
    brands = {b["brand_id"]: b["name"] for b in load_brands()}
    recent = d.all("trend_signals", order="seen_at DESC")[:30]
    import json as _json

    from ... import trend_brief
    brief = trend_brief.latest(d)
    return page(request, "trends.html", cards=cards, brands=brands, recent=recent, show=show, brief=brief,
                sources=_json.loads(d.kv_get("trend_scout:sources") or "{}"), bg=bg_status("trends"))


@router.post("/trends/refresh")
def trends_refresh(request: Request):
    from ... import trend_scout
    _admin(request)
    run_later("trends", lambda d: "Trend scan: " + ", ".join(f"{k} {v}" for k, v in trend_scout.refresh(d)["sources"].items()),
              request.state.user or "dashboard")
    return back(request, "/trends", "Scanning sources — refresh in a minute.")


@router.post("/trends/brief")
def trends_brief(request: Request):
    """Build this week's Monday brief now: fresh YouTube feeds and market prices, then the list."""
    from ... import team, trend_brief
    _admin(request)

    def work(d):
        trend_brief.collect(d)
        b = trend_brief.build(d, llm=team._llm, actor=request.state.user or "dashboard")
        return f"Monday brief: {len(b['make'])} to make, {len(b['clip'])} to clip"
    run_later("trends", work, request.state.user or "dashboard")
    return back(request, "/trends", "Building this week's brief — refresh in a minute.")


@router.post("/trends/manual")
def trends_manual(request: Request, lines: str = Form(...), actor: str = Form("")):
    from ... import trend_scout
    name = who(request, actor)
    n = trend_scout.add_manual(db(), lines, name)
    trend_scout.build_cards(db(), actor=name)
    return back(request, "/trends", f"Added {n} line(s) and rebuilt the trend cards.")


@router.post("/trends/{card_id:path}/apply")
def trends_apply(request: Request, card_id: str, brand_id: str = Form(...), hook: str = Form(""), actor: str = Form("")):
    from ... import trend_scout
    name = who(request, actor)
    try:
        r = trend_scout.apply(db(), card_id, brand_id, name, _ops_db() if core.settings.ops_database_url else None, core.settings, hook)
    except (KeyError, ValueError, LookupError, RuntimeError) as e:
        return back(request, "/trends", err=str(e))
    _kick_team_tasks()  # the render is queued for the task runner
    return back(request, f"/variant/{r['variant_id']}", f"Trend applied: “{r['hook']}” on {r['clip'].get('caption', '')[:60]} — "
                                                       "rendering now; it waits for your approval.")


@router.post("/trends/{card_id:path}/dismiss")
def trends_dismiss(request: Request, card_id: str, actor: str = Form("")):
    from ... import trend_scout
    trend_scout.dismiss(db(), card_id, who(request, actor))
    return back(request, "/trends", "Dismissed")


@router.get("/scout", response_class=HTMLResponse)
def scout_page(request: Request, brand: str = "", source: str = "", view: str = "potential"):
    from ... import scout
    from ...media import resolve_media
    d = db()
    field = "pln_potential" if view == "pln" else "potential"
    moments = scout.top_moments(d, source, brand, 20, field)
    for m in moments:
        tk = (m.get("detail") or {}).get("thumb_key")
        m["thumb"] = resolve_media(f"s3://{core.settings.ops_assets_bucket}/{tk}", "image/jpeg") if tk and core.settings.ops_assets_bucket else ""
    srcs = scout.sources(d, brand)[:60]
    counts = {r["brand_id"]: r["n"] for r in d.query("SELECT brand_id, COUNT(*) AS n FROM scout_moments GROUP BY brand_id")}
    return page(request, "scout.html", moments=moments, sources=srcs, brand=brand, source=source, view=view,
                counts=counts, weights=scout.taxonomy()["weights"], model=scout.taxonomy()["model_version"])


@router.post("/scout/promote")
async def scout_promote(request: Request):
    """Moments → assets + creative packages. Background: imports and drafting outlast the proxy window."""
    import threading

    from ... import scout
    _admin(request)
    form = await request.form()
    ids = [i for i in form.getlist("clip_id") if i][:40]
    if not ids:
        return back(request, "/scout", err="Pick at least one moment")
    actor = request.state.user or "dashboard"
    ops = _ops_db()
    threading.Thread(target=lambda: scout.promote(DB(core.settings.database_url, init=False), ops, ids, core.settings, actor),
                     daemon=True).start()
    return back(request, "/scout", f"Making {len(ids)} moment(s) into drafts — they'll appear in the Approval queue shortly.")


@router.post("/scout/{clip_id:path}/dismiss")
def scout_dismiss(request: Request, clip_id: str, reason: str = Form("")):
    from ... import scout
    _admin(request)
    scout.dismiss(db(), clip_id, request.state.user or "dashboard", reason)
    return back(request, "/scout", "Dismissed")


@router.post("/scout/scan")
def scout_scan(request: Request):
    import threading

    from ... import scout
    _admin(request)
    ops = _ops_db()
    threading.Thread(target=lambda: scout.scan(DB(core.settings.database_url, init=False), ops, actor=request.state.user or "dashboard"),
                     daemon=True).start()
    return back(request, "/scout", "Scanning the library — refresh in a minute.")
