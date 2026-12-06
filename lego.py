"""Kategoria LEGO: rozpoznanie po numerze zestawu, cena katalogowa i wycofanie z produkcji z Brickset."""
import json
import os
import re
from datetime import datetime, timezone

import core
from core import fold, now_ts

NAME = "Perełki LEGO"
EMOJI = "🧱"

# numer zestawu: 4–6 cyfr, nie cena („1299 zł"), nie liczba elementów („1083 el."), nie wiek („9+")
SET_RE = re.compile(r"(?<![\d.,/-])(\d{4,6})(?:-1)?(?![\d.,]*\s?(?:zł|zl\b|pln|€|eur|%|el\b|el\.|elem|szt|pcs|pieces|teile|"
                    r"klock|lat\b|\+|mm|cm|g\b|r\.|rok|ml|mah|w\b|x\b))(?![\d,.]\d)", re.I)
LEGO_RE = re.compile(r"(?<![a-z])lego(?![a-z])", re.I)


def set_numbers(text):
    out = []
    for m in SET_RE.finditer(str(text or "")):
        n = m.group(1)
        if len(n) == 4 and (1950 <= int(n) <= 2039 or int(n) < 1000):
            continue                                       # rok, nie zestaw
        if n not in out:
            out.append(n)
    return out


def match(deal, cfg):
    lc = cfg.get("lego", {})
    blob = f"{deal['title']} {deal['desc'][:300]}"
    if not LEGO_RE.search(deal["title"]) and not (deal["kind"] == "shop" and LEGO_RE.search(blob)):
        return None
    bad = core.word_re(lc.get("exclude_deal", []))
    if bad and bad.search(fold(deal["title"])):
        return None
    nums = set_numbers(deal["title"])
    if not nums and deal["kind"] == "rss":
        nums = set_numbers(deal["desc"][:300])[:1]       # opis: tylko gdy jednoznaczny pierwszy numer
    if len(nums) != 1:
        return None                                        # brak numeru albo zbiorcza promocja na wiele zestawów
    n = nums[0]
    name = re.sub(r"\s+", " ", re.sub(r"(?i)\b(lego|klocki|" + n + r")\b", "", re.split(r"\s(?:za|w|für|fur|bei|ab|statt|@|\||–)\s", deal["title"])[0])).strip(" -–|,:")
    return {"key": f"lego:{n}", "id": n, "name": f"LEGO {n} {name[:70]}".strip(), "query": f"lego {n}",
            "must": [], "must_re": [re.compile(r"(?<!\d)" + n + r"(?!\d)")], "exclude": lc.get("exclude_comps", [])}


def is_general(deal, cfg):
    """Promocje bez jednego zestawu („-40% na LEGO Technic", „druga sztuka -50%"), błędy cenowe."""
    if not LEGO_RE.search(deal["title"]):
        return False
    lc = cfg.get("lego", {})
    blob = fold(f"{deal['title']} {deal['desc'][:300]}")
    promo = core.word_re(lc.get("general_keywords", []))
    return bool(deal["is_err"] or (deal["temp"] or 0) >= lc.get("general_min_temp", 300)
                or (deal["pct"] or 0) >= lc.get("general_min_pct", 40) or (promo and promo.search(blob)))


# ----------------------------------------------------------------------------- Brickset
def _date(v):
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def brickset(num, cfg, state):
    """Dane zestawu z Brickset (potrzebny darmowy klucz BRICKSET_API_KEY). Pamięć 30 dni, limit wywołań dziennie."""
    key = os.environ.get("BRICKSET_API_KEY")
    cache = state.setdefault("brickset", {})
    c = cache.get(num)
    if c and now_ts() - c["ts"] < 30 * 86400:
        return c["d"]
    if not key:
        return None
    day = core.today()
    cnt = state.setdefault("brickset_calls", {})
    if cnt.get("day") != day:
        cnt.clear()
        cnt.update({"day": day, "n": 0, "err": 0})
    if cnt["n"] >= cfg.get("lego", {}).get("brickset_daily_limit", 80):
        return None
    cnt["n"] += 1
    r = core.http_get("https://brickset.com/api/v3.asmx/getSets", retries=1,
                      params={"apiKey": key, "userHash": "", "params": json.dumps({"setNumber": f"{num}-1"})})
    try:
        data = r.json() if r is not None and r.status_code == 200 else None
    except ValueError:
        data = None
    if not data or data.get("status") != "success":
        cnt["err"] += 1
        cnt["last"] = (data or {}).get("message") or (r.status_code if r is not None else "conn")
        return None
    sets = data.get("sets") or []
    d = None
    if sets:
        s = sets[0]
        lc = s.get("LEGOCom") or {}
        de, uk, us = lc.get("DE") or {}, lc.get("UK") or {}, lc.get("US") or {}
        d = {"name": s.get("name"), "theme": s.get("theme"), "year": s.get("year"), "pieces": s.get("pieces"),
             "image": (s.get("image") or {}).get("imageURL"),
             "eur": de.get("retailPrice"), "gbp": uk.get("retailPrice"), "usd": us.get("retailPrice"),
             "exit": de.get("dateLastAvailable") or s.get("exitDate") or uk.get("dateLastAvailable"),
             "launch": de.get("dateFirstAvailable") or s.get("launchDate")}
    cache[num] = {"ts": now_ts(), "d": d}
    return d


def enrich(product, deal, cfg, state, rates):
    lc = cfg.get("lego", {})
    b = brickset(product["id"], cfg, state)
    info = {"lines": []}
    if not b:
        return info
    info["name"] = f"LEGO {product['id']} {b.get('name') or ''}".strip()
    info["image"] = b.get("image")
    meta = [x for x in (b.get("theme"), str(b["year"]) if b.get("year") else None,
                        f"{b['pieces']} el." if b.get("pieces") else None) if x]
    if meta:
        info["lines"].append("📦 " + " · ".join(meta))
    if b.get("eur"):
        info["rrp_pln"] = b["eur"] * rates.get("EUR", 4.3) * lc.get("pl_rrp_factor", 1.0)
        info["rrp_src"] = f"Brickset DE {b['eur']:.2f} €"
    elif b.get("gbp"):
        info["rrp_pln"] = b["gbp"] * rates.get("GBP", 5.0)
        info["rrp_src"] = f"Brickset UK {b['gbp']:.2f} £"
    if b.get("pieces") and deal.get("price_pln"):
        info["lines"].append(f"🧮 {deal['price_pln'] / b['pieces'] * 100:.0f} gr za klocek")
    ex = _date(b.get("exit"))
    if ex:
        now = datetime.now(timezone.utc)
        if ex.tzinfo is None:
            ex = ex.replace(tzinfo=timezone.utc)
        months = (ex.year - now.year) * 12 + ex.month - now.month
        if ex <= now:
            info["retiring"] = True
            info["lines"].append(f"⏳ Wycofany z produkcji ({ex:%m.%Y}) – ceny na rynku zwykle rosną")
        elif months <= lc.get("retiring_months", 9):
            info["retiring"] = True
            info["lines"].append(f"🔜 Wycofanie planowane ~{ex:%m.%Y} – dobry do odłożenia")
    return info


def status_lines(state, cfg):
    c = state.get("brickset_calls") or {}
    if not os.environ.get("BRICKSET_API_KEY"):
        return ["Brickset: brak klucza BRICKSET_API_KEY – bez ceny katalogowej i dat wycofania"]
    return [f"Brickset: zapytań dziś {c.get('n', 0)}, błędów {c.get('err', 0)}" + (f" ({c.get('last')})" if c.get("err") else "")]
