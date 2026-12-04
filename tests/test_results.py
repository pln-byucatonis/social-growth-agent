import unittest
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from pln_agent import results
from tests.helpers import make

ACC = "carjitsu.instagram.carjitsu_championship"


def _post(db, i, views_24h, views_72h=None, vid=None):
    pid = f"pid{i}"
    if vid:
        db.insert("publish_jobs", {"job_id": f"j{i}", "variant_id": vid, "account_id": ACC, "idempotency_key": f"k{i}",
                                   "state": "published", "mode": "live", "platform_post_id": pid, "permalink": f"https://ig/p/{i}",
                                   "updated_at": datetime.now(timezone.utc).isoformat()})
    for ck, val in (("24h", views_24h), ("72h", views_72h)):
        if val is None:
            continue
        for cap in (val * 0.9, val):  # a repeat capture: the highest wins
            db.insert("metrics", {"account_id": ACC, "variant_id": None, "platform_post_id": pid, "platform": "instagram",
                                  "metric": "views", "canonical_metric": "views", "value": cap, "checkpoint": ck,
                                  "source": "platform_api", "captured_at": datetime.now(timezone.utc).isoformat()})


class ResultsTests(unittest.TestCase):
    def setUp(self):
        from pln_agent.web import app as web
        self.db, _ = make(packs=True)
        web._db = self.db
        self.c = TestClient(web.app)
        self.v = self.db.all("variants", "account_id=?", [ACC], limit=1)[0]
        for i, n in enumerate((1000, 2000, 3000)):
            _post(self.db, i, n)
        _post(self.db, 9, 4000, 6000, vid=self.v["variant_id"])

    def test_post_results_against_typical(self):
        r = results.for_post(self.db, self.v["variant_id"])
        self.assertEqual(r["grid"]["24h"]["views"], {"value": 4000.0, "vs": 2.0})
        self.assertIsNone(r["grid"]["72h"]["views"]["vs"])  # no typical at 72h yet: no comparison invented
        self.assertEqual(r["headline"]["checkpoint"], "72h")
        self.assertIsNone(results.for_post(self.db, "not-published"))

    def test_pages_show_results(self):
        self.assertIn("2.0×", self.c.get(f"/variant/{self.v['variant_id']}").text)
        page = self.c.get("/runsheet?all=1").text
        self.assertIn("Posted lately", page)
        self.assertIn("6,000", page)
