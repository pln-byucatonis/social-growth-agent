"""Community Manager: pull comments and mentions, triage them, draft replies a person approves, escalate what needs a human.

* Ingestion — Instagram media comments (with replies), Facebook Page post comments, Instagram tags and Facebook Page
  tagged posts (mentions), and YouTube comment threads on the channel's recent videos. Graph `paging.next` is followed
  up to `max_pages`. A frequent pass (every 15 min from the worker tick) adds new comments on the last 14 days of
  posts; the full 90-day pass runs with the 6-hourly refresh. Re-fetching never overwrites a classification or decision.
* Triage — rules from config/community.json, top to bottom, first match wins: threats, safety, legal and
  business enquiries are escalated (no public reply is drafted); spam is flagged; the rest get a priority.
* Replies — for comments that get one, the model drafts in the brand voice and a second call rates the risk
  (pln_agent/community_llm.py); high risk escalates. Otherwise, or when the model fails, fixed templates that may only
  use links set in the config. A draft with a gap is marked `needs_answer`. Nothing is sent (or hidden) without
  approval, and sending uses the same live gates as publishing (dry-run, publishing enabled, emergency stop,
  per-account authorization): otherwise it is simulated.
* FAQs — questions asked by several different people become content ideas for the Creative Director.
"""
from __future__ import annotations

import json
import re
import statistics
import urllib.parse
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .adapters.base import HttpRequest, urllib_transport
from .config import CONFIG_DIR, Settings
from .db import DB, now_iso

STOP = set("a an the and or but to of in on at for with is are was were be been it this that these those i you he she "
           "they we me my your his her their our us do does did can could would should will just so what when where who "
           "why how which there here from about up out if not no yes im its it's dont don't get got".split())
PERMISSION_HINT = {
    "instagram": "needs instagram_manage_comments: add it to the Facebook Login configuration and reconnect Meta",
    "facebook": "needs pages_read_user_content: add it to the Facebook Login configuration and reconnect Meta",
}


def config(db: DB | None = None) -> dict:
    from .team_params import get
    cfg = json.loads((CONFIG_DIR / "community.json").read_text())
    for k in ("lookback_days", "post_lookback_days", "faq_min_people", "max_posts_per_account"):
        cfg[k] = get(db, "community", k, cfg[k])
    return cfg


# ---- triage ---------------------------------------------------------------------------------------

def classify(text: str, cfg: dict | None = None) -> dict:
    cfg = cfg or config()
    t = (text or "").strip().lower()
    cat = next((c for c in cfg["categories"] if any(re.search(p, t) for p in c["patterns"])), None)
    pos = sum(t.count(w) for w in cfg["sentiment"]["positive"])
    neg = sum(t.count(w) for w in cfg["sentiment"]["negative"])
    sentiment = "positive" if pos > neg else "negative" if neg > pos else "neutral"
    if cat is None:
        return {"category": "other", "label": "Other", "escalate": False, "priority": 3, "sentiment": sentiment,
                "route": "", "reply": False}
    return {"category": cat["key"], "label": cat["label"], "escalate": bool(cat.get("escalate")),
            "priority": int(cat["priority"]), "sentiment": sentiment, "route": cat.get("route", ""),
            "reply": cat.get("reply", True) and not cat.get("escalate")}


def draft_reply(category: str, brand_id: str, brand_name: str, cfg: dict | None = None) -> tuple[str, list[str]]:
    """(draft, gaps). Gaps name the config links the draft needs; the draft never invents them."""
    cfg = cfg or config()
    tpl = cfg["templates"].get(category)
    if not tpl:
        return "", []
    links = {k: v for k, v in (cfg["links"].get(brand_id) or {}).items() if not k.startswith("_")}
    gaps = [k for k in re.findall(r"{(\w+)}", tpl) if k != "brand" and not links.get(k)]
    text = tpl.format(brand=brand_name, **{k: links.get(k) or f"[add {k} link for {brand_name}]"
                                           for k in re.findall(r"{(\w+)}", tpl) if k != "brand"})
    return text, gaps


def _brand_names() -> dict:
    return {b["brand_id"]: b["name"] for b in json.loads((CONFIG_DIR / "brands.json").read_text())["brands"]}


TEMPLATE_RISK = {"complaint": "medium"}  # a person should read how we answer criticism, even a fixed line


def triage(db: DB, comment: dict, cfg: dict, names: dict, drafter=None) -> dict:
    """Rules first; then, for comments that get a reply, the model's draft and its risk check (template fallback)."""
    c = classify(comment["text"], cfg)
    changes = {"category": c["category"], "sentiment": c["sentiment"], "priority": c["priority"] - (1 if (comment.get("like_count") or 0) >= 25 and c["priority"] > 0 else 0)}
    if c["escalate"]:
        changes.update({"status": "escalated", "escalation": f"{c['label']} → {c['route']}",
                        "risk": {"risk": "high", "reasons": [c["label"]], "checked_by": "rules"}})
    elif c["category"] in ("spam",):
        changes.update({"status": "flagged_spam"})
    elif c["reply"]:
        d = drafter.draft(comment, c["category"]) if drafter is not None and drafter.wants(c["category"], comment) else None
        if d and d["risk"]["risk"] == "high":
            changes.update({"status": "escalated", "draft_reply": d["reply"], "draft_source": "llm", "risk": d["risk"],
                            "escalation": "Risky reply → a person: " + "; ".join(d["risk"]["reasons"])[:300]})
        elif d:
            changes.update({"status": "needs_answer" if d["needs_info"] else "drafted", "draft_reply": d["reply"],
                            "draft_gaps": [d["needs_info"]] if d["needs_info"] else [], "draft_source": "llm", "risk": d["risk"]})
        else:
            text, gaps = draft_reply(c["category"], comment.get("brand_id") or "", names.get(comment.get("brand_id") or "", "PLN"), cfg)
            if text:
                changes.update({"status": "needs_answer" if gaps or c["category"] == "question" else "drafted",
                                "draft_reply": text, "draft_gaps": gaps, "draft_source": "template",
                                "risk": {"risk": TEMPLATE_RISK.get(c["category"], "low"), "reasons": ["fixed template"],
                                         "checked_by": "rules"}})
            else:
                changes.update({"status": "no_action"})
    else:
        changes.update({"status": "no_action"})
    return changes


# ---- ingestion ------------------------------------------------------------------------------------

class CommentsError(Exception):
    pass


def _ts(v) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00").replace("+0000", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


class MetaComments:
    """Instagram + Facebook comments, mentions, replies and hiding. `transport` is injectable for tests."""

    def __init__(self, transport=None, max_pages: int = 5):
        from .oauth import META_VERSION
        self.transport = transport or urllib_transport
        self.base = f"https://graph.facebook.com/{META_VERSION}"
        self.max_pages = max_pages

    def _fetch(self, url: str) -> dict:
        resp = self.transport(HttpRequest("GET", url, {"Accept": "application/json"}, purpose="read comments"))
        if resp.status >= 300:
            err = (resp.body or {}).get("error") or {}
            perm = err.get("code") in (10, 200, 190) or "permission" in str(err.get("message", "")).lower()
            raise CommentsError(("permission: " if perm else "") + f"HTTP {resp.status} {err.get('message') or resp.body}"[:300])
        return resp.body or {}

    def _get(self, path: str, params: dict, token: str) -> dict:
        return self._fetch(f"{self.base}/{path}?" + urllib.parse.urlencode({**params, "access_token": token}))

    def _paged(self, path: str, params: dict, token: str, since: datetime | None = None, at_key: str = "") -> list[dict]:
        """Follow `paging.next` up to max_pages; stop early once a page reaches items older than `since`."""
        body = self._get(path, params, token)
        data, pages = list(body.get("data") or []), 1
        while pages < self.max_pages:
            nxt = (body.get("paging") or {}).get("next") or ""
            if not nxt.startswith("https://graph.facebook.com/"):
                break
            if since and at_key and data and (t := _ts(data[-1].get(at_key))) and t < since:
                break
            if "access_token=" not in nxt:
                nxt += ("&" if "?" in nxt else "?") + urllib.parse.urlencode({"access_token": token})
            body = self._fetch(nxt)
            data += body.get("data") or []
            pages += 1
        return data

    def post(self, path: str, params: dict, token: str) -> dict:
        resp = self.transport(HttpRequest("POST", f"{self.base}/{path}", {"Accept": "application/json"},
                                          form_body={**params, "access_token": token}, purpose="reply to comment"))
        if resp.status >= 300:
            err = (resp.body or {}).get("error") or {}
            raise CommentsError(f"HTTP {resp.status} {err.get('message') or resp.body}"[:300])
        return resp.body or {}

    def instagram(self, media_id: str, token: str) -> list[dict]:
        out = []
        for c in self._paged(f"{media_id}/comments", {"fields": "id,text,username,timestamp,like_count,"
                                                                "replies{id,text,username,timestamp,like_count}", "limit": 50}, token):
            out.append({"id": c["id"], "parent": "", "author": c.get("username", ""), "text": c.get("text", ""),
                        "at": c.get("timestamp"), "likes": c.get("like_count") or 0})
            for r in (c.get("replies") or {}).get("data") or []:
                out.append({"id": r["id"], "parent": c["id"], "author": r.get("username", ""), "text": r.get("text", ""),
                            "at": r.get("timestamp"), "likes": r.get("like_count") or 0})
        return out

    def facebook(self, post_id: str, token: str) -> list[dict]:
        out = []
        for c in self._paged(f"{post_id}/comments", {"fields": "id,message,from{id,name},created_time,like_count,"
                                                               "comments{id,message,from{id,name},created_time,like_count}",
                                                     "filter": "toplevel", "limit": 50}, token):
            out.append({"id": c["id"], "parent": "", "author": (c.get("from") or {}).get("name", ""),
                        "author_id": (c.get("from") or {}).get("id", ""), "text": c.get("message", ""),
                        "at": c.get("created_time"), "likes": c.get("like_count") or 0})
            for r in (c.get("comments") or {}).get("data") or []:
                out.append({"id": r["id"], "parent": c["id"], "author": (r.get("from") or {}).get("name", ""),
                            "author_id": (r.get("from") or {}).get("id", ""), "text": r.get("message", ""),
                            "at": r.get("created_time"), "likes": r.get("like_count") or 0})
        return out

    def instagram_mentions(self, ig_user_id: str, token: str, since: datetime | None = None) -> list[dict]:
        """Media other accounts tagged us in (`/{ig-user-id}/tags`, instagram_manage_comments)."""
        rows = self._paged(f"{ig_user_id}/tags", {"fields": "id,caption,username,timestamp,permalink,media_type,"
                                                             "media_url,thumbnail_url,like_count", "limit": 50},
                           token, since, "timestamp")
        return [{"id": m["id"], "parent": "", "author": m.get("username", ""), "text": m.get("caption") or "",
                 "at": m.get("timestamp"), "likes": m.get("like_count") or 0, "kind": "mention", "post_id": m["id"],
                 "context": {"permalink": m.get("permalink", ""), "thumbnail": m.get("thumbnail_url") or m.get("media_url") or "",
                             "caption": (m.get("caption") or "")[:300]}}
                for m in rows if not since or not (t := _ts(m.get("timestamp"))) or t >= since]

    def facebook_mentions(self, page_id: str, token: str, since: datetime | None = None) -> list[dict]:
        """Posts that tag the Page (`/{page-id}/tagged`, pages_read_user_content)."""
        rows = self._paged(f"{page_id}/tagged", {"fields": "id,message,from{id,name},created_time,permalink_url,full_picture",
                                                 "limit": 50}, token, since, "created_time")
        return [{"id": m["id"], "parent": "", "author": (m.get("from") or {}).get("name", ""),
                 "author_id": (m.get("from") or {}).get("id", ""), "text": m.get("message") or "", "at": m.get("created_time"),
                 "likes": 0, "kind": "mention", "post_id": m["id"],
                 "context": {"permalink": m.get("permalink_url", ""), "thumbnail": m.get("full_picture") or "",
                             "caption": (m.get("message") or "")[:300]}}
                for m in rows if not since or not (t := _ts(m.get("created_time"))) or t >= since]

    def reply(self, c: dict, acc: dict, text: str, token: str) -> dict:
        if c.get("kind") == "mention" and c["platform"] == "instagram":  # a caption mention: answer through the mentions edge
            return self.post(f"{acc['stable_platform_id']}/mentions", {"media_id": c["platform_comment_id"], "message": text}, token)
        edge = "replies" if c["platform"] == "instagram" else "comments"
        return self.post(f"{c['platform_comment_id']}/{edge}", {"message": text}, token)

    def hide(self, c: dict, token: str) -> dict:
        key = "hide" if c["platform"] == "instagram" else "is_hidden"
        return self.post(c["platform_comment_id"], {key: "true"}, token)


YT = "https://www.googleapis.com/youtube/v3"


class YouTubeComments:
    """YouTube comment threads on the channel's recent videos; replies with comments.insert (needs youtube.force-ssl)."""

    def __init__(self, transport=None, max_pages: int = 5):
        self.transport = transport or urllib_transport
        self.max_pages = max_pages

    def _req(self, method: str, path: str, params: dict, token: str, body: dict | None = None) -> dict:
        resp = self.transport(HttpRequest(method, f"{YT}/{path}?" + urllib.parse.urlencode(params),
                                          {"Authorization": f"Bearer {token}", "Accept": "application/json"},
                                          json_body=body, purpose="youtube comments"))
        if resp.status >= 300:
            err = (resp.body or {}).get("error") or {}
            perm = resp.status in (401, 403)
            raise CommentsError(("permission: " if perm else "") + f"HTTP {resp.status} {err.get('message') or resp.body}"[:300])
        return resp.body or {}

    def recent_videos(self, channel_id: str, token: str, since: datetime) -> list[dict]:
        """The uploads playlist (UU + the channel id after 'UC'), newest first, back to `since`."""
        if not channel_id.startswith("UC"):
            return []
        b = self._req("GET", "playlistItems", {"part": "snippet,contentDetails", "playlistId": "UU" + channel_id[2:],
                                               "maxResults": 25}, token)
        out = []
        for it in b.get("items") or []:
            cd, sn = it.get("contentDetails") or {}, it.get("snippet") or {}
            t = _ts(cd.get("videoPublishedAt") or sn.get("publishedAt"))
            if t and t < since:
                continue
            out.append({"video_id": cd.get("videoId") or (sn.get("resourceId") or {}).get("videoId"), "title": sn.get("title", ""),
                        "thumbnail": ((sn.get("thumbnails") or {}).get("default") or {}).get("url", "")})
        return [v for v in out if v["video_id"]]

    def threads(self, video_id: str, token: str) -> list[dict]:
        params = {"part": "snippet,replies", "videoId": video_id, "maxResults": 100, "order": "time", "textFormat": "plainText"}
        out, pages = [], 0
        while pages < self.max_pages:
            b = self._req("GET", "commentThreads", params, token)
            pages += 1
            for th in b.get("items") or []:
                top = (th.get("snippet") or {}).get("topLevelComment") or {}
                out.append(self._row(top, ""))
                for r in (th.get("replies") or {}).get("comments") or []:
                    out.append(self._row(r, top.get("id", "")))
            if not b.get("nextPageToken"):
                break
            params = {**params, "pageToken": b["nextPageToken"]}
        return out

    @staticmethod
    def _row(c: dict, parent: str) -> dict:
        sn = c.get("snippet") or {}
        return {"id": c.get("id", ""), "parent": parent, "author": (sn.get("authorDisplayName") or "").lstrip("@"),
                "author_id": (sn.get("authorChannelId") or {}).get("value", ""),
                "text": sn.get("textOriginal") or sn.get("textDisplay") or "", "at": sn.get("publishedAt"),
                "likes": sn.get("likeCount") or 0}

    def reply(self, c: dict, acc: dict, text: str, token: str) -> dict:
        parent = c["platform_comment_id"] if not c.get("parent_id") else c["parent_id"].split(":", 1)[1]
        return self._req("POST", "comments", {"part": "snippet"}, token,
                         {"snippet": {"parentId": parent, "textOriginal": text}})

    def hide(self, c: dict, token: str) -> dict:
        return self._req("POST", "comments/setModerationStatus", {"id": c["platform_comment_id"], "moderationStatus": "rejected"}, token)


def _ours(acc: dict, c: dict) -> bool:
    handles = {(acc.get("username_normalized") or "").lower().lstrip("@"), (acc.get("username_original") or "").lower().lstrip("@")}
    return (c.get("author") or "").lower().lstrip("@") in handles - {""} or (
        bool(acc.get("stable_platform_id")) and c.get("author_id") == acc.get("stable_platform_id"))


def _store(db: DB, acc: dict, rows: list[dict], post_id: str, brand_id: str, context: dict, cfg: dict, names: dict,
           drafter, incremental: bool) -> tuple[int, int]:
    """Insert new comments with their triage; existing ones keep every decision. Returns (seen, new)."""
    replied_parents = {r["parent"] for r in rows if r["parent"] and _ours(acc, r)}
    texts = {r["id"]: r["text"] for r in rows}
    ids = [f"{acc['platform']}:{r['id']}" for r in rows]
    have = {x["comment_id"]: x for x in db.query(
        f"SELECT comment_id, status FROM comments WHERE comment_id IN ({','.join('?' for _ in ids)})", ids)} if ids else {}
    new = 0
    for r in rows:
        cid = f"{acc['platform']}:{r['id']}"
        existing = have.get(cid)
        if existing:
            ch = {} if incremental else {"like_count": r["likes"], "fetched_at": now_iso()}
            if r["id"] in replied_parents and existing["status"] not in ("replied", "escalated"):
                ch["status"] = "replied"
            if ch:
                db.update("comments", "comment_id", cid, ch)
            continue
        kind = r.get("kind") or ("reply" if r["parent"] else "comment")
        row = {"comment_id": cid, "account_id": acc["account_id"], "brand_id": brand_id or acc["brand_id"],
               "platform": acc["platform"], "platform_post_id": r.get("post_id") or post_id, "platform_comment_id": r["id"],
               "parent_id": f"{acc['platform']}:{r['parent']}" if r["parent"] else "", "author": r["author"],
               "text": r["text"], "created_at": r["at"], "like_count": r["likes"], "fetched_at": now_iso(),
               "is_ours": _ours(acc, r), "kind": kind, "context": r.get("context") or context}
        tri = {**row, "parent_text": texts.get(r["parent"], "")}
        if row["is_ours"]:
            row.update({"status": "own", "category": "own", "priority": 9})
        elif r["id"] in replied_parents:
            row.update({**triage(db, tri, cfg, names), "status": "replied"})
        elif r["parent"]:  # replies to other fans: triage for escalation only
            t = triage(db, tri, cfg, names)
            row.update(t if t["status"] in ("escalated", "flagged_spam") else {**t, "status": "no_action", "draft_reply": ""})
        else:
            row.update(triage(db, tri, cfg, names, drafter))
        db.insert("comments", row)
        new += 1
    return len(rows), new


def ingest(db: DB, transport=None, now: datetime | None = None, actor: str = "community", token_for=None,
           days: int | None = None, incremental: bool = False, llm=None) -> dict:
    """Fetch comments (and mentions) for recent posts on every connected Instagram / Facebook / YouTube account.
    days: post window (default post_lookback_days). incremental: only add comments we don't have yet."""
    from .community_llm import Drafter
    from .oauth import access_token
    cfg, names = config(db), _brand_names()
    now = now or datetime.now(timezone.utc)
    token_for = token_for or (lambda ref: access_token(ref))
    pages = int(cfg.get("max_pages", 5))
    meta, yt = MetaComments(transport, pages), YouTubeComments(transport, pages)
    drafter = Drafter(db, cfg, names, llm)
    since = now - timedelta(days=days or cfg["post_lookback_days"])
    cutoff = since.replace(microsecond=0).isoformat()
    out = {"accounts": {}, "errors": {}, "new": 0, "llm_calls": 0}
    for acc in db.all("accounts", "platform IN ('instagram','facebook','youtube') AND verification_status='oauth_connected'"):
        ref = acc.get("credential_ref") or ""
        if not ref.startswith("vault:"):
            continue
        try:
            token = token_for(ref[len("vault:"):])
        except (LookupError, PermissionError) as e:
            out["errors"][acc["account_id"]] = str(e)
            continue
        posts = db.query("SELECT platform_post_id, brand_id, caption, permalink FROM posts WHERE account_id=? AND published_at >= ? "
                         "ORDER BY published_at DESC", [acc["account_id"], cutoff])[:cfg["max_posts_per_account"]]
        targets = [(p["platform_post_id"], p.get("brand_id") or acc["brand_id"],
                    {"caption": (p.get("caption") or "")[:300], "permalink": p.get("permalink") or ""}) for p in posts]
        new = seen = 0
        try:
            if acc["platform"] == "youtube":
                known = {t[0] for t in targets}
                if acc.get("stable_platform_id"):
                    targets += [(v["video_id"], acc["brand_id"], {"title": v["title"], "caption": v["title"], "thumbnail": v["thumbnail"],
                                                                  "permalink": f"https://www.youtube.com/watch?v={v['video_id']}"})
                                for v in yt.recent_videos(acc["stable_platform_id"], token, since) if v["video_id"] not in known]
                for pid, brand, ctx in targets[:cfg["max_posts_per_account"]]:
                    s_, n_ = _store(db, acc, yt.threads(pid, token), pid, brand, ctx, cfg, names, drafter, incremental)
                    seen, new = seen + s_, new + n_
            else:
                for pid, brand, ctx in targets:
                    s_, n_ = _store(db, acc, getattr(meta, acc["platform"])(pid, token), pid, brand, ctx, cfg, names, drafter, incremental)
                    seen, new = seen + s_, new + n_
        except CommentsError as e:
            msg = str(e)
            hint = PERMISSION_HINT.get(acc["platform"])
            out["errors"][acc["account_id"]] = (hint + f" ({msg})") if hint and msg.startswith("permission") else msg
        if cfg.get("mentions", True) and acc["platform"] in ("instagram", "facebook") and acc.get("stable_platform_id"):
            try:
                rows = getattr(meta, f"{acc['platform']}_mentions")(acc["stable_platform_id"], token, since)
                s_, n_ = _store(db, acc, rows, "", acc["brand_id"], {}, cfg, names, drafter, incremental)
                seen, new = seen + s_, new + n_
            except CommentsError as e:
                out["errors"].setdefault(acc["account_id"], f"mentions: {e}")
        out["accounts"][acc["account_id"]] = {"posts": len(targets), "comments_seen": seen, "new": new}
        out["new"] += new
    out["llm_calls"] = drafter.calls
    db.audit(actor, "comments_ingested", "comments", "", {k: v for k, v in out.items() if k != "accounts"}
             | {"n_accounts": len(out["accounts"]), "incremental": incremental})
    return out


FREQUENT_KEY = "community:frequent_at"


def due(db: DB, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    last = db.kv_get(FREQUENT_KEY, "") or ""
    every = int(config(db).get("frequent_every_min", 15))
    return not last or last <= (now - timedelta(minutes=every)).replace(microsecond=0).isoformat()


def run_due(db: DB, settings: Settings | None = None, now: datetime | None = None, transport=None, token_for=None,
            actor: str = "worker", llm=None) -> dict | str:
    """The frequent pass, every frequent_every_min minutes from the worker tick: new comments only, posts from the
    last frequent_post_days days. The 90-day pass (with like counts) stays in the 6-hourly refresh."""
    now = now or datetime.now(timezone.utc)
    if not due(db, now):
        return "not due"
    db.kv_set(FREQUENT_KEY, now.replace(microsecond=0).isoformat(), actor)
    return run_frequent(db, now, transport, token_for, actor, llm)


def every_min(db: DB) -> int:
    """How often the frequent pass runs (the worker's job registry reads this every tick: pln_agent/jobs.py). From
    config/community.json only: it isn't a team parameter, and config(db) would cost four settings reads a minute."""
    return int(json.loads((CONFIG_DIR / "community.json").read_text()).get("frequent_every_min", 15))


def run_frequent(db: DB, now: datetime | None = None, transport=None, token_for=None, actor: str = "worker", llm=None) -> dict:
    """The frequent pass itself, no timing guard (the worker's job registry decides when it is due)."""
    now = now or datetime.now(timezone.utc)
    r = ingest(db, transport, now, actor, token_for, days=int(config(db).get("frequent_post_days", 14)), incremental=True, llm=llm)
    return {k: v for k, v in r.items() if k in ("new", "errors", "llm_calls")}


# ---- decisions ------------------------------------------------------------------------------------

HIDEABLE = ("comment", "reply", "", None)  # mentions are other people's posts: nothing of ours to hide


def decide(db: DB, comment_id: str, action: str, actor: str, text: str | None = None, note: str = "") -> dict:
    """action: approve | ignore | escalate | reopen | edit | hide. Approving stores the exact text that will be sent;
    edit saves a new draft; hide queues hiding the comment (spam, abuse) under the same gates as a reply."""
    c = db.get("comments", "comment_id", comment_id)
    if not c:
        raise KeyError(comment_id)
    if action == "approve":
        body = (text if text is not None else c.get("draft_reply") or "").strip()
        if not body or "[add " in body:
            raise ValueError("reply is empty or still has a missing link placeholder")
        ch = {"status": "approved", "reply_text": body, "decided_by": actor, "decided_at": now_iso()}
        if text is not None and body != (c.get("draft_reply") or "").strip():
            ch.update({"draft_reply": body, "draft_source": "edited"})
    elif action == "edit":
        body = (text or "").strip()
        if not body:
            raise ValueError("write the reply first")
        ch = {"draft_reply": body, "draft_source": "edited", "draft_gaps": [],
              "status": "drafted" if c["status"] in ("needs_answer", "drafted", "no_action") else c["status"]}
    elif action == "hide":
        if c.get("kind") not in HIDEABLE:
            raise ValueError("a mention is someone else's post: it can't be hidden from here")
        if c.get("is_ours"):
            raise ValueError("that's our own comment")
        ch = {"status": "hide_approved", "decided_by": actor, "decided_at": now_iso()}
    elif action == "ignore":
        ch = {"status": "ignored", "decided_by": actor, "decided_at": now_iso()}
    elif action == "escalate":
        ch = {"status": "escalated", "escalation": note or "escalated by " + actor, "decided_by": actor, "decided_at": now_iso()}
    elif action == "reopen":
        ch = {"status": "drafted" if c.get("draft_reply") else "needs_answer", "decided_by": actor, "decided_at": now_iso()}
    else:
        raise ValueError(action)
    db.update("comments", "comment_id", comment_id, ch)
    db.audit(actor, f"comment_{action}", "comments", comment_id, {"note": note, "text": ch.get("reply_text") or ch.get("draft_reply")})
    return {**c, **ch}


def bulk_approvable(c: dict) -> str:
    """'' when a draft may be approved in bulk, else why not."""
    if c.get("status") != "drafted":
        return f"status is {c.get('status')}"
    if c.get("draft_gaps"):
        return "draft has a gap"
    if ((c.get("risk") or {}).get("risk") or "") != "low":
        return f"risk is {(c.get('risk') or {}).get('risk') or 'unrated'}"
    if not (c.get("draft_reply") or "").strip() or "[add " in (c.get("draft_reply") or ""):
        return "draft is empty or has a placeholder"
    return ""


def bulk_approve(db: DB, comment_ids: list[str], actor: str) -> dict:
    """Approve the selected drafts as written, but only low-risk, complete ones; the rest are reported back."""
    out = {"approved": [], "skipped": {}}
    for cid in dict.fromkeys(comment_ids):
        c = db.get("comments", "comment_id", cid)
        why = "not found" if not c else bulk_approvable(c)
        if why:
            out["skipped"][cid] = why
            continue
        decide(db, cid, "approve", actor, note="bulk")
        out["approved"].append(cid)
    return out


def _api(platform: str, transport, pages: int = 5):
    return YouTubeComments(transport, pages) if platform == "youtube" else MetaComments(transport, pages)


def send_approved(db: DB, settings: Settings, transport=None, actor: str = "community", token_for=None) -> list[dict]:
    """Send approved replies and hides — live only when every publishing gate allows it, otherwise simulated."""
    from .accounts import publish_eligibility
    from .oauth import access_token
    from .workflow import kill_switch_on
    token_for = token_for or (lambda ref: access_token(ref))
    out, ks = [], kill_switch_on(db)
    for c in db.all("comments", "status IN ('approved','hide_approved')", order="priority, created_at"):
        hide = c["status"] == "hide_approved"
        acc = db.get("accounts", "account_id", c["account_id"])
        ok, reasons = publish_eligibility(acc, settings, ks)
        if not ok:
            db.update("comments", "comment_id", c["comment_id"], {"status": "simulated_hide" if hide else "simulated_reply",
                                                                 **({} if hide else {"replied_at": now_iso()}),
                                                                 "send_result": {"mode": "simulated", "why_not_live": reasons}})
            out.append({"comment_id": c["comment_id"], "mode": "simulated", "action": "hide" if hide else "reply", "why_not_live": reasons})
            continue
        api = _api(c["platform"], transport)
        try:
            token = token_for(acc["credential_ref"][len("vault:"):])
            if hide:
                api.hide(c, token)
                ch = {"status": "hidden", "send_result": {"mode": "live", "action": "hide"}}
                rid = None
            else:
                body = api.reply(c, acc, c["reply_text"], token)
                rid = body.get("id")
                ch = {"status": "replied", "replied_at": now_iso(), "send_result": {"mode": "live", "id": rid}}
            db.update("comments", "comment_id", c["comment_id"], ch)
            out.append({"comment_id": c["comment_id"], "mode": "live", "action": "hide" if hide else "reply", "id": rid})
        except (CommentsError, LookupError) as e:
            db.update("comments", "comment_id", c["comment_id"], {"send_result": {"mode": "live", "error": str(e)}})
            out.append({"comment_id": c["comment_id"], "mode": "live", "error": str(e)})
    if out:
        db.audit(actor, "comment_replies_sent", "comments", "", {"n": len(out), "live": sum(1 for o in out if o["mode"] == "live")})
    return out


# ---- reporting ------------------------------------------------------------------------------------

def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9']+", (text or "").lower()) if w not in STOP and len(w) > 2]


def faqs(db: DB, days: int = 30, min_people: int | None = None, now: datetime | None = None) -> list[dict]:
    """Questions several different people asked, grouped by brand and their most distinctive shared word pair."""
    min_people = min_people or config(db)["faq_min_people"]
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).replace(microsecond=0).isoformat()
    qs = db.query("SELECT comment_id, brand_id, author, text, category FROM comments WHERE created_at >= ? AND is_ours=? "
                  "AND category IN ('question','where_to_watch','athlete_interest')", [since, False])
    groups: dict[tuple, dict] = {}
    for q in qs:
        ws = _words(q["text"])
        keys = {" ".join(sorted(p)) for p in zip(ws, ws[1:])} | set(ws)
        for k in keys:
            g = groups.setdefault((q["brand_id"], q["category"], k), {"people": set(), "examples": []})
            g["people"].add(q["author"])
            if len(g["examples"]) < 3:
                g["examples"].append(q["text"])
    out = []
    for (brand, cat, key), g in sorted(groups.items(), key=lambda kv: (-len(kv[1]["people"]), -len(kv[0][2]))):
        if len(g["people"]) < min_people:
            continue
        # one entry per cluster of askers: skip a topic mostly asked by people an earlier topic already covers
        if any(o["brand_id"] == brand and o["category"] == cat and len(g["people"] & o["_people"]) >= 0.5 * len(g["people"])
               for o in out):
            continue
        out.append({"brand_id": brand, "category": cat, "topic": key, "people": len(g["people"]), "examples": g["examples"],
                    "_people": g["people"],
                    "idea": f"Answer it on camera: a short post on \"{g['examples'][0][:80]}\" — {len(g['people'])} people asked in {days} days."})
    for o in out:
        o.pop("_people")
    return out[:15]


def summary(db: DB, days: int | None = None, now: datetime | None = None) -> dict:
    days = days or config(db)["lookback_days"]
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).replace(microsecond=0).isoformat()
    rows = db.query("SELECT * FROM comments WHERE created_at >= ? AND is_ours=?", [since, False])
    by_status, by_cat, sent = defaultdict(int), defaultdict(int), defaultdict(lambda: {"n": 0, "neg": 0})
    waits = []
    for r in rows:
        by_status[r["status"]] += 1
        by_cat[r["category"]] += 1
        sent[r["account_id"]]["n"] += 1
        sent[r["account_id"]]["neg"] += r["sentiment"] == "negative"
        if r.get("replied_at") and r.get("created_at"):
            try:
                a = datetime.fromisoformat(str(r["created_at"]).replace("Z", "+00:00").replace("+0000", "+00:00"))
                b = datetime.fromisoformat(str(r["replied_at"]))
                waits.append((b - a).total_seconds() / 3600)
            except ValueError:
                pass
    return {"days": days, "comments": len(rows), "by_status": dict(by_status), "by_category": dict(by_cat),
            "open_escalations": by_status.get("escalated", 0), "awaiting_approval": by_status.get("drafted", 0) + by_status.get("needs_answer", 0),
            "median_reply_hours": round(statistics.median(waits), 1) if waits else None,
            "negative_share": {a: round(v["neg"] / v["n"], 2) for a, v in sent.items() if v["n"] >= 10}}


OPEN = ("escalated", "needs_answer", "drafted", "approved", "hide_approved")
UNANSWERED = ("escalated", "needs_answer", "drafted")


def queue(db: DB, status: tuple[str, ...] = OPEN, limit: int = 200) -> list[dict]:
    marks = ",".join("?" for _ in status)
    return db.query(f"SELECT * FROM comments WHERE status IN ({marks}) ORDER BY priority, like_count DESC, created_at DESC",
                    list(status))[:limit]


def inbox(db: DB, status: tuple[str, ...] = OPEN, account: str = "", brand: str = "", platform: str = "", kind: str = "",
          risk: str = "", limit: int = 200) -> list[dict]:
    """The desk: filtered queue, each row with its thread context (post caption / link, the comment it answers)."""
    where, params = [f"status IN ({','.join('?' for _ in status)})"], list(status)
    for col, v in (("account_id", account), ("brand_id", brand), ("platform", platform)):
        if v:
            where.append(f"{col}=?")
            params.append(v)
    if kind:
        where.append("(kind=? OR (kind IS NULL AND ?='comment'))" if kind == "comment" else "kind=?")
        params += [kind, kind] if kind == "comment" else [kind]
    rows = [db.decode("comments", r) for r in
            db.query(f"SELECT * FROM comments WHERE {' AND '.join(where)} ORDER BY priority, like_count DESC, created_at DESC", params)]
    if risk:
        rows = [r for r in rows if ((r.get("risk") or {}).get("risk") or "unrated") == risk]
    rows = rows[:limit]
    parents = [r["parent_id"] for r in rows if r.get("parent_id")]
    ptext = {p["comment_id"]: p for p in db.query(
        f"SELECT comment_id, author, text FROM comments WHERE comment_id IN ({','.join('?' for _ in parents)})", parents)} if parents else {}
    need = list({r["platform_post_id"] for r in rows if not r.get("context") and r.get("platform_post_id")})
    posts = {p["platform_post_id"]: p for p in db.query(
        f"SELECT platform_post_id, caption, permalink FROM posts WHERE platform_post_id IN ({','.join('?' for _ in need)})", need)} if need else {}
    for r in rows:
        r["kind"] = r.get("kind") or ("reply" if r.get("parent_id") else "comment")
        if not r.get("context") and (p := posts.get(r.get("platform_post_id"))):
            r["context"] = {"caption": (p.get("caption") or "")[:300], "permalink": p.get("permalink") or ""}
        r["context"] = r.get("context") or {}
        r["parent"] = ptext.get(r.get("parent_id") or "")
        r["bulk_ok"] = not bulk_approvable(r)
    return rows


def sla(db: DB, now: datetime | None = None) -> dict:
    """Open work at a glance: counts by status, and how long the oldest unanswered comment has waited."""
    now = now or datetime.now(timezone.utc)
    counts = {r["status"]: r["n"] for r in db.query("SELECT status, COUNT(*) AS n FROM comments WHERE is_ours=? GROUP BY status", [False])}
    marks = ",".join("?" for _ in UNANSWERED)
    oldest, who = None, None
    for r in db.query(f"SELECT comment_id, created_at, fetched_at FROM comments WHERE status IN ({marks})", list(UNANSWERED)):
        t = _ts(r.get("created_at")) or _ts(r.get("fetched_at"))
        if t and (oldest is None or t < oldest):
            oldest, who = t, r["comment_id"]
    hours = round((now - oldest).total_seconds() / 3600, 1) if oldest else None
    cut = (now - timedelta(hours=int(config(db).get("escalation_alert_hours", 12)))).replace(microsecond=0).isoformat()
    old_esc = (db.one("SELECT COUNT(*) AS n FROM comments WHERE status='escalated' AND COALESCE(decided_at, created_at) < ?", [cut]) or {}).get("n", 0)
    return {"by_status": counts, "unanswered": sum(counts.get(s, 0) for s in UNANSWERED), "oldest_unanswered_hours": hours,
            "oldest_comment_id": who, "escalated_over_alert": old_esc}


def refresh(db: DB, settings: Settings, transport=None, actor: str = "community") -> dict:
    r = ingest(db, transport, actor=actor)
    r["faqs"] = faqs(db)
    db.kv_set("community:faqs", json.dumps(r["faqs"]), actor)
    return r
