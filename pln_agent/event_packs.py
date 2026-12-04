"""Event packs: every event on the forward calendar gets its posts without anyone asking.

For each upcoming event in the calendar feed (pln_agent/calendar_feed.py; the ops portal's Events page publishes it),
four briefs are made at the right time, each planned into drafts by the brief machinery (pln_agent/brief.py):

  preview     made 4 days out, due 3 days out: build anticipation, say when and where to watch
  day_of      made the day before, due on the day: it's today
  highlights  made from the day of the event, once footage from that date is in Assets; due the day after
  recap       made the day after, due two days after

Each (event, stage) is made once (settings_kv `eventpack:<event>:<stage>`). Highlights wait for footage dated the
event day, for up to HIGHLIGHT_WAIT_DAYS, then give up with a note. Drafts go through review (or autopilot) as usual.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

from .db import DB, now_iso

KEY = "eventpack:"
HIGHLIGHT_WAIT_DAYS = 3
STAGES = {  # stage: (make on offset, due offset, drafts, goal)
    "preview": (-4, -3, 2, "Preview of {name} on {when}: build anticipation and say when and where to watch."),
    "day_of": (-1, 0, 2, "{name} is today ({when}): get people to tune in."),
    "highlights": (0, 1, 3, "Highlights from {name} ({when}): the best moments from the event itself."),
    "recap": (1, 2, 2, "Recap of {name} ({when}): what happened and what's next."),
}


def _key(e: dict) -> str:
    return e.get("event_id") or f"{e['date']}|{e['brand_id']}|{e['event_name'].lower()}"


def _done(db: DB, ek: str, stage: str) -> dict | None:
    raw = db.kv_get(f"{KEY}{ek}:{stage}")
    return json.loads(raw) if raw else None


def _mark(db: DB, ek: str, stage: str, info: dict) -> None:
    db.kv_set(f"{KEY}{ek}:{stage}", json.dumps({**info, "at": now_iso()}), "event-packs")


def footage_from(db: DB, brand_id: str, day: str) -> list[str]:
    from .rights import evaluate
    return [a["asset_id"] for a in db.all("assets", "brand_id=? AND media_present", [brand_id])
            if str(a.get("event_date") or "")[:10] == day and evaluate(a).ok]


def run(db: DB, settings, today: date | None = None, make_pack=None, actor: str = "event-packs") -> dict:
    from . import brief
    from .calendar_feed import feed
    today = today or date.today()
    made, waiting = [], []
    for e in feed(db):
        d = date.fromisoformat(e["date"])
        ek = _key(e)
        when = d.strftime("%a %b %-d")
        for stage, (make_off, due_off, count, goal) in STAGES.items():
            if today < d + timedelta(days=make_off) or _done(db, ek, stage):
                continue
            due = d + timedelta(days=due_off)
            if today > due + timedelta(days=HIGHLIGHT_WAIT_DAYS if stage == "highlights" else 0):
                _mark(db, ek, stage, {"skipped": "too late"})
                continue
            assets = []
            if stage == "highlights":
                assets = footage_from(db, e["brand_id"], e["date"])
                if not assets:
                    waiting.append(f"{e['event_name']}: no footage dated {e['date']} yet")
                    continue
            text = goal.format(name=e["event_name"], when=when)
            if e.get("notes"):
                text += f" Notes: {e['notes']}"
            b = brief.create(db, e["brand_id"], text, actor, due=due.isoformat(), count=count, asset_ids=assets)
            res = brief.plan(db, settings, b["brief_id"], actor, make_pack=make_pack)
            _mark(db, ek, stage, {"brief_id": b["brief_id"], "drafts": res["drafts"]})
            made.append({"event": e["event_name"], "stage": stage, "brief_id": b["brief_id"], "drafts": res["drafts"]})
    return {"made": made, "waiting": waiting}
