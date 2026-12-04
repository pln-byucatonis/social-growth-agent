"""Run sheet: one day's posts, by time, so a reviewer can lock tomorrow in the night before.

Two kinds of rows:
* scheduled — already approved and queued, with the publish job's state (and whether it will go out live
  or simulated);
* proposed — what the calendar planner would post that day from drafts in review / approved, at each
  account's best learned window (or its starting slot), with why that time was picked.

Locking a proposed row approves it (when the reviewer may) and schedules it at the proposed time; content that
needs a second approver stays in review and says so. Unscheduling puts a post back to approved.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .accounts import publish_eligibility
from .config import Settings
from .db import DB, now_iso


def _local(ts: str, tz: ZoneInfo) -> datetime:
    d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(tz)


def focus_accounts(db: DB) -> dict:
    """Worked accounts (config/focus.json) split into connected (the run sheet proposes for these) and not yet."""
    import json
    from .config import CONFIG_DIR
    try:
        cfg = json.loads((CONFIG_DIR / "focus.json").read_text())
    except FileNotFoundError:
        return {}
    accs = {a["account_id"]: a for a in db.all("accounts")}
    worked = [accs[a] for a in cfg.get("worked") or [] if a in accs]
    return {"connected": [a["account_id"] for a in worked if a.get("verification_status") == "oauth_connected"],
            "waiting": [a["account_id"] for a in worked if a.get("verification_status") != "oauth_connected"]}


def _two_person(flags: dict) -> bool:
    """Whether the post needs two approvers under today's rights policy (the flag saved on the post can be older)."""
    from .rights import SENSITIVE
    return any(f in SENSITIVE for f in flags.get("review_flags") or [])


def day_sheet(db: DB, settings: Settings, day: date, focus: bool = True) -> dict:
    """focus: the planner proposes only for the worked accounts that are connected (config/focus.json); scheduled
    posts and team-challenge pins always show."""
    from .calendar_planner import plan_week, slot_hypotheses
    from .publishing import account_slots
    from .workflow import kill_switch_on
    tz = ZoneInfo(settings.timezone)
    start = datetime.combine(day, datetime.min.time(), tz).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    accs = {a["account_id"]: a for a in db.all("accounts")}
    ks = kill_switch_on(db)
    rows = []
    taken: dict[str, list[datetime]] = {}
    day_scheds = db.all("schedules", "state IN ('scheduled','done','missed') AND slot_at >= ? AND slot_at < ?",
                        [start.replace(microsecond=0).isoformat(), end.replace(microsecond=0).isoformat()])
    db.prefetch("variants", "variant_id", [s["variant_id"] for s in day_scheds])
    for s in day_scheds:
        v = db.get("variants", "variant_id", s["variant_id"]) or {}
        job = (db.query("SELECT state, mode, last_error FROM publish_jobs WHERE variant_id=? ORDER BY created_at DESC", [s["variant_id"]]) or [{}])[0]
        acc = accs.get(s["account_id"], {})
        live, why_not = publish_eligibility(acc, settings, ks) if acc else (False, ["unknown account"])
        t = _local(s["slot_at"], tz)
        taken.setdefault(s["account_id"], []).append(t)
        rows.append({"kind": "scheduled", "time": t, "variant_id": s["variant_id"], "account_id": s["account_id"],
                     "handle": acc.get("username_original") or s["account_id"], "platform": acc.get("platform", ""),
                     "brand_id": acc.get("brand_id", ""), "hook": v.get("hook", ""), "state": v.get("state", ""),
                     "job": job.get("state"), "mode": "live" if live else "simulated", "why_not_live": why_not,
                     "error": job.get("last_error"), "qc": (v.get("render_qc") or {}).get("passed")})
    # posts a team challenge's schedule task pinned to this day (you lock them like any proposal)
    from .team_tasks import pins_for_day
    pinned = set()
    pins = pins_for_day(db, day.isoformat(), settings.timezone)
    db.prefetch("variants", "variant_id", [p["variant_id"] for p in pins])
    for p in pins:
        v = db.get("variants", "variant_id", p["variant_id"]) or {}
        if v.get("state") in ("scheduled", "publishing", "published", "simulated"):
            continue
        acc = accs.get(p["account_id"], {})
        live, why_not = publish_eligibility(acc, settings, ks) if acc else (False, [])
        t = _local(p["slot_at"], tz)
        pinned.add(p["variant_id"])
        taken.setdefault(p["account_id"], []).append(t)
        flags = (v.get("risk_flags") or {})
        rows.append({"kind": "proposed", "pinned": True, "task_id": p["task_id"], "thread_id": p["thread_id"], "time": t,
                     "variant_id": p["variant_id"], "account_id": p["account_id"], "handle": acc.get("username_original") or p["account_id"],
                     "platform": acc.get("platform", ""), "brand_id": acc.get("brand_id", ""), "hook": v.get("hook", ""),
                     "state": v.get("state", ""), "route_role": v.get("route_role", ""),
                     "why_time": f"Team challenge, post {p['n']}" + (f" — {p['moved']}" if p.get("moved") else ""),
                     "mode": "live" if live else "simulated", "why_not_live": why_not, "two_person": _two_person(flags),
                     "qc": (v.get("render_qc") or {}).get("passed"), "render": v.get("render_status")})
    fa = focus_accounts(db) if focus else {}
    keep = set(fa.get("connected") or []) if fa else None
    if keep is not None:
        # scheduled posts and a team challenge's pins are commitments already made: they always show
        rows = [r for r in rows if r["kind"] == "scheduled" or r.get("pinned") or r["account_id"] in keep]
    plan = plan_week(db, settings, day, days=1, states=("in_review", "approved"), persist=False)
    db.prefetch("variants", "variant_id", [p["variant_id"] for p in plan["placed"]])
    hyp = slot_hypotheses()
    for p in plan["placed"]:
        t = p["slot"].astimezone(tz)
        if p["variant_id"] in pinned or (keep is not None and p["account_id"] not in keep):
            continue
        if any(abs((t - x).total_seconds()) < 3600 for x in taken.get(p["account_id"], [])):
            continue  # an already-scheduled post holds that hour
        v = db.get("variants", "variant_id", p["variant_id"]) or {}
        acc = accs.get(p["account_id"], {})
        _, why = account_slots(db, p["account_id"], p["platform"], hyp)
        live, why_not = publish_eligibility(acc, settings, ks) if acc else (False, [])
        flags = (v.get("risk_flags") or {})
        rows.append({"kind": "proposed", "time": t, "variant_id": p["variant_id"], "account_id": p["account_id"],
                     "handle": acc.get("username_original") or p["account_id"], "platform": p["platform"],
                     "brand_id": acc.get("brand_id", ""), "hook": p["hook"], "state": p["state"], "score": p.get("score"),
                     "route_role": p["route_role"], "why_time": why, "mode": "live" if live else "simulated",
                     "why_not_live": why_not, "two_person": _two_person(flags),
                     "qc": (v.get("render_qc") or {}).get("passed"), "render": v.get("render_status")})
    rows.sort(key=lambda r: (r["time"], r["handle"]))
    return {"day": day.isoformat(), "timezone": settings.timezone, "rows": rows, "unplaced": plan["unplaced"][:40], "focus": fa,
            "counts": {"scheduled": sum(r["kind"] == "scheduled" for r in rows), "proposed": sum(r["kind"] == "proposed" for r in rows),
                       "pinned": len(pinned)}}


def lock(db: DB, picks: list[tuple[str, str]], reviewer: str) -> dict:
    """picks: (variant_id, ISO slot). Approve where needed, then schedule at the slot."""
    from .workflow import WorkflowError, approve, schedule
    out = {"scheduled": [], "needs_second_approver": [], "failed": [], "moved": []}
    for vid, slot in picks:
        try:
            v = db.get("variants", "variant_id", vid)
            if v and v["state"] == "in_review":
                r = approve(db, vid, reviewer, note="run sheet")
                if r["state"] != "approved":
                    out["needs_second_approver"].append(vid)
                    continue
            job = schedule(db, vid, datetime.fromisoformat(slot), reviewer)
            out["scheduled"].append(vid)
            if job.get("moved"):
                out["moved"].append({"variant_id": vid, "why": job["moved"]})
        except (WorkflowError, KeyError, ValueError) as e:
            out["failed"].append({"variant_id": vid, "error": str(e)[:200]})
    db.audit(reviewer, "runsheet_locked", "schedules", "", {k: len(v) for k, v in out.items()})
    return out


def unschedule(db: DB, vid: str, actor: str) -> None:
    """Take a queued post off the schedule; it goes back to approved and keeps its approvals."""
    from .workflow import WorkflowError
    v = db.get("variants", "variant_id", vid)
    if not v or v["state"] != "scheduled":
        raise WorkflowError("only a scheduled post can be unscheduled")
    for j in db.all("publish_jobs", "variant_id=? AND state IN ('queued','halted')", [vid]):
        # free the idempotency key (unique) so the same post can be scheduled again later
        db.update("publish_jobs", "job_id", j["job_id"], {"state": "cancelled", "last_error": "unscheduled from run sheet",
                                                          "idempotency_key": f"{j['idempotency_key']}:unscheduled:{j['job_id']}",
                                                          "updated_at": now_iso()})
    for s in db.all("schedules", "variant_id=? AND state='scheduled'", [vid]):
        db.update("schedules", "schedule_id", s["schedule_id"], {"state": "cancelled", "reason": f"unscheduled by {actor}"})
    db.update("variants", "variant_id", vid, {"state": "approved", "updated_at": now_iso()})
    db.audit(actor, "variant_unscheduled", "variants", vid, {})


BOOK_LEAD_MINUTES = 20  # a booked post never lands sooner than this, so a reviewer can still unschedule it


def next_open_slot(db: DB, settings: Settings, account_id: str, platform: str, now: datetime | None = None,
                   days: int = 7) -> tuple[datetime, str]:
    """The account's next posting window (learned, else the starting hypothesis) that is at least BOOK_LEAD_MINUTES
    away and not within an hour of a post already scheduled there. schedule() still enforces the daily cap."""
    from .calendar_planner import slot_hypotheses
    from .publishing import account_slots
    tz = ZoneInfo(settings.timezone)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    earliest = now + timedelta(minutes=BOOK_LEAD_MINUTES)
    slots, why = account_slots(db, account_id, platform, slot_hypotheses())
    hhmm = sorted({s for s in slots if s}) or ["12:00"]
    taken = [_local(s["slot_at"], tz) for s in db.all("schedules", "account_id=? AND state='scheduled'", [account_id])]
    for d in range(days):
        day = earliest.date() + timedelta(days=d)
        for x in hhmm:
            h, m = (int(p) for p in x.split(":")[:2])
            t = datetime.combine(day, time(h, m), tz)
            if t < earliest or any(abs((t - y).total_seconds()) < 3600 for y in taken):
                continue
            return t, why
    return earliest, "no open window this week: first free moment"


def book(db: DB, settings: Settings, vid: str, actor: str, now: datetime | None = None) -> dict:
    """Schedule an approved post at its account's next open slot — but only where it would really post. An account
    that can't publish live keeps the post approved (scheduling there would only rehearse it and use it up)."""
    from .accounts import publish_eligibility
    from .workflow import WorkflowError, kill_switch_on, schedule
    v = db.get("variants", "variant_id", vid) or {}
    if v.get("state") != "approved":
        return {"booked": False, "why": f"post is {v.get('state') or 'missing'}, not approved"}
    acc = db.get("accounts", "account_id", v["account_id"]) or {}
    live, why_not = publish_eligibility(acc, settings, kill_switch_on(db)) if acc else (False, ["unknown account"])
    if not live:
        return {"booked": False, "why": "stays approved: " + "; ".join(why_not)}
    t, why = next_open_slot(db, settings, v["account_id"], v.get("platform") or acc.get("platform", ""), now)
    try:
        job = schedule(db, vid, t, actor)
    except WorkflowError as e:
        return {"booked": False, "why": f"stays approved: {e}"}
    at = datetime.fromisoformat(job["next_attempt_at"]).astimezone(ZoneInfo(settings.timezone))
    db.audit(actor, "variant_booked", "variants", vid, {"slot_at": job["next_attempt_at"], "why_time": why})
    return {"booked": True, "slot": at, "why": why, "moved": job.get("moved") or ""}


def approve_and_book(db: DB, settings: Settings, vid: str, reviewer: str, note: str = "") -> dict:
    """Approve, then book the next open slot, so an approval is never left without a time."""
    from .workflow import approve
    r = approve(db, vid, reviewer, note)
    if r["state"] != "approved":
        return {**r, "booked": False, "why": f"needs a second approver ({len(r['approvers'])}/{r['needed']})"}
    return {**r, **book(db, settings, vid, reviewer)}


def book_summary(results: list[dict], tz: str) -> str:
    """One line for the flash message after approving several posts."""
    booked = [r for r in results if r.get("booked")]
    held = [r for r in results if not r.get("booked")]
    parts = []
    if booked:
        first = min(r["slot"] for r in booked)
        parts.append(f"{len(booked)} booked, first at {first.strftime('%a %-I:%M %p')}")
    if held:
        parts.append(f"{len(held)} not booked ({held[0]['why'][:140]})")
    return "; ".join(parts)


def approved_waiting(db: DB, settings: Settings, exclude: set[str] | frozenset = frozenset(),
                     accounts: set[str] | None = None) -> list[dict]:
    """Approved posts with no slot: they won't post until booked. accounts limits the list (None: every account)."""
    from .accounts import publish_eligibility
    from .workflow import kill_switch_on
    ks = kill_switch_on(db)
    accs = {a["account_id"]: a for a in db.all("accounts")}
    out = []
    for v in db.all("variants", "state='approved'", order="updated_at DESC"):
        if v["variant_id"] in exclude or (accounts is not None and v["account_id"] not in accounts):
            continue
        acc = accs.get(v["account_id"])
        live, why_not = publish_eligibility(acc, settings, ks) if acc else (False, ["unknown account"])
        out.append({"variant_id": v["variant_id"], "account_id": v["account_id"], "hook": v.get("hook") or "",
                    "post_type": v.get("post_type") or "", "updated_at": v.get("updated_at"), "live": live, "why_not": why_not})
    return out


def status_strip(db: DB, settings: Settings, now: datetime | None = None) -> dict:
    """One line of truth above the run sheet: is anything actually going out, and what is stuck."""
    now = now or datetime.now(timezone.utc)
    tz = ZoneInfo(settings.timezone)
    day_ago = (now - timedelta(hours=24)).isoformat()

    def _t(x):
        if not x:
            return None
        t = x if isinstance(x, datetime) else datetime.fromisoformat(str(x).replace("Z", "+00:00"))
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(tz)
    last = db.all("publish_jobs", "state='published' AND mode='live'", order="updated_at DESC", limit=1)
    last_any = db.all("publish_jobs", "state IN ('published','simulated')", order="updated_at DESC", limit=1)
    nxt = db.all("schedules", "state='scheduled' AND slot_at >= ?", [now.isoformat()], order="slot_at", limit=1)
    failed = db.all("publish_jobs", "state='failed' AND updated_at >= ?", [day_ago], order="updated_at DESC", limit=50)
    tasks = db.all("team_tasks", "status IN ('in_progress','waiting')", limit=500)
    count = lambda where, p=(): (db.one(f"SELECT COUNT(*) AS n FROM variants WHERE {where}", list(p)) or {}).get("n") or 0  # noqa: E731
    return {
        "last_live": {"at": _t(last[0]["updated_at"]), "account_id": last[0]["account_id"], "permalink": last[0].get("permalink"),
                      "variant_id": last[0]["variant_id"]} if last else None,
        "last_any": {"at": _t(last_any[0]["updated_at"]), "mode": last_any[0]["mode"]} if last_any else None,
        "next": {"at": _t(nxt[0]["slot_at"]), "account_id": nxt[0]["account_id"], "variant_id": nxt[0]["variant_id"]} if nxt else None,
        "scheduled": (db.one("SELECT COUNT(*) AS n FROM schedules WHERE state='scheduled' AND slot_at >= ?", [now.isoformat()]) or {}).get("n") or 0,
        "failed_24h": len(failed), "last_error": (failed[0].get("last_error") or "")[:160] if failed else "",
        "working": len(tasks), "recutting": count("state='recut'"),
        "backlog": count("state IN ('in_review','needs_fix')"), "approved_waiting": count(
            "state='approved' AND variant_id NOT IN (SELECT variant_id FROM schedules WHERE state='scheduled')"),
        "dropped_24h": count("state IN ('archived','rejected') AND updated_at >= ?", [day_ago]),
    }
