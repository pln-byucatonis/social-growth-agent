"""Setup: brand voice, autopilot, accounts, TikTok export, platforms + OAuth, migration."""
from __future__ import annotations

import os

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ... import migration as mig
from ...accounts import focus as acc_focus
from ...accounts import publish_eligibility
from ...adapters import get_adapter
from ...workflow import WorkflowError, kill_switch_on
from .. import core
from ..core import _admin, _render_url, back, db, page, who

router = APIRouter()


@router.get("/voice", response_class=HTMLResponse)
def voice_page(request: Request, brand: str = ""):
    """Brand voice: the base tone from config plus the team's own rules, which feed the writers, the editor and the critic."""
    from ... import voice
    from ...accounts import load_brands
    brands = [{"brand_id": b["brand_id"], "name": b.get("name") or b["brand_id"], "tone": (b.get("voice") or {}).get("tone") or "",
               "role": (b.get("voice") or {}).get("role") or "", "rules": voice.rules(db(), b["brand_id"])} for b in load_brands()]
    return page(request, "voice.html", brands=brands, pick=brand, scopes=voice.SCOPES)


@router.post("/voice/{brand_id}/add")
def voice_add(request: Request, brand_id: str, text: str = Form(...), scope: str = Form("all"), actor: str = Form("")):
    from ... import voice
    try:
        voice.add(db(), brand_id, text, scope, who(request, actor))
    except (ValueError, WorkflowError) as e:
        return back(request, f"/voice?brand={brand_id}", err=str(e))
    return back(request, f"/voice?brand={brand_id}#{brand_id}", "Rule added — the next drafts and cuts follow it.")


@router.post("/voice/{brand_id}/remove")
def voice_remove(request: Request, brand_id: str, rule_id: str = Form(...), actor: str = Form("")):
    from ... import voice
    try:
        voice.remove(db(), brand_id, rule_id, who(request, actor))
    except WorkflowError as e:
        return back(request, f"/voice?brand={brand_id}", err=str(e))
    return back(request, f"/voice?brand={brand_id}#{brand_id}", "Rule removed.")


@router.get("/autopilot", response_class=HTMLResponse)
def autopilot_page(request: Request):
    """Lanes that may post without a person, what they posted, and the switches."""
    from ... import autopilot as ap
    d = db()
    rows = ap.recent(d)
    for r in rows[:40]:
        v = d.get("variants", "variant_id", r["variant_id"]) or {}
        r["render_url"] = _render_url(request, v) if v.get("render_status") == "rendered" else ""
    return page(request, "autopilot.html", on=ap.is_on(d), lanes=ap.lanes(d), rows=rows,
                bar=ap.STREAK_BAR, critic=ap.CRITIC_BAR)


@router.post("/autopilot/switch")
def autopilot_switch(request: Request, on: str = Form(""), actor: str = Form("")):
    from ... import autopilot as ap
    try:
        from ... import controls
        controls.set(db(), ap.SWITCH, on == "1", who(request, actor), settings=core.settings)
    except (WorkflowError, ValueError) as e:
        return back(request, "/autopilot", err=str(e))
    return back(request, "/autopilot", "Autopilot is on: switched-on lanes post on their own." if on == "1"
                else "Autopilot is off: every post waits for a person.")


@router.post("/autopilot/lane")
def autopilot_lane(request: Request, lane: str = Form(...), on: str = Form(""), actor: str = Form("")):
    from ... import autopilot as ap
    try:
        from ... import controls
        controls.set(db(), ap.LANE + lane, on == "1", who(request, actor), settings=core.settings)
    except (WorkflowError, ValueError) as e:
        return back(request, "/autopilot", err=str(e))
    return back(request, "/autopilot", f"{lane.replace('|', ' · ')} is {'on' if on == '1' else 'off'}.")


@router.post("/autopilot/pull")
def autopilot_pull(request: Request, vid: str = Form(...), note: str = Form(""), actor: str = Form("")):
    from ... import autopilot as ap
    try:
        ap.pull_back(db(), vid, who(request, actor), note)
    except (ValueError, WorkflowError) as e:
        return back(request, "/autopilot", err=str(e))
    return back(request, "/autopilot", "Pulled back to review. That lane's streak starts again.")


@router.get("/accounts", response_class=HTMLResponse)
def accounts(request: Request):
    from ... import oauth
    d = db()
    rows = []
    for a in d.all("accounts", order="canonical_brand_id, platform"):
        ok, reasons = publish_eligibility(a, core.settings, kill_switch_on(d))
        rows.append({**a, "live_ok": ok, "reasons": reasons, "provider": oauth.PLATFORM_PROVIDER.get(a["platform"], "")})
    caps = {p: get_adapter(p, settings=core.settings).capabilities() for p in sorted({a["platform"] for a in rows})}
    apps = []
    for p in oauth.PROVIDERS.values():
        try:
            status = oauth.app_status(p.key)
        except Exception as e:  # secret store unreachable: show it, don't 500
            status = {"configured": False, "client_id_hint": "", "error": str(e)[:120]}
        apps.append({"p": p, "redirect_uri": oauth.redirect_uri(p.key), **status,
                     "accounts": [r for r in rows if r["provider"] == p.key]})
    try:
        meta_user = oauth.meta_user_token_status()
    except Exception as e:  # secret store unreachable
        meta_user = {"connected": False, "error": str(e)[:120]}
    return page(request, "accounts.html", rows=rows, caps=caps, apps=apps, meta_user=meta_user)


def _tiktok_page(request: Request, **kw):
    d = db()
    tiktok = [a for a in d.all("accounts", "platform='tiktok'", order="account_id")
              if a["account_id"] not in set(acc_focus().get("removed") or [])]
    recent = d.all("audit_log", "action='tiktok_export_imported'", order="id DESC", limit=10)
    kw.setdefault("account_id", next((a["account_id"] for a in tiktok if a["account_id"] in set(acc_focus().get("worked") or [])), ""))
    return page(request, "tiktok_export.html", tiktok=tiktok, recent=recent, **kw)


@router.get("/accounts/tiktok-export", response_class=HTMLResponse)
def tiktok_export_page(request: Request):
    return _tiktok_page(request)


@router.post("/accounts/tiktok-export", response_class=HTMLResponse)
async def tiktok_export_read(request: Request):
    import base64

    from ... import tiktok_export
    form = await request.form()
    f = form.get("file")
    data = await f.read() if f is not None and hasattr(f, "read") else b""
    if len(data) > 5_000_000:
        return back(request, "/accounts/tiktok-export", err="That file is over 5 MB — export one tab at a time")
    try:
        parsed = tiktok_export.parse(f.filename or "export.csv", data)
    except (tiktok_export.ExportError, ValueError, KeyError, IndexError) as e:
        return back(request, "/accounts/tiktok-export", err=f"Couldn't read it: {e}")
    names = sorted({m for r in parsed["rows"] for m in r["metrics"]})
    return _tiktok_page(request, parsed=parsed, filename=f.filename, data_b64=base64.b64encode(data).decode(),
                        account_id=form.get("account_id") or "", metric_names=names)


@router.post("/accounts/tiktok-export/save")
def tiktok_export_save(request: Request, account_id: str = Form(...), filename: str = Form(""), data: str = Form(...)):
    import base64

    from ... import tiktok_export
    try:
        parsed = tiktok_export.parse(filename, base64.b64decode(data))
        r = tiktok_export.save(db(), account_id, parsed, request.state.user or "dashboard")
    except (tiktok_export.ExportError, ValueError) as e:
        return back(request, "/accounts/tiktok-export", err=str(e))
    what = f"{r['posts']} videos, " if r["posts"] else ""
    return back(request, "/accounts/tiktok-export", f"Saved {what}{r['metrics']} numbers for {account_id}.")


@router.get("/platforms", response_class=HTMLResponse)
def platforms_page(request: Request):
    """TikTok, YouTube, X, LinkedIn: is each ready to post for real, what it waits on, and the rehearsals held meanwhile."""
    from ... import platforms
    d = db()
    rows = platforms.overview(d)
    for r in rows:
        for x in r["rehearsals"]:
            x["render_url"] = _render_url(request, x) if x.get("render_status") == "rendered" else ""
    return page(request, "platforms.html", rows=rows, admin=bool(request.state.admin or not core.settings.agent_api_key))


@router.post("/platforms/ready")
def platforms_ready(request: Request, platform: str = Form(...), ready: str = Form(""), actor: str = Form("")):
    from ... import platforms
    _admin(request)
    try:
        from ... import controls
        if not platforms.is_gated(platform):
            raise ValueError(f"{platform} has no readiness switch")
        controls.set(db(), platforms.key(platform), ready == "1", who(request, actor), settings=core.settings)
    except (ValueError, WorkflowError) as e:
        return back(request, "/platforms", err=str(e))
    label = platforms.GATED[platform]["label"]
    return back(request, "/platforms", f"{label} is ready: its posts go out for real once the account is authorized." if ready == "1"
                else f"{label} is not ready: its posts are held as rehearsals.")


@router.post("/oauth/app/{provider}")
def oauth_save_app(request: Request, provider: str, client_id: str = Form(""), client_secret: str = Form("")):
    from ... import oauth
    _admin(request)
    try:
        oauth.save_app(provider, client_id, client_secret, db(), request.state.user or "dashboard")
    except (KeyError, ValueError) as e:
        return back(request, "/accounts", err=str(e))
    return back(request, "/accounts", f"Saved the {oauth.PROVIDERS[provider].label} app credentials")


@router.post("/oauth/app/meta/config")
def oauth_meta_config(request: Request, config_id: str = Form("")):
    from ... import oauth
    _admin(request)
    try:
        oauth.save_meta_config(config_id, db(), request.state.user or "dashboard")
    except ValueError as e:
        return back(request, "/accounts", err=str(e))
    return back(request, "/accounts", "Saved the Meta login configuration" if config_id.strip() else "Cleared the Meta configuration")


@router.get("/oauth/start/{provider}")
def oauth_start(request: Request, provider: str, account: str = ""):
    """Top-level navigation (platform consent screens refuse iframes)."""
    from ... import oauth
    _admin(request)
    if provider not in oauth.PROVIDERS:
        raise HTTPException(404)
    try:
        url = oauth.start(db(), provider, account, request.state.user or "dashboard")
    except (LookupError, ValueError) as e:
        return page(request, "oauth_result.html", result=None, error=str(e), portal=_portal_accounts())
    return RedirectResponse(url, status_code=302)


@router.get("/oauth/callback/{provider}")
def oauth_callback(request: Request, provider: str):
    from ... import oauth
    _admin(request)
    if provider not in oauth.PROVIDERS:
        raise HTTPException(404)
    try:
        result = oauth.callback(db(), provider, dict(request.query_params), request.state.user or "dashboard")
        return page(request, "oauth_result.html", result=result, error="", portal=_portal_accounts(),
                    label=oauth.PROVIDERS[provider].label)
    except (PermissionError, LookupError) as e:
        return page(request, "oauth_result.html", result=None, error=str(e), portal=_portal_accounts())


def _portal_accounts() -> str:
    return os.environ.get("PLN_PORTAL_ACCOUNTS_URL", "https://ops.proleaguenetwork.com/social/growth/accounts")


@router.post("/accounts/confirm-ownership")
def confirm_ownership(request: Request, account_id: str = Form("")):
    """'These are ours': record PLN ownership (all unverified accounts, or one). Doesn't connect or authorize."""
    from ...accounts import set_verification
    _admin(request)
    d = db()
    actor = request.state.user or "dashboard"
    ids = [account_id] if account_id else [a["account_id"] for a in d.all("accounts", "verification_status='unverified'")]
    for i in ids:
        set_verification(d, i, "ownership_confirmed", actor, owner=f"Pro League Network (confirmed by {actor})")
    return back(request, "/accounts", f"Ownership confirmed for {len(ids)} account(s)")


@router.get("/migration", response_class=HTMLResponse)
def migration(request: Request):
    d = db()
    mig.sync_decisions(d)
    return page(request, "migration.html", sheets=mig.decision_sheet(d),
                proposals=d.all("profile_change_proposals", order="account_id, field"),
                plan=[t for t in mig.ninety_day_plan() if t["phase"] != "report"],
                ann=mig.announcement_variants("instagram"), report=mig.weekly_report(d),
                tracking=__import__("pln_agent.migration_tracking", fromlist=["track"]).track(d, persist=False))


@router.post("/migration/approve")
def migration_approve(request: Request, platform: str = Form(...), actor: str = Form("")):
    try:
        mig.approve_decision(db(), platform, who(request, actor))
    except WorkflowError as e:
        return back(request, "/migration", err=str(e))
    return back(request, "/migration", f"{platform} decision approved")


@router.post("/migration/propose")
def migration_propose(request: Request, actor: str = Form("")):
    n = len(mig.propose_profile_changes(db(), request.state.user or actor or "dashboard"))
    return back(request, "/migration", f"{n} proposals created")


@router.post("/migration/proposal/{pid}")
def migration_review(request: Request, pid: int, decision: str = Form(...), actor: str = Form("")):
    try:
        mig.review_proposal(db(), pid, decision, who(request, actor))
        return back(request, "/migration", f"Proposal #{pid} → {decision}")
    except (PermissionError, WorkflowError) as e:
        return back(request, "/migration", err=str(e))
