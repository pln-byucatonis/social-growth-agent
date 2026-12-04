"""Cost per post: what each model call and each render used, and what that comes to at the (estimated) prices in
config/costs.json.

Model calls are recorded where they're made (team.bedrock_call, llm.AnthropicProvider). Which post a call was for
comes from a light context set by the caller (`context(...)` / `tagged(...)`). Every LLM call site sets its purpose
(the step, as named in config/models.json), which also picks its model (pln_agent/models.py); the writers' room, the
editor and the critic also set the post. Recording never breaks the call it measures."""
from __future__ import annotations

import contextvars
import json
from contextlib import contextmanager
from datetime import datetime

from .config import CONFIG_DIR
from .db import DB, now_iso

_CTX: contextvars.ContextVar[dict] = contextvars.ContextVar("pln_cost_ctx", default={})
_default: dict = {}


@contextmanager
def context(db: DB | None = None, purpose: str | None = None, variant_id: str | None = None, asset_id: str | None = None):
    """Model calls inside are recorded against this post (and into this database)."""
    cur = _CTX.get()
    token = _CTX.set({**cur, **{k: v for k, v in (("db", db), ("purpose", purpose), ("variant_id", variant_id),
                                                   ("asset_id", asset_id)) if v is not None}})
    try:
        yield
    finally:
        _CTX.reset(token)


def tagged(fn, db: DB | None, purpose: str, variant_id: str | None = None, asset_id: str | None = None):
    """fn (an LLM call) wrapped so each call runs inside context(...)."""
    def call(*a, **k):
        with context(db, purpose, variant_id, asset_id):
            return fn(*a, **k)
    return call


def _db_for(db: DB | None) -> DB | None:
    if db is not None:
        return db
    if _CTX.get().get("db") is not None:
        return _CTX.get()["db"]
    if "db" not in _default:  # an untagged call (team chat, trend brief): the app's own database
        try:
            from .db import connect
            _default["db"] = connect()
        except Exception:  # noqa: BLE001
            _default["db"] = None
    return _default["db"]


def record_llm(model: str, input_tokens, output_tokens, purpose: str | None = None, variant_id: str | None = None,
               asset_id: str | None = None, db: DB | None = None) -> None:
    try:
        ctx = _CTX.get()
        d = _db_for(db)
        if d is None:
            return
        d.insert("llm_usage", {"at": now_iso(), "model": model or "", "input_tokens": int(input_tokens or 0),
                               "output_tokens": int(output_tokens or 0), "purpose": purpose or ctx.get("purpose"),
                               "variant_id": variant_id or ctx.get("variant_id"), "asset_id": asset_id or ctx.get("asset_id")})
    except Exception:  # noqa: BLE001 — measuring must never break the model call
        pass


def record_render(db: DB, variant_id: str, asset_id: str | None, cut: str | None, status: str, seconds: float) -> None:
    try:
        db.insert("render_usage", {"at": now_iso(), "variant_id": variant_id, "asset_id": asset_id, "cut": cut,
                                   "status": status, "seconds": round(float(seconds), 2)})
    except Exception:  # noqa: BLE001
        pass


# ---- prices ---------------------------------------------------------------------------------------

def prices() -> dict:
    try:
        return json.loads((CONFIG_DIR / "costs.json").read_text())
    except FileNotFoundError:
        return {"llm_per_1m_tokens": {"default": {"input": 0.0, "output": 0.0}}, "render_per_minute": 0.0, "estimated": True}


def _norm(model: str) -> str:
    m = (model or "").lower()
    for pre in ("us.", "global.", "eu.", "apac.", "anthropic."):
        if m.startswith(pre):
            m = m[len(pre):]
    return m.replace("anthropic.", "")


def price_for(model: str, table: dict | None = None) -> dict:
    t = (table or prices())["llm_per_1m_tokens"]
    m = _norm(model)
    hits = [k for k in t if k != "default" and m.startswith(k)]
    return t[max(hits, key=len)] if hits else t.get("default") or {"input": 0.0, "output": 0.0}


def llm_cost(model: str, input_tokens: int, output_tokens: int, table: dict | None = None) -> float:
    p = price_for(model, table)
    return (int(input_tokens or 0) * float(p["input"]) + int(output_tokens or 0) * float(p["output"])) / 1_000_000


def summary(db: DB, since: str | datetime, until: str | datetime | None = None) -> dict:
    """Spend from since up to and including until: by model, by purpose, renders."""
    since = since.isoformat() if isinstance(since, datetime) else since
    until = until.isoformat() if isinstance(until, datetime) else until
    cond, params = "at >= ?", [since]
    if until:
        cond += " AND at <= ?"
        params.append(until)
    table = prices()
    by_model, by_purpose = {}, {}
    calls = tin = tout = 0
    llm = 0.0
    for r in db.query(f"SELECT model, purpose, SUM(input_tokens) AS i, SUM(output_tokens) AS o, COUNT(*) AS n "
                      f"FROM llm_usage WHERE {cond} GROUP BY model, purpose", params):
        c = llm_cost(r["model"], r["i"] or 0, r["o"] or 0, table)
        llm += c
        calls, tin, tout = calls + r["n"], tin + (r["i"] or 0), tout + (r["o"] or 0)
        m = by_model.setdefault(r["model"] or "?", {"model": r["model"] or "?", "calls": 0, "input_tokens": 0, "output_tokens": 0, "usd": 0.0})
        m["calls"] += r["n"]; m["input_tokens"] += r["i"] or 0; m["output_tokens"] += r["o"] or 0; m["usd"] += c  # noqa: E702
        p = by_purpose.setdefault(r["purpose"] or "other", {"purpose": r["purpose"] or "other", "calls": 0, "usd": 0.0})
        p["calls"] += r["n"]; p["usd"] += c  # noqa: E702
    rr = db.one(f"SELECT COALESCE(SUM(seconds), 0) AS s, COUNT(*) AS n FROM render_usage WHERE {cond}", params) or {}
    minutes = float(rr.get("s") or 0) / 60
    render = minutes * float(table.get("render_per_minute") or 0)
    for d in (*by_model.values(), *by_purpose.values()):
        d["usd"] = round(d["usd"], 4)
    return {"llm_usd": round(llm, 4), "render_usd": round(render, 4), "total_usd": round(llm + render, 4),
            "llm_calls": calls, "input_tokens": tin, "output_tokens": tout, "renders": rr.get("n") or 0,
            "render_minutes": round(minutes, 1), "estimated": bool(table.get("estimated", True)),
            "by_model": sorted(by_model.values(), key=lambda d: -d["usd"]),
            "by_purpose": sorted(by_purpose.values(), key=lambda d: -d["usd"])}
