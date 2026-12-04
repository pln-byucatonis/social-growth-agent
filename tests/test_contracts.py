"""Shared contracts with the ops portal (contracts/): the schemas, their examples, the agent's readers and writer,
and the ops-portal columns the agent's SQL uses (contracts/ops_db.json)."""
import json
import os
import re
import unittest
from datetime import date
from pathlib import Path

from jsonschema import Draft202012Validator

from pln_agent import calendar_feed, contracts, episode_inbox, media_inbox, ops_link, talent_handles
from pln_agent.db import DB, now_iso
from tests.helpers import make
from tests.ops_sql_scan import ops_statements, references

C = contracts.CONTRACTS_DIR
EX = C / "examples"
PG = os.environ.get("PLN_TEST_DATABASE_URL")


def _examples(folder: Path) -> list[tuple[str, Path]]:
    return [(p.name.split(".", 1)[0], p) for p in sorted(folder.glob("*.json"))]


def _load(p: Path):
    return json.loads(p.read_text())


class SchemaFileTests(unittest.TestCase):
    def test_every_contract_is_a_valid_2020_12_schema_with_a_version(self):
        for name, fname in contracts.FILES.items():
            s = contracts.schema(name)
            Draft202012Validator.check_schema(s)
            self.assertEqual(s["$schema"], "https://json-schema.org/draft/2020-12/schema", fname)
            self.assertIsInstance(s.get("version"), int, fname)
            self.assertTrue(fname.startswith(name), fname)
        on_disk = {p.name for p in C.glob("*.json")}
        self.assertEqual(on_disk, set(contracts.FILES.values()), "list every contract in pln_agent/contracts.FILES")

    def test_examples_match_and_invalid_examples_do_not(self):
        valid, invalid = _examples(EX), _examples(EX / "invalid")
        for name in contracts.FILES:
            self.assertTrue(any(n == name for n, _ in valid), f"no example for {name}")
            self.assertTrue(any(n == name for n, _ in invalid), f"no invalid example for {name}")
        for name, p in valid:
            self.assertEqual(contracts.errors(name, _load(p)), [], p.name)
        for name, p in invalid:
            self.assertTrue(contracts.errors(name, _load(p)), f"{p.name} should not match {name}")


class ReaderTests(unittest.TestCase):
    """Each agent reader takes every valid example and refuses every invalid one."""

    @classmethod
    def setUpClass(cls):
        cls.db, _ = make(packs=False)

    def _media(self, p: Path) -> dict:
        meta = _load(p)
        stem = f"{media_inbox.policy()['inbox_prefix']}{meta.get('source') or 'x'}/{p.stem}"
        files = {stem + ".mp4": b"", stem + ".json": p.read_bytes()}
        return media_inbox.import_inbox(self.db, bucket="b", lister=lambda b, pre: list(files), reader=lambda b, k: files[k])

    def _episode(self, p: Path) -> dict:
        files = {f"{episode_inbox.policy()['inbox_prefix']}{p.stem}.json": p.read_bytes()}
        return episode_inbox.import_inbox(self.db, "b", lambda b, pre: list(files), lambda b, k: files[k])

    def _calendar(self, p: Path, today: date) -> dict:
        files = {calendar_feed.PREFIX + p.name: p.read_bytes()}
        return calendar_feed.refresh(self.db, bucket="b", lister=lambda b, pre: list(files), reader=lambda b, k: files[k],
                                     today=today)

    def _handles(self, p: Path) -> dict:
        return talent_handles.refresh(self.db, bucket="b", reader=lambda b, k: p.read_bytes())

    def test_media_inbox_reader(self):
        for name, p in _examples(EX):
            if name == "media_inbox_sidecar":
                r = self._media(p)
                self.assertEqual(len(r["added"]), 1, (p.name, r))
        for name, p in _examples(EX / "invalid"):
            if name == "media_inbox_sidecar":
                r = self._media(p)
                self.assertEqual(r["added"], [], p.name)
                self.assertIn("contract", r["skipped"][0]["why"], p.name)

    def test_episode_inbox_reader(self):
        for name, p in _examples(EX):
            if name == "episode_clip_sidecar":
                r = self._episode(p)
                self.assertEqual(len(r["added"]) + len(r["upgraded"]), 1, (p.name, r))
        for name, p in _examples(EX / "invalid"):
            if name == "episode_clip_sidecar":
                r = self._episode(p)
                self.assertEqual((r["added"], r["upgraded"]), ([], []), p.name)
                self.assertIn("contract", r["skipped"][0]["why"], p.name)

    def test_calendar_feed_reader(self):
        for name, p in _examples(EX):
            if name == "calendar_feed":
                doc = _load(p)
                today = min(date.fromisoformat(e["date"]) for e in doc["events"])
                r = self._calendar(p, today)
                self.assertEqual((r["events"], r["files"], r["skipped"]), (len(doc["events"]), 1, []), p.name)
        for name, p in _examples(EX / "invalid"):
            if name == "calendar_feed":
                self.assertEqual(self._calendar(p, date(2026, 12, 4))["events"], 0, p.name)

    def test_talent_handles_reader(self):
        for name, p in _examples(EX):
            if name == "talent_handles":
                self.assertEqual(self._handles(p)["people"], len(_load(p)["people"]), p.name)
        for name, p in _examples(EX / "invalid"):
            if name == "talent_handles":
                self.assertEqual(self._handles(p)["people"], 0, p.name)

    def test_one_bad_event_does_not_cost_the_rest_of_the_feed(self):
        doc = _load(EX / "calendar_feed.ops_events.json")
        doc["events"].append({"brand": "carjitsu", "event_name": "no date"})
        files = {calendar_feed.PREFIX + "ops-events.json": json.dumps(doc).encode()}
        r = calendar_feed.refresh(self.db, bucket="b", lister=lambda b, pre: list(files), reader=lambda b, k: files[k],
                                  today=date(2026, 12, 12))
        self.assertEqual((r["events"], r["invalid_events"]), (2, 1))


class OpsLinkWriterTests(unittest.TestCase):
    def test_the_media_value_ops_link_writes_matches_the_contract(self):
        db, _ = make()
        spec = contracts.schema("ops_db")["writes"]["social_post"]["columns"]
        self.assertEqual(spec["origin"]["value"], ops_link.ORIGIN)
        v = db.all("variants", limit=1)[0]
        db.insert("publish_jobs", {"job_id": "job-1", "variant_id": v["variant_id"], "account_id": v["account_id"],
                                   "state": "published", "mode": "live", "platform_post_id": "p1",
                                   "idempotency_key": "k1", "created_at": now_iso(), "updated_at": now_iso()})
        tag = ops_link.growth_tag(db, db.get("publish_jobs", "job_id", "job-1"))
        self.assertEqual(contracts.errors("ops_db", tag), [])
        db.insert("approvals", {"variant_id": v["variant_id"], "reviewer": "policy:autopilot", "decision": "approve",
                                "at": now_iso()})
        tag = ops_link.growth_tag(db, db.get("publish_jobs", "job_id", "job-1"))
        self.assertTrue(tag["growth"]["autopilot"])
        self.assertEqual(contracts.errors("ops_db", tag), [])

        # what link() actually sends in the UPDATE
        sent = []
        ops = DB(":memory:", init=False)
        ops.execute("CREATE TABLE social_post (id INTEGER PRIMARY KEY, platform_post_id TEXT, origin TEXT, media TEXT)")
        ops.execute("INSERT INTO social_post (id, platform_post_id, origin) VALUES (1, 'p1', 'ingested')")
        orig = ops.execute
        ops.execute = lambda sql, p=(): sent.append((sql, list(p))) if sql.startswith("UPDATE") else orig(sql, p)
        self.assertEqual(ops_link.link(db, ops)["linked"], 1)
        origin, media, _ = sent[0][1]
        self.assertEqual(origin, spec["origin"]["value"])
        self.assertEqual(contracts.errors("ops_db", json.loads(media)), [])


class OpsColumnsTests(unittest.TestCase):
    """Every ops-portal table and column the agent's SQL names is listed in contracts/ops_db.json."""

    def setUp(self):
        spec = contracts.schema("ops_db")
        self.reads = {t: set(v["columns"]) for t, v in spec["reads"].items()}
        self.writes = {t: set(v["columns"]) for t, v in spec["writes"].items()}

    def test_the_scan_sees_the_known_readers(self):
        mods = {m for m, _, _ in ops_statements()}
        for m in ("ops_sources", "ops_link", "audience", "scout", "curation", "moment_finder"):
            self.assertIn(f"pln_agent/{m}.py", mods)

    def test_sql_only_names_contracted_tables_and_columns(self):
        problems = []
        for mod, line, sql in ops_statements():
            ref = references(sql)
            unknown = {t for t in ref["tables"] if t not in self.reads}
            problems += [f"{mod}:{line} table {t} is not in contracts/ops_db.json" for t in sorted(unknown)]
            known = set().union(*(self.reads.get(t, set()) for t in ref["tables"]))
            for q, col in sorted(ref["columns"], key=str):
                if q in ref["aliases"]:
                    ok = col in self.reads.get(ref["aliases"][q], set())
                elif q in self.reads:
                    ok = col in self.reads[q]
                else:  # unqualified, or a derived table's alias
                    ok = col in known or col in ref["derived"]
                if not ok:
                    problems.append(f"{mod}:{line} column {q + '.' if q else ''}{col} is not in contracts/ops_db.json")
        self.assertEqual(problems, [])

    def test_writes_are_only_the_contracted_columns(self):
        updates = [(m, line, s) for m, line, s in ops_statements() if re.match(r"\s*(UPDATE|INSERT|DELETE)", s, re.I)]
        self.assertTrue(updates)
        for mod, line, sql in updates:
            m = re.match(r"\s*UPDATE\s+(\w+)\s+SET\s+(.*?)\s+WHERE", sql, re.I | re.S)
            self.assertTrue(m, f"{mod}:{line}: only UPDATEs of contracted columns are allowed: {sql[:80]}")
            table, sets = m.group(1), m.group(2)
            self.assertIn(table, self.writes, f"{mod}:{line}")
            cols = {re.match(r"\s*(\w+)\s*=", part).group(1) for part in re.split(r",\s*(?=\w+\s*=)", sets)}
            self.assertLessEqual(cols, self.writes[table], f"{mod}:{line}")


class CheckScriptTests(unittest.TestCase):
    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("contracts_check", C.parent / "scripts" / "contracts_check.py")
        self.cc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.cc)

    def test_ops_can_check_files_and_folders(self):
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.cc.main([str(p) for p in sorted(EX.glob("*.json"))]), 0)
            self.assertEqual(self.cc.main([str(EX / "invalid")]), 1)
        self.assertIn("FAIL", out.getvalue())
        self.assertEqual(self.cc.FILES, contracts.FILES)

    def test_the_contract_is_picked_from_the_s3_key(self):
        g = self.cc.guess
        self.assertEqual(g("s3://pln-dam/social-agent/media/inbox/dam/1.json", {}), "media_inbox_sidecar")
        self.assertEqual(g("s3://pln-dam/social-agent/calendar/ops-events.json", {}), "calendar_feed")
        self.assertEqual(g("s3://pln-dam/social-agent/talent/handles.json", {}), "talent_handles")
        self.assertEqual(g("x.json", {"schema": "pln-episode-clip/1"}), "episode_clip_sidecar")


@unittest.skipUnless(PG, "set PLN_TEST_DATABASE_URL to run the agent's ops SQL against a fixture built from ops_db.json")
class OpsFixtureTests(unittest.TestCase):
    """An ops database with ONLY the contracted columns: the agent's readers and writer must run against it."""

    def setUp(self):
        from tests.helpers import test_db_url
        self.db, self.s = make(packs=False)
        self.ops = DB(test_db_url(), init=False)
        for t, v in contracts.schema("ops_db")["reads"].items():
            self.ops.execute(f"CREATE TABLE {t} (" + ", ".join(f"{c} {ty}" for c, ty in v["columns"].items()) + ")")
        self.ops.execute("INSERT INTO social_account (id, brand, platform, platform_account_id, handle, display_name, status) "
                         "VALUES (1, 'carjitsu', 'instagram', '178', '@carjitsu', 'CarJitsu', 'active')")
        self.ops.execute("INSERT INTO clip_sources (id, title, aired_date, duration_sec) VALUES ('b/CJ.mp4', 'CJ 1', '2026-07-01', 3600)")
        self.ops.execute("INSERT INTO clips (id, source_id, property, start_sec, end_sec, peak_offset_sec, moment_offset_sec, "
                         "highlight_score, energy_score, caption, source_bucket, source_key, status) VALUES "
                         "('CJ.mp4:10-24', 'b/CJ.mp4', 'CarJitsu', 10, 24, 6, 7, 88, 0.9, 'Armbar.', 'b', 'CJ.mp4', 'tagged')")
        self.ops.execute("INSERT INTO clip_tags (clip_id, tag) VALUES ('CJ.mp4:10-24', 'submission')")
        self.ops.execute("INSERT INTO people (id, name, aliases, hidden) VALUES (7, 'Athlete Seven', '[]', false)")
        self.ops.execute("INSERT INTO clip_talent (clip_id, name_raw, person_id, source) VALUES ('CJ.mp4:10-24', 'ATHLETE SEVEN', 7, 'face')")

    def test_readers_run_against_exactly_the_contracted_columns(self):
        from pln_agent import audience, curation, scout
        from pln_agent.ops_sources import import_ops_accounts, import_ops_clips
        import_ops_accounts(self.db, self.ops)
        self.assertEqual(import_ops_clips(self.db, self.ops, "assets", min_score=50)["imported"], 1)
        audience.import_ops_social(self.db, self.ops)
        scout.scan(self.db, self.ops)
        curation.fill(self.db, self.ops, "carjitsu")

    def test_link_merges_growth_into_media_and_keeps_the_ingest_keys(self):
        v = self.db.all("variants", limit=1) or None
        if not v:
            from pln_agent.editorial import generate_pack
            from tests.helpers import CJ, TODAY
            generate_pack(self.db, CJ, self.s, today=TODAY)
            v = self.db.all("variants", limit=1)
        v = v[0]
        self.db.insert("publish_jobs", {"job_id": "job-1", "variant_id": v["variant_id"], "account_id": v["account_id"],
                                        "state": "published", "mode": "live", "platform_post_id": "p1",
                                        "idempotency_key": "k1", "created_at": now_iso(), "updated_at": now_iso()})
        self.ops.execute("INSERT INTO social_post (id, account_id, platform_post_id, media, origin) VALUES "
                         "(1, 1, 'p1', CAST('{\"thumbnail\": \"t.jpg\"}' AS jsonb), 'ingested')")
        self.assertEqual(ops_link.link(self.db, self.ops)["linked"], 1)
        row = self.ops.one("SELECT origin, media FROM social_post WHERE id=1")
        self.assertEqual(row["origin"], ops_link.ORIGIN)
        self.assertEqual(row["media"]["thumbnail"], "t.jpg")
        self.assertEqual(contracts.errors("ops_db", {"growth": row["media"]["growth"]}), [])


if __name__ == "__main__":
    unittest.main()
