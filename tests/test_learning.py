import json
import unittest
from unittest import mock

from pln_agent import learning
from pln_agent.db import now_iso
from tests.helpers import make


class LearningTests(unittest.TestCase):
    def test_winning_and_losing_angles_reach_the_writers(self):
        db, _ = make()
        acc = db.all("variants", limit=1)[0]["account_id"]
        src = db.all("variants", "account_id=?", [acc], limit=1)[0]
        vs = {}
        for i, (angle, ratio) in enumerate([("stakes", 1.6)] * 3 + [("payoff", 0.6)] * 3 + [("tease", 1.0)] * 2):
            vid = f"lv{i}"
            db.insert("variants", {**{k: src[k] for k in ("asset_id", "account_id", "platform", "brand_id")}, "variant_id": vid,
                                   "state": "published", "hook": "h", "caption": "c", "created_at": now_iso(), "updated_at": now_iso(),
                                   "treatment": {"writers_room": {"pick": 0, "drafts": [{"angle": f"{angle}: x"}]}}})
            db.insert("publish_jobs", {"job_id": f"j{i}", "variant_id": vid, "account_id": acc, "state": "published", "mode": "live",
                                       "platform_post_id": f"p{i}", "idempotency_key": f"k{i}", "created_at": now_iso(), "updated_at": now_iso()})
            vs[vid] = ratio
        fake = lambda db_, vid, base=None: {"headline": {"vs": vs[vid]}}  # noqa: E731
        with mock.patch("pln_agent.results.for_post", fake), mock.patch("pln_agent.results.typical", lambda *a, **k: {}):
            out = learning.refresh(db, force=True)
        self.assertEqual(out[acc], {"win": ["stakes"], "lose": ["payoff"]})  # tease: too few posts
        line = learning.writer_line(db, acc)
        self.assertIn("stakes (1.6x", line)
        self.assertIn("avoid", line)
        self.assertNotIn("tease", line)
        self.assertEqual(learning.refresh(db), {})  # not due again for a week
