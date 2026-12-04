"""Worker job registry: schedules, isolation, run records, overlap locks, kv migration, retention, health, /jobs."""
import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import mock

from pln_agent import health, jobs, worker
from pln_agent.jobs import Job, Schedule
from tests.helpers import make

NOW = datetime(2026, 12, 4, 12, 0, 30, tzinfo=timezone.utc)


def iso(d):
    return d.replace(microsecond=0).isoformat()


class Fake:
    """A registry of test jobs that record their calls."""

    def __init__(self):
        self.calls = []

    def job(self, name, every=1, fail=False, daily="", quiet=False, **kw):
        def fn(c):
            self.calls.append(name)
            if fail:
                raise RuntimeError(f"{name} broke")
            return {"sent": 0, "errors": {}} if quiet else {"did": name, "n": 1}
        return Job(name, f"test {name}", Schedule(every_min=every, daily_at=daily), fn, **kw)


class ScheduleTests(unittest.TestCase):
    def test_every_n_minutes_with_tick_jitter(self):
        s = Schedule(every_min=1)
        self.assertTrue(s.is_due(None, NOW))
        self.assertFalse(s.is_due(NOW - timedelta(seconds=20), NOW))
        self.assertTrue(s.is_due(NOW - timedelta(seconds=58), NOW), "a tick a little early still runs a 1-min job")
        six = Schedule(every_min=360)
        self.assertFalse(six.is_due(NOW - timedelta(hours=5), NOW))
        self.assertTrue(six.is_due(NOW - timedelta(hours=6), NOW))
        self.assertEqual(six.next_due(NOW - timedelta(hours=5), NOW), NOW + timedelta(hours=1))
        self.assertEqual((six.label(), Schedule(every_min=60).label(), Schedule(every_min=15).label(), s.label()),
                         ("every 6 hours", "hourly", "every 15 min", "every minute"))

    def test_daily_at(self):
        s = Schedule(daily_at="03:10")
        self.assertEqual(s.interval(), 1440)
        today = NOW.replace(hour=3, minute=10, second=0)
        self.assertTrue(s.is_due(today - timedelta(hours=1), NOW))  # last ran before today's slot
        self.assertFalse(s.is_due(today + timedelta(minutes=1), NOW))
        early = NOW.replace(hour=2)  # before today's slot: yesterday's counts
        self.assertFalse(s.is_due(today - timedelta(hours=20), early))
        self.assertEqual(s.next_due(today + timedelta(minutes=1), NOW), today + timedelta(days=1))
        self.assertEqual(s.label(), "daily at 03:10 UTC")

    def test_callable_interval(self):
        s = Schedule(every_min=lambda db: 7)
        self.assertEqual(s.interval(None), 7)
        self.assertFalse(s.is_due(NOW - timedelta(minutes=5), NOW))


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make(packs=False)
        self.f = Fake()

    def registry(self, *js):
        p = mock.patch.object(jobs, "JOBS", list(js))
        p.start()
        self.addCleanup(p.stop)

    def test_failure_is_isolated_and_recorded(self):
        self.registry(self.f.job("a"), self.f.job("b", fail=True), self.f.job("c"))
        out = jobs.run_due(self.db, self.s, NOW)
        self.assertEqual(self.f.calls, ["a", "b", "c"], "a failing job doesn't stop the ones after it")
        self.assertEqual(out["a"], {"did": "a", "n": 1})
        self.assertIn("b broke", out["b"]["failed"])
        runs = {r["job"]: r for r in self.db.all("job_runs")}
        self.assertEqual({k: r["status"] for k, r in runs.items()}, {"a": "ok", "b": "failed", "c": "ok"})
        self.assertIn("RuntimeError: b broke", runs["b"]["error"])
        self.assertEqual(runs["a"]["detail"], {"result": {"did": "a", "n": 1}})
        self.assertIsNotNone(runs["a"]["duration_ms"])
        st = jobs.states(self.db)
        self.assertEqual((st["b"]["consecutive_failures"], st["b"]["last_status"]), (1, "failed"))
        self.assertIsNone(st["a"]["lock_owner"], "lock released after the run")

    def test_not_due_jobs_wait_and_streaks_count(self):
        self.registry(self.f.job("fast"), self.f.job("slow", every=60, fail=True))
        jobs._ensure_states(self.db, NOW - timedelta(hours=1))  # first seen an hour ago: the hourly job is due now
        jobs.run_due(self.db, self.s, NOW)
        self.assertEqual(jobs.run_due(self.db, self.s, NOW + timedelta(seconds=10)), {})
        jobs.run_due(self.db, self.s, NOW + timedelta(minutes=1))
        self.assertEqual(self.f.calls, ["fast", "slow", "fast"])
        for h in (1, 2):
            jobs.run_due(self.db, self.s, NOW + timedelta(hours=h))
        self.assertEqual(jobs.states(self.db)["slow"]["consecutive_failures"], 3)
        self.assertEqual(len(jobs.history(self.db, "fast")), 4)

    def test_needs_ops_is_skipped_without_ops_db(self):
        self.registry(self.f.job("ops", needs_ops=True))
        out = jobs.run_due(self.db, replace(self.s, ops_database_url=""), NOW)
        self.assertIn("skipped", out["ops"])
        self.assertEqual(self.f.calls, [])
        self.assertEqual(self.db.all("job_runs")[0]["status"], "skipped")

    def test_lock_prevents_double_run(self):
        self.registry(self.f.job("a", timeout_min=10))
        jobs._ensure_states(self.db, NOW)
        # another instance holds the lock
        self.db.execute("UPDATE job_state SET lock_owner='other', lock_until=? WHERE job='a'", [iso(NOW + timedelta(minutes=5))])
        self.assertEqual(jobs.run_due(self.db, self.s, NOW), {"a": "locked"})
        real_now = datetime.now(timezone.utc)
        self.db.execute("UPDATE job_state SET lock_until=? WHERE job='a'", [iso(real_now + timedelta(minutes=5))])
        self.assertEqual(jobs.run_now(self.db, self.s, "a")["status"], "locked")  # "Run now" respects it too
        self.db.execute("UPDATE job_state SET lock_until=? WHERE job='a'", [iso(NOW + timedelta(minutes=5))])
        self.assertEqual(self.f.calls, [])
        # its lock expires (the instance died mid-run): the next tick takes over
        self.assertEqual(jobs.run_due(self.db, self.s, NOW + timedelta(minutes=6)), {"a": {"did": "a", "n": 1}})
        # only one of two racing ticks gets the lock
        at = NOW + timedelta(minutes=8)
        self.assertIn("a", jobs._lock(self.db, [jobs.get("a")], at, "tick-1"))
        self.assertEqual(jobs._lock(self.db, [jobs.get("a")], at, "tick-2"), {})

    def test_rechecks_due_after_taking_lock(self):
        """Another instance finished the job between our read and our lock: don't run it again."""
        self.registry(self.f.job("a", every=60))
        jobs._ensure_states(self.db, NOW - timedelta(hours=2))
        real = jobs._lock

        def racing(db, due, now, owner):
            db.execute("UPDATE job_state SET last_started_at=? WHERE job='a'", [iso(now)])  # the other one ran
            return real(db, due, now, owner)
        with mock.patch.object(jobs, "_lock", racing):
            self.assertEqual(jobs.run_due(self.db, self.s, NOW), {})
        self.assertEqual(self.f.calls, [])
        self.assertIsNone(jobs.states(self.db)["a"]["lock_owner"])

    def test_background_job_runs_inline_on_memory_db(self):
        self.registry(self.f.job("bg", background=True))
        self.assertEqual(jobs.run_due(self.db, self.s, NOW), {"bg": {"did": "bg", "n": 1}})

    def test_tick_runs_the_registry(self):
        self.registry(self.f.job("publisher"), self.f.job("b", fail=True))
        out = worker.tick(self.db, self.s)
        self.assertEqual(out["publisher"], {"did": "publisher", "n": 1})
        self.assertEqual(self.f.calls, ["publisher", "b"])

    def test_retention_prune(self):
        old, recent = NOW - timedelta(days=15), NOW - timedelta(days=13)
        for at in (old, old, recent):
            self.db.insert("job_runs", {"job": "a", "started_at": iso(at), "finished_at": iso(at), "status": "ok"})
        prune = mock.patch.object(jobs, "JOBS", [j for j in jobs.JOBS if j.name == "job_runs_prune"])
        with prune:
            jobs._ensure_states(self.db, NOW - timedelta(days=1))  # first seen yesterday: due at today's 03:10
            self.assertEqual(jobs.run_due(self.db, self.s, NOW), {"job_runs_prune": {"deleted": 2}})
            self.assertEqual(jobs.run_due(self.db, self.s, NOW + timedelta(hours=1)), {}, "once a day")
        self.assertEqual([r["started_at"] for r in self.db.all("job_runs") if r["job"] == "a"], [iso(recent)])
        self.assertEqual(jobs.prune(self.db, NOW), 0)


class QuietRunTests(unittest.TestCase):
    """Frequent jobs that did nothing write no job_runs row; a tick costs a fixed handful of statements."""

    def setUp(self):
        self.db, self.s = make(packs=False)
        self.f = Fake()

    def count(self, fn):
        from pln_agent.db import DB
        n = [0]
        oe, oq = DB.execute, DB._raw_query

        def ce(self_, *a, **k):
            n[0] += 1
            return oe(self_, *a, **k)

        def cq(self_, *a, **k):
            n[0] += 1
            return oq(self_, *a, **k)
        with mock.patch.object(DB, "execute", ce), mock.patch.object(DB, "_raw_query", cq):
            out = fn()
        return out, n[0]

    def test_quiet_runs_count_but_leave_no_row(self):
        with mock.patch.object(jobs, "JOBS", [self.f.job("idle", quiet=True), self.f.job("busy"), self.f.job("bad", fail=True),
                                              self.f.job("hourly", every=60, quiet=True), self.f.job("slow", quiet=True)]), \
                mock.patch.object(jobs, "QUIET_MAX_MS", 0):
            jobs._ensure_states(self.db, NOW - timedelta(hours=2))
            jobs.run_due(self.db, self.s, NOW)
        with mock.patch.object(jobs, "JOBS", [self.f.job("idle", quiet=True)]):
            jobs.run_due(self.db, self.s, NOW + timedelta(minutes=1))
            row = jobs.overview(self.db, NOW + timedelta(minutes=1))[0]
        # QUIET_MAX_MS=0 made every run "slow" in the first tick: all recorded; the second tick's idle run is quiet
        self.assertEqual(sorted(r["job"] for r in self.db.all("job_runs")), ["bad", "busy", "hourly", "idle", "slow"])
        self.assertEqual((row["runs_today"], row["last_status"]), (2, "ok"))
        self.assertIsNotNone(row["last_ok_at"])
        self.assertTrue(jobs._quiet({"job": jobs.Job("x", "", Schedule(every_min=1), None), "status": "ok", "ms": 10,
                                     "result": {"sent": 0, "errors": {}}}, self.db))
        for r, work in ((0, False), (3, True), ([], False), ([{}], True), ("not due", False), ({"off": True}, False),
                        ({"errors": {"x": "y"}}, True), ({"approved": [], "held": []}, False), (None, False)):
            self.assertEqual(jobs.did_work(r), work, r)

    def test_statements_per_tick(self):
        quiet = [self.f.job(f"j{i}", quiet=True) for i in range(8)]
        with mock.patch.object(jobs, "JOBS", quiet):
            jobs.run_due(self.db, self.s, NOW)  # first sight: state rows made
            out, n = self.count(lambda: jobs.run_due(self.db, self.s, NOW + timedelta(minutes=1)))
            self.assertEqual(len(out), 8)
            self.assertLessEqual(n, 4, "read state, lock all, read back, one upsert — whatever the job count")
            _, idle = self.count(lambda: jobs.run_due(self.db, self.s, NOW + timedelta(minutes=1, seconds=10)))
            self.assertEqual(idle, 1, "nothing due: one read")
        self.assertEqual(self.db.all("job_runs"), [], "quiet runs leave no rows")
        st = jobs.states(self.db)
        self.assertEqual({s["runs_today"] for s in st.values()}, {2})
        self.assertTrue(all(s["lock_owner"] is None for s in st.values()), "locks released in the same upsert")
        # with work and a failure: one more statement for the job_runs insert, no more
        with mock.patch.object(jobs, "JOBS", quiet + [self.f.job("w"), self.f.job("f", fail=True)]):
            jobs._ensure_states(self.db, NOW)
            _, n = self.count(lambda: jobs.run_due(self.db, self.s, NOW + timedelta(minutes=2)))
        self.assertLessEqual(n, 5)
        self.assertEqual(sorted(r["job"] for r in self.db.all("job_runs")), ["f", "w"])

    def test_real_idle_tick_bound(self):
        """The real registry on the test fixtures: an idle minute's tick (every-minute jobs only)."""
        db, s = make(packs=True)
        jobs.run_due(db, s, NOW)
        before = len(db.all("job_runs"))
        out, n = self.count(lambda: jobs.run_due(db, s, NOW + timedelta(minutes=1)))
        self.assertIn("publisher", out)
        self.assertLessEqual(n, 20, out)  # was 54 (41 of them bookkeeping) before quiet runs + batching
        self.assertLessEqual(len(db.all("job_runs")) - before, 2)


class RealRegistryTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make(packs=False)

    def test_order_and_cadence(self):
        names = [j.name for j in jobs.JOBS]
        self.assertEqual(names[:3], ["publisher", "status", "replies"], "the publisher goes first")
        ops = [j.name for j in jobs.JOBS if j.needs_ops]
        self.assertEqual(ops[0], "ops_accounts")
        self.assertTrue(all(jobs.get(n).schedule.interval() in (360, 1440) for n in ops))
        self.assertTrue(jobs.get("intelligence").background)
        self.assertEqual(jobs.get("job_runs_prune").schedule.daily_at, "03:10")
        self.assertEqual(len(names), len(set(names)))

    def test_migration_from_old_kv_keys(self):
        self.db.kv_set("community:frequent_at", iso(NOW - timedelta(minutes=5)), "t")
        self.db.kv_set("followers:last_day", NOW.date().isoformat(), "t")
        self.db.kv_set("oauth:keep_warm", iso(NOW - timedelta(hours=2)), "t")
        self.db.kv_set("pipeline_health", json.dumps({"at": iso(NOW - timedelta(minutes=10)), "checks": []}), "t")
        st = jobs._ensure_states(self.db, NOW)
        self.assertEqual(st["community"]["last_started_at"], iso(NOW - timedelta(minutes=5)))
        self.assertEqual(st["followers"]["last_started_at"], NOW.date().isoformat() + "T00:00:00+00:00")
        for name in ("community", "followers", "tokens", "health"):
            j = jobs.get(name)
            self.assertFalse(j.schedule.is_due(jobs._parse(st[name]["last_started_at"]), NOW, self.db), name)
        # jobs with no old key don't all fire right after a deploy: the 6-hourly ones are staggered
        six = [jobs._parse(st[j.name]["last_started_at"]) for j in jobs.JOBS if j.schedule.interval() == 360]
        self.assertEqual(len(set(six)), len(six))
        self.assertFalse(any(jobs.get(j.name).schedule.is_due(t, NOW) for j, t in
                             zip([j for j in jobs.JOBS if j.schedule.interval() == 360], six)))
        self.assertIsNone(st["publisher"]["last_started_at"], "every-minute jobs run on the first tick")
        # read once: changing the old key later changes nothing
        self.db.kv_set("community:frequent_at", "", "t")
        self.assertEqual(jobs._ensure_states(self.db, NOW)["community"]["last_started_at"], iso(NOW - timedelta(minutes=5)))


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make(packs=False)

    def check(self, now):
        return next(c for c in health.checks(self.db, self.s, now) if c["key"] == "job_failures")

    def test_streak_and_stale_jobs_are_flagged(self):
        now = datetime.now(timezone.utc)
        self.assertTrue(self.check(now)["ok"], "a database the worker never ran on has nothing to flag")
        jobs._ensure_states(self.db, now)
        self.db.execute("UPDATE job_state SET last_started_at=?", [iso(now)])
        self.assertTrue(self.check(now)["ok"])
        self.db.execute("UPDATE job_state SET consecutive_failures=3, last_error='boom' WHERE job='publisher'")
        self.db.execute("UPDATE job_state SET last_started_at=? WHERE job='planner'", [iso(now - timedelta(minutes=4))])
        c = self.check(now)
        self.assertEqual((c["ok"], c["value"], c["level"], c["link"]), (False, 2, "bad", "/jobs"))
        self.assertEqual(set(c["jobs"]), {"publisher", "planner"})
        self.assertIn("failed 3 times in a row", c["detail"])
        self.assertEqual(health.METRICS["job_failures"], "JobFailures")
        dims = {d["Dimensions"][0]["Value"]: d["Value"] for d in health._job_dimensions({"checks": [c]})}
        self.assertEqual((dims["publisher"], dims["planner"], dims["status"]), (1.0, 1.0, 0.0))
        self.assertTrue(all(d["MetricName"] == "JobFailures" for d in health._job_dimensions({"checks": [c]})))
        # 2 failures in a row is not yet a problem; a 6-hourly job 7 hours late isn't either (3x is 18 h)
        self.db.execute("UPDATE job_state SET consecutive_failures=2 WHERE job='publisher'")
        self.db.execute("UPDATE job_state SET last_started_at=? WHERE job IN ('planner')", [iso(now)])
        self.db.execute("UPDATE job_state SET last_started_at=? WHERE job='ops_clips'", [iso(now - timedelta(hours=7))])
        self.assertTrue(self.check(now)["ok"])


class PageTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from pln_agent.web import app as web
        self.db, self.s = make(packs=False)
        self.web = web
        web._db = self.db
        p = mock.patch.object(web, "BACKGROUND", False)
        p.start()
        self.addCleanup(p.stop)
        self.f = Fake()
        p2 = mock.patch.object(jobs, "JOBS", [self.f.job("alpha"), self.f.job("beta", fail=True, every=60)])
        p2.start()
        self.addCleanup(p2.stop)
        self.c = TestClient(web.app)

    def test_jobs_page_history_and_run_now(self):
        jobs._ensure_states(self.db, datetime.now(timezone.utc) - timedelta(hours=1))
        jobs.run_due(self.db, self.s)
        r = self.c.get("/jobs")
        self.assertEqual(r.status_code, 200)
        for s in ("Worker jobs", "alpha", "beta", "every minute", "hourly", "beta broke"):
            self.assertIn(s, r.text)
        self.assertEqual(self.c.get("/jobs/nope").status_code, 404)
        r = self.c.post("/jobs/alpha/run", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(len(jobs.history(self.db, "alpha")), 2)
        self.assertEqual(self.f.calls, ["alpha", "beta", "alpha"])
        page = self.c.get("/jobs/alpha").text
        self.assertIn("Run now", page)
        self.assertIn("Last 2 runs", page)
        self.assertIn("alpha: ok", page)  # the run-now outcome
        self.c.post("/jobs/beta/run")
        self.assertIn("RuntimeError: beta broke", self.c.get("/jobs/beta").text)

    def test_run_now_is_admin_only(self):
        key = "k" * 20
        with mock.patch.object(self.web, "settings", replace(self.web.settings, agent_api_key=key)):
            hdr = {"authorization": f"Bearer {key}", "x-pln-user-email": "someone@pln.example"}
            self.assertEqual(self.c.get("/jobs", headers=hdr).status_code, 200)
            self.assertEqual(self.c.post("/jobs/alpha/run", headers=hdr, follow_redirects=False).status_code, 403)
            self.assertEqual(self.f.calls, [])
            r = self.c.post("/jobs/alpha/run", headers={**hdr, "x-pln-user-admin": "1"}, follow_redirects=False)
            self.assertEqual(r.status_code, 303)
        self.assertEqual(self.f.calls, ["alpha"])
        self.assertEqual(jobs.history(self.db, "alpha")[0]["actor"], "someone@pln.example")


if __name__ == "__main__":
    unittest.main()
