import json
import unittest
from datetime import date

from pln_agent import calendar_feed, event_packs
from tests.helpers import make


class EventPackTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make()
        aid = self.db.all("assets", "brand_id='carjitsu'", limit=1)[0]["asset_id"]
        self.aid = aid
        self.db.kv_set(calendar_feed.KV, json.dumps({"events": [
            {"date": "2026-12-10", "brand": "carjitsu", "brand_id": "carjitsu", "event_name": "CarJitsu Finals",
             "type": "live", "notes": "Talent: Kenny", "event_id": "ev1"}]}))
        self.packs = []

    def pack(self, aid):
        self.packs.append(aid)
        return {"variants": []}

    def run_on(self, d):
        return event_packs.run(self.db, self.s, today=date.fromisoformat(d), make_pack=self.pack)

    def test_stages_fire_once_at_the_right_time(self):
        self.assertEqual(self.run_on("2026-12-05")["made"], [])                     # too early
        self.assertEqual([m["stage"] for m in self.run_on("2026-12-06")["made"]], ["preview"])
        self.assertEqual(self.run_on("2026-12-06")["made"], [])                     # once
        self.assertEqual([m["stage"] for m in self.run_on("2026-12-09")["made"]], ["day_of"])
        r = self.run_on("2026-12-10")                                               # no footage dated 12-10 yet
        self.assertEqual(r["made"], [])
        self.assertIn("no footage", r["waiting"][0])
        self.db.update("assets", "asset_id", self.aid, {"event_date": "2026-12-10"})
        r = self.run_on("2026-12-11")
        self.assertEqual(sorted(m["stage"] for m in r["made"]), ["highlights", "recap"])
        b = self.db.get("briefs", "brief_id", next(m["brief_id"] for m in r["made"] if m["stage"] == "highlights"))
        self.assertEqual(b["asset_ids"], [self.aid])
        self.assertIn("CarJitsu Finals", b["goal"])
        self.assertIn("Kenny", b["goal"])

    def test_late_stages_are_skipped_not_made(self):
        self.assertEqual(self.run_on("2026-12-20")["made"], [])
        self.assertEqual(self.run_on("2026-12-20")["made"], [])
