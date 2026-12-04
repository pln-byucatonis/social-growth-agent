"""The dashboard's route table is a contract with the ops portal proxy and every template link.

tests/fixtures/route_table.json was generated from the single-file app.py before it was split into
pln_agent/web/routes/. This test proves the split kept every path, method and route name, and that a
concrete URL for each route still reaches the same handler (FastAPI matches in registration order, so a
reordered `{x:path}` route could silently shadow another).

Regenerate deliberately after adding or removing a route:
  PLN_WRITE_ROUTE_TABLE=1 python -m unittest tests.test_route_table
"""
import json
import os
import re
import unittest
from pathlib import Path

import helpers  # noqa: F401 — test env defaults

SNAPSHOT = Path(__file__).parent / "fixtures" / "route_table.json"


def _sample(path: str) -> str:
    path = re.sub(r"\{[^}:]+:path\}", "seg-a/seg-b", path)
    return re.sub(r"\{[^}]+\}", "1", path)


def _resolve(app, path: str, method: str) -> str:
    from starlette.routing import Match
    scope = {"type": "http", "path": path, "method": method, "root_path": "", "path_params": {},
             "query_string": b"", "headers": []}
    partial = None
    for r in app.router.routes:
        m, _ = r.matches(scope)
        if m == Match.FULL:
            return r.name
        if m == Match.PARTIAL and partial is None:
            partial = r.name
    return f"405:{partial}" if partial else "404"


def route_table(app) -> list[dict]:
    rows = []
    for r in app.router.routes:
        path = getattr(r, "path", "")
        methods = sorted(getattr(r, "methods", None) or [])
        row = {"path": path, "methods": methods, "name": r.name}
        row["resolves"] = {m: _resolve(app, _sample(path), m) for m in (methods or ["GET"])}
        rows.append(row)
    return sorted(rows, key=lambda x: (x["path"], x["methods"], x["name"]))


class RouteTableTest(unittest.TestCase):
    def test_route_table_matches_snapshot(self):
        from pln_agent.web import app as web
        now = route_table(web.app)
        if os.environ.get("PLN_WRITE_ROUTE_TABLE") == "1":
            SNAPSHOT.write_text(json.dumps(now, indent=1) + "\n", encoding="utf-8")
        want = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        self.assertEqual(len(now), len(want))
        key = lambda r: (r["path"], tuple(r["methods"]))  # noqa: E731
        self.assertEqual(sorted(map(key, now)), sorted(map(key, want)), "paths/methods changed")
        self.assertEqual(want, now)


if __name__ == "__main__":
    unittest.main()
