"""Numbered Postgres migrations (pln_agent/migrate.py).

The static tests need no database: they model what the migration files build and compare it with db.TABLES, so a
column added to TABLES without a migration (or a migration without TABLES) fails here. With PLN_TEST_DATABASE_URL
the same comparison runs against a real database built by the migrator, plus baseline, locking and rollback.
"""
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from pln_agent import db as dbmod
from pln_agent import migrate as M

PG = os.environ.get("PLN_TEST_DATABASE_URL")
PG_TYPES = {"text": "TEXT", "integer": "INTEGER", "double precision": "DOUBLE PRECISION", "boolean": "BOOLEAN",
            "jsonb": "JSONB", "bigint": "BIGINT"}


def _copy_migrations() -> Path:
    d = Path(tempfile.mkdtemp(prefix="pln-mig-"))
    for p in M.MIGRATIONS_DIR.glob("*.sql"):
        shutil.copy(p, d / p.name)
    return d


class StaticMigrationTests(unittest.TestCase):
    def test_files_are_numbered_from_001_without_gaps(self):
        files = M.load()
        self.assertEqual([m.version for m in files], list(range(1, len(files) + 1)))
        self.assertEqual(files[0].filename, "001_init.sql")

    def test_migrations_build_exactly_what_db_tables_declares(self):
        problems = M.diff(M.model([m.sql for m in M.load()]), M.declared_model())
        self.assertEqual(problems, [], "db.TABLES and migrations/postgres disagree. Add a migration with "
                                       "`python -m pln_agent migrate --make <name>` (never edit an applied one).")

    def test_render_ddl_still_renders_postgres(self):
        ddl = dbmod.render_ddl("postgres")
        self.assertIn("JSONB", ddl)
        self.assertIn("BIGSERIAL PRIMARY KEY", ddl)
        self.assertIn("idempotency_key TEXT NOT NULL UNIQUE", ddl)

    def test_split_sql_respects_quotes_dollar_bodies_and_comments(self):
        sql = ("-- a comment; with a semicolon\nCREATE TABLE a (x TEXT DEFAULT 'a;b');\n"
               "DO $$ BEGIN EXECUTE 'SELECT 1; SELECT 2'; END $$;\n/* block; */ SELECT 'it''s; fine';")
        st = M.split_sql(sql)
        self.assertEqual(len(st), 3)
        self.assertIn("'a;b'", st[0])
        self.assertTrue(st[1].startswith("DO $$") and st[1].endswith("END $$"))
        self.assertEqual(st[2], "SELECT 'it''s; fine'")

    def test_model_follows_alter_drop_and_rename(self):
        m = M.model(["CREATE TABLE t (id BIGSERIAL PRIMARY KEY, a TEXT NOT NULL, b DOUBLE PRECISION, UNIQUE (a));",
                     "ALTER TABLE t ADD COLUMN IF NOT EXISTS c BOOLEAN DEFAULT FALSE, DROP COLUMN b;"
                     "ALTER TABLE t RENAME COLUMN a TO aa; CREATE TABLE u (x TEXT); DROP TABLE u;"
                     "CREATE UNIQUE INDEX IF NOT EXISTS ux_t ON t(aa); CREATE INDEX ix_gone ON t(c); DROP INDEX ix_gone;"])
        self.assertEqual(m["tables"], {"t": {"id": "BIGSERIAL", "aa": "TEXT", "c": "BOOLEAN"}})
        self.assertEqual(m["indexes"], {"ux_t"})

    def test_make_writes_the_next_migration_from_db_tables(self):
        d = _copy_migrations()
        n = len(M.load(d))
        tables = {**dbmod.TABLES, "probe_runs": [("id", "pk", ""), ("job", "text", "NOT NULL"), ("ok", "bool", "NOT NULL DEFAULT 0")],
                  "comments": dbmod.TABLES["comments"] + [("pinned", "bool", "NOT NULL DEFAULT 0")]}
        indexes = dbmod.INDEXES + ["CREATE INDEX IF NOT EXISTS ix_probe_runs_job ON probe_runs(job)"]
        with mock.patch.object(dbmod, "TABLES", tables), mock.patch.object(dbmod, "INDEXES", indexes):
            self.assertTrue(M.diff(M.model([m.sql for m in M.load(d)]), M.declared_model()))
            path = M.make("probe_runs", d)
            self.assertEqual(path.name, f"{n + 1:03d}_probe_runs.sql")
            body = path.read_text()
            self.assertIn("CREATE TABLE IF NOT EXISTS probe_runs", body)
            self.assertIn("ALTER TABLE comments ADD COLUMN IF NOT EXISTS pinned BOOLEAN DEFAULT FALSE;", body)
            self.assertEqual(M.diff(M.model([m.sql for m in M.load(d)]), M.declared_model()), [])
            self.assertIsNone(M.make("again", d))  # nothing left to add

    def test_an_edited_applied_migration_is_refused(self):
        files = M.load()
        applied = {1: {"checksum": "0" * 64, "applied_at": "2026-01-01"}}
        with self.assertRaises(M.MigrationError) as e:
            M._check(files, applied)
        self.assertIn("001_init.sql", str(e.exception))
        M._check(files, {1: {"checksum": files[0].checksum, "applied_at": "x"}})  # unchanged: fine

    def test_checksum_ignores_line_endings_only(self):
        self.assertEqual(M.checksum("a\nb\n"), M.checksum("a\r\nb\r\n"))
        self.assertNotEqual(M.checksum("a\nb\n"), M.checksum("a\nc\n"))

    def test_bad_file_names_and_duplicate_versions_are_errors(self):
        d = Path(tempfile.mkdtemp(prefix="pln-mig-"))
        (d / "001_init.sql").write_text("SELECT 1;")
        (d / "001_other.sql").write_text("SELECT 1;")
        with self.assertRaises(M.MigrationError):
            M.load(d)
        (d / "001_other.sql").unlink()
        (d / "2-bad.sql").write_text("SELECT 1;")
        with self.assertRaises(M.MigrationError):
            M.load(d)

    def test_sqlite_is_not_migrated(self):
        db = dbmod.DB(":memory:")
        self.assertEqual(M.migrate(db)["applied"], [])
        self.assertTrue(db.all("brands") == [])


class FakeRds:
    def __init__(self):
        self.calls = []

    def begin_transaction(self, **kw):
        self.calls.append(("begin", kw))
        return {"transactionId": "tx-1"}

    def commit_transaction(self, **kw):
        self.calls.append(("commit", kw))

    def rollback_transaction(self, **kw):
        self.calls.append(("rollback", kw))

    def execute_statement(self, **kw):
        self.calls.append(("exec", kw))
        return {"formattedRecords": "[]"}


class DataApiTransactionTests(unittest.TestCase):
    def _db(self):
        rds = dbmod._RdsData.__new__(dbmod._RdsData)
        rds.database, rds.cluster, rds.secret, rds.tx, rds.client = "growth", "arn:c", "arn:s", None, FakeRds()
        db = dbmod.DB.__new__(dbmod.DB)
        db.dialect, db.conn = "rdsdata", rds
        return db

    def test_statements_in_a_migration_share_one_data_api_transaction(self):
        db = self._db()
        with M._Tx(db):
            M._raw(db, "SELECT 1")
        kinds = [c[0] for c in db.conn.client.calls]
        self.assertEqual(kinds, ["begin", "exec", "commit"])
        self.assertEqual(db.conn.client.calls[1][1]["transactionId"], "tx-1")
        self.assertIsNone(db.conn.tx)
        M._raw(db, "SELECT 2")
        self.assertNotIn("transactionId", db.conn.client.calls[-1][1])

    def test_a_failure_rolls_the_data_api_transaction_back(self):
        db = self._db()
        with self.assertRaises(ValueError):
            with M._Tx(db):
                raise ValueError("boom")
        self.assertEqual([c[0] for c in db.conn.client.calls], ["begin", "rollback"])


@unittest.skipUnless(PG, "set PLN_TEST_DATABASE_URL to run the migrator against Postgres")
class PostgresMigrationTests(unittest.TestCase):
    def _db(self, url=None):
        from tests.helpers import test_db_url
        return dbmod.DB(url or test_db_url(), init=False)

    def _live(self, db) -> dict:
        rows = db.query("SELECT table_name, column_name, data_type FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name <> 'schema_migrations'")
        out: dict = {}
        for r in rows:
            out.setdefault(r["table_name"], {})[r["column_name"]] = PG_TYPES.get(r["data_type"], r["data_type"].upper())
        return out

    def test_a_fresh_database_built_by_migrations_matches_db_tables(self):
        db = self._db()
        r = M.migrate(db)
        self.assertEqual(r["applied"], [m.filename for m in M.load()])
        self.assertFalse(r["baselined"])
        declared = {t: {c: ("BIGINT" if ty == "BIGSERIAL" else ty) for c, ty in cols.items()}
                    for t, cols in M.declared_model()["tables"].items()}
        self.assertEqual(self._live(db), declared)
        idx = {r["indexname"] for r in db.query("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")}
        self.assertTrue(M.declared_model()["indexes"] <= idx)
        self.assertEqual(M.drift(db), [])
        self.assertEqual(M.migrate(db)["applied"], [])  # idempotent
        self.assertEqual([a["state"] for a in M.status(db)["applied"]], ["ok"] * len(M.load()))

    def test_boot_migrates_and_the_app_works_on_it(self):
        from pln_agent import accounts as acc_mod
        from tests.helpers import test_db_url
        db = dbmod.DB(test_db_url())  # init=True: DB.init_schema runs the migrator
        acc_mod.load_accounts(db, actor="test")
        self.assertTrue(db.all("accounts"))
        self.assertEqual(len(db.query("SELECT * FROM schema_migrations")), len(M.load()))

    def test_an_existing_database_is_baselined_and_gets_missing_columns(self):
        db = self._db()
        db._run_ddl(dbmod.render_ddl("postgres"))  # production: built by the old boot path, no schema_migrations
        db.execute("ALTER TABLE comments DROP COLUMN context")
        db.execute("DROP INDEX ix_llm_usage_at")
        db.execute("INSERT INTO brands (brand_id, name) VALUES ('keep', 'Kept')")
        self.assertTrue(M.status(db)["baseline_needed"])
        plan = M.migrate(db, dry_run=True)
        self.assertTrue(plan["baselined"])
        self.assertNotIn("001_init.sql", plan["would_apply"])
        self.assertIsNone(M._applied(db))  # dry run wrote nothing
        r = M.migrate(db)
        self.assertTrue(r["baselined"])
        self.assertNotIn("001_init.sql", r["applied"])
        self.assertIn("002_additive_columns.sql", r["applied"])
        self.assertEqual(M.drift(db), [])
        self.assertTrue(db.query("SELECT to_regclass('ix_llm_usage_at') IS NOT NULL AS ok")[0]["ok"])
        self.assertEqual(db.one("SELECT name FROM brands WHERE brand_id='keep'")["name"], "Kept")
        self.assertEqual([r["version"] for r in db.query("SELECT version FROM schema_migrations ORDER BY version")],
                         [m.version for m in M.load()])
        self.assertEqual(db.one("SELECT action FROM audit_log WHERE action='schema_migrated'")["action"], "schema_migrated")

    def test_two_instances_booting_together_migrate_once(self):
        from tests.helpers import test_db_url
        url = test_db_url()
        dbs = [self._db(url) for _ in range(3)]
        results, errors = [], []

        def run(d):
            try:
                results.append(M.migrate(d))
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        threads = [threading.Thread(target=run, args=(d,)) for d in dbs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sum(1 for r in results if r["applied"]), 1)
        self.assertEqual(len(dbs[0].query("SELECT * FROM schema_migrations")), len(M.load()))

    def test_a_failing_migration_rolls_back_entirely(self):
        db = self._db()
        M.migrate(db)
        d = _copy_migrations()
        nxt = len(M.load(d)) + 1
        (d / f"{nxt:03d}_broken.sql").write_text("ALTER TABLE brands ADD COLUMN half_done TEXT;\nSELECT no_such_function();\n")
        with self.assertRaises(M.MigrationError):
            M.migrate(db, directory=d)
        cols = {r["column_name"] for r in db.query("SELECT column_name FROM information_schema.columns "
                                                    "WHERE table_schema = current_schema() AND table_name = 'brands'")}
        self.assertNotIn("half_done", cols)
        self.assertNotIn(nxt, M._applied(db))

    def test_an_edited_applied_migration_stops_the_run(self):
        db = self._db()
        M.migrate(db)
        d = _copy_migrations()
        p = d / "002_additive_columns.sql"
        p.write_text(p.read_text() + "\n-- edited\n")
        with self.assertRaises(M.MigrationError):
            M.migrate(db, directory=d)
        self.assertEqual(M.status(db, d)["applied"][1]["state"], "modified")


if __name__ == "__main__":
    unittest.main()
