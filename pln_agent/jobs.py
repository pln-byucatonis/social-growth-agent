"""The worker's job registry: everything the every-minute tick does, as named jobs with a schedule.

POST /internal/tick (EventBridge → Lambda, every minute) calls `run_due`, which walks the registry in order (the
publisher first) and runs each job that is due, each in its own try/except, so one failing step never stops the rest.
Every run is a row in `job_runs` (kept 14 days) and the job's due-ness lives in `job_state`, which replaces the old
per-module kv timestamps (read once, when a job's state row is first made, so a deploy doesn't fire everything at once).

Overlap: before running, a job takes a lock in its `job_state` row (lock_owner + lock_until, expiring after the job's
timeout hint), so two App Runner instances, or a slow tick overlapping the next one, can't run the same job twice.

Slow jobs (`background=True`: intelligence refresh, video poll, team tasks) run on their own thread and connection, as
before, so the tick returns quickly; the lock is held until the thread finishes. The /jobs page shows it all, and the
health check `job_failures` (pln_agent/health.py) flags a job failing 3 times in a row or not run for 3× its interval.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .db import DB

log = logging.getLogger("pln_agent.jobs")

RETENTION_DAYS = 14
FAIL_STREAK = 3       # consecutive failures before the health check flags a job
STALE_FACTOR = 3      # a job not run for this many intervals is flagged
GRACE_S = 30          # ticks arrive ~60 s apart with jitter: a 1-minute job is due after 30 s, not 60
ERROR_CHARS = 1000
DETAIL_CHARS = 4000
BACKGROUND = True     # tests set False; an in-memory database also runs background jobs inline


class Skip(Exception):
    """Raised by a job to record a 'skipped' run (e.g. no ops database configured)."""


@dataclass
class Schedule:
    every_min: int | Callable[[DB], int] = 0   # every N minutes (a callable reads it from settings at run time)
    daily_at: str = ""                         # or once a day at HH:MM UTC

    def interval(self, db: DB | None = None) -> int:
        if self.daily_at:
            return 1440
        v = self.every_min(db) if callable(self.every_min) else self.every_min
        return max(1, int(v or 1))

    def label(self, db: DB | None = None) -> str:
        if self.daily_at:
            return f"daily at {self.daily_at} UTC"
        n = self.interval(db)
        if n == 1:
            return "every minute"
        if n % 60 == 0:
            return f"every {n // 60} hour{'s' if n != 60 else ''}" if n != 60 else "hourly"
        return f"every {n} min"

    def _slot(self, now: datetime) -> datetime:
        """The most recent daily slot at or before now."""
        hh, mm = (int(x) for x in self.daily_at.split(":"))
        s = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return s if s <= now else s - timedelta(days=1)

    def is_due(self, last: datetime | None, now: datetime, db: DB | None = None) -> bool:
        if last is None:
            return True
        if self.daily_at:
            return last < self._slot(now)
        return (now - last).total_seconds() >= self.interval(db) * 60 - GRACE_S

    def next_due(self, last: datetime | None, now: datetime, db: DB | None = None) -> datetime:
        if last is None:
            return now
        if self.daily_at:
            s = self._slot(now)
            return s if last < s else s + timedelta(days=1)
        return last + timedelta(minutes=self.interval(db))


@dataclass
class Ctx:
    db: DB
    settings: Any
    now: datetime
    actor: str = "worker"
    _ops: DB | None = None

    @property
    def ops(self) -> DB:
        if self._ops is None:
            self._ops = DB(self.settings.ops_database_url, init=False)
        return self._ops


@dataclass
class Job:
    name: str
    description: str
    schedule: Schedule
    fn: Callable[[Ctx], Any]
    timeout_min: int = 15        # lock expiry: after this long another tick may assume the run died
    needs_ops: bool = False      # skipped (recorded) when no ops portal database is configured
    background: bool = False     # own thread + connection (minutes of work); the tick doesn't wait
    legacy: Callable[[DB], datetime | None] | None = None  # the old kv timestamp, read once on first sight


JOBS: list[Job] = []


def register(name: str, description: str, schedule: Schedule, timeout_min: int = 15, needs_ops: bool = False,
             background: bool = False, legacy=None):
    def deco(fn):
        JOBS[:] = [j for j in JOBS if j.name != name]
        JOBS.append(Job(name, description, schedule, fn, timeout_min, needs_ops, background, legacy))
        return fn
    return deco


def get(name: str) -> Job | None:
    return next((j for j in JOBS if j.name == name), None)


# ---- time helpers --------------------------------------------------------------------------------

def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _kv_iso(key: str):
    return lambda db: _parse(db.kv_get(key))


def _kv_json_at(key: str):
    def read(db):
        try:
            return _parse((json.loads(db.kv_get(key) or "{}") or {}).get("at"))
        except (ValueError, AttributeError):
            return None
    return read


def _kv_day(key: str):
    return lambda db: _parse((db.kv_get(key) or "") + "T00:00:00+00:00" if db.kv_get(key) else None)


# ---- state + lock --------------------------------------------------------------------------------

def states(db: DB) -> dict[str, dict]:
    return {r["job"]: r for r in db.query("SELECT * FROM job_state")}


def _ensure_states(db: DB, now: datetime) -> dict[str, dict]:
    """Every registered job has a state row. A new row starts from the job's old kv timestamp when there is one;
    otherwise jobs slower than every 15 min are staggered a couple of minutes apart instead of all firing now."""
    have = states(db)
    stagger = 0
    for j in JOBS:
        if j.name in have:
            continue
        last = None
        try:
            last = j.legacy(db) if j.legacy else None
        except Exception:  # noqa: BLE001 — a bad old value just means "never ran"
            last = None
        if last is None and j.schedule.daily_at:
            last = now  # next slot, not right after a deploy
        elif last is None and j.schedule.interval(db) > 15:
            stagger += 1
            last = now - timedelta(minutes=j.schedule.interval(db)) + timedelta(minutes=2 * stagger)
        row = {"job": j.name, "last_started_at": _iso(last) if last else None, "consecutive_failures": 0,
               "created_at": _iso(now)}
        try:
            db.insert("job_state", row)
        except Exception:  # noqa: BLE001 — another instance made it first
            pass
    return states(db)


def _acquire(db: DB, job: Job, now: datetime) -> tuple[str, dict] | None:
    """Take the job's lock; None when another tick/instance holds an unexpired one."""
    owner = uuid.uuid4().hex
    until = _iso(now + timedelta(minutes=job.timeout_min))
    db.execute("UPDATE job_state SET lock_owner=?, lock_until=? WHERE job=? AND "
               "(lock_until IS NULL OR lock_until='' OR lock_until < ?)", [owner, until, job.name, _iso(now)])
    row = db.one("SELECT * FROM job_state WHERE job=?", [job.name])
    if not row or row.get("lock_owner") != owner:
        return None
    return owner, row


def _release(db: DB, job: Job, owner: str) -> None:
    db.execute("UPDATE job_state SET lock_owner=NULL, lock_until=NULL WHERE job=? AND lock_owner=?", [job.name, owner])


def _detail(result: Any) -> dict:
    try:
        s = json.dumps(result, default=str)
    except (TypeError, ValueError):
        s = json.dumps(str(result))
    return {"result": json.loads(s)} if len(s) <= DETAIL_CHARS else {"truncated": s[:DETAIL_CHARS]}


def _execute(job: Job, ctx: Ctx, owner: str) -> dict:
    """Run the job (lock held), record the run, update state, release the lock. Never raises.
    Due-ness counts from the tick's clock (ctx.now), so a job late in a slow tick keeps its cadence."""
    db = ctx.db
    started = datetime.now(timezone.utc)
    t0 = time.monotonic()
    status, error, result = "ok", "", None
    try:
        if job.needs_ops and not getattr(ctx.settings, "ops_database_url", ""):
            raise Skip("no ops portal database configured")
        result = job.fn(ctx)
    except Skip as e:
        status, result = "skipped", str(e)
    except Exception as e:  # noqa: BLE001 — isolated: logged, recorded, the next job still runs
        log.exception("job %s failed", job.name)
        status, error = "failed", f"{type(e).__name__}: {e}"[:ERROR_CHARS]
    ms = int((time.monotonic() - t0) * 1000)
    finished = datetime.now(timezone.utc)
    try:
        db.insert("job_runs", {"job": job.name, "started_at": _iso(started), "finished_at": _iso(finished),
                               "duration_ms": ms, "status": status, "error": error or None,
                               "detail": _detail(result) if status != "failed" else {}, "actor": ctx.actor})
        prev = db.one("SELECT consecutive_failures FROM job_state WHERE job=?", [job.name]) or {}
        streak = int(prev.get("consecutive_failures") or 0) + 1 if status == "failed" else 0
        db.execute("UPDATE job_state SET last_started_at=?, last_finished_at=?, last_status=?, last_error=?, "
                   "last_duration_ms=?, consecutive_failures=?, lock_owner=NULL, lock_until=NULL WHERE job=? AND lock_owner=?",
                   [_iso(min(ctx.now, started)), _iso(finished), status, error or None, ms, streak, job.name, owner])
    except Exception:  # noqa: BLE001 — bookkeeping failing must not break the tick; the lock expires on its own
        log.exception("job %s: recording the run failed", job.name)
    return {"status": status, "result": result, "error": error, "duration_ms": ms}


def _own_connection(ctx: Ctx) -> bool:
    url = getattr(ctx.settings, "database_url", "") or ""
    return BACKGROUND and ":memory:" not in url


def _start_background(job: Job, ctx: Ctx, owner: str) -> None:
    def work():
        own = DB(ctx.settings.database_url, init=False)
        _execute(job, Ctx(own, ctx.settings, ctx.now, ctx.actor), owner)
    threading.Thread(target=work, daemon=True, name=f"pln-job-{job.name}").start()


def run_due(db: DB, settings, now: datetime | None = None, only: list[str] | None = None) -> dict:
    """Run every due job, in registry order. Returns {job: result | 'started' | 'locked' | {'failed': error}};
    jobs that weren't due are left out."""
    now = now or datetime.now(timezone.utc)
    st = _ensure_states(db, now)
    ctx = Ctx(db, settings, now)
    out: dict[str, Any] = {}
    for job in JOBS:
        if only is not None and job.name not in only:
            continue
        s = st.get(job.name) or {}
        try:
            if not job.schedule.is_due(_parse(s.get("last_started_at")), now, db):
                continue
            got = _acquire(db, job, now)
            if not got:
                out[job.name] = "locked"
                continue
            owner, fresh = got
            # another instance may have finished it between our read and the lock: check again on the fresh row
            if not job.schedule.is_due(_parse(fresh.get("last_started_at")), now, db):
                _release(db, job, owner)
                continue
        except Exception as e:  # noqa: BLE001 — e.g. a database blip: this job waits for the next tick
            log.exception("job %s: due check failed", job.name)
            out[job.name] = {"failed": str(e)[:200]}
            continue
        if job.background and _own_connection(ctx):
            _start_background(job, ctx, owner)
            out[job.name] = "started"
            continue
        r = _execute(job, ctx, owner)
        out[job.name] = r["result"] if r["status"] == "ok" else ({"failed": r["error"]} if r["status"] == "failed"
                                                                  else {"skipped": r["result"]})
    return out


def run_now(db: DB, settings, name: str, actor: str = "dashboard") -> dict:
    """Run one job now whatever its schedule (the /jobs "Run now" button), on the caller's thread and connection.
    Still takes the lock, so it can't overlap the tick's run of the same job."""
    job = get(name)
    if not job:
        raise KeyError(name)
    now = datetime.now(timezone.utc)
    _ensure_states(db, now)
    got = _acquire(db, job, now)
    if not got:
        return {"status": "locked", "error": "already running (another tick or instance holds its lock)"}
    return _execute(job, Ctx(db, settings, now, actor), got[0])


# ---- reading: /jobs page + health ----------------------------------------------------------------

def overview(db: DB, now: datetime | None = None) -> list[dict]:
    """One row per registered job: schedule, last run, status, last error, failures in 24 h, next due."""
    now = now or datetime.now(timezone.utc)
    st = states(db)
    day = _iso(now - timedelta(hours=24))
    fails = {r["job"]: r["n"] for r in db.query(
        "SELECT job, COUNT(*) AS n FROM job_runs WHERE status='failed' AND started_at >= ? GROUP BY job", [day])}
    rows = []
    for j in JOBS:
        s = st.get(j.name) or {}
        last = _parse(s.get("last_started_at"))
        lock = _parse(s.get("lock_until"))
        rows.append({"name": j.name, "description": j.description, "schedule": j.schedule.label(db),
                     "needs_ops": j.needs_ops, "background": j.background, "timeout_min": j.timeout_min,
                     "last_started_at": s.get("last_started_at"), "last_finished_at": s.get("last_finished_at"),
                     "last_status": s.get("last_status"), "last_error": s.get("last_error"),
                     "last_duration_ms": s.get("last_duration_ms"),
                     "consecutive_failures": int(s.get("consecutive_failures") or 0),
                     "running": bool(lock and lock > now), "failures_24h": fails.get(j.name, 0),
                     "next_due": _iso(j.schedule.next_due(last, now, db))})
    return rows


def history(db: DB, name: str, limit: int = 50) -> list[dict]:
    return db.all("job_runs", "job=?", [name], order="id DESC", limit=limit)


def problems(db: DB, now: datetime | None = None) -> list[dict]:
    """Jobs failing FAIL_STREAK times in a row, or not run for STALE_FACTOR× their interval (only jobs the worker
    has seen: a database the worker never ran on has no state rows and nothing to flag)."""
    now = now or datetime.now(timezone.utc)
    st = states(db)
    out = []
    for j in JOBS:
        s = st.get(j.name)
        if not s:
            continue
        streak = int(s.get("consecutive_failures") or 0)
        if streak >= FAIL_STREAK:
            out.append({"job": j.name, "reason": f"failed {streak} times in a row: {(s.get('last_error') or '')[:80]}"})
            continue
        last = _parse(s.get("last_started_at")) or _parse(s.get("created_at"))
        limit = timedelta(minutes=j.schedule.interval(db) * STALE_FACTOR)
        if last and now - last > limit:
            out.append({"job": j.name, "reason": f"not run since {_iso(last)[:16].replace('T', ' ')} UTC "
                                                 f"({j.schedule.label(db)})"})
    return out


def prune(db: DB, now: datetime | None = None, days: int = RETENTION_DAYS) -> int:
    now = now or datetime.now(timezone.utc)
    cut = _iso(now - timedelta(days=days))
    n = (db.one("SELECT COUNT(*) AS n FROM job_runs WHERE started_at < ?", [cut]) or {}).get("n", 0)
    if n:
        db.execute("DELETE FROM job_runs WHERE started_at < ?", [cut])
    return n


# ---- the registry (order matters: the publisher first, as the tick always did) ---------------------
# Cadences carried over from the tick: every minute unless a module throttled itself, the 6-hourly ops block
# (formerly EventBridge `/internal/tick?ops=1`) as 6-hourly jobs gated on the ops database.

EVERY_MIN, SIX_HOURS = Schedule(every_min=1), Schedule(every_min=360)


@register("publisher", "Publish due scheduled posts (simulated unless every live gate is open)", EVERY_MIN, timeout_min=15)
def _publisher(c: Ctx):
    from .workflow import run_publisher
    return run_publisher(c.db, c.settings)


@register("status", "Poll platforms for the status of posts in flight", EVERY_MIN, timeout_min=10)
def _status(c: Ctx):
    from .workflow import poll_statuses
    return poll_statuses(c.db, c.settings)


@register("replies", "Send approved community replies and hides", EVERY_MIN, timeout_min=10)
def _replies(c: Ctx):
    from .community import send_approved
    return len(send_approved(c.db, c.settings, actor="worker"))


def _community_every(db: DB) -> int:
    from .community import every_min
    return every_min(db)


@register("community", "Frequent comments pass: new comments + mentions on the last 14 days of posts (runs inline; "
          "model drafts take seconds each)", Schedule(every_min=_community_every), timeout_min=20,
          legacy=_kv_iso("community:frequent_at"))
def _community(c: Ctx):
    from .community import run_frequent
    return run_frequent(c.db, c.now, actor="worker")


@register("autopilot", "Switched-on lanes that cleared the bar approve and book their routine posts", EVERY_MIN)
def _autopilot(c: Ctx):
    from . import autopilot
    return autopilot.run(c.db, c.settings)


@register("experiments_assign", "Growth Lab: put new drafts into running tests' arms", Schedule(every_min=10),
          legacy=_kv_iso("experiments:assign:last"))
def _experiments_assign(c: Ctx):
    from . import growth_lab
    return growth_lab.assign_running(c.db, "worker")


@register("ops_accounts", "Import accounts from the ops portal", SIX_HOURS, needs_ops=True)
def _ops_accounts(c: Ctx):
    from .ops_sources import import_ops_accounts
    return import_ops_accounts(c.db, c.ops, "worker")


@register("ops_clips", "Import scored clips (60+) from the ops portal", SIX_HOURS, needs_ops=True, timeout_min=30)
def _ops_clips(c: Ctx):
    from .ops_sources import import_ops_clips
    return import_ops_clips(c.db, c.ops, c.settings.ops_assets_bucket, limit=200, min_score=60, actor="worker")


@register("new_clips", "Import newly cut clips from the ops portal", SIX_HOURS, needs_ops=True, timeout_min=30)
def _new_clips(c: Ctx):
    from .ops_sources import import_new_clips
    return import_new_clips(c.db, c.ops, c.settings.ops_assets_bucket, actor="worker")


@register("intelligence", "Intelligence refresh: performance in → evidence → cadence → knowledge review (background)",
          SIX_HOURS, needs_ops=True, background=True, timeout_min=120)
def _intelligence(c: Ctx):
    from .worker import refresh_intelligence
    return refresh_intelligence(c.db, c.settings, c.ops)


@register("ops_link", "Mark our posts in the ops social store so they join the daily numbers", SIX_HOURS, needs_ops=True)
def _ops_link(c: Ctx):
    from .ops_link import link
    return link(c.db, c.ops)


@register("ai_inbox", "AI video sent from ops AI Tools", SIX_HOURS, needs_ops=True)
def _ai_inbox(c: Ctx):
    from . import ai_inbox
    return ai_inbox.import_inbox(c.db, actor="worker")


@register("media_inbox", "Footage sent from any ops module's \"Send to Growth Desk\"", SIX_HOURS, needs_ops=True)
def _media_inbox(c: Ctx):
    from . import media_inbox
    return media_inbox.import_inbox(c.db, actor="worker")


@register("calendar_feed", "The forward event calendar ops modules publish", SIX_HOURS, needs_ops=True,
          legacy=_kv_json_at("calendar:feed"))
def _calendar_feed(c: Ctx):
    from . import calendar_feed
    return calendar_feed.refresh(c.db)


@register("event_packs", "Preview, day-of, highlights and recap briefs for each event", SIX_HOURS, needs_ops=True)
def _event_packs(c: Ctx):
    from . import event_packs
    return event_packs.run(c.db, c.settings)


@register("tokens", "Refresh every connected account's token so quiet accounts don't lapse", Schedule(every_min=1440),
          needs_ops=True, legacy=_kv_iso("oauth:keep_warm"))
def _tokens(c: Ctx):
    from .oauth import keep_warm
    return keep_warm(c.db, force=True)


@register("talent_handles", "Athletes' handles from the ops portal, for tagging", SIX_HOURS, needs_ops=True)
def _talent_handles(c: Ctx):
    from . import talent_handles
    return talent_handles.refresh(c.db)


@register("learning", "Which angles win on each account (each account weekly)", SIX_HOURS, needs_ops=True)
def _learning(c: Ctx):
    from . import learning
    return learning.refresh(c.db)


@register("episode_inbox", "Highlights from the episode pipeline; re-draft upgraded clips", SIX_HOURS, needs_ops=True,
          timeout_min=30)
def _episode_inbox(c: Ctx):
    from . import episode_inbox
    from .editorial import generate_pack
    r = episode_inbox.import_inbox(c.db, actor="worker")
    for aid in r.get("upgraded") or []:  # re-draft from the captioned vertical; approved/scheduled/published stay locked
        generate_pack(c.db, aid, c.settings, actor="worker")
    return r


@register("followers", "Daily follower snapshot for the priority accounts (history can't be fetched later)",
          Schedule(daily_at="00:00"), legacy=_kv_day("followers:last_day"))
def _followers(c: Ctx):
    from .insights import snapshot_followers_counts
    return snapshot_followers_counts(c.db, "worker")


@register("trend_brief", "Collect YouTube feeds + market prices daily; build the brief Monday from 12:00 UTC",
          Schedule(every_min=15))
def _trend_brief(c: Ctx):
    from . import team, trend_brief
    return trend_brief.run_due(c.db, llm=team._llm)


@register("planner", "Draft posts for rights-clear clips with none yet (10 per run)", EVERY_MIN)
def _planner(c: Ctx):
    from .worker import plan_new_clear_assets
    return plan_new_clear_assets(c.db, c.settings)


@register("health", "Pipeline health checks; problems on every page and to CloudWatch", Schedule(every_min=60),
          legacy=_kv_json_at("pipeline_health"))
def _health(c: Ctx):
    from . import health
    r = health.run(c.db, c.settings, actor="worker")
    return {"problems": [p["key"] for p in health.problems(r)], "cloudwatch": r.get("cloudwatch")}


@register("video", "Pick up finished ops verticals and render their cuts (background)", EVERY_MIN, background=True,
          timeout_min=30)
def _video(c: Ctx):
    import os

    from .ops_vertical import poll
    # with a task runner, renders happen there (App Runner throttles CPU between requests)
    r = poll(c.db, c.settings.ops_assets_bucket, c.settings, render=not os.environ.get("PLN_TASK_RUNNER_PROJECT"))
    return {"ready": r.get("ready")}


@register("team_tasks", "Advance Agent Team tasks; start the CodeBuild runner for heavy steps (background)", EVERY_MIN,
          background=True, timeout_min=30)
def _team_tasks(c: Ctx):
    from . import team_tasks
    return team_tasks.run_pass(c.db, c.settings)


@register("job_runs_prune", f"Delete job run history older than {RETENTION_DAYS} days", Schedule(daily_at="03:10"))
def _prune(c: Ctx):
    return {"deleted": prune(c.db, c.now)}
