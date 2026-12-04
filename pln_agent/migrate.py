"""Numbered schema migrations for Postgres (psycopg or the Aurora Data API).

The files in migrations/postgres/NNN_<name>.sql are the schema's history. On boot (DB.init_schema) and from
`python -m pln_agent migrate`, every file not yet recorded in `schema_migrations` is applied in order, all inside
one transaction that holds a Postgres advisory lock, so two instances booting together never race: the second waits,
then finds nothing pending. A file that fails rolls the whole run back.

Rules (docs/OPERATOR_RUNBOOK.md, "Schema migrations"):
* Never edit a migration that has been applied anywhere: its checksum is recorded, and a changed file stops the boot.
  Change the schema with a new file (`python -m pln_agent migrate --make <name>` writes it from db.TABLES).
* Every schema change lands twice: in db.TABLES (SQLite + tests) and in a new migration. A test builds a database
  from the migrations and compares it with db.TABLES, so drift fails CI either way.
* Statements run inside a transaction: no CREATE INDEX CONCURRENTLY, VACUUM or ALTER TYPE ... ADD VALUE.

Baseline: 001_init.sql is the schema as production already has it. A database that already has those tables but
no schema_migrations (production before this module) gets 001 recorded as applied without running it; 002 then
adds, idempotently, any column or index such a database may have missed.

SQLite (local dev and tests) is not migrated: it keeps building from db.render_ddl().
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .config import ROOT

log = logging.getLogger("pln_agent.migrate")

MIGRATIONS_DIR = ROOT / "migrations" / "postgres"
TABLE = "schema_migrations"
BASELINE_VERSION = 1
LOCK_CLASS = 0x504C4E  # "PLN": advisory lock (class, hashtext(current_schema())), one per schema
LOCK_TIMEOUT = "60s"   # a migration waiting on a busy table fails the boot instead of stalling every query behind it
_FILE = re.compile(r"^(\d{3,})_([a-z0-9_]+)\.sql$")

CREATE_TABLE = (f"CREATE TABLE IF NOT EXISTS {TABLE} (version INTEGER PRIMARY KEY, name TEXT NOT NULL, "
                "applied_at TEXT NOT NULL, checksum TEXT NOT NULL)")


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    path: Path
    sql: str

    @property
    def filename(self) -> str:
        return self.path.name

    @property
    def checksum(self) -> str:
        return checksum(self.sql)


def checksum(sql: str) -> str:
    return hashlib.sha256(sql.replace("\r\n", "\n").encode()).hexdigest()


def load(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    out, seen = [], {}
    for p in sorted(directory.glob("*.sql")):
        m = _FILE.match(p.name)
        if not m:
            raise MigrationError(f"{p.name}: migration files are named NNN_snake_name.sql")
        v = int(m.group(1))
        if v in seen:
            raise MigrationError(f"{p.name} and {seen[v]} share version {v}")
        seen[v] = p.name
        out.append(Migration(v, m.group(2), p, p.read_text()))
    return sorted(out, key=lambda m: m.version)


# --- SQL splitting -----------------------------------------------------------------------------------------------

def split_sql(text: str) -> list[str]:
    """Statements of a SQL file, split on top-level semicolons (quotes, dollar-quoted bodies and comments respected)."""
    out, buf, i, n = [], [], 0, len(text)
    while i < n:
        ch = text[i]
        if text.startswith("--", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
            buf.append("\n")
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if ch in ("'", '"'):
            j = i + 1
            while j < n:
                if text[j] == ch and text[j + 1:j + 2] == ch:
                    j += 2
                    continue
                if text[j] == ch:
                    break
                j += 1
            buf.append(text[i:j + 1])
            i = j + 1
            continue
        if ch == "$":
            m = re.match(r"\$[A-Za-z_]*\$", text[i:])
            if m:
                tag = m.group(0)
                j = text.find(tag, i + len(tag))
                j = n if j < 0 else j + len(tag)
                buf.append(text[i:j])
                i = j
                continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    stmt = "".join(buf).strip()
    if stmt:
        out.append(stmt)
    return out


# --- a static model of what the migrations build (no database needed) --------------------------------------------

_CONSTRAINT_WORDS = {"NOT", "NULL", "DEFAULT", "PRIMARY", "UNIQUE", "REFERENCES", "CHECK", "CONSTRAINT",
                     "GENERATED", "COLLATE"}
_TABLE_CONSTRAINT = re.compile(r"^(PRIMARY\s+KEY|UNIQUE|CONSTRAINT|FOREIGN\s+KEY|CHECK|EXCLUDE)\b", re.I)


def _split_top(s: str) -> list[str]:
    parts, depth, cur = [], 0, []
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur).strip())
    return parts


def _coldef(defn: str) -> tuple[str, str]:
    words = defn.split()
    name, typ = words[0].strip('"').lower(), []
    for w in words[1:]:
        if w.upper() in _CONSTRAINT_WORDS:
            break
        typ.append(w.upper())
    return name, " ".join(typ)


def model(sql_texts: list[str]) -> dict:
    """{"tables": {table: {column: TYPE}}, "indexes": {name}} that running these files on an empty schema builds.
    Understands CREATE/DROP TABLE, ALTER TABLE ADD/DROP/RENAME/ALTER COLUMN, RENAME TO, CREATE/DROP INDEX; anything
    else (DO blocks, data fixes) is taken to change no table shape."""
    tables: dict[str, dict[str, str]] = {}
    indexes: set[str] = set()
    for text in sql_texts:
        for st in split_sql(text):
            s = " ".join(st.split())
            if m := re.match(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+) \((.*)\)$", s, re.I):
                t = m.group(1).lower()
                if t in tables and "IF NOT EXISTS" in s.upper():
                    continue
                tables[t] = dict(_coldef(d) for d in _split_top(m.group(2)) if not _TABLE_CONSTRAINT.match(d))
            elif m := re.match(r"DROP TABLE (?:IF EXISTS )?(\w+)", s, re.I):
                tables.pop(m.group(1).lower(), None)
            elif m := re.match(r"ALTER TABLE (?:IF EXISTS )?(?:ONLY )?(\w+) (.*)$", s, re.I):
                t = m.group(1).lower()
                cols = tables.setdefault(t, {})
                for action in _split_top(m.group(2)):
                    if a := re.match(r"ADD (?:COLUMN )?(?:IF NOT EXISTS )?(.*)$", action, re.I):
                        if not _TABLE_CONSTRAINT.match(a.group(1)):
                            name, typ = _coldef(a.group(1))
                            cols.setdefault(name, typ)
                    elif a := re.match(r"DROP (?:COLUMN )?(?:IF EXISTS )?(\w+)", action, re.I):
                        cols.pop(a.group(1).lower(), None)
                    elif a := re.match(r"RENAME (?:COLUMN )?(\w+) TO (\w+)", action, re.I):
                        if a.group(1).lower() in cols:
                            cols[a.group(2).lower()] = cols.pop(a.group(1).lower())
                    elif a := re.match(r"RENAME TO (\w+)", action, re.I):
                        tables[a.group(1).lower()] = tables.pop(t)
                    elif a := re.match(r"ALTER (?:COLUMN )?(\w+) (?:SET DATA )?TYPE (.*)$", action, re.I):
                        cols[a.group(1).lower()] = _coldef("x " + a.group(2))[1]
            elif m := re.match(r"CREATE (?:UNIQUE )?INDEX (?:IF NOT EXISTS )?(\w+) ON", s, re.I):
                indexes.add(m.group(1).lower())
            elif m := re.match(r"DROP INDEX (?:IF EXISTS )?(\w+)", s, re.I):
                indexes.discard(m.group(1).lower())
    return {"tables": tables, "indexes": indexes}


def declared_model() -> dict:
    """What db.TABLES / db.INDEXES say the Postgres schema is."""
    from .db import INDEXES, TABLES, _TYPES
    pg = _TYPES["postgres"]
    tables = {t: {c: (pg[ty].split(" PRIMARY KEY")[0]) for c, ty, _ in cols} for t, cols in TABLES.items()}
    idx = {re.match(r"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS (\w+)", i).group(1).lower() for i in INDEXES}
    return {"tables": tables, "indexes": idx}


def diff(built: dict, declared: dict) -> list[str]:
    """Human-readable differences between what the migrations build and what db.TABLES declares."""
    out = []
    for t in sorted(set(declared["tables"]) - set(built["tables"])):
        out.append(f"table {t} is in db.TABLES but no migration creates it")
    for t in sorted(set(built["tables"]) - set(declared["tables"])):
        out.append(f"table {t} is created by a migration but missing from db.TABLES")
    for t in sorted(set(built["tables"]) & set(declared["tables"])):
        b, d = built["tables"][t], declared["tables"][t]
        for c in sorted(set(d) - set(b)):
            out.append(f"column {t}.{c} is in db.TABLES but no migration adds it")
        for c in sorted(set(b) - set(d)):
            out.append(f"column {t}.{c} is added by a migration but missing from db.TABLES")
        for c in sorted(set(b) & set(d)):
            if b[c] != d[c]:
                out.append(f"column {t}.{c}: migrations make it {b[c]}, db.TABLES says {d[c]}")
    for i in sorted(declared["indexes"] - built["indexes"]):
        out.append(f"index {i} is in db.INDEXES but no migration creates it")
    for i in sorted(built["indexes"] - declared["indexes"]):
        out.append(f"index {i} is created by a migration but missing from db.INDEXES")
    return out


def make_sql(built: dict) -> str:
    """The SQL that brings the migrated schema up to db.TABLES / db.INDEXES (additions only; removals are listed as
    comments because dropping data is a decision, not a diff)."""
    from .db import INDEXES, TABLES, _TYPES, render_table
    pg, lines = _TYPES["postgres"], []
    for t, cols in TABLES.items():
        if t not in built["tables"]:
            lines.append(render_table(t, "postgres"))
            continue
        for c, ty, cons in cols:
            if c not in built["tables"][t]:
                default = " DEFAULT FALSE" if ty == "bool" and "DEFAULT 0" in cons else (
                    " DEFAULT TRUE" if ty == "bool" and "DEFAULT 1" in cons else "")
                lines.append(f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS {c} {pg[ty]}{default};")
    for i in INDEXES:
        name = re.match(r"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS (\w+)", i).group(1).lower()
        if name not in built["indexes"]:
            lines.append(i + ";")
    for d in diff(built, declared_model()):
        if "missing from db." in d or ": migrations make it" in d:
            lines.append(f"-- NOT HANDLED: {d}")
    return "\n\n".join(lines) + ("\n" if lines else "")


def make(name: str, directory: Path = MIGRATIONS_DIR) -> Path | None:
    """Write the next numbered migration from the difference between the migrations and db.TABLES."""
    if not re.fullmatch(r"[a-z0-9_]+", name):
        raise MigrationError("migration names are snake_case: letters, digits and _")
    files = load(directory)
    body = make_sql(model([m.sql for m in files]))
    if not body.strip():
        return None
    nxt = (files[-1].version if files else 0) + 1
    path = directory / f"{nxt:03d}_{name}.sql"
    path.write_text(f"-- {nxt:03d}_{name}: written by `python -m pln_agent migrate --make {name}`; review before "
                    "committing.\n-- Never edit this file once it has been applied anywhere: add a new one.\n\n" + body)
    return path


# --- running against a database ----------------------------------------------------------------------------------

def _raw(db, sql: str) -> list[dict]:
    """One statement, no parameter translation (a migration may contain ? or % literally)."""
    if db.dialect == "postgres":
        with db.conn.cursor() as cur:
            cur.execute(sql)
            return list(cur.fetchall()) if cur.description else []
    return db.conn._exec(sql, [])


def _q(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


class _Tx:
    """One transaction across statements: psycopg's transaction block, or a Data API transaction id."""

    def __init__(self, db):
        self.db = db

    def __enter__(self):
        if self.db.dialect == "postgres":
            self._cm = self.db.conn.transaction()
            self._cm.__enter__()
        else:
            c = self.db.conn
            c.tx = c.client.begin_transaction(resourceArn=c.cluster, secretArn=c.secret, database=c.database)["transactionId"]
        return self

    def __exit__(self, et, ev, tb):
        if self.db.dialect == "postgres":
            return self._cm.__exit__(et, ev, tb)
        c, tid = self.db.conn, self.db.conn.tx
        c.tx = None
        if et is None:
            c.client.commit_transaction(resourceArn=c.cluster, secretArn=c.secret, transactionId=tid)
        else:
            c.client.rollback_transaction(resourceArn=c.cluster, secretArn=c.secret, transactionId=tid)
        return False


def _table_exists(db, name: str) -> bool:
    r = _raw(db, f"SELECT to_regclass({_q(name)}) IS NOT NULL AS ok")
    return bool(r and r[0].get("ok"))


def _applied(db) -> dict[int, dict] | None:
    if not _table_exists(db, TABLE):
        return None
    return {int(r["version"]): r for r in _raw(db, f"SELECT version, name, applied_at, checksum FROM {TABLE} ORDER BY version")}


def _existing_baseline_tables(db, files: list[Migration]) -> list[str]:
    base = next((m for m in files if m.version == BASELINE_VERSION), None)
    names = sorted(model([base.sql])["tables"]) if base else []
    if not names:
        return []
    rows = _raw(db, "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() "
                    f"AND table_name IN ({', '.join(_q(n) for n in names)})")
    return [r["table_name"] for r in rows]


def _check(files: list[Migration], applied: dict[int, dict]) -> None:
    by = {m.version: m for m in files}
    bad = [f"{by[v].filename} (applied {r['applied_at']})" for v, r in applied.items()
           if v in by and r["checksum"] != by[v].checksum]
    if bad:
        raise MigrationError("applied migration(s) were edited: " + ", ".join(bad) + ". Never edit an applied "
                             "migration; restore the file and put the change in a new numbered migration.")


def status(db, directory: Path = MIGRATIONS_DIR) -> dict:
    if db.dialect == "sqlite":
        return {"dialect": "sqlite", "note": "SQLite builds from db.render_ddl(); migrations are Postgres only"}
    files = load(directory)
    applied = _applied(db) or {}
    by = {m.version: m for m in files}
    baseline = not applied and bool(_existing_baseline_tables(db, files))
    return {
        "dialect": db.dialect,
        "applied": [{"version": v, "name": r["name"], "applied_at": r["applied_at"],
                     "state": ("modified" if v in by and r["checksum"] != by[v].checksum else
                               "ok" if v in by else "no file")} for v, r in sorted(applied.items())],
        "pending": [m.filename for m in files if m.version not in applied
                    and not (baseline and m.version == BASELINE_VERSION)],
        "baseline_needed": baseline,
        "drift": drift(db),
    }


def drift(db) -> list[str]:
    """What the live schema lacks compared with db.TABLES (missing tables / columns). Empty when in step."""
    from .db import TABLES
    rows = _raw(db, "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()")
    have: dict[str, set] = {}
    for r in rows:
        have.setdefault(r["table_name"], set()).add(r["column_name"])
    out = []
    for t, cols in TABLES.items():
        if t not in have:
            out.append(f"missing table {t}")
            continue
        out += [f"missing column {t}.{c}" for c, _, _ in cols if c not in have[t]]
    return out


def migrate(db, dry_run: bool = False, actor: str = "migrator", directory: Path = MIGRATIONS_DIR) -> dict:
    """Apply pending migrations. Returns {"applied": [...], "baselined": bool, ...}; dry_run only reports the plan."""
    from .db import now_iso
    if db.dialect == "sqlite":
        return {"applied": [], "baselined": False, "note": "SQLite builds from db.render_ddl()"}
    files = load(directory)
    applied = _applied(db)
    if applied is not None:  # fast path: nothing to do needs no lock or transaction
        _check(files, applied)
        if all(m.version in applied for m in files):
            return {"applied": [], "baselined": False}
    if dry_run:
        base = applied is None or not applied
        baseline = base and bool(_existing_baseline_tables(db, files))
        todo = [m for m in files if m.version not in (applied or {}) and not (baseline and m.version == BASELINE_VERSION)]
        return {"dry_run": True, "baselined": baseline, "applied": [],
                "would_apply": [m.filename for m in todo],
                "statements": {m.filename: len(split_sql(m.sql)) for m in todo}}
    done, baselined = [], False
    with _Tx(db):
        _raw(db, f"SELECT count(*) AS n FROM (SELECT pg_advisory_xact_lock({LOCK_CLASS}, hashtext(current_schema()))) AS l")
        _raw(db, f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        _raw(db, CREATE_TABLE)
        applied = _applied(db) or {}  # re-read under the lock: another instance may have just migrated
        _check(files, applied)
        if not applied and _existing_baseline_tables(db, files):
            base = next(m for m in files if m.version == BASELINE_VERSION)
            _raw(db, f"INSERT INTO {TABLE} (version, name, applied_at, checksum) VALUES "
                     f"({base.version}, {_q(base.name)}, {_q(now_iso())}, {_q(base.checksum)})")
            applied[base.version] = {"version": base.version}
            baselined = True
        for m in files:
            if m.version in applied:
                continue
            for stmt in split_sql(m.sql):
                try:
                    _raw(db, stmt)
                except Exception as e:
                    raise MigrationError(f"{m.filename} failed (nothing was applied): {str(e)[:300]}\n-- {stmt[:300]}") from e
            _raw(db, f"INSERT INTO {TABLE} (version, name, applied_at, checksum) VALUES "
                     f"({m.version}, {_q(m.name)}, {_q(now_iso())}, {_q(m.checksum)})")
            done.append(m.filename)
        if done or baselined:
            detail = {"applied": done, "baselined": baselined}
            _raw(db, "INSERT INTO audit_log (at, actor, action, entity, entity_id, detail) VALUES "
                     f"({_q(now_iso())}, {_q(actor)}, 'schema_migrated', {_q(TABLE)}, {_q(done[-1] if done else '001')}, "
                     f"CAST({_q(json.dumps(detail))} AS jsonb))")
    if done or baselined:
        log.info("schema migrations: baselined=%s applied=%s", baselined, done)
    return {"applied": done, "baselined": baselined}
