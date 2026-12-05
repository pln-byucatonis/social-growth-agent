"""Review and approvals: the queue, a post's page and every action on it, dropped posts, publish now."""
from __future__ import annotations

import os
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ...accounts import publish_eligibility
from ...adapters import get_adapter
from ...db import DB, now_iso
from ...media import render_variant
from ...metrics import NORTH_STAR
from ...workflow import WorkflowError, approve, cancel, edit_variant, kill_switch_on, reject, run_publisher, schedule
from .. import core
from ..core import QUEUE_LIMIT, _kick_team_tasks, _render_url, back, db, page, who

router = APIRouter()


@router.get("/queue", response_class=HTMLResponse)
def queue(request: Request, platform: str = "", state: str = "", brand: str = ""):
    d = db()
    where, params = ["1=1"], []
    if platform:
        where.append("platform=?"), params.append(platform)
    if brand:
        where.append("brand_id=?"), params.append(brand)
    base_cond, base_params = " AND ".join(where), list(params)
    state_counts = {r["state"]: r["n"] for r in d.query(f"SELECT state, COUNT(*) AS n FROM variants WHERE {base_cond} GROUP BY state", base_params)}
    if state:
        where.append("state=?"), params.append(state)
    cond = " AND ".join(where)
    total = d.one(f"SELECT COUNT(*) AS n FROM variants WHERE {cond}", params)["n"]
    vs = [d.decode("variants", r) for r in d.query(
        "SELECT variant_id, asset_id, account_id, platform, state, hook, score, risk_flags, validation, caption_hash "
        "FROM variants "
        f"WHERE {cond} ORDER BY score DESC, platform LIMIT {QUEUE_LIMIT}", params)]
    accs = {a["account_id"]: a for a in d.all("accounts")}
    perm = {k: publish_eligibility(a, core.settings, kill_switch_on(d)) for k, a in accs.items()}
    platforms = [r["platform"] for r in d.query("SELECT DISTINCT platform FROM variants ORDER BY platform")]
    ids = sorted({v["asset_id"] for v in vs})
    thumbs = {}
    if ids:
        from ...media import asset_thumb_url
        marks = ",".join("?" for _ in ids)
        for a in d.query(f"SELECT asset_id, probe FROM assets WHERE asset_id IN ({marks})", ids):
            a = d.decode("assets", a)
            thumbs[a["asset_id"]] = asset_thumb_url(a)
    brands = [r["brand_id"] for r in d.query("SELECT DISTINCT brand_id FROM variants ORDER BY brand_id")]
    searches = d.all("moment_searches", order="searched_at DESC", limit=20) if state == "recut" else []
    return page(request, "queue.html", searches=searches, variants=vs, accs=accs, perm=perm, platform=platform, state=state, thumbs=thumbs,
                platforms=platforms, total=total, limit=QUEUE_LIMIT, brand=brand, brands=brands, state_counts=state_counts)


@router.post("/queue/bulk")
def queue_bulk(request: Request, pick: list[str] = Form([]), decision: str = Form(...), reviewer: str = Form(""),
               note: str = Form(""), back_to: str = Form("/queue")):
    """Bulk approve/reject. Each decision is a separate audited approval; runs in the background because
    a full page of posts takes longer than the portal proxy's 25s window."""
    import threading

    from ...workflow import BULK_MAX, bulk_review
    back_to = back_to if back_to.startswith("/queue") else "/queue"
    picks = [tuple(x.split("|", 1)) if "|" in x else (x, "") for x in pick]
    if not picks:
        return back(request, back_to, err="Select at least one post.")
    if len(picks) > BULK_MAX:
        return back(request, back_to, err=f"Select at most {BULK_MAX} posts per bulk action.")
    if decision == "reject" and not note.strip():
        return back(request, back_to, err="Add a note to reject.")
    try:
        name = who(request, reviewer)
    except WorkflowError as e:
        return back(request, back_to, err=str(e))

    def review_and_book(d: DB) -> tuple[dict, str]:
        """Approvals book each post's next open slot, so nothing approved is left without a time."""
        r = bulk_review(d, picks, name, decision, note)
        if decision != "approve":
            return r, ""
        from ...runsheet import book, book_summary
        return r, book_summary([book(d, core.settings, vid, name) for vid in r["done"]], core.settings.timezone)

    def work():
        own = DB(core.settings.database_url, init=False)
        try:
            review_and_book(own)
        except Exception as e:
            own.audit(name, "bulk_review_failed", "variants", "", {"error": str(e)[:300]})

    if len(picks) <= 10:  # small batches finish well inside the window: show the outcome right away
        r, booked = review_and_book(db())
        skipped = "; ".join(f"{k.split(':')[-1]}: {v}" for k, v in list(r["skipped"].items())[:5])
        return back(request, back_to, f"{decision.capitalize()}d {len(r['done'])} post(s)." + (f" {booked}." if booked else "") +
                    (f" Skipped {len(r['skipped'])}: {skipped}" if r["skipped"] else ""))
    threading.Thread(target=work, daemon=True, name="bulk-review").start()
    return back(request, back_to, f"Recording {decision} for {len(picks)} posts in the background — refresh in "
                "a moment. Sensitive posts and posts whose copy changed are skipped (see Audit log).")


@router.get("/variant/{vid:path}/tiktok", response_class=HTMLResponse)
def tiktok_settings_page(request: Request, vid: str):
    """TikTok's posting rules: the person picks who can watch, interactions and disclosure before it posts."""
    from ... import tiktok_post
    v = db().get("variants", "variant_id", vid)
    if not v or v.get("platform") != "tiktok":
        return back(request, f"/variant/{vid}", err="Not a TikTok post.")
    acc = db().get("accounts", "account_id", v["account_id"]) or {}
    info, problem = None, ""
    try:
        info = tiktok_post.creator_info(acc)
    except tiktok_post.TikTokPostError as e:
        problem = str(e)
    return page(request, "tiktok.html", v=v, acc=acc, info=info, problem=problem, labels=tiktok_post.PRIVACY_LABELS,
                audited=tiktok_post.audited(db()), current=tiktok_post.chosen(v), duration=tiktok_post.duration(v),
                render_url=_render_url(request, v) if v.get("render_status") == "rendered" else "",
                music_url=tiktok_post.MUSIC_URL, branded_url=tiktok_post.BRANDED_URL)


@router.post("/variant/{vid:path}/tiktok")
async def tiktok_settings_save(request: Request, vid: str):
    from ... import tiktok_post
    form = dict(await request.form())
    try:
        reviewer = who(request, form.get("actor", ""))
        v = db().get("variants", "variant_id", vid) or {}
        info = tiktok_post.creator_info(db().get("accounts", "account_id", v.get("account_id", "")) or {})
        tiktok_post.choose(db(), vid, form, info, reviewer)
        v = db().get("variants", "variant_id", vid)
        if v["state"] == "in_review":
            approve(db(), vid, reviewer, note="TikTok post settings")
    except (tiktok_post.TikTokPostError, WorkflowError) as e:
        return back(request, f"/variant/{vid}/tiktok", err=str(e))
    return back(request, "/runsheet", "TikTok settings saved and approved. Lock it in on the run sheet; once it posts, "
                "TikTok can take a few minutes to process the video before it shows on the profile.")


@router.get("/variant/{vid:path}", response_class=HTMLResponse)
def variant(request: Request, vid: str):
    d = db()
    v = d.get("variants", "variant_id", vid)
    if not v:
        raise HTTPException(404)
    acc = d.get("accounts", "account_id", v["account_id"])
    asset = d.get("assets", "asset_id", v["asset_id"])
    ok, reasons = publish_eligibility(acc, core.settings, kill_switch_on(d))
    approvals = d.all("approvals", "variant_id=?", [vid], order="id")
    audit = d.all("audit_log", "entity_id=?", [vid], order="id DESC")
    jobs = d.all("publish_jobs", "variant_id=?", [vid])
    planned = d.one("SELECT slot_at FROM schedules WHERE variant_id=? AND state='planned'", [vid])
    render_url = _render_url(request, v)
    from ...overlays import style_for
    ov = style_for(v.get("brand_id", ""), (v.get("treatment") or {}).get("overlay"))
    ov["hook_text"] = next((o["text"] for o in v.get("onscreen_text") or [] if not (o.get("position") or "").endswith("small")), "")
    preview = get_adapter(acc["platform"], settings=core.settings).simulate(v, acc, "preview")
    from ...media import asset_preview
    source = asset_preview(asset, (v.get("edl") or {}).get("segments"))
    from ... import carousel
    slides = carousel.preview_urls(v) if carousel.is_slides(v) else []
    siblings = {k: d.get("variants", "variant_id", f"{vid}~{k}") for k in carousel.SLIDE_TYPES} \
        if (not carousel.is_slides(v) and v["platform"] in carousel.PLATFORMS) else {}
    from ... import results
    return page(request, "variant.html", v=v, acc=acc, asset=asset, live_ok=ok, reasons=reasons, approvals=approvals,
                source=source, slides=slides, siblings=siblings, res=results.for_post(d, vid),
                audit=audit, jobs=jobs, planned=planned, render_url=render_url, ov=ov,
                would_send=preview.raw["would_send"], north=NORTH_STAR.get(v["platform"], {}))


@router.post("/variant/{vid:path}/edit")
def do_edit(request: Request, vid: str, actor: str = Form(""), hook: str = Form(...), caption: str = Form(...),
            cta: str = Form(...)):
    try:
        v = edit_variant(db(), vid, {"hook": hook, "caption": caption, "cta": cta}, who(request, actor))
        return back(request, f"/variant/{vid}", f"Saved. State: {v['state']} (any prior approval was invalidated)")
    except WorkflowError as e:
        return back(request, f"/variant/{vid}", err=str(e))


@router.post("/variant/{vid:path}/approve")
def do_approve(request: Request, vid: str, reviewer: str = Form(""), note: str = Form("")):
    try:
        name = who(request, reviewer)
        from ...runsheet import approve_and_book
        r = approve_and_book(db(), core.settings, vid, name, note)
        if r.get("booked"):
            return back(request, f"/variant/{vid}", f"Approved by {name} and booked for {r['slot'].strftime('%a %b %-d, %-I:%M %p')}."
                        + (f" {r['moved']}" if r.get("moved") else ""))
        return back(request, f"/variant/{vid}", f"Approval by {name} recorded ({len(r['approvers'])}/{r['needed']}). Not booked: {r['why']}")
    except WorkflowError as e:
        return back(request, f"/variant/{vid}", err=str(e))


@router.post("/variant/{vid:path}/book")
def do_book(request: Request, vid: str, actor: str = Form(""), back_to: str = Form("")):
    """Give an approved post its account's next open slot."""
    from ...runsheet import book
    dest = back_to if back_to.startswith(("/runsheet", "/variant/")) else f"/variant/{vid}"
    try:
        r = book(db(), core.settings, vid, who(request, actor))
    except WorkflowError as e:
        return back(request, dest, err=str(e))
    if r["booked"]:
        return back(request, dest, f"Booked for {r['slot'].strftime('%a %b %-d, %-I:%M %p')}." + (f" {r['moved']}" if r.get("moved") else ""))
    return back(request, dest, err=f"Not booked: {r['why']}")


@router.post("/variant/{vid:path}/reject")
def do_reject(request: Request, vid: str, reviewer: str = Form(""), note: str = Form(...)):
    try:
        reject(db(), vid, who(request, reviewer), note)
        return back(request, f"/variant/{vid}", "Rejected")
    except WorkflowError as e:
        return back(request, f"/variant/{vid}", err=str(e))


@router.post("/variant/{vid:path}/schedule")
def do_schedule(request: Request, vid: str, actor: str = Form(""), slot_at: str = Form(...)):
    try:
        at = datetime.fromisoformat(slot_at)
        at = at if at.tzinfo else at.replace(tzinfo=ZoneInfo(core.settings.timezone))
        j = schedule(db(), vid, at, who(request, actor))
        return back(request, f"/variant/{vid}", f"Scheduled job {j['job_id']}" + (f" — {j['moved']}" if j.get("moved") else ""))
    except (WorkflowError, ValueError) as e:
        return back(request, f"/variant/{vid}", err=str(e))


@router.post("/variant/{vid:path}/cancel")
def do_cancel(request: Request, vid: str, actor: str = Form(""), reason: str = Form("cancelled from dashboard")):
    cancel(db(), vid, request.state.user or actor or "dashboard", reason)
    return back(request, f"/variant/{vid}", "Cancelled")


@router.post("/variant/{vid:path}/overlay")
def variant_overlay(request: Request, vid: str, hook_text: str = Form(""), hook: str = Form("pill"), captions: str = Form("kinetic"),
                    stamp: str = Form(""), countdown: str = Form(""), actor: str = Form("")):
    """Change the words burned into the video and their look, then re-render. The video changes, so an approval
    is revoked (approvals bind to what was reviewed)."""
    d = db()
    v = d.get("variants", "variant_id", vid)
    if not v:
        raise HTTPException(404)
    if v["state"] in ("scheduled", "publishing", "published", "simulated"):
        return back(request, f"/variant/{vid}", err=f"can't change the video of a {v['state']} post — unschedule it first")
    if hook not in ("knockout", "pill", "outline") or captions not in ("kinetic", "classic", "none"):
        return back(request, f"/variant/{vid}", err="unknown overlay style")
    name = who(request, actor)
    ot = [dict(o) for o in (v.get("onscreen_text") or [])]
    if hook_text.strip():
        if ot and not (ot[0].get("position") or "").endswith("small"):
            ot[0]["text"] = hook_text.strip()[:80]
        else:
            ot.insert(0, {"start": 0.0, "end": 3.0, "text": hook_text.strip()[:80], "position": "top"})
    t = dict(v.get("treatment") or {})
    t["overlay"] = {"hook": hook, "captions": captions, "stamp": stamp.strip()[:16], "countdown": countdown == "on",
                    "hook_custom": bool(hook_text.strip())}  # a typed hook is used as written
    changes = {"onscreen_text": ot, "treatment": t, "render_status": "queued", "updated_at": now_iso()}
    if v["state"] == "approved":
        changes["state"] = "in_review"
        d.insert("approvals", {"variant_id": vid, "decision": "revoke", "reviewer": name, "note": "on-screen text/style changed",
                               "caption_hash": v["caption_hash"], "at": now_iso()})
    d.update("variants", "variant_id", vid, changes)
    d.audit(name, "variant_overlay_changed", "variants", vid, {"hook_text": hook_text.strip()[:80], **t["overlay"]})
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    else:  # local / tests: render now
        from ...media import render_queued
        if not core.BACKGROUND:
            render_queued(d, core.settings, actor=name)
        else:
            import threading
            threading.Thread(target=lambda: render_queued(DB(core.settings.database_url, init=False), core.settings, actor=name),
                             daemon=True).start()
    return back(request, f"/variant/{vid}", "Saved — re-rendering with the new on-screen text and style (about two minutes).")


# Registered before /render: {vid:path} is greedy, so /render would otherwise also catch .../cuts/render.
@router.post("/variant/{vid:path}/cuts/render")
def variant_cuts_render(request: Request, vid: str, use_ops: str = Form("on")):
    """Video Production: all three cuts. With use_ops, ask the ops pipeline for subject-tracked 9:16 versions
    first (they render automatically when ready); otherwise render now with the agent's own crop."""
    import threading

    from ...media import render_cuts
    from ...ops_vertical import request_cuts
    actor = request.state.user or "dashboard"
    if use_ops == "on":
        try:
            r = request_cuts(db(), vid, actor)
        except Exception as e:  # noqa: BLE001
            return back(request, f"/variant/{vid}", err=f"ops vertical request failed: {str(e)[:200]}")
        if r.get("requested"):
            return back(request, f"/variant/{vid}", f"Asked ops for subject-tracked 9:16 cuts {', '.join(r['requested'])} — "
                                                    "they render here automatically when ready (a few minutes).")
    threading.Thread(target=lambda: render_cuts(DB(core.settings.database_url, init=False), vid, core.settings, actor),
                     daemon=True).start()
    return back(request, f"/variant/{vid}", "Rendering all cuts — refresh in a couple of minutes.")


@router.post("/variant/{vid:path}/render")
def do_render(request: Request, vid: str):
    """Renders take longer than the portal proxy's 25s window, so run them in the background."""
    import threading
    d = db()
    v = d.get("variants", "variant_id", vid)
    if not v:
        raise HTTPException(404)
    if v.get("render_status") in ("rendering", "queued"):
        return back(request, f"/variant/{vid}", "Already rendering — refresh in a minute.")
    actor = request.state.user or "dashboard"
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):  # App Runner throttles background CPU: the runner renders it
        d.update("variants", "variant_id", vid, {"render_status": "queued", "updated_at": now_iso()})
        _kick_team_tasks()
        return back(request, f"/variant/{vid}", "Queued for rendering — about two minutes. Refresh to see it.")
    d.update("variants", "variant_id", vid, {"render_status": "rendering"})

    def work():
        own = DB(core.settings.database_url, init=False)  # separate connection for the worker thread
        try:
            render_variant(own, vid, core.settings, actor=actor)
        except Exception as e:  # never leave a variant stuck in "rendering"
            own.update("variants", "variant_id", vid, {"render_status": "render_failed"})
            own.audit(actor, "variant_render_failed", "variants", vid, {"error": str(e)[:300]})

    threading.Thread(target=work, daemon=True, name=f"render-{vid[:20]}").start()
    return back(request, f"/variant/{vid}", "Rendering started — this takes about a minute. Refresh to see it.")


@router.post("/variant/{vid:path}/writers/{i}")
def do_writers_pick(request: Request, vid: str, i: int):
    """Switch the post to another of the writers' room drafts (re-renders with its hook)."""
    from ... import writers_room
    try:
        r = writers_room.switch(db(), vid, i, request.state.user or "dashboard")
    except (ValueError, WorkflowError) as e:
        return back(request, f"/variant/{vid}", err=str(e))
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, f"/variant/{vid}", f"Using “{r['hook']}” — re-rendering.")


@router.post("/variant/{vid:path}/recut")
def do_recut(request: Request, vid: str, back_to: str = Form("")):
    """Send one post (back) through the editor and the critic."""
    d = db()
    v = d.get("variants", "variant_id", vid)
    dest = back_to if back_to.startswith("/dropped") else f"/variant/{vid}"
    if not v or v["state"] not in ("in_review", "needs_fix", "archived", "recut"):
        return back(request, dest, err="Only drafts can be re-cut.")
    t = dict(v.get("treatment") or {})
    t["recut"] = {"status": "pending", "from_state": v["state"], "pulled_at": now_iso(), "attempts": 0, "by": request.state.user or "dashboard"}
    d.update("variants", "variant_id", vid, {"state": "recut", "treatment": t, "updated_at": now_iso()})
    d.audit(request.state.user or "dashboard", "recut_requested", "variants", vid, {})
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, dest, "With the editor: it comes back to Approvals only if the critic passes it.")


@router.post("/queue/recut-all")
def queue_recut_all(request: Request):
    from ...recut import pull
    n = pull(db(), request.state.user or "dashboard")
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, "/queue?state=recut", f"{n} Reel drafts are with the editor.")


@router.post("/variant/{vid:path}/fx")
async def do_edit_fx(request: Request, vid: str):
    """Switch the post's edit effects (replay, punch-in, sound, music) on or off and re-render."""
    form = await request.form()
    v = db().get("variants", "variant_id", vid)
    if not v:
        return back(request, "/queue", err="no such post")
    t = dict(v.get("treatment") or {})
    t["edit_fx"] = {k: form.get(k) == "on" for k in ("replay", "punch_in", "sfx", "music")}
    db().update("variants", "variant_id", vid, {"treatment": t, "render_status": "queued", "updated_at": now_iso()})
    db().audit(request.state.user or "dashboard", "edit_fx_set", "variants", vid, t["edit_fx"])
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, f"/variant/{vid}", "Saved — re-rendering with those effects.")


@router.post("/variant/{vid:path}/writers")
def do_writers_run(request: Request, vid: str, notes: str = Form(""), actor: str = Form(""), back_to: str = Form(""),
                   remember: str = Form("")):
    """Send this post (back) to the writers' room, with a person's notes if given; the task runner writes it."""
    from ... import writers_room
    dest = back_to if back_to.startswith(("/runsheet", "/queue")) else f"/variant/{vid}"
    try:
        name = who(request, actor) if notes.strip() else (request.state.user or actor or "dashboard")
        writers_room.request_rewrite(db(), vid, notes, name)
        if remember == "on" and notes.strip():  # the note becomes a standing rule for the brand's copy
            from ... import voice
            v = db().get("variants", "variant_id", vid) or {}
            voice.add(db(), v.get("brand_id") or "", notes, "words", name)
    except (WorkflowError, ValueError) as e:
        return back(request, dest, err=str(e))
    if os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    return back(request, dest, ("Rewriting with your notes" if notes.strip() else "Sent to the writers' room")
                + " — five drafts in a minute or two; the best one replaces the copy.")


@router.post("/variant/{vid:path}/make/{kind}")
def do_make_slides(request: Request, vid: str, kind: str):
    """A carousel or Story version of this Reel: a new post, reviewed and approved on its own."""
    from ... import carousel
    try:
        r = carousel.make(db(), vid, kind, request.state.user or "dashboard")
    except carousel.CarouselError as e:
        return back(request, f"/variant/{vid}", err=str(e))
    if r["created"] and os.environ.get("PLN_TASK_RUNNER_PROJECT"):
        _kick_team_tasks()
    elif r["created"] and kind == "story":  # a carousel is planned and critiqued by Claude: too slow for a page request
        db().update("variants", "variant_id", r["variant_id"], {"render_status": "rendering"})
        render_variant(db(), r["variant_id"], core.settings, actor=request.state.user or "dashboard")
    note = ("Created — the editor is choosing the format and frames, then the critic looks (a few minutes)." if kind == "carousel"
            else "Created — rendering it (about a minute).") if r["created"] else "Already made — here it is."
    return back(request, f"/variant/{r['variant_id']}", note)


@router.post("/variant/{vid:path}/public-link")
def do_public_link(request: Request, vid: str):
    from ...public_media import PublicMediaError, publish_render
    try:
        url = publish_render(db(), vid, request.state.user or "dashboard")
        return back(request, f"/variant/{vid}", f"Public link ready: {url}")
    except PublicMediaError as e:
        return back(request, f"/variant/{vid}", err=str(e))


@router.post("/publish/run")
def do_publish(request: Request):
    res = run_publisher(db(), core.settings)
    return back(request, "/", f"Publisher ran: {res or 'nothing due'}")


@router.get("/media/render/{name}")
def media_render(v: str, name: str = ""):
    """Redirect to a freshly signed URL for a post's finished render."""
    row = db().get("variants", "variant_id", v)
    path = (row or {}).get("render_path") or ""
    if not path.startswith("s3://"):
        raise HTTPException(404)
    from ...media import resolve_media
    return RedirectResponse(resolve_media(path), status_code=302, headers={"cache-control": "private, max-age=300"})


@router.get("/dropped", response_class=HTMLResponse)
def dropped_page(request: Request, by: str = "", account: str = "", days: int = 14):
    """Drafts taken out of review lately, with the reason, to restore or re-cut."""
    from ... import tray
    days = max(1, min(days, 60))
    every = tray.dropped(db(), days=days)
    rows = [r for r in every if (not by or r["by"] == by) and (not account or r["account_id"] == account)]
    for r in rows[:60]:
        v = db().get("variants", "variant_id", r["variant_id"]) or {}
        r["render_url"] = _render_url(request, v) if v.get("render_status") == "rendered" else ""
    import collections
    return page(request, "dropped.html", rows=rows, by=by, account=account, days=days, total=len(every),
                by_counts=collections.Counter(r["by"] for r in every).most_common(),
                accounts=sorted({r["account_id"] for r in every if r["account_id"]}),
                reasons=collections.Counter(r["why"][:90] for r in every).most_common(5))


@router.post("/dropped/restore")
def dropped_restore(request: Request, vid: str = Form(...), actor: str = Form(""), back_to: str = Form("/dropped")):
    from ... import tray
    dest = back_to if back_to.startswith("/dropped") else "/dropped"
    try:
        tray.restore(db(), vid, who(request, actor))
    except WorkflowError as e:
        return back(request, dest, err=str(e))
    return back(request, dest, "Back in Approvals — its checks have been re-run.")


@router.post("/variant/{vid:path}/cut")
def variant_cut(request: Request, vid: str, label: str = Form(...)):
    from ...creative_director import use_cut
    try:
        use_cut(db(), vid, label, request.state.user or "dashboard")
    except ValueError as e:
        return back(request, f"/variant/{vid}", err=str(e))
    return back(request, f"/variant/{vid}", f"Switched to cut {label} — render it and review again.")
