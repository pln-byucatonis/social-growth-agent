"""Controls registry + page: every switch in one place, every change logged with old/new."""
import unittest

from fastapi.testclient import TestClient

from pln_agent import autopilot, controls, growth_lab, platforms, team_params
from pln_agent.workflow import kill_switch_on
from tests.helpers import make

KNOWN = ["kill_switch", "autopilot:on", "endcards:on", "experiments:auto", "community:frequent_at",
         "platform:ready:tiktok", "platform:ready:youtube", "platform:ready:x", "platform:ready:linkedin",
         "team:param:growth_lab:auto_global_cap", "team:param:publishing:exploration_slot",
         "PLN_DRY_RUN", "PLN_PUBLISHING_ENABLED"]


def _log(db, key):
    return controls.changes(db, key)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make(packs=False)

    def test_registry_covers_known_keys_and_groups(self):
        keys = {c.key for c in controls.registry(self.db, self.s)}
        for k in KNOWN:
            self.assertIn(k, keys)
        for c in controls.registry(self.db, self.s):
            self.assertIn(c.group, controls.GROUPS, c.key)
            self.assertIn(c.type, ("bool", "int", "float", "text"))
            self.assertTrue(c.description)
        self.assertFalse(controls.find("PLN_DRY_RUN").editable)
        self.assertTrue(controls.get(self.db, "PLN_DRY_RUN", self.s))  # helpers run dry
        with self.assertRaises(controls.ControlError):
            controls.set(self.db, "PLN_DRY_RUN", False, "ops", settings=self.s)
        with self.assertRaises(controls.ControlError):
            controls.find("nope")

    def test_lane_entries_are_dynamic(self):
        lane = "carjitsu.instagram.carjitsu|reel"
        controls.set(self.db, autopilot.LANE + lane, True, "ops")
        self.assertTrue(autopilot.lane_on(self.db, lane))
        self.assertIn(autopilot.LANE + lane, {c.key for c in controls.registry(self.db)})

    def test_writes_go_through_feature_accessors_and_log_old_new(self):
        controls.set(self.db, "kill_switch", True, "bill", "drill")
        self.assertTrue(kill_switch_on(self.db))
        row = _log(self.db, "kill_switch")[0]
        self.assertEqual((row["actor"], row["detail"]["old"], row["detail"]["new"], row["detail"]["reason"]),
                         ("bill", False, True, "drill"))
        self.assertTrue(row["at"])

        controls.set(self.db, "platform:ready:x", "1", "ann")
        self.assertTrue(platforms.is_ready(self.db, "x"))
        controls.set(self.db, "experiments:auto", "0", "ann")
        self.assertFalse(growth_lab.auto_on(self.db))
        controls.set(self.db, "endcards:on", False, "ann")
        self.assertEqual(self.db.kv_get("endcards:on"), "0")

        k = "team:param:growth_lab:auto_global_cap"
        controls.set(self.db, k, "3", "ann")
        self.assertEqual(team_params.get(self.db, "growth_lab", "auto_global_cap", 6), 3)
        self.assertEqual(_log(self.db, k)[0]["detail"], {"old": 6, "new": 3, "label": controls.find(k).label})
        with self.assertRaises(ValueError):
            controls.set(self.db, k, "999", "ann")  # outside the team param range
        controls.reset(self.db, k, "ann")
        self.assertEqual(team_params.get(self.db, "growth_lab", "auto_global_cap", 6), 6)
        self.assertEqual(_log(self.db, k)[0]["detail"]["new"], 6)

        n = len(_log(self.db, "platform:ready:x"))
        controls.set(self.db, "platform:ready:x", True, "ann")  # unchanged: no extra row
        self.assertEqual(len(_log(self.db, "platform:ready:x")), n)
        with self.assertRaises(controls.ControlError):
            controls.set(self.db, "autopilot:on", True, "  ")

    def test_overview_groups(self):
        controls.set(self.db, "autopilot:on", True, "ops")
        groups = {g["group"]: g["rows"] for g in controls.overview(self.db, self.s)}
        for g in ("Safety", "Publishing", "Autopilot", "Platforms", "Content", "Community", "Experiments"):
            self.assertIn(g, groups)
        ap = next(r for r in groups["Autopilot"] if r["key"] == "autopilot:on")
        self.assertTrue(ap["value"])
        self.assertEqual(ap["changed"]["by"], "ops")


class PageTests(unittest.TestCase):
    def setUp(self):
        from pln_agent.web import app as web
        self.db, _ = make(packs=False)
        self.web = web
        web._db = self.db
        self.c = TestClient(web.app)
        self._key = web.settings.agent_api_key

    def tearDown(self):
        self.web.settings.agent_api_key = self._key

    def test_page_renders_and_nav_groups(self):
        r = self.c.get("/controls")
        self.assertEqual(r.status_code, 200)
        for w in ("Emergency stop", "Autopilot (global)", "TikTok ready", "End cards", "Experiments auto-run",
                  "PLN_DRY_RUN", "Change log", "I understand"):
            self.assertIn(w, r.text)
        for g in ("Today", "Make", "Results", "Setup", "Admin"):
            self.assertIn(f'<span class="gl">{g}</span>', r.text)
        for href in ("/runsheet", "/queue", "/community", "/briefs", "/clipper", "/calendar", "/gauge", "/experiments",
                     "/intelligence", "/accounts", "/platforms", "/autopilot", "/controls", "/voice", "/team", "/health",
                     "/audit", "/dropped", "/scout", "/predct", "/curation", "/music", "/trends", "/assets", "/creative",
                     "/competitors", "/knowledge", "/migration", "/growth", "/cadence"):
            self.assertIn(f'href="{href}"', r.text)

    def test_set_from_page_needs_confirm_for_dangerous(self):
        r = self.c.post("/controls/set", data={"key": "kill_switch", "value": "1", "actor": "bill"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("err=", r.headers["location"])
        self.assertFalse(kill_switch_on(self.db))
        self.c.post("/controls/set", data={"key": "kill_switch", "value": "1", "confirm": "1", "actor": "bill"}, follow_redirects=False)
        self.assertTrue(kill_switch_on(self.db))
        self.c.post("/controls/set", data={"key": "experiments:auto", "value": "0", "actor": "bill"}, follow_redirects=False)
        self.assertFalse(growth_lab.auto_on(self.db))
        page = self.c.get("/controls?key=kill_switch")
        self.assertIn("bill", page.text)

    def test_feature_page_toggles_log(self):
        self.c.post("/autopilot/switch", data={"on": "1", "actor": "ann"}, follow_redirects=False)
        self.c.post("/autopilot/lane", data={"lane": "a.instagram.b|reel", "on": "1", "actor": "ann"}, follow_redirects=False)
        self.c.post("/platforms/ready", data={"platform": "tiktok", "ready": "1", "actor": "ann"}, follow_redirects=False)
        self.c.post("/experiments/auto", data={"on": "0", "actor": "ann"}, follow_redirects=False)
        self.c.post("/kill", data={"state": "on", "actor": "ann", "reason": "test"}, follow_redirects=False)
        self.c.post("/team/agent/growth_lab/param", data={"name": "max_weeks", "value": "4", "actor": "ann"}, follow_redirects=False)
        for k, new in (("autopilot:on", True), ("autopilot:lane:a.instagram.b|reel", True), ("platform:ready:tiktok", True),
                       ("experiments:auto", False), ("kill_switch", True), ("team:param:growth_lab:max_weeks", 4)):
            rows = _log(self.db, k)
            self.assertTrue(rows, k)
            self.assertEqual((rows[0]["actor"], rows[0]["detail"]["new"]), ("ann", new), k)
        r = self.c.post("/platforms/ready", data={"platform": "instagram", "ready": "1", "actor": "ann"}, follow_redirects=False)
        self.assertIn("err=", r.headers["location"])

    def test_non_admin_post_refused(self):
        self.web.settings.agent_api_key = "k"
        hdr = {"authorization": "Bearer k", "x-pln-user-email": "viewer@pln.com"}
        self.assertEqual(self.c.get("/controls", headers=hdr).status_code, 200)  # everyone can view
        self.assertNotIn('action="/controls/set"', self.c.get("/controls", headers=hdr).text)
        r = self.c.post("/controls/set", data={"key": "autopilot:on", "value": "1"}, headers=hdr, follow_redirects=False)
        self.assertEqual(r.status_code, 403)
        self.assertFalse(autopilot.is_on(self.db))
        r = self.c.post("/controls/set", data={"key": "autopilot:on", "value": "1", "confirm": "1"},
                        headers={**hdr, "x-pln-user-admin": "1"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertTrue(autopilot.is_on(self.db))
        self.assertEqual(_log(self.db, "autopilot:on")[0]["actor"], "viewer@pln.com")


if __name__ == "__main__":
    unittest.main()
