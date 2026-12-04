import json
import unittest

from pln_agent.db import DB, now_iso
from pln_agent.ops_link import link
from tests.helpers import make


class OpsLinkTests(unittest.TestCase):
    def test_marks_our_posts_once(self):
        db, _ = make()
        v = db.all("variants", limit=1)[0]
        db.insert("publish_jobs", {"job_id": "job-1", "variant_id": v["variant_id"], "account_id": v["account_id"],
                                   "state": "published", "mode": "live", "platform_post_id": "p1",
                                   "idempotency_key": "k1", "created_at": now_iso(), "updated_at": now_iso()})
        ops = DB(":memory:", init=False)
        ops.execute("CREATE TABLE social_post (id INTEGER PRIMARY KEY, platform_post_id TEXT, origin TEXT, media TEXT)")
        ops.execute("INSERT INTO social_post (id, platform_post_id, origin, media) VALUES (1, 'p1', 'ingested', NULL), (2, 'p2', 'ingested', NULL)")
        # sqlite stand-in for jsonb: the merge is exercised on Postgres; here we check which rows are touched
        ops.execute = (lambda orig: (lambda sql, p=(): orig("UPDATE social_post SET origin=?, media=? WHERE id=?", p)
                                     if sql.startswith("UPDATE") else orig(sql, p)))(ops.execute)
        self.assertEqual(link(db, ops), {"linked": 1, "already": 0, "unseen": 0})
        row = ops.query("SELECT origin, media FROM social_post WHERE id=1")[0]
        self.assertEqual(row["origin"], "growth-desk")
        self.assertEqual(json.loads(row["media"])["growth"]["job_id"], "job-1")
        self.assertEqual(ops.query("SELECT origin FROM social_post WHERE id=2")[0]["origin"], "ingested")
        self.assertEqual(link(db, ops)["already"], 1)
