"""Human approval dashboard (FastAPI + server-rendered Jinja): the entry point, `pln_agent.web.app:app`.

The app object, its auth/cache middleware and the shared page helpers live in pln_agent/web/core.py; the routes live
in pln_agent/web/routes/, one module per area. Importing this module includes every router and then makes
`pln_agent.web.app` the very same module object as `pln_agent.web.core`, so `from pln_agent.web import app as web`
keeps working everywhere: `web.app`, `web.db()`, `web.page`, and tests swapping `web._db`, `web.settings`,
`web.BACKGROUND` or `web.TEAM_TASK_HOOKS` change what every route sees (routes read those through `core.` at call time).
"""
from __future__ import annotations

import sys

from . import core
from .routes import ROUTERS

if not getattr(core, "_routes_included", False):
    for _r in ROUTERS:
        core.app.include_router(_r)
    core._routes_included = True

app = core.app
sys.modules[__name__] = core
