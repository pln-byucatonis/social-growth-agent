"""Model choice per LLM step, in one place: config/models.json maps a purpose (the step) to a model id.

Every model call runs inside a cost context naming its purpose (cost.context / cost.tagged); team.bedrock_call and
editor._llm read that purpose to pick the model, and cost.record_llm stores the same purpose in llm_usage.purpose.

Precedence for a purpose: env PLN_MODEL_<PURPOSE> > its tier's env (PLN_TEAM_MODEL / PLN_EDITOR_MODEL, which predate
this file) > config "model" > config "default" (PLN_TEAM_MODEL overrides the default too).
"""
from __future__ import annotations

import json
import os
from functools import lru_cache

from .config import CONFIG_DIR

FALLBACK_DEFAULT = "us.anthropic.claude-sonnet-4-6"
TIER_ENV = {"team": "PLN_TEAM_MODEL", "editor": "PLN_EDITOR_MODEL"}


@lru_cache(maxsize=1)
def config() -> dict:
    try:
        return json.loads((CONFIG_DIR / "models.json").read_text())
    except FileNotFoundError:
        return {"default": FALLBACK_DEFAULT, "purposes": {}}


def purposes() -> dict[str, dict]:
    return config().get("purposes", {})


def default_model() -> str:
    return os.environ.get("PLN_TEAM_MODEL") or config().get("default") or FALLBACK_DEFAULT


def model_for(purpose: str | None) -> str:
    """The model id this step should call (unknown or missing purpose: the default)."""
    if purpose:
        env = os.environ.get("PLN_MODEL_" + purpose.upper().replace("-", "_").replace(".", "_"))
        if env:
            return env
        p = purposes().get(purpose)
        if p:
            tier_env = TIER_ENV.get(p.get("tier", ""))
            return (tier_env and os.environ.get(tier_env)) or p.get("model") or default_model()
    return default_model()


def current_purpose() -> str | None:
    """The purpose of the model call being made now (set by cost.context / cost.tagged)."""
    from .cost import _CTX
    return _CTX.get().get("purpose")
