import json
import unittest

from fastapi.testclient import TestClient

from pln_agent import media_inbox
from pln_agent.rights import evaluate
from tests.helpers import make

P = "social-agent/media/inbox/"


def _side(**kw):
    base = {"version": 1, "source": "clip-library", "source_id": "clip 42", "brand": "carjitsu", "title": "Armbar in the back seat",
            "description": "A competitor locks an armbar from the back seat.", "duration_s": 14.0,
            "people": [{"name": "Kenny Fernandez", "verified": True}],
            "rights": {"pln_owned": True}, "sent_by": "ops@example.com", "sent_at": "2026-12-04T19:00:00Z"}
    base.update(kw)
    return json.dumps(base).encode()


class MediaInboxTests(unittest.TestCase):
    def setUp(self):
        self.db, _ = make()

    def run_inbox(self, files):
        return media_inbox.import_inbox(self.db, bucket="b", lister=lambda b, p: list(files), reader=lambda b, k: files[k])

    def test_owned_clip_arrives_rights_clear_with_names(self):
        r = self.run_inbox({P + "clip-library/42.mp4": b"", P + "clip-library/42.json": _side()})
        aid = r["added"][0]
        self.assertEqual(aid, "in-clip-library-clip-42")
        a = self.db.get("assets", "asset_id", aid)
        self.assertTrue(evaluate(a).ok, evaluate(a).blockers)
        self.assertEqual((a["brand_id"], a["people_verified"]), ("carjitsu", True))
        self.assertIn("confirmed by ops@example.com", a["license"])
        self.assertEqual(self.run_inbox({P + "clip-library/42.mp4": b"", P + "clip-library/42.json": _side()})["added"], [])

    def test_unconfirmed_rights_land_blocked(self):
        r = self.run_inbox({P + "dam/7.mp4": b"", P + "dam/7.json": _side(source="dam", source_id="7", rights={},
                                                                          people=[{"name": "League", "verified": False}])})
        a = self.db.get("assets", "asset_id", r["added"][0])
        self.assertFalse(evaluate(a).ok)
        self.assertFalse(a["people_verified"])

    def test_skips_stills_orphans_and_unknown_versions(self):
        r = self.run_inbox({P + "dam/1.jpg": b"", P + "dam/1.json": _side(source_id="1"),
                            P + "dam/2.json": _side(source_id="2"),
                            P + "dam/3.mp4": b"", P + "dam/3.json": _side(source_id="3", version=2)})
        self.assertEqual(r["added"], [])
        whys = " ".join(s["why"] for s in r["skipped"])
        for w in ("still", "no media", "version"):
            self.assertIn(w, whys)

    def test_route_imports_and_drafts(self):
        from unittest import mock
        from pln_agent.web import app as web
        web._db = self.db
        files = {P + "clip-library/42.mp4": b"", P + "clip-library/42.json": _side()}
        with mock.patch.object(media_inbox, "_s3_list", lambda b, p: list(files)), \
             mock.patch.object(media_inbox, "_s3_read", lambda b, k: files[k]), \
             mock.patch.dict("os.environ", {"PLN_RENDER_BUCKET": "b"}), \
             mock.patch("pln_agent.media_inbox.import_inbox.__defaults__", (None, lambda b, p: list(files), lambda b, k: files[k], "media-inbox")):
            r = TestClient(web.app).post("/assets/inbox", headers={"accept": "application/json"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["added"], ["in-clip-library-clip-42"])
        self.assertEqual(len(body["drafted"]), 1)


class StartingIdeasTests(unittest.TestCase):
    def test_ideas_and_description_reach_the_writers(self):
        from pln_agent import writers_room
        db, _ = make()
        files = {P + "dam/9.mp4": b"", P + "dam/9.json": _side(source="dam", source_id="9",
                                                                ideas=[{"platform": "tiktok", "hook": "Nobody taps in a Civic"}])}
        aid = media_inbox.import_inbox(db, bucket="b", lister=lambda b, p: list(files), reader=lambda b, k: files[k])["added"][0]
        a = db.get("assets", "asset_id", aid)
        self.assertEqual(writers_room.starting_ideas(a), [{"platform": "tiktok", "hook": "Nobody taps in a Civic"}])
        self.assertEqual(writers_room.starting_ideas({"probe": {"episode": {"social_ideas": ["Raw hook", {"x": 1}]}}}),
                         [{"hook": "Raw hook"}])
        seen = []
        db.insert("variants", {"variant_id": "v9", "asset_id": aid, "account_id": "carjitsu.tiktok", "brand_id": "carjitsu",
                               "platform": "tiktok", "state": "draft", "hook": "h", "caption": "c", "cta": "", "treatment": {}})
        facts = writers_room.facts_for(db, db.get("variants", "variant_id", "v9"))
        self.assertIn("armbar", facts["sent_with"])
        def llm(system, msgs, n):
            seen.append(msgs[0]["content"])
            return '{"drafts": []}'
        with self.assertRaises(ValueError):
            writers_room.write(db, "v9", llm=llm)
        self.assertIn("Nobody taps in a Civic", seen[0])
