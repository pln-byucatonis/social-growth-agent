"""Controls page: every switch in one place, with its change log. Everyone can view; changes need an ops admin.

Kept out of app.py (which is being split into route modules); included there with one `include_router` line.
"""
from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

router = APIRouter()


@router.get("/controls", response_class=HTMLResponse)
def controls_page(request: Request, key: str = ""):
    from .. import controls
    from . import app as web
    d = web.db()
    groups = controls.overview(d, web.settings)
    keys = sorted({r["entity_id"] for r in d.query(
        f"SELECT DISTINCT entity_id FROM audit_log WHERE action='{controls.AUDIT_ACTION}'")})
    return web.page(request, "controls.html", groups=groups, log=controls.changes(d, key), key=key, keys=keys,
                    admin=bool(request.state.admin or not web.settings.agent_api_key))


@router.post("/controls/set")
def controls_set(request: Request, key: str = Form(...), value: str = Form(""), confirm: str = Form(""),
                 reset: str = Form(""), reason: str = Form(""), actor: str = Form("")):
    from .. import controls
    from ..workflow import WorkflowError
    from . import app as web
    web._admin(request)
    anchor = "/controls"  # back() appends ?msg=, so no #fragment here
    try:
        c = controls.find(key, web.db(), web.settings)
        if c.danger == "high" and confirm != "1":
            raise controls.ControlError(f"Tick “I understand” to change {c.label}.")
        name = web.who(request, actor)
        if reset:
            v = controls.reset(web.db(), key, name, web.settings)
        else:
            v = controls.set(web.db(), key, value, name, reason, web.settings)
    except (ValueError, WorkflowError) as e:
        return web.back(request, anchor, err=str(e))
    shown = ("on" if v else "off") if isinstance(v, bool) else (v if v != "" else "cleared")
    return web.back(request, anchor, f"{c.label}: {shown}")
