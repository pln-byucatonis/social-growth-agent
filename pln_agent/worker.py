"""Background loop: every minute, run the due jobs of the registry in pln_agent/jobs.py (publisher first, the ops
portal refresh every 6 hours, ...).

Safe in dry-run (the publisher only simulates unless every live gate is open). Run standalone with
`python -m pln_agent worker`, or inside the web process with PLN_WORKER=on (one App Runner service).
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from .config import Settings
from .db import DB
from .editorial import generate_pack
from .rights import evaluate

log = logging.getLogger("pln_agent.worker")


PLAN_PER_TICK = 10
REPLAN_DAYS = 7  # a clip placed nowhere is looked at again after this long (accounts and bars change)  # bounded work per scheduler call; a backlog drains over successive ticks
_tick_lock = threading.Lock()


def plan_new_clear_assets(db: DB, settings: Settings, limit: int = PLAN_PER_TICK) -> int:
    """Generate posts for rights-clear assets that have none yet (never re-plans reviewed work).
    Highest-scoring clips first, at most `limit` per call."""
    planned = {r["asset_id"] for r in db.query("SELECT DISTINCT asset_id FROM variants")}
    # a clip the planner already looked at this week and placed nowhere (every account parked, below an account's
    # bar…) counts as planned too: otherwise the same few top clips come back every minute and the rest never get a turn
    since = (datetime.now(timezone.utc) - timedelta(days=REPLAN_DAYS)).replace(microsecond=0).isoformat()
    planned |= {r["asset_id"] for r in db.query("SELECT DISTINCT asset_id FROM editorial_packs WHERE created_at >= ?", [since])}
    from .clipper import is_master  # a long-form master is clipped (clipper.py), never drafted whole
    todo = [a for a in db.all("assets") if a["asset_id"] not in planned and not is_master(a) and evaluate(a).ok]
    todo.sort(key=lambda a: -max((m.get("intensity", 0) for m in (a.get("moments") or [])), default=0))
    for a in todo[:limit]:
        generate_pack(db, a["asset_id"], settings, actor="worker")
    return min(len(todo), limit)


def tick(db: DB, settings: Settings, do_ops: bool = False) -> dict:
    """One pass: run every due job in the registry (pln_agent/jobs.py), publisher first. Overlapping calls in this
    process are skipped, not queued; across instances each job's own lock keeps it from running twice.

    `do_ops` is accepted for the old `/internal/tick?ops=1` schedule but no longer needed: the 6-hourly ops jobs are
    due by their own schedule."""
    if not _tick_lock.acquire(blocking=False):
        return {"skipped": "previous tick still running", "planned": 0, "publisher": []}
    try:
        from . import jobs
        return jobs.run_due(db, settings)
    finally:
        _tick_lock.release()


def refresh_intelligence(db: DB, settings: Settings, ops: DB | None) -> dict:
    """Phase 1 loop: real performance in → creative evidence → cadence → knowledge review.
    Each step is isolated so one failure (e.g. a platform page timing out) doesn't stop the rest."""
    from . import audience, cadence, community, competitive, growth_lab, growth_officer, migration_tracking, insights, knowledge, publishing, scout, trend_scout
    def retire_verticals():  # one-off: move assets off the retired VerticalFn renditions (runs off the request path)
        if not ops or db.kv_get("migr:verticalfn_retired") == "done":
            return "done"
        from .ops_sources import repoint_retired_verticals
        r = repoint_retired_verticals(db, ops, settings.ops_assets_bucket, settings, "worker")
        db.kv_set("migr:verticalfn_retired", "done", "worker")
        return r

    steps = [("retired_verticals", retire_verticals),
             ("knowledge_seed", lambda: knowledge.seed(db, "worker")),
             ("social", lambda: audience.import_ops_social(db, ops, settings.timezone, "worker") if ops else None),
             ("instagram", lambda: insights.collect_instagram(db, actor="worker")),
             ("youtube", lambda: insights.collect_youtube(db, settings.timezone, actor="worker")),
             ("comments", lambda: {k: v for k, v in community.refresh(db, settings, actor="worker").items() if k in ("new", "errors")}),
             ("competitors", lambda: {"captured": len((r := competitive.snapshot(db, actor="worker"))["captured"]), "errors": r["errors"]}),
             ("pln_evidence", lambda: len(knowledge.derive_pln_evidence(db)["written"])),
             ("scout", lambda: scout.scan(db, ops, actor="worker") if ops else None),
             ("trends", lambda: trend_scout.refresh(db, actor="worker")),
             ("cadence", lambda: len(cadence.recommend_all(db))),
             ("slots", lambda: publishing.learn_all(db, settings.timezone)),
             ("experiments", lambda: growth_lab.refresh(db, "worker")),
             ("migration", lambda: len(migration_tracking.track(db, actor="worker")["alerts"])),
             ("growth_brief", lambda: growth_officer.generate_brief(db, "worker")["brief_id"] if growth_officer.due(db) else "current"),
             ("knowledge_review", lambda: {k: v for k, v in knowledge.review_sources(db).items() if k != "ok"})]
    out = {}
    for name, fn in steps:
        try:
            r = fn()
            out[name] = {k: v for k, v in r.items() if k in ("accounts", "posts", "account_rows", "post_rows")} \
                if name == "social" and isinstance(r, dict) else r
        except Exception as e:  # noqa: BLE001 — logged and reported, loop continues
            log.exception("intelligence step %s failed", name)
            out[name] = {"error": str(e)[:300]}
    return out


def run(db: DB, settings: Settings, interval_s: int = 60, ops_every_s: int = 6 * 3600, stop: threading.Event | None = None):
    """Standalone / PLN_WORKER loop. ops_every_s is ignored now (each job has its own schedule; pln_agent/jobs.py)."""
    while not (stop and stop.is_set()):
        try:
            tick(db, settings)
        except Exception:  # keep the loop alive; errors land in the service log
            log.exception("worker tick failed")
        (stop.wait(interval_s) if stop else time.sleep(interval_s))


def start_background(db: DB, settings: Settings) -> threading.Event:
    stop = threading.Event()
    threading.Thread(target=run, args=(db, settings), kwargs={"stop": stop}, daemon=True, name="pln-worker").start()
    return stop
