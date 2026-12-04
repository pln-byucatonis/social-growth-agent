"""Static scan of the SQL the agent sends to the ops portal database (calls on a variable named `ops`).

Used by tests/test_contracts.py to check every table and column the agent reads or writes is listed in
contracts/ops_db.json. The scan rebuilds each SQL string from the source (f-string holes and dynamic parts become
`?`; a list of WHERE fragments joined into the SQL is resolved from the same function)."""
from __future__ import annotations

import ast
import re
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "pln_agent"
METHODS = {"query", "one", "execute", "all", "get", "insert", "insert_many", "update"}
KEYWORDS = {
    "select", "from", "where", "and", "or", "not", "in", "is", "null", "as", "on", "join", "left", "right", "inner",
    "outer", "full", "cross", "order", "by", "group", "having", "limit", "offset", "distinct", "like", "ilike",
    "update", "set", "insert", "into", "values", "desc", "asc", "over", "partition", "case", "when", "then", "else",
    "end", "true", "false", "with", "exists", "between", "union", "all", "any", "nulls", "first", "last", "returning",
    "conflict", "do", "nothing", "excluded", "interval", "current_date", "now",
}


def _fragments(fn: ast.AST, name: str) -> list[str]:
    """String constants assigned to / appended to list `name` inside fn."""
    out = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            out += [c.value for c in ast.walk(node.value) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("append", "extend")
                and isinstance(node.func.value, ast.Name) and node.func.value.id == name):
            for a in node.args:
                out += [c.value for c in ast.walk(a) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
    return out


def _sql(node: ast.AST, fn: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "?" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _sql(node.left, fn) + _sql(node.right, fn)
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "join"
            and isinstance(node.func.value, ast.Constant) and node.args and isinstance(node.args[0], ast.Name)):
        frags = [f for f in _fragments(fn, node.args[0].id) if not re.fullmatch(r"[?,\s]*", f)]
        return f" {node.func.value.value} ".join(frags) if frags else "?"
    return "?"


def ops_statements() -> list[tuple[str, int, str]]:
    """[(module path, line, sql)] for every call ops.<method>(sql, ...) in pln_agent."""
    out = []
    for path in sorted(PKG.rglob("*.py")):
        tree = ast.parse(path.read_text())
        funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for fn in funcs:
            for node in ast.walk(fn):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in METHODS):
                    continue
                v = node.func.value
                is_ops = (isinstance(v, ast.Name) and v.id == "ops") or (isinstance(v, ast.Attribute) and v.attr == "ops")
                if is_ops and node.args:
                    out.append((str(path.relative_to(PKG.parent)), node.lineno, _sql(node.args[0], fn)))
    return sorted(set(out))


def references(sql: str) -> dict:
    """{"tables": {name}, "columns": {(qualifier|None, column)}, "aliases": {alias: table}} of one statement."""
    s = re.sub(r"'(?:[^']|'')*'", "''", sql)
    tables, aliases = set(), {}
    for m in re.finditer(r"\b(?:FROM|JOIN|UPDATE|INTO)\s+([A-Za-z_]\w*)(?:\s+(?:AS\s+)?([A-Za-z_]\w*))?", s, re.I):
        t, a = m.group(1), m.group(2)
        tables.add(t)
        if a and a.lower() not in KEYWORDS:
            aliases[a] = t
    as_names = {m.group(1) for m in re.finditer(r"\bAS\s+([A-Za-z_]\w*)", s, re.I)}
    sub_aliases = {m.group(1) for m in re.finditer(r"\)\s+(?:AS\s+)?([A-Za-z_]\w*)", s, re.I)
                   if m.group(1).lower() not in KEYWORDS}
    cols = set()
    for m in re.finditer(r"(?<![\w.])([A-Za-z_]\w*)(?:\.(\*|[A-Za-z_]\w*))?(\s*\()?", s):
        a, b, call = m.group(1), m.group(2), m.group(3)
        if call and not b:
            continue  # a function
        if b:
            if b != "*":
                cols.add((a, b))
            continue
        if a.lower() in KEYWORDS or a in tables or a in aliases or a in as_names or a in sub_aliases:
            continue
        cols.add((None, a))
    return {"tables": tables, "columns": cols, "aliases": aliases, "derived": as_names | sub_aliases}
