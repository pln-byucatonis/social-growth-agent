"""Platform readiness gate: TikTok/YouTube/X/LinkedIn posts are rehearsals until a person marks the platform ready."""
import os
import unittest
from dataclasses import replace

from fastapi.testclient import TestClient

from pln_agent import accounts as acc_mod
from pln_agent import platforms, tiktok_post
from pln_agent.adapters import get_adapter
from pln_agent.workflow import approve, run_publisher, schedule
from tests.helpers import CJ, SLOT, go_live, make

LIVE = dict(dry_run=False, publishing_enabled=True)
TT = "carjitsu.tiktok.carjitsuchampionship"
IG = "pln.instagram.proleaguenetwork"


class GateTests(unittest.TestCase):
    def setUp(self):
        self.db, s = make()
        self.live = replace(s, **LIVE)

    def _live_account(self, acc):
        go_live(self.db, acc)
        platform = self.db.get("accounts", "account_id", acc)["platform"]
        if platforms.is_gated(platform):
            platforms.set_ready(self.db, platform, False, "test")  # go_live marks it ready; undo for the gate
        return self.db.get("accounts", "account_id", acc)

    def test_defaults_not_ready_and_ungated_platforms(self):
        for p in ("tiktok", "youtube", "x", "linkedin"):
            self.assertFalse(platforms.is_ready(self.db, p))
        self.assertTrue(platforms.is_ready(self.db, "instagram"))
        self.assertIsNone(platforms.gate_reason(self.db, "facebook"))
        self.assertEqual(platforms.gate_reason(self.db, "tiktok"), "TikTok audit not passed yet")
        with self.assertRaises(ValueError):
            platforms.set_ready(self.db, "instagram", True, "t")

    def test_eligibility_holds_unready_platform_only(self):
        acc = self._live_account(TT)
        ok, why = acc_mod.publish_eligibility(acc, self.live, False, db=self.db)
        self.assertFalse(ok)
        self.assertEqual(why, ["TikTok audit not passed yet"])
        self.assertTrue(acc_mod.publish_eligibility(acc, self.live, False)[0])  # without db: unchanged behaviour
        platforms.set_ready(self.db, "tiktok", True, "ops")
        self.assertEqual(acc_mod.publish_eligibility(acc, self.live, False, db=self.db), (True, []))
        ig = self._live_account(IG)
        self.assertEqual(acc_mod.publish_eligibility(ig, self.live, False, db=self.db), (True, []))

    def test_publisher_rehearses_and_sends_nothing(self):
        acc = "carjitsu.x.carjitsuusa"
        self._live_account(acc)
        vid = f"{CJ}:{acc}"
        approve(self.db, vid, "editor")
        schedule(self.db, vid, SLOT, "t")
        calls = []
        r = run_publisher(self.db, self.live, now=SLOT, transport=lambda req: calls.append(req))
        self.assertEqual(r[0]["state"], "simulated")
        self.assertEqual(r[0]["why_not_live"], ["X paid API tier not set up yet"])
        self.assertEqual(calls, [])
        j = self.db.all("publish_jobs")[0]
        self.assertTrue(j["receipt"]["rehearsal"])
        held = platforms.rehearsals(self.db, "x")
        self.assertEqual(held[0]["variant_id"], vid)
        self.assertEqual(held[0]["why_not_live"], ["X paid API tier not set up yet"])
        self.assertTrue(held[0]["caption"])

    def test_ready_means_audited_env_still_overrides(self):
        v = {"hook": "h", "title": "", "caption": "c", "hashtags": [], "risk_flags": {}}
        yt = lambda: get_adapter("youtube", db=self.db).plan_requests(v, {}, "", "t")[0].json_body["status"]["privacyStatus"]
        self.assertEqual(yt(), "private")
        self.assertFalse(tiktok_post.audited(self.db))
        platforms.set_ready(self.db, "youtube", True, "ops")
        platforms.set_ready(self.db, "tiktok", True, "ops")
        self.assertEqual(yt(), "public")
        self.assertTrue(tiktok_post.audited(self.db))
        platforms.set_ready(self.db, "tiktok", False, "ops")
        os.environ["TIKTOK_CLIENT_AUDITED"] = "true"
        self.addCleanup(os.environ.pop, "TIKTOK_CLIENT_AUDITED")
        self.assertTrue(tiktok_post.audited(self.db))
        self.assertTrue(platforms.is_ready(self.db, "tiktok"))

    def test_page_and_switch(self):
        from pln_agent.web import app as web
        web._db = self.db
        c = TestClient(web.app)
        page = c.get("/platforms")
        self.assertEqual(page.status_code, 200)
        for w in ("TikTok app audit", "Brand-account", "paid X API tier", "Community Management API"):
            self.assertIn(w, page.text)
        r = c.post("/platforms/ready", data={"platform": "x", "ready": "1", "actor": "bill"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertTrue(platforms.is_ready(self.db, "x"))
        self.assertIn("Mark not ready", c.get("/platforms").text)
        self.assertIn("/platforms", c.get("/gauge").text)  # in the nav


if __name__ == "__main__":
    unittest.main()
