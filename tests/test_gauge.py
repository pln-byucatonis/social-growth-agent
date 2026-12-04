import unittest

from fastapi.testclient import TestClient

from pln_agent import gauge
from pln_agent.db import now_iso
from tests.helpers import make


class GaugeTests(unittest.TestCase):
    def test_counts_live_posts_and_renders(self):
        db, _ = make()
        v = db.all("variants", limit=1)[0]
        db.insert("publish_jobs", {"job_id": "j1", "variant_id": v["variant_id"], "account_id": v["account_id"], "state": "published",
                                   "mode": "live", "platform_post_id": "p", "idempotency_key": "k", "created_at": now_iso(), "updated_at": now_iso()})
        db.insert("approvals", {"variant_id": v["variant_id"], "decision": "approve", "reviewer": "policy:autopilot", "at": now_iso()})
        g = gauge.build(db, 14)
        self.assertEqual((g["posts"], g["last7"], g["autopilot_share"]), (1, 1, 1.0))
        from pln_agent.web import app as web
        web._db = db
        r = TestClient(web.app).get("/gauge")
        self.assertEqual(r.status_code, 200, r.text[:300])
        self.assertIn("Factory gauge", r.text)
