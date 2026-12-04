import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from pln_agent import calendar_feed
from tests.helpers import make

TODAY = date(2026, 12, 4)


class CalendarFeedTests(unittest.TestCase):
    def test_feed_merges_with_csv_and_drops_bad_rows(self):
        db, _ = make()
        files = {
            "social-agent/calendar/fast-airings.json": json.dumps({"version": 1, "source": "fast-airings", "events": [
                {"date": "2026-12-10", "brand": "carjitsu", "event_name": "CarJitsu S2 premiere", "type": "premiere"},
                {"date": "2026-11-01", "brand": "carjitsu", "event_name": "long gone"},
                {"date": "not a date", "brand": "pln", "event_name": "x"},
                {"date": "2026-12-12", "brand": "Putt Tour", "event_name": ""}]}).encode(),
            "social-agent/calendar/old.json": b'{"version": 0}',
            "social-agent/calendar/broken.json": b"{",
        }
        r = calendar_feed.refresh(db, bucket="b", lister=lambda b, p: list(files), reader=lambda b, k: files[k], today=TODAY)
        self.assertEqual((r["events"], r["files"], len(r["skipped"])), (1, 1, 2))
        with tempfile.TemporaryDirectory() as d:
            csv = Path(d) / "c.csv"
            csv.write_text("date,brand,event_name,type,notes,source\n2026-12-10,carjitsu,CarJitsu S2 Premiere,premiere,hand,ops\n"
                           "2026-12-06,Putt Tour,Putt Tour finals,live,,ops\n")
            cal = calendar_feed.calendar(db, csv)
        self.assertEqual([c["event_name"] for c in cal], ["Putt Tour finals", "CarJitsu S2 Premiere"])  # CSV wins the duplicate
        self.assertEqual(cal[1]["brand_id"], "carjitsu")

    def test_no_bucket_is_quiet(self):
        db, _ = make()
        self.assertEqual(calendar_feed.refresh(db, bucket="")["events"], 0)
