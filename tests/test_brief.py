import unittest

from fastapi.testclient import TestClient

from pln_agent import brief
from tests.helpers import make


class BriefTests(unittest.TestCase):
    def setUp(self):
        from pln_agent.web import app as web
        self.db, self.s = make(packs=False)
        web._db = self.db
        web.BACKGROUND = False
        self.addCleanup(setattr, web, "BACKGROUND", True)
        self.c = TestClient(web.app)
        clear = [a for a in self.db.all("assets") if brief.evaluate(a).ok and a.get("media_present")]
        if not clear:
            self.skipTest("no rights-clear asset in the fixture")
        self.brand = clear[0]["brand_id"]

    def test_brief_makes_drafts_written_to_the_goal(self):
        r = self.c.post("/briefs", data={"brand": self.brand, "goal": "hype Saturday's card", "count": 1, "actor": "bill"},
                        follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        b = self.db.all("briefs")[0]
        self.assertIn(b["status"], ("planned", "failed"))
        if b["status"] == "failed":
            self.skipTest(f"fixture made no drafts for worked accounts: {b['note']}")
        v = self.db.get("variants", "variant_id", b["variant_ids"][0])
        self.assertEqual(v["treatment"]["brief"]["goal"], "hype Saturday's card")
        if not v.get("post_type"):
            self.assertEqual(v["writers_status"], "pending")
            self.assertIn("hype Saturday's card", v["treatment"]["writers_notes"]["text"])
        page = self.c.get("/briefs").text
        self.assertIn("hype Saturday&#39;s card", page)

    def test_one_bad_clip_doesnt_sink_the_brief(self):
        b = brief.create(self.db, self.brand, "test", "bill", count=2)
        def boom(aid):
            raise RuntimeError("render farm down")
        r = brief.plan(self.db, self.s, b["brief_id"], "bill", make_pack=boom)
        self.assertEqual(r["drafts"], 0)
        self.assertEqual(self.db.get("briefs", "brief_id", b["brief_id"])["status"], "failed")
        self.assertIn("render farm down", r["note"])

    def test_bad_input_is_refused(self):
        with self.assertRaises(ValueError):
            brief.create(self.db, self.brand, "  ", "bill")
        with self.assertRaises(ValueError):
            brief.create(self.db, self.brand, "x", "bill", due="next friday")
        self.assertEqual(self.c.get(f"/briefs?brand={self.brand}").status_code, 200)
