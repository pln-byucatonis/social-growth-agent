"""Results: gauge, audience intelligence, creative DB, knowledge, insights, growth briefs, experiments, competitors."""
from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from ...db import DB
from ...workflow import WorkflowError
from .. import core
from ..core import _admin, back, bg_status, db, page, run_later, who

router = APIRouter()


@router.get("/gauge", response_class=HTMLResponse)
def gauge_page(request: Request, days: int = 14):
    """Is the factory running: posts a day, autopilot share, footage-to-post time, followers."""
    from ... import gauge, health
    days = max(7, min(days, 60))
    return page(request, "gauge.html", g=gauge.build(db(), days), problems=health.problems(health.latest(db())))


@router.get("/intelligence", response_class=HTMLResponse)
def intelligence(request: Request, days: int = 28):
    from ... import audience
    d = db()
    days = max(7, min(days, 120))
    rows = audience.portfolio(d, days)
    trends = {r["account_id"]: audience.follower_trend(d, r["account_id"])[-60:] for r in rows}
    return page(request, "intelligence.html", rows=rows, labels=audience.KPI_LABELS, days=days, trends=trends,
                by_brand=audience.breakdown(d, "brand_id"), by_type=audience.breakdown(d, "content_type"),
                by_format=audience.breakdown(d, "post_type"), overlap=audience.OVERLAP_QUESTIONS,
                matrix=audience.MEASURABILITY)


@router.get("/creative", response_class=HTMLResponse)
def creative(request: Request, brand: str = "", platform: str = "", outcome: str = "shares_per_1k_views", fmt: str = ""):
    from ...audience import post_outcomes
    from ...creative_db import EVIDENCE_RULE, OUTCOMES, what_works
    d = db()
    res = what_works(d, brand, platform, outcome if outcome in OUTCOMES else "shares_per_1k_views", fmt) \
        if (brand or platform) else None
    accs = [a["account_id"] for a in d.all("accounts") if (not brand or a["brand_id"] == brand)
            and (not platform or a["platform"] == platform)]
    recent = sorted(post_outcomes(d, accs), key=lambda p: str(p["published_at"] or ""), reverse=True)[:60]
    brands = [r["brand_id"] for r in d.query("SELECT DISTINCT brand_id FROM posts ORDER BY brand_id")]
    platforms = [r["platform"] for r in d.query("SELECT DISTINCT platform FROM posts ORDER BY platform")]
    total = d.one("SELECT COUNT(*) AS n FROM posts")["n"]
    return page(request, "creative.html", res=res, recent=recent, brands=brands, platforms=platforms, brand=brand,
                platform=platform, outcome=outcome, fmt=fmt, outcomes=OUTCOMES, rule=EVIDENCE_RULE, total=total)


@router.get("/knowledge", response_class=HTMLResponse)
def knowledge_page(request: Request, level: str = "", platform: str = ""):
    from ... import knowledge as ke
    d = db()
    if not d.one("SELECT entry_id FROM knowledge LIMIT 1"):
        ke.seed(d)
    rows = [e for e in d.all("knowledge", order="level, platform, entry_id")
            if (not level or e["level"] == level) and (not platform or e["platform"] in ("", platform))]
    rows.sort(key=lambda e: (ke.LEVELS.index(e["level"]) if e["level"] in ke.LEVELS else 9, e["status"] != "needs_review"))
    return page(request, "knowledge.html", rows=rows, levels=ke.LEVELS, labels=ke.LEVEL_LABELS, level=level,
                platform=platform, sources=d.all("knowledge_sources", order="last_checked_at DESC"))


@router.post("/knowledge/add")
def knowledge_add(request: Request, level: str = Form(...), statement: str = Form(...), platform: str = Form(""),
                  topic: str = Form(""), source_url: str = Form(""), source_title: str = Form(""),
                  publisher: str = Form(""), source_date: str = Form(""), quote: str = Form(""),
                  applicability: str = Form("")):
    from ... import knowledge as ke
    _admin(request)
    try:
        ke.add_entry(db(), {"level": level, "statement": statement, "platform": platform, "topic": topic,
                            "source_url": source_url.strip(), "source_title": source_title, "publisher": publisher,
                            "source_date": source_date, "quote": quote, "applicability": applicability},
                     request.state.user or "dashboard")
    except ValueError as e:
        return back(request, "/knowledge", err=str(e))
    return back(request, "/knowledge", "Added")


@router.post("/knowledge/{eid}/status")
def knowledge_status(request: Request, eid: str, status: str = Form(...), note: str = Form("")):
    from ... import knowledge as ke
    _admin(request)
    try:
        ke.set_status(db(), eid, status, request.state.user or "dashboard", note)
    except ValueError as e:
        return back(request, "/knowledge", err=str(e))
    return back(request, "/knowledge", f"{eid}: {status}")


@router.post("/knowledge/review")
def knowledge_review(request: Request):
    """Re-check every cited source now (runs in the background; the worker also does this weekly)."""
    import threading

    from ... import knowledge as ke
    _admin(request)
    threading.Thread(target=lambda: ke.review_sources(DB(core.settings.database_url, init=False), force=True),
                     daemon=True).start()
    return back(request, "/knowledge", "Source review started — refresh in a minute.")


@router.post("/insights/collect")
def insights_collect(request: Request):
    """Collect Instagram + YouTube insights for every connected account now (background; also every refresh)."""
    import threading

    from ...insights import collect_instagram, collect_youtube
    _admin(request)
    actor = request.state.user or "dashboard"

    def work():
        own = DB(core.settings.database_url, init=False)
        collect_instagram(own, actor=actor)
        collect_youtube(own, core.settings.timezone, actor=actor)

    threading.Thread(target=work, daemon=True).start()
    return back(request, "/intelligence", "Collecting insights — refresh in a minute.")


@router.get("/growth", response_class=HTMLResponse)
def growth_page(request: Request):
    from ... import growth_officer as cgo
    d = db()
    brief = cgo.latest_brief(d) or cgo.generate_brief(d, request.state.user or "dashboard")
    return page(request, "growth.html", b=brief, shares=cgo.current_shares(d), bg=bg_status("growth_brief"))


@router.get("/experiments", response_class=HTMLResponse)
def experiments_page(request: Request):
    from ... import growth_lab as lab
    d = db()
    exps = [e for e in d.all("experiments", order="week_start DESC") if (e.get("result") or {}).get("mode") or e["variable"] == "frequency"]
    counts = {}
    for r in d.query("SELECT experiment_id, arm, COUNT(*) AS n FROM experiment_arms GROUP BY experiment_id, arm"):
        counts.setdefault(r["experiment_id"], {})[r["arm"]] = r["n"]
    accs = [a for a in d.all("accounts", order="account_id") if not a.get("hard_block_reason")]
    from ... import peer_cadence
    from ...runsheet import focus_accounts
    keep = (focus_accounts(d) or {}).get("connected") or [a["account_id"] for a in accs]
    cadence = []
    if d.one("SELECT 1 AS x FROM competitor_snapshots"):
        for aid in [a for a in keep if ".instagram." in a]:
            try:
                cadence.append(peer_cadence.for_account(d, aid, tz=core.settings.timezone))
            except Exception as e:  # noqa: BLE001 — one account's data must not break the page
                cadence.append({"account_id": aid, "error": str(e)[:160]})
    # legacy experiments.py plan rows (no mode) stay hidden: Growth Lab tests only
    groups = {"running": [e for e in exps if e["status"] in ("running", "planned")],
              "concluded": [e for e in exps if e["status"] == "concluded"],
              "other": [e for e in exps if e["status"] not in ("running", "planned", "concluded")]}
    return page(request, "experiments.html", exps=exps, groups=groups, counts=counts, proposals=lab.propose(d), accs=accs,
                bg=bg_status("experiments"), outcomes=lab.RATE_OUTCOMES, cadence=cadence, auto=lab.auto_on(d),
                auto_last=d.kv_get(lab.AUTO_LAST) or "", caption_styles=lab.CAPTION_STYLES)


@router.post("/experiments/auto")
def experiments_auto(request: Request, on: str = Form(""), actor: str = Form("")):
    from ... import growth_lab as lab
    _admin(request)
    try:
        from ... import controls
        controls.set(db(), lab.AUTO_KEY, on == "1", who(request, actor), settings=core.settings)
    except (WorkflowError, ValueError) as e:
        return back(request, "/experiments", err=str(e))
    return back(request, "/experiments", "Auto-run is on: each week, accounts with no running test start their top suggestion."
                if on == "1" else "Auto-run is off: tests start only when someone starts them.")


@router.post("/experiments/cadence/{account_id}")
def experiments_cadence(request: Request, account_id: str):
    """Timing test against the growing benchmarks' posting window + the three-week frequency test."""
    from ... import peer_cadence
    _admin(request)
    try:
        r = peer_cadence.plan_tests(db(), account_id, request.state.user or "dashboard", tz=core.settings.timezone)
    except (KeyError, ValueError, WorkflowError) as e:
        return back(request, "/experiments", err=str(e))
    bits = ([f"timing test {r['timing']}"] if r["timing"] else []) + ([f"{len(r['frequency'])}-week frequency test"] if r["frequency"] else [])
    return back(request, "/experiments#cadence", ("Started " + " and ".join(bits) + ". " if bits else "") + " ".join(r["notes"]))


@router.post("/experiments/new")
def experiments_new(request: Request, account_id: str = Form(...), variable: str = Form(...), mode: str = Form("assigned"),
                    arm_a: str = Form(...), arm_b: str = Form(...), arm_c: str = Form(""), hypothesis: str = Form(...),
                    outcome: str = Form("engagements_per_1k_views"), actor: str = Form("")):
    from ... import growth_lab as lab
    given = [x.strip() for x in (arm_a, arm_b, arm_c) if x.strip()]
    if variable == "cut":  # arms are the cut labels themselves
        arms = {x.upper(): f"cut {x.upper()}" for x in given}
    else:
        arms = dict(zip("ABC", given))
    try:
        e = lab.create(db(), account_id, variable, arms, hypothesis, who(request, actor), mode=mode, outcome=outcome)
    except (KeyError, ValueError, WorkflowError) as ex:
        return back(request, "/experiments", err=str(ex))
    n = db().one("SELECT COUNT(*) AS n FROM experiment_arms WHERE experiment_id=?", [e["experiment_id"]])["n"]
    return back(request, "/experiments", f"Started {e['experiment_id']}" + (f" — {n} draft(s) assigned to arms" if mode == "assigned" else ""))


@router.post("/experiments/read")
def experiments_read(request: Request):
    from ... import growth_lab as lab
    actor = request.state.user or "dashboard"

    def work(d):
        r = lab.refresh(d, actor=actor)
        return f"Read {r['read']} experiment(s); {r['concluded']} concluded; {r['assigned']} new draft(s) assigned"
    run_later("experiments", work, actor)
    return back(request, "/experiments", "Reading experiments in the background — this page updates when it's done.")


@router.post("/experiments/{eid}/stop")
def experiments_stop(request: Request, eid: str, reason: str = Form(""), actor: str = Form("")):
    from ... import growth_lab as lab
    try:
        lab.stop(db(), eid, who(request, actor), reason or "stopped from dashboard")
    except WorkflowError as ex:
        return back(request, "/experiments", err=str(ex))
    return back(request, "/experiments", f"Stopped {eid}")


@router.get("/competitors", response_class=HTMLResponse)
def competitors_page(request: Request, brand: str = ""):
    from ... import competitive as ci
    d = db()
    hist = {}
    for r in d.all("competitor_snapshots", order="captured_at"):
        hist.setdefault(r["handle"], []).append(r)
    return page(request, "competitors.html", bg=bg_status("competitors"), rows=ci.latest(d), hist=hist, gaps=ci.gaps(d), standouts=ci.standouts(d, brand),
                cfg=ci.config(), brand=brand)


@router.post("/competitors/refresh")
def competitors_refresh(request: Request):
    from ... import competitive as ci
    _admin(request)
    actor = request.state.user or "dashboard"

    def work(d):
        r = ci.snapshot(d, actor=actor)
        errs = "; ".join(f"@{k}: {v}" for k, v in list(r["errors"].items())[:4])
        return f"Captured {len(r['captured'])} benchmark account(s)" + (f". Problems: {errs}" if errs else "")
    run_later("competitors", work, actor)
    return back(request, "/competitors", "Capturing benchmarks in the background — this page updates when it's done.")


@router.post("/growth/generate")
def growth_generate(request: Request):
    from ... import growth_officer as cgo
    _admin(request)
    actor = request.state.user or "dashboard"
    run_later("growth_brief", lambda d: (cgo.generate_brief(d, actor), "Brief regenerated from the latest data")[1], actor)
    return back(request, "/growth", "Regenerating the brief in the background — this page updates when it's done.")


@router.post("/growth/{brief_id}/apply-allocation")
def growth_apply(request: Request, brief_id: str):
    from ... import growth_officer as cgo
    _admin(request)
    try:
        cgo.apply_allocation(db(), brief_id, request.state.user or "dashboard")
    except KeyError:
        return back(request, "/growth", err="That brief no longer exists — regenerate it")
    return back(request, "/growth", "Applied: new drafts are scored with the approved creative-effort split")
