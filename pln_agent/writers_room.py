"""Writers' room: Claude writes the copy for every new draft on a worked account.

For each post: five drafts, each from a different angle (stakes, the absurd premise, POV, debate, payoff tease), written
only from what the clip shows (the Scout's moment, the clip's transcript and machine caption, the annotated moments).
A second pass — the critic — scores every draft on hook strength, specificity, accuracy to the clip and payoff, and
rejects any that invents a fact, names an athlete, uses a number, or sells. The best draft goes on the post (hook,
caption, CTA and the burned-in opening text) and the post is rendered. Below the quality bar the post is sent back
(needs_fix) instead of reaching the queue. All five drafts and their scores stay on the post page, and a reviewer can
switch to another with one click.

Runs on the task runner (the CodeBuild job), never on a page request.
"""
from __future__ import annotations

import json
import re
import string

from .db import DB, now_iso

ANGLES = ["stakes: what is about to be won or lost", "the absurd premise of the sport itself",
          "POV: put the viewer in the seat", "debate: a question people will argue about in the comments",
          "payoff tease: promise the moment without giving it away"]
BAR = 6.5  # average critic score (0-10) a draft needs to go out for review
VOICE_FALLBACK = "confident, funny, specific sports social voice"

WRITER = """You write Instagram Reel / TikTok / YouTube Shorts copy for sports clips. Write FIVE drafts, one per angle below.
Rules for every draft:
- hook: 2 to 5 words shown big on screen in the first seconds. Specific to THIS clip, no brand names, no digits or numbers.
- caption: one or two short sentences that set up the moment, then one question that invites comments. No digits,
  no hashtags, no emojis, never name an athlete, no betting or "go bet" language.
- cta: one short line (share it / follow for the next one / tag someone).
- Use only facts in the clip description. Do not invent results, scores, times or quotes.
Angles: {angles}
Reply with JSON only: {{"drafts": [{{"angle": "...", "hook": "...", "caption": "...", "cta": "..."}}]}}"""

CRITIC = """You are the critic in a sports social writers' room. Score each draft 0-10 on: hook (stops the scroll),
specific (about THIS clip, not any clip), accurate (only facts in the clip description; 0 if anything is invented),
payoff (makes people watch to the end or comment). Disqualify (dq=true) any draft with a number, an athlete's name,
a brand name in the hook, or betting language.
List in "invented" every detail a draft states that the clip description does not support (a crowd that isn't
mentioned, a door handle, a season, a title, a rule): an empty list only if every detail is in the description.
Stretches count; do not just dock a point. Penalise stock phrases ("stay until the end", "wait for it", "watch what
happens") in hook and payoff.
Clip description: {facts}
Drafts: {drafts}
Reply with JSON only: {{"scores": [{{"i": 0, "hook": 0, "specific": 0, "accurate": 0, "payoff": 0, "dq": false, "invented": [], "note": "..."}}]}}"""

# Stock phrasing the room kept reaching for (first live run: 4 of 7 winners were "stay until the end" payoff teases).
CLICHES = re.compile(r"\b(stay (?:until|till|to) the (?:end|finish|reaction)|wait for it|watch (?:what happens|till the end|to the end|"
                     r"until the end|it through)|you have to see|keep watching|don'?t scroll|you won'?t believe)\b", re.I)
CLICHE_PENALTY = 1.5
ANGLE_STREAK = 3  # once one angle has won this many of the account's last ten posts, it starts paying for it
ANGLE_PENALTY = 0.35  # per win over the streak, up to 1.0


def _clean(t: str) -> str:
    """Drop markdown marks, keeping @handles intact (they may carry underscores)."""
    parts = re.split(r"(@[\w.]+)", t or "")
    return "".join(p if p.startswith("@") else re.sub(r"[*_#`]+", "", p) for p in parts).strip()


def facts_for(db: DB, v: dict) -> dict:
    """What the writers may say: only what the clip and its annotations show."""
    a = db.get("assets", "asset_id", v["asset_id"]) or {}
    clip = (a.get("probe") or {}).get("ops_clip") or {}
    m = db.one("SELECT caption, content_type FROM scout_moments WHERE clip_id=?", [clip.get("id") or ""]) if clip.get("id") else None
    pr = (a.get("probe") or {}).get("predct")
    if pr:  # PREDCT: the curator's note is the clip description; say which show it is
        from .predct import policy
        clip = {**clip, "source_title": f"{clip.get('source_title')}: {policy()['shows'].get(pr['show'], {}).get('about', '')}"}
    seen = ((v.get("treatment") or {}).get("editor") or {}).get("what_happens")
    return {**({"on_screen": seen} if seen else {}),  # what the editor saw happen in the cut itself
            "moment": (m or {}).get("caption"), "type": (m or {}).get("content_type"),
            "title": clip.get("source_title"), "machine_caption": clip.get("machine_caption"),
            "transcript": (clip.get("transcript") or "")[:700],
            "moments": [{k: x.get(k) for k in ("kind", "description")} for x in (a.get("moments") or [])][:6],
            **({"sent_with": a.get("description")[:1200]} if (a.get("probe") or {}).get("inbox") and a.get("description") else {}),
            **({"confirmed_athletes": names} if (names := _names(a)) else {})}


def starting_ideas(asset: dict) -> list[dict]:
    """Ideas the producer already wrote for this clip (episode pipeline or a portal send). Starting points, not facts."""
    pr = asset.get("probe") or {}
    raw = ((pr.get("episode") or {}).get("social_ideas") or []) + ((pr.get("inbox") or {}).get("ideas") or [])
    out = []
    for i in raw:
        if isinstance(i, str):
            i = {"hook": i}
        if isinstance(i, dict) and (i.get("hook") or i.get("caption")):
            out.append({k: str(i.get(k) or "")[:300] for k in ("platform", "hook", "caption") if i.get(k)})
    return out[:6]


def _handles(db: DB, facts: dict, platform: str) -> list[str]:
    from .talent_handles import handle_for
    return [f"{n} = {h}" for n in facts.get("confirmed_athletes") or [] if (h := handle_for(db, n, platform))]


def _learned(db: DB, account_id: str) -> str:
    from .learning import writer_line
    return writer_line(db, account_id)


def _names(asset: dict) -> list[str]:
    from .people import confirmed_names
    return confirmed_names(asset)


def _predct_rules() -> str:
    from .predct import policy
    pol = policy()
    return (f"{pol['voice']} Numbers: you may use a price or percentage only if it appears exactly in the clip description. "
            f"Never use any of: {', '.join(pol.get('never_say') or [])}. Never say 'odds'.")


def _grounded_numbers(text: str, facts: dict) -> bool:
    corpus = json.dumps(facts)
    return all(n in corpus for n in re.findall(r"\d+(?:[.,]\d+)?", text))


def _voice(brand_id: str, account_id: str) -> str:
    from .accounts import load_brands
    brands = {b["brand_id"]: b for b in load_brands()}
    if account_id.startswith("pln."):
        b = brands.get("pln") or {}
        return ((b.get("voice") or {}).get("tone") or VOICE_FALLBACK) + "; the audience has never heard of this sport"
    return ((brands.get(brand_id) or {}).get("voice") or {}).get("tone") or VOICE_FALLBACK


def _counts(text: str) -> bool:
    """Spelled-out counts and times ("ten seconds", "three holes"), not figures of speech ("one move", "half the crowd")."""
    return bool(re.search(r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|forty|fifty|hundred|thousand)\b"
                          r"|\b(one|a|half a?)\s+(second|seconds|minute|minutes|hole|holes|round|rounds|point|points)\b"
                          r"|\b(first|second|third)\s+(round|hole|period|minute|time ever)\b", text, re.I))


def _angle_wins(db: DB, account_id: str, vid: str) -> dict[str, int]:
    """How often each angle won on this account's last ten posts that went through the room."""
    wins: dict[str, int] = {}
    for r in db.all("variants", "account_id=? AND writers_status='done' AND variant_id<>?", [account_id, vid],
                    order="updated_at DESC", limit=10):
        room = (r.get("treatment") or {}).get("writers_room") or {}
        i = room.get("pick", -1)
        if 0 <= i < len(room.get("drafts") or []):
            a = (room["drafts"][i].get("angle") or "").split(":")[0].strip().lower()
            wins[a] = wins.get(a, 0) + 1
    return wins


def _score(s: dict) -> float:
    if s.get("dq") or not s.get("accurate") or s.get("invented"):  # an invented detail is inaccurate, not a docked point
        return 0.0
    return round((float(s.get("hook", 0)) + float(s.get("specific", 0)) + float(s.get("accurate", 0)) + float(s.get("payoff", 0))) / 4, 2)


def write(db: DB, vid: str, actor: str = "writers-room", llm=None, notes: str = "") -> dict:
    """Run the room for one post and apply the winner. Returns {status, pick, drafts}."""
    from . import team
    from .workflow import edit_variant, refresh_validation
    call = llm or team._llm
    v = db.get("variants", "variant_id", vid)
    from .cost import tagged
    call = tagged(call, db, "writers_room", vid, v.get("asset_id"))  # cost per post
    original = (((v.get("treatment") or {}).get("writers_room") or {}).get("original")
                or {"angle": "original", "hook": v.get("hook") or "", "caption": v.get("caption") or "", "cta": v.get("cta") or ""})
    facts = facts_for(db, v)
    asset = db.get("assets", "asset_id", v["asset_id"]) or {}
    market = bool((asset.get("flags") or {}).get("gambling"))  # PREDCT / PLN Picks
    voice = _predct_rules() if market else _voice(v["brand_id"], v["account_id"])
    from .voice import block as voice_rules
    rules = voice_rules(db, v["brand_id"], "words")
    if rules:
        voice += "\n" + rules
    from .overlay_copy import recent as recent_on_account
    recent = recent_on_account(db, v)["hooks"][:10]
    raw = call(WRITER.format(angles="; ".join(ANGLES)) + ("\nPREDCT overrides the digits rule above: a number from the clip "
                                                          "description is allowed, any other number is not." if market else ""),
               [{"role": "user", "content": f"Voice: {voice}\nPlatform: {v['platform']}\n"
                                            f"Clip description: {json.dumps(facts)}"
                                            + (f"\n{learned}" if (learned := _learned(db, v["account_id"])) else "")
                                            + (f"\nThis account's recent hooks — don't reuse their wording or their shape "
                                               f"(e.g. another 'Clutch putt …'): {'; '.join(recent)}" if recent else "")
                                            + (f"\nA person confirmed who is in this clip: {', '.join(facts['confirmed_athletes'])}. "
                                               "The caption MAY name them, spelled exactly like that; the hook still names nobody, "
                                               "and any other name is still banned." if facts.get("confirmed_athletes") else "")
                                            + (f"\nTheir handles on {v['platform']}: {', '.join(tags)}. The caption may tag them with exactly "
                                               "these handles; never invent or guess a handle." if (tags := _handles(db, facts, v["platform"])) else "")
                                            + (f"\nThe producer's own ideas for this clip — starting points you may build on or beat, "
                                               f"not facts: anything in them the clip description doesn't show is still banned: "
                                               f"{json.dumps(ideas)}" if (ideas := starting_ideas(asset)) else "")
                                            + (f"\nThe reviewer who watched the finished post said, fix this — every draft must follow it: {notes}" if notes else "")}], 1400)
    drafts = [{k: _clean(d.get(k, "")) for k in ("angle", "hook", "caption", "cta")} for d in (team._json(raw).get("drafts") or [])][:5]
    if not drafts:
        raise ValueError("the writers returned no drafts")
    crit = team._json(call("You score social copy. JSON only.",
                           [{"role": "user", "content": CRITIC.format(facts=json.dumps(facts), drafts=json.dumps(drafts))
                             + (f"\nException: the confirmed athletes ({', '.join(facts['confirmed_athletes'])}) may be named in a "
                                "caption, spelled exactly; that does not disqualify. Naming them in the hook still does."
                                if facts.get("confirmed_athletes") else "")
                             + (f" Their handles ({', '.join(tags)}) may be tagged in the caption." if tags else "")}], 900))
    allowed = {t.split(" = ", 1)[1].lower() for t in tags}
    for s in crit.get("scores") or []:
        i = int(s.get("i", -1))
        if 0 <= i < len(drafts):
            drafts[i]["scores"] = {k: s.get(k) for k in ("hook", "specific", "accurate", "payoff", "dq", "invented")}
            drafts[i]["note"] = s.get("note", "") + (f" — invented: {'; '.join(map(str, s['invented']))}" if s.get("invented") else "")
            drafts[i]["score"] = _score(s)
    wins = _angle_wins(db, v["account_id"], vid)
    for d in drafts:
        d.setdefault("score", 0.0)
        copy = d["hook"] + " " + d["caption"]
        stray = [m for m in re.findall(r"@[\w.]+", copy) if m.lower().rstrip(".") not in allowed]
        if stray:  # a handle we don't have on file is an invented fact
            d["score"], d["note"] = 0.0, (d.get("note", "") + f" — unknown handle {stray[0]}").strip(" —")
        copy = re.sub(r"@[\w.]+", "", copy)  # tagged handles may carry digits; the numbers rule is about the copy
        if d["score"] and CLICHES.search(copy + " " + d["cta"]):
            d["score"] = round(max(0.0, d["score"] - CLICHE_PENALTY), 2)
            d["note"] = (d.get("note", "") + " — stock phrasing").strip(" —")
        over = wins.get((d["angle"] or "").split(":")[0].strip().lower(), 0) - ANGLE_STREAK + 1
        if d["score"] and over > 0:
            d["score"] = round(max(0.0, d["score"] - min(1.0, ANGLE_PENALTY * over)), 2)
            d["note"] = (d.get("note", "") + " — this angle keeps winning here").strip(" —")
        digits_bad = any(ch.isdigit() for ch in copy) and not (market and _grounded_numbers(copy, facts))
        if digits_bad or _counts(copy):
            # the rule the critic must enforce, checked again here: a number the clip may not show is an invented fact
            d["score"], d["note"] = 0.0, (d.get("note", "") + " — has a number").strip(" —")
        if market:
            from .predct import never_said
            bad = never_said(copy + " " + d["cta"]) + (["odds"] if re.search(r"\bodds\b", copy.lower()) else [])
            if bad:
                d["score"], d["note"] = 0.0, (d.get("note", "") + f" — tout language: {', '.join(bad)}").strip(" —")
    pick = max(range(len(drafts)), key=lambda i: drafts[i]["score"])
    room = {"status": "done", "drafts": drafts, "pick": pick, "bar": BAR, "at": now_iso(), "original": original}
    apply_draft(db, vid, drafts[pick], room, actor)
    if drafts[pick]["score"] < BAR:
        val = dict(db.get("variants", "variant_id", vid).get("validation") or {})
        val["errors"] = list(val.get("errors") or []) + [f"writers' room: no draft reached the quality bar ({drafts[pick]['score']} < {BAR})"]
        db.update("variants", "variant_id", vid, {"state": "needs_fix", "validation": val, "writers_status": "below_bar",
                                                  "updated_at": now_iso()})
        room["status"] = "below_bar"
    else:
        refresh_validation(db, vid)
    db.audit(actor, "writers_room", "variants", vid, {"pick": pick, "score": drafts[pick]["score"], "status": room["status"]})
    return room


def apply_draft(db: DB, vid: str, d: dict, room: dict | None, actor: str) -> None:
    """Put a draft on the post: copy, the burned-in opening text, and a fresh render."""
    from .workflow import edit_variant
    edit_variant(db, vid, {"hook": string.capwords(d["hook"].lower()), "caption": d["caption"], "cta": d["cta"]}, actor)
    v = db.get("variants", "variant_id", vid)
    ot = [dict(o) for o in (v.get("onscreen_text") or []) if not (o.get("position") or "").endswith("small")]
    if ot:
        ot[0]["text"] = d["hook"].upper()
    else:
        ot = [{"start": 0.0, "end": 2.5, "text": d["hook"].upper(), "position": "top"}]
    t = dict(v.get("treatment") or {})
    t["overlay"] = {**(t.get("overlay") or {}), "hook_custom": True}
    if room is not None:
        t["writers_room"] = room
    db.update("variants", "variant_id", vid, {"onscreen_text": ot, "treatment": t, "writers_status": (room or {}).get("status", "done"),
                                              "render_status": "queued", "updated_at": now_iso()})


def switch(db: DB, vid: str, i: int, actor: str) -> dict:
    """A reviewer picks another of the room's drafts."""
    v = db.get("variants", "variant_id", vid)
    room = dict((v.get("treatment") or {}).get("writers_room") or {})
    drafts = room.get("drafts") or []
    if i == -1 and room.get("original"):  # back to the copy the post had before the room
        d = room["original"]
    elif 0 <= i < len(drafts):
        d = drafts[i]
    else:
        raise ValueError("no such draft")
    room["pick"], room["status"] = i, "done"
    apply_draft(db, vid, d, room, actor)
    from .workflow import refresh_validation
    if v["state"] == "needs_fix":
        db.update("variants", "variant_id", vid, {"state": "in_review"})
    refresh_validation(db, vid)
    return {"pick": i, "hook": d["hook"]}


def request_rewrite(db: DB, vid: str, notes: str, actor: str) -> None:
    """Queue a rewrite. A person's notes ride along and go into the writers' prompt; every note is kept on the post."""
    from .workflow import WorkflowError
    v = db.get("variants", "variant_id", vid)
    if not v or v["state"] not in ("in_review", "needs_fix"):
        raise WorkflowError("Only drafts in review can be rewritten.")
    if v.get("post_type"):
        raise WorkflowError("Carousels and Stories aren't written by the room.")
    t = dict(v.get("treatment") or {})
    notes = (notes or "").strip()[:1000]
    if notes:
        t["writers_notes"] = {"text": notes, "by": actor, "at": now_iso()}
        t["notes_log"] = (list(t.get("notes_log") or []) + [{"text": notes, "by": actor, "at": now_iso()}])[-20:]
    else:
        t.pop("writers_notes", None)
    db.update("variants", "variant_id", vid, {"writers_status": "pending", "treatment": t, "updated_at": now_iso()})
    db.audit(actor, "rewrite_requested", "variants", vid, {"notes": notes})


def run_pending(db: DB, limit: int = 8, actor: str = "writers-room", llm=None) -> list[dict]:
    out = []
    # posts with a person's notes go first: someone is waiting on them
    rows = db.all("variants", "writers_status='pending' AND state IN ('in_review','needs_fix') AND COALESCE(post_type,'')=''", order="score DESC", limit=200)
    rows.sort(key=lambda v: not ((v.get("treatment") or {}).get("writers_notes")))
    for v in rows[:limit]:
        notes = ((v.get("treatment") or {}).get("writers_notes") or {}).get("text") or ""
        try:
            r = write(db, v["variant_id"], actor, llm, notes=notes)
            if notes:  # used: the note stays in notes_log, it doesn't steer the next unrelated rewrite
                cur = db.get("variants", "variant_id", v["variant_id"])
                t = dict(cur.get("treatment") or {})
                t.pop("writers_notes", None)
                db.update("variants", "variant_id", v["variant_id"], {"treatment": t})
            out.append({"variant_id": v["variant_id"], "status": r["status"], "score": r["drafts"][r["pick"]]["score"]})
        except Exception as e:  # noqa: BLE001 — keep the template copy, try once only
            db.update("variants", "variant_id", v["variant_id"], {"writers_status": "failed", "updated_at": now_iso()})
            db.audit(actor, "writers_room_failed", "variants", v["variant_id"], {"error": str(e)[:300]})
            out.append({"variant_id": v["variant_id"], "status": "failed", "error": str(e)[:120]})
    return out
