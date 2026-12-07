"""Wycena i rozpoznawanie produktów przez AI (Google Gemini z wyszukiwarką Google) – darmowy klucz z aistudio.google.com.

Po co: OLX i Vinted blokują serwery GitHuba, a wyszukiwarka Google nie. Gemini z narzędziem google_search znajduje
aktualne ceny tego samego produktu (sklepy, OLX, Allegro Lokalnie, Vinted) i podaje je z linkami do źródeł.
Skaner nie wierzy AI na słowo: liczy cenę sprzedaży sam z podanych liczb i zawsze bierze NAJOSTROŻNIEJSZĄ wartość.
"""
import json
import os
import re
import statistics
import time

import requests

from core import now_ts, today

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

SYSTEM_PRICE = """Jesteś analitykiem cen rynku wtórnego w Polsce dla osoby, która kupuje nowe produkty w promocji i odsprzedaje je
prywatnie na OLX i Vinted. Twoje liczby decydują, czy ktoś wyda pieniądze, więc:
- KAŻDĄ cenę bierzesz z wyników wyszukiwania Google (aktualne, najlepiej z ostatnich 60 dni). Niczego nie zgadujesz z pamięci.
- Jeśli czegoś nie znalazłeś, wpisujesz null albo pustą listę – to jest lepsze niż zmyślona liczba.
- Liczysz się tylko DOKŁADNIE ten produkt: ten sam numer zestawu LEGO / ten sam model i wersja (Pro ≠ zwykły, Lite ≠ zwykły,
  inna generacja ≠ ta). Odrzucasz akcesoria, części, egzemplarze uszkodzone, niekompletne, używane, oferty „kupię".
- Ceny w złotych brutto (PLN). Ceny w EUR przeliczasz po ~4,25 zł.
- Odpowiadasz WYŁĄCZNIE jednym obiektem JSON, bez komentarza i bez ```."""

PROMPT_PRICE = """Produkt: {name}
{extra}Szukaj m.in.: "{query}" na olx.pl, allegrolokalnie.pl, vinted.pl, ceneo.pl, allegro.pl, promoklocki.pl (LEGO).
Kupujący płaci teraz {price:.0f} zł (to cena promocyjna – NIE używaj jej jako ceny rynkowej).

Zwróć JSON:
{{
  "shop_min_pln": najniższa aktualna cena NOWEGO w polskim sklepie (Ceneo/Allegro/Amazon.pl/Empik/Media Expert/x-kom/Smyk…) albo null,
  "private_new_prices_pln": [do 10 cen ofert NOWYCH, nieużywanych od osób prywatnych na OLX / Allegro Lokalnie / Vinted],
  "private_used_prices_pln": [do 6 cen ofert używanych w dobrym stanie, jeśli nowych jest mało],
  "quick_sale_pln": realna cena, za którą NOWY egzemplarz sprzeda się prywatnie w Polsce w ~2 tygodnie
                    (zwykle nieco poniżej najtańszych ofert prywatnych i poniżej najtańszego sklepu) albo null,
  "demand": "wysoki" | "średni" | "niski",
  "confidence": liczba 0–1 (jak pewne są te ceny: ile ofert znalazłeś, czy na pewno ten sam produkt),
  "notes": "max 1 krótkie zdanie po polsku, np. wycofany z produkcji / jest nowsza wersja / dużo ofert po 120 zł"
}}"""

SYSTEM_ID = """Rozpoznajesz produkty z tytułów okazji z portali typu Pepper. Interesują nas tylko nowe, małe, markowe produkty
elektroniczne, które dobrze się odsprzedaje prywatnie w Polsce (słuchawki, głośniki, pady, myszki, klawiatury gamingowe,
opaski i smartwatche, przystawki TV, czytniki, konsole przenośne, gry na konsole w pudełku itp.).
NIE interesują nas: akcesoria (etui, kable, ładowarki, folie, paski), sprzęt odnawiany/używany, usługi, abonamenty, gry cyfrowe
(klucze, kody), AGD, meble, telewizory i duże rzeczy, produkty bez marki. Odpowiadasz WYŁĄCZNIE jednym obiektem JSON."""

PROMPT_ID = """Tytuł okazji: "{title}"
Cena: {price:.0f} zł

Zwróć JSON:
{{
  "resellable": true/false,
  "name": "Marka Model Wersja" (np. "Sony WH-1000XM5", "Nintendo Switch Lite") albo null,
  "query": "krótkie zapytanie do wyszukiwarki OLX/Vinted, 2–5 słów, małymi literami" albo null,
  "must": ["2–3 fragmenty, które MUSZĄ być w tytule ogłoszenia tego modelu", np. "wh-1000xm5"],
  "exclude": ["słowa oznaczające INNY wariant, np. pro, lite, max, mini"],
  "why": "max 8 słów"
}}"""


def extract_json(text):
    """Pierwszy obiekt JSON z odpowiedzi (AI czasem dopisze ``` albo komentarz)."""
    if not text:
        return None
    t = re.sub(r"```(?:json)?", "", text)
    start = t.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(t)):
            if t[i] == "{":
                depth += 1
            elif t[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(t[start:i + 1])
                    except ValueError:
                        break
        start = t.find("{", start + 1)
    return None


def _nums(v, lo, hi):
    out = []
    for x in v if isinstance(v, list) else []:
        try:
            x = float(x)
        except (TypeError, ValueError):
            continue
        if lo <= x <= hi:
            out.append(x)
    return out


def _num(v, lo, hi):
    got = _nums([v], lo, hi)
    return got[0] if got else None


class Gemini:
    """Gemini z budżetem dziennym i pamięcią odpowiedzi w stanie skanera."""

    def __init__(self, cfg, state):
        self.c = cfg.get("ai", {})
        self.key = os.environ.get("GEMINI_API_KEY")
        self.state = state
        self.st = state.setdefault("ai", {})
        if self.st.get("day") != today():
            self.st.update({"day": today(), "calls": 0, "err": 0, "last": None})
        self.cache = state.setdefault("aicache", {})
        self.run_calls = 0
        self.last_call = 0.0
        self.dead = False                                   # limit/klucz – nie próbujemy do końca skanu

    @property
    def enabled(self):
        return bool(self.key) and self.c.get("enabled", True)

    def _budget(self):
        if not self.enabled or self.dead:
            return False
        if self.st["calls"] >= self.c.get("daily_limit", 200) or self.run_calls >= self.c.get("per_run", 8):
            return False
        return True

    def ask(self, system, prompt, search=True):
        """(json|None, źródła[]). Kolejne modele z listy, gdy któryś nie istnieje."""
        if not self._budget():
            return None, []
        self.st["calls"] += 1
        self.run_calls += 1
        gap = self.c.get("min_gap_s", 7) - (time.monotonic() - self.last_call)
        if gap > 0:
            time.sleep(gap)                                 # darmowy limit: kilka-kilkanaście zapytań na minutę
        self.last_call = time.monotonic()
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 2048}}
        if search:
            body["tools"] = [{"google_search": {}}]
        tried = set()
        for model in self.models():
            if model in tried:
                continue
            tried.add(model)
            try:
                r = requests.post(API.format(model=model), json=body, timeout=90,
                                  headers={"x-goog-api-key": self.key, "Content-Type": "application/json"})
            except requests.RequestException:
                self.st["err"] += 1
                self.st["last"] = "conn"
                return None, []
            if r.status_code != 200:
                try:
                    msg = str(r.json().get("error", {}).get("message", ""))[:200]
                except ValueError:
                    msg = (r.text or "")[:200]
                self.__dict__.setdefault("tried", []).append((model, r.status_code, msg))
            if r.status_code in (404, 429):
                self.st["last"] = r.status_code
                continue                                    # model wycofany albo jego dzienny limit – następny z listy
            if r.status_code != 200:
                self.st["err"] += 1
                self.st["last"] = r.status_code
                if r.status_code in (400, 401, 403):
                    self.dead = True                        # zły klucz – nie próbujemy do końca skanu
                    try:
                        self.st["msg"] = str(r.json().get("error", {}).get("message", ""))[:160]
                    except ValueError:
                        pass
                return None, []
            try:
                cand = (r.json().get("candidates") or [{}])[0]
            except ValueError:
                return None, []
            text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []) if isinstance(p, dict))
            sources = []
            for ch in (cand.get("groundingMetadata") or {}).get("groundingChunks", []) or []:
                w = ch.get("web") or {}
                if w.get("title") or w.get("uri"):
                    sources.append(w.get("title") or w.get("uri"))
            self.st["model"] = model
            return extract_json(text), sources
        if self.st.get("last") != 429 and not self._discovered_recently():
            if self.discover():                             # nazwy modeli się zmieniły – pobierz aktualną listę i spróbuj
                self.st["calls"] -= 1
                self.run_calls -= 1
                return self.ask(system, prompt, search)
        self.st["err"] += 1
        self.st["last"] = "limit wszystkich modeli" if self.st.get("last") == 429 else "brak modelu"
        self.dead = True
        return None, []

    # ------------------------------------------------------------------ modele
    def models(self):
        base = list(self.c.get("models", ["gemini-flash-latest", "gemini-2.5-flash", "gemini-flash-lite-latest",
                                          "gemini-2.5-flash-lite"]))
        disc = self.state.get("ai_models")
        if disc and disc.get("m"):
            return disc["m"] + [m for m in base if m not in disc["m"]]
        return base

    def _discovered_recently(self):
        d = self.state.get("ai_models") or {}
        return now_ts() - d.get("ts", 0) < 6 * 3600

    def discover(self):
        """Lista modeli dostępnych dla klucza (generateContent, rodzina flash), najnowsze i pełne przed lite/preview."""
        try:
            r = requests.get("https://generativelanguage.googleapis.com/v1beta/models", params={"pageSize": 200},
                             headers={"x-goog-api-key": self.key}, timeout=30)
            items = r.json().get("models", []) if r.status_code == 200 else []
        except (requests.RequestException, ValueError):
            items = []
        names = []
        for m in items:
            name = str(m.get("name", "")).removeprefix("models/")
            if "generateContent" not in (m.get("supportedGenerationMethods") or []) or "flash" not in name:
                continue
            if re.search(r"image|tts|audio|live|embed|vision|robotics|computer-use|native", name):
                continue
            names.append(name)

        def rank(n):
            ver = re.search(r"(\d+(?:\.\d+)?)", n)
            return ("lite" in n, bool(re.search(r"preview|exp", n)), -(float(ver.group(1)) if ver else 0), n)
        names.sort(key=rank)
        self.state["ai_models"] = {"ts": now_ts(), "m": names[:6]}
        return bool(names)

    # ------------------------------------------------------------------ wycena
    def value(self, product, deal_price, cfg, rrp=None):
        """{"sale","n","new","median","src","notes","demand","conf","shop_min"} albo None. Pamięć per produkt."""
        key = "v:" + product["key"]
        c = self.cache.get(key)
        if c and now_ts() - c["ts"] < self.c.get("cache_hours", 48) * 3600:
            data, sources = c["d"], c["s"]
        else:
            extra = ""
            if product["key"].startswith("lego:"):
                extra = f"To zestaw LEGO o numerze {product['id']} – licz tylko oferty z tym numerem.\n"
            if rrp:
                extra += f"Cena katalogowa (dla orientacji): ok. {rrp:.0f} zł.\n"
            data, sources = self.ask(SYSTEM_PRICE, PROMPT_PRICE.format(name=product["name"], query=product["query"],
                                                                       price=deal_price, extra=extra))
            if data is None:
                return None
            self.cache[key] = {"ts": now_ts(), "d": data, "s": sources[:5]}
        return self.estimate(data, sources, deal_price)

    def estimate(self, data, sources, deal_price):
        """Ostrożna cena sprzedaży z liczb od AI: najniższa z (szybka sprzedaż, 40. percentyl ofert prywatnych × 0,92,
        najtańszy sklep × 0,95). Za mało pewności → brak wyceny."""
        if not isinstance(data, dict):
            return None
        lo, hi = deal_price * 0.3, deal_price * 6 + 200
        new = _nums(data.get("private_new_prices_pln"), lo, hi)
        used = _nums(data.get("private_used_prices_pln"), lo, hi)
        shop = _num(data.get("shop_min_pln"), lo, hi)
        quick = _num(data.get("quick_sale_pln"), lo, hi)
        try:
            conf = float(data.get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0.0
        if conf < self.c.get("min_confidence", 0.5):
            return {"sale": None, "n": len(new), "new": True, "median": None, "src": "AI", "conf": conf,
                    "notes": data.get("notes"), "why_none": "AI niepewne"}
        cands, pool, is_new = [], new, True
        if len(new) < 3 and len(used) >= 3:
            pool, is_new = used, False
        if len(pool) >= 3:
            s = sorted(pool)
            cands.append(s[int(len(s) * 0.4)] * 0.92 * (1 if is_new else 0.85))
        if quick:
            cands.append(quick)
        if shop:
            cands.append(shop * 0.95)                       # prywatnie nikt nie zapłaci więcej niż w sklepie
        if not cands or (len(pool) < 3 and not shop):
            return {"sale": None, "n": len(pool), "new": is_new, "median": None, "src": "AI", "conf": conf,
                    "notes": data.get("notes"), "why_none": "za mało cen"}
        return {"sale": min(cands), "n": len(pool), "new": is_new,
                "median": statistics.median(pool) if pool else None, "src": "AI+Google", "conf": round(conf, 2),
                "shop_min": shop, "quick": quick, "demand": data.get("demand"), "notes": data.get("notes"),
                "sources": sources[:3]}

    # ------------------------------------------------------------------ rozpoznawanie (elektronika spoza katalogu)
    def identify(self, title, price):
        key = "id:" + re.sub(r"\W+", " ", title.lower()).strip()[:120]
        c = self.cache.get(key)
        if c and now_ts() - c["ts"] < 14 * 86400:
            return c["d"]
        data, _ = self.ask(SYSTEM_ID, PROMPT_ID.format(title=title[:200], price=price), search=False)
        if data is None:
            return None
        ok = (isinstance(data, dict) and data.get("resellable") is True and data.get("name") and data.get("query")
              and isinstance(data.get("must"), list) and data["must"])
        out = {"name": str(data["name"])[:60], "query": str(data["query"]).lower()[:60],
               "must": [str(m) for m in data["must"][:3] if str(m).strip()],
               "exclude": [str(x) for x in (data.get("exclude") or [])[:6] if str(x).strip()]} if ok else None
        self.cache[key] = {"ts": now_ts(), "d": out}
        return out

    def status_text(self):
        if not self.key:
            return "AI (Gemini): brak klucza GEMINI_API_KEY – bez wyceny przez wyszukiwarkę"
        s = self.st
        txt = f"AI (Gemini {s.get('model', '–')}): zapytań dziś {s.get('calls', 0)}/{self.c.get('daily_limit', 200)}, błędów {s.get('err', 0)}"
        if s.get("err"):
            txt += f" (ostatni: {s.get('last')} {s.get('msg', '')[:80]})"
        return txt

