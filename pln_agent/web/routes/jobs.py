"""/jobs: the worker's scheduled jobs (pln_agent/jobs.py) — schedule, last run, failures, history, and "Run now"."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

router = APIRouter()


def _web():
    from . import app as web  # app.py includes this router, so import it lazily
    return web


def _bg(web, request: Request, name: str):
    q = request.query_params
    return None if (q.get("msg") or q.get("err")) else web.bg_status(f"job-{name}")


@router.get("/jobs", response_class=HTMLResponse)
def jobs_page(request: Request):
    from .. import jobs
    web = _web()
    d = web.db()
    return web.page(request, "jobs.html", rows=jobs.overview(d), problems=jobs.problems(d),
                    retention=jobs.RETENTION_DAYS, streak=jobs.FAIL_STREAK, stale=jobs.STALE_FACTOR)


@router.get("/jobs/{name}", response_class=HTMLResponse)
def job_page(request: Request, name: str):
    from .. import jobs
    web = _web()
    if not jobs.get(name):
        raise HTTPException(404, "no such job")
    d = web.db()
    row = next(r for r in jobs.overview(d) if r["name"] == name)
    return web.page(request, "job.html", j=row, runs=jobs.history(d, name, 50), bg=_bg(web, request, name))


@router.post("/jobs/{name}/run")
def job_run_now(request: Request, name: str):
    from .. import jobs
    web = _web()
    web._admin(request)
    if not jobs.get(name):
        raise HTTPException(404, "no such job")
    actor = request.state.user or "dashboard"

    def work(d):
        r = jobs.run_now(d, web.settings, name, actor)
        if r["status"] == "failed":
            raise RuntimeError(r["error"])
        if r["status"] == "locked":
            return f"{name} is already running elsewhere; try again when it finishes"
        return f"{name}: {r['status']} in {r['duration_ms'] / 1000:.1f} s"

    web.run_later(f"job-{name}", work, actor)  # runs after the response: some jobs take minutes
    return web.back(request, f"/jobs/{name}")  # the page shows "Working", then the outcome
