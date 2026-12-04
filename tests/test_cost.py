"""Cost per post: model tokens and render seconds are recorded, priced from config/costs.json, and shown on the gauge."""
import io
import json
import shutil
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from pln_agent import cost, gauge, team
from pln_agent.db import now_iso
from tests.helpers import CJ, make


def _bedrock(usage=None, stop="end_turn", sent=None):
    class Client:
        def invoke_model(self, **kw):
            if sent is not None:
                sent.append(kw)
            body = {"content": [{"type": "text", "text": "ok"}], "stop_reason": stop}
            if usage is not None:
                body["usage"] = usage
            return {"body": io.BytesIO(json.dumps(body).encode())}
    return mock.patch("boto3.client", lambda *a, **k: Client())


class RecordTests(unittest.TestCase):
    def setUp(self):
        self.db, self.s = make(packs=False)

    def test_bedrock_call_records_tokens_with_context(self):
        with _bedrock({"input_tokens": 1200, "output_tokens": 300}):
            with cost.context(self.db, "editor", "a:b", "a"):
                self.assertEqual(team.bedrock_call("sys", [{"role": "user", "content": "hi"}], 100, model="us.anthropic.claude-opus-4-6-v1"), "ok")
            call = cost.tagged(team.bedrock_call, self.db, "writers_room", "x:y")
            call("sys", [{"role": "user", "content": "hi"}], 100)
        rows = self.db.all("llm_usage", order="id")
        self.assertEqual([(r["model"], r["input_tokens"], r["output_tokens"], r["purpose"], r["variant_id"], r["asset_id"]) for r in rows],
                         [("us.anthropic.claude-opus-4-6-v1", 1200, 300, "editor", "a:b", "a"),
                          (team.MODEL, 1200, 300, "writers_room", "x:y", None)])

    def test_recording_never_breaks_the_call(self):
        with _bedrock(None), cost.context(self.db, "critic"):  # no usage in the answer
            self.assertEqual(team.bedrock_call("s", [], 10), "ok")
        with _bedrock({"input_tokens": 5, "output_tokens": 5}), mock.patch.object(self.db, "insert", side_effect=RuntimeError("db down")), \
                cost.context(self.db, "critic"):
            self.assertEqual(team.bedrock_call("s", [], 10), "ok")
        with _bedrock({"input_tokens": 5, "output_tokens": 5}, stop="refusal"), cost.context(self.db, "critic"):
            with self.assertRaises(team.TeamLLMError):
                team.bedrock_call("s", [], 10)
        self.assertEqual(self.db.one("SELECT SUM(input_tokens) AS n FROM llm_usage")["n"], 5)  # refused calls still cost

    def test_anthropic_provider_records_usage(self):
        from pln_agent.llm import AnthropicProvider
        p = AnthropicProvider.__new__(AnthropicProvider)
        resp = SimpleNamespace(stop_reason="refusal", content=[], model="claude-opus-5-5",
                               usage=SimpleNamespace(input_tokens=900, output_tokens=100))
        p.client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=lambda **k: resp)))
        ctx = SimpleNamespace(platform="x", display_brand="CJ", route_role="canonical", asset={"asset_id": "A1"},
                              account={"account_id": "acc"}, verified_facts=[], verified_people=[], moments=[])
        v = {"hook": "h", "caption": "c", "cta": ""}
        with cost.context(self.db):
            self.assertIs(p.refine(v, ctx, SimpleNamespace(spec={})), v)
        r = self.db.all("llm_usage")[0]
        self.assertEqual((r["model"], r["purpose"], r["variant_id"], r["asset_id"], r["input_tokens"]),
                         ("claude-opus-5-5", "copy_refine", "A1:acc", "A1", 900))

    def test_writers_room_tags_its_calls(self):
        from pln_agent import writers_room
        db, _ = make(packs=True)
        vid = db.all("variants", "platform='instagram'", limit=1)[0]["variant_id"]
        seen = []

        def fake(system, messages, max_tokens=2500):
            seen.append(dict(cost._CTX.get()))
            raise team.TeamLLMError("offline")
        try:
            writers_room.write(db, vid, llm=fake)
        except Exception:  # noqa: BLE001 — only the tag matters here
            pass
        self.assertTrue(seen)
        self.assertEqual((seen[0]["purpose"], seen[0]["variant_id"], seen[0]["db"]), ("writers_room", vid, db))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_render_seconds_recorded(self):
        from pln_agent.media import render_variant
        db, s = make()
        vid = f"{CJ}:carjitsu.tiktok.carjitsuchampionship"
        self.assertEqual(render_variant(db, vid, s)["status"], "rendered")
        r = db.all("render_usage")
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]["variant_id"], r[0]["asset_id"], r[0]["status"]), (vid, CJ, "rendered"))
        self.assertGreater(r[0]["seconds"], 0)


class PriceTests(unittest.TestCase):
    def test_prices_match_models_in_code(self):
        from pln_agent.editor import EDITOR_MODEL
        from pln_agent.llm import AnthropicProvider
        t = cost.prices()
        self.assertTrue(t["estimated"])
        for m in (team.MODEL, EDITOR_MODEL, EDITOR_MODEL.replace("us.", "global.", 1), AnthropicProvider.model):
            self.assertIsNot(cost.price_for(m), t["llm_per_1m_tokens"]["default"], m)
        self.assertEqual(cost.price_for("us.anthropic.claude-sonnet-4-6"), {"input": 3.0, "output": 15.0})
        self.assertAlmostEqual(cost.llm_cost("claude-opus-5-5", 1_000_000, 100_000), 4.0 + 2.0)
        self.assertEqual(cost.price_for("mystery-model"), t["llm_per_1m_tokens"]["default"])


class GaugeCostTests(unittest.TestCase):
    def test_cost_per_post_on_gauge(self):
        db, _ = make()
        vs = db.all("variants", limit=2)
        for i, v in enumerate(vs):
            db.insert("publish_jobs", {"job_id": f"j{i}", "variant_id": v["variant_id"], "account_id": v["account_id"], "state": "published",
                                       "mode": "live", "platform_post_id": f"p{i}", "idempotency_key": f"k{i}", "created_at": now_iso(),
                                       "updated_at": now_iso()})
        cost.record_llm("us.anthropic.claude-sonnet-4-6", 1_000_000, 100_000, purpose="writers_room", db=db)  # $3 + $1.5
        cost.record_llm("claude-opus-5-5", 0, 50_000, purpose="copy_refine", db=db)  # $1
        cost.record_render(db, vs[0]["variant_id"], vs[0]["asset_id"], None, "rendered", 300)  # 5 min
        db.insert("llm_usage", {"at": "2020-01-01T00:00:00+00:00", "model": "claude-opus-5-5", "input_tokens": 10**9,
                                "output_tokens": 0, "purpose": "old"})  # outside the window
        g = gauge.build(db, 14)
        render = 5 * cost.prices()["render_per_minute"]
        self.assertAlmostEqual(g["cost"]["llm_usd"], 5.5)
        self.assertAlmostEqual(g["cost"]["render_usd"], render)
        self.assertAlmostEqual(g["cost_per_post"], round((5.5 + render) / 2, 3))
        self.assertEqual(g["cost"]["by_purpose"][0]["purpose"], "writers_room")
        self.assertEqual(len(g["cost"]["by_model"]), 2)
        from pln_agent.web import app as web
        web._db = db
        r = TestClient(web.app).get("/gauge")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Cost per post", r.text)
        self.assertNotIn("isn't recorded yet", r.text)
        self.assertIn("writers room", r.text)

    def test_no_posts_no_cost_per_post(self):
        db, _ = make(packs=False)
        g = gauge.build(db, 7)
        self.assertIsNone(g["cost_per_post"])
        self.assertEqual(g["cost"]["total_usd"], 0)


if __name__ == "__main__":
    unittest.main()
