import json
import unittest

from fastapi.testclient import TestClient

from pln_agent import people, writers_room
from tests.helpers import make
from tests.test_steer import _llm_capture


class PeopleTests(unittest.TestCase):
    def setUp(self):
        from pln_agent.web import app as web
        self.db, _ = make(packs=True)
        web._db = self.db
        self.c = TestClient(web.app)
        rows = self.db.all("variants", "state='in_review' AND COALESCE(post_type,'')=''", limit=1)
        if not rows:
            self.skipTest("no draft")
        self.v = rows[0]
        self.aid = self.v["asset_id"]
        self.db.update("assets", "asset_id", self.aid, {"people": [{"name": "Kenny Fernandz", "verified": False},
                                                                   {"name": "League", "verified": False}],
                                                        "people_verified": False})

    def test_unconfirmed_names_stay_out_of_the_writers_prompt(self):
        f = writers_room.facts_for(self.db, self.v)
        self.assertNotIn("confirmed_athletes", f)

    def test_correct_remove_and_rewrite(self):
        r = self.c.post(f"/asset/{self.aid}/people", data={"rename_0": "Kenny Fernandez", "remove": "1", "actor": "bill",
                                                           "rewrite": "on", "back_to": f"/variant/{self.v['variant_id']}"},
                        follow_redirects=False)
        self.assertIn("/variant/", r.headers["location"])
        a = self.db.get("assets", "asset_id", self.aid)
        self.assertTrue(a["people_verified"])
        self.assertEqual(people.confirmed_names(a), ["Kenny Fernandez"])
        self.assertEqual(self.db.get("variants", "variant_id", self.v["variant_id"])["writers_status"], "pending")
        seen = []
        writers_room.write(self.db, self.v["variant_id"], llm=_llm_capture(seen))
        self.assertIn("MAY name them", seen[0])
        self.assertIn("Kenny Fernandez", seen[0])
        self.assertIn("Kenny Fernandez", seen[1])  # the critic knows the name is allowed

    def test_partial_confirmation_keeps_names_out(self):
        r = people.update(self.db, self.aid, "bill", confirm=[0])
        self.assertFalse(r["verified"])
        self.assertEqual(r["names"], [])
        self.assertIn("Kenny Fernandz", self.c.get(f"/asset/{self.aid}").text)
        self.assertIn("Who's in it", self.c.get(f"/variant/{self.v['variant_id']}").text)
