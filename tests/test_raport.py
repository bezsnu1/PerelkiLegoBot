import types, unittest
from pathlib import Path
from unittest import mock
from helpers import Harness, Resp, core, skaner


class TestRaport(unittest.TestCase):
    def run_once(self, h, updates, full=True):
        args = types.SimpleNamespace(state=str(Path(h.tmp) / "state.json"), dry_run=False, no_save=False, no_summary=False)
        sent = []
        def tg(method, payload):
            return Resp({"result": updates}) if method == "getUpdates" else Resp({"ok": True})
        with mock.patch.object(core, "http_get", h.http), mock.patch.object(skaner, "load_cfg", lambda: h.cfg), \
             mock.patch.object(skaner, "notify", lambda text, **k: sent.append(text) or True), \
             mock.patch.object(core, "tg_call", tg), \
             mock.patch.dict("os.environ", {"FEEDBACK": "1", "TELEGRAM_CHAT_ID": "-100", "TELEGRAM_BOT_TOKEN": "x"}):
            skaner.run(args, full=full)
        return [t for t in sent if "📊" in t]

    def test_first_report_then_on_demand(self):
        h = Harness("config.json", [])
        first = self.run_once(h, [])
        self.assertEqual(len(first), 1)
        self.assertIn("pierwszy raport", first[0])
        self.assertEqual(self.run_once(h, [], full=True), [])          # drugi skan: bez raportu
        cmd = [{"update_id": 5, "message": {"text": "/raport@PerelkiBot", "chat": {"id": -100}}}]
        got = self.run_once(h, cmd, full=False)
        self.assertEqual(len(got), 1)
        self.assertIn("na żądanie", got[0])
        other = [{"update_id": 6, "message": {"text": "/raport", "chat": {"id": 999}}}]   # obcy czat – ignoruj
        self.assertEqual(self.run_once(h, other, full=False), [])

    def test_no_chat_id_does_not_consume_deals(self):
        from helpers import rss
        h = Harness("config.json", [("pepper.pl/rss/nowe", lambda p: Resp(None, 200, rss([("LEGO 42151 za 99 zł", "https://p/1", None, "")])))])
        res = h.run(env={"TELEGRAM_CHAT_ID": ""})
        self.assertEqual(res["sent"], 0)
        self.assertEqual(res["state"]["seen"], {})


if __name__ == "__main__":
    unittest.main()
