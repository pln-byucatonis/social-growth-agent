"""Community desk (Sprint 3): paging, mentions, YouTube, model drafts + risk, hide, bulk approve, the 15-min pass, routes."""
import json
import unittest
import urllib.parse
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from pln_agent import community as cm
from pln_agent import health, oauth, team
from pln_agent.adapters.base import HttpResponse

from tests.helpers import make

IG = "carjitsu.instagram.carjitsu_championship"
FB = "pln.facebook.pro_league_network"
YT_ACC = "carjitsu.youtube.carjitsuchampionship6540"
NOW = datetime.now(timezone.utc)
D = lambda hours: (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S+0000")
Z = lambda hours: (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
GRAPH = "https://graph.facebook.com/" + oauth.META_VERSION


class FakeAPI:
    """Meta Graph + YouTube Data API, enough for the desk."""

    def __init__(self):
        self.gets, self.posts = [], []

    def __call__(self, req):
        u = urllib.parse.urlparse(req.url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if req.method == "POST":
            self.posts.append((u.netloc, u.path, req.form_body or req.json_body, q))
            return HttpResponse(200, {"id": "sent-1", "success": True})
        self.gets.append((u.path, q))
        if u.netloc == "www.googleapis.com":
            assert req.headers["Authorization"] == "Bearer YT-TOKEN"
            if u.path.endswith("/playlistItems"):
                assert q["playlistId"] == "UUchan123"
                return HttpResponse(200, {"items": [
                    {"contentDetails": {"videoId": "vid1", "videoPublishedAt": Z(30)}, "snippet": {"title": "Big crash"}},
                    {"contentDetails": {"videoId": "old", "videoPublishedAt": Z(24 * 200)}, "snippet": {"title": "Old"}}]})
            if u.path.endswith("/commentThreads"):
                assert q["videoId"] == "vid1"
                if q.get("pageToken") == "p2":
                    return HttpResponse(200, {"items": [self._yt("t3", "where can i watch the full event", "Fan C")]})
                th = self._yt("t1", "When is the next event?", "Fan A")
                th["replies"] = {"comments": [{"id": "t1.r1", "snippet": {"textOriginal": "Soon!", "authorDisplayName": "@CarJitsu",
                                                                         "authorChannelId": {"value": "UCchan123"}, "publishedAt": Z(1)}}]}
                return HttpResponse(200, {"items": [th, self._yt("t2", "crypto promo dm me for gains", "Bot")], "nextPageToken": "p2"})
            return HttpResponse(404, {"error": {"message": "unknown"}})
        assert q["access_token"] == "PAGE-TOKEN", req.url
        if u.path.endswith("/reel1/comments"):
            if q.get("after") == "CUR2":
                return HttpResponse(200, {"data": [{"id": "p2c", "text": "where can i watch the full fight", "username": "late", "timestamp": D(1)}]})
            return HttpResponse(200, {"data": [{"id": "p1c", "text": "How do I sign up to compete?", "username": "early", "timestamp": D(2)}],
                                      "paging": {"next": f"{GRAPH}/reel1/comments?after=CUR2&access_token=PAGE-TOKEN&limit=50"}})
        if u.path.endswith("/1784/tags"):
            return HttpResponse(200, {"data": [
                {"id": "m1", "caption": "Shoutout @carjitsu_championship, where can i watch the full event?", "username": "gym",
                 "timestamp": D(3), "permalink": "https://instagram.com/p/m1", "thumbnail_url": "https://cdn/x.jpg"},
                {"id": "m-old", "caption": "old tag", "username": "x", "timestamp": D(24 * 100)}]})
        if u.path.endswith("/page9/tagged"):
            return HttpResponse(200, {"data": [{"id": "page9_77", "message": "Great night with @PLN", "from": {"id": "u1", "name": "Venue"},
                                                "created_time": D(2), "permalink_url": "https://facebook.com/77"}]})
        return HttpResponse(200, {"data": []})

    @staticmethod
    def _yt(i, text, who):
        return {"id": i, "snippet": {"topLevelComment": {"id": i, "snippet": {
            "textOriginal": text, "authorDisplayName": who, "authorChannelId": {"value": "c-" + i}, "publishedAt": Z(2), "likeCount": 2}}}}


class FakeLLM:
    def __init__(self, reply="We're on it, the full event drops this week.", risk="low", reasons=(), fail=False, needs=""):
        self.reply, self.risk, self.reasons, self.fail, self.needs = reply, risk, list(reasons), fail, needs
        self.systems = []

    def __call__(self, system, messages, max_tokens=300):
        self.systems.append(system)
        if self.fail:
            raise team.TeamLLMError("throttled")
        if system.startswith("You check a reply"):
            return json.dumps({"risk": self.risk, "reasons": self.reasons})
        return json.dumps({"reply": self.reply, "needs_info": self.needs})


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make(packs=False)
        self.store = oauth.MemorySecretStore()
        oauth.set_store(self.store)
        self.addCleanup(oauth.set_store, None)
        self.addCleanup(team.set_llm, None)
        for acc, tok, pid, user in ((IG, "PAGE-TOKEN", "1784", "carjitsu_championship"), (FB, "PAGE-TOKEN", "page9", ""),
                                    (YT_ACC, "YT-TOKEN", "UCchan123", "carjitsu")):
            name = f"pln/growth-agent/tokens/{acc}"
            self.store.put(name, {"provider": "google" if tok == "YT-TOKEN" else "meta", "access_token": tok})
            self.db.update("accounts", "account_id", acc, {"verification_status": "oauth_connected", "credential_ref": f"vault:{name}",
                                                           "stable_platform_id": pid, "username_normalized": user})
        from pln_agent.creative_db import upsert_ingested_post
        upsert_ingested_post(self.db, self.db.get("accounts", "account_id", IG),
                             {"platform_post_id": "reel1", "published_at": D(24), "text": "Crash of the night", "post_type": "reels"},
                             self.s.timezone)

    def c(self, cid):
        return self.db.get("comments", "comment_id", cid)

    # ---- ingestion ---------------------------------------------------------------------------------
    def test_paging_mentions_and_youtube(self):
        api = FakeAPI()
        r = cm.ingest(self.db, api, now=NOW)
        self.assertEqual(r["errors"], {})
        self.assertTrue(self.c("instagram:p2c"), "followed paging.next")
        self.assertEqual(self.c("instagram:p1c")["kind"], "comment")
        self.assertEqual(self.c("instagram:p1c")["context"]["caption"], "Crash of the night")
        m = self.c("instagram:m1")
        self.assertEqual((m["kind"], m["category"], m["context"]["permalink"]), ("mention", "where_to_watch", "https://instagram.com/p/m1"))
        self.assertIsNone(self.c("instagram:m-old"), "mentions outside the window are skipped")
        self.assertEqual(self.c("facebook:page9_77")["kind"], "mention")
        # YouTube: recent uploads only, both pages of threads, our own reply recognised, spam flagged
        self.assertFalse(any(q.get("videoId") == "old" for _, q in api.gets))
        self.assertEqual(self.c("youtube:t1")["status"], "replied")
        self.assertEqual(self.c("youtube:t1.r1")["status"], "own")
        self.assertEqual(self.c("youtube:t1.r1")["kind"], "reply")
        self.assertEqual(self.c("youtube:t2")["status"], "flagged_spam")
        self.assertEqual(self.c("youtube:t3")["category"], "where_to_watch")
        self.assertEqual(self.c("youtube:t3")["context"]["permalink"], "https://www.youtube.com/watch?v=vid1")

    def test_incremental_pass_skips_stored_comments(self):
        cm.ingest(self.db, FakeAPI(), now=NOW)
        self.db.update("comments", "comment_id", "instagram:p1c", {"like_count": 0, "fetched_at": "2000-01-01T00:00:00+00:00"})
        r = cm.ingest(self.db, FakeAPI(), now=NOW, days=14, incremental=True)
        self.assertEqual(r["new"], 0)
        self.assertEqual(self.c("instagram:p1c")["fetched_at"], "2000-01-01T00:00:00+00:00", "stored rows untouched")

    def test_frequent_pass_runs_every_15_minutes(self):
        api = FakeAPI()
        r = cm.run_due(self.db, self.s, now=NOW, transport=api)
        self.assertGreater(r["new"], 0)
        self.assertEqual(cm.run_due(self.db, self.s, now=NOW + timedelta(minutes=10), transport=api), "not due")
        self.assertIsInstance(cm.run_due(self.db, self.s, now=NOW + timedelta(minutes=16), transport=api), dict)
        # the worker runs it as its own job, outside the 6-hourly ops jobs, inline (no background thread)
        from pln_agent import jobs
        names = [j.name for j in jobs.JOBS]
        job = jobs.get("community")
        self.assertFalse(job.needs_ops or job.background)
        self.assertLess(names.index("community"), names.index("ops_accounts"))
        self.assertEqual(job.schedule.interval(self.db), 15)
        self.db.kv_set(cm.FREQUENT_KEY, "", "test")  # read once as the job's last run: empty = never
        orig = cm.ingest
        seen = {}
        cm.ingest = lambda db, *a, **k: seen.update(k) or {"new": 0, "errors": {}, "llm_calls": 0}
        self.addCleanup(setattr, cm, "ingest", orig)
        self.assertEqual(jobs.run_due(self.db, self.s, now=NOW, only=["community"]),
                         {"community": {"new": 0, "errors": {}, "llm_calls": 0}})
        self.assertEqual((seen["days"], seen["incremental"]), (14, True))
        self.assertEqual(jobs.run_due(self.db, self.s, now=NOW + timedelta(minutes=10), only=["community"]), {})

    # ---- model drafts + risk -----------------------------------------------------------------------
    def test_llm_draft_in_brand_voice(self):
        llm = FakeLLM(reply="Full fights drop on YouTube every Friday #carjitsu")
        team.set_llm(llm)
        cm.ingest(self.db, FakeAPI(), now=NOW)
        c = self.c("instagram:p2c")
        self.assertEqual((c["status"], c["draft_source"], c["risk"]["risk"]), ("drafted", "llm", "low"))
        self.assertNotIn("#", c["draft_reply"])
        self.assertIn("CarJitsu", llm.systems[0])
        self.assertIn("Never promise prizes", llm.systems[0])

    def test_high_risk_draft_is_escalated_and_not_bulk_approvable(self):
        team.set_llm(FakeLLM(reply="Sign up now and win $500!", risk="low"))  # the local guard catches money
        cm.ingest(self.db, FakeAPI(), now=NOW)
        c = self.c("instagram:p1c")
        self.assertEqual((c["status"], c["risk"]["risk"]), ("escalated", "high"))
        self.assertIn("Risky reply", c["escalation"])
        self.assertEqual(cm.bulk_approve(self.db, ["instagram:p1c"], "bill")["approved"], [])

    def test_model_says_high_risk(self):
        team.set_llm(FakeLLM(risk="high", reasons=["states a date we don't have"]))
        cm.ingest(self.db, FakeAPI(), now=NOW)
        c = self.c("instagram:p2c")
        self.assertEqual(c["status"], "escalated")
        self.assertIn("states a date", c["escalation"])

    def test_needs_info_and_invented_link_fall_back(self):
        team.set_llm(FakeLLM(reply="Watch at https://made-up.example", risk="low"))
        cm.ingest(self.db, FakeAPI(), now=NOW)
        self.assertEqual(self.c("instagram:p2c")["draft_source"], "template")  # a link we don't own is never posted
        self.db.execute("DELETE FROM comments")
        team.set_llm(FakeLLM(reply="We'll get you the date soon.", needs="next event date"))
        cm.ingest(self.db, FakeAPI(), now=NOW)
        c = self.c("instagram:p2c")
        self.assertEqual((c["status"], c["draft_gaps"]), ("needs_answer", ["next event date"]))

    def test_llm_failure_falls_back_to_templates(self):
        team.set_llm(FakeLLM(fail=True))
        cm.ingest(self.db, FakeAPI(), now=NOW)
        c = self.c("instagram:p1c")
        self.assertEqual((c["draft_source"], c["status"]), ("template", "needs_answer"))
        self.assertIn("[add compete link", c["draft_reply"])

    # ---- actions -----------------------------------------------------------------------------------
    def test_hide_is_gated_like_replies(self):
        cm.ingest(self.db, FakeAPI(), now=NOW)
        api = FakeAPI()
        cm.decide(self.db, "youtube:t2", "hide", "bill")
        out = cm.send_approved(self.db, self.s, api)
        self.assertEqual((out[0]["mode"], out[0]["action"]), ("simulated", "hide"))
        self.assertEqual(self.c("youtube:t2")["status"], "simulated_hide")
        self.assertEqual(api.posts, [])
        with self.assertRaises(ValueError):
            cm.decide(self.db, "instagram:m1", "hide", "bill")  # a mention isn't ours to hide
        live = replace(self.s, dry_run=False, publishing_enabled=True)
        for acc in (IG, FB, YT_ACC):
            self.db.update("accounts", "account_id", acc, {"publishing_authorized": True})
        cm.decide(self.db, "youtube:t2", "hide", "bill")
        cm.decide(self.db, "instagram:p1c", "hide", "bill")
        cm.send_approved(self.db, live, api)
        yt = next(p for p in api.posts if p[1].endswith("/comments/setModerationStatus"))
        self.assertEqual((yt[3]["id"], yt[3]["moderationStatus"]), ("t2", "rejected"))
        ig = next(p for p in api.posts if p[1].endswith("/p1c"))
        self.assertEqual(ig[2]["hide"], "true")
        self.assertEqual(self.c("instagram:p1c")["status"], "hidden")

    def test_youtube_and_mention_replies_go_to_the_right_edge(self):
        cm.ingest(self.db, FakeAPI(), now=NOW)
        for acc in (IG, YT_ACC):
            self.db.update("accounts", "account_id", acc, {"publishing_authorized": True})
        cm.decide(self.db, "youtube:t3", "approve", "bill", text="Full event is on our channel.")
        cm.decide(self.db, "instagram:m1", "approve", "bill", text="Thanks for the shoutout!")
        api = FakeAPI()
        out = cm.send_approved(self.db, replace(self.s, dry_run=False, publishing_enabled=True), api)
        self.assertEqual({o["mode"] for o in out}, {"live"})
        yt = next(p for p in api.posts if p[0] == "www.googleapis.com")
        self.assertEqual(yt[2], {"snippet": {"parentId": "t3", "textOriginal": "Full event is on our channel."}})
        ig = next(p for p in api.posts if p[1].endswith("/1784/mentions"))
        self.assertEqual(ig[2]["media_id"], "m1")
        self.assertEqual(self.c("youtube:t3")["status"], "replied")

    def test_bulk_approve_only_takes_low_risk_complete_drafts(self):
        team.set_llm(FakeLLM())
        cm.ingest(self.db, FakeAPI(), now=NOW)
        ok = [r["comment_id"] for r in cm.inbox(self.db) if r["bulk_ok"]]
        self.assertTrue(ok)
        self.db.update("comments", "comment_id", ok[0], {"risk": {"risk": "medium", "reasons": ["vague"]}})
        r = cm.bulk_approve(self.db, ok + ["instagram:nope"], "bill")
        self.assertEqual(r["approved"], ok[1:])
        self.assertEqual(r["skipped"][ok[0]], "risk is medium")
        self.assertEqual(r["skipped"]["instagram:nope"], "not found")
        self.assertTrue(all(self.c(x)["status"] == "approved" for x in ok[1:]))

    def test_edit_saves_the_draft(self):
        cm.ingest(self.db, FakeAPI(), now=NOW)
        cm.decide(self.db, "instagram:p1c", "edit", "bill", text="Tryouts open in spring, watch this page.")
        c = self.c("instagram:p1c")
        self.assertEqual((c["status"], c["draft_source"], c["draft_gaps"]), ("drafted", "edited", []))

    # ---- SLA + health ------------------------------------------------------------------------------
    def test_sla_and_escalation_health_check(self):
        cm.ingest(self.db, FakeAPI(), now=NOW)
        cm.decide(self.db, "instagram:p1c", "escalate", "bill", note="partner ask")
        self.db.update("comments", "comment_id", "instagram:p1c", {"decided_at": (NOW - timedelta(hours=13)).isoformat()})
        s = cm.sla(self.db)
        self.assertGreater(s["unanswered"], 0)
        self.assertGreaterEqual(s["oldest_unanswered_hours"], 1)
        self.assertEqual(s["escalated_over_alert"], 1)
        chk = next(c for c in health.checks(self.db, self.s) if c["key"] == "community_escalations")
        self.assertEqual((chk["ok"], chk["value"]), (False, 1))
        self.assertIn("community_escalations", health.METRICS)

    # ---- web ---------------------------------------------------------------------------------------
    def test_desk_routes(self):
        from fastapi.testclient import TestClient
        from pln_agent.web import app as web
        team.set_llm(FakeLLM())
        cm.ingest(self.db, FakeAPI(), now=NOW)
        web._db = self.db
        c = TestClient(web.app)
        r = c.get("/community")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Oldest unanswered", r.text)
        self.assertIn("Approve selected", r.text)
        r = c.get("/community?platform=youtube&kind=comment")
        self.assertIn("where can i watch the full event", r.text)
        self.assertNotIn("sign up to compete", r.text)
        self.assertIn("mention", c.get("/community?kind=mention").text.lower())
        self.assertEqual(c.get("/community?risk=high").status_code, 200)
        r = c.post("/community/youtube:t2/decide", data={"action": "hide", "actor": "bill", "next": "/community?platform=youtube"},
                   follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/community?platform=youtube", r.headers["location"])
        self.assertEqual(self.c("youtube:t2")["status"], "hide_approved")
        r = c.post("/community/instagram:p2c/decide", data={"action": "edit", "text": "New words", "actor": "bill", "next": "https://evil"},
                   follow_redirects=False)
        self.assertTrue(r.headers["location"].split("?")[0].endswith("/community"))
        self.assertEqual(self.c("instagram:p2c")["draft_reply"], "New words")
        ok = [x["comment_id"] for x in cm.inbox(self.db) if x["bulk_ok"]]
        r = c.post("/community/bulk-approve", data={"ids": ok, "actor": "bill"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("Approved", urllib.parse.unquote_plus(r.headers["location"]))
        self.assertTrue(all(self.c(x)["status"] == "approved" for x in ok))


if __name__ == "__main__":
    unittest.main()
