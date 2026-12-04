import unittest

from fastapi.testclient import TestClient

from pln_agent import tray
from pln_agent.recut import _mark
from pln_agent.workflow import reject
from tests.helpers import make


def _drafts(db, n):
    rows = db.all("variants", "state='in_review'", limit=n)
    if len(rows) < n:
        raise unittest.SkipTest("fixture has too few drafts")
    return rows


class DroppedTrayTests(unittest.TestCase):
    def setUp(self):
        from pln_agent.web import app as web
        self.db, self.s = make(packs=True)
        web._db = self.db
        self.c = TestClient(web.app)

    def test_editor_drop_rejection_and_cleanup_show_with_reasons(self):
        a, b, c = _drafts(self.db, 3)
        _mark(self.db, a["variant_id"], "archived", status="dropped", why="editor: the action can't be seen on a phone")
        reject(self.db, b["variant_id"], "bill", "off brand music")
        self.db.update("variants", "variant_id", c["variant_id"], {"state": "archived"})
        self.db.audit("bill", "drafts_archived", "variants", "", {"reason": "accounts can't post", "variant_ids": [c["variant_id"]]})
        rows = {r["variant_id"]: r for r in tray.dropped(self.db)}
        self.assertEqual((rows[a["variant_id"]]["by"], rows[a["variant_id"]]["why"]), ("editor", "the action can't be seen on a phone"))
        self.assertEqual((rows[b["variant_id"]]["by"], rows[b["variant_id"]]["why"]), ("reviewer", "off brand music"))
        self.assertEqual(rows[c["variant_id"]]["why"], "accounts can't post")
        page = self.c.get("/dropped").text
        self.assertIn("the action can&#39;t be seen on a phone", page)
        self.assertIn("off brand music", page)
        self.assertIn("Restore to review", page)
        self.assertIn(self.c.get("/dropped?by=reviewer").status_code, (200,))

    def test_restore_puts_one_draft_back(self):
        a, b = _drafts(self.db, 2)
        _mark(self.db, a["variant_id"], "archived", status="dropped", why="critic: dull")
        _mark(self.db, b["variant_id"], "archived", status="dropped", why="critic: dull")
        r = self.c.post("/dropped/restore", data={"vid": a["variant_id"], "actor": "bill"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn(self.db.get("variants", "variant_id", a["variant_id"])["state"], ("in_review", "needs_fix"))
        self.assertEqual(self.db.get("variants", "variant_id", b["variant_id"])["state"], "archived")
        self.assertNotIn(a["variant_id"], [x["variant_id"] for x in tray.dropped(self.db)])

    def test_restore_refuses_a_live_draft(self):
        a, = _drafts(self.db, 1)
        r = self.c.post("/dropped/restore", data={"vid": a["variant_id"], "actor": "bill"}, follow_redirects=False)
        self.assertIn("err=", r.headers["location"])
