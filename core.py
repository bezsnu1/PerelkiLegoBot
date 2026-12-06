"""Wspólny rdzeń skanerów Perełki (LEGO / elektronika): HTTP, Telegram, RSS, wycena z OLX i Vinted, stan."""
import hashlib
import html
import json
import os
import random
import re
import statistics
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree as ET

import requests

ROOT = Path(__file__).resolve().parent
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


# ----------------------------------------------------------------------------- narzędzia
def now_ts():
    return int(time.time())


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def fold(text):
    """Małe litery bez polskich/niemieckich znaków: „Słuchawki Bezprzewodowe" -> „sluchawki bezprzewodowe"."""
    t = str(text or "").lower().replace("ł", "l").replace("ß", "ss")
    return unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode()


def compact(text):
    """Tylko litery i cyfry: „WH-CH720N" -> „whch720n" (porównywanie modeli niezależnie od spacji i myślników)."""
    return re.sub(r"[^a-z0-9]", "", fold(text))


def word_re(words, exact=False):
    """Wzorzec: którekolwiek ze słów jako początek wyrazu („ładowark" łapie „ładowarka", „ładowarki").
    exact=True: tylko całe słowo („pro" nie łapie „promocja")."""
    words = [fold(w) for w in words if w]
    if not words:
        return None
    return re.compile(r"(?<![a-z0-9])(" + "|".join(re.escape(w) for w in words) + r")" + (r"(?![a-z0-9])" if exact else ""))


def spaced(text):
    """„Sony WH-CH720N (czarne)" -> „ sony wh ch720n czarne " – do dopasowań z granicami słów."""
    return " " + re.sub(r"[^a-z0-9]+", " ", fold(text)).strip() + " "


_TOK = {}


def token_re(tok):
    """Fragment modelu (po compact) dopuszczający spacje/myślniki między znakami, z granicami:
    „band9" nie łapie „band 9 pro"? – łapie (po 9 jest spacja); „band9pro" nie łapie „band 9 promocja";
    „flip6" nie łapie „flip 65"; „whch720" łapie „wh-ch720n" (po cyfrze może być litera)."""
    if tok not in _TOK:
        body = " ?".join(re.escape(c) for c in tok)
        start = r"(?<![a-z0-9])" if tok[0].isalpha() else r"(?<![0-9])"
        end = r"(?![a-z0-9])" if tok[-1].isalpha() else r"(?![0-9])"
        _TOK[tok] = re.compile(start + body + end)
    return _TOK[tok]


def has_all(sp, must):
    """must = lista grup alternatyw (po compact); każda grupa musi mieć choć jeden fragment w tekście sp (z spaced())."""
    return all(any(token_re(a).search(sp) for a in alts) for alts in must)


def http_get(url, params=None, headers=None, timeout=20, retries=2, deadline=45, max_bytes=20_000_000, session=None):
    """GET z limitem łącznego czasu i rozmiaru. None, gdy serwer nie odpowiedział."""
    h = {"User-Agent": UA, "Accept": "application/json,text/html,*/*;q=0.8", "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8"}
    if headers:
        h.update(headers)
    getter = session or requests
    for attempt in range(retries + 1):
        r = None
        try:
            r = getter.get(url, params=params, headers=h, timeout=timeout, stream=True)
            if r.status_code in (429, 503) and attempt < retries:
                r.close()
                time.sleep(2 + attempt * 3)
                continue
            chunks, size, t0 = [], 0, time.monotonic()
            for chunk in r.iter_content(65536):
                chunks.append(chunk)
                size += len(chunk)
                if size > max_bytes or time.monotonic() - t0 > deadline:
                    r.close()
                    return None
            r._content = b"".join(chunks)
            r._content_consumed = True
            return r
        except requests.RequestException:
            if r is not None:
                r.close()
            if attempt < retries:
                time.sleep(1 + attempt)
    return None


def parallel_map(fn, items, workers=6, total_timeout=300):
    results = [None] * len(items)
    if not items:
        return results
    ex = ThreadPoolExecutor(max_workers=workers)
    futs = [ex.submit(fn, it) for it in items]
    end = time.monotonic() + total_timeout
    for i, f in enumerate(futs):
        try:
            results[i] = f.result(timeout=max(0.1, end - time.monotonic()))
        except FutureTimeout:
            f.cancel()
        except Exception:
            results[i] = None
    ex.shutdown(wait=False, cancel_futures=True)
    return results


def get_rates(cfg, state):
    cached = state.get("rates")
    if cached and now_ts() - cached["ts"] < 6 * 3600:
        return dict(cached["r"])
    rates = dict(cfg.get("rates_to_pln", {"PLN": 1, "EUR": 4.25}))
    r = http_get("https://api.frankfurter.app/latest", params={"from": "PLN"}, timeout=10, retries=0)
    try:
        if r is not None and r.status_code == 200:
            for cur, per_pln in r.json().get("rates", {}).items():
                if per_pln:
                    rates[cur] = 1.0 / per_pln
            state["rates"] = {"ts": now_ts(), "r": rates}
    except (ValueError, ZeroDivisionError, AttributeError):
        pass
    return rates


# ----------------------------------------------------------------------------- ceny w tekście
CUR = {"zł": "PLN", "zl": "PLN", "pln": "PLN", "€": "EUR", "eur": "EUR", "euro": "EUR", "£": "GBP", "gbp": "GBP"}
_NUM = r"(\d{1,3}(?:[ . ]\d{3})+(?:[.,]\d{1,2})?|\d{1,6}(?:[.,]\d{1,2})?)"
PRICE_RE = re.compile(_NUM + r"\s?(zł|zl\b|pln|€|eur\b|euro|£|gbp)|(€|£)\s?" + _NUM, re.I)
OLD_RE = re.compile(r"(?:by[łl]o|zamiast|cena regularna|regularnie|cena katalogowa|katalogowo|sugerowana|"
                    r"srp|rrp|uvp|statt|vorher|was)\s*:?\s*(?:od\s*)?" + _NUM + r"\s?(zł|zl\b|pln|€|eur\b|euro|£)?", re.I)
PCT_RE = re.compile(r"[-−–]\s?(\d{1,2})\s?%")
TEMP_RE = re.compile(r"(-?\d{1,4})\s?°")
CODE_RE = re.compile(r"(?i:kod(?:em)?|code|gutschein(?:code)?|coupon|rabattcode)\s*[:\-]?\s*[„\"']?([A-Z0-9]{4,20})\b")
FREE_SHIP_RE = re.compile(r"darmow\w* dostaw|dostawa gratis|darmowa wysy|free shipping|versandkostenfrei|"
                          r"kostenloser versand|gratis versand|0\s?zł dostaw", re.I)


def to_float(num):
    s = str(num).replace(" ", " ").strip()
    if re.fullmatch(r"\d{1,3}(?:[ .]\d{3})+(?:[.,]\d{1,2})?", s):
        if re.search(r"[.,]\d{1,2}$", s) and not re.search(r"[ .]\d{3}$", s):
            head, dec = s[:-3], s[-2:]
            return float(re.sub(r"[ .]", "", head) + "." + dec)
        return float(re.sub(r"[ .]", "", s))
    return float(s.replace(" ", "").replace(",", "."))


def money_in(text, rates):
    """Pierwsza cena w tekście w PLN: (pln, waluta) albo (None, None)."""
    m = PRICE_RE.search(str(text or ""))
    if not m:
        return None, None
    num = m.group(1) or m.group(4)
    cur = CUR[(m.group(2) or m.group(3)).lower()]
    try:
        return to_float(num) * rates.get(cur, 1.0), cur
    except ValueError:
        return None, None


def old_price_in(text, rates, default_cur="PLN"):
    m = OLD_RE.search(str(text or ""))
    if not m:
        return None
    cur = CUR.get((m.group(2) or "").lower(), default_cur)
    try:
        return to_float(m.group(1)) * rates.get(cur, 1.0)
    except ValueError:
        return None


# ----------------------------------------------------------------------------- RSS
def parse_rss(xml_text):
    out = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    for it in root.iter("item"):
        attrs, image = {}, None
        for ch in it:                                    # np. <pepper:merchant name=".." price=".."/>, <media:content url=..>
            tag = ch.tag.split("}")[-1].lower()
            for k, v in ch.attrib.items():
                k = k.split("}")[-1].lower()
                if k == "url" and tag in ("content", "thumbnail", "enclosure") and not image:
                    image = v
                attrs.setdefault(k, v)
        desc_html = html.unescape(it.findtext("description") or "")
        if not image:
            m = re.search(r'<img[^>]+src="([^"]+)"', desc_html)
            image = m.group(1) if m else None
        out.append({"title": html.unescape((it.findtext("title") or "").strip()), "link": (it.findtext("link") or "").strip(),
                    "desc": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", desc_html)).strip(), "attrs": attrs, "image": image})
    return out


def rss_deal(it, feed, rates, cfg):
    """Wpis RSS -> okazja (słownik w jednym formacie dla wszystkich źródeł)."""
    title, desc = it["title"], it["desc"][:1500]
    blob = f"{title} {desc}"
    default_cur = feed.get("currency", "PLN")
    price, cur = None, None
    for txt in ([it["attrs"]["price"]] if it["attrs"].get("price") else []) + [title, desc[:400]]:
        price, cur = money_in(txt, rates)
        if price is None and txt is it["attrs"].get("price"):
            try:                                          # sama liczba w atrybucie: waluta z ustawień kanału
                price, cur = to_float(re.sub(r"[^\d,. ]", "", txt).strip()) * rates.get(default_cur, 1.0), default_cur
            except ValueError:
                price = None
        if price is not None:
            break
    was = old_price_in(blob, rates, cur or default_cur)
    if was is not None and price is not None and was <= price:
        was = None
    pct = [int(x) for x in PCT_RE.findall(blob)]
    t = it["attrs"].get("temperature") or (TEMP_RE.search(blob).group(1) if TEMP_RE.search(blob) else None)
    try:
        temp = int(float(t)) if t is not None else None
    except ValueError:
        temp = None
    code = CODE_RE.search(blob)
    kw = [fold(k) for k in cfg.get("error_keywords", [])]
    region = "PL" if (cur or default_cur) == "PLN" else feed.get("region", "EU")
    return {"key": it["link"], "src": feed["name"], "kind": "rss", "title": title, "desc": desc, "url": it["link"],
            "shop": it["attrs"].get("name") or feed["name"], "price_pln": price, "was_pln": was,
            "pct": max(pct) if pct else None, "temp": temp, "code": code.group(1) if code else None,
            "image": it.get("image"), "region": region, "free_ship": bool(FREE_SHIP_RE.search(blob)),
            "is_err": any(k in fold(blob) for k in kw)}


def fetch_feed(feed):
    for url in feed.get("urls") or [feed["url"]]:
        r = http_get(url, headers={"Accept": "application/rss+xml,application/xml,text/xml"}, retries=1)
        if r is not None and r.status_code == 200:
            items = parse_rss(r.text)
            if items:
                return items
    return None


# ----------------------------------------------------------------------------- sklepy Shopify / WooCommerce (opcjonalnie)
def shop_products(shop, max_pages=4):
    """Produkty sklepu w uproszczonym formacie albo None, gdy sklep nie odpowiada."""
    base = "https://" + shop["domain"]
    out = []
    if shop.get("type") == "woo":
        for page in range(1, max_pages + 1):
            r = http_get(f"{base}/wp-json/wc/store/v1/products", params={"per_page": 100, "page": page, "on_sale": "true"})
            try:
                items = r.json() if r is not None and r.status_code == 200 else None
            except ValueError:
                items = None
            if not isinstance(items, list):
                return None if page == 1 else out
            for it in items:
                if not isinstance(it, dict) or not it.get("is_in_stock", True):
                    continue
                pr = it.get("prices") or {}
                try:
                    div = 10 ** int(pr.get("currency_minor_unit", 2))
                    price, reg = int(pr.get("price") or 0) / div, int(pr.get("regular_price") or 0) / div
                except (TypeError, ValueError):
                    continue
                imgs = [i.get("src") for i in it.get("images") or [] if isinstance(i, dict)]
                out.append({"id": f"w{it.get('id')}", "title": html.unescape(str(it.get("name") or "")), "price": price,
                            "compare_at": reg if reg > price else None, "url": it.get("permalink"),
                            "image": imgs[0] if imgs else None, "sku": it.get("sku") or ""})
            if len(items) < 100:
                break
        return out
    for page in range(1, max_pages + 1):
        r = http_get(f"{base}{shop.get('path', '/products.json')}", params={"limit": 250, "page": page})
        try:
            items = r.json().get("products", []) if r is not None and r.status_code == 200 else None
        except (ValueError, AttributeError):
            items = None
        if items is None:
            return None if page == 1 else out
        for p in items:
            vs = [v for v in p.get("variants") or [] if v.get("available", True)]
            if not vs:
                continue
            try:
                v = min(vs, key=lambda v: float(v.get("price") or 0))
                price = float(v.get("price") or 0)
                cmp_ = float(v.get("compare_at_price") or 0)
            except (TypeError, ValueError):
                continue
            imgs = p.get("images") or []
            out.append({"id": p.get("id"), "title": str(p.get("title") or ""), "price": price,
                        "compare_at": cmp_ if cmp_ > price else None, "url": f"{base}/products/{p.get('handle')}",
                        "image": imgs[0].get("src") if imgs and isinstance(imgs[0], dict) else None,
                        "sku": str(v.get("sku") or ""), "vendor": p.get("vendor") or ""})
        if len(items) < 250:
            break
        time.sleep(0.3)
    return out


def shop_deal(p, shop, rates):
    rate = rates.get(shop.get("currency", "PLN"), 1.0)
    price = p["price"] * rate
    was = p["compare_at"] * rate if p.get("compare_at") else None
    return {"key": f"{shop['domain']}:{p['id']}", "src": shop["domain"], "kind": "shop",
            "title": f"{p.get('vendor', '')} {p['title']} {p.get('sku', '')}".strip(), "desc": "", "url": p["url"],
            "shop": shop["domain"], "price_pln": price, "was_pln": was,
            "pct": round((1 - price / was) * 100) if was else None, "temp": None, "code": None, "image": p.get("image"),
            "region": "PL" if shop.get("currency", "PLN") == "PLN" else "EU", "free_ship": False, "is_err": False}


# ----------------------------------------------------------------------------- wycena: OLX + Vinted
class Comps:
    """Po ile ten sam produkt realnie wisi na OLX i Vinted (najpierw nowe/zafoliowane)."""

    def __init__(self, cfg, state, budget=None):
        self.cfg, self.state = cfg, state
        self.c = cfg.get("comps", {})
        self.budget = budget if budget is not None else self.c.get("max_lookups_per_run", 30)
        self.calls = 0
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "pl-PL,pl;q=0.9"})
        self.vinted_ready = None
        self.stats = state.setdefault("cstats", {})
        for k in ("olx", "vinted"):
            self.stats.setdefault(k, {"ok": 0, "err": 0, "last": None})
        self.bad = word_re(self.c.get("exclude", []))

    def _fail(self, src, code):
        self.stats[src]["err"] += 1
        self.stats[src]["last"] = code

    def fetch_olx(self, query):
        r = http_get("https://www.olx.pl/api/v1/offers/", session=self.s, retries=1,
                     params={"offset": 0, "limit": 50, "query": query, "sort_by": "relevance:desc"})
        if r is None or r.status_code != 200:
            self._fail("olx", "conn" if r is None else r.status_code)
            return None
        try:
            data = r.json().get("data", [])
        except (ValueError, AttributeError):
            self._fail("olx", "json")
            return None
        out = []
        for it in data:
            if not isinstance(it, dict):
                continue
            price, new = None, None
            for p in it.get("params") or []:
                if not isinstance(p, dict):
                    continue
                val = p.get("value") or {}
                if p.get("key") == "price":
                    try:
                        price = float(val.get("value"))
                    except (TypeError, ValueError):
                        price = None
                elif p.get("key") == "state":
                    new = str(val.get("key", "")).lower() == "new"
            if price:
                out.append({"title": str(it.get("title", "")), "price": price, "new": new, "src": "OLX"})
        self.stats["olx"]["ok"] += 1
        return out

    def _vinted_init(self):
        if self.vinted_ready is None:
            r = http_get("https://www.vinted.pl/", session=self.s, retries=0, headers={"Accept": "text/html"})
            self.vinted_ready = r is not None and r.status_code == 200
            if not self.vinted_ready:
                self._fail("vinted", "init" if r is None else r.status_code)
        return self.vinted_ready

    def fetch_vinted(self, query):
        if not self._vinted_init():
            return None
        time.sleep(random.uniform(0.6, 1.4))
        r = http_get("https://www.vinted.pl/api/v2/catalog/items", session=self.s, retries=0,
                     params={"search_text": query, "order": "relevance", "per_page": 48})
        if r is None or r.status_code != 200:
            self._fail("vinted", "conn" if r is None else r.status_code)
            if r is not None and r.status_code in (401, 403):
                self.vinted_ready = None                 # odśwież ciasteczka przy następnym zapytaniu
            return None
        try:
            items = r.json().get("items", [])
        except (ValueError, AttributeError):
            self._fail("vinted", "json")
            return None
        out = []
        for it in items:
            if not isinstance(it, dict):
                continue
            p = it.get("price")
            try:
                p = float(p["amount"] if isinstance(p, dict) else p)
            except (TypeError, ValueError, KeyError):
                continue
            status = fold(it.get("status") or "")
            new = True if "nowy" in status or "new" in status else (False if status else None)
            out.append({"title": str(it.get("title", "")), "price": p, "new": new, "src": "Vinted"})
        self.stats["vinted"]["ok"] += 1
        return out

    def listings(self, query):
        """Ogłoszenia z OLX i Vinted (z pamięci podręcznej, gdy świeże). None = oba źródła padły / brak budżetu."""
        cache = self.state.setdefault("ccache", {})
        c = cache.get(query.lower())
        if c and now_ts() - c["ts"] < self.c.get("cache_hours", 36) * 3600:
            return c["items"]
        if self.calls >= self.budget:
            return None
        self.calls += 1
        got, ok = [], False
        streak = self.__dict__.setdefault("streak", {"olx": 0, "vinted": 0})
        for src, fn in (("olx", self.fetch_olx), ("vinted", self.fetch_vinted)):
            if streak[src] >= 2:                         # źródło blokuje nas w tym skanie – nie męczymy go dalej
                continue
            res = fn(query)
            if res is None:
                streak[src] += 1
                continue
            streak[src] = 0
            ok = True
            got += res
        if not ok:
            return None
        cache[query.lower()] = {"ts": now_ts(), "items": got}
        return got

    def relevant(self, items, product):
        """Tylko ogłoszenia tego samego produktu (wszystkie wymagane fragmenty, bez akcesoriów i części)."""
        extra = word_re(product.get("exclude", []))
        exact = word_re(product.get("exclude_exact", []), exact=True)
        out = []
        for it in items:
            t = fold(it["title"])
            if not has_all(spaced(it["title"]), product.get("must", [])):
                continue
            if exact and exact.search(t):
                continue
            if any(not rx.search(t) for rx in product.get("must_re", [])):
                continue
            if (self.bad and self.bad.search(t)) or (extra and extra.search(t)):
                continue
            out.append(it)
        return out

    def estimate(self, product):
        """{"sale", "n", "new", "median", "src"} albo None. sale = ostrożna cena sprzedaży (40. percentyl × haircut)."""
        items = self.listings(product["query"])
        if items is None:
            return None
        rel = self.relevant(items, product)
        newi = [x for x in rel if x["new"] is True]
        mn = self.c.get("min_new", 3)
        pool, is_new = (newi, True) if len(newi) >= mn else (rel, False)
        if len(pool) < (mn if is_new else self.c.get("min_any", 4)):
            return {"sale": None, "n": len(pool), "new": is_new, "median": None, "src": None}
        prices = sorted(x["price"] for x in pool)
        med = statistics.median(prices)
        prices = [p for p in prices if med * self.c.get("low_cut", 0.4) <= p <= med * self.c.get("high_cut", 2.5)]
        if len(prices) < 3:
            return {"sale": None, "n": len(prices), "new": is_new, "median": med, "src": None}
        p40 = prices[int(len(prices) * self.c.get("percentile", 0.4))]
        factor = self.c.get("haircut", 0.92) * (1 if is_new else self.c.get("used_factor", 0.85))
        srcs = sorted({x["src"] for x in pool})
        return {"sale": p40 * factor, "n": len(prices), "new": is_new, "median": statistics.median(prices),
                "src": "+".join(srcs)}

    def status_text(self):
        return "; ".join(f"{k.upper() if k == 'olx' else 'Vinted'} ok {v['ok']}/błędy {v['err']}"
                         + (f" (kod {v['last']})" if v["err"] and v["last"] else "") for k, v in self.stats.items())


# ----------------------------------------------------------------------------- Telegram
def tg_call(method, payload):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        return None
    try:
        return requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=20)
    except requests.RequestException:
        return None


def _tg_send(method, payload):
    r = tg_call(method, payload)
    if r is not None and r.status_code == 429:
        try:
            wait = min(30, int(r.json().get("parameters", {}).get("retry_after", 5)))
        except (ValueError, AttributeError, TypeError):
            wait = 5
        time.sleep(wait + 1)
        r = tg_call(method, payload)
    return r is not None and r.status_code == 200


def _button(text, target):
    if str(target).startswith("cb:"):
        return {"text": text, "callback_data": str(target)[3:][:64]}
    return {"text": text, "url": target}


def notify(text, photo=None, buttons=None, dry=False, silent=False):
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if dry or not os.environ.get("TELEGRAM_BOT_TOKEN") or not chat:
        print("\n[ALERT" + ("-CICHY" if silent else "-GŁOŚNY") + "]", re.sub(r"<[^>]+>", "", text), buttons or "")
        return True
    markup = {"inline_keyboard": [[_button(t, u) for t, u in row] for row in buttons]} if buttons else None
    extra = {"reply_markup": markup} if markup else {}
    base = {"chat_id": chat, "disable_notification": silent}
    plain = re.sub(r"<[^>]+>", "", html.unescape(text))[:4000]
    attempts = []
    if photo:
        attempts.append(("sendPhoto", {**base, "photo": photo, "caption": text[:1000], "parse_mode": "HTML", **extra}))
    attempts += [("sendMessage", {**base, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True, **extra}),
                 ("sendMessage", {**base, "text": plain, **extra}), ("sendMessage", {**base, "text": plain})]
    for method, payload in attempts:
        if _tg_send(method, payload):
            time.sleep(1.0)
            return True
    return False


def alert_id(key):
    return hashlib.sha1(str(key).encode()).hexdigest()[:10]


def feedback_buttons(aid):
    return [("👍 trafione/kupiłem", f"cb:fb:+:{aid}"), ("👎 śmieć", f"cb:fb:-:{aid}")]


def poll_feedback(state):
    """Oceny 👍/👎 pod alertami i komenda /raport (bot musi być używany tylko przez ten skaner).
    Zwraca (liczba ocen, czy ktoś prosi o raport)."""
    r = tg_call("getUpdates", {"offset": state.get("tg_offset", 0), "timeout": 0, "allowed_updates": ["callback_query", "message"]})
    try:
        updates = r.json().get("result", []) if r is not None and r.status_code == 200 else []
    except ValueError:
        return 0, False
    n, report = 0, False
    my_chat = str(os.environ.get("TELEGRAM_CHAT_ID", ""))
    for u in updates:
        state["tg_offset"] = max(state.get("tg_offset", 0), int(u.get("update_id", 0)) + 1)
        msg = u.get("message") or {}
        if re.match(r"/(raport|report|status)(@\w+)?\b", str(msg.get("text", "")).strip(), re.I) \
                and str((msg.get("chat") or {}).get("id")) == my_chat:
            report = True
            continue
        cq = u.get("callback_query") or {}
        m = re.fullmatch(r"fb:([+-]):([0-9a-f]{10})", str(cq.get("data", "")))
        if not m:
            continue
        rec = state.setdefault("alog", {}).get(m.group(2))
        text = "Ten alert jest już za stary"
        if rec is not None:
            rec["fb"] = m.group(1)
            text, n = ("Zapisane 👍" if m.group(1) == "+" else "Zapisane 👎"), n + 1
        tg_call("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": text})
    return n, report


def bot_name():
    r = tg_call("getMe", {})
    try:
        return "@" + r.json()["result"]["username"] if r is not None and r.status_code == 200 else None
    except (ValueError, KeyError, TypeError):
        return None


def answer_chat_ids(state=None):
    """Brak TELEGRAM_CHAT_ID: bot odpisuje każdemu, kto do niego napisał, jego chat_id. Zwraca listę (id, nazwa)."""
    offset = (state or {}).get("tg_offset", 0)
    r = tg_call("getUpdates", {"offset": offset, "timeout": 0})
    try:
        updates = r.json().get("result", []) if r is not None and r.status_code == 200 else []
    except ValueError:
        updates = []
    chats = {}
    for u in updates:
        if state is not None:
            state["tg_offset"] = max(state.get("tg_offset", 0), int(u.get("update_id", 0)) + 1)
        for k in ("message", "channel_post", "my_chat_member", "edited_message"):
            chat = (u.get(k) or {}).get("chat") or {}
            if chat.get("id") is not None:
                chats[chat["id"]] = chat.get("title") or chat.get("first_name") or chat.get("username") or ""
    for cid in chats:
        tg_call("sendMessage", {"chat_id": cid, "parse_mode": "HTML",
                                "text": f"👋 Twój chat_id: <code>{cid}</code>\nWpisz go w repo jako sekret TELEGRAM_CHAT_ID "
                                        f"(Settings → Secrets and variables → Actions)."})
    return list(chats.items())


def get_chat_id():
    if not os.environ.get("TELEGRAM_BOT_TOKEN"):
        print("Brak sekretu TELEGRAM_BOT_TOKEN.")
        return False
    name = bot_name()
    if not name:
        print("Telegram nie przyjął tokenu – sprawdź TELEGRAM_BOT_TOKEN (skopiuj go jeszcze raz z @BotFather).")
        return False
    found = answer_chat_ids()
    for cid, who in found:
        print(f"chat_id: {cid} | {who}  (bot wysłał go też na Telegramie)")
    if not found:
        print(f"Bot {name} nie ma żadnych nowych wiadomości. Napisz do {name} na Telegramie /start "
              f"(w grupie: /start@{name[1:]}) i uruchom ten tryb ponownie albo poczekaj ~5 min – "
              f"działający skan sam odpisze Ci chat_id.\n"
              f"Jeśli to ten sam bot co w innym skanerze, tamten zabiera mu wiadomości – załóż osobnego bota.")
    return bool(found)


# ----------------------------------------------------------------------------- stan na gałęzi `state`
def git_out(*cmd):
    import subprocess
    try:
        return subprocess.run(["git", *cmd], cwd=ROOT, capture_output=True, text=True, timeout=60).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def push_state(path, branch="state"):
    import subprocess
    env = dict(os.environ, GIT_AUTHOR_NAME="perelki-bot", GIT_AUTHOR_EMAIL="perelki-bot@users.noreply.github.com",
               GIT_COMMITTER_NAME="perelki-bot", GIT_COMMITTER_EMAIL="perelki-bot@users.noreply.github.com")
    try:
        blob = subprocess.run(["git", "hash-object", "-w", path], cwd=ROOT, capture_output=True, text=True, env=env).stdout.strip()
        tree = subprocess.run(["git", "mktree"], cwd=ROOT, input=f"100644 blob {blob}\tstate.json\n",
                              capture_output=True, text=True, env=env).stdout.strip()
        commit = subprocess.run(["git", "commit-tree", tree, "-m", f"stan {datetime.now(timezone.utc):%FT%TZ}"],
                                cwd=ROOT, capture_output=True, text=True, env=env).stdout.strip()
        r = subprocess.run(["git", "push", "-q", "-f", "origin", f"{commit}:refs/heads/{branch}"], cwd=ROOT,
                           capture_output=True, text=True, env=env, timeout=120)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def code_changed(head):
    remote = git_out("ls-remote", "origin", "refs/heads/main").split()
    return bool(head and remote and remote[0] != head)


DIAG_URLS = [
    "https://www.pepper.pl/rss/nowe", "https://www.pepper.pl/rss/hot", "https://www.pepper.pl/rss/goraca",
    "https://www.pepper.pl/rss/wszystkie", "https://www.pepper.pl/rss/all",
    "https://www.pepper.pl/rss/grupa/lego", "https://www.pepper.pl/rss/grupy/lego", "https://www.pepper.pl/rss/group/lego",
    "https://www.pepper.pl/rss/groups/lego", "https://www.pepper.pl/rss/tag/lego", "https://www.pepper.pl/rss/lego",
    "https://www.pepper.pl/rss/szukaj?q=lego", "https://www.pepper.pl/rss/search?q=lego", "https://www.pepper.pl/rss/search/lego",
    "https://www.pepper.pl/rss/keyword/lego", "https://www.pepper.pl/rss/keyword?q=lego", "https://www.pepper.pl/search/rss?q=lego",
    "https://www.pepper.pl/rss/grupa/bledy-cenowe", "https://www.pepper.pl/rss/groups/bledy-cenowe",
    "https://www.pepper.pl/rss/tag/blad-cenowy", "https://www.pepper.pl/rss/grupa/elektronika",
    "https://www.pepper.pl/rss/groups/elektronika", "https://www.pepper.pl/rss/grupa/gaming",
    "https://www.mydealz.de/rss/new", "https://www.mydealz.de/rss/gruppe/lego", "https://www.mydealz.de/rss/search?q=lego",
    "https://www.mydealz.de/rss/groups/lego", "https://www.mydealz.de/rss/keyword/lego",
]


def diagnose(cfg):
    """Wypisuje, które adresy RSS i usługi wyceny działają z serwera, na którym chodzi skaner."""
    print("=== RSS ===")
    urls = DIAG_URLS + [u for f in cfg.get("feeds", []) for u in (f.get("urls") or [f["url"]]) if u not in DIAG_URLS]
    for u in urls:
        r = http_get(u, headers={"Accept": "application/rss+xml,application/xml,text/xml"}, retries=0, timeout=15)
        items = parse_rss(r.text) if r is not None and r.status_code == 200 else []
        lego = sum("lego" in fold(i["title"]) for i in items)
        print(f"{'OK ' if items else 'ZLE'} {r.status_code if r is not None else 'brak'} items={len(items):3d} lego={lego:2d} "
              f"{r.headers.get('content-type', '')[:30] if r is not None else '':30s} {u}"
              + (f" | np. {items[0]['title'][:60]!r}" if items else ""))
    print("=== Wycena ===")
    c = Comps(cfg, {})
    for q in ("lego 42151", "jbl flip 6"):
        o, v = c.fetch_olx(q), c.fetch_vinted(q)
        print(f"{q!r}: OLX {len(o) if o is not None else 'BŁĄD'} ogłoszeń (nowe: {sum(x['new'] is True for x in o or [])}), "
              f"Vinted {len(v) if v is not None else 'BŁĄD'} ogłoszeń (nowe: {sum(x['new'] is True for x in v or [])})")
    print("statystyki:", c.status_text())
    key = os.environ.get("BRICKSET_API_KEY")
    if key:
        r = http_get("https://brickset.com/api/v3.asmx/getSets", retries=0,
                     params={"apiKey": key, "userHash": "", "params": json.dumps({"setNumber": "42151-1"})})
        try:
            d = r.json()
            s = (d.get("sets") or [{}])[0]
            print("Brickset:", d.get("status"), d.get("message", ""), s.get("name"), (s.get("LEGOCom") or {}).get("DE"),
                  s.get("exitDate"))
        except (ValueError, AttributeError):
            print("Brickset: brak odpowiedzi", r.status_code if r is not None else "")
    else:
        print("Brickset: brak klucza w tym repo")


def olx_url(query, new_cheapest=False):
    u = "https://www.olx.pl/oferty/q-" + quote(re.sub(r"\s+", "-", query.strip())) + "/"
    return u + "?search%5Bfilter_enum_state%5D%5B0%5D=new&search%5Border%5D=filter_float_price%3Aasc" if new_cheapest else u


def vinted_url(query, new_cheapest=False):
    u = "https://www.vinted.pl/catalog?search_text=" + quote(query)
    return u + "&status_ids[]=6&status_ids[]=1&order=price_low_to_high" if new_cheapest else u
