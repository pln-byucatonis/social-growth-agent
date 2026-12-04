"""Admin: health checks and the audit log."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from .. import core
from ..core import back, db, page

router = APIRouter()


@router.get("/health", response_class=HTMLResponse)
def health_page(request: Request):
    from ... import health
    return page(request, "health.html", h=health.latest(db()), every=health.EVERY_MIN)


@router.post("/health/run")
def health_run(request: Request):
    from ... import health
    health.run(db(), core.settings, actor=request.state.user or "dashboard")
    return back(request, "/health", "Checked just now.")


@router.get("/audit", response_class=HTMLResponse)
def audit(request: Request, actor: str = "", q: str = ""):
    where, params = ["1=1"], []
    if actor:
        where.append("actor=?"), params.append(actor)
    if q:
        where.append("(action LIKE ? OR entity_id LIKE ?)"), params.extend([f"%{q}%", f"%{q}%"])
    d = db()
    actors = [r["actor"] for r in d.query("SELECT actor, COUNT(*) AS n FROM audit_log GROUP BY actor ORDER BY n DESC")][:30]
    return page(request, "audit.html", rows=d.all("audit_log", " AND ".join(where), params, order="id DESC")[:300],
                actors=actors, actor=actor, q=q)
