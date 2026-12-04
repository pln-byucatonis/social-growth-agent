"""Model choice per step (config/models.json, pln_agent/models.py): the step's purpose picks the model and is what cost
tracking records."""
import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from pln_agent import cost, models, team
from tests.helpers import make
from tests.test_cost import _bedrock

ROOT = Path(__file__).resolve().parent.parent
TEAM_DEFAULT = "us.anthropic.claude-sonnet-4-6"
EDITOR_DEFAULT = "us.anthropic.claude-opus-4-6-v1"


def _clean_env():
    return mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                        if not (k.startswith("PLN_MODEL_") or k in ("PLN_TEAM_MODEL", "PLN_EDITOR_MODEL"))},
                           clear=True)


class ModelForTests(unittest.TestCase):
    def test_defaults_are_what_each_step_used_before(self):
        with _clean_env():
            for p, cfg in models.purposes().items():
                want = {"team": TEAM_DEFAULT, "editor": EDITOR_DEFAULT, "anthropic_api": "claude-opus-5-5"}[cfg["tier"]]
                self.assertEqual(models.model_for(p), want, p)
            self.assertEqual(models.model_for(None), TEAM_DEFAULT)
            self.assertEqual(models.model_for("not-a-step"), TEAM_DEFAULT)

    def test_env_overrides_purpose_then_tier(self):
        with _clean_env():
            with mock.patch.dict(os.environ, {"PLN_EDITOR_MODEL": "e", "PLN_TEAM_MODEL": "t", "PLN_MODEL_CRITIC": "c"}):
                self.assertEqual(models.model_for("critic"), "c")
                self.assertEqual(models.model_for("editor"), "e")
                self.assertEqual(models.model_for("trend_scout"), "t")
                self.assertEqual(models.model_for(None), "t")
                self.assertEqual(models.model_for("copy_refine"), "claude-opus-5-5")  # its own tier: no legacy env

    def test_every_purpose_is_used_in_code_and_priced(self):
        src = "\n".join(p.read_text() for p in (ROOT / "pln_agent").rglob("*.py"))
        used = set(re.findall(r'"([a-z_]+)"', src))
        for p, cfg in models.purposes().items():
            self.assertIn(p, used, f"purpose {p} is configured but no call site names it")
            self.assertIsNot(cost.price_for(cfg["model"]), cost.prices()["llm_per_1m_tokens"]["default"], cfg["model"])


class CallSiteTests(unittest.TestCase):
    def test_bedrock_call_picks_the_model_for_the_purpose_and_records_it(self):
        db, _ = make(packs=False)
        sent = []
        with _clean_env(), mock.patch.dict(os.environ, {"PLN_MODEL_TREND_SCOUT": "us.anthropic.claude-haiku-x"}), \
                _bedrock({"input_tokens": 10, "output_tokens": 2}, sent=sent):
            cost.tagged(team.bedrock_call, db, "trend_scout")("s", [], 10)
            cost.tagged(team.bedrock_call, db, "writers_room")("s", [], 10)
            team.bedrock_call("s", [], 10, model="explicit")
        self.assertEqual([k["modelId"] for k in sent], ["us.anthropic.claude-haiku-x", TEAM_DEFAULT, "explicit"])
        self.assertEqual([(r["model"], r["purpose"]) for r in db.all("llm_usage", order="id")][:2],
                         [("us.anthropic.claude-haiku-x", "trend_scout"), (TEAM_DEFAULT, "writers_room")])

    def test_editor_steps_use_the_editor_tier_with_global_fallback(self):
        from pln_agent import editor
        sent = []

        def bc(system, messages, max_tokens, model=None):
            sent.append(model)
            if len(sent) == 1:
                raise team.TeamLLMError("ThrottlingException: Too many tokens")
            return "ok"
        with _clean_env(), mock.patch.object(team, "bedrock_call", bc), mock.patch.object(team, "_llm", bc), \
                cost.context(purpose="critic"):
            self.assertEqual(editor._llm("s", [], 10), "ok")
        self.assertEqual(sent, [EDITOR_DEFAULT, EDITOR_DEFAULT.replace("us.", "global.", 1)])

    def test_community_draft_and_risk_carry_their_purposes(self):
        from pln_agent.community_llm import Drafter
        seen = []

        def llm(system, messages, max_tokens=300):
            seen.append(models.current_purpose())
            if system.startswith("You check a reply"):
                return json.dumps({"risk": "low", "reasons": []})
            return json.dumps({"reply": "We're on it, the full event drops this week.", "needs_info": ""})
        db, _ = make(packs=False)
        Drafter(db, {}, {}, llm).draft({"brand_id": "pln", "platform": "instagram", "text": "when is the next one?"}, "question")
        self.assertEqual(seen, ["community_draft", "community_risk"])

    def test_team_chat_and_challenge_carry_their_purposes(self):
        seen = []
        team.set_llm(lambda *a: seen.append(models.current_purpose()) or '{"position": "x"}')
        self.addCleanup(team.set_llm, None)
        team._ask("sys", "prompt")
        self.assertEqual(seen, ["team_challenge"])


if __name__ == "__main__":
    unittest.main()
