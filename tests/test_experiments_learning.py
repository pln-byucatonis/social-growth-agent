"""Experiments that feed learning: caption and angle arms, auto-run caps, winners -> writers / slots / creative
director, the autopilot exception for copy under test, and the Experiments page."""
import json
import unittest
from datetime import datetime, timedelta, timezone

from pln_agent import autopilot as ap
from pln_agent import growth_lab as lab
from pln_agent import learning, team_params
from pln_agent.db import now_iso
from pln_agent.publishing import account_slots
from tests.helpers import make

ACC = "pln.instagram.proleaguenetwork"
NOW = datetime.now(timezone.utc)
CAP = "Pinned with nowhere to go. Then the reversal. Who saw it coming?\n\n#carjitsu"


def _drafts(db, acc, n, caption=CAP, **extra):
    """n more unapproved drafts on the account, cloned from one it has."""
    src = db.all("variants", "account_id=?", [acc], limit=1)[0]
    out = []
    for i in range(n):
        vid = f"x-{acc.split('.')[-1]}-{i}-{len(out)}-{db.one('SELECT COUNT(*) AS n FROM variants')['n']}"
        db.insert("variants", {**src, "variant_id": vid, "state": "in_review", "caption": caption, "post_type": None,
                               "writers_status": "done", "created_at": now_iso(), "updated_at": now_iso(), **extra})
        out.append(vid)
    return out


def _post(db, vid, i, eng, acc=ACC, views=10000.0):
    pub = (NOW - timedelta(days=5, hours=i)).replace(microsecond=0).isoformat()
    pid = f"p-{vid}-{i}"
    db.insert("posts", {"post_id": f"instagram:{pid}", "account_id": acc, "brand_id": "pln", "platform": "instagram",
                        "platform_post_id": pid, "published_at": pub, "origin": "agent_published", "variant_id": vid, "creative": {}})
    for m, v in (("views", views), ("engagements", eng * views / 1000)):
        db.insert("metrics", {"account_id": acc, "platform_post_id": pid, "platform": "instagram", "metric": m,
                              "canonical_metric": m, "value": v, "checkpoint": "7d", "source": "test",
                              "captured_at": NOW.replace(microsecond=0).isoformat(), "metric_key": f"t:{pid}:{m}"})


def _clear(db, acc=ACC):
    db.execute("UPDATE variants SET state='archived' WHERE account_id=? AND state IN ('in_review','needs_fix')", [acc])


ROW = {"arm": "B", "control": "A", "lift": 0.23, "n_arm": 12, "n_control": 11, "p": 0.004, "q": 0.01, "evidence": "conclusive"}


class CaptionArmTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make(packs=True)

    def test_deterministic_caption_styles(self):
        self.assertEqual(lab.caption_as(CAP, "statement"), "Pinned with nowhere to go. Then the reversal.\n\n#carjitsu")
        self.assertEqual(lab.caption_as(CAP, "short"), "Pinned with nowhere to go.\n\n#carjitsu")
        self.assertEqual(lab.caption_as(CAP, "question"), CAP)
        self.assertIsNone(lab.caption_as("No question here.", "question"))  # needs the writers
        self.assertIsNone(lab.caption_as(CAP, "emoji"))
        self.assertEqual(lab.caption_as("Big hit 🔥 right there.", "no_emoji"), "Big hit right there.")

    def test_create_validates_caption_and_angle_arms(self):
        with self.assertRaises(ValueError):
            lab.create(self.db, ACC, "caption", {"A": "question", "B": "shouty"}, "h", "bill")
        with self.assertRaises(ValueError):
            lab.create(self.db, ACC, "caption", {"A": "question", "B": "questions"}, "h", "bill")  # same style twice
        with self.assertRaises(ValueError):
            lab.create(self.db, ACC, "angle", {"A": "stakes", "B": "vibes"}, "h", "bill")
        e = lab.create(self.db, ACC, "angle", {"A": "stakes: what is about to be won", "B": "POV"}, "h", "bill")
        self.assertEqual(e["result"]["arms"], {"A": "stakes", "B": "pov"})

    def test_caption_arms_edit_or_queue_a_rewrite_and_skip_drafts_the_room_is_writing(self):
        _clear(self.db)
        vids = _drafts(self.db, ACC, 4)
        busy = _drafts(self.db, ACC, 1, writers_status="pending")[0]
        e = lab.create(self.db, ACC, "caption", {"A": "question", "B": "statement"}, "statements win", "bill")
        arms = {r["variant_id"]: r["arm"] for r in self.db.all("experiment_arms", "experiment_id=?", [e["experiment_id"]])}
        self.assertEqual(set(arms), set(vids))
        self.assertNotIn(busy, arms)
        for vid, arm in arms.items():
            cap = self.db.get("variants", "variant_id", vid)["caption"]
            self.assertEqual("?" in cap, arm == "A", cap)
        # a style only the writers can produce queues a rewrite with the style as the note (no model call here)
        lab.stop(self.db, e["experiment_id"], "bill", "next")  # running tests on one account share its drafts
        _clear(self.db)
        v = _drafts(self.db, ACC, 1, caption="Who saw it coming?")[0]
        lab.create(self.db, ACC, "caption", {"A": "long", "B": "emoji"}, "h", "bill")
        row = self.db.get("variants", "variant_id", v)
        self.assertEqual(row["writers_status"], "pending")
        self.assertIn(lab.NOTE_PREFIX, row["treatment"]["writers_notes"]["text"])


class AngleArmTests(unittest.TestCase):
    def test_angle_arm_switches_to_the_rooms_draft_from_that_angle(self):
        db, _ = make(packs=True)
        _clear(db)
        room = {"status": "done", "pick": 0, "drafts": [
            {"angle": "stakes: x", "hook": "Everything On The Line", "caption": "Stakes caption?", "cta": "Follow", "score": 8.0},
            {"angle": "debate: y", "hook": "Fair Or Not", "caption": "Debate caption?", "cta": "Follow", "score": 7.5}]}
        vids = _drafts(db, ACC, 4, caption="Stakes caption?", treatment={"writers_room": room})  # pick 0 is on the post
        no_debate = _drafts(db, ACC, 1, caption="Stakes caption?", treatment={"writers_room": {**room, "drafts": room["drafts"][:1]}})[0]
        e = lab.create(db, ACC, "angle", {"A": "stakes", "B": "debate"}, "debate beats stakes", "bill")
        arms = {r["variant_id"]: (r["arm"], r["applied"]) for r in db.all("experiment_arms", "experiment_id=?", [e["experiment_id"]])}
        self.assertEqual(set(arms), set(vids) | {no_debate})
        for vid in vids:
            arm, applied = arms[vid]
            v = db.get("variants", "variant_id", vid)
            self.assertEqual(applied["how"], "switch")
            self.assertEqual(v["caption"], "Stakes caption?" if arm == "A" else "Debate caption?")
            self.assertEqual(v["treatment"]["writers_room"]["pick"], 0 if arm == "A" else 1)
        arm, applied = arms[no_debate]
        if arm == "B":  # no debate draft on hand: rewritten from that angle
            self.assertEqual(applied["how"], "rewrite")
            self.assertIn("debate", db.get("variants", "variant_id", no_debate)["treatment"]["writers_notes"]["text"])

    def test_proposals_include_caption_and_angle(self):
        db, _ = make(packs=True)
        room = {"status": "done", "pick": 0, "drafts": [{"angle": "stakes: x", "score": 8.0}, {"angle": "pov: y", "score": 7.0}]}
        _drafts(db, ACC, 4, treatment={"writers_room": room})
        ps = {p["variable"]: p for p in lab.propose(db) if p["account_id"] == ACC}
        self.assertEqual(ps["caption"]["arms"], {"A": "question", "B": "statement"})
        self.assertEqual(ps["angle"]["arms"], {"A": "stakes", "B": "pov"})


class AutoRunTests(unittest.TestCase):
    def setUp(self):
        self.db, _ = make(packs=True)
        self.accs = [ACC, "pln.tiktok.proleaguenetwork", "pln.facebook.pro_league_network"]
        for a in self.accs:
            _drafts(self.db, a, 4)
        for a in self.accs[:2]:  # the third account has drafts but no posting volume
            for i in range(lab.AUTO_MIN_POSTS):
                _post(self.db, f"vol-{a}-{i}", i, 30, acc=a)

    def test_caps_volume_and_weekly_guard(self):
        team_params.put(self.db, "growth_lab", "auto_global_cap", 1, "test")
        r = lab.auto_start(self.db, now=NOW)
        self.assertEqual(len(r["started"]), 1)
        self.assertEqual(r["started"][0]["variable"], "caption")  # top of the priority list with what's on hand
        self.assertIn("global cap", r["skipped"].values())
        self.assertEqual(lab.auto_start(self.db, now=NOW + timedelta(days=1))["skipped"], "ran this week")
        team_params.put(self.db, "growth_lab", "auto_global_cap", 5, "test")
        r = lab.auto_start(self.db, now=NOW + timedelta(days=8))
        started = {x["account_id"] for x in r["started"]}
        self.assertEqual(len(started), 1)  # one more: the first account is busy, the third lacks volume
        self.assertIn("already running a test", r["skipped"].values())
        self.assertTrue(any("posts in 28 days" in s for s in r["skipped"].values()))
        running = self.db.all("experiments", "status='running'")
        self.assertEqual(len({e["account_id"] for e in running}), len(running))  # never two on one account
        self.assertTrue(all(e["result"].get("auto") for e in running))

    def test_switch_off_and_tick_assignment(self):
        lab.set_auto(self.db, False, "bill")
        self.assertTrue(lab.auto_start(self.db, now=NOW, force=True)["off"])
        e = lab.create(self.db, ACC, "caption", {"A": "question", "B": "statement"}, "h", "bill")
        new = _drafts(self.db, ACC, 2)
        self.assertEqual(lab.assign_due(self.db, now=NOW)["assigned"], 2)  # drafts join arms as they arrive
        self.assertEqual(lab.assign_due(self.db, now=NOW + timedelta(minutes=1)), {"skipped": "recent"})
        got = {r["variant_id"] for r in self.db.all("experiment_arms", "experiment_id=?", [e["experiment_id"]])}
        self.assertTrue(set(new) <= got)


class WinnersFeedTests(unittest.TestCase):
    def setUp(self):
        self.db, _ = make(packs=True)

    def test_caption_winner_reaches_writer_line_via_read(self):
        _clear(self.db)
        e = lab.create(self.db, ACC, "caption", {"A": "statement", "B": "question"}, "questions win", "bill",
                       start=(NOW - timedelta(days=20)).date())
        eid = e["experiment_id"]
        for i in range(10):
            for arm, base in (("A", 20), ("B", 40)):
                vid = f"c{arm}{i}"
                self.db.insert("experiment_arms", {"experiment_id": eid, "variant_id": vid, "arm": arm, "assigned_at": now_iso(), "applied": {}})
                _post(self.db, vid, i, base + i)
        r = lab.read(self.db)[0]
        self.assertEqual(r["status"], "concluded")
        t = lab.tested(self.db, ACC)["caption"]
        self.assertEqual((t["winner"], t["loser"], t["n_winner"]), ("question", "statement", 10))
        line = learning.writer_line(self.db, ACC)
        self.assertIn("Tested on this account", line)
        self.assertIn("question captions beat statement captions by", line)
        self.assertIn("(n=10 vs 10)", line)
        fed = self.db.get("experiments", "experiment_id", eid)["result"]["fed"]
        self.assertIn("writers now told", fed["changed"])
        from pln_agent.writers_room import _learned
        self.assertEqual(_learned(self.db, ACC), line)  # what the writers' prompt carries

    def test_tested_angle_overrides_observational_stats(self):
        e = lab.create(self.db, ACC, "angle", {"A": "stakes", "B": "debate"}, "h", "bill", mode="observed")
        lab.feed(self.db, e, ROW, "engagements_per_1k_views")
        self.db.kv_set(learning.KEY + ACC, json.dumps({"at": now_iso(), "angles": {"stakes": {"n": 5, "median_vs": 1.5},
                                                                                    "debate": {"n": 4, "median_vs": 0.7}},
                                                        "win": ["stakes"], "lose": ["debate"]}))
        line = learning.writer_line(self.db, ACC)
        self.assertIn("the 'debate' angle beat 'stakes' by 23% (n=12 vs 11)", line)
        self.assertNotIn("avoid unless the clip demands it: debate", line)  # the test wins the conflict
        self.assertNotIn("typical post: stakes", line)
        merged = learning.merge({"win": ["stakes", "pov"], "lose": ["debate"]}, learning._tests(self.db, ACC))
        self.assertEqual((merged["win"], merged["lose"]), (["pov"], []))

    def test_post_time_winner_moves_the_slot(self):
        hyp = {"instagram": ["11:30", "18:30"]}
        self.assertEqual(account_slots(self.db, ACC, "instagram", hyp)[0], ["11:30", "18:30"])
        e = lab.create(self.db, ACC, "post_time", {"A": "18:30", "B": "21:00"}, "later wins", "bill", outcome="reach")
        changed = lab.feed(self.db, e, ROW, "reach")
        self.assertIn("slot moved to 21:00", changed)
        slots, why = account_slots(self.db, ACC, "instagram", hyp)
        self.assertEqual(slots, ["21:00", "11:30"])
        self.assertIn("Tested", why)

    def test_cut_winner_goes_to_the_creative_director_and_losing_control_reads_right(self):
        e = lab.create(self.db, ACC, "cut", {"A": "short", "B": "medium"}, "h", "bill", mode="observed")
        changed = lab.feed(self.db, e, {**ROW, "lift": -0.2}, "engagements_per_1k_views")  # B trails: A wins
        t = lab.tested(self.db, ACC)["cut"]
        self.assertEqual((t["winner_arm"], t["loser_arm"], t["n_winner"]), ("A", "B", 11))
        self.assertAlmostEqual(t["lift"], 0.25, places=2)
        self.assertIn("cut A", changed)
        self.assertIn("cut", lab.director_line(self.db, ACC))


class AutopilotExceptionTests(unittest.TestCase):
    def test_copy_under_test_is_held_for_a_person(self):
        db, _ = make(packs=True)
        _clear(db)
        vid = _drafts(db, ACC, 1)[0]
        e = lab.create(db, ACC, "caption", {"A": "question", "B": "statement"}, "h", "bill")
        self.assertTrue(any(w.startswith("copy under test") for w in ap.exceptions(db, db.get("variants", "variant_id", vid))))
        lab.stop(db, e["experiment_id"], "bill", "done")
        self.assertFalse(any(w.startswith("copy under test") for w in ap.exceptions(db, db.get("variants", "variant_id", vid))))
        e2 = lab.create(db, ACC, "post_time", {"A": "18:30", "B": "21:00"}, "h", "bill", outcome="reach")
        vid2 = _drafts(db, ACC, 1)[0]
        lab.assign(db, e2["experiment_id"])
        self.assertIsNone(ap.in_copy_test(db, vid2))  # a timing arm doesn't change the words


class PageTests(unittest.TestCase):
    def test_page_shows_running_concluded_and_the_auto_switch(self):
        from fastapi.testclient import TestClient
        from pln_agent.web import app as web
        db, s = make(packs=True)
        web._db, web.settings = db, s
        _drafts(db, ACC, 4)
        run = lab.create(db, ACC, "caption", {"A": "question", "B": "statement"}, "questions keep the comments coming", "bill")
        done = lab.create(db, ACC, "post_time", {"A": "18:30", "B": "21:00"}, "the later slot reaches more", "bill", outcome="reach")
        lab.feed(db, done, ROW, "reach")
        db.update("experiments", "experiment_id", done["experiment_id"], {"status": "concluded"})
        c = TestClient(web.app)
        r = c.get("/experiments")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Running", r.text)
        self.assertIn("questions keep the comments coming", r.text)
        self.assertIn(" drafts", r.text)  # arm counts
        self.assertIn("Winner: 21:00", r.text)
        self.assertIn("slot moved to 21:00", r.text)
        self.assertIn("Turn auto-run off", r.text)
        self.assertNotIn(run["experiment_id"] + "</", r.text)
        r = c.post("/experiments/auto", data={"on": "0", "actor": "bill"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertFalse(lab.auto_on(db))
        self.assertIn("Turn auto-run on", c.get("/experiments").text)


if __name__ == "__main__":
    unittest.main()
