"""X: chunked video upload (INIT / APPEND / FINALIZE / STATUS), then the post with the media id. YouTube status + recovery."""
import os
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse

from pln_agent.adapters import get_adapter
from pln_agent.adapters.base import AdapterError, HttpResponse
from pln_agent.adapters.providers import XAdapter, X_CHUNK, x_text, yt_marker


def _cmd(req):
    if req.form_body:
        return req.form_body.get("command")
    if req.data is not None:
        return "APPEND"
    q = parse_qs(urlparse(req.url).query)
    return (q.get("command") or [""])[0]


class XUploadTests(unittest.TestCase):
    def setUp(self):
        os.environ["X_TEST_TOKEN"] = "tok"
        self.addCleanup(os.environ.pop, "X_TEST_TOKEN")
        f = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        f.write(b"\x01" * (X_CHUNK * 2 + 10))  # three chunks
        f.close()
        self.addCleanup(os.unlink, f.name)
        self.v = {"variant_id": "a:x", "hook": "h", "caption": "Pinned in the back seat.", "hashtags": ["#CarJitsu", "#Grappling", "#Extra"],
                  "render_path": f.name, "edl": {"output": {"w": 1080, "h": 1920}, "segments": [{}]}}
        self.acc = {"credential_ref": "env:X_TEST_TOKEN", "username_normalized": "carjitsuusa"}
        self.sleeps = []
        self._sleep = XAdapter._sleep
        XAdapter._sleep = staticmethod(lambda s: self.sleeps.append(s))
        self.addCleanup(setattr, XAdapter, "_sleep", self._sleep)

    def _transport(self, calls, status_states=("in_progress", "succeeded"), append_fail_at=None):
        states = list(status_states)

        def t(req):
            calls.append(req)
            c = _cmd(req)
            if req.url.endswith("/2/tweets"):
                return HttpResponse(201, {"data": {"id": "1855", "text": req.json_body["text"]}})
            if c == "INIT":
                return HttpResponse(202, {"data": {"id": "m777", "expires_after_secs": 86400}})
            if c == "APPEND":
                n = sum(1 for x in calls if _cmd(x) == "APPEND")
                return HttpResponse(500 if n == append_fail_at else 204, {})
            if c == "FINALIZE":
                return HttpResponse(200, {"data": {"id": "m777", "processing_info": {"state": "pending", "check_after_secs": 1}}})
            if c == "STATUS":
                st = states.pop(0) if states else "succeeded"
                info = {"state": st, "check_after_secs": 2}
                if st == "failed":
                    info["error"] = {"message": "InvalidMedia: unsupported codec"}
                return HttpResponse(200, {"data": {"id": "m777", "processing_info": info}})
            return HttpResponse(404, {})
        return t

    def test_chunked_upload_then_post_with_media(self):
        calls = []
        r = get_adapter("x", transport=self._transport(calls)).publish(self.v, self.acc, "k")
        self.assertEqual([_cmd(c) or "POST" for c in calls], ["INIT", "APPEND", "APPEND", "APPEND", "FINALIZE", "STATUS", "STATUS", "POST"])
        init = calls[0]
        self.assertEqual(init.url, "https://api.x.com/2/media/upload")
        self.assertEqual(init.form_body["total_bytes"], str(X_CHUNK * 2 + 10))
        self.assertEqual(init.form_body["media_category"], "tweet_video")
        appends = [c for c in calls if _cmd(c) == "APPEND"]
        self.assertTrue(all("multipart/form-data" in c.headers["Content-Type"] for c in appends))
        self.assertIn(b'name="segment_index"\r\n\r\n2', appends[2].data)
        self.assertLessEqual(len(appends[0].data) - X_CHUNK, 1000)  # 4 MB of video + the form fields
        self.assertEqual(self.sleeps, [1.0, 2.0])
        post = calls[-1]
        self.assertEqual(post.json_body["media"]["media_ids"], ["m777"])
        self.assertEqual(r.platform_post_id, "1855")
        self.assertEqual(r.permalink, "https://x.com/carjitsuusa/status/1855")

    def test_processing_failure_fails_and_never_posts_text_only(self):
        calls = []
        with self.assertRaises(AdapterError) as e:
            get_adapter("x", transport=self._transport(calls, ("failed",))).publish(self.v, self.acc, "k")
        self.assertEqual(e.exception.kind, "validation")
        self.assertIn("unsupported codec", str(e.exception))
        self.assertFalse([c for c in calls if c.url.endswith("/2/tweets")])

    def test_append_error_and_missing_render_raise(self):
        calls = []
        with self.assertRaises(AdapterError) as e:
            get_adapter("x", transport=self._transport(calls, append_fail_at=2)).publish(self.v, self.acc, "k")
        self.assertTrue(e.exception.retryable)
        self.assertFalse([c for c in calls if c.url.endswith("/2/tweets")])
        with self.assertRaises(AdapterError) as e:
            get_adapter("x", transport=self._transport([])).publish({**self.v, "render_path": ""}, self.acc, "k")
        self.assertEqual(e.exception.kind, "blocked")

    def test_stuck_processing_times_out(self):
        ad = get_adapter("x", transport=self._transport([], ["in_progress"] * 100))
        ad.max_wait_s = 5
        with self.assertRaises(AdapterError) as e:
            ad.publish(self.v, self.acc, "k")
        self.assertIn("still processing", str(e.exception))

    def test_text_post_without_video(self):
        calls = []
        v = {**self.v, "render_path": "", "edl": {}}
        get_adapter("x", transport=self._transport(calls)).publish(v, self.acc, "k")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("media", calls[0].json_body)

    def test_simulate_shows_the_upload_steps(self):
        sent = get_adapter("x").simulate(self.v, self.acc, "k" * 32).raw["would_send"]
        self.assertEqual([s["purpose"].split(" (")[0] for s in sent],
                         ["media upload INIT", "media upload APPEND", "media upload FINALIZE", "media upload STATUS", "create post"])

    def test_caption_fits_280_keeping_hashtags(self):
        self.assertEqual(x_text(self.v), "Pinned in the back seat.\n\n#CarJitsu #Grappling")
        long = {"caption": "word " * 54 + "end.", "hashtags": ["#CarJitsu", "#Grappling"]}  # 274 chars
        out = x_text(long)
        self.assertLessEqual(len(out), 280)
        self.assertTrue(out.endswith("end.") and "#" not in out)  # no room for a tag: caption kept whole
        mid = {"caption": "a" * 260, "hashtags": ["#CarJitsu", "#Grappling"]}
        self.assertEqual(x_text(mid), "a" * 260 + "\n\n#CarJitsu")
        huge = {"caption": "word " * 100, "hashtags": ["#CarJitsu"]}
        out = x_text(huge)
        self.assertLessEqual(len(out), 280)
        self.assertTrue(out.endswith("#CarJitsu") and "…" in out)
        inline = {"caption": "Pinned. #CarJitsu", "hashtags": ["#CarJitsu", "#Grappling"]}
        self.assertEqual(x_text(inline), "Pinned. #CarJitsu\n\n#Grappling")


class YouTubeStatusTests(unittest.TestCase):
    def setUp(self):
        os.environ["YT_TEST_TOKEN"] = "tok"
        self.addCleanup(os.environ.pop, "YT_TEST_TOKEN")
        self.acc = {"credential_ref": "env:YT_TEST_TOKEN"}

    def test_status_maps_processing_details(self):
        for item, want in (({"status": {"uploadStatus": "uploaded"}, "processingDetails": {"processingStatus": "processing"}}, "processing"),
                           ({"status": {"uploadStatus": "processed"}, "processingDetails": {"processingStatus": "succeeded"}}, "published"),
                           ({"status": {"uploadStatus": "rejected"}}, "failed")):
            calls = []
            ad = get_adapter("youtube", transport=lambda r: (calls.append(r), HttpResponse(200, {"items": [{"id": "abc", **item}]}))[1])
            self.assertEqual(ad.status(self.acc, "abc").status, want)
            self.assertIn("videos?part=status,processingDetails&id=abc", calls[0].url)
        with self.assertRaises(AdapterError):
            get_adapter("youtube", transport=lambda r: HttpResponse(200, {"items": []})).status(self.acc, "zzz")

    def test_find_existing_by_tag_marker(self):
        key = "f" * 32

        def t(req):
            if "/channels?" in req.url:
                return HttpResponse(200, {"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]})
            if "/playlistItems?" in req.url:
                return HttpResponse(200, {"items": [{"contentDetails": {"videoId": "v1"}}, {"contentDetails": {"videoId": "v2"}}]})
            return HttpResponse(200, {"items": [{"id": "v1", "snippet": {"tags": ["other"]}},
                                                {"id": "v2", "snippet": {"tags": [yt_marker(key)]}, "status": {"uploadStatus": "processed"}}]})
        found = get_adapter("youtube", transport=t).find_existing(self.acc, key)
        self.assertEqual((found.platform_post_id, found.status), ("v2", "published"))
        self.assertIsNone(get_adapter("youtube", transport=t).find_existing(self.acc, "0" * 32))
        self.assertIsNone(get_adapter("youtube", transport=lambda r: HttpResponse(500, {})).find_existing(self.acc, key))

    def test_upload_carries_marker(self):
        f = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        f.write(b"\x00" * 10)
        f.close()
        self.addCleanup(os.unlink, f.name)
        calls = []

        def t(req):
            calls.append(req)
            return HttpResponse(200, {}, {"Location": "https://up/1"}) if req.method == "POST" else HttpResponse(200, {"id": "v9"})
        v = {"hook": "h", "title": "", "caption": "c", "hashtags": [], "render_path": f.name, "risk_flags": {}}
        get_adapter("youtube", transport=t).publish(v, self.acc, "a" * 32)
        self.assertEqual(calls[0].json_body["snippet"]["tags"], [yt_marker("a" * 32)])


if __name__ == "__main__":
    unittest.main()
