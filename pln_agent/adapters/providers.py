"""Official-API adapters. Request shapes follow each platform's public docs as of Oct 2026 and MUST be re-verified
against current docs + a sandbox/test account before the first live call. None has been exercised against a
live API from this repository (no credentials were provided).
"""
from __future__ import annotations

import os
import time

from .base import AdapterError, BaseAdapter, HttpRequest, PublishResult, media_public_url, resolve_token


def _caption(v: dict) -> str:
    tags = " ".join(v.get("hashtags") or [])
    return (v["caption"] + ("\n\n" + tags if tags and tags not in v["caption"] else "")).strip()


class LinkedInAdapter(BaseAdapter):
    platform = "linkedin"
    official_docs = ["https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api",
                     "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/videos-api",
                     "https://learn.microsoft.com/linkedin/marketing/versioning"]
    requirements = ["LinkedIn developer app with Community Management API product approved",
                    "OAuth scope w_organization_social (+ r_organization_social for analytics)",
                    "Authorizing member holds ADMINISTRATOR or CONTENT_ADMIN role on the PLN company Page",
                    "Linkedin-Version header pinned (LINKEDIN_VERSION, YYYYMM) and re-tested before sunset"]
    app_review_blockers = ["Community Management API access requires LinkedIn approval"]

    def plan_requests(self, v, account, media_url, token="{TOKEN}"):
        ver = getattr(self.settings, "linkedin_version", "202601")
        org = f"urn:li:organization:{account.get('stable_platform_id') or '{ORG_ID}'}"
        h = {"Authorization": f"Bearer {token}", "Linkedin-Version": ver, "X-Restli-Protocol-Version": "2.0.0"}
        return [
            HttpRequest("POST", "https://api.linkedin.com/rest/videos?action=initializeUpload", h,
                        {"initializeUploadRequest": {"owner": org, "fileSizeBytes": "{FILE_SIZE}", "uploadCaptions": False,
                                                     "uploadThumbnail": False}}, "initialize video upload"),
            HttpRequest("PUT", "{uploadInstructions[].uploadUrl}", {}, None, "upload video parts (binary)"),
            HttpRequest("POST", "https://api.linkedin.com/rest/videos?action=finalizeUpload", h,
                        {"finalizeUploadRequest": {"video": "{VIDEO_URN}", "uploadToken": "", "uploadedPartIds": ["{ETAGS}"]}},
                        "finalize video upload"),
            HttpRequest("POST", "https://api.linkedin.com/rest/posts", h,
                        {"author": org, "commentary": _caption(v), "visibility": "PUBLIC",
                         "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [], "thirdPartyDistributionChannels": []},
                         "content": {"media": {"title": (v.get("hook") or "")[:200], "id": "{VIDEO_URN}"}},
                         "lifecycleState": "PUBLISHED", "isReshareDisabledByAuthor": False}, "create post"),
        ]

    def publish(self, v, account, idempotency_key):
        token = resolve_token(account["credential_ref"])
        reqs = self.plan_requests(v, account, "", token)
        # Binary multi-part upload of the rendered file is wired via the same transport in production;
        # here we require a pre-uploaded video URN to keep the live path explicit and reviewable.
        video_urn = v.get("platform_media_id")
        if not video_urn:
            raise AdapterError("blocked", "LinkedIn video must be uploaded via Videos API first (initialize→PUT parts→finalize); "
                                          "binary upload step requires the rendered file + approved app")
        post = reqs[-1]
        post.json_body["content"]["media"]["id"] = video_urn
        resp = self._send(post, "linkedin create post")
        pid = resp.headers.get("x-restli-id") or resp.headers.get("X-RestLi-Id") or resp.body.get("id", "")
        return PublishResult("published", pid, f"https://www.linkedin.com/feed/update/{pid}", resp.body)


class FacebookPageAdapter(BaseAdapter):
    platform = "facebook"
    official_docs = ["https://developers.facebook.com/docs/video-api/guides/publishing",
                     "https://developers.facebook.com/docs/pages-api/posts"]
    requirements = ["Meta app in Live mode; Business verification", "Page access token for the PLN Page",
                    "Permissions pages_manage_posts, pages_read_engagement, pages_show_list (App Review: Advanced Access)",
                    "Confirm '@Pro League Network' resolves to the intended managed Page ID"]
    app_review_blockers = ["Advanced Access for pages_manage_posts requires Meta App Review"]

    def plan_requests(self, v, account, media_url, token="{PAGE_TOKEN}"):
        ver = getattr(self.settings, "meta_graph_version", "v26.0")
        page = account.get("stable_platform_id") or "{PAGE_ID}"
        return [HttpRequest("POST", f"https://graph-video.facebook.com/{ver}/{page}/videos", {},
                            {"file_url": media_url, "description": _caption(v), "title": v.get("title") or "",
                             "published": True, "access_token": token}, "publish page video")]

    def publish(self, v, account, idempotency_key):
        token = resolve_token(account["credential_ref"])
        req = self.plan_requests(v, account, media_public_url(v), token)[0]
        resp = self._send(req, "facebook page video")
        vid = resp.body.get("id", "")
        return PublishResult("processing", vid, f"https://www.facebook.com/{vid}", resp.body)


class InstagramAdapter(BaseAdapter):
    platform = "instagram"
    official_docs = ["https://developers.facebook.com/docs/instagram-platform/content-publishing",
                     "https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media"]
    requirements = ["Instagram Professional (Business/Creator) account", "Instagram API with Facebook Login (Page-linked) or Instagram Login",
                    "Permissions instagram_basic + instagram_content_publish (or instagram_business_content_publish)",
                    "Media at a public HTTPS URL; respect content_publishing_limit (rolling 24h)"]
    app_review_blockers = ["instagram_content_publish requires Meta App Review + Business verification"]
    poll_seconds = 5
    poll_max = 24

    def _host(self):
        return os.environ.get("IG_GRAPH_HOST", "https://graph.facebook.com")

    def _items(self, v, media_url):
        """Carousel / Story items with their public URLs (placeholders when only planning or simulating)."""
        out = []
        for i, sl in enumerate(v.get("slides") or [], 1):
            ext = ".mp4" if sl.get("kind") == "video" else ".jpg"
            out.append((sl.get("kind") or "image", sl.get("public_url") or media_url.rsplit(".", 1)[0] + f"-{i}{ext}"))
        return out

    def plan_requests(self, v, account, media_url, token="{TOKEN}"):
        ver = getattr(self.settings, "meta_graph_version", "v26.0")
        ig = account.get("stable_platform_id") or "{IG_USER_ID}"
        media = f"{self._host()}/{ver}/{ig}/media"
        poll = HttpRequest("GET", f"{self._host()}/{ver}/{{CONTAINER_ID}}?fields=status_code", {}, None, "poll container")
        publish = HttpRequest("POST", f"{self._host()}/{ver}/{ig}/media_publish", {},
                              {"creation_id": "{CONTAINER_ID}", "access_token": token}, "publish container")
        kind = v.get("post_type") or ""
        if kind == "carousel":
            children = []
            for i, (k, url) in enumerate(self._items(v, media_url), 1):
                body = ({"media_type": "VIDEO", "video_url": url} if k == "video" else {"image_url": url})
                children.append(HttpRequest("POST", media, {}, {**body, "is_carousel_item": True, "access_token": token},
                                            f"create carousel item {i}"))
            parent = HttpRequest("POST", media, {}, {"media_type": "CAROUSEL", "children": "{CHILD_IDS}",
                                                     "caption": _caption(v), "access_token": token}, "create carousel container")
            return [*children, parent, poll, publish]
        if kind == "story":
            k, url = (self._items(v, media_url) or [("image", media_url)])[0]
            body = {"video_url": url} if k == "video" else {"image_url": url}
            return [HttpRequest("POST", media, {}, {"media_type": "STORIES", **body, "access_token": token}, "create story container"),
                    poll, publish]
        return [
            HttpRequest("POST", media, {},
                        {"media_type": "REELS", "video_url": media_url, "caption": _caption(v), "share_to_feed": True,
                         "access_token": token}, "create reel container"),
            poll, publish,
        ]

    def _wait(self, cid, token, ver):
        for _ in range(self.poll_max):
            st = self._send(HttpRequest("GET", f"{self._host()}/{ver}/{cid}?fields=status_code&access_token={token}"),
                            "instagram poll").body.get("status_code")
            if st == "FINISHED":
                return
            if st == "ERROR":
                raise AdapterError("validation", "instagram container processing ERROR")
            time.sleep(self.poll_seconds)
        raise AdapterError("retryable", "instagram container not ready in time")

    def publish(self, v, account, idempotency_key):
        token = resolve_token(account["credential_ref"])
        ver = getattr(self.settings, "meta_graph_version", "v26.0")
        kind = v.get("post_type") or ""
        if kind in ("carousel", "story") and not all(sl.get("public_url") for sl in v.get("slides") or []):
            raise AdapterError("blocked", "the slides have no public links (the publisher creates them just before posting)")
        reqs = self.plan_requests(v, account, media_public_url(v), token)
        pub = reqs[-1]
        extra = {}
        if kind == "carousel":
            kids = []
            for req in reqs[:-3]:
                kid = self._send(req, "instagram carousel item").body["id"]
                if req.json_body.get("media_type") == "VIDEO":
                    self._wait(kid, token, ver)
                kids.append(kid)
            parent = reqs[-3]
            parent.json_body["children"] = ",".join(kids)
            cid = self._send(parent, "instagram carousel container").body["id"]
            extra["children"] = kids
        else:
            cid = self._send(reqs[0], "instagram create container").body["id"]
        self._wait(cid, token, ver)
        pub.json_body["creation_id"] = cid
        mid = self._send(pub, "instagram media_publish").body["id"]
        perm = self._send(HttpRequest("GET", f"{self._host()}/{ver}/{mid}?fields=permalink&access_token={token}"),
                          "instagram permalink").body.get("permalink", "")
        return PublishResult("published", mid, perm, {"container": cid, **extra})


class TikTokAdapter(BaseAdapter):
    platform = "tiktok"
    official_docs = ["https://developers.tiktok.com/docs/en/content-posting-api-get-started",
                     "https://developers.tiktok.com/docs/en/content-posting-api-reference-direct-post",
                     "https://developers.tiktok.com/docs/en/content-sharing-guidelines"]
    requirements = ["TikTok developer app with Content Posting API + Direct Post enabled", "OAuth scope video.publish (user consent)",
                    "Query creator_info before every post; privacy_level must be one of returned options",
                    "PULL_FROM_URL requires verified URL-prefix/domain ownership (else FILE_UPLOAD)",
                    "Disclose branded content (brand_content_toggle) and AI-generated content (is_aigc)"]
    app_review_blockers = ["UNAUDITED clients can only post SELF_ONLY (private). Public posting requires TikTok's audit."]

    def plan_requests(self, v, account, media_url, token="{TOKEN}"):
        from ..tiktok_post import chosen
        h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}
        flags = (v.get("risk_flags") or {}).get("review_flags", [])
        # what a person chose on the TikTok post settings screen (pln_agent/tiktok_post.py); none = private, no interactions
        s = chosen(v) or {"privacy_level": "SELF_ONLY", "disable_duet": True, "disable_comment": True, "disable_stitch": True}
        return [
            HttpRequest("POST", "https://open.tiktokapis.com/v2/post/publish/creator_info/query/", h, {}, "creator info"),
            HttpRequest("POST", "https://open.tiktokapis.com/v2/post/publish/video/init/", h, {
                "post_info": {"title": _caption(v)[:2200], "privacy_level": s["privacy_level"],
                              "disable_duet": s["disable_duet"], "disable_comment": s["disable_comment"],
                              "disable_stitch": s["disable_stitch"],
                              "video_cover_timestamp_ms": int(1000 * (v.get("thumbnail") or {}).get("source_time", 0) -
                                                              1000 * ((v.get("edl") or {}).get("segments") or [{"source_in": 0}])[0]["source_in"]),
                              "brand_content_toggle": bool(s.get("brand_content_toggle")) or "paid_partnership" in flags,
                              "brand_organic_toggle": bool(s.get("brand_organic_toggle")),
                              "is_aigc": bool({"ai_generated_person", "ai_generated"} & set(flags))},
                "source_info": {"source": "PULL_FROM_URL", "video_url": media_url}}, "init direct post"),
            HttpRequest("POST", "https://open.tiktokapis.com/v2/post/publish/status/fetch/", h, {"publish_id": "{PUBLISH_ID}"}, "status"),
        ]

    def publish(self, v, account, idempotency_key):
        from ..tiktok_post import chosen
        if not chosen(v):  # TikTok's rules: a person picks who can watch, interactions and disclosure before posting
            raise AdapterError("validation", "TikTok post settings haven't been chosen by a person for this caption")
        token = resolve_token(account["credential_ref"])
        info, init, _ = self.plan_requests(v, account, media_public_url(v), token)
        opts = self._send(info, "tiktok creator_info").body.get("data", {}).get("privacy_level_options", [])
        want = init.json_body["post_info"]["privacy_level"]
        if want not in opts:
            raise AdapterError("validation", f"privacy_level {want} not offered by creator_info ({opts})")
        resp = self._send(init, "tiktok init")
        pid = resp.body.get("data", {}).get("publish_id", "")
        return PublishResult("processing", pid, "", resp.body)

    def status(self, account, platform_post_id):
        token = resolve_token(account["credential_ref"])
        req = self.plan_requests({"caption": "", "hashtags": []}, account, "", token)[2]
        req.json_body = {"publish_id": platform_post_id}
        d = self._send(req, "tiktok status").body.get("data", {})
        st = d.get("status", "")
        return PublishResult("published" if st == "PUBLISH_COMPLETE" else "processing", platform_post_id, "", d)


def _render_bytes(v: dict) -> bytes:
    """The finished render's file (S3 or local): YouTube takes the bytes, not a link."""
    path = v.get("render_path") or ""
    if not path:
        raise AdapterError("blocked", "this post isn't rendered yet")
    if path.startswith("s3://"):
        import boto3
        bucket, _, key = path[5:].partition("/")
        return boto3.client("s3", region_name="us-east-1").get_object(Bucket=bucket, Key=key)["Body"].read()
    with open(path, "rb") as f:
        return f.read()


YT_API = "https://www.googleapis.com/youtube/v3"


def yt_marker(idempotency_key: str) -> str:
    """A video tag (not shown on the Short) that ties an upload to its publish job."""
    return f"pln{idempotency_key[:16]}"


def _yt_state(item: dict) -> str:
    proc = ((item.get("processingDetails") or {}).get("processingStatus") or "").lower()
    up = ((item.get("status") or {}).get("uploadStatus") or "").lower()
    if up in ("failed", "rejected", "deleted") or proc in ("failed", "terminated"):
        return "failed"
    if up == "processed" or proc == "succeeded":
        return "published"
    return "processing"


class YouTubeAdapter(BaseAdapter):
    platform = "youtube"
    official_docs = ["https://developers.google.com/youtube/v3/docs/videos/insert",
                     "https://developers.google.com/youtube/v3/guides/uploading_a_video"]
    requirements = ["Google Cloud project with YouTube Data API v3", "OAuth scope https://www.googleapis.com/auth/youtube.upload",
                    "Quota: videos.insert is expensive; request quota increase", "Altered/synthetic content disclosure where applicable"]
    app_review_blockers = ["Uploads from unverified API projects are locked to private until the project passes Google's audit "
                           "(mark YouTube ready on the Platforms page, or set YOUTUBE_API_AUDITED=true, once it has)"]

    def plan_requests(self, v, account, media_url, token="{TOKEN}"):
        # until Google audits the API project, YouTube makes every upload private whatever we ask, so ask for private
        # (YOUTUBE_API_AUDITED=true, or YouTube marked ready on the Platforms page)
        from ..platforms import audited
        privacy = "public" if audited("youtube", self.db) else "private"
        return [HttpRequest("POST", "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
                            {"Authorization": f"Bearer {token}", "X-Upload-Content-Type": "video/mp4"},
                            {"snippet": {"title": (v.get("title") or v["hook"])[:100], "description": _caption(v)[:5000],
                                         "categoryId": "17"},
                             "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False,
                                        "containsSyntheticMedia": bool({"ai_generated_person", "ai_generated"} & set((v.get("risk_flags") or {}).get("review_flags", [])))}},
                            "start resumable upload"),
                HttpRequest("PUT", "{Location header}", {}, None, "upload bytes")]

    def publish(self, v, account, idempotency_key):
        """YouTube's resumable upload: announce the video (title, description, privacy), then send the file to the
        address YouTube hands back. A vertical video under three minutes shows as a Short."""
        token = resolve_token(account["credential_ref"])
        video = _render_bytes(v)
        init = self.plan_requests(v, account, "", token)[0]
        init.headers["X-Upload-Content-Length"] = str(len(video))
        init.json_body["snippet"]["tags"] = [yt_marker(idempotency_key)]  # how find_existing recognises it after a crash
        resp = self._send(init, "youtube start upload")
        where = next((val for k, val in (resp.headers or {}).items() if k.lower() == "location"), "")
        if not where:
            raise AdapterError("retryable", "youtube start upload: no upload address in the answer")
        up = self._send(HttpRequest("PUT", where, {"Content-Type": "video/mp4"}, None, "upload bytes", data=video,
                                    timeout=600), "youtube upload")
        vid_id = (up.body or {}).get("id", "")
        if not vid_id:
            raise AdapterError("retryable", f"youtube upload: no video id in the answer {str(up.body)[:200]}")
        return PublishResult("published", vid_id, f"https://www.youtube.com/shorts/{vid_id}",
                             {"privacy": ((up.body or {}).get("status") or {}).get("privacyStatus", "")})

    def status(self, account, platform_post_id):
        """videos.list processingDetails + status: published once YouTube has processed it; failed when it was
        rejected or failed processing."""
        token = resolve_token(account["credential_ref"])
        body = self._send(HttpRequest("GET", f"{YT_API}/videos?part=status,processingDetails&id={platform_post_id}",
                                      {"Authorization": f"Bearer {token}"}, None, "video status"), "youtube status").body
        items = (body or {}).get("items") or []
        if not items:
            raise AdapterError("validation", f"youtube status: video {platform_post_id} not found on the channel")
        return PublishResult(_yt_state(items[0]), platform_post_id, f"https://www.youtube.com/shorts/{platform_post_id}", items[0])

    def find_existing(self, account, idempotency_key):
        """After a crash mid-upload: look through the channel's latest uploads for the tag publish() put on the video
        (yt_marker). Found → that video; not found (or YouTube can't be asked) → None, so a person checks."""
        try:
            token = resolve_token(account["credential_ref"])
            h = {"Authorization": f"Bearer {token}"}
            ch = self._send(HttpRequest("GET", f"{YT_API}/channels?part=contentDetails&mine=true", h, None, "my channel"),
                            "youtube channel").body
            uploads = (((((ch or {}).get("items") or [{}])[0]).get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
            if not uploads:
                return None
            pl = self._send(HttpRequest("GET", f"{YT_API}/playlistItems?part=contentDetails&maxResults=25&playlistId={uploads}",
                                        h, None, "latest uploads"), "youtube uploads").body
            ids = [(i.get("contentDetails") or {}).get("videoId") for i in (pl or {}).get("items") or []]
            ids = [i for i in ids if i]
            if not ids:
                return None
            vids = self._send(HttpRequest("GET", f"{YT_API}/videos?part=snippet,status,processingDetails&id={','.join(ids)}",
                                          h, None, "upload details"), "youtube videos").body
        except AdapterError:
            return None
        mark = yt_marker(idempotency_key)
        for it in (vids or {}).get("items") or []:
            if mark in ((it.get("snippet") or {}).get("tags") or []):
                return PublishResult(_yt_state(it), it["id"], f"https://www.youtube.com/shorts/{it['id']}", {"recovered": True, **it})
        return None


X_UPLOAD = "https://api.x.com/2/media/upload"
X_CHUNK = 4 * 1024 * 1024  # 4 MB APPEND segments
X_MAX_CHARS = 280


def x_text(v: dict, limit: int = X_MAX_CHARS) -> str:
    """The post text within X's 280 characters. Keeps one or two of the hashtags when there's room after the caption;
    a caption that's too long is cut at a word (with an ellipsis), keeping one hashtag when that still leaves most of
    the caption."""
    cap = (v.get("caption") or "").strip()
    low = cap.lower()
    tags = [t for t in (v.get("hashtags") or []) if t and t.lower() not in low][:2]

    def join(text: str, ts: list[str]) -> str:
        return (text + ("\n\n" + " ".join(ts) if ts else "")).strip()

    for n in (2, 1, 0):
        out = join(cap, tags[:n])
        if len(out) <= limit:
            return out

    def cut(text: str, room: int) -> str:
        if len(text) <= room:
            return text
        head = text[:room - 1]
        if " " in head[room // 2:]:
            head = head[:head.rindex(" ")]
        return head.rstrip(" ,.;:-") + "…"
    if tags:
        room = limit - len(tags[0]) - 2
        if room >= int(limit * 0.6):
            return join(cut(cap, room), tags[:1])
    return cut(cap, limit)


def _multipart(fields: dict, file_field: str, blob: bytes) -> tuple[bytes, str]:
    import uuid
    b = f"----pln{uuid.uuid4().hex}"
    out = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{val}\r\n'.encode() for k, val in fields.items())
    out += (f'--{b}\r\nContent-Disposition: form-data; name="{file_field}"; filename="blob"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + blob + f"\r\n--{b}--\r\n".encode()
    return out, f"multipart/form-data; boundary={b}"


def _x_media_id(body: dict) -> str:
    d = (body or {}).get("data") or body or {}
    return str(d.get("id") or d.get("media_id_string") or d.get("media_id") or "")


def _x_processing(body: dict) -> dict:
    d = (body or {}).get("data") or body or {}
    return d.get("processing_info") or {}


class XAdapter(BaseAdapter):
    platform = "x"
    official_docs = ["https://docs.x.com/x-api/posts/create-post", "https://docs.x.com/x-api/media/upload-media"]
    requirements = ["X developer project on a paid tier that permits posting volume", "OAuth 2.0 scopes tweet.write users.read media.write offline.access"]
    app_review_blockers = ["API access tier/cost must be approved by PLN"]
    max_status_polls = 40
    max_wait_s = 600

    @staticmethod
    def _sleep(seconds: float) -> None:  # tests replace this
        time.sleep(seconds)

    def plan_requests(self, v, account, media_url, token="{TOKEN}"):
        """Chunked media upload (INIT → APPEND 4 MB segments → FINALIZE → STATUS until succeeded), then the post."""
        h = {"Authorization": f"Bearer {token}"}
        return [HttpRequest("POST", X_UPLOAD, h, None, "media upload INIT",
                            form_body={"command": "INIT", "media_type": "video/mp4", "total_bytes": "{FILE_SIZE}",
                                       "media_category": "tweet_video"}),
                HttpRequest("POST", X_UPLOAD, h, None, "media upload APPEND (multipart: command, media_id, segment_index, media; 4 MB chunks)"),
                HttpRequest("POST", X_UPLOAD, h, None, "media upload FINALIZE",
                            form_body={"command": "FINALIZE", "media_id": "{MEDIA_ID}"}),
                HttpRequest("GET", f"{X_UPLOAD}?command=STATUS&media_id={{MEDIA_ID}}", h, None, "media upload STATUS (poll until succeeded)"),
                HttpRequest("POST", "https://api.x.com/2/tweets", h, {"text": x_text(v), "media": {"media_ids": ["{MEDIA_ID}"]}}, "create post")]

    def _upload_media(self, v: dict, token: str) -> str:
        """Upload the finished render; returns the media id once X has processed it. Any failure raises: a video post
        is never sent without its video."""
        video = _render_bytes(v)
        h = {"Authorization": f"Bearer {token}"}
        init = self.plan_requests(v, {}, "", token)[0]
        init.form_body = {**init.form_body, "total_bytes": str(len(video))}
        mid = _x_media_id(self._send(init, "x media INIT").body)
        if not mid:
            raise AdapterError("retryable", "x media INIT: no media id in the answer")
        for i, at in enumerate(range(0, len(video), X_CHUNK)):
            body, ctype = _multipart({"command": "APPEND", "media_id": mid, "segment_index": str(i)}, "media", video[at:at + X_CHUNK])
            self._send(HttpRequest("POST", X_UPLOAD, {**h, "Content-Type": ctype}, None, f"media upload APPEND {i}", data=body,
                                   timeout=300), f"x media APPEND {i}")
        fin = self._send(HttpRequest("POST", X_UPLOAD, h, None, "media upload FINALIZE",
                                     form_body={"command": "FINALIZE", "media_id": mid}), "x media FINALIZE").body
        info, waited = _x_processing(fin), 0.0
        for _ in range(self.max_status_polls):
            state = (info.get("state") or "succeeded") if info else "succeeded"
            if state == "succeeded":
                return mid
            if state == "failed":
                err = info.get("error") or {}
                raise AdapterError("validation", f"x media processing failed: {err.get('message') or err.get('name') or info}")
            wait = float(info.get("check_after_secs") or 2)
            if waited + wait > self.max_wait_s:
                break
            self._sleep(wait)
            waited += wait
            st = self._send(HttpRequest("GET", f"{X_UPLOAD}?command=STATUS&media_id={mid}", h, None, "media upload STATUS"),
                            "x media STATUS").body
            info = _x_processing(st) or {"state": "succeeded"}
        raise AdapterError("retryable", f"x media {mid}: still processing after {int(waited)} s")

    @staticmethod
    def _has_video(v: dict) -> bool:
        edl = v.get("edl") or {}
        return bool(v.get("render_path") or (edl.get("output") and edl.get("segments")))

    def publish(self, v, account, idempotency_key):
        token = resolve_token(account["credential_ref"])
        req = self.plan_requests(v, account, "", token)[-1]
        if v.get("platform_media_id"):
            req.json_body["media"]["media_ids"] = [v["platform_media_id"]]
        elif self._has_video(v):
            req.json_body["media"]["media_ids"] = [self._upload_media(v, token)]  # raises rather than post without it
        else:  # a text post: there is no video for this one
            req.json_body.pop("media")
        d = self._send(req, "x create post").body.get("data", {})
        handle = account["username_normalized"]
        return PublishResult("published", d.get("id", ""), f"https://x.com/{handle}/status/{d.get('id', '')}",
                             {**d, **({"media_ids": req.json_body["media"]["media_ids"]} if "media" in req.json_body else {})})


class TwitchAdapter(BaseAdapter):
    platform = "twitch"
    supports_video_publish = False
    official_docs = ["https://dev.twitch.tv/docs/api/reference/#create-channel-stream-schedule-segment"]
    requirements = ["Twitch app; OAuth scope channel:manage:schedule", "Streaming rights for any match footage"]
    app_review_blockers = ["Twitch has no general VOD/clip upload API: schedule segments only; live requires a host"]

    def plan_requests(self, v, account, media_url, token="{TOKEN}"):
        return [HttpRequest("POST", f"https://api.twitch.tv/helix/schedule/segment?broadcaster_id={account.get('stable_platform_id') or '{ID}'}",
                            {"Authorization": f"Bearer {token}", "Client-Id": "{CLIENT_ID}"},
                            {"start_time": "{RFC3339}", "timezone": "America/New_York", "duration": "120", "title": v["caption"][:140]},
                            "create schedule segment")]

    def publish(self, v, account, idempotency_key):
        raise AdapterError("blocked", "Twitch: schedule segments only; enable after channel OAuth")


class SchedulingProviderAdapter(BaseAdapter):
    """Fallback for an authorized third-party scheduler (configure SCHEDULER_API_BASE). Disabled by default."""
    platform = "scheduler"
    requirements = ["Signed agreement + API key with an authorized scheduling partner", "Each PLN account connected in that provider by an admin"]
    app_review_blockers = ["No scheduling provider configured"]

    def plan_requests(self, v, account, media_url, token="{TOKEN}"):
        base = os.environ.get("SCHEDULER_API_BASE", "https://scheduler.example.invalid")
        return [HttpRequest("POST", f"{base}/posts", {"Authorization": f"Bearer {token}"},
                            {"profile": account["account_id"], "text": _caption(v), "media_url": media_url}, "create scheduled post")]

    def publish(self, v, account, idempotency_key):
        raise AdapterError("blocked", "scheduling provider not configured")


ADAPTERS = {a.platform: a for a in (LinkedInAdapter, FacebookPageAdapter, InstagramAdapter, TikTokAdapter,
                                    YouTubeAdapter, XAdapter, TwitchAdapter)}


def get_adapter(platform: str, transport=None, settings=None, db=None) -> BaseAdapter:
    return ADAPTERS[platform](transport=transport, settings=settings, db=db)
