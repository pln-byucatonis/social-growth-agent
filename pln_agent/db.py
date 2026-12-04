"""Durable storage. One table definition renders to SQLite (local dev / tests) and Postgres DDL.

SQLite is the runtime default and builds straight from TABLES (render_ddl + additive columns). Postgres (psycopg
when PLN_DATABASE_URL starts with postgres://, or the Aurora Data API with rdsdata://) is built and changed ONLY by
the numbered files in migrations/postgres/, applied on boot by pln_agent/migrate.py. A schema change therefore
lands twice: in TABLES here and in a new migration (`python -m pln_agent migrate --make <name>` writes it);
tests/test_migrations.py fails when the two disagree.
"""
from __future__ import annotations

import contextvars
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


class _J:
    """A JSON-encoded bind value (so each backend can bind it as jsonb)."""

    __slots__ = ("v",)

    def __init__(self, v: str):
        self.v = v

# column spec: (name, logical_type, constraints). logical types: text, int, real, bool, json, ts
TABLES: dict[str, list[tuple[str, str, str]]] = {
    "brands": [
        ("brand_id", "text", "PRIMARY KEY"),
        ("name", "text", "NOT NULL"),
        ("priority", "text", ""),
        ("legacy_of", "text", ""),  # brand_id this legacy brand now belongs to
        ("is_legacy", "bool", "NOT NULL DEFAULT 0"),
        ("voice", "json", ""),
        ("notes", "text", ""),
    ],
    "accounts": [
        ("account_id", "text", "PRIMARY KEY"),
        ("brand_id", "text", "NOT NULL"),  # brand the account is branded as today (e.g. world_putting_league)
        ("canonical_brand_id", "text", "NOT NULL"),  # brand it serves (e.g. putt_tour)
        ("source_brand_name", "text", ""),
        ("platform", "text", "NOT NULL"),
        ("username_original", "text", ""),  # exactly as supplied, never rewritten
        ("username_normalized", "text", ""),
        ("stable_platform_id", "text", ""),  # filled only after OAuth (page id, urn, open_id...)
        ("priority", "text", ""),
        ("role", "text", "NOT NULL"),  # canonical | secondary_unverified | legacy_bridge | creator_unverified | pending_placeholder
        ("supplied_status", "text", ""),
        ("verification_status", "text", "NOT NULL"),  # unverified | ownership_confirmed | oauth_connected
        ("ownership_owner", "text", ""),
        ("credential_ref", "text", ""),  # e.g. env:LINKEDIN_TOKEN_PLN — never the secret itself
        ("publishing_authorized", "bool", "NOT NULL DEFAULT 0"),
        ("publishing_policy", "text", "NOT NULL DEFAULT 'approval_required'"),
        ("hard_block_reason", "text", ""),
        ("redirect_to_account_id", "text", ""),
        ("campaign", "text", ""),
        ("notes", "text", ""),
        ("source", "text", "NOT NULL"),  # user_csv | system_placeholder | ops_registry
        ("ops_account_id", "int", ""),  # ops portal social_account.id when matched
        ("csv_row", "int", ""),
        ("created_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    "assets": [
        ("asset_id", "text", "PRIMARY KEY"),
        ("brand_id", "text", "NOT NULL"),  # canonical brand
        ("source_brand_name", "text", ""),  # e.g. "World Putting League" for legacy archive
        ("title", "text", ""),
        ("description", "text", ""),
        ("media_path", "text", ""),
        ("media_present", "bool", "NOT NULL DEFAULT 0"),
        ("sha256", "text", ""),
        ("content_id", "text", ""),
        ("parent_asset_id", "text", ""),
        ("provenance", "text", ""),
        ("owner", "text", ""),
        ("license", "text", ""),
        ("territory", "json", ""),
        ("rights_expires_at", "text", ""),
        ("rights_verified", "bool", "NOT NULL DEFAULT 0"),
        ("people_verified", "bool", "NOT NULL DEFAULT 0"),
        ("music_cleared", "bool", "NOT NULL DEFAULT 0"),
        ("sponsors", "json", ""),
        ("sponsor_approved", "bool", "NOT NULL DEFAULT 0"),
        ("people", "json", ""),
        ("facts", "json", ""),
        ("moments", "json", ""),
        ("flags", "json", ""),
        ("series", "text", ""),
        ("event_name", "text", ""),
        ("event_date", "text", ""),
        ("duration_s", "real", ""),
        ("width", "int", ""),
        ("height", "int", ""),
        ("has_audio", "bool", ""),
        ("probe", "json", ""),
        ("transcript", "json", ""),
        ("is_sample", "bool", "NOT NULL DEFAULT 0"),
        ("ingested_at", "ts", ""),
    ],
    # Human-entered rights/identity record per asset. Survives re-imports of the asset
    # from the ops clip library (which carries no rights metadata at all).
    "asset_rights": [
        ("asset_id", "text", "PRIMARY KEY"),
        ("license", "text", ""),
        ("owner", "text", ""),
        ("territory", "json", ""),
        ("rights_expires_at", "text", ""),
        ("rights_verified", "bool", "NOT NULL DEFAULT 0"),
        ("people_verified", "bool", "NOT NULL DEFAULT 0"),
        ("music_cleared", "bool", "NOT NULL DEFAULT 0"),
        ("sponsor_approved", "bool", "NOT NULL DEFAULT 0"),
        ("note", "text", ""),
        ("updated_by", "text", ""),
        ("updated_at", "ts", ""),
    ],
    "editorial_packs": [
        ("pack_id", "text", "PRIMARY KEY"),
        ("asset_id", "text", "NOT NULL"),
        ("created_at", "ts", ""),
        ("summary", "json", ""),
    ],
    "variants": [
        ("variant_id", "text", "PRIMARY KEY"),
        ("pack_id", "text", ""),
        ("asset_id", "text", "NOT NULL"),
        ("account_id", "text", "NOT NULL"),
        ("platform", "text", "NOT NULL"),
        ("brand_id", "text", "NOT NULL"),
        ("route_role", "text", ""),  # canonical | pln_amplification | legacy_bridge
        ("series", "text", ""),
        ("format", "text", ""),
        ("hook", "text", ""),
        ("hook_candidates", "json", ""),
        ("title", "text", ""),
        ("caption", "text", ""),
        ("hashtags", "json", ""),
        ("hashtag_rationale", "text", ""),
        ("voiceover", "text", ""),
        ("onscreen_text", "json", ""),
        ("edl", "json", ""),
        ("thumbnail", "json", ""),
        ("cta", "text", ""),
        ("angle", "text", ""),
        ("test_hypothesis", "text", ""),
        ("utm_url", "text", ""),
        ("score", "real", ""),
        ("score_breakdown", "json", ""),
        ("risk_flags", "json", ""),
        ("validation", "json", ""),
        ("state", "text", "NOT NULL"),
        ("caption_hash", "text", ""),
        ("render_status", "text", ""),
        ("render_path", "text", ""),
        ("public_media_url", "text", ""),  # approved render on the public CDN (platform pull-from-URL)
        ("render_qc", "json", ""),  # Video Production quality checks on the latest render
        ("post_type", "text", ""),  # '' = Reel / video | carousel | story (pln_agent.carousel)
        ("slides", "json", ""),  # carousel / Story items: [{kind: image|video, file, role, text, t, public_url?}]
        ("writers_status", "text", ""),  # writers' room: pending | done | below_bar | failed ('' = not sent to the room)
        ("treatment", "json", ""),  # Creative Director: hook / edit / context / payoff / conversion + duration variants
        ("created_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    "approvals": [
        ("id", "pk", ""),
        ("variant_id", "text", "NOT NULL"),
        ("decision", "text", "NOT NULL"),  # approve | reject | request_changes | revoke
        ("reviewer", "text", "NOT NULL"),
        ("note", "text", ""),
        ("caption_hash", "text", ""),  # approval binds to exact text; edits invalidate it
        ("at", "ts", ""),
    ],
    "schedules": [
        ("schedule_id", "text", "PRIMARY KEY"),
        ("variant_id", "text", "NOT NULL"),
        ("account_id", "text", "NOT NULL"),
        ("slot_at", "ts", "NOT NULL"),
        ("state", "text", "NOT NULL"),  # planned | scheduled | cancelled | done | missed
        ("reason", "text", ""),
        ("created_at", "ts", ""),
    ],
    "publish_jobs": [
        ("job_id", "text", "PRIMARY KEY"),
        ("variant_id", "text", "NOT NULL"),
        ("account_id", "text", "NOT NULL"),
        ("idempotency_key", "text", "NOT NULL UNIQUE"),
        ("state", "text", "NOT NULL"),  # queued | publishing | published | simulated | failed | blocked | cancelled
        ("mode", "text", "NOT NULL"),  # dry_run | live
        ("attempts", "int", "NOT NULL DEFAULT 0"),
        ("next_attempt_at", "ts", ""),
        ("locked_at", "ts", ""),
        ("last_error", "text", ""),
        ("platform_post_id", "text", ""),
        ("permalink", "text", ""),
        ("receipt", "json", ""),
        ("remote_status", "text", ""),
        ("created_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    "publish_attempts": [
        ("id", "pk", ""),
        ("job_id", "text", "NOT NULL"),
        ("at", "ts", ""),
        ("outcome", "text", ""),
        ("error_kind", "text", ""),
        ("error", "text", ""),
        ("response", "json", ""),
    ],
    "metrics": [
        ("id", "pk", ""),
        ("account_id", "text", "NOT NULL"),
        ("variant_id", "text", ""),
        ("platform_post_id", "text", ""),
        ("platform", "text", "NOT NULL"),
        ("metric", "text", "NOT NULL"),  # platform-native name, kept verbatim
        ("canonical_metric", "text", ""),  # mapped family (views, reach, shares...) for cross-reference only
        ("value", "real", ""),
        ("checkpoint", "text", ""),  # 2h | 24h | 72h | 7d | snapshot
        ("period_start", "text", ""),
        ("period_end", "text", ""),
        ("source", "text", "NOT NULL"),  # manual_csv | api | ops_social | platform_api
        ("captured_at", "ts", ""),
        ("metric_key", "text", ""),  # stable id for idempotent re-imports (unique when set)
    ],
    "feedback": [
        ("id", "pk", ""),
        ("variant_id", "text", ""),
        ("kind", "text", ""),
        ("text", "text", ""),
        ("author", "text", ""),
        ("at", "ts", ""),
    ],
    "audit_log": [
        ("id", "pk", ""),
        ("at", "ts", ""),
        ("actor", "text", ""),
        ("action", "text", "NOT NULL"),
        ("entity", "text", ""),
        ("entity_id", "text", ""),
        ("detail", "json", ""),
    ],
    "settings_kv": [
        ("key", "text", "PRIMARY KEY"),
        ("value", "text", ""),
        ("updated_at", "ts", ""),
        ("updated_by", "text", ""),
    ],
    "migration_decisions": [
        ("platform", "text", "PRIMARY KEY"),
        ("option", "text", "NOT NULL"),
        ("canonical_account_id", "text", ""),
        ("legacy_account_id", "text", ""),
        ("status", "text", "NOT NULL"),  # proposed | approved
        ("rationale", "text", ""),
        ("evidence", "json", ""),
        ("decided_by", "text", ""),
        ("decided_at", "ts", ""),
    ],
    "profile_change_proposals": [
        ("id", "pk", ""),
        ("account_id", "text", "NOT NULL"),
        ("field", "text", "NOT NULL"),  # display_name | bio | username | banner | pinned_post | link
        ("current_value", "text", ""),
        ("proposed_value", "text", ""),
        ("status", "text", "NOT NULL"),  # proposed | approved_for_manual_change | rejected | done_manually
        ("note", "text", ""),
        ("created_at", "ts", ""),
        ("reviewed_by", "text", ""),
    ],
    "experiments": [
        ("experiment_id", "text", "PRIMARY KEY"),
        ("week_start", "text", ""),
        ("platform", "text", ""),
        ("account_id", "text", ""),
        ("variable", "text", ""),
        ("control", "text", ""),
        ("treatment", "text", ""),
        ("hypothesis", "text", ""),
        ("success_metric", "text", ""),
        ("status", "text", ""),
        ("result", "json", ""),
    ],
    # Growth Lab: which draft went into which arm of an assigned experiment.
    "experiment_arms": [
        ("id", "pk", ""),
        ("experiment_id", "text", "NOT NULL"),
        ("variant_id", "text", "NOT NULL"),
        ("arm", "text", "NOT NULL"),
        ("assigned_at", "ts", ""),
        ("applied", "json", ""),
    ],
    # Creative Intelligence Database: one row per real post (historical or agent-published) with the
    # creative variables, where each value came from, the source footage and publishing details.
    # Performance lives in `metrics` (post-level rows share platform_post_id).
    "posts": [
        ("post_id", "text", "PRIMARY KEY"),  # <platform>:<platform_post_id>
        ("account_id", "text", "NOT NULL"),
        ("brand_id", "text", ""),
        ("platform", "text", "NOT NULL"),
        ("platform_post_id", "text", "NOT NULL"),
        ("published_at", "ts", ""),
        ("permalink", "text", ""),
        ("post_type", "text", ""),  # reels | feed | carousel | short | video | story ...
        ("origin", "text", ""),  # ops_ingested | agent_published
        ("variant_id", "text", ""),
        ("asset_id", "text", ""),
        ("caption", "text", ""),
        ("duration_s", "real", ""),
        ("creative", "json", ""),  # variable -> value
        ("provenance", "json", ""),  # variable -> agent_decision | inferred_from_caption | inferred_from_metadata | unknown
        ("source_footage", "json", ""),
        ("first_seen_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    # PREDCT curation queue (pln_agent/predct.py): footage waiting for a person to pick moments from it.
    "predct_candidates": [
        ("cand_id", "text", "PRIMARY KEY"),
        ("show", "text", ""),  # config/predct.json shows
        ("kind", "text", ""),  # recording (1-minute stream segments) | file (one video)
        ("title", "text", ""),
        ("sources", "json", ""),  # s3:// paths, in play order (a recording session's segments)
        ("recorded_at", "ts", ""),
        ("duration_s", "real", ""),
        ("preview_path", "text", ""),  # browser-playable low-res MP4 (recordings are MPEG-TS, which browsers won't play)
        ("thumb_path", "text", ""),
        ("preview_status", "text", ""),  # pending | ready | failed
        ("status", "text", ""),  # new | picked | dismissed
        ("picks", "json", ""),  # [{pick_id, start, end, note, payoff_at, status: pending|done|failed, asset_id, error}]
        ("note", "text", ""),
        ("created_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    # Curation queue (pln_agent/curation.py): library clips a person looks at and picks the moment from.
    "curation_clips": [
        ("clip_id", "text", "PRIMARY KEY"),  # ops clip library id
        ("brand_id", "text", ""),
        ("media_path", "text", ""),  # the recording (s3://)
        ("source_title", "text", ""),
        ("start_s", "real", ""),  # the library clip, seconds of the recording
        ("end_s", "real", ""),
        ("score", "real", ""),
        ("energy", "real", ""),
        ("caption", "text", ""),
        ("finder", "json", ""),  # what the moment finder thought of it, if it looked
        ("preview_path", "text", ""),
        ("thumb_path", "text", ""),
        ("preview_from", "real", ""),  # recording time of the preview's first frame
        ("preview_status", "text", ""),  # pending | ready | failed
        ("status", "text", ""),  # new | picked | dismissed
        ("pick", "json", ""),  # {start, end, payoff_at, note, by, at, status: pending|done|failed, asset_id, error}
        ("error", "text", ""),
        ("created_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    # Moment finder (pln_agent/moment_finder.py): a recording whose drafts were all dropped, searched for better moments.
    "moment_searches": [
        ("media_path", "text", "PRIMARY KEY"),
        ("brand_id", "text", ""),
        ("searched_at", "ts", ""),
        ("looked_at", "int", ""),
        ("candidates", "json", ""),  # [{clip_id, start, end, readable, strength, payoff_t, what, wrong_sport}]
        ("picked", "json", ""),  # clip ids made into drafts
        ("note", "text", ""),
    ],
    # Auto-clipper (pln_agent/clipper.py): long-form footage (a full episode, event footage) to find 9:16 clips in.
    "clip_masters": [
        ("master_id", "text", "PRIMARY KEY"),
        ("asset_id", "text", ""),  # the master's own asset (flagged probe.clip_master, never drafted whole)
        ("path", "text", ""),  # s3:// or local media
        ("brand_id", "text", ""),
        ("event_name", "text", ""),
        ("event_date", "text", ""),
        ("duration_s", "real", ""),
        ("rights", "json", ""),  # {pln_owned, license, owner, territory, music_cleared, confirmed_by}
        ("people", "json", ""),  # [{name, verified}] as given for the whole master
        ("transcript_path", "text", ""),  # optional .srt/.vtt for the whole master
        ("source", "text", ""),  # manual | media-inbox | episode-inbox
        ("status", "text", ""),  # pending | analysing | done | failed
        ("error", "text", ""),
        ("created_by", "text", ""),
        ("created_at", "ts", ""),
        ("analysed_at", "ts", ""),
        ("stats", "json", ""),  # what the detector saw: windows, signals, vision, cut, rights
    ],
    "clip_candidates": [
        ("candidate_id", "text", "PRIMARY KEY"),
        ("master_id", "text", ""),
        ("start_s", "real", ""),  # seconds of the master
        ("end_s", "real", ""),
        ("payoff_s", "real", ""),
        ("signals", "json", ""),  # {loudness, scene, keywords, vision, parts, ...}
        ("score", "real", ""),  # 0-100
        ("what", "text", ""),
        ("status", "text", ""),  # candidate | queued (to cut) | cut | promoted (drafted) | rejected
        ("asset_id", "text", ""),  # the cut clip's asset
        ("thumb_path", "text", ""),
        ("error", "text", ""),
        ("created_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    # Music library (pln_agent/music.py): beds a person has heard and approved, with where each one came from.
    "music_beds": [
        ("bed_id", "text", "PRIMARY KEY"),
        ("path", "text", ""),  # s3:// audio file
        ("title", "text", ""),
        ("brands", "json", ""),  # [] = any brand
        ("mood", "text", ""),
        ("bpm", "real", ""),
        ("duration_s", "real", ""),
        ("source", "text", ""),  # generated | licensed
        ("provider", "text", ""),  # e.g. ACE-Step 1.5 (generated) or the library / account (licensed)
        ("model_version", "text", ""),
        ("license", "text", ""),
        ("license_url", "text", ""),
        ("platforms", "json", ""),  # platforms the licence clears: instagram | facebook | tiktok | youtube
        ("prompt", "text", ""),
        ("seed", "text", ""),  # text: ACE-Step seeds can exceed 32 bits
        ("sha256", "text", ""),
        ("status", "text", ""),  # pending | approved | rejected
        ("reviewed_by", "text", ""),
        ("reviewed_at", "ts", ""),
        ("note", "text", ""),
        ("created_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    # Viral Content Scout: every library clip scored for creative potential (own property + PLN crossover).
    "scout_moments": [
        ("clip_id", "text", "PRIMARY KEY"),
        ("source_id", "text", ""),  # the master (event) the clip was cut from
        ("brand_id", "text", ""),
        ("start_sec", "real", ""),
        ("end_sec", "real", ""),
        ("potential", "real", ""),
        ("pln_potential", "real", ""),
        ("categories", "json", ""),
        ("content_type", "text", ""),
        ("detail", "json", ""),  # explainable parts
        ("caption", "text", ""),  # machine description (reviewer context only — never copy)
        ("model_version", "text", ""),
        ("status", "text", ""),  # candidate | promoted | dismissed
        ("scored_at", "ts", ""),
    ],
    # Creative Director: one package per asset — five-part treatment per destination + duration variants.
    "creative_packages": [
        ("package_id", "text", "PRIMARY KEY"),
        ("asset_id", "text", "NOT NULL"),
        ("moment", "json", ""),
        ("treatments", "json", ""),  # account_id -> treatment
        ("knowledge_refs", "json", ""),
        ("created_by", "text", ""),
        ("created_at", "ts", ""),
    ],
    # Chief Growth Officer: one current brief per week (older ones superseded, kept for history).
    "growth_briefs": [
        ("brief_id", "text", "PRIMARY KEY"),
        ("week_start", "text", ""),
        ("created_at", "ts", ""),
        ("created_by", "text", ""),
        ("content", "json", ""),
        ("status", "text", ""),  # current | superseded
    ],
    # Knowledge Engine: every piece of guidance is attributed, dated and classified.
    "knowledge": [
        ("entry_id", "text", "PRIMARY KEY"),
        ("level", "text", "NOT NULL"),  # platform_rule | platform_guidance | external_research | hypothesis | pln_evidence
        ("platform", "text", ""),  # '' = cross-platform
        ("brand_id", "text", ""),  # '' = all brands
        ("account_id", "text", ""),
        ("topic", "text", ""),  # cadence | duration | hook | originality | analytics | publishing_limits ...
        ("statement", "text", "NOT NULL"),
        ("quote", "text", ""),  # verbatim excerpt from the source, checked on every review
        ("source_url", "text", ""),
        ("source_title", "text", ""),
        ("publisher", "text", ""),
        ("source_date", "text", ""),  # publication date, or 'undated' + what the page shows
        ("retrieved_at", "ts", ""),
        ("reviewed_at", "ts", ""),
        ("reviewed_by", "text", ""),
        ("status", "text", "NOT NULL"),  # current | needs_review | superseded | retired
        ("applicability", "text", ""),
        ("evidence", "json", ""),
        ("supersedes", "text", ""),
        ("created_by", "text", ""),
        ("created_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    "knowledge_sources": [
        ("url", "text", "PRIMARY KEY"),
        ("title", "text", ""),
        ("last_checked_at", "ts", ""),
        ("http_status", "int", ""),
        ("content_hash", "text", ""),
        ("changed_at", "ts", ""),
        ("status", "text", ""),  # baseline | unchanged | changed | quote_missing | unreachable
        ("note", "text", ""),
    ],
    # Agent Team: manager directives, and conversations / team challenges with the agents.
    "briefs": [  # a person's ask in plain words: brand, goal, clips, count, date -> planned drafts (brief.py)
        ("brief_id", "text", "PRIMARY KEY"),
        ("brand_id", "text", "NOT NULL"),
        ("goal", "text", "NOT NULL"),
        ("due", "text", ""),
        ("count", "int", ""),
        ("asset_ids", "json", ""),
        ("variant_ids", "json", ""),
        ("status", "text", ""),  # planning | planned | failed | closed
        ("note", "text", ""),
        ("created_by", "text", ""),
        ("created_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    "agent_directives": [
        ("directive_id", "text", "PRIMARY KEY"),
        ("agent_key", "text", "NOT NULL"),  # an agent key, or 'team' for everyone
        ("text", "text", "NOT NULL"),
        ("status", "text", "NOT NULL"),  # active | retired
        ("source", "text", ""),  # manager | challenge
        ("thread_id", "text", ""),
        ("created_by", "text", ""),
        ("created_at", "ts", ""),
    ],
    "team_threads": [
        ("thread_id", "text", "PRIMARY KEY"),
        ("kind", "text", "NOT NULL"),  # chat | challenge
        ("agent_key", "text", ""),
        ("title", "text", ""),
        ("status", "text", ""),  # open | running | done | failed
        ("created_by", "text", ""),
        ("created_at", "ts", ""),
        ("result", "json", ""),
    ],
    # Monday brief (pln_agent/trend_brief.py): YouTube breakouts on watched channels, prediction-market movers.
    "yt_videos": [
        ("video_id", "text", "PRIMARY KEY"),
        ("channel_id", "text", ""),
        ("handle", "text", ""),
        ("title", "text", ""),
        ("url", "text", ""),
        ("published_at", "ts", ""),
        ("views", "real", ""),
        ("captured_at", "ts", ""),
    ],
    "market_snapshots": [
        ("snap_id", "text", "PRIMARY KEY"),  # <source>:<market id>:<day>
        ("day", "text", ""),
        ("source", "text", ""),  # kalshi | polymarket
        ("market_id", "text", ""),
        ("title", "text", ""),
        ("category", "text", ""),
        ("price", "real", ""),  # chance of YES, 0-1
        ("change_1d", "real", ""),  # as the venue reports it (points of 0-1)
        ("change_7d", "real", ""),  # Polymarket reports it; Kalshi's comes from our own snapshots
        ("volume", "real", ""),  # USD traded in the venue's window (24h Kalshi, 7d Polymarket)
        ("url", "text", ""),
        ("end_date", "text", ""),
        ("captured_at", "ts", ""),
    ],
    "trend_briefs": [
        ("week_start", "text", "PRIMARY KEY"),  # the Monday
        ("created_at", "ts", ""),
        ("items", "json", ""),  # {make: [...], clip: [...], formats: [...], sources: {...}}
        ("status", "text", ""),
    ],
    # Trend Scout: raw signals from each source, and the trend cards built from them.
    "trend_signals": [
        ("signal_id", "text", "PRIMARY KEY"),
        ("source", "text", "NOT NULL"),  # reddit/r/<sub> | google_trends | youtube/popular | competitor/<handle> | manual/<who>
        ("text", "text", "NOT NULL"),
        ("url", "text", ""),
        ("score", "real", ""),
        ("seen_at", "ts", ""),
    ],
    "trend_cards": [
        ("card_id", "text", "PRIMARY KEY"),  # format:<key> | topic:<family>:<date>
        ("kind", "text", ""),  # format | topic
        ("title", "text", ""),
        ("summary", "text", ""),
        ("why_now", "text", ""),
        ("signals", "json", ""),
        ("sightings", "int", ""),
        ("velocity", "real", ""),
        ("score", "real", ""),
        ("lifespan_days", "int", ""),
        ("fits", "json", ""),  # brand_id -> {score, hook}
        ("recipe", "json", ""),  # overlay overrides + CTA
        ("risk", "json", ""),
        ("status", "text", ""),  # active | applied | dismissed | expired
        ("applied", "json", ""),
        ("first_seen", "ts", ""),
        ("last_seen", "ts", ""),
        ("expires_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    # an adopted challenge action, tracked: its status comes from what actually happened (renders, drafts, schedules)
    "team_tasks": [
        ("task_id", "text", "PRIMARY KEY"),
        ("thread_id", "text", "NOT NULL"),
        ("action_index", "int", ""),
        ("owner", "text", ""),
        ("kind", "text", ""),  # render | creative | decision | schedule | post_on | measure | manual
        ("title", "text", ""),
        ("priority", "text", ""),
        ("status", "text", ""),  # todo | in_progress | waiting | needs_you | blocked | done | failed
        ("progress", "text", ""),
        ("blocked_reason", "text", ""),
        ("detail", "json", ""),
        ("created_by", "text", ""),
        ("created_at", "ts", ""),
        ("updated_at", "ts", ""),
    ],
    "team_messages": [
        ("id", "pk", ""),
        ("thread_id", "text", "NOT NULL"),
        ("role", "text", "NOT NULL"),  # manager | agent
        ("agent_key", "text", ""),
        ("content", "text", ""),
        ("created_at", "ts", ""),
        ("meta", "json", ""),
    ],
    # Competitive Intelligence: public numbers for benchmark accounts, one row per capture.
    "competitor_snapshots": [
        ("snapshot_id", "text", "PRIMARY KEY"),
        ("handle", "text", "NOT NULL"),
        ("platform", "text", "NOT NULL"),
        ("name", "text", ""),
        ("captured_at", "ts", ""),
        ("followers", "real", ""),
        ("media_count", "int", ""),
        ("profile", "json", ""),
        ("compare_to", "json", ""),
    ],
    # Community Manager: every fetched comment, its triage and the human decision on it.
    "comments": [
        ("comment_id", "text", "PRIMARY KEY"),  # <platform>:<platform comment id>
        ("account_id", "text", "NOT NULL"),
        ("brand_id", "text", ""),
        ("platform", "text", "NOT NULL"),
        ("platform_post_id", "text", ""),
        ("platform_comment_id", "text", ""),
        ("parent_id", "text", ""),
        ("author", "text", ""),
        ("text", "text", ""),
        ("created_at", "ts", ""),
        ("like_count", "int", ""),
        ("is_ours", "bool", "NOT NULL DEFAULT 0"),
        ("category", "text", ""),
        ("sentiment", "text", ""),
        ("priority", "int", ""),
        ("status", "text", ""),  # drafted | needs_answer | escalated | flagged_spam | no_action | approved | ignored | replied | simulated_reply | own | hide_approved | hidden | simulated_hide
        ("escalation", "text", ""),
        ("draft_reply", "text", ""),
        ("draft_gaps", "json", ""),
        ("reply_text", "text", ""),
        ("decided_by", "text", ""),
        ("decided_at", "ts", ""),
        ("replied_at", "ts", ""),
        ("send_result", "json", ""),
        ("fetched_at", "ts", ""),
        ("kind", "text", ""),  # comment | reply | mention
        ("draft_source", "text", ""),  # llm | template | edited
        ("risk", "json", ""),  # {risk: low|medium|high, reasons: [...]}
        ("context", "json", ""),  # {caption, permalink, thumbnail, title}: what the comment is on
    ],
    # Publishing Strategist: configurable starting cadence + the current measured recommendation.
    "cadence": [
        ("account_id", "text", "PRIMARY KEY"),
        ("start_min", "real", ""),
        ("start_max", "real", ""),
        ("start_source", "text", ""),
        ("recommended_per_week", "real", ""),
        ("action", "text", ""),  # hold | increase | decrease | production_limited | collect_baseline
        ("confidence", "text", ""),
        ("rationale", "text", ""),
        ("evidence", "json", ""),
        ("updated_at", "ts", ""),
    ],
    # Cost per post: every model call's tokens (pln_agent/cost.py), tagged with the post it was for when known.
    "llm_usage": [
        ("id", "pk", ""),
        ("at", "ts", ""),
        ("model", "text", ""),
        ("input_tokens", "int", ""),
        ("output_tokens", "int", ""),
        ("purpose", "text", ""),  # writers_room | editor | critic | copy_refine | ... (null = not tagged)
        ("variant_id", "text", ""),
        ("asset_id", "text", ""),
    ],
    # scheduled worker jobs (pln_agent/jobs.py): one row per run, kept 14 days ...
    "job_runs": [
        ("id", "pk", ""),
        ("job", "text", "NOT NULL"),
        ("started_at", "ts", ""),
        ("finished_at", "ts", ""),
        ("duration_ms", "int", ""),
        ("status", "text", ""),  # ok | failed | skipped
        ("error", "text", ""),
        ("detail", "json", ""),
        ("actor", "text", ""),  # worker | the admin who pressed "Run now"
    ],
    # ... and each job's due-ness + overlap lock (lock_until: another tick/instance leaves it alone until then)
    "job_state": [
        ("job", "text", "PRIMARY KEY"),
        ("last_started_at", "ts", ""),
        ("last_finished_at", "ts", ""),
        ("last_status", "text", ""),
        ("last_error", "text", ""),
        ("last_duration_ms", "int", ""),
        ("consecutive_failures", "int", "DEFAULT 0"),
        ("runs_day", "text", ""),     # UTC date runs_today counts for
        ("runs_today", "int", ""),    # every run, recorded in job_runs or not (quiet runs of frequent jobs aren't)
        ("last_ok_at", "ts", ""),
        ("lock_owner", "text", ""),
        ("lock_until", "ts", ""),
        ("created_at", "ts", ""),
    ],
    # ... and every render's wall-clock seconds (render_variant).
    "render_usage": [
        ("id", "pk", ""),
        ("at", "ts", ""),
        ("variant_id", "text", ""),
        ("asset_id", "text", ""),
        ("cut", "text", ""),
        ("status", "text", ""),
        ("seconds", "real", ""),
    ],
}

INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_variants_state ON variants(state)",
    "CREATE INDEX IF NOT EXISTS ix_variants_account ON variants(account_id)",
    "CREATE INDEX IF NOT EXISTS ix_metrics_account ON metrics(account_id, metric)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_metrics_key ON metrics(metric_key)",
    "CREATE INDEX IF NOT EXISTS ix_metrics_post ON metrics(platform_post_id)",
    "CREATE INDEX IF NOT EXISTS ix_posts_account ON posts(account_id, published_at)",
    "CREATE INDEX IF NOT EXISTS ix_scout_source ON scout_moments(source_id, potential)",
    "CREATE INDEX IF NOT EXISTS ix_scout_brand ON scout_moments(brand_id, potential)",
    "CREATE INDEX IF NOT EXISTS ix_clip_candidates_master ON clip_candidates(master_id, score)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_experiment_arms_variant ON experiment_arms(variant_id)",
    "CREATE INDEX IF NOT EXISTS ix_team_messages_thread ON team_messages(thread_id, id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_team_tasks_action ON team_tasks(thread_id, action_index)",
    "CREATE INDEX IF NOT EXISTS ix_trend_signals_seen ON trend_signals(seen_at)",
    "CREATE INDEX IF NOT EXISTS ix_competitor_handle ON competitor_snapshots(handle, captured_at)",
    "CREATE INDEX IF NOT EXISTS ix_comments_status ON comments(status, priority)",
    "CREATE INDEX IF NOT EXISTS ix_comments_created ON comments(created_at)",
    "CREATE INDEX IF NOT EXISTS ix_jobs_state ON publish_jobs(state, next_attempt_at)",
    "CREATE INDEX IF NOT EXISTS ix_sched_slot ON schedules(slot_at)",
    "CREATE INDEX IF NOT EXISTS ix_llm_usage_at ON llm_usage(at)",
    "CREATE INDEX IF NOT EXISTS ix_render_usage_at ON render_usage(at)",
    "CREATE INDEX IF NOT EXISTS ix_job_runs_job ON job_runs(job, started_at)",
    "CREATE INDEX IF NOT EXISTS ix_job_runs_started ON job_runs(started_at)",
]

# Timestamps are stored as ISO-8601 TEXT on every backend: the engine compares and
# parses them as strings, and the Aurora Data API has no clean timestamptz binding.
_TYPES = {
    "sqlite": {"text": "TEXT", "int": "INTEGER", "real": "REAL", "bool": "INTEGER", "json": "TEXT",
               "ts": "TEXT", "pk": "INTEGER PRIMARY KEY AUTOINCREMENT"},
    "postgres": {"text": "TEXT", "int": "INTEGER", "real": "DOUBLE PRECISION", "bool": "BOOLEAN",
                 "json": "JSONB", "ts": "TEXT", "pk": "BIGSERIAL PRIMARY KEY"},
}

JSON_COLS = {t: {c for c, ty, _ in cols if ty == "json"} for t, cols in TABLES.items()}
BOOL_COLS = {t: {c for c, ty, _ in cols if ty == "bool"} for t, cols in TABLES.items()}


def render_table(table: str, dialect: str = "sqlite") -> str:
    dialect = "postgres" if dialect == "rdsdata" else dialect
    parts = []
    for name, ty, cons in TABLES[table]:
        c = cons
        if dialect == "postgres" and ty == "bool":
            c = c.replace("DEFAULT 0", "DEFAULT FALSE").replace("DEFAULT 1", "DEFAULT TRUE")
        parts.append(f"  {name} {_TYPES[dialect][ty]} {c}".rstrip())
    return f"CREATE TABLE IF NOT EXISTS {table} (\n" + ",\n".join(parts) + "\n);"


def render_ddl(dialect: str = "sqlite", indexes: bool = True) -> str:
    """The whole schema from TABLES. SQLite builds from this; for Postgres it is a reference (the database itself is
    built by migrations/postgres/, and tests/test_migrations.py checks the two agree)."""
    out = [render_table(t, dialect) for t in TABLES]
    if indexes:
        out.extend(i + ";" for i in INDEXES)
    return "\n\n".join(out) + "\n"


# One page = one read cache. On the Aurora Data API every statement is an HTTPS round trip (~40 ms), so a page that
# looks up the same setting or account twenty times pays for it twenty times. Inside DB.request_cache() identical
# SELECTs are answered from memory, small tables are read once, and any write empties the cache.
_REQUEST = contextvars.ContextVar("pln_db_request_cache", default=None)
SMALL_TABLES = {"accounts", "settings_kv", "cadence"}


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class _RdsData:
    """Aurora Data API connection (same access pattern as the ops portal's src/lib/aws/db.ts).

    URL form: rdsdata://<database>?cluster=<cluster-arn>&secret=<secret-arn>[&region=us-east-1]
    """

    tx: str | None = None  # Data API transaction id while pln_agent.migrate runs one

    def __init__(self, url: str):
        import boto3  # optional dependency
        from urllib.parse import parse_qs, urlparse
        u = urlparse(url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.database = u.netloc or u.path.lstrip("/") or "growth"
        self.cluster, self.secret = q["cluster"], q["secret"]
        self.client = boto3.client("rds-data", region_name=q.get("region", "us-east-1"))

    @staticmethod
    def _param(name: str, v: Any, json_hint: bool) -> dict:
        if v is None:
            return {"name": name, "value": {"isNull": True}}
        if isinstance(v, bool):
            return {"name": name, "value": {"booleanValue": v}}
        if isinstance(v, int):
            return {"name": name, "value": {"longValue": v}}
        if isinstance(v, float):
            return {"name": name, "value": {"doubleValue": v}}
        p = {"name": name, "value": {"stringValue": str(v)}}
        if json_hint:
            p["typeHint"] = "JSON"
        return p

    def run(self, sql: str, params: Iterable[Any] = (), json_params: set[int] | None = None) -> list[dict]:
        params = list(params)
        parts = sql.split("?")
        if len(parts) - 1 != len(params):
            raise ValueError("placeholder/param count mismatch")
        named = parts[0] + "".join(f":p{i}" + parts[i + 1] for i in range(len(params)))
        bound = [self._param(f"p{i}", v, i in (json_params or set())) for i, v in enumerate(params)]
        try:
            return self._exec(named, bound)
        except Exception as e:
            # The Data API refuses any single result over 1 MB. Re-read a SELECT in pages instead.
            if "UnsupportedResultException" not in type(e).__name__ + str(e) or \
                    not named.lstrip().lower().startswith(("select", "with")):
                raise
            return self._paged(named, bound)

    def _exec(self, sql: str, bound: list[dict]) -> list[dict]:
        out = self.client.execute_statement(resourceArn=self.cluster, secretArn=self.secret, database=self.database,
                                            sql=sql, parameters=bound, formatRecordsAs="JSON",
                                            **({"transactionId": self.tx} if self.tx else {}))
        return json.loads(out["formattedRecords"]) if out.get("formattedRecords") else []

    def _paged(self, sql: str, bound: list[dict], size: int = 400) -> list[dict]:
        rows: list[dict] = []
        offset = 0
        while True:
            page_sql = f"SELECT * FROM ({sql}) AS _page LIMIT {size} OFFSET {offset}"
            try:
                page = self._exec(page_sql, bound)
            except Exception as e:
                if "UnsupportedResultException" in type(e).__name__ + str(e) and size > 1:
                    size = max(1, size // 2)  # rows are large: shrink the page and retry
                    continue
                raise
            rows.extend(page)
            if len(page) < size:
                return rows
            offset += size


class DB:
    """Tiny DB wrapper; SQL is written with `?` placeholders and translated per backend.

    Backends: sqlite:///path (local/tests), postgresql://... (psycopg), and
    rdsdata://<db>?cluster=..&secret=.. (Aurora Data API, used when running beside the ops portal).
    """

    def __init__(self, url: str, init: bool = True):
        self.url = url
        if url.startswith("sqlite:///") or url == ":memory:":
            self.dialect = "sqlite"
            path = ":memory:" if url in (":memory:", "sqlite:///:memory:") else url[len("sqlite:///"):]
            if path != ":memory:":
                p = Path(path)
                if not p.is_absolute():
                    from .config import ROOT
                    p = ROOT / p
                p.parent.mkdir(parents=True, exist_ok=True)
                path = str(p)
            self.conn = sqlite3.connect(path, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL" if path != ":memory:" else "PRAGMA foreign_keys=ON")
        elif url.startswith(("postgres://", "postgresql://")):
            import psycopg  # optional dependency
            from psycopg.rows import dict_row
            self.dialect = "postgres"
            self.conn = psycopg.connect(url, row_factory=dict_row, autocommit=True)
        elif url.startswith("rdsdata://"):
            self.dialect = "rdsdata"
            self.conn = _RdsData(url)
        else:
            raise ValueError(f"unsupported database url {url!r}")
        if init:  # init=False: read-only handle onto someone else's database (e.g. the ops portal's)
            self.init_schema()

    def close(self) -> None:
        try:
            if self.dialect != "rdsdata":
                self.conn.close()
        except Exception:
            pass

    def __del__(self):
        self.close()

    def init_schema(self) -> None:
        if self.dialect != "sqlite":  # Postgres: the numbered migrations are the schema (pln_agent/migrate.py)
            from .migrate import drift, migrate
            migrate(self, actor="boot")
            missing = drift(self)
            if missing:
                import logging
                logging.getLogger("pln_agent.db").warning(
                    "schema is behind db.TABLES (add a migration: python -m pln_agent migrate --make <name>): %s",
                    "; ".join(missing[:20]))
            return
        # SQLite: tables → additive columns → indexes (an index may cover a column an older table lacks)
        self._run_ddl(render_ddl(self.dialect, indexes=False))
        self._add_missing_columns()
        self._run_ddl("\n\n".join(i + ";" for i in INDEXES) + "\n")

    def _run_ddl(self, ddl: str) -> None:
        if self.dialect == "sqlite":
            self.conn.executescript(ddl)
            self.conn.commit()
        elif self.dialect == "postgres":
            with self.conn.cursor() as cur:
                cur.execute(ddl)
        else:  # Data API: one statement per call
            for stmt in [x.strip() for x in ddl.split(";\n") if x.strip()]:
                self.conn.run(stmt)

    def _add_missing_columns(self) -> None:
        """Additive migrations: CREATE TABLE IF NOT EXISTS never adds new columns to an
        existing table, so add any column the code defines but the table lacks."""
        types = _TYPES["sqlite" if self.dialect == "sqlite" else "postgres"]
        for table, cols in TABLES.items():
            if self.dialect == "sqlite":
                have = {r["name"] for r in self.query(f"PRAGMA table_info({table})")}
            else:
                have = {r["column_name"] for r in self.query(
                    "SELECT column_name FROM information_schema.columns WHERE table_name = ? "
                    "AND table_schema = current_schema()", [table])}
            for name, ty, cons in cols:
                if name in have or ty == "pk" or "PRIMARY KEY" in cons:
                    continue
                default = " DEFAULT 0" if "DEFAULT 0" in cons and self.dialect == "sqlite" else (
                    " DEFAULT FALSE" if "DEFAULT 0" in cons else "")
                self.execute(f"ALTER TABLE {table} ADD COLUMN {name} {types[ty]}{default}")

    def _sql(self, sql: str) -> str:
        # psycopg reads `%` as a placeholder marker, so a literal `%` (LIKE '%x%', modulo) must be
        # doubled. SQLite and the Data API (named :pN params) take `%` as-is: psycopg only.
        return sql.replace("%", "%%").replace("?", "%s") if self.dialect == "postgres" else sql

    def _adapt(self, params: Iterable[Any]) -> list:
        params = list(params)
        if self.dialect == "postgres":
            from psycopg.types.json import Jsonb
            return [Jsonb(json.loads(p.v)) if isinstance(p, _J) else p for p in params]
        return [p.v if isinstance(p, _J) else p for p in params]

    # --- per-request read cache ------------------------------------------------------------
    @contextmanager
    def request_cache(self):
        token = _REQUEST.set({"db": id(self), "q": {}, "memo": {}})
        try:
            yield
        finally:
            _REQUEST.reset(token)

    def _rc(self) -> dict | None:
        c = _REQUEST.get()
        return c if c is not None and c["db"] == id(self) else None

    def memo(self, key: str, fn):
        """fn() once per request (when a request cache is active), else every time."""
        c = self._rc()
        if c is None:
            return fn()
        if key not in c["memo"]:
            c["memo"][key] = fn()
        return c["memo"][key]

    @staticmethod
    def _qkey(sql: str, params: list) -> tuple:
        return sql, tuple(repr(p.v if isinstance(p, _J) else p) for p in params)

    def prefetch(self, table: str, key: str, values: Iterable[Any]) -> None:
        """Load many rows in one statement so later get(table, key, v) calls are answered from the request cache."""
        c = self._rc()
        vals = [v for v in dict.fromkeys(values) if v is not None]
        if c is None or not vals:
            return
        sql = f"SELECT * FROM {table} WHERE {key}=?"
        todo = [v for v in vals if self._qkey(sql, [v]) not in c["q"]]
        for i in range(0, len(todo), 200):
            part = todo[i:i + 200]
            rows = self._raw_query(f"SELECT * FROM {table} WHERE {key} IN ({', '.join('?' for _ in part)})", part)
            by = {}
            for r in rows:
                by.setdefault(r[key], []).append(r)
            for v in part:
                c["q"][self._qkey(sql, [v])] = by.get(v, [])

    def execute(self, sql: str, params: Iterable[Any] = ()) -> Any:
        c = self._rc()
        if c is not None:  # any write: what was read before may be stale now
            c["q"].clear()
            c["memo"].clear()
        params = list(params)
        if self.dialect == "sqlite":
            cur = self.conn.execute(sql, tuple(self._adapt(params)))
            self.conn.commit()
            return cur
        if self.dialect == "rdsdata":
            return self.conn.run(sql, self._adapt(params), {i for i, p in enumerate(params) if isinstance(p, _J)})
        with self.conn.cursor() as cur:
            cur.execute(self._sql(sql), tuple(self._adapt(params)))
            return cur

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        params = list(params)
        c = self._rc()
        if c is not None and sql.lstrip().lower().startswith(("select", "with")):
            k = self._qkey(sql, params)
            if k not in c["q"]:
                c["q"][k] = self._raw_query(sql, params)
            return [dict(r) for r in c["q"][k]]
        return self._raw_query(sql, params)

    def _raw_query(self, sql: str, params: list) -> list[dict]:
        if self.dialect == "sqlite":
            return [dict(r) for r in self.conn.execute(sql, tuple(self._adapt(params))).fetchall()]
        if self.dialect == "rdsdata":
            return self.conn.run(sql, self._adapt(params), {i for i, p in enumerate(params) if isinstance(p, _J)})
        with self.conn.cursor() as cur:
            cur.execute(self._sql(sql), tuple(self._adapt(params)))
            return list(cur.fetchall()) if cur.description else []

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    # --- row helpers with JSON/bool decoding ---------------------------------------------
    def _encode(self, table: str, row: dict) -> dict:
        enc = {}
        for k, v in row.items():
            if k in JSON_COLS[table] and v is not None:
                v = _J(v if isinstance(v, str) else json.dumps(v, sort_keys=True))
            elif k in BOOL_COLS[table] and v is not None:
                v = int(bool(v)) if self.dialect == "sqlite" else bool(v)
            enc[k] = v
        return enc

    def decode(self, table: str, row: dict | None) -> dict | None:
        if row is None:
            return None
        out = dict(row)
        for k in JSON_COLS[table]:
            if isinstance(out.get(k), str) and out[k]:
                try:
                    out[k] = json.loads(out[k])
                except json.JSONDecodeError:
                    pass
        for k in BOOL_COLS[table]:
            if k in out and out[k] is not None:
                out[k] = bool(out[k])
        return out

    def insert(self, table: str, row: dict, upsert_key: str | None = None) -> None:
        row = self._encode(table, row)
        cols = ", ".join(row)
        qs = ", ".join("?" for _ in row)
        sql = f"INSERT INTO {table} ({cols}) VALUES ({qs})"
        if upsert_key:
            updates = ", ".join(f"{c}=excluded.{c}" for c in row if c != upsert_key)
            sql += f" ON CONFLICT({upsert_key}) DO UPDATE SET {updates}"
        self.execute(sql, row.values())

    def insert_many(self, table: str, rows: list[dict], upsert_key: str | None = None, chunk_params: int = 900) -> int:
        """Multi-row INSERT (one round trip per chunk — matters on the Data API). All rows must share keys."""
        if not rows:
            return 0
        if upsert_key:  # Postgres refuses one upsert that touches a key twice; the last row wins, as on SQLite
            rows = list({r[upsert_key]: r for r in rows}.values())
        cols = list(rows[0])
        per = max(1, chunk_params // len(cols))
        for i in range(0, len(rows), per):
            part = [self._encode(table, r) for r in rows[i:i + per]]
            values = ", ".join("(" + ", ".join("?" for _ in cols) + ")" for _ in part)
            sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES {values}"
            if upsert_key:
                updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != upsert_key)
                sql += f" ON CONFLICT({upsert_key}) DO UPDATE SET {updates}"
            self.execute(sql, [r[c] for r in part for c in cols])
        return len(rows)

    def update(self, table: str, key: str, key_value: Any, changes: dict) -> None:
        changes = self._encode(table, changes)
        sets = ", ".join(f"{c}=?" for c in changes)
        self.execute(f"UPDATE {table} SET {sets} WHERE {key}=?", [*changes.values(), key_value])

    def get(self, table: str, key: str, value: Any) -> dict | None:
        if table in SMALL_TABLES and self._rc() is not None:  # read the whole (small) table once per request
            rows = self.memo(f"table:{table}", lambda: self.query(f"SELECT * FROM {table}"))
            hit = next((r for r in rows if r.get(key) == value), None)
            return self.decode(table, dict(hit)) if hit else None
        return self.decode(table, self.one(f"SELECT * FROM {table} WHERE {key}=?", [value]))

    def all(self, table: str, where: str = "", params: Iterable[Any] = (), order: str = "", limit: int | None = None) -> list[dict]:
        sql = f"SELECT * FROM {table}"
        if where:
            sql += f" WHERE {where}"
        if order:
            sql += f" ORDER BY {order}"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [self.decode(table, r) for r in self.query(sql, params)]

    # --- audit + kv ----------------------------------------------------------------------
    def audit(self, actor: str, action: str, entity: str = "", entity_id: str = "", detail: dict | None = None) -> None:
        self.insert("audit_log", {"at": now_iso(), "actor": actor, "action": action, "entity": entity,
                                  "entity_id": entity_id, "detail": detail or {}})

    def kv_get(self, key: str, default: str | None = None) -> str | None:
        if self._rc() is not None:
            r = self.get("settings_kv", "key", key)
            return r["value"] if r else default
        r = self.one("SELECT value FROM settings_kv WHERE key=?", [key])
        return r["value"] if r else default

    def kv_prefix(self, prefix: str) -> list[dict]:
        """settings_kv rows whose key starts with prefix."""
        if self._rc() is not None:
            rows = self.memo("table:settings_kv", lambda: self.query("SELECT * FROM settings_kv"))
            return [dict(r) for r in rows if str(r["key"]).startswith(prefix)]
        return self.query("SELECT key, value FROM settings_kv WHERE key LIKE ?", [prefix + "%"])

    def kv_set(self, key: str, value: str, actor: str = "system") -> None:
        self.insert("settings_kv", {"key": key, "value": value, "updated_at": now_iso(), "updated_by": actor},
                    upsert_key="key")
        self.audit(actor, "setting_changed", "settings_kv", key, {"value": value})


def connect(url: str | None = None) -> DB:
    from .config import load_settings
    return DB(url or load_settings().database_url)
