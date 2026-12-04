"""The AI team: agents, chat, params, directives, challenges, task runner."""
from __future__ import annotations

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from ...db import DB
from ...workflow import WorkflowError
from .. import core
from ..core import _admin, _kick_team_tasks, back, bg_status, db, page, run_later, who

router = APIRouter()


@router.get("/team", response_class=HTMLResponse)
def team_page(request: Request):
    from ... import team
    d = db()
    r = team.roster(d)
    for a in r:
        a["status"] = team.status_line(d, a["key"])
    from ... import team_tasks
    all_tasks = team_tasks.tasks(d)
    return page(request, "team.html", agents=r, challenges=team.threads(d, "team", 10), llm=team.llm_status(),
                team_directives=d.all("agent_directives", "status='active' AND agent_key='team'", order="created_at"),
                open_tasks=[t for t in all_tasks if t["status"] in team_tasks.OPEN or t["status"] == "failed"],
                done_tasks=[t for t in all_tasks if t["status"] == "done"][-20:], names={a["key"]: a["name"] for a in team.AGENTS})


@router.get("/team/agent/{key}", response_class=HTMLResponse)
def team_agent(request: Request, key: str, thread: str = ""):
    from ... import team
    d = db()
    if key not in team.BY_KEY:
        raise HTTPException(404, "unknown agent")
    a = next(x for x in team.roster(d) if x["key"] == key)
    a["status"] = team.status_line(d, key)
    chats = team.threads(d, key)
    cur = thread or (chats[0]["thread_id"] if chats else "")
    th = d.get("team_threads", "thread_id", cur) if cur and cur != "new" else None
    from ... import team_tasks
    return page(request, "team_agent.html", a=a, chats=chats, thread=cur, msgs=team.messages(d, cur) if th else [], llm=team.llm_status(),
                tasks=[t for t in team_tasks.tasks(d, owner=key) if t["status"] != "done"][-8:], names={x["key"]: x["name"] for x in team.AGENTS},
                bg={"state": "running", "label": f"{a['name']} is thinking"} if th and th["status"] == "thinking" else bg_status(f"chat-{cur}"))


@router.post("/team/agent/{key}/chat")
def team_chat(request: Request, key: str, text: str = Form(...), thread: str = Form(""), actor: str = Form("")):
    from ... import team
    try:
        name = who(request, actor)
        t = team.ask(db(), key, text, name, thread)
    except (KeyError, WorkflowError) as e:
        return back(request, f"/team/agent/{key}", err=str(e))
    run_later(f"chat-{t['thread_id']}", lambda d: team.answer(d, key, t["thread_id"], name), name)
    return back(request, f"/team/agent/{key}?thread={t['thread_id']}")


@router.post("/team/agent/{key}/param")
def team_param(request: Request, key: str, name: str = Form(...), value: str = Form(""), reset: str = Form(""),
               actor: str = Form("")):
    from ... import controls, team
    _admin(request)
    try:
        if key not in team.BY_KEY or name not in team.BY_KEY[key]["params"]:
            raise ValueError(f"{key} has no parameter {name}")
        ck = f"team:param:{key}:{name}"
        if reset:
            controls.reset(db(), ck, who(request, actor), settings=core.settings)
            return back(request, f"/team/agent/{key}", f"{name} reset to default")
        v = controls.set(db(), ck, value, who(request, actor), settings=core.settings)
    except (KeyError, ValueError, WorkflowError) as e:
        return back(request, f"/team/agent/{key}", err=str(e))
    return back(request, f"/team/agent/{key}", f"{name} = {v} — used from the agent's next run")


@router.post("/team/directive")
def team_directive(request: Request, agent: str = Form(...), text: str = Form(...), actor: str = Form(""),
                   back_to: str = Form("/team")):
    from ... import team
    try:
        team.add_directive(db(), agent, text, who(request, actor))
    except (ValueError, WorkflowError) as e:
        return back(request, back_to, err=str(e))
    return back(request, back_to, "Directive added")


@router.post("/team/directive/{did}/retire")
def team_directive_retire(request: Request, did: str, actor: str = Form(""), back_to: str = Form("/team")):
    from ... import team
    try:
        team.retire_directive(db(), did, who(request, actor))
    except WorkflowError as e:
        return back(request, back_to, err=str(e))
    return back(request, back_to, "Directive retired")


@router.post("/team/challenge")
def team_challenge(request: Request, text: str = Form(...), agents: list[str] = Form([]), actor: str = Form("")):
    from ... import team
    try:
        t = team.start_challenge(db(), text, who(request, actor), agents or None,
                                 db_factory=lambda: DB(core.settings.database_url, init=False))
    except WorkflowError as e:
        return back(request, "/team", err=str(e))
    return back(request, f"/team/challenge/{t['thread_id']}", "Challenge sent — the team is working on it")


@router.get("/team/challenge/{tid}", response_class=HTMLResponse)
def team_challenge_view(request: Request, tid: str):
    from ... import team
    d = db()
    t = d.get("team_threads", "thread_id", tid)
    if not t:
        raise HTTPException(404, "no such challenge")
    from ... import team_tasks
    names = {a["key"]: a["name"] for a in team.AGENTS}
    tk = team_tasks.tasks(d, tid)
    return page(request, "team_challenge.html", t=t, msgs=team.messages(d, tid), names=names, tasks=tk,
                tasks_by_index={x["action_index"]: x for x in tk}, has_open=any(x["status"] in team_tasks.OPEN for x in tk))


@router.post("/team/challenge/{tid}/adopt")
def team_adopt(request: Request, tid: str, index: int = Form(...), apply_param: str = Form(""), actor: str = Form("")):
    from ... import team
    try:
        if apply_param:
            _admin(request)
        r = team.adopt(db(), tid, index, who(request, actor), bool(apply_param))
    except (ValueError, KeyError, WorkflowError) as e:
        return back(request, f"/team/challenge/{tid}", err=str(e))
    _kick_team_tasks()
    return back(request, f"/team/challenge/{tid}", f"Adopted: a directive for {r['directive']['agent_key']} and a tracked task "
                f"({r['task']['kind']}) — progress shows below" + (f"; parameter set to {r['param']}" if "param" in r else ""))


@router.post("/team/tasks/run")
def team_tasks_run(request: Request, back_to: str = Form("/team")):
    _kick_team_tasks()
    return back(request, (back_to if back_to.startswith("/team") else "/team") + "#tasks",
                "Checking every open task now — refresh in a minute for renders.")


@router.post("/team/task/{task_id}/mark")
def team_task_mark(request: Request, task_id: str, status: str = Form(...), note: str = Form(""), actor: str = Form("")):
    from ... import team_tasks
    t = db().get("team_tasks", "task_id", task_id)
    if not t:
        raise HTTPException(404, "no such task")
    try:
        team_tasks.mark(db(), task_id, status, who(request, actor), note)
    except (ValueError, WorkflowError) as e:
        return back(request, f"/team/challenge/{t['thread_id']}#tasks", err=str(e))
    if status == "todo":
        _kick_team_tasks()
    return back(request, f"/team/challenge/{t['thread_id']}#{task_id}", {"done": "Marked done", "todo": "Retrying", "blocked": "Marked blocked"}[status])
