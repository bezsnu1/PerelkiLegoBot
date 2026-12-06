import unittest
from helpers import core, rss, Resp


class TestCore(unittest.TestCase):
    rates = {"PLN": 1, "EUR": 4.0}

    def test_money_parsing(self):
        self.assertEqual(core.money_in("JBL Flip 6 za 349,99 zł", self.rates), (349.99, "PLN"))
        self.assertEqual(core.money_in("LEGO 10316 für 389€", self.rates), (1556.0, "EUR"))
        self.assertEqual(core.money_in("cena 1 299 zł", self.rates)[0], 1299.0)
        self.assertEqual(core.money_in("€ 19,99 Versand", self.rates)[0], 79.96)
        self.assertEqual(core.old_price_in("teraz 99 zł, było 199 zł", self.rates), 199.0)
        self.assertAlmostEqual(core.old_price_in("für 50€ statt 79,99€", self.rates, "EUR"), 319.96)

    def test_rss_deal(self):
        it = core.parse_rss(rss([("Sony WH-CH720N za 249 zł (-40%) darmowa dostawa", "https://p/1", None, "Kod: SONY10")]))[0]
        d = core.rss_deal(it, {"name": "Pepper"}, self.rates, {"error_keywords": ["błąd cenowy"]})
        self.assertEqual(d["price_pln"], 249.0)
        self.assertEqual(d["pct"], 40)
        self.assertTrue(d["free_ship"])
        self.assertEqual(d["code"], "SONY10")
        self.assertFalse(d["is_err"])
        self.assertTrue(d["image"].startswith("https://img/"))
        it = core.parse_rss(rss([("Błąd cenowy? LEGO 42151", "https://p/2", "59,99zł", "")]))[0]
        d = core.rss_deal(it, {"name": "Pepper"}, self.rates, {"error_keywords": ["błąd cenowy"]})
        self.assertTrue(d["is_err"])
        self.assertEqual(d["price_pln"], 59.99)

    def test_word_re_exact(self):
        self.assertTrue(core.word_re(["ładowark"]).search(core.fold("Ładowarka do JBL")))
        self.assertFalse(core.word_re(["pro"], exact=True).search("promocja na band 9"))
        self.assertTrue(core.word_re(["pro"], exact=True).search("band 9 pro"))

    def test_comps_estimate_prefers_new_and_filters(self):
        st = {}
        c = core.Comps({"comps": {"exclude": ["uszkodz", "kupie"], "min_new": 3}}, st)
        listings = ([{"title": "JBL Flip 6 nowy", "price": p, "new": True, "src": "OLX"} for p in (380, 400, 420, 390)] +
                    [{"title": "JBL Flip 6 uszkodzony", "price": 50, "new": False, "src": "OLX"},
                     {"title": "Kupię JBL Flip 6", "price": 300, "new": None, "src": "OLX"},
                     {"title": "JBL Flip 5", "price": 200, "new": True, "src": "OLX"},
                     {"title": "JBL Flip 6", "price": 250, "new": False, "src": "Vinted"}])
        c.listings = lambda q: listings
        est = c.estimate({"query": "jbl flip 6", "must": [["jbl"], ["flip6"]]})
        self.assertTrue(est["new"])
        self.assertEqual(est["n"], 4)
        self.assertAlmostEqual(est["sale"], 390 * 0.92)

    def test_comps_too_few(self):
        c = core.Comps({"comps": {}}, {})
        c.listings = lambda q: [{"title": "JBL Flip 6", "price": 300, "new": False, "src": "OLX"}]
        self.assertIsNone(c.estimate({"query": "x", "must": [["flip6"]]})["sale"])

    def test_comps_sources_fail(self):
        st = {}
        c = core.Comps({"comps": {}}, st)
        with __import__("unittest").mock.patch.object(core, "http_get", lambda *a, **k: None):
            self.assertIsNone(c.estimate({"query": "x", "must": []}))
        self.assertEqual(st["cstats"]["olx"]["err"], 1)

    def test_answer_chat_ids(self):
        calls = []
        def fake(method, payload):
            calls.append((method, payload))
            if method == "getUpdates":
                return Resp({"result": [{"update_id": 7, "message": {"chat": {"id": -100123, "title": "Perełki"}}},
                                        {"update_id": 8, "message": {"chat": {"id": -100123, "title": "Perełki"}}}]})
            return Resp({"ok": True})
        st = {}
        with __import__("unittest").mock.patch.object(core, "tg_call", fake):
            self.assertEqual(core.answer_chat_ids(st), [(-100123, "Perełki")])
        self.assertEqual(st["tg_offset"], 9)
        sends = [p for m, p in calls if m == "sendMessage"]
        self.assertEqual(len(sends), 1)
        self.assertIn("-100123", sends[0]["text"])


if __name__ == "__main__":
    unittest.main()
