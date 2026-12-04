"""Autopilot: a switched-on lane with 20 human approvals in a row approves and books its own routine posts."""
import unittest
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from pln_agent import autopilot as ap
from pln_agent.rights import evaluate
from tests.helpers import make


class AutopilotTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make(packs=True)
        cands = [v for v in self.db.all("variants", "state='in_review'")
                 if not evaluate(self.db.get("assets", "asset_id", v["asset_id"])).review_flags]
        if not cands:
            self.skipTest("fixture has no unflagged draft")
        self.v = cands[0]
        self.lane = ap.lane_of(self.v)
        self.db.update("assets", "asset_id", self.v["asset_id"], {"sponsors": [], "people": [], "flags": {}})
        t = dict(self.v.get("treatment") or {})
        t["writers_room"] = {"status": "done", "pick": 0, "drafts": [{"hook": "h", "score": 8.6}]}
        self.db.update("variants", "variant_id", self.v["variant_id"], {"treatment": t, "validation": {"errors": [], "warnings": []}})
        self.v = self.db.get("variants", "variant_id", self.v["variant_id"])

    def history(self, n, last="approve"):
        base = datetime.now(timezone.utc) - timedelta(days=30)
        for i in range(n):
            vid = f"hist-{i}"
            self.db.insert("variants", {**{k: self.v[k] for k in ("asset_id", "account_id", "platform", "brand_id", "format")},
                                        "variant_id": vid, "state": "published", "hook": "old", "caption": "old",
                                        "created_at": base.isoformat(), "updated_at": base.isoformat()})
            d = last if i == n - 1 else "approve"
            self.db.insert("approvals", {"variant_id": vid, "decision": d, "reviewer": "bill", "note": "",
                                         "at": (base + timedelta(hours=i)).replace(microsecond=0).isoformat()})

    def test_off_by_default_and_needs_the_streak(self):
        self.history(ap.STREAK_BAR)
        self.assertEqual(ap.streak(self.db, self.lane), ap.STREAK_BAR)
        self.assertTrue(ap.run(self.db, self.s)["off"])           # global switch off
        ap.set_switch(self.db, True, "bill")
        self.assertEqual(ap.run(self.db, self.s)["approved"], [])  # lane not switched on
        ap.set_lane(self.db, self.lane, True, "bill")
        self.assertEqual(ap.exceptions(self.db, self.v), [])
        r = ap.run(self.db, self.s)
        self.assertIn(self.v["variant_id"], [a["variant_id"] for a in r["approved"]], r)
        self.assertIn(self.db.get("variants", "variant_id", self.v["variant_id"])["state"], ("approved", "scheduled"))
        self.assertEqual([x["variant_id"] for x in ap.recent(self.db)][:1], [self.v["variant_id"]])

        ap.pull_back(self.db, self.v["variant_id"], "bill", "wrong vibe")
        self.assertEqual(self.db.get("variants", "variant_id", self.v["variant_id"])["state"], "in_review")
        self.assertEqual(ap.streak(self.db, self.lane), 0)          # the pull-back resets the lane
        self.assertEqual(ap.run(self.db, self.s)["approved"], [])

    def test_a_reject_in_the_streak_holds_the_lane(self):
        self.history(ap.STREAK_BAR, last="reject")
        ap.set_switch(self.db, True, "bill")
        ap.set_lane(self.db, self.lane, True, "bill")
        self.assertEqual(ap.run(self.db, self.s)["approved"], [])

    def test_exceptions_go_to_a_person(self):
        self.db.update("assets", "asset_id", self.v["asset_id"], {"sponsors": [{"name": "Acme"}], "people": [{"name": "X", "likeness_release": True}],
                                                                   "people_verified": False, "flags": {"gambling": True}})
        t = dict(self.v["treatment"]); t["writers_room"]["drafts"][0]["score"] = 7.0
        self.db.update("variants", "variant_id", self.v["variant_id"], {"treatment": t})
        why = " | ".join(ap.exceptions(self.db, self.db.get("variants", "variant_id", self.v["variant_id"])))
        for w in ("sponsor", "names not confirmed", "PREDCT", "critic 7"):
            self.assertIn(w, why)

    def test_page_and_switches(self):
        from pln_agent.web import app as web
        web._db = self.db
        c = TestClient(web.app)
        self.assertEqual(c.get("/autopilot").status_code, 200)
        r = c.post("/autopilot/lane", data={"lane": self.lane, "on": "1", "actor": "bill"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertTrue(ap.lane_on(self.db, self.lane))
        self.assertIn("Switch off", c.get("/autopilot").text)
