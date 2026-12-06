import unittest
from helpers import Harness, rss, olx, vinted, Resp
import lego


def deal(title, desc="", kind="rss", price=100.0):
    return {"title": title, "desc": desc, "kind": kind, "is_err": False, "temp": None, "pct": None, "price_pln": price}


class TestSetNumbers(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(lego.set_numbers("LEGO Star Wars 75367 Venator za 1299 zł"), ["75367"])
        self.assertEqual(lego.set_numbers("LEGO Technic 42151 Bugatti Bolide (905 el.) 2023"), ["42151"])
        self.assertEqual(lego.set_numbers("LEGO 10316 Rivendell, 6167 elementów, 18+"), ["10316"])
        self.assertEqual(lego.set_numbers("LEGO City 60337-1 pociąg"), ["60337"])
        self.assertEqual(lego.set_numbers("LEGO Icons 10311 i 10313 taniej"), ["10311", "10313"])
        self.assertEqual(lego.set_numbers("LEGO Creator za 2499 zł"), [])

    def test_match(self):
        cfg = Harness("config.json", []).cfg
        p = lego.match(deal("LEGO Technic 42151 Bugatti Bolide za 99 zł"), cfg)
        self.assertEqual(p["key"], "lego:42151")
        self.assertEqual(p["query"], "lego 42151")
        self.assertIsNone(lego.match(deal("Klocki kompatybilne z LEGO 42151"), cfg))
        self.assertIsNone(lego.match(deal("Oświetlenie LED do LEGO 10316"), cfg))
        self.assertIsNone(lego.match(deal("LEGO -30% na zestawy 10311, 10313"), cfg))
        self.assertIsNone(lego.match(deal("Cobi 2045 czołg"), cfg))


OLX_OK = olx([("LEGO 42151 Bugatti Bolide nowy", p, True) for p in (175, 180, 185, 190, 200)] +
             [("LEGO 42151 bez figurek", 60, False), ("Klocki kompatybilne lego 42151", 40, True),
              ("LEGO 42115 Lamborghini", 1500, True)])
BRICK = {"status": "success", "sets": [{"name": "Bugatti Bolide", "theme": "Technic", "year": 2023, "pieces": 905,
                                         "image": {"imageURL": "https://brickset/42151.jpg"},
                                         "LEGOCom": {"DE": {"retailPrice": 49.99, "dateLastAvailable": "2024-12-31T00:00:00Z"}}}]}


class TestLegoRun(unittest.TestCase):
    def harness(self, feed_items, olx_data=OLX_OK, brick=BRICK):
        return Harness("config.json", [
            ("pepper.pl/rss/nowe", lambda p: Resp(None, 200, rss(feed_items))),
            ("olx.pl/api", lambda p: Resp(olx_data)),
            ("vinted.pl/api", lambda p: Resp(vinted([]))),
            ("vinted.pl/", lambda p: Resp(None, 200, "<html>")),
            ("brickset.com", lambda p: Resp(brick)),
        ])

    def test_good_deal_alerts_with_brickset(self):
        h = self.harness([("LEGO Technic 42151 Bugatti Bolide za 99 zł", "https://p/42151", None, "")])
        res = h.run(env={"BRICKSET_API_KEY": "x"})
        self.assertEqual(len(h.sent), 1, h.sent)
        msg = h.sent[0]
        self.assertIn("Bugatti Bolide", msg["text"])
        self.assertIn("Brickset DE", msg["text"])
        self.assertIn("Wycofany", msg["text"])
        self.assertIn("nowe, 5 ofert", msg["text"])
        self.assertEqual(msg["photo"], "https://brickset/42151.jpg")
        a = res["alerts"][0]
        self.assertAlmostEqual(a["sale"], 185 * 0.92)
        self.assertGreater(a["profit"], 30)
        self.assertTrue(any("olx.pl/oferty/q-lego-42151" in u for row in msg["buttons"] for _, u in row))
        # drugi przebieg: ten sam wpis nie wraca
        h.sent.clear()
        h.run(env={"BRICKSET_API_KEY": "x"})
        self.assertEqual(h.sent, [])

    def test_small_profit_no_alert(self):
        h = self.harness([("LEGO 42151 Bugatti za 159 zł", "https://p/x", None, "")])
        res = h.run()
        self.assertEqual(h.sent, [])
        self.assertEqual(res["funnel"].get("zysk_za_maly"), 1)

    def test_general_promo(self):
        h = self.harness([("LEGO 1+1 gratis w Smyku na wybrane zestawy", "https://p/g", None, "")])
        h.run()
        self.assertEqual(len(h.sent), 1)
        self.assertIn("Promocja", h.sent[0]["text"])

    def test_price_error_is_loud_even_without_comps(self):
        h = self.harness([("Błąd cenowy LEGO 10316 Rivendell za 49 zł", "https://p/e", None, "")], olx_data=olx([]))
        h.run()
        self.assertEqual(len(h.sent), 1)
        self.assertFalse(h.sent[0]["silent"])
        self.assertIn("BŁĄD CENOWY", h.sent[0]["text"])

    def test_no_valuation_gives_breakeven(self):
        cur = {"status": "success", "sets": [{"name": "Stitch", "LEGOCom": {"DE": {"retailPrice": 64.99,
                                               "dateLastAvailable": "2030-07-01T00:00:00Z"}}}]}
        h = self.harness([("LEGO 43249 Stitch za 129 zł", "https://p/s", None, "")], olx_data=olx([]), brick=cur)
        res = h.run(env={"BRICKSET_API_KEY": "x"})
        self.assertEqual(len(h.sent), 1)
        a = res["alerts"][0]
        self.assertEqual(a["kind_alert"], "nocomp")
        self.assertAlmostEqual(a["breakeven"], (129 + 12 + 30 + 3) / 0.97, places=0)   # 129 zł + dostawa PL 12 zł + zysk 30 zł
        self.assertIn("Kupuj, jeśli najtańsze", h.sent[0]["text"])
        self.assertTrue(h.sent[0]["silent"])
        urls = [u for row in h.sent[0]["buttons"] for _, u in row]
        self.assertTrue(any("filter_enum_state" in u and "price%3Aasc" in u for u in urls))
    def test_mydealz_local_store_deals_skipped(self):
        h = Harness("config.json", [
            ("mydealz.de/rss/gruppe/lego", lambda p: Resp(None, 200, rss([
                ("[Marktkauf] LEGO 42151 Bugatti 10% mit Smartshopper für 25€", "https://m/1", None, ""),
                ("LEGO 42151 Bugatti für 20€ bei Amazon", "https://m/2", None, "")]))),
            ("olx.pl/api", lambda p: Resp(OLX_OK)), ("vinted.pl", lambda p: Resp(None, 404, ""))])
        res = h.run()
        self.assertEqual(res["funnel"]["nowe_wpisy"], 1)


if __name__ == "__main__":
    unittest.main()
