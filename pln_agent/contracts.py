"""The JSON contracts shared with the ops portal (contracts/*.json, JSON Schema draft 2020-12).

The ops portal keeps identical copies; scripts/contracts_check.py validates a file or an S3 object against one.
Readers call `errors()` and skip what does not match, saying why, instead of half-importing it. Without the
`jsonschema` package (requirements.txt) validation is skipped and the readers' own checks still apply.
"""
from __future__ import annotations

import json
import logging
from functools import lru_cache

from .config import ROOT

log = logging.getLogger("pln_agent.contracts")

CONTRACTS_DIR = ROOT / "contracts"
FILES = {
    "media_inbox_sidecar": "media_inbox_sidecar.v1.schema.json",
    "calendar_feed": "calendar_feed.v1.schema.json",
    "talent_handles": "talent_handles.v1.schema.json",
    "episode_clip_sidecar": "episode_clip_sidecar.v1.schema.json",
    "ops_db": "ops_db.json",  # validates the social_post.media {"growth": ...} value the agent writes
}


@lru_cache(maxsize=None)
def schema(name: str) -> dict:
    return json.loads((CONTRACTS_DIR / FILES[name]).read_text())


@lru_cache(maxsize=None)
def _validator(name: str):
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        log.warning("jsonschema is not installed: %s is not validated against its contract", name)
        return None
    s = schema(name)
    Draft202012Validator.check_schema(s)
    return Draft202012Validator(s)


def _fmt(e) -> str:
    where = "/".join(str(p) for p in e.absolute_path) or "(root)"
    return f"{where}: {e.message}"[:200]


def raw_errors(name: str, doc) -> list:
    v = _validator(name)
    return sorted(v.iter_errors(doc), key=lambda e: list(map(str, e.absolute_path))) if v else []


def errors(name: str, doc) -> list[str]:
    """[] when doc matches the contract, else readable errors ("path: message")."""
    return [_fmt(e) for e in raw_errors(name, doc)]


def split(name: str, doc, key: str) -> tuple[list[str], dict[int, list[str]]]:
    """For a file holding a list (`key`) of independent items: (errors outside the items, {item index: errors}).
    A reader skips the whole file on the first, and only the bad items on the second."""
    envelope, items = [], {}
    for e in raw_errors(name, doc):
        p = list(e.absolute_path)
        if len(p) >= 2 and p[0] == key and isinstance(p[1], int):
            items.setdefault(p[1], []).append(_fmt(e))
        else:
            envelope.append(_fmt(e))
    return envelope, items
