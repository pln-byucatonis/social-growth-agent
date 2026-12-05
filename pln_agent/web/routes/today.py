"""Today: the home page, the kill switch and the run sheet (lock / unschedule a day's posts)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from ...recommendations import recommendations
from ...workflow import WorkflowError
from .. import core
from ..core import _render_url, back, bg_status, db, page, run_later, who

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def home(request: Request):
    from ... import growth_officer as cgo
    d = db()
    counts = {r["state"]: r["n"] for r in d.query("SELECT state, COUNT(*) AS n FROM variants GROUP BY state")}
    jobs = d.all("publish_jobs", order="updated_at DESC")[:12]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    upcoming = d.query("SELECT s.variant_id, s.account_id, s.slot_at, v.hook FROM schedules s LEFT JOIN variants v ON v.variant_id=s.variant_id "
                       "WHERE s.state='scheduled' AND s.slot_at >= ? ORDER BY s.slot_at", [now.isoformat()])[:8]
    next24 = sum(1 for u in upcoming if u["slot_at"] < (now + timedelta(hours=24)).isoformat())
    esc = d.one("SELECT COUNT(*) AS n FROM comments WHERE status='escalated'")["n"]
    waiting = d.one("SELECT COUNT(*) AS n FROM comments WHERE status IN ('drafted','needs_answer')")["n"]
    failed = sum(1 for j in d.all("publish_jobs", "state IN ('failed','blocked')"))
    last = d.one("SELECT MAX(published_at) AS m FROM posts p JOIN accounts a ON a.account_id=p.account_id WHERE a.brand_id IN ('pln','carjitsu','putt_tour')")
    brief = cgo.latest_brief(d) or {}
    actions = [a for a in brief.get("actions", []) if a["priority"] in ("P0", "P1")][:8]
    return page(request, "home.html", counts=counts, jobs=jobs, recs=recommendations(d)[:12], upcoming=upcoming, next24=next24,
                esc=esc, waiting_replies=waiting, failed=failed, last_post=(last or {}).get("m"), actions=actions, brief=brief)


@router.post("/kill")
def kill(request: Request, state: str = Form(...), actor: str = Form(""), reason: str = Form("")):
    try:
        from ... import controls
        controls.set(db(), "kill_switch", state == "on", who(request, actor), reason, settings=core.settings)
    except (WorkflowError, ValueError) as e:
        return back(request, "/", err=str(e))
    return back(request, "/", f"Emergency stop {state.upper()}")


@router.get("/runsheet", response_class=HTMLResponse)
def runsheet_page(request: Request, day: str = "", all: int = 0):
    from ... import runsheet
    today = datetime.now(ZoneInfo(core.settings.timezone)).date()
    try:
        d = (today + timedelta(days=1)) if day == "tomorrow" else (date.fromisoformat(day[:10]) if day else today)
    except ValueError:
        d = today  # a mangled address shows today rather than an error page
    sheet = runsheet.day_sheet(db(), core.settings, d, focus=not all)
    from ...tiktok_post import chosen as tiktok_chosen
    for r in sheet["rows"]:  # play-in-place preview, with sound, before approving
        v = db().get("variants", "variant_id", r["variant_id"]) or {}
        r["render_url"] = _render_url(request, v) if v.get("render_status") == "rendered" else ""
        r["caption"], r["hashtags"], r["post_type"] = v.get("caption") or "", v.get("hashtags") or [], v.get("post_type") or ""
        r["state"], r["writers_status"] = v.get("state") or r.get("state"), v.get("writers_status") or ""
        r["brief"] = ((v.get("treatment") or {}).get("brief") or {}).get("goal") or ""
        r["tiktok_settings"] = r.get("platform") == "tiktok" and not tiktok_chosen(v)  # a person picks these first
    from ...team_tasks import pins_for_day
    challenge_vids = {p["variant_id"] for p in pins_for_day(db(), d.isoformat(), core.settings.timezone)}
    props = [r for r in sheet["rows"] if r["kind"] == "proposed"]
    pinned = [r for r in props if r.get("pinned")]
    # what needs a decision: posts a team challenge pinned for the day; on days without any, the planner's proposals
    approve = pinned if challenge_vids else props
    waiting = runsheet.approved_waiting(db(), core.settings, exclude={r["variant_id"] for r in sheet["rows"]},
                                        accounts=None if all else set((sheet.get("focus") or {}).get("connected") or []) or None)
    strip = runsheet.status_strip(db(), core.settings)
    from ... import results
    posted = results.recent(db(), days=14, accounts=None if all else set((sheet.get("focus") or {}).get("connected") or []) or None, limit=12)
    return page(request, "runsheet.html", s=sheet, day=d, today=today, prev=(d - timedelta(days=1)).isoformat(), waiting=waiting, strip=strip, posted=posted,
                next=(d + timedelta(days=1)).isoformat(), approve=approve,
                # the last background lock's result, unless this page load already carries a fresher one
                bg=None if (request.query_params.get("msg") or request.query_params.get("err")) else bg_status("runsheet"),
                # a day a team challenge planned shows only those posts; the planner's extras are one click away
                suggestions=[r for r in props if r not in approve] if (all or not challenge_vids) else [],
                hidden=0 if (all or not challenge_vids) else len([r for r in sheet["rows"] if r["variant_id"] not in challenge_vids]),
                scheduled=[r for r in sheet["rows"] if r["kind"] == "scheduled" and (all or not challenge_vids or r["variant_id"] in challenge_vids)],
                now=datetime.now(ZoneInfo(core.settings.timezone)))


INLINE_LOCK = 12  # more picks than this go to the background (the ops proxy gives a request 25 seconds)


@router.post("/runsheet/lock")
def runsheet_lock(request: Request, pick: list[str] = Form([]), day: str = Form(""), actor: str = Form(""), one: str = Form("")):
    from ... import runsheet
    try:
        reviewer = who(request, actor)
    except WorkflowError as e:
        return back(request, f"/runsheet?day={day}", err=str(e))
    # a row's own "Approve & schedule" button locks just that post, whatever else is ticked
    picks = [tuple(p.split("|", 1)) for p in ([one] if one else pick) if "|" in p]
    if not picks:
        return back(request, f"/runsheet?day={day}", err="Tick at least one post to lock in.")

    def work(d):
        r = runsheet.lock(d, picks, reviewer)
        msg = f"Scheduled {len(r['scheduled'])} post(s)"
        if r["needs_second_approver"]:
            msg += f"; {len(r['needs_second_approver'])} need a second approver (rights policy)"
        if r["moved"]:
            msg += "; moved a day (daily limit): " + "; ".join(m["variant_id"] for m in r["moved"][:4])
        if r["failed"]:
            msg += "; not scheduled: " + "; ".join(f"{f['variant_id']}: {f['error']}" for f in r["failed"][:4])
        return msg
    if len(picks) <= INLINE_LOCK:  # a handful takes a few seconds: do it now, so the page you land on is up to date
        try:
            msg = work(db())
        except Exception as e:  # noqa: BLE001
            return back(request, f"/runsheet?day={day}", err=f"Couldn't lock in: {str(e)[:200]}")
        bad = "need a second approver" in msg or "not scheduled" in msg
        return back(request, f"/runsheet?day={day}", **({"err": msg} if bad else {"msg": msg}))
    run_later("runsheet", work, reviewer)
    return back(request, f"/runsheet?day={day}", "Locking in the selected posts… this page refreshes when it's done.")


@router.post("/runsheet/unschedule")
def runsheet_unschedule(request: Request, vid: str = Form(...), day: str = Form(""), actor: str = Form("")):
    from ... import runsheet
    try:
        runsheet.unschedule(db(), vid, who(request, actor))
    except WorkflowError as e:
        return back(request, f"/runsheet?day={day}", err=str(e))
    return back(request, f"/runsheet?day={day}", "Unscheduled — it's back to approved.")
