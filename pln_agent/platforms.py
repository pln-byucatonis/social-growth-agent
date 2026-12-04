"""Platform readiness gate: TikTok, YouTube, X and LinkedIn each wait on something outside the agent (an app audit,
a paid API tier, an API product approval). Until a person marks the platform ready, its posts are held as
REHEARSALS: the publisher simulates them (nothing is sent) and records why, so people can see what would have
gone out. Instagram and Facebook are not gated here.

The switch lives in settings_kv as `platform:ready:<platform>` ("1" = ready). Marking TikTok or YouTube ready
also tells their adapters the app has passed the platform's audit (public posting allowed); the old env vars
(TIKTOK_CLIENT_AUDITED, YOUTUBE_API_AUDITED) still work as an override.
"""
from __future__ import annotations

import os

from .db import DB

GATED: dict[str, dict] = {
    "tiktok": {"label": "TikTok", "waiting_on": "TikTok app audit (Content Posting API, Direct Post)",
               "not_ready": "TikTok audit not passed yet", "audit_env": "TIKTOK_CLIENT_AUDITED"},
    "youtube": {"label": "YouTube", "waiting_on": "Brand-account sign-in for each channel + Google's API audit of the project",
                "not_ready": "YouTube brand-account sign-in and API audit not done yet", "audit_env": "YOUTUBE_API_AUDITED"},
    "x": {"label": "X", "waiting_on": "A paid X API tier that allows posting and media upload",
          "not_ready": "X paid API tier not set up yet", "audit_env": ""},
    "linkedin": {"label": "LinkedIn", "waiting_on": "LinkedIn approval of the Community Management API product",
                 "not_ready": "LinkedIn Community Management API not approved yet", "audit_env": ""},
}


def key(platform: str) -> str:
    return f"platform:ready:{platform}"


def is_gated(platform: str) -> bool:
    return platform in GATED


def is_ready(db: DB | None, platform: str) -> bool:
    """Ungated platforms are always ready. Gated ones only once a person switches them on."""
    if platform not in GATED:
        return True
    env = GATED[platform].get("audit_env")
    if env and os.environ.get(env, "false").lower() == "true":  # the old env switch still counts as ready
        return True
    if db is None:
        return False
    try:
        return (db.kv_get(key(platform), "0") or "0") == "1"
    except Exception:  # noqa: BLE001 — a missing table never makes a platform ready
        return False


def set_ready(db: DB, platform: str, ready: bool, actor: str) -> None:
    if platform not in GATED:
        raise ValueError(f"{platform} has no readiness switch")
    db.kv_set(key(platform), "1" if ready else "0", actor)
    db.audit(actor, "platform_ready" if ready else "platform_not_ready", "platforms", platform)


def gate_reason(db: DB | None, platform: str) -> str | None:
    """Why a post on this platform is held as a rehearsal, or None when the platform is ready."""
    return None if is_ready(db, platform) else GATED[platform]["not_ready"]


def audited(platform: str, db: DB | None = None) -> bool:
    """Has the platform audited our app (public posts allowed)? The env var wins when set to true; otherwise the
    Platforms page switch decides."""
    env = (GATED.get(platform) or {}).get("audit_env")
    if env and os.environ.get(env, "false").lower() == "true":
        return True
    return db is not None and is_ready(db, platform)


def rehearsals(db: DB, platform: str, limit: int = 5) -> list[dict]:
    """The last few posts held as rehearsals (simulated) on this platform."""
    rows = db.query("SELECT j.job_id, j.variant_id, j.account_id, j.updated_at, j.receipt, v.caption, v.hook, v.hashtags, "
                    "v.render_status, v.render_path FROM publish_jobs j JOIN variants v ON v.variant_id=j.variant_id "
                    "JOIN accounts a ON a.account_id=j.account_id WHERE a.platform=? AND j.state='simulated' "
                    "ORDER BY j.updated_at DESC LIMIT ?", [platform, int(limit)])
    out = []
    for r in rows:
        r = dict(r)
        rec = db.decode("publish_jobs", {"receipt": r.pop("receipt")})["receipt"] or {}
        r["hashtags"] = db.decode("variants", {"hashtags": r.get("hashtags")})["hashtags"] or []
        r["why_not_live"] = rec.get("why_not_live") or [] if isinstance(rec, dict) else []
        out.append(r)
    return out


def overview(db: DB) -> list[dict]:
    """One row per gated platform for the Platforms page."""
    out = []
    for p, info in GATED.items():
        accs = db.all("accounts", "platform=?", [p])
        env = info.get("audit_env")
        out.append({"platform": p, "label": info["label"], "waiting_on": info["waiting_on"], "ready": is_ready(db, p),
                    "env_override": bool(env and os.environ.get(env, "false").lower() == "true"), "audit_env": env,
                    "accounts": len(accs),
                    "connected": sum(1 for a in accs if a.get("verification_status") == "oauth_connected"),
                    "authorized": sum(1 for a in accs if a.get("publishing_authorized")),
                    "rehearsals": rehearsals(db, p)})
    return out
