import os

os.environ.setdefault("PLN_FOCUS_DISABLED", "1")  # most tests draft for every fixture account; focus tests opt in
os.environ.setdefault("PLN_TREND_BRIEF_DISABLED", "1")  # the worker tick never fetches YouTube / markets in tests
os.environ.setdefault("PLN_COMMUNITY_LLM_DISABLED", "1")  # community drafts use templates unless a test injects a model
os.environ.setdefault("PLN_ENDCARDS_DISABLED", "1")  # render-length tests measure the edit; test_endcards opts in
import tempfile
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

from pln_agent import accounts as acc_mod
from pln_agent import migration as mig
from pln_agent.config import ROOT, load_settings
from pln_agent.db import DB
from pln_agent.editorial import generate_pack
from pln_agent.ingest import scan_inbox

TODAY = date(2026, 10, 20)
SLOT = datetime(2026, 10, 21, 16, 0, tzinfo=timezone.utc)
CJ = "carjitsu-sample-001"
PUTT = "putt-sample-002"
WPL = "wpl-archive-003"
SLAP = "slapfight-sample-004"


def test_db_url() -> str:
    """SQLite in-memory by default; set PLN_TEST_DATABASE_URL=postgresql://... to run the
    suite against Postgres (each call gets its own throwaway schema)."""
    base = os.environ.get("PLN_TEST_DATABASE_URL")
    if not base:
        return ":memory:"
    import uuid
    import psycopg
    schema = f"t_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {schema}")
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}options=-csearch_path%3D{schema}"


def make(packs=True, **overrides):
    tmp = Path(tempfile.mkdtemp(prefix="pln-test-"))
    s = replace(load_settings(), dry_run=True, publishing_enabled=False, database_url="sqlite:///:memory:",
                render_dir=tmp / "renders", media_inbox=ROOT / "sample_media" / "inbox",
                content_calendar_csv=ROOT / "sample_media" / "content_calendar.sample.csv", **overrides)
    db = DB(test_db_url())
    acc_mod.load_accounts(db, actor="test")
    mig.sync_decisions(db)
    scan_inbox(db, s.media_inbox)
    if packs:
        for a in (CJ, PUTT, WPL, SLAP):
            generate_pack(db, a, s, today=TODAY)
    return db, s


def go_live(db, account_id, token_env="TEST_FAKE_TOKEN"):
    """Simulate a human completing ownership + OAuth + authorization for one account (tests only)."""
    os.environ[token_env] = "not-a-real-token"
    acc_mod.set_verification(db, account_id, "ownership_confirmed", "test")
    acc_mod.connect_credentials(db, account_id, f"env:{token_env}", "123456", "test")
    acc_mod.authorize_publishing(db, account_id, "test")
    platform = (db.get("accounts", "account_id", account_id) or {}).get("platform") or ""
    from pln_agent import platforms
    if platforms.is_gated(platform):  # the platform's audit / API access is done too (Platforms page switch)
        platforms.set_ready(db, platform, True, "test")
