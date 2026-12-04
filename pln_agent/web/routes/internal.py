"""Machine endpoints: the scheduler tick and the liveness probe (auth handled in core middleware)."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter

from ...workflow import kill_switch_on
from .. import core
from ..core import db

router = APIRouter()


@router.post("/internal/tick")
def internal_tick(ops: int = 0):
    """One worker pass: every due job in pln_agent/jobs.py (publisher first; the ops portal refresh every 6 hours by
    its own schedule, so `?ops=1` is accepted but no longer needed). Called by EventBridge Scheduler: App Runner
    throttles CPU between requests, so a background thread is not a reliable clock there."""
    from ...worker import tick
    r = tick(db(), core.settings, bool(ops))
    oc = r.get("ops_clips")
    return {"ok": True, "planned": r.get("planner", r.get("planned", 0)), "publisher": r.get("publisher", []),
            "ops_clips": oc.get("imported") if isinstance(oc, dict) else None,
            "jobs": {k: (v if isinstance(v, str) else ("failed" if isinstance(v, dict) and "failed" in v else "ok"))
                     for k, v in r.items()}}


@router.get("/healthz")
def healthz():
    return {"ok": True, "dry_run": core.settings.dry_run, "publishing_enabled": core.settings.publishing_enabled,
            "kill_switch": kill_switch_on(db()), "time": datetime.now(timezone.utc).isoformat()}
