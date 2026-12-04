"""Community desk: comments, drafted replies, decisions."""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from ...workflow import WorkflowError
from .. import core
from ..core import _admin, back, bg_status, db, page, run_later, who

router = APIRouter()


@router.get("/community", response_class=HTMLResponse)
def community_page(request: Request, status: str = "", account: str = "", brand: str = "", platform: str = "",
                   kind: str = "", risk: str = ""):
    import json as _json

    from ... import community as cm
    d = db()
    sts = tuple(x for x in status.split(",") if x) or cm.OPEN
    rows = cm.inbox(d, sts, account=account, brand=brand, platform=platform, kind=kind, risk=risk)
    accs = {a["account_id"]: a for a in d.all("accounts")}
    raw = d.kv_get("community:faqs")
    f = {"status": status, "account": account, "brand": brand, "platform": platform, "kind": kind, "risk": risk}
    return page(request, "community.html", bg=bg_status("community"), rows=rows, accs=accs, s=cm.summary(d), sla=cm.sla(d),
                faqs=_json.loads(raw) if raw else cm.faqs(d), status=",".join(sts), cfg=cm.config(), f=f,
                here="/community" + ("?" + urlencode({k: v for k, v in f.items() if v}) if any(f.values()) else ""),
                comment_accounts=sorted({r["account_id"] for r in d.query("SELECT DISTINCT account_id FROM comments")}),
                comment_brands=sorted({r["brand_id"] for r in d.query("SELECT DISTINCT brand_id FROM comments") if r["brand_id"]}))


def _community_next(nxt: str) -> str:
    return nxt if nxt.startswith("/community") and "//" not in nxt else "/community"


@router.post("/community/refresh")
def community_refresh(request: Request):
    from ... import community as cm
    _admin(request)
    actor = request.state.user or "dashboard"

    def work(d):
        r = cm.refresh(d, core.settings, actor=actor)
        errs = "; ".join(f"{k}: {v}" for k, v in list(r["errors"].items())[:3])
        return f"Fetched {r['new']} new comment(s)" + (f". Problems: {errs}" if errs else "")
    run_later("community", work, actor)
    return back(request, "/community", "Fetching comments in the background — this page updates when it's done.")


@router.post("/community/bulk-approve")
def community_bulk_approve(request: Request, ids: list[str] = Form([]), actor: str = Form(""), next: str = Form("/community")):
    from ... import community as cm
    url = _community_next(next)
    try:
        r = cm.bulk_approve(db(), ids, who(request, actor))
    except WorkflowError as e:
        return back(request, url, err=str(e))
    if not ids:
        return back(request, url, err="Tick the drafts to approve first.")
    msg = f"Approved {len(r['approved'])} repl{'y' if len(r['approved']) == 1 else 'ies'}"
    if r["skipped"]:
        msg += f"; skipped {len(r['skipped'])} (only complete, low-risk drafts go in bulk: open those one by one)"
    return back(request, url, msg + ". They send on the next tick (simulated unless live publishing is on).")


@router.post("/community/{comment_id:path}/decide")
def community_decide(request: Request, comment_id: str, action: str = Form(...), text: str = Form(None),
                     note: str = Form(""), actor: str = Form(""), next: str = Form("/community")):
    from ... import community as cm
    url = _community_next(next)
    try:
        cm.decide(db(), comment_id, action, who(request, actor), text, note)
    except (KeyError, ValueError, WorkflowError) as e:
        return back(request, url, err=str(e))
    tail = {"approve": " — it sends on the next tick (simulated unless live publishing is on)",
            "hide": " — it's hidden on the next tick (simulated unless live publishing is on)"}.get(action, "")
    return back(request, url, f"{action}: done{tail}")
