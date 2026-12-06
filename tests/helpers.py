import json, sys, tempfile, types
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import core, skaner


class Resp:
    def __init__(self, data=None, status=200, text=None):
        self._d, self.status_code = data, status
        self.text = text if text is not None else json.dumps(data)
        self.headers = {}

    def json(self):
        if self._d is None:
            raise ValueError
        return self._d


def rss(items):
    """items: (tytuł, link, cena_atrybut|None, opis)"""
    out = ['<?xml version="1.0"?><rss xmlns:pepper="https://www.pepper.pl/" xmlns:media="http://search.yahoo.com/mrss/"><channel>']
    for title, link, price, desc in items:
        merchant = f'<pepper:merchant name="Sklep" price="{price}"/>' if price else ""
        out.append(f"<item><title>{title}</title><link>{link}</link><description>{desc}</description>{merchant}"
                   f'<media:content url="https://img/{abs(hash(link))}.jpg"/></item>')
    return "".join(out) + "</channel></rss>"


def olx(listings):
    """listings: (tytuł, cena, nowy?)"""
    return {"data": [{"title": t, "params": [{"key": "price", "value": {"value": p}},
                                              {"key": "state", "value": {"key": "new" if n else "used"}}]}
                     for t, p, n in listings]}


def vinted(listings):
    return {"items": [{"title": t, "price": {"amount": str(p)}, "status": "Nowy z metką" if n else "Dobry"} for t, p, n in listings]}


class Harness:
    """Uruchamia skaner.run z podstawionym internetem. routes: lista (fragment_url, funkcja(params)->Resp)."""

    def __init__(self, config_file, routes):
        self.cfg = json.loads((ROOT / config_file).read_text(encoding="utf-8"))
        self.routes = routes
        self.sent = []
        self.tmp = tempfile.mkdtemp()

    def http(self, url, params=None, **kw):
        for frag, fn in self.routes:
            if frag in url:
                return fn(params or {})
        return Resp(None, 404, "")

    def run(self, full=True, env=None):
        args = types.SimpleNamespace(state=str(Path(self.tmp) / "state.json"), dry_run=False, no_save=False, no_summary=True)
        def fake_notify(text, photo=None, buttons=None, dry=False, silent=False):
            self.sent.append({"text": text, "photo": photo, "buttons": buttons, "silent": silent})
            return True
        patches = [mock.patch.object(core, "http_get", self.http), mock.patch.object(skaner, "load_cfg", lambda: self.cfg),
                   mock.patch.object(skaner, "notify", fake_notify), mock.patch.object(core.time, "sleep", lambda s: None),
                   mock.patch.dict("os.environ", dict({"FEEDBACK": "0", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "-1"}, **(env or {})), clear=False)]
        for p in patches:
            p.start()
        try:
            return skaner.run(args, full=full)
        finally:
            for p in patches:
                p.stop()
