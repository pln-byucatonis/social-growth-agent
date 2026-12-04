"""The dashboard's routes, one APIRouter per area. pln_agent/web/app.py includes them in this order.

Order matters only where two areas' paths could match the same URL (FastAPI takes the first match);
tests/test_route_table.py pins which handler every route's URL reaches.
"""
from . import admin, calendar, clipper, community, controls, internal, jobs, make, results, review, setup, sourcing, team, today

ROUTERS = [m.router for m in (today, review, make, sourcing, clipper, calendar, results, community, setup, team, admin,
                              internal, jobs, controls)]
