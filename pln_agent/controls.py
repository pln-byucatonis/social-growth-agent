"""Controls: one registry of every switch the desk runs on.

Switches used to live only on their feature pages (Autopilot, Platforms, Experiments, the emergency stop, the
Agent Team parameters). Each one is still stored where its feature reads it (settings_kv through the feature's
own accessor), so feature code is unchanged; this module adds:

* a description of every switch: key, label, group, type, default, what it does, how dangerous it is, and the
  feature page with the details;
* `get` / `set` that go through the feature's accessors, and `set` writes one `control_changed` audit row with
  who, the key, the old value and the new value (the audit row's `at` is when);
* dynamic entries for per-lane autopilot switches and per-platform readiness, and every Agent Team parameter;
* env-only flags (dry run, publishing enabled, ...) listed read-only with their current value.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable

from .db import DB

GROUPS = ["Safety", "Publishing", "Autopilot", "Platforms", "Content", "Community", "Experiments"]
AUDIT_ACTION = "control_changed"
# Agent Team parameters: which Controls group each agent's numbers belong in
TEAM_GROUP = {"publishing": "Publishing", "cgo": "Publishing", "community": "Community", "growth_lab": "Experiments"}


class ControlError(ValueError):
    pass


@dataclass
class Control:
    key: str
    label: str
    group: str
    type: str                     # bool | int | float | text
    default: Any
    description: str
    danger: str = "low"           # low | medium | high (high needs a confirm tick on the Controls page)
    page: str = ""                # feature page with the details
    read: Callable[[DB], Any] | None = None
    write: Callable[..., None] | None = None   # write(db, value, actor, reason)
    env: str = ""                 # env-only: the variable name; read-only here
    extra: dict = field(default_factory=dict)

    @property
    def editable(self) -> bool:
        return self.write is not None and not self.env


def _truthy(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "on", "yes")


def _coerce(c: Control, raw):
    if c.type == "bool":
        return _truthy(raw)
    if c.type == "int":
        try:
            return int(round(float(raw)))
        except (TypeError, ValueError):
            raise ControlError(f"{c.label} must be a whole number") from None
    if c.type == "float":
        try:
            return float(raw)
        except (TypeError, ValueError):
            raise ControlError(f"{c.label} must be a number") from None
    return "" if raw is None else str(raw).strip()


# ---- static switches ------------------------------------------------------------------------------

def _kill_read(db):
    from .workflow import kill_switch_on
    return kill_switch_on(db)


def _kill_write(db, v, actor, reason=""):
    from .workflow import set_kill_switch
    set_kill_switch(db, bool(v), actor, reason)


def _ap_read(db):
    from . import autopilot
    return autopilot.is_on(db)


def _ap_write(db, v, actor, reason=""):
    from . import autopilot
    autopilot.set_switch(db, bool(v), actor)


def _endcards_read(db):
    from . import endcards
    try:
        return (db.kv_get(endcards.SWITCH, "1") or "1").strip().lower() not in ("0", "off", "false", "no")
    except Exception:  # noqa: BLE001
        return True


def _endcards_write(db, v, actor, reason=""):
    from . import endcards
    db.kv_set(endcards.SWITCH, "1" if v else "0", actor)


def _lab_read(db):
    from . import growth_lab
    return growth_lab.auto_on(db)


def _lab_write(db, v, actor, reason=""):
    from . import growth_lab
    growth_lab.set_auto(db, bool(v), actor)


def _kv_text(key):
    def read(db):
        return db.kv_get(key, "") or ""

    def write(db, v, actor, reason=""):
        db.kv_set(key, str(v or ""), actor)
    return read, write


def _static() -> list[Control]:
    from .community import FREQUENT_KEY
    from .recut import PAUSE_KEY as RECUT_PAUSE
    out = [
        Control("kill_switch", "Emergency stop", "Safety", "bool", False,
                "Stops all publishing at once: queued and in-flight publish jobs are halted, nothing goes out until it is "
                "switched off again.", "high", "/", _kill_read, _kill_write),
        Control("autopilot:on", "Autopilot (global)", "Autopilot", "bool", False,
                "Master switch for autopilot. When on, lanes that a person switched on and that have a clean approval "
                "streak post without a person.", "high", "/autopilot", _ap_read, _ap_write),
        Control("endcards:on", "End cards", "Content", "bool", True,
                "Adds the brand end card to rendered videos. Off renders without it.", "low", "/clipper",
                _endcards_read, _endcards_write),
        Control("experiments:auto", "Experiments auto-run", "Experiments", "bool", True,
                "Each week, accounts with enough posts and no running test start their top suggested experiment.",
                "medium", "/experiments", _lab_read, _lab_write),
    ]
    r, w = _kv_text(FREQUENT_KEY)
    out.append(Control(FREQUENT_KEY, "Community: last quick pass", "Community", "text", "",
                       "When the frequent comment pass last ran (UTC ISO time). Clear it to make the next worker tick read "
                       "new comments straight away.", "low", "/community", r, w))
    r, w = _kv_text(RECUT_PAUSE)
    out.append(Control(RECUT_PAUSE, "Re-cut paused until", "Content", "text", "",
                       "The editor backs off until this UTC time after a failure. Clear it to resume re-cuts now.",
                       "low", "/health", r, w))
    return out


def _platforms() -> list[Control]:
    from . import platforms
    out = []
    for p, info in platforms.GATED.items():
        def read(db, p=p):
            return platforms.is_ready(db, p)

        def write(db, v, actor, reason="", p=p):
            platforms.set_ready(db, p, bool(v), actor)
        env = info.get("audit_env") or ""
        out.append(Control(platforms.key(p), f"{info['label']} ready", "Platforms", "bool", False,
                           f"Off: {info['label']} posts are held as rehearsals (nothing sent). On: they go out for real once "
                           f"the account is authorized. Waiting on: {info['waiting_on']}.", "high", f"/platforms#{p}",
                           read, write, extra={"env_override": env if env and os.environ.get(env, "false").lower() == "true" else ""}))
    return out


def _lane(lane: str) -> Control:
    from . import autopilot

    def read(db):
        return autopilot.lane_on(db, lane)

    def write(db, v, actor, reason=""):
        autopilot.set_lane(db, lane, bool(v), actor)
    acct, _, fmt = lane.partition("|")
    return Control(autopilot.LANE + lane, f"Lane: {acct} · {fmt}", "Autopilot", "bool", False,
                   "This account × format may post on its own while autopilot is on and its approval streak holds.",
                   "medium", "/autopilot", read, write, extra={"lane": lane})


def _team() -> list[Control]:
    from . import team, team_params
    out = []
    for a in team.AGENTS:
        for name, spec in a["params"].items():
            t = "bool" if spec["type"] == "bool" else ("int" if isinstance(spec["default"], int) else "float")

            def read(db, agent=a["key"], name=name, spec=spec):
                return team_params.get(db, agent, name, spec["default"])

            def write(db, v, actor, reason="", agent=a["key"], name=name):
                team.set_param(db, agent, name, "1" if v is True else "0" if v is False else str(v), actor)
            rng = f" Range {spec['min']:g}–{spec['max']:g}." if spec["type"] != "bool" else ""
            out.append(Control(f"team:param:{a['key']}:{name}", spec["label"], TEAM_GROUP.get(a["key"], "Content"), t,
                               spec["default"], f"{a['name']} parameter, read on the agent's next run.{rng}", "low",
                               f"/team/agent/{a['key']}", read, write,
                               extra={"agent": a["key"], "param": name, "min": spec.get("min"), "max": spec.get("max")}))
    return out


ENV_FLAGS = [
    ("PLN_DRY_RUN", "Dry run", "Publishing", "bool", True, "dry_run",
     "On: every publish is simulated. Live posting needs this off (server setting).", "high"),
    ("PLN_PUBLISHING_ENABLED", "Publishing enabled", "Publishing", "bool", False, "publishing_enabled",
     "Off: nothing is sent to live accounts even when dry run is off (server setting).", "high"),
    ("PLN_REQUIRE_APPROVAL", "Require approval", "Safety", "bool", True, "require_approval",
     "Posts need a person's (or autopilot's) approval before they are booked (server setting).", "high"),
    ("PLN_WORKER", "Background worker", "Safety", "bool", False, "",
     "Runs the planner/publisher loop inside the web process (server setting).", "low"),
    ("TIKTOK_CLIENT_AUDITED", "TikTok audited (env override)", "Platforms", "bool", False, "",
     "When true, TikTok counts as ready whatever the Platforms switch says.", "high"),
    ("YOUTUBE_API_AUDITED", "YouTube audited (env override)", "Platforms", "bool", False, "",
     "When true, YouTube counts as ready whatever the Platforms switch says.", "high"),
    ("PLN_ENDCARDS_DISABLED", "End cards disabled (env)", "Content", "bool", False, "",
     "When 1, renders skip end cards whatever the End cards switch says.", "low"),
    ("PLN_TREND_BRIEF_DISABLED", "Trend brief disabled (env)", "Content", "bool", False, "",
     "When 1, the worker never fetches trend/market sources.", "low"),
    ("PLN_COMMUNITY_LLM_DISABLED", "Community model disabled (env)", "Community", "bool", False, "",
     "When 1, comment reply drafts use templates instead of the language model.", "low"),
    ("PLN_FOCUS_DISABLED", "Focus accounts disabled (env)", "Content", "bool", False, "",
     "When 1, drafting covers every account, not only the focus (connected) ones.", "low"),
]


def _env_controls(settings=None) -> list[Control]:
    out = []
    for var, label, group, t, default, attr, desc, danger in ENV_FLAGS:
        def read(db, var=var, attr=attr, default=default):
            if attr and settings is not None and hasattr(settings, attr):
                return bool(getattr(settings, attr))
            raw = os.environ.get(var)
            return default if raw is None else _truthy(raw)
        out.append(Control(var, label, group, t, default, desc, danger, "", read, None, env=var))
    return out


# ---- registry API ---------------------------------------------------------------------------------

def registry(db: DB | None = None, settings=None) -> list[Control]:
    """Every control: static switches, per-platform readiness, Agent Team parameters, per-lane switches the
    database knows about, and the env-only flags."""
    out = _static() + _platforms() + _team()
    if db is not None:
        from . import autopilot
        try:
            lanes = sorted({r["key"][len(autopilot.LANE):] for r in db.kv_prefix(autopilot.LANE)})
        except Exception:  # noqa: BLE001
            lanes = []
        out += [_lane(L) for L in lanes]
    return out + _env_controls(settings)


def find(key: str, db: DB | None = None, settings=None) -> Control:
    from . import autopilot
    for c in registry(None, settings):
        if c.key == key:
            return c
    if key.startswith(autopilot.LANE) and "|" in key[len(autopilot.LANE):]:
        return _lane(key[len(autopilot.LANE):])
    raise ControlError(f"unknown control {key}")


def get(db: DB, key: str, settings=None):
    c = find(key, db, settings)
    return c.read(db) if c.read else None


def _fmt(v) -> Any:
    return v if isinstance(v, (bool, int, float)) or v is None else str(v)


def set(db: DB, key: str, value, actor: str, reason: str = "", settings=None):  # noqa: A001 — controls.set
    """Change one control through its feature's accessor and log who/old/new. Returns the new value."""
    c = find(key, db, settings)
    if not c.editable:
        raise ControlError(f"{c.label} is a server setting ({c.env or 'read-only'}); change it in the deployment")
    if not (actor or "").strip():
        raise ControlError("who is changing it? (recorded in the change log)")
    new = _coerce(c, value)
    old = c.read(db) if c.read else None
    c.write(db, new, actor, reason)
    now = c.read(db) if c.read else new
    if old != now:
        db.audit(actor, AUDIT_ACTION, "controls", key, {"old": _fmt(old), "new": _fmt(now), "label": c.label,
                                                          **({"reason": reason} if reason else {})})
    return now


def reset(db: DB, key: str, actor: str, settings=None):
    """Back to the default. Agent Team parameters drop their override (so a later default change applies)."""
    c = find(key, db, settings)
    if c.key.startswith("team:param:"):
        from . import team_params
        old = c.read(db)
        team_params.clear(db, c.extra["agent"], c.extra["param"], actor)
        now = c.read(db)
        if old != now:
            db.audit(actor, AUDIT_ACTION, "controls", key, {"old": _fmt(old), "new": _fmt(now), "label": c.label, "reset": True})
        return now
    return set(db, key, c.default, actor, "reset to default", settings)


def changes(db: DB, key: str = "", limit: int = 200) -> list[dict]:
    where, params = f"action='{AUDIT_ACTION}'", []
    if key:
        where += " AND entity_id=?"
        params.append(key)
    return db.all("audit_log", where, params, order="id DESC", limit=limit)


def overview(db: DB, settings=None) -> list[dict]:
    """Groups of rows for the Controls page: each control with its value and when/who last changed it."""
    kv = {}
    try:
        kv = {r["key"]: r for r in db.query("SELECT key, updated_at, updated_by FROM settings_kv")}
    except Exception:  # noqa: BLE001
        pass
    last = {}
    for r in db.query(f"SELECT entity_id, actor, at FROM audit_log WHERE action='{AUDIT_ACTION}' ORDER BY id"):
        last[r["entity_id"]] = {"by": r["actor"], "at": r["at"]}
    by_group: dict[str, list] = {g: [] for g in GROUPS}
    for c in registry(db, settings):
        try:
            value = c.read(db) if c.read else None
            err = ""
        except Exception as e:  # noqa: BLE001 — one broken reader must not break the page
            value, err = None, str(e)[:120]
        ch = last.get(c.key) or ({"by": kv[c.key].get("updated_by"), "at": kv[c.key].get("updated_at")} if c.key in kv else None)
        by_group.setdefault(c.group, []).append({"key": c.key, "label": c.label, "type": c.type, "default": c.default,
                                                 "value": value, "error": err, "description": c.description,
                                                 "danger": c.danger, "page": c.page, "editable": c.editable, "env": c.env,
                                                 "is_default": value == c.default, "changed": ch, "extra": c.extra})
    return [{"group": g, "rows": rows} for g, rows in by_group.items() if rows]
