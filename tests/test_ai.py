import json, unittest
from unittest import mock
from helpers import Harness, Resp, rss
import ai


def gemini_reply(obj, sources=("olx.pl", "ceneo.pl")):
    return Resp({"candidates": [{"content": {"parts": [{"text": "```json\n" + json.dumps(obj) + "\n```"}]},
                                 "groundingMetadata": {"groundingChunks": [{"web": {"title": s}} for s in sources]}}]})


class TestParsing(unittest.TestCase):
    def test_extract_json(self):
        self.assertEqual(ai.extract_json('Oto wynik: {"a": {"b": 1}} koniec'), {"a": {"b": 1}})
        self.assertEqual(ai.extract_json("```json\n{\"x\": 2}\n```"), {"x": 2})
        self.assertIsNone(ai.extract_json("brak"))

    def g(self):
        return ai.Gemini({"ai": {"min_confidence": 0.5}}, {})

    def test_estimate_conservative(self):
        e = self.g().estimate({"private_new_prices_pln": [139, 145, 150, 160, 170], "shop_min_pln": 155,
                               "quick_sale_pln": 140, "confidence": 0.8}, [], 129)
        self.assertAlmostEqual(e["sale"], min(150 * 0.92, 140, 155 * 0.95))
        self.assertTrue(e["new"])

    def test_estimate_rejects_uncertain_and_garbage(self):
        self.assertIsNone(self.g().estimate({"quick_sale_pln": 300, "confidence": 0.2}, [], 100)["sale"])
        e = self.g().estimate({"private_new_prices_pln": [1, 2, 99999], "quick_sale_pln": 250, "confidence": 0.9}, [], 100)
        self.assertIsNone(e["sale"])                     # same bzdurne ceny i brak sklepu → brak wyceny

    def test_estimate_used_when_few_new(self):
        e = self.g().estimate({"private_new_prices_pln": [200], "private_used_prices_pln": [150, 160, 170, 180],
                               "shop_min_pln": 250, "confidence": 0.7}, [], 100)
        self.assertFalse(e["new"])
        self.assertAlmostEqual(e["sale"], 160 * 0.92 * 0.85)


class TestGeminiCalls(unittest.TestCase):
    def test_model_fallback_and_budget(self):
        calls = []
        def post(url, **kw):
            calls.append(url)
            if "gemini-flash-latest" in url:
                return Resp({"error": {"message": "quota"}}, 429)
            return gemini_reply({"ok": 1})
        st = {}
        g = ai.Gemini({"ai": {"per_run": 1, "min_gap_s": 0}}, st)
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "k"}), mock.patch.object(ai.requests, "post", post):
            g.key = "k"
            self.assertEqual(g.ask("s", "p")[0], {"ok": 1})
            self.assertEqual(g.ask("s", "p"), (None, []))      # limit na skan
        self.assertEqual(len(calls), 2)
        self.assertEqual(st["ai"]["calls"], 1)

    def test_discovers_models_when_names_changed(self):
        calls = []
        def post(url, **kw):
            calls.append(url)
            return gemini_reply({"ok": 2}) if "gemini-9-flash:" in url else Resp({"error": {}}, 404)
        listing = Resp({"models": [
            {"name": "models/gemini-9-flash-lite", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-9-flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-9-flash-image", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/text-embedding-9", "supportedGenerationMethods": ["embedContent"]}]})
        st = {}
        g = ai.Gemini({"ai": {"min_gap_s": 0, "models": ["old-model"]}}, st)
        g.key = "k"
        with mock.patch.object(ai.requests, "post", post), mock.patch.object(ai.requests, "get", lambda *a, **k: listing):
            self.assertEqual(g.ask("s", "p")[0], {"ok": 2})
        self.assertEqual(st["ai_models"]["m"], ["gemini-9-flash", "gemini-9-flash-lite"])
        self.assertEqual(st["ai"]["calls"], 1)
        self.assertEqual(st["ai"]["model"], "gemini-9-flash")

    def test_bad_key_stops(self):
        g = ai.Gemini({"ai": {"min_gap_s": 0}}, {})
        g.key = "k"
        with mock.patch.object(ai.requests, "post", lambda url, **kw: Resp({"error": {"message": "API key not valid"}}, 400)):
            self.assertEqual(g.ask("s", "p"), (None, []))
        self.assertTrue(g.dead)
        self.assertIn("API key", g.status_text())


class TestLegoWithAi(unittest.TestCase):
    """OLX/Vinted zablokowane (jak na serwerach GitHuba) → wycena przez AI."""

    def run_case(self, title, reply):
        h = Harness("config.json", [
            ("pepper.pl/rss/nowe", lambda p: Resp(None, 200, rss([(title, "https://p/" + title[:10], None, "")]))),
            ("olx.pl/api", lambda p: Resp(None, 403, "blocked")),
            ("vinted.pl", lambda p: Resp(None, 404, "nope")),
        ])
        if "lego" not in h.cfg["category"]:
            self.skipTest("tylko repo LEGO")
        with mock.patch.object(ai.requests, "post", lambda url, **kw: gemini_reply(reply)), \
             mock.patch.object(ai.time, "sleep", lambda s: None):
            return h, h.run(env={"GEMINI_API_KEY": "k"})

    def test_stitch_loss_is_not_alerted(self):
        h, res = self.run_case("LEGO 43249 Stitch za 129 zł", {"private_new_prices_pln": [139, 145, 150, 155, 160],
                                                               "shop_min_pln": 149, "quick_sale_pln": 135, "confidence": 0.8})
        self.assertEqual(h.sent, [])
        self.assertEqual(res["funnel"].get("zysk_za_maly"), 1)

    def test_good_deal_alerted_with_ai_sources(self):
        h, res = self.run_case("LEGO 42151 Bugatti za 99 zł", {"private_new_prices_pln": [170, 180, 185, 190, 200],
                                                               "shop_min_pln": 189, "quick_sale_pln": 175,
                                                               "demand": "wysoki", "confidence": 0.8, "notes": "Wycofany"})
        self.assertEqual(len(h.sent), 1)
        t = h.sent[0]["text"]
        self.assertIn("AI+Google", t)
        self.assertIn("sklep od 189 zł", t)
        self.assertIn("📚", t)
        self.assertAlmostEqual(res["alerts"][0]["sale"], 185 * 0.92)   # 40. percentyl ofert × 0,92 < szybka sprzedaż 175


if __name__ == "__main__":
    unittest.main()
