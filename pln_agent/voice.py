"""Brand voice rules people write in the UI. They sit on top of config/brands.json (which holds each brand's base
tone) and go into the writers' room, the editor and the critic, so a rule changes the next draft without a deploy."""
from __future__ import annotations

import json
import uuid

from .db import DB, now_iso

SCOPES = {"words": "Words (hook, caption, on-screen text)", "cut": "The cut (pacing, what to show)", "all": "Everything"}
MAX_RULES = 30


def _key(brand_id: str) -> str:
    return f"voice:{brand_id}"


def rules(db: DB, brand_id: str) -> list[dict]:
    try:
        return json.loads(db.kv_get(_key(brand_id)) or "[]")
    except (ValueError, TypeError):
        return []


def add(db: DB, brand_id: str, text: str, scope: str, actor: str) -> dict:
    text = " ".join((text or "").split())[:400]
    if not text:
        raise ValueError("Write the rule first.")
    if scope not in SCOPES:
        raise ValueError("Pick what the rule is for.")
    cur = rules(db, brand_id)
    if len(cur) >= MAX_RULES:
        raise ValueError(f"{brand_id} already has {MAX_RULES} rules; remove one first.")
    r = {"id": uuid.uuid4().hex[:8], "text": text, "scope": scope, "by": actor, "at": now_iso()}
    db.kv_set(_key(brand_id), json.dumps(cur + [r]), actor)
    return r


def remove(db: DB, brand_id: str, rule_id: str, actor: str) -> None:
    db.kv_set(_key(brand_id), json.dumps([r for r in rules(db, brand_id) if r["id"] != rule_id]), actor)


def block(db: DB, brand_id: str, for_: str) -> str:
    """The rules for one stage ('words', 'cut' or 'critic'), as prompt text; '' when there are none."""
    rs = [r for r in rules(db, brand_id) if for_ == "critic" or r["scope"] in (for_, "all")]
    if not rs:
        return ""
    head = {"words": "The brand team's own rules for the copy. Follow every one:",
            "cut": "The brand team's own rules for the cut. Follow every one:",
            "critic": "The brand team's own rules. A post that breaks one has a problem; name the rule:"}[for_]
    return head + "\n" + "\n".join(f"- {r['text']}" for r in rs)
