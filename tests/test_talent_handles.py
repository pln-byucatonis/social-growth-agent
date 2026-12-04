import json
import unittest

from pln_agent import talent_handles, writers_room
from tests.helpers import make


class HandleTests(unittest.TestCase):
    def test_confirmed_athlete_gets_tagged_and_invented_handles_score_zero(self):
        db, _ = make()
        doc = {"version": 1, "people": [{"person_id": "1", "name": "Kenny Fernandez", "aliases": ["Kenny F"],
                                         "handles": {"instagram": "kenny_f23"}}]}
        self.assertEqual(talent_handles.refresh(db, bucket="b", reader=lambda b, k: json.dumps(doc).encode())["people"], 1)
        self.assertEqual(talent_handles.handle_for(db, "kenny f", "instagram"), "@kenny_f23")
        self.assertEqual(talent_handles.handle_for(db, "Kenny Fernandez", "tiktok"), "")
        v = db.all("variants", "platform='instagram'", limit=1)[0]
        db.update("assets", "asset_id", v["asset_id"], {"people": [{"name": "Kenny Fernandez", "verified": True, "likeness_release": True}],
                                                        "people_verified": True})
        seen = []

        def llm(system, msgs, n):
            seen.append(msgs[0]["content"])
            if system.startswith("You score social copy"):
                return json.dumps({"scores": [{"i": i, "hook": 9, "specific": 9, "accurate": 9, "payoff": 9} for i in range(2)]})
            return json.dumps({"drafts": [
                {"angle": "a", "hook": "Back seat armbar", "caption": "Tap or snap @kenny_f23", "cta": ""},
                {"angle": "b", "hook": "Back seat armbar", "caption": "Tap or snap @madeup_99", "cta": ""}]})
        from unittest import mock
        with mock.patch("pln_agent.people.confirmed_names", lambda a: ["Kenny Fernandez"]):
            r = writers_room.write(db, v["variant_id"], llm=llm)
        self.assertIn("@kenny_f23", seen[0])
        d = r["drafts"]
        self.assertGreater(d[0]["score"], 0, d[0])       # the handle's digits don't count as a number
        self.assertEqual(d[1]["score"], 0.0)
        self.assertIn("unknown handle", d[1]["note"])


class KeepWarmTests(unittest.TestCase):
    def test_touches_connected_tokens_daily(self):
        from pln_agent.oauth import keep_warm
        db, _ = make()
        a = db.all("accounts", limit=2)
        db.update("accounts", "account_id", a[0]["account_id"], {"verification_status": "oauth_connected", "credential_ref": "vault:t/a"})
        db.update("accounts", "account_id", a[1]["account_id"], {"verification_status": "oauth_connected", "credential_ref": "vault:t/b"})

        def fetch(ref):
            if ref == "t/b":
                raise LookupError("expired, reconnect")
            return "tok"
        r = keep_warm(db, fetch=fetch)
        self.assertEqual(r["ok"], 1)
        self.assertIn("reconnect", r["failed"][a[1]["account_id"]])
        self.assertEqual(keep_warm(db, fetch=fetch), {"skipped": "not due"})
