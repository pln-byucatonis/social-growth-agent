"""Auto-clipper (pln_agent/clipper.py): long-form masters become ranked 9:16 clips, then drafts."""
import inspect
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from pln_agent import clipper, episode_inbox, media_inbox, team, team_tasks
from pln_agent.ingest import parse_scene_times
from pln_agent.rights import evaluate
from tests.helpers import ROOT, make

HAS_FFMPEG = bool(shutil.which("ffmpeg"))
SAMPLE = str(ROOT / "sample_media" / "inbox" / "carjitsu_sample_001.mp4")
POL = clipper.policy()

AMETADATA = """frame:0    pts:0       pts_time:0
lavfi.r128.M=-120.691
frame:1    pts:4410    pts_time:0.1
lavfi.r128.M=-inf
frame:2    pts:8820    pts_time:12.3
lavfi.r128.M=-21.771
"""
EBUR_LOG = """[Parsed_ebur128_0 @ 0x5600] t: 0.4        TARGET:-23 LUFS    M: -25.3 S:-120.7     I: -25.3 LUFS       LRA:   0.0 LU
[Parsed_ebur128_0 @ 0x5600] t: 0.5        TARGET:-23 LUFS    M:-120.7 S:-120.7     I: -25.3 LUFS       LRA:   0.0 LU
[Parsed_ebur128_0 @ 0x5600] t: 61.2       TARGET:-23 LUFS    M: -9.8 S:-14.0     I: -20.1 LUFS       LRA:   3.0 LU
[Parsed_ebur128_0 @ 0x5600] t: 61.3       TARGET:-23 LUFS    M: -inf S:-14.0     I: -20.1 LUFS       LRA:   3.0 LU
"""
SHOWINFO = """[Parsed_showinfo_1 @ 0x1] n:   0 pts:  76800 pts_time:5.12    duration:512 fmt:yuv420p
[Parsed_showinfo_1 @ 0x1] n:   1 pts: 153600 pts_time:10.24   duration:512 fmt:yuv420p"""


def loud_curve(duration, peaks, base=-30.0, top=-12.0):
    """Ten readings a second at `base`, with crowd roars of `top` LUFS lasting 4 s at each peak."""
    out = []
    for i in range(int(duration * 10)):
        t = i / 10
        out.append((t, top if any(p <= t < p + 4 for p in peaks) else base))
    return out


def survey_all_readable(db, brand, src, cands):
    return [{**c, "readable": True, "strength": 8, "payoff_t": c["start"] + 6, "clear_frame": c["start"] + 6,
             "what": f"the finish at {c['start']:.0f}s", "wrong_sport": False} for c in cands]


class SignalTests(unittest.TestCase):
    def test_parse_loudness_both_formats(self):
        self.assertEqual(clipper.parse_loudness(AMETADATA), [(0.0, -120.691), (12.3, -21.771)])
        self.assertEqual(clipper.parse_loudness(EBUR_LOG), [(0.4, -25.3), (0.5, -120.7), (61.2, -9.8)])
        self.assertEqual(clipper.parse_loudness("garbage"), [])

    def test_parse_scene_times(self):
        self.assertEqual(parse_scene_times(SHOWINFO), [5.12, 10.24])

    def test_keywords_use_taxonomy_and_clipper_terms(self):
        hits = clipper.keyword_hits("putt_tour", [{"start": 10, "end": 12, "text": "HOLE IN ONE! Unbelievable!"},
                                                  {"start": 20, "end": 22, "text": "lining it up"}], POL)
        self.assertEqual(len(hits), 1)
        self.assertGreaterEqual(hits[0]["weight"], 0.9)
        cj = clipper.keyword_hits("carjitsu", [{"start": 1, "end": 2, "text": "and he taps out in the back seat"}], POL)
        self.assertTrue(cj and cj[0]["weight"] >= 0.9)

    def test_windows_are_peaks_with_lead_in_and_never_overlap(self):
        dur = 600.0
        cv = clipper.curves(dur, loud_curve(dur, [100, 300, 302, 450]), [298.0, 299.0, 301.0, 303.0], [
            {"start": 449, "end": 451, "weight": 0.95, "label": "ace", "matched": "ace", "content_type": "highlight"}], POL)
        wins = clipper.windows(dur, cv, POL)
        self.assertGreaterEqual(len(wins), 3)
        spans = sorted((w["start"], w["end"]) for w in wins)
        for (a0, a1), (b0, b1) in zip(spans, spans[1:]):
            self.assertLessEqual(a1, b0)  # no overlaps
        for w in wins:
            self.assertGreaterEqual(w["end"] - w["start"], POL["window"]["min_s"])
            self.assertLessEqual(w["end"] - w["start"], POL["window"]["max_s"] + 0.01)
            self.assertTrue(w["start"] <= w["peak"] <= w["end"])
        best = wins[0]
        self.assertTrue(440 <= best["peak"] <= 456, best)  # loud + an "ace" on the mic beats loud alone
        self.assertGreaterEqual(best["peak"] - best["start"], 5)  # a lead-in before the payoff
        # a window already cut (or turned down) is never suggested again
        again = clipper.windows(dur, cv, POL, taken=[(best["start"], best["end"])])
        self.assertFalse(any(w["start"] < best["end"] and best["start"] < w["end"] for w in again))

    def test_silent_master_still_gets_windows_for_the_vision_pass(self):
        cv = clipper.curves(120.0, [], [], [], POL)
        wins = clipper.windows(120.0, cv, POL)
        self.assertTrue(wins)
        spans = sorted((w["start"], w["end"]) for w in wins)
        self.assertTrue(all(a1 <= b0 for (_, a1), (b0, _) in zip(spans, spans[1:])))

    def test_score_blend_vision_and_safety(self):
        dur = 200.0
        cv = clipper.curves(dur, loud_curve(dur, [50]), [], [], POL)
        w = clipper.windows(dur, cv, POL)[0]
        base, _ = clipper.score(None, "carjitsu", w, cv, [], None, [], POL)
        good, d = clipper.score(None, "carjitsu", w, cv, [], {"readable": True, "strength": 9}, [], POL)
        poor, _ = clipper.score(None, "carjitsu", w, cv, [], {"readable": False, "strength": 9}, [], POL)
        wrong, _ = clipper.score(None, "carjitsu", w, cv, [], {"readable": True, "strength": 9, "wrong_sport": True}, [], POL)
        self.assertGreater(good, poor)
        self.assertGreater(good, wrong)
        self.assertTrue(0 <= poor <= 100 and 0 <= base <= 100)
        self.assertEqual(set(d["parts"]), set(POL["weights"]))
        ko = [{"start": w["start"], "end": w["end"], "weight": 0.9, "label": "finish", "matched": "knocked out", "content_type": "highlight"}]
        hurt, dh = clipper.score(None, "carjitsu", w, cv, ko, {"readable": True, "strength": 9}, [], POL)
        self.assertTrue(dh["notes"])  # injury-adjacent: ranked down, never the hook


def withhold_names(case):
    """The production identity policy: unverified names are withheld from copy instead of blocking the clip."""
    old = os.environ.get("PLN_IDENTITY_POLICY")
    os.environ["PLN_IDENTITY_POLICY"] = "withhold_names"
    case.addCleanup(lambda: os.environ.pop("PLN_IDENTITY_POLICY", None) if old is None else os.environ.__setitem__("PLN_IDENTITY_POLICY", old))


def no_model(system, messages, max_tokens):
    raise AssertionError("a test reached the real model")


class MasterTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make(packs=False)
        withhold_names(self)

    def add(self, **rights):
        return clipper.register(self.db, SAMPLE, "carjitsu", "CarJitsu Fall Card", "2026-10-18",
                                rights or {"pln_owned": True}, "Kenny Fernandez", actor="ops@example.com")

    def analyse(self, m, dur=600.0, peaks=(100, 300, 450), survey=survey_all_readable):
        return clipper.analyse(self.db, m["master_id"], resolve=lambda p: p, probe_fn=lambda s: dur,
                               loud_fn=lambda s: loud_curve(dur, list(peaks)), scene_fn=lambda s: [], survey_fn=survey)

    def test_register_is_idempotent_and_master_is_never_drafted_whole(self):
        from pln_agent.worker import plan_new_clear_assets
        m = self.add()
        self.assertEqual(self.add()["master_id"], m["master_id"])
        a = self.db.get("assets", "asset_id", m["asset_id"])
        self.assertTrue(clipper.is_master(a))
        self.assertTrue(evaluate(a).ok, evaluate(a).blockers)
        plan_new_clear_assets(self.db, self.s, limit=100)
        self.assertFalse(self.db.all("variants", "asset_id=?", [m["asset_id"]]))
        with self.assertRaises(clipper.ClipperError):
            clipper.register(self.db, "/no/such/file.mp4", "carjitsu")

    def test_analyse_ranks_persists_and_queues_the_best(self):
        m = self.add()
        r = self.analyse(m)
        cands = self.db.all("clip_candidates", "master_id=?", [m["master_id"]], order="score DESC")
        self.assertEqual(r["candidates"], len(cands))
        self.assertGreaterEqual(len(cands), 3)
        self.assertTrue(all(0 <= c["score"] <= 100 for c in cands))
        spans = sorted((c["start_s"], c["end_s"]) for c in cands)
        self.assertTrue(all(a1 <= b0 for (_, a1), (b0, _) in zip(spans, spans[1:])))
        queued = [c for c in cands if c["status"] == "queued"]
        self.assertTrue(1 <= len(queued) <= POL["cut_top"])
        self.assertTrue(all(c["score"] >= POL["min_score_to_cut"] for c in queued))
        top = cands[0]
        self.assertTrue(top["start_s"] <= top["payoff_s"] <= top["end_s"])
        self.assertTrue(top["what"].startswith("the finish"))
        self.assertIn("vision", top["signals"])
        mm = self.db.get("clip_masters", "master_id", m["master_id"])
        self.assertEqual(mm["status"], "done")
        self.assertTrue(clipper.pending(self.db))  # queued cuts wait for the runner

    def test_blocked_master_gets_candidates_but_no_cuts(self):
        m = self.add(pln_owned=False)
        self.analyse(m)
        cands = self.db.all("clip_candidates", "master_id=?", [m["master_id"]])
        self.assertTrue(cands)
        self.assertFalse([c for c in cands if c["status"] != "candidate"])
        self.assertIn("rights blocked", self.db.get("clip_masters", "master_id", m["master_id"])["stats"]["note"])
        with self.assertRaises(clipper.ClipperError):
            clipper.promote(self.db, cands[0]["candidate_id"], "ops@example.com")

    def test_without_vision_nothing_is_auto_cut(self):
        m = self.add()

        def broken(*a):
            raise RuntimeError("throttled")
        r = self.analyse(m, survey=broken)
        self.assertIn("skipped", r["vision"])
        self.assertEqual(r["queued"], [])
        self.assertTrue(self.db.all("clip_candidates", "master_id=?", [m["master_id"]]))

    def test_rerun_keeps_decisions_and_never_overlaps_them(self):
        m = self.add()
        self.analyse(m)
        rej = self.db.all("clip_candidates", "master_id=?", [m["master_id"]], order="score")[0]
        clipper.reject(self.db, rej["candidate_id"], "ops@example.com")
        clipper.rerun(self.db, m["master_id"], "ops@example.com")
        self.assertEqual(self.db.get("clip_masters", "master_id", m["master_id"])["status"], "pending")
        self.analyse(m)
        self.assertEqual(self.db.get("clip_candidates", "candidate_id", rej["candidate_id"])["status"], "rejected")
        others = [c for c in self.db.all("clip_candidates", "master_id=?", [m["master_id"]]) if c["candidate_id"] != rej["candidate_id"]]
        self.assertFalse(any(c["start_s"] < rej["end_s"] and rej["start_s"] < c["end_s"] for c in others))

    def test_failures_mark_the_master_failed_and_never_raise(self):
        m = self.add()

        def boom(src):
            raise RuntimeError("ffprobe exploded")
        out = clipper.run_pending(self.db, self.s, None, resolve=lambda p: p, probe_fn=boom)
        self.assertEqual(out[0]["status"], "failed")
        mm = self.db.get("clip_masters", "master_id", m["master_id"])
        self.assertEqual(mm["status"], "failed")
        self.assertIn("ffprobe exploded", mm["error"])

    def test_rights_inheritance_and_moments(self):
        m = self.add(license="Event licence 2026", owner="Venue Co", territory=["US"], music_cleared=False)
        ma = self.db.get("assets", "asset_id", m["asset_id"])
        c = {"candidate_id": "cc-x-1", "start_s": 100.0, "end_s": 120.0, "payoff_s": 110.0, "score": 80.0, "what": "He taps",
             "signals": {"keywords": ["submission"]}}
        ma = {**ma, "transcript": [{"start": 95.0, "end": 102.0, "text": "here it comes"}, {"start": 200.0, "end": 201.0, "text": "later"}]}
        row = clipper.child_asset_row(m, ma, c, "s3://b/k.mp4", {"duration": 20.0, "width": 1080, "height": 1920, "has_audio": True})
        self.assertEqual(row["parent_asset_id"], m["asset_id"])
        for k in ("brand_id", "owner", "license", "territory", "rights_verified", "music_cleared", "event_name"):
            self.assertEqual(row[k], ma[k], k)
        self.assertEqual(row["event_date"], "2026-10-18")
        self.assertEqual(row["people"][0]["name"], "Kenny Fernandez")
        self.assertFalse(row["people"][0]["verified"])
        self.assertFalse(row["people_verified"])
        self.assertTrue(row["provenance"].startswith("clipper"))
        payoff = next(x for x in row["moments"] if "t" in x)
        self.assertEqual((payoff["t"], payoff["intensity"], payoff["what"]), (10.0, 0.8, "He taps"))
        self.assertEqual(row["transcript"], [{"start": 0.0, "end": 2.0, "text": "here it comes"}])
        self.assertIn("music/sound not cleared", " ".join(evaluate(row).blockers))  # the master's gaps come along


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
class SampleMediaTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make(packs=False)
        self.old = team._llm
        team._llm = no_model

    def tearDown(self):
        team._llm = self.old

    def test_real_signals_and_vision_survey_on_sample(self):
        """ffmpeg reads the sample's loudness and scene cuts; the vision model (mocked) looks at frames."""
        loud = clipper.loudness(SAMPLE)
        self.assertGreater(len(loud), 100)
        looked = []

        def model(system, messages, max_tokens):
            imgs = sum(1 for x in messages[0]["content"] if x.get("type") == "image")
            looked.append(imgs)
            return json.dumps({"candidates": [{"c": i, "readable": True, "clear_frame": 12, "strength": 8, "payoff_t": 12,
                                               "what": "the reversal in the back seat"} for i in range(1, imgs + 1)]})
        team._llm = model
        m = clipper.register(self.db, SAMPLE, "carjitsu", "CarJitsu Fall Card", None, {"pln_owned": True})
        r = clipper.analyse(self.db, m["master_id"])
        self.assertEqual(len(looked), 1)
        self.assertGreater(r["candidates"], 0)
        self.assertAlmostEqual(r["duration_s"], 30.1, delta=0.5)
        self.assertIn("looked at", r["vision"])

    def test_cut_makes_a_vertical_child_asset_and_drafts_it(self):
        m = clipper.register(self.db, SAMPLE, "carjitsu", "CarJitsu Fall Card", "2026-10-18", {"pln_owned": True})
        cid = "cc-sample-8000"
        self.db.insert("clip_candidates", {"candidate_id": cid, "master_id": m["master_id"], "start_s": 8.0, "end_s": 17.0,
                                           "payoff_s": 11.0, "signals": {"keywords": []}, "score": 72.0, "what": "He flips the position",
                                           "status": "queued", "asset_id": "", "created_at": "", "updated_at": ""})
        self.db.update("clip_masters", "master_id", m["master_id"], {"status": "done"})
        drafted = []
        out = clipper.run_pending(self.db, self.s, None, draft_fn=lambda aid: drafted.append(aid) or {"pack_id": "p1"})
        self.assertEqual([o["status"] for o in out], ["promoted"], out)
        c = self.db.get("clip_candidates", "candidate_id", cid)
        a = self.db.get("assets", "asset_id", c["asset_id"])
        self.assertEqual(drafted, [a["asset_id"]])
        self.assertEqual((a["width"], a["height"]), (1080, 1920))
        self.assertAlmostEqual(a["duration_s"], 9.0, delta=0.6)
        self.assertTrue(Path(a["media_path"]).exists())
        self.assertTrue(Path(c["thumb_path"]).exists())
        self.assertEqual(a["parent_asset_id"], m["asset_id"])
        self.assertTrue(evaluate(a).ok, evaluate(a).blockers)
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0",
                                a["media_path"]], capture_output=True, text=True).stdout.strip()
        self.assertEqual(probe, "1080,1920")

    def test_cut_into_the_real_drafting_pipeline(self):
        m = clipper.register(self.db, SAMPLE, "carjitsu", "CarJitsu Fall Card", "2026-10-18", {"pln_owned": True})
        self.db.insert("clip_candidates", {"candidate_id": "cc-s-2", "master_id": m["master_id"], "start_s": 2.0, "end_s": 14.0,
                                           "payoff_s": 11.0, "signals": {}, "score": 80.0, "what": "He reverses from the bottom",
                                           "status": "queued", "asset_id": "", "created_at": "", "updated_at": ""})
        r = clipper.cut(self.db, "cc-s-2", self.s, None, crop_fn=lambda src, segs: (0.5, "centre"))  # the real generate_pack
        self.assertEqual(r["status"], "promoted")
        self.assertTrue(self.db.all("variants", "asset_id=?", [r["asset_id"]]))


class MasterDownloadTests(unittest.TestCase):
    """An S3 master is read once: downloaded to a temp file that every pass reads, then deleted. URL mode is the fallback."""

    def setUp(self):
        import functools
        import http.server
        import threading
        self.db, self.s = make(packs=False)
        self.gets = []
        gets = self.gets

        class Handler(http.server.SimpleHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                gets.append(self.path)
                try:
                    super().do_GET()
                except (BrokenPipeError, ConnectionResetError):  # the client hung up at the cap
                    pass

            def log_message(self, *a):
                pass

        handler = functools.partial(Handler, directory=str(Path(SAMPLE).parent))
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/{Path(SAMPLE).name}?X-Amz-Signature=abc"
        self.m = clipper.register(self.db, "s3://bucket/PLNstudio/carjitsu_master.mp4", "carjitsu", "CarJitsu Fall Card", None,
                                  {"pln_owned": True})

    def run_analyse(self, **kw):
        seen = []

        def note(name, fn):
            def f(src, *a):
                seen.append((name, src, Path(src).exists() if not clipper._is_url(src) else None))
                return fn(src, *a)
            return f
        r = clipper.analyse(self.db, self.m["master_id"], resolve=lambda p: self.url,
                            probe_fn=note("probe", clipper.duration_of), loud_fn=note("loud", clipper.loudness),
                            scene_fn=note("scene", lambda s: clipper.scenes(s, POL)),
                            survey_fn=lambda db, b, src, c: (seen.append(("survey", src, None)), survey_all_readable(db, b, src, c))[1],
                            **kw)
        return r, seen

    @unittest.skipUnless(HAS_FFMPEG, "needs ffmpeg")
    def test_url_master_downloads_once_and_every_pass_reads_the_local_copy(self):
        r, seen = self.run_analyse()
        self.assertEqual(len(self.gets), 1, "one read of the master over the network")
        srcs = {src for _, src, _ in seen}
        self.assertEqual(len(srcs), 1, seen)
        local = srcs.pop()
        self.assertFalse(clipper._is_url(local))
        self.assertTrue(all(exists for _, _, exists in seen if exists is not None))
        self.assertEqual([n for n, *_ in seen], ["probe", "loud", "scene", "survey"])
        self.assertFalse(Path(local).exists(), "the temp copy is removed afterwards")
        self.assertFalse(Path(local).parent.exists())
        self.assertEqual(r["read_from"], "local copy")
        self.assertAlmostEqual(r["duration_s"], 30.1, delta=0.5)
        self.assertGreater(r["loudness_points"], 100)
        self.assertGreater(r["candidates"], 0)

    @unittest.skipUnless(HAS_FFMPEG, "needs ffmpeg")
    def test_over_the_cap_falls_back_to_reading_the_url(self):
        from unittest import mock
        with mock.patch.object(clipper, "policy", lambda: {**POL, "master_download_max_gb": 0.000001}):
            r, seen = self.run_analyse()
        self.assertEqual({src for _, src, _ in seen}, {self.url})
        self.assertTrue(r["read_from"].startswith("url (download failed"), r["read_from"])
        self.assertIn("download cap", r["read_from"])
        self.assertAlmostEqual(r["duration_s"], 30.1, delta=0.5)

    def test_temp_copy_is_removed_when_a_pass_fails(self):
        made = []

        def fetch(url, cap, dest):
            p = Path(__import__("tempfile").mkdtemp(prefix="pln-master-test-")) / "master"
            p.write_bytes(b"x")
            made.append(p)
            return p

        def boom(src):
            raise RuntimeError("probe exploded")
        with self.assertRaises(RuntimeError):
            clipper.analyse(self.db, self.m["master_id"], resolve=lambda p: self.url, fetch=fetch, probe_fn=boom)
        self.assertFalse(made[0].parent.exists())

    def test_download_stops_at_the_cap_without_content_length_and_leaves_nothing(self):
        import io
        import tempfile

        class Resp(io.BytesIO):
            headers: dict = {}

        dest = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, dest, True)
        with self.assertRaises(clipper.ClipperError):
            clipper.download_master("http://x/m.mp4", 10, dest, opener=lambda u, timeout: Resp(b"y" * (clipper.DOWNLOAD_CHUNK + 1)))
        self.assertEqual(os.listdir(dest), [])
        p = clipper.download_master("http://x/m.mp4", 100, dest, opener=lambda u, timeout: Resp(b"z" * 50))
        self.assertEqual(p.read_bytes(), b"z" * 50)

    def test_local_masters_are_read_in_place(self):
        src, tmp, note = clipper._local_copy(SAMPLE, POL)
        self.assertEqual((src, tmp, note), (SAMPLE, None, ""))


class InboxAndRunnerTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make(packs=False)

    def test_media_inbox_master_sidecar_registers_a_master(self):
        P = "social-agent/media/inbox/"
        side = {"version": 1, "source": "dam", "source_id": "full-1", "brand": "slapfight", "title": "SlapFIGHT 12 full show",
                "kind": "master", "duration_s": 5400.0, "event_name": "SlapFIGHT 12", "event_date": "2026-11-20",
                "people": [{"name": "Da Crazy Hawaiian", "verified": True}],
                "rights": {"pln_owned": True}, "sent_by": "ops@example.com"}
        short = {**side, "source_id": "clip-2", "kind": "", "duration_s": 14.0}
        files = {P + "dam/full-1.mp4": b"", P + "dam/full-1.json": json.dumps(side).encode(),
                 P + "dam/clip-2.mp4": b"", P + "dam/clip-2.json": json.dumps(short).encode()}
        r = media_inbox.import_inbox(self.db, bucket="b", lister=lambda b, p: list(files), reader=lambda b, k: files[k])
        self.assertEqual(r["masters"], ["in-dam-full-1"])
        ms = self.db.all("clip_masters")
        self.assertEqual(len(ms), 1)
        self.assertEqual((ms[0]["path"], ms[0]["brand_id"], ms[0]["event_name"]), ("s3://b/" + P + "dam/full-1.mp4", "slapfight", "SlapFIGHT 12"))
        self.assertTrue(clipper.is_master(self.db.get("assets", "asset_id", "in-dam-full-1")))
        self.assertFalse(clipper.is_master(self.db.get("assets", "asset_id", "in-dam-clip-2")))
        self.assertTrue(clipper.rights_for(self.db, ms[0]).ok)

    def test_episode_sidecar_with_master_path_registers_once(self):
        from tests.test_episode_inbox import SIDE
        P = "social-agent/episodes/inbox/x/"
        with_master = {**SIDE, "media": {**SIDE["media"], "master": "masters/CarJitsu_20_full.mp4"}}
        files = {P + "a.json": with_master, P + "b.json": {**with_master, "id": "ep-carjitsu-20-h2"}, P + "c.json": {**SIDE, "id": "ep-x-3"}}
        r = episode_inbox.import_inbox(self.db, bucket="b", lister=lambda b, p: [k for k in files if k.startswith(p)],
                                       reader=lambda b, k: json.dumps(files[k]).encode())
        self.assertEqual(len(r["added"]), 3)  # the pre-cut verticals still come in as before
        ms = self.db.all("clip_masters")
        self.assertEqual([m["path"] for m in ms], ["s3://b/masters/CarJitsu_20_full.mp4"])
        self.assertEqual(ms[0]["source"], "episode-inbox")
        self.assertTrue(clipper.rights_for(self.db, ms[0]).ok)
        self.assertEqual(clipper.episode_master_path(SIDE, "b", {}), "")  # a bare master key without a configured bucket
        self.assertEqual(clipper.episode_master_path(SIDE, "b", {"episode_master_bucket": "vod"}),
                         "s3://vod/PLNstudio/CarJitsu_20_11.17.26_final.mp4")

    def test_runner_wiring(self):
        self.assertFalse(clipper.pending(self.db))
        before = team_tasks.needs_compute(self.db)
        clipper.register(self.db, SAMPLE, "carjitsu", "CJ", None, {"pln_owned": True})
        self.assertTrue(clipper.pending(self.db))
        self.assertTrue(team_tasks.needs_compute(self.db))
        self.assertIn("clipper.run_pending", inspect.getsource(team_tasks.run_runner))
        self.assertIn("clipper_pending", inspect.getsource(team_tasks.needs_compute))
        del before


class PageTests(unittest.TestCase):
    def test_page_and_actions(self):
        from fastapi.testclient import TestClient
        from pln_agent.web import app as web
        withhold_names(self)
        db, s = make(packs=False)
        web._db, web.settings = db, s
        t = TestClient(web.app)
        self.assertIn("No masters yet", t.get("/clipper").text)
        r = t.post("/clipper/add", data={"path": SAMPLE, "brand": "carjitsu", "event_name": "CarJitsu Fall Card",
                                         "event_date": "2026-10-18", "pln_owned": "1", "actor": "Ana"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        m = db.all("clip_masters")[0]
        self.assertEqual(m["created_by"], "Ana")
        clipper.analyse(db, m["master_id"], resolve=lambda p: p, probe_fn=lambda s: 600.0,
                        loud_fn=lambda s: loud_curve(600.0, [100, 300]), scene_fn=lambda s: [],
                        survey_fn=lambda *a: [{**x, "readable": False, "strength": 4} for x in survey_all_readable(*a)])
        page = t.get(f"/clipper?master={m['master_id']}").text
        self.assertIn("CarJitsu Fall Card", page)
        self.assertIn("Promote", page)
        self.assertIn("the finish at", page)
        open_ = db.all("clip_candidates", "status='candidate'")
        r = t.post(f"/clipper/candidate/{open_[0]['candidate_id']}/reject", data={"master": m["master_id"], "actor": "Ana"},
                   follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(db.get("clip_candidates", "candidate_id", open_[0]["candidate_id"])["status"], "rejected")
        t.post(f"/clipper/candidate/{open_[0]['candidate_id']}/promote", data={"master": m["master_id"], "actor": "Ana"})
        self.assertEqual(db.get("clip_candidates", "candidate_id", open_[0]["candidate_id"])["status"], "queued")
        t.post(f"/clipper/{m['master_id']}/rerun", data={"actor": "Ana"})
        self.assertEqual(db.get("clip_masters", "master_id", m["master_id"])["status"], "pending")
        bad = t.post("/clipper/add", data={"path": "/nope.mp4", "brand": "carjitsu", "actor": "Ana"}, follow_redirects=False)
        self.assertIn("err=", bad.headers["location"])
        self.assertIn("/clipper", t.get("/clipper").text)  # nav entry


if __name__ == "__main__":
    unittest.main()
