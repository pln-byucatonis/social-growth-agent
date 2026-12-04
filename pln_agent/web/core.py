"""Dashboard core: the FastAPI app, auth + read-cache middleware, and the helpers every route module shares.

Two ways to run it:
* Local: binds 127.0.0.1. Optional HTTP Basic auth via PLN_DASHBOARD_PASSWORD; reviewers type their name.
* Behind the ops portal (ops.proleaguenetwork.com → /api/social-agent/*): PLN_AGENT_API_KEY is set, every
  request must carry it as a bearer token (only the ops proxy has it), and the signed-in Cognito user arrives
  in X-PLN-User-Email / X-PLN-User-Admin. Reviewer identity comes from that header, not a form field, and
  changes require an ops admin. X-Forwarded-Prefix makes every link resolve under the proxy path.

Every action goes through the same workflow functions as the CLI, so gates and audit are identical.
Routes live in pln_agent/web/routes/ and are included by pln_agent/web/app.py (the uvicorn entry point), which
also aliases `pln_agent.web.app` to this module. Mutable state (`settings`, `_db`, `BACKGROUND`, `TEAM_TASK_HOOKS`)
is read through `core.<name>` at call time so tests can swap it.
"""
from __future__ import annotations

import base64
import os
import re
import secrets
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import migration as mig
from ..config import load_settings
from ..db import DB, now_iso
from ..workflow import WorkflowError, kill_switch_on

HERE = Path(__file__).parent
settings = load_settings()
app = FastAPI(title="PLN Social Growth Agent", docs_url=None, redoc_url=None)
templates = Jinja2Templates(directory=str(HERE / "templates"))
from .ui import register as _register_ui  # noqa: E402

fmt = _register_ui(templates, settings, lambda: db())
settings.render_dir.mkdir(parents=True, exist_ok=True)
app.mount("/renders", StaticFiles(directory=str(settings.render_dir)), name="renders")
_db: DB | None = None
QUEUE_LIMIT = 300
_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9._-]+)*$")


def db() -> DB:
    global _db
    if _db is None:
        _db = DB(settings.database_url)
        if not _db.one("SELECT account_id FROM accounts LIMIT 1"):  # first boot of a fresh database
            from ..accounts import load_accounts
            load_accounts(_db, actor="bootstrap")
            mig.sync_decisions(_db)
        if os.environ.get("PLN_WORKER", "").lower() in ("1", "on", "true"):
            from ..worker import start_background
            start_background(DB(settings.database_url), settings)  # own connection for the thread
    return _db


@app.on_event("startup")
def _warm():
    if os.environ.get("PLN_WORKER", "").lower() in ("1", "on", "true"):
        db()


@app.middleware("http")
async def read_cache(request: Request, call_next):
    """Pages read through one per-request cache: on the Data API every statement is a ~40 ms round trip."""
    if request.method not in ("GET", "HEAD") or request.url.path in ("/healthz", "/internal/tick"):
        return await call_next(request)
    with db().request_cache():
        return await call_next(request)


@app.middleware("http")
async def auth(request: Request, call_next):
    request.state.user = None
    request.state.admin = False
    if request.url.path == "/healthz":
        return await call_next(request)
    if request.url.path == "/internal/tick":  # scheduler → service; key only, no user identity
        key = settings.agent_api_key or os.environ.get("PLN_AGENT_API_KEY", "")
        hdr = request.headers.get("authorization", "")
        if not (key and hdr.startswith("Bearer ") and secrets.compare_digest(hdr[7:], key)):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)
    key = settings.agent_api_key or os.environ.get("PLN_AGENT_API_KEY", "")
    if key:
        hdr = request.headers.get("authorization", "")
        if not (hdr.startswith("Bearer ") and secrets.compare_digest(hdr[7:], key)):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        email = (request.headers.get("x-pln-user-email") or "").strip().lower()
        if not email:
            return JSONResponse({"error": "missing user identity"}, status_code=401)
        request.state.user = email
        request.state.admin = request.headers.get("x-pln-user-admin") == "1"
        if request.method not in ("GET", "HEAD") and not request.state.admin:
            return JSONResponse({"error": "ops admin required for changes"}, status_code=403)
        return await call_next(request)
    pw = os.environ.get("PLN_DASHBOARD_PASSWORD")
    if pw:
        hdr = request.headers.get("authorization", "")
        ok = False
        if hdr.startswith("Basic "):
            try:
                _, _, given = base64.b64decode(hdr[6:]).decode().partition(":")
                ok = secrets.compare_digest(given, pw)
            except Exception:
                ok = False
        if not ok:
            return HTMLResponse("auth required", status_code=401, headers={"WWW-Authenticate": "Basic"})
    return await call_next(request)


def base(request: Request) -> str:
    p = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    return p if _PREFIX_RE.match(p) else ""


def who(request: Request, typed: str) -> str:
    """The acting reviewer: the ops-portal user when proxied, else the typed name (local mode)."""
    name = request.state.user or (typed or "").strip()
    if not name:
        raise WorkflowError("Enter your name (reviewer identity is recorded in the audit log).")
    return name


BACKGROUND = True  # tests set False to run slow actions inline on the injected database


def run_later(name: str, fn, actor: str = "") -> None:
    """Run fn(db) after the response: the ops proxy gives a request 25 seconds. Progress lands in
    settings_kv bg:<name> so the page can show it."""
    import json as _json
    import threading

    def work(d):
        d.kv_set(f"bg:{name}", _json.dumps({"state": "running", "started": now_iso()}), actor or "dashboard")
        try:
            msg = fn(d)
            d.kv_set(f"bg:{name}", _json.dumps({"state": "done", "finished": now_iso(), "msg": msg or ""}), actor or "dashboard")
        except Exception as e:  # noqa: BLE001 — surfaced on the page
            d.kv_set(f"bg:{name}", _json.dumps({"state": "failed", "finished": now_iso(), "msg": str(e)[:300]}), actor or "dashboard")
    if not BACKGROUND:
        work(db())
        return
    threading.Thread(target=lambda: work(DB(settings.database_url, init=False)), daemon=True, name=f"bg-{name}").start()


def bg_status(name: str) -> dict | None:
    import json as _json
    raw = db().kv_get(f"bg:{name}")
    return _json.loads(raw) if raw else None


def ctx(request: Request, **kw) -> dict:
    return {"request": request, "dry_run": settings.dry_run, "publishing_enabled": settings.publishing_enabled,
            "kill": kill_switch_on(db()), "base": base(request), "user": request.state.user,
            "ops_connected": bool(settings.ops_database_url),
            # framed inside the ops portal: the portal sidebar is the nav, so hide ours
            "embedded": request.headers.get("sec-fetch-dest") == "iframe",
            "msg": request.query_params.get("msg"), "err": request.query_params.get("err"),
            "health_problems": _health_problems(), **kw}


def _health_problems() -> list[dict]:
    from ..health import latest, problems
    try:
        return problems(latest(db()))
    except Exception:  # noqa: BLE001 — never break a page over the banner
        return []


def back(request: Request, url: str, msg: str = "", err: str = "") -> RedirectResponse:
    q = urlencode({k: v for k, v in (("msg", msg), ("err", err)) if v})
    sep = "&" if "?" in url else "?"  # the url may already carry a query (/runsheet?day=…)
    return RedirectResponse(base(request) + url + (sep + q if q else ""), status_code=303)


def page(request: Request, name: str, **kw):
    return templates.TemplateResponse(request, name, ctx(request, **kw))


def _render_url(request: Request, v: dict) -> str:
    """A playable URL for the post's finished render (presigned when it lives in S3)."""
    path = v.get("render_path") or ""
    if path.startswith("s3://"):
        # a stable link that signs a fresh S3 URL on every load, so a page left open doesn't end up with dead
        # videos when the signature expires; the file name stays in it (templates tell video from image by it)
        return base(request) + "/media/render/" + quote(path.rsplit("/", 1)[-1]) + "?v=" + quote(v["variant_id"], safe="")
    if path:
        try:
            return base(request) + "/renders/" + str(Path(path).relative_to(settings.render_dir))
        except ValueError:
            return ""
    return ""


def _admin(request: Request) -> None:
    if settings.agent_api_key and not request.state.admin:
        raise HTTPException(403, "ops admin required")


def _kick_team_tasks() -> None:
    from .. import team_tasks
    if BACKGROUND:
        team_tasks.start(settings)
    else:
        team_tasks.advance(db(), settings, _ops_db() if settings.ops_database_url else None, hooks=TEAM_TASK_HOOKS)


TEAM_TASK_HOOKS = None  # tests inject fakes for promote / MediaConvert / render


def _ops_db() -> DB:
    if not settings.ops_database_url:
        raise HTTPException(400, "ops portal database is not configured (PLN_OPS_DATABASE_URL)")
    return DB(settings.ops_database_url, init=False)
