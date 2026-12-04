"""Calendar and cadence."""
from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from ...calendar_planner import plan_week
from .. import core
from ..core import _admin, back, db, page

router = APIRouter()


@router.get("/calendar", response_class=HTMLResponse)
def calendar(request: Request, start: str = ""):
    s = date.fromisoformat(start) if start else date.today() + timedelta(days=1)
    plan = plan_week(db(), core.settings, s, states=("in_review", "approved", "scheduled"), persist=False)
    days: dict[str, list] = {}
    for p in plan["placed"]:
        days.setdefault(p["slot"].strftime("%a %b %d"), []).append(p)
    return page(request, "calendar.html", plan=plan, days=days, start=s.isoformat())


@router.get("/cadence", response_class=HTMLResponse)
def cadence_page(request: Request):
    d = db()
    accs = {a["account_id"]: a for a in d.all("accounts")}
    rows = [{**r, "acc": accs.get(r["account_id"], {})} for r in d.all("cadence", order="account_id")]
    order = {"increase": 0, "decrease": 1, "production_limited": 2, "hold": 3, "collect_baseline": 4}
    rows.sort(key=lambda r: (order.get(r["action"], 9), r["account_id"]))
    import json as _json

    from ...calendar_planner import slot_hypotheses
    from ...publishing import account_slots
    hyp = slot_hypotheses()
    for r in rows:
        raw = d.kv_get(f"slots:{r['account_id']}")
        r["slots_learned"] = _json.loads(raw) if raw else None
        r["slots_used"], r["slots_why"] = account_slots(d, r["account_id"], r["acc"].get("platform", ""), hyp)
    tests = d.all("experiments", "variable='frequency'", order="week_start")
    return page(request, "cadence.html", rows=rows, tests=tests)


@router.post("/cadence/{account_id}/frequency-test")
def cadence_frequency_test(request: Request, account_id: str):
    from ...publishing import plan_frequency_test
    _admin(request)
    rows = plan_frequency_test(db(), account_id, actor=request.state.user or "dashboard")
    return back(request, "/cadence", f"Planned a 3-week frequency test for {account_id} starting {rows[0]['week_start']}")


@router.post("/cadence/recompute")
def cadence_recompute(request: Request):
    from ...cadence import recommend_all
    _admin(request)
    n = len(recommend_all(db()))
    return back(request, "/cadence", f"Recomputed {n} accounts")
