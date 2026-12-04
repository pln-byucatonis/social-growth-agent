"""Approving books the next open slot (only where the post would really go out), so nothing approved is left
without a time."""
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from pln_agent import runsheet
from pln_agent.workflow import approve

from tests.helpers import go_live, make


def _draft(db, account_id):
    """An approvable, single-approver draft for the account."""
    for v in db.all("variants", "account_id=? AND state='in_review'", [account_id]):
        try:
            r = approve(db, v["variant_id"], "probe", "probe")
        except Exception:
            continue
        if r["state"] == "approved":
            db.update("variants", "variant_id", v["variant_id"], {"state": "in_review"})
            db.execute("DELETE FROM approvals WHERE variant_id=?", [v["variant_id"]])
            return v
    raise unittest.SkipTest(f"no single-approver draft for {account_id}")


class BookingTests(unittest.TestCase):
    def setUp(self):
        self.db, s = make(packs=True)
        self.s = replace(s, dry_run=False, publishing_enabled=True)
        self.acc = "carjitsu.instagram.carjitsu_championship"
        self.tz = ZoneInfo(self.s.timezone)

    def test_next_slot_is_ahead_and_skips_taken_hours(self):
        now = datetime(2026, 12, 7, 11, 25, tzinfo=self.tz)  # 11:30 is too close: the 20-minute lead pushes past it
        t, why = runsheet.next_open_slot(self.db, self.s, self.acc, "instagram", now=now)
        self.assertGreaterEqual(t, now + timedelta(minutes=runsheet.BOOK_LEAD_MINUTES))
        self.assertTrue(why)
        self.db.insert("schedules", {"schedule_id": "s-x", "variant_id": "x", "account_id": self.acc,
                                     "slot_at": t.astimezone(timezone.utc).isoformat(), "state": "scheduled", "reason": "",
                                     "created_at": now.isoformat()})
        t2, _ = runsheet.next_open_slot(self.db, self.s, self.acc, "instagram", now=now)
        self.assertGreaterEqual(abs((t2 - t).total_seconds()), 3600)

    def test_approve_on_a_live_account_books_a_slot(self):
        go_live(self.db, self.acc)
        v = _draft(self.db, self.acc)
        r = runsheet.approve_and_book(self.db, self.s, v["variant_id"], "bill")
        self.assertTrue(r["booked"], r)
        self.assertEqual(self.db.get("variants", "variant_id", v["variant_id"])["state"], "scheduled")
        self.assertTrue(self.db.all("schedules", "variant_id=? AND state='scheduled'", [v["variant_id"]]))

    def test_account_that_cannot_post_keeps_the_post_approved(self):
        v = _draft(self.db, self.acc)  # not connected or authorized
        r = runsheet.approve_and_book(self.db, self.s, v["variant_id"], "bill")
        self.assertFalse(r["booked"])
        self.assertTrue(r["why"].startswith("stays approved"), r["why"])
        self.assertEqual(self.db.get("variants", "variant_id", v["variant_id"])["state"], "approved")

    def test_dry_run_never_books(self):
        go_live(self.db, self.acc)
        v = _draft(self.db, self.acc)
        r = runsheet.approve_and_book(self.db, replace(self.s, dry_run=True), v["variant_id"], "bill")
        self.assertFalse(r["booked"])
        self.assertIn("dry-run", r["why"])

    def test_routes_book_on_approve_and_on_book(self):
        from fastapi.testclient import TestClient
        from pln_agent.web import app as web
        web._db = self.db
        old = web.settings
        web.settings = self.s
        self.addCleanup(setattr, web, "settings", old)
        go_live(self.db, self.acc)
        c = TestClient(web.app)
        v = _draft(self.db, self.acc)
        r = c.post(f"/variant/{v['variant_id']}/approve", data={"reviewer": "bill"}, follow_redirects=False)
        self.assertIn("booked", r.headers["location"].replace("+", " "))
        self.assertEqual(self.db.get("variants", "variant_id", v["variant_id"])["state"], "scheduled")
        # a post approved before booking existed gets its time from the book action
        putt = "putt_tour.instagram.putttour"
        go_live(self.db, putt)
        w = _draft(self.db, putt)
        approve(self.db, w["variant_id"], "bill")
        r = c.post(f"/variant/{w['variant_id']}/book", data={"actor": "bill", "back_to": "/runsheet"}, follow_redirects=False)
        self.assertTrue(r.headers["location"].startswith("/runsheet"), r.headers["location"])
        self.assertEqual(self.db.get("variants", "variant_id", w["variant_id"])["state"], "scheduled")


if __name__ == "__main__":
    unittest.main()


class RunSheetCardTests(unittest.TestCase):
    def setUp(self):
        from pln_agent.web import app as web
        self.db, self.s = make(packs=True)
        self.web = web
        web._db = self.db
        web.BACKGROUND = False
        self.addCleanup(setattr, web, "BACKGROUND", True)
        from tests.helpers import TODAY
        self.day = TODAY + timedelta(days=1)

    def test_cards_show_caption_and_one_button_locks_only_that_post(self):
        from fastapi.testclient import TestClient
        c = TestClient(self.web.app)
        props = [x for x in runsheet.day_sheet(self.db, self.s, self.day, focus=False)["rows"]
                 if x["kind"] == "proposed" and not x["two_person"]]
        if len(props) < 2:
            self.skipTest("fixture places fewer than two single-approver posts")
        v = self.db.get("variants", "variant_id", props[0]["variant_id"])
        page = c.get(f"/runsheet?day={self.day.isoformat()}&all=1").text
        if v.get("caption"):
            self.assertIn(v["caption"][:40].replace("&", "&amp;").replace("'", "&#39;").replace('"', "&#34;"), page)
        self.assertIn('name="one"', page)
        a, b = props[0], props[1]
        c.post("/runsheet/lock", data={"pick": [f"{b['variant_id']}|{b['time'].isoformat()}"], "one": f"{a['variant_id']}|{a['time'].isoformat()}",
                                       "day": self.day.isoformat(), "actor": "bill"}, follow_redirects=False)
        self.assertEqual(self.db.get("variants", "variant_id", a["variant_id"])["state"], "scheduled")
        self.assertNotEqual(self.db.get("variants", "variant_id", b["variant_id"])["state"], "scheduled")

    def test_approved_without_a_slot_is_listed(self):
        from fastapi.testclient import TestClient
        v = _draft(self.db, "pln.instagram.proleaguenetwork")
        approve(self.db, v["variant_id"], "bill")
        waiting = runsheet.approved_waiting(self.db, self.s)
        self.assertIn(v["variant_id"], [w["variant_id"] for w in waiting])
        page = TestClient(self.web.app).get(f"/runsheet?day={self.day.isoformat()}&all=1").text
        self.assertIn("Approved, waiting for a time", page)


class StatusStripTests(unittest.TestCase):
    def test_strip_counts_and_renders(self):
        from fastapi.testclient import TestClient
        from pln_agent.web import app as web
        db, s = make(packs=True)
        web._db = db
        st = runsheet.status_strip(db, s)
        self.assertIsNone(st["last_live"])
        self.assertGreater(st["backlog"], 0)
        db.insert("publish_jobs", {"job_id": "j1", "variant_id": "v1", "account_id": "carjitsu.instagram.carjitsu_championship",
                                   "idempotency_key": "k1", "state": "failed", "mode": "live", "last_error": "token expired",
                                   "updated_at": datetime.now(timezone.utc).isoformat()})
        st = runsheet.status_strip(db, s)
        self.assertEqual((st["failed_24h"], st["last_error"]), (1, "token expired"))
        page = TestClient(web.app).get("/runsheet").text
        self.assertIn("Last live post", page)
        self.assertIn("token expired", page)
