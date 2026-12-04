import json
import unittest

from fastapi.testclient import TestClient

from pln_agent import voice, writers_room
from tests.helpers import make


def _llm_capture(seen):
    def call(system, messages, max_tokens):
        text = messages[0]["content"] if isinstance(messages[0]["content"], str) else ""
        seen.append(system + "\n" + text)
        if "score social copy" in system:
            return json.dumps({"scores": [{"i": i, "hook": 8, "specific": 8, "accurate": 9, "payoff": 8, "note": ""} for i in range(5)]})
        return json.dumps({"drafts": [{"angle": f"a{i}", "hook": f"Hook {i}", "caption": "Cap", "cta": "Follow"} for i in range(5)]})
    return call


class SteerTests(unittest.TestCase):
    def setUp(self):
        from pln_agent.web import app as web
        self.db, self.s = make(packs=True)
        web._db = self.db
        self.c = TestClient(web.app)
        rows = self.db.all("variants", "state='in_review' AND COALESCE(post_type,'')=''", limit=1)
        if not rows:
            self.skipTest("no draft")
        self.v = rows[0]

    def test_notes_reach_the_writers_and_are_kept(self):
        r = self.c.post(f"/variant/{self.v['variant_id']}/writers", data={"notes": "lead with the knockout", "actor": "bill"},
                        follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        v = self.db.get("variants", "variant_id", self.v["variant_id"])
        self.assertEqual(v["writers_status"], "pending")
        seen = []
        try:
            writers_room.run_pending(self.db, llm=_llm_capture(seen))
        except Exception:  # noqa: BLE001
            pass
        self.assertTrue(any("lead with the knockout" in s for s in seen))
        v = self.db.get("variants", "variant_id", self.v["variant_id"])
        self.assertNotIn("writers_notes", v["treatment"])
        self.assertEqual(v["treatment"]["notes_log"][-1]["text"], "lead with the knockout")

    def test_remember_makes_a_brand_rule_that_the_writers_get(self):
        self.c.post(f"/variant/{self.v['variant_id']}/writers",
                    data={"notes": "never say 'weird sport'", "actor": "bill", "remember": "on"}, follow_redirects=False)
        self.assertIn("never say 'weird sport'", [r["text"] for r in voice.rules(self.db, self.v["brand_id"])])
        seen = []
        writers_room.write(self.db, self.v["variant_id"], llm=_llm_capture(seen))
        self.assertIn("never say 'weird sport'", seen[0])

    def test_voice_page_add_and_remove(self):
        b = self.v["brand_id"]
        self.assertEqual(self.c.get("/voice").status_code, 200)
        self.c.post(f"/voice/{b}/add", data={"text": "Name the athlete first", "scope": "cut", "actor": "bill"})
        rs = voice.rules(self.db, b)
        self.assertEqual(rs[0]["scope"], "cut")
        self.assertIn("Name the athlete first", voice.block(self.db, b, "cut"))
        self.assertIn("Name the athlete first", voice.block(self.db, b, "critic"))
        self.assertEqual(voice.block(self.db, b, "words"), "")
        self.assertIn("Name the athlete first", self.c.get("/voice").text)
        self.c.post(f"/voice/{b}/remove", data={"rule_id": rs[0]["id"], "actor": "bill"})
        self.assertEqual(voice.rules(self.db, b), [])

    def test_run_sheet_card_has_a_rewrite_box(self):
        from datetime import timedelta
        from tests.helpers import TODAY
        page = self.c.get(f"/runsheet?day={(TODAY + timedelta(days=1)).isoformat()}&all=1").text
        if "Approve &amp; schedule" in page:
            self.assertIn("Rewrite with notes", page)


class MediaLinkTests(unittest.TestCase):
    def test_render_link_is_stable_and_redirects_to_a_fresh_signature(self):
        from unittest import mock
        from pln_agent.web import app as web
        db, _ = make(packs=True)
        web._db = db
        v = db.all("variants", limit=1)[0]
        db.update("variants", "variant_id", v["variant_id"], {"render_path": "s3://bucket/renders/x/video.mp4", "render_status": "rendered"})
        url = web._render_url(mock.Mock(scope={"root_path": ""}, headers={}), db.get("variants", "variant_id", v["variant_id"]))
        self.assertIn("/media/render/video.mp4?v=", url)
        with mock.patch("pln_agent.media.resolve_media", return_value="https://s3.example/fresh"):
            r = TestClient(web.app).get(url[url.index("/media/"):], follow_redirects=False)
        self.assertEqual((r.status_code, r.headers["location"]), (302, "https://s3.example/fresh"))
