"""Branded end cards: ~1.5 s in the brand's colours after the render, only when the platform's limit leaves room."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pln_agent import endcards
from pln_agent.config import CONFIG_DIR
from tests.helpers import CJ, make

HAS_FFMPEG = bool(shutil.which("ffmpeg"))
VID = f"{CJ}:carjitsu.instagram.carjitsu_championship"


class EndcardEnv(unittest.TestCase):
    def setUp(self):
        old = os.environ.pop("PLN_ENDCARDS_DISABLED", None)
        if old is not None:
            self.addCleanup(os.environ.__setitem__, "PLN_ENDCARDS_DISABLED", old)


class KitTests(EndcardEnv):
    def test_every_brand_has_a_kit(self):
        brands = {b["brand_id"] for b in json.loads((CONFIG_DIR / "brands.json").read_text())["brands"]}
        kits = endcards.kits()["brands"]
        self.assertEqual(set(kits), brands)
        for k in kits.values():
            for f in ("primary", "secondary", "text", "cta", "enabled", "logo_key"):
                self.assertIn(f, k)
            self.assertRegex(k["primary"], r"^#[0-9A-Fa-f]{6}$")
        self.assertEqual(endcards.kit_for("carjitsu")["name"], "CarJitsu Championship")
        self.assertEqual(endcards.kit_for("nope")["cta"], "Follow for more")  # defaults

    def test_plan_rules(self):
        db, _ = make(packs=False)
        v = {"brand_id": "carjitsu"}
        self.assertIsNotNone(endcards.plan(db, v, 20.0, 35, "/f.ttf")[0])
        self.assertIsNotNone(endcards.plan(db, v, 20.0, None, "/f.ttf")[0])  # no limit known
        kit, why = endcards.plan(db, v, 34.0, 35, "/f.ttf")
        self.assertIsNone(kit)
        self.assertIn("no room", why)
        self.assertIn("font", endcards.plan(db, v, 10.0, 35, None)[1])
        with mock.patch.object(endcards, "kits", lambda: {"defaults": {}, "brands": {"carjitsu": {"enabled": False}}}):
            self.assertIn("this brand", endcards.plan(db, v, 10.0, 35, "/f.ttf")[1])
        db.kv_set(endcards.SWITCH, "0", "t")
        self.assertIn("switched off", endcards.plan(db, v, 10.0, 35, "/f.ttf")[1])
        os.environ["PLN_ENDCARDS_DISABLED"] = "1"
        self.addCleanup(os.environ.pop, "PLN_ENDCARDS_DISABLED")
        db.kv_set(endcards.SWITCH, "1", "t")
        self.assertFalse(endcards.switched_on(db))


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
class RenderTests(EndcardEnv):
    def _db(self):
        db, s = make()
        v = db.get("variants", "variant_id", VID)
        t = dict(v.get("treatment") or {})
        t["edit_fx"] = {"replay": False, "punch_in": False, "sfx": False, "music": False}  # length = the edit
        db.update("variants", "variant_id", VID, {"treatment": t})
        return db, s, sum(x["source_out"] - x["source_in"] for x in v["edl"]["segments"])

    def test_end_card_added_with_logo(self):
        from pln_agent.media import probe_output, render_variant
        db, s, edit = self._db()
        logo = Path(tempfile.mkdtemp()) / "logo.png"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=200x100",
                        "-frames:v", "1", str(logo)], check=True)
        kit = {"defaults": {}, "brands": {"carjitsu": {"primary": "#112233", "secondary": "#E10600", "text": "#FFFFFF",
                                                        "logo_key": str(logo), "cta": "Follow CarJitsu", "enabled": True}}}
        with mock.patch.object(endcards, "kits", lambda: kit):
            r = render_variant(db, VID, s)
        self.assertEqual(r["status"], "rendered", r["detail"])
        self.assertIn("branded end card", r["detail"])
        p = probe_output(r["path"])
        self.assertAlmostEqual(p["duration_s"], edit + 1.5, delta=0.4)
        self.assertEqual((p["width"], p["height"]), (1080, 1920))
        self.assertTrue(p["has_audio"])
        v = db.get("variants", "variant_id", VID)
        self.assertTrue(v["treatment"]["end_card"]["added"])
        self.assertTrue(v["treatment"]["end_card"]["logo"])
        self.assertTrue(v["render_qc"]["end_card"]["added"])
        # the last frame is the brand's colour (#112233), not footage
        frame = Path(r["dir"]) / "last.png"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-sseof", "-0.2", "-i", r["path"], "-vf",
                        "crop=20:20:10:10,scale=1:1", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", str(frame)], check=True)
        rgb = frame.read_bytes()[:3]
        self.assertTrue(all(abs(a - b) < 20 for a, b in zip(rgb, (0x11, 0x22, 0x33))), rgb)

    def test_skipped_when_switched_off_or_no_room(self):
        from pln_agent.media import probe_output, render_variant
        db, s, edit = self._db()
        db.kv_set(endcards.SWITCH, "0", "t")
        r = render_variant(db, VID, s)
        self.assertEqual(r["status"], "rendered", r["detail"])
        self.assertAlmostEqual(probe_output(r["path"])["duration_s"], edit, delta=0.4)
        self.assertFalse(db.get("variants", "variant_id", VID)["treatment"]["end_card"]["added"])
        db.kv_set(endcards.SWITCH, "1", "t")
        v = db.get("variants", "variant_id", VID)
        val = dict(v["validation"])
        val["spec"] = {**val["spec"], "max_s": edit + 1.0}  # under the 1.5 s an end card needs
        db.update("variants", "variant_id", VID, {"validation": val})
        render_variant(db, VID, s)
        ec = db.get("variants", "variant_id", VID)["treatment"]["end_card"]
        self.assertFalse(ec["added"])
        self.assertIn("no room", ec["why"])


if __name__ == "__main__":
    unittest.main()
