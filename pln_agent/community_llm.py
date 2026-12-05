"""Community replies written by the model, in the brand's voice, then checked for risk by a second call.

Runs after the regex triage in community.py, only for comments that should get a reply. Every draft still needs a
person's approval. A risky draft (high risk, or a category that escalates) is escalated with the reasons and is never
bulk-approvable. Any failure (no model, a bad answer, a link we don't own) falls back to the fixed template.
"""
from __future__ import annotations

import json
import os
import re

from .db import DB

DRAFT_SYSTEM = ("You reply to fans for {brand} on {platform}, as the brand's social team. Voice: {voice}\n"
                "Rules:\n- One short reply, at most 200 characters, plain text, no hashtags.\n"
                "- Only use these links, exactly as written, and only when they answer the question: {links}\n"
                "- Never promise prizes, money, refunds, free tickets, contracts or spots in an event.\n"
                "- Never give medical, legal or safety advice, and never comment on an injury.\n"
                "- Never invent facts (dates, times, prices, names, results). If the answer needs a fact you don't have, "
                "say we'll follow up and name what is missing in needs_info.\n"
                "- Don't argue. Thank critics plainly; no sarcasm, no emojis beyond one at most.\n"
                "Answer with JSON only: {{\"reply\": \"...\", \"needs_info\": \"\"}}")
RISK_SYSTEM = ("You check a reply a sports media brand is about to post under a fan's comment. Answer with JSON only: "
               "{\"risk\": \"low\"|\"medium\"|\"high\", \"reasons\": [\"...\"]}.\n"
               "high: promises money, prizes, refunds, tickets or event spots; medical, legal or safety advice; mentions an "
               "injury; insults or mocks the fan; politics, religion, minors; a fact not in the context (date, price, name); "
               "a link not in the allowed list; anything that could embarrass the brand if screenshotted.\n"
               "medium: handles a complaint, is vague about something the fan needs, or tone doesn't fit.\n"
               "low: friendly, accurate, harmless.")
# a local guard on top of the model's own check: these words in a reply always need a person
RISKY = [r"\$\s?\d", r"\brefund", r"\bprize", r"\bfree (ticket|entry|spot)", r"\bguarantee", r"\bdoctor\b", r"\bmedical",
         r"\blawyer", r"\blegal\b", r"\bdiagnos", r"\binjur", r"\bconcuss", r"\bcontract\b", r"\bpaid\b"]
LLM_CATEGORIES = ("question", "where_to_watch", "athlete_interest", "complaint", "praise")


def _enabled(cfg: dict) -> bool:
    from . import team
    if not cfg.get("llm_drafts", True):
        return False
    # tests run without Bedrock unless they inject a model (team.set_llm)
    return team._llm is not team.bedrock_call or os.environ.get("PLN_COMMUNITY_LLM_DISABLED") != "1"


def _json(text: str) -> dict:
    from .team import _json as tj
    return tj(text)


def clean_reply(text: str, allowed_links: list[str], max_chars: int = 220) -> str | None:
    """The reply as it may be posted, or None when it can't be (empty, or a link we don't own)."""
    t = re.sub(r"(^|\s)#\w+", " ", text or "")
    t = " ".join(t.split()).strip().strip('"')
    if not t:
        return None
    if any(u.rstrip(".,!)") not in allowed_links for u in re.findall(r"https?://\S+", t)):
        return None
    if len(t) > max_chars:
        t = t[:max_chars].rsplit(" ", 1)[0].rstrip(",;:-") + "…"
    return t


class Drafter:
    """One per ingest pass: holds the LLM-call budget so a busy pass can't run up a bill or block the worker."""

    def __init__(self, db: DB, cfg: dict, names: dict, llm=None):
        self.db, self.cfg, self.names, self._llm = db, cfg, names, llm
        self.on = llm is not None or _enabled(cfg)
        self.budget = int(cfg.get("llm_max_calls_per_run", 40))
        self.calls = 0

    def _call(self, system: str, prompt: str, max_tokens: int = 300, purpose: str = "community_draft") -> str:
        from . import team
        from .cost import tagged
        if self.calls >= self.budget:
            raise RuntimeError("LLM budget for this pass used up")
        self.calls += 1
        return tagged(self._llm or team._llm, None, purpose)(system, [{"role": "user", "content": prompt}], max_tokens)

    def wants(self, category: str, comment: dict) -> bool:
        if not self.on or category not in self.cfg.get("llm_categories", LLM_CATEGORIES) or self.calls + 2 > self.budget:
            return False
        if category == "praise":  # most praise is fine with the template; answer the ones people can see
            return (comment.get("like_count") or 0) >= int(self.cfg.get("llm_praise_min_likes", 10)) or len(comment.get("text") or "") >= 60
        return True

    def voice(self, brand_id: str, account_id: str) -> str:
        from .voice import block
        from .writers_room import _voice
        v = _voice(brand_id, account_id or "")
        rules = block(self.db, brand_id, "words")
        return v + ("\n" + rules if rules else "")

    def links(self, brand_id: str) -> dict:
        return {k: v for k, v in (self.cfg.get("links", {}).get(brand_id) or {}).items() if not k.startswith("_") and v}

    def draft(self, comment: dict, category: str) -> dict | None:
        """{reply, needs_info, risk: {risk, reasons}} or None (fall back to the template)."""
        brand_id = comment.get("brand_id") or ""
        brand = self.names.get(brand_id, "PLN")
        links = self.links(brand_id)
        ctx = comment.get("context") or {}
        system = DRAFT_SYSTEM.format(brand=brand, platform=comment.get("platform") or "social",
                                     voice=self.voice(brand_id, comment.get("account_id") or ""),
                                     links=json.dumps(links) if links else "(none: don't post any link)")
        prompt = (f"Comment type: {category}\nOn the post: {(ctx.get('caption') or ctx.get('title') or '')[:300]}\n"
                  + (f"Replying in a thread under: {comment['parent_text'][:300]}\n" if comment.get("parent_text") else "")
                  + f"Fan @{comment.get('author') or 'fan'} wrote: {(comment.get('text') or '')[:600]}")
        try:
            d = _json(self._call(system, prompt))
        except Exception:  # noqa: BLE001 — no model, throttled, unparsable: the template takes over
            return None
        reply = clean_reply(str(d.get("reply") or ""), list(links.values()))
        if not reply:
            return None
        return {"reply": reply, "needs_info": str(d.get("needs_info") or "").strip()[:200],
                "risk": self.risk(comment, reply, links)}

    def risk(self, comment: dict, reply: str, links: dict) -> dict:
        local = [f"says '{m.group(0)}'" for p in RISKY if (m := re.search(p, reply, re.I))]
        try:
            r = _json(self._call(RISK_SYSTEM, f"Allowed links: {json.dumps(list(links.values()))}\n"
                                              f"Fan's comment: {(comment.get('text') or '')[:600]}\nReply: {reply}", 200,
                                    "community_risk"))
            level = str(r.get("risk") or "").lower()
            reasons = [str(x)[:160] for x in (r.get("reasons") or [])][:4]
            if level not in ("low", "medium", "high"):
                level, reasons = "medium", reasons + ["risk check gave no level"]
        except Exception:  # noqa: BLE001
            level, reasons = "medium", ["risk check failed: a person should read it"]
        if local:
            level, reasons = "high", reasons + local
        return {"risk": level, "reasons": reasons, "checked_by": "llm"}
