#!/usr/bin/env python3
"""Perełki – skaner okazji pod resell na OLX/Vinted. Kategoria (LEGO albo elektronika) z config.json → "category".

Jedno przejście:
  1. Nowe wpisy z portali okazji (RSS Pepper / mydealz …) + opcjonalnie przecenione produkty ze sklepów (shops.json).
  2. Rozpoznanie produktu: LEGO po numerze zestawu, elektronika po modelu z katalogu (config.json → catalog).
  3. Cena katalogowa / wycofanie z produkcji (LEGO: Brickset), historia cen widziana przez skaner.
  4. Wycena odsprzedaży z OLX i Vinted – tylko ogłoszenia tego samego produktu, najpierw nowe/zafoliowane.
  5. Zysk po dostawie i kosztach sprzedaży → alert na Telegram (osobny bot/czat dla każdej kategorii).
"""
import argparse
import html
import importlib
import os
import sys
import time
from datetime import datetime, timezone

import ai as ai_mod
import core
from core import fold, now_ts, today, notify

ROOT = core.ROOT


def load_cfg():
    return core.load_json(ROOT / "config.json", {})


def load_state(path):
    st = core.load_json(path, {})
    if not st.get("reset_v1"):          # jednorazowo: alerty z czasu bez TELEGRAM_CHAT_ID nie dotarły – ocenić je jeszcze raz
        for k in ("seen", "sent", "alog"):
            st.pop(k, None)
        st["reset_v1"] = True
    for k, v in (("seen", {}), ("sent", {}), ("hist", {}), ("alog", {}), ("daily", {}), ("shops", {}), ("near", [])):
        st.setdefault(k, v)
    return st


# ----------------------------------------------------------------------------- zbieranie okazji
def collect(cfg, state, rates, full, ts, stats):
    deals = []
    for feed in cfg.get("feeds", []):
        if feed.get("full_only") and not full:
            continue
        items = core.fetch_feed(feed)
        if items is None:
            stats["feeds_fail"].append(feed["name"])
            continue
        stats["feeds_ok"] += 1
        for it in items:
            if not it["link"] or it["link"] in state["seen"]:
                continue
            state["seen"][it["link"]] = ts
            d = core.rss_deal(it, feed, rates, cfg)
            bad = core.word_re(feed.get("exclude", []))
            if bad and bad.search(core.fold(f"{d['title']} {d['shop']} {d['desc'][:200]}")):
                continue                                   # np. promocja tylko w sklepie stacjonarnym w DE
            deals.append(d)
    if full:
        shops = core.load_json(ROOT / "shops.json", [])
        res = core.parallel_map(lambda s: core.shop_products(s, cfg.get("shop_max_pages", 4)), shops, workers=6)
        for shop, products in zip(shops, res):
            info = state["shops"].setdefault(shop["domain"], {"fails": 0})
            if products is None:
                info["fails"] += 1
                continue
            info["fails"], info["count"] = 0, len(products)
            for p in products:
                d = core.shop_deal(p, shop, rates)
                last = state.setdefault("shop_last", {}).get(d["key"])
                state["shop_last"][d["key"]] = [round(d["price_pln"], 2), ts]
                if last and d["price_pln"] >= last[0] * 0.97:
                    continue                                   # cena się nie zmieniła – już oceniane
                drop = last and d["price_pln"] <= last[0] * (1 - cfg.get("shop_drop", 0.3))
                if drop or (d["pct"] or 0) >= cfg.get("shop_min_pct", 30):
                    if drop:
                        d["signals"] = [f"spadek ceny z {last[0]:.0f} zł"]
                    deals.append(d)
    return deals


# ----------------------------------------------------------------------------- ocena
def evaluate(deal, product, cat, comps, cfg, state, rates, funnel, ai=None):
    """Słownik alertu albo None."""
    price = deal["price_pln"]
    if price is None:
        funnel["bez_ceny"] = funnel.get("bez_ceny", 0) + 1
        return None
    if not deal["is_err"] and not (cfg["min_price_pln"] <= price <= cfg["max_price_pln"]):
        funnel["poza_przedzialem_cen"] = funnel.get("poza_przedzialem_cen", 0) + 1
        return None
    sent = state["sent"].get(product["key"])
    if sent and now_ts() - sent["ts"] < cfg.get("resend_days", 10) * 86400 and price >= sent["price"] * 0.95:
        funnel["juz_wyslane"] = funnel.get("juz_wyslane", 0) + 1
        return None
    ship = 0 if deal["free_ship"] else cfg["ship_pln"].get(deal["region"], cfg["ship_pln"].get("EU", 30))
    landed = price + ship
    info = cat.enrich(product, deal, cfg, state, rates) or {}
    rrp = info.get("rrp_pln") or deal.get("was_pln")
    rrp_src = info.get("rrp_src") or ("ze sklepu" if deal.get("was_pln") else None)
    disc = 1 - price / rrp if rrp and rrp > price else (deal["pct"] / 100 if deal.get("pct") else 0)
    est = comps.estimate(product)
    worth = not rrp or price <= rrp * cfg.get("ai", {}).get("max_price_to_rrp", 0.85)   # bez rabatu szkoda zapytania
    if (est is None or est.get("sale") is None) and ai is not None and ai.enabled and worth:
        if ai._budget():
            got = ai.value(product, price, cfg, rrp)       # OLX/Vinted nie odpowiedziały – AI z wyszukiwarką Google
            if got is not None:
                est = got
        elif not ai.dead and deal["kind"] == "rss":
            deal["_retry"] = True                          # skończył się budżet AI w tym skanie – oceń w następnym
    sale = est["sale"] if est else None
    profit = roi = None
    if sale:
        net = sale * (1 - cfg.get("sale_fee_pct", 0)) - cfg.get("sale_cost_pln", 3)
        profit, roi = net - landed, (net - landed) / landed
    hist = state["hist"].get(product["key"])
    a = {**deal, "product": product, "info": info, "ship": ship, "landed": landed, "rrp": rrp, "rrp_src": rrp_src,
         "disc": disc, "est": est, "sale": sale, "profit": profit, "roi": roi,
         "hist_min": hist["min"] if hist else None, "hist_ts": hist["ts"] if hist else None}
    t = cfg["thresholds"]
    mp, mr = t["min_profit_pln"], t["min_roi"]
    if info.get("retiring"):                                # wycofywane zestawy: zysk rośnie z czasem, niższy próg
        mp, mr = mp * t.get("retiring_factor", 0.7), mr * t.get("retiring_factor", 0.7)
    if deal["is_err"]:
        a["kind_alert"] = "error"
    elif profit is not None and profit >= mp and roi >= mr:
        a["kind_alert"] = "deal"
    elif sale is None and disc >= t.get("nocomp_min_discount", 0.45) and (info.get("retiring") or not t.get("nocomp_only_retiring")):
        a["kind_alert"] = "nocomp"                         # brak wyceny automatycznej: próg opłacalności do sprawdzenia w 5 s
        need = max(landed + mp, landed * (1 + mr)) + cfg.get("sale_cost_pln", 3)
        a["breakeven"], a["target_profit"] = need / (1 - cfg.get("sale_fee_pct", 0)), mp
    else:
        key = "zysk_za_maly" if sale else "bez_wyceny"
        funnel[key] = funnel.get(key, 0) + 1
        if profit is not None:
            funnel.setdefault("_near", []).append((round(profit), product["name"][:50], round(price)))
        return None
    a["loud"] = a["kind_alert"] == "error" or (profit is not None and profit >= t.get("loud_profit_pln", 100))
    return a


def record_price(state, product, price, ts):
    h = state["hist"].get(product["key"])
    if h is None or price < h["min"] or ts - h["ts"] > 120 * 86400:
        state["hist"][product["key"]] = {"min": round(price, 2), "ts": ts, "name": product["name"][:60]}


# ----------------------------------------------------------------------------- wiadomość
def _ago(ts):
    d = (now_ts() - ts) // 86400
    return "dziś" if d < 1 else f"{d} dni temu"


def format_alert(a, cat):
    e = html.escape
    p = a["product"]
    head = {"error": "🚨 <b>MOŻLIWY BŁĄD CENOWY</b>", "nocomp": "🎯 <b>Do sprawdzenia (5 s)</b>"}.get(
        a["kind_alert"], "🔥 <b>Mocna perełka</b>" if a["loud"] else "💎 <b>Perełka</b>")
    lines = [f"{cat.EMOJI} {head}", f"<b>{e(a['info'].get('name') or p['name'])}</b>"]
    if fold(a["title"])[:40] not in fold(a['info'].get('name') or p['name']):
        lines.append(f"<i>{e(a['title'][:110])}</i>")
    src = f"🏪 {e(a['shop'])}" + (f" · {e(a['src'])}" if a["src"] != a["shop"] else "")
    if a.get("temp") is not None:
        src += f" · 🌡 {a['temp']}°"
    lines.append(src)
    price = f"💰 <b>{a['price_pln']:.0f} zł</b>" + (" + darmowa dostawa" if a["free_ship"] else f" + ~{a['ship']:.0f} zł dostawa")
    if a.get("code"):
        price += f" · kod: <code>{e(a['code'])}</code>"
    lines.append(price)
    if a.get("rrp"):
        lines.append(f"🏷 Katalogowa {a['rrp']:.0f} zł ({e(a['rrp_src'] or '')}) → <b>−{a['disc'] * 100:.0f}%</b>")
    est = a.get("est")
    if a.get("sale"):
        kind = "nowe" if est["new"] else "używane"
        shop = f", sklep od {est['shop_min']:.0f} zł" if est.get("shop_min") else ""
        lines.append(f"📈 {est['src']} ({kind}, {est['n']} ofert{shop}): sprzedasz za ~{a['sale']:.0f} zł → "
                     f"zysk <b>{a['profit']:.0f} zł</b> (ROI {a['roi'] * 100:.0f}%)")
        if est.get("src") == "AI+Google":
            info = [x for x in (f"popyt {est['demand']}" if est.get("demand") else None,
                                f"pewność {est['conf']:.0%}" if est.get("conf") else None) if x]
            if est.get("notes"):
                info.append(str(est["notes"])[:120])
            if info:
                lines.append("🧠 " + e(" · ".join(info)))
            if est.get("sources"):
                lines.append("📚 " + e(", ".join(str(x)[:30] for x in est["sources"][:3])))
    elif a.get("breakeven"):
        lines.append(f"🎯 Kupuj, jeśli najtańsze <b>nowe</b> na OLX/Vinted są ≥ <b>{a['breakeven']:.0f} zł</b> "
                     f"(wtedy zysk ≥ {a['target_profit']:.0f} zł) – przyciski niżej pokazują je od najtańszych")
    else:
        lines.append("⚠️ Brak wyceny z OLX/Vinted – sprawdź ręcznie")
    lines += [e(x) for x in a["info"].get("lines", [])]
    if a.get("hist_min"):
        if a["price_pln"] < a["hist_min"] - 1:
            lines.append(f"📉 Najniższa cena, jaką widział skaner (poprzednio {a['hist_min']:.0f} zł, {_ago(a['hist_ts'])})")
        else:
            lines.append(f"📉 Widziane już za {a['hist_min']:.0f} zł ({_ago(a['hist_ts'])})")
    for s in a.get("signals") or []:
        lines.append("❗ " + e(s))
    return "\n".join(lines)


def buttons_for(a, aid, feedback):
    q = a["product"]["query"]
    rows = [[("🛒 Otwórz okazję", a["url"])],
            [("🔎 OLX: nowe od najtańszych", core.olx_url(q, True)), ("🔎 Vinted: nowe", core.vinted_url(q, True))]]
    if feedback:
        rows.append(core.feedback_buttons(aid))
    return rows


def format_general(d, cat):
    e = html.escape
    info = [x for x in (f"~{d['price_pln']:.0f} zł" if d["price_pln"] else None, f"🌡 {d['temp']}°" if d["temp"] is not None else None,
                        f"−{d['pct']}%" if d["pct"] else None, f"kod: <code>{e(d['code'])}</code>" if d["code"] else None) if x]
    head = "🚨 <b>MOŻLIWY BŁĄD CENOWY</b>" if d["is_err"] else "📢 <b>Promocja</b>"
    return f"{cat.EMOJI} {head} · {e(d['src'])}\n<b>{e(d['title'][:160])}</b>" + ("\n" + " · ".join(info) if info else "")


# ----------------------------------------------------------------------------- przebieg
def run(args, full=True):
    cfg = load_cfg()
    cat = importlib.import_module(cfg["category"])
    state = load_state(args.state)
    rates = core.get_rates(cfg, state)
    ts = now_ts()
    dry = args.dry_run
    feedback = os.environ.get("FEEDBACK", "1") == "1"
    if not dry and os.environ.get("TELEGRAM_BOT_TOKEN") and not os.environ.get("TELEGRAM_CHAT_ID"):
        for cid, who in core.answer_chat_ids(state):       # jeszcze bez chat_id: bot odpisuje go na Telegramie
            print(f"chat_id: {cid} | {who}")
    if not dry and not (os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")):
        print("Brak TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID – nie skanuję, żeby okazje nie przepadły bez wysłania.")
        if not args.no_save:
            core.save_json(args.state, state)
        return {"alerts": [], "general": [], "sent": 0, "state": state, "funnel": {}}
    want_report = False
    if feedback and not dry and os.environ.get("TELEGRAM_CHAT_ID"):
        want_report = core.poll_feedback(state)[1]
    comps = core.Comps(cfg, state, None if full else cfg["comps"].get("light_lookups", 12))
    ai = ai_mod.Gemini(cfg, state)
    stats = {"feeds_ok": 0, "feeds_fail": []}
    deals = collect(cfg, state, rates, full, ts, stats)
    funnel = {"nowe_wpisy": len(deals)}
    alerts, general = [], []
    deals.sort(key=lambda d: (not d["is_err"], -(d["pct"] or 0), -(d["temp"] or 0)))
    for d in deals:
        product = cat.match(d, cfg)
        if not product and ai.enabled and hasattr(cat, "ai_candidate") and cat.ai_candidate(d, cfg):
            found = ai.identify(d["title"], d["price_pln"])  # model spoza katalogu – rozpoznaje AI
            product = cat.product_from_ai(found, cfg) if found else None
            if product:
                funnel["rozpoznane_przez_ai"] = funnel.get("rozpoznane_przez_ai", 0) + 1
        if not product:
            if cat.is_general(d, cfg):
                general.append(d)
            continue
        funnel["rozpoznane"] = funnel.get("rozpoznane", 0) + 1
        a = evaluate(d, product, cat, comps, cfg, state, rates, funnel, ai)
        if d.get("_retry"):
            state["seen"].pop(d["key"], None)
        if d["price_pln"]:
            record_price(state, product, d["price_pln"], ts)
        if a:
            alerts.append(a)
    near = sorted(funnel.pop("_near", []), reverse=True)[:5]
    alerts.sort(key=lambda a: (a["kind_alert"] != "error", -(a["profit"] or 0)))
    sent = 0
    for a in alerts[:cfg.get("max_alerts_per_run", 12)]:
        aid = core.alert_id(a["key"])
        if notify(format_alert(a, cat), photo=a["info"].get("image") or a.get("image"), buttons=buttons_for(a, aid, feedback),
                  dry=dry, silent=not a["loud"]):
            state["sent"][a["product"]["key"]] = {"price": a["price_pln"], "ts": ts}
            state["alog"][aid] = {"ts": ts, "name": a["product"]["name"][:60], "price": round(a["price_pln"]),
                                  "profit": round(a["profit"]) if a["profit"] is not None else None, "fb": None}
            sent += 1
    for d in general[:cfg.get("max_general_per_run", 4)]:
        if notify(format_general(d, cat), buttons=[[("🔗 Otwórz", d["url"])]], dry=dry, silent=not d["is_err"]):
            sent += 1
    print(f"[{'pełny' if full else 'lekki'}] Lejek:", ", ".join(f"{k}={v}" for k, v in funnel.items()),
          f"| alerty: {sent} | wycena: {comps.status_text()}")
    if near:
        print("Prawie (zysk, produkt, cena):", near)

    # sprzątanie i raport dzienny
    state["seen"] = {k: v for k, v in state["seen"].items() if ts - v < 14 * 86400}
    state["sent"] = {k: v for k, v in state["sent"].items() if ts - v["ts"] < 30 * 86400}
    state["alog"] = {k: v for k, v in state["alog"].items() if ts - v["ts"] < 30 * 86400}
    state["ccache"] = {k: v for k, v in state.get("ccache", {}).items() if ts - v["ts"] < 7 * 86400}
    state["shop_last"] = {k: v for k, v in state.get("shop_last", {}).items() if ts - v[1] < 30 * 86400}
    dd = state["daily"]
    dd["alerts"] = dd.get("alerts", 0) + sent
    dd["scans"] = dd.get("scans", 0) + 1
    for k, v in funnel.items():
        dd[k] = dd.get(k, 0) + v
    if near:
        state["near"] = (near + state["near"])[:5]
    day = today()
    if not args.no_summary and (want_report or (full and not state.get("first_report"))):
        title = "raport na żądanie" if want_report else "pierwszy raport po starcie"
        notify(daily_report(cfg, cat, state, stats, comps, title), dry=dry, silent=True)
        if not state.get("first_report"):
            state["last_summary"] = day                    # dzienny przyjdzie dopiero jutro rano
        state["first_report"] = ts                         # na żądanie / start: liczniki dnia zostają
    elif full and state.get("last_summary") != day and datetime.now(timezone.utc).hour >= 6 and not args.no_summary:
        notify(daily_report(cfg, cat, state, stats, comps), dry=dry, silent=True)
        state["last_summary"] = day
        state["daily"], state["near"] = {}, []
        state["cstats"] = {}
    if not args.no_save:
        core.save_json(args.state, state)
    return {"alerts": alerts, "general": general, "sent": sent, "state": state, "funnel": funnel}


def daily_report(cfg, cat, state, stats, comps, title="raport dzienny"):
    d = state["daily"]
    recs = list(state["alog"].values())
    up, down = sum(r.get("fb") == "+" for r in recs), sum(r.get("fb") == "-" for r in recs)
    lines = [f"📊 <b>{html.escape(cat.NAME)} – {title}</b>",
             f"Skanów: {d.get('scans', 0)}, nowych wpisów: {d.get('nowe_wpisy', 0)}, rozpoznanych produktów: {d.get('rozpoznane', 0)}"
             + (f" (w tym przez AI: {d['rozpoznane_przez_ai']})" if d.get("rozpoznane_przez_ai") else "") + ", "
             f"alertów: {d.get('alerts', 0)}",
             f"Odpadło: zysk za mały {d.get('zysk_za_maly', 0)}, bez wyceny {d.get('bez_wyceny', 0)}, "
             f"poza przedziałem {cfg['min_price_pln']}–{cfg['max_price_pln']} zł {d.get('poza_przedzialem_cen', 0)}, "
             f"już wysłane {d.get('juz_wyslane', 0)}",
             f"Źródła okazji ok: {stats['feeds_ok']}/{len(cfg.get('feeds', []))}"
             + (f" (nie działa: {', '.join(stats['feeds_fail'])})" if stats["feeds_fail"] else ""),
             f"Wycena: {comps.status_text()}", ai_mod.Gemini(cfg, state).status_text()]
    lines += cat.status_lines(state, cfg)
    if up + down:
        lines.append(f"Oceny (30 dni): 👍 {up} / 👎 {down} – trafność {up / (up + down) * 100:.0f}%")
    if state.get("near"):
        lines.append("🔎 Prawie: " + "; ".join(f"{html.escape(n[1])} za {n[2]} zł (zysk {n[0]} zł)" for n in state["near"][:3]))
    last = sorted(recs, key=lambda r: -r["ts"])[:3]
    if last:
        lines.append("🕑 Ostatnie alerty: " + "; ".join(
            f"{html.escape(r['name'])} za {r['price']} zł" + (f" (zysk {r['profit']} zł)" if r.get("profit") is not None else "")
            for r in last))
    lines.append("ℹ️ Napisz /raport, żeby dostać ten raport w dowolnej chwili (odpowiedź w ciągu ~5 min).")
    bad = [dom for dom, i in state["shops"].items() if i.get("fails", 0) >= 3]
    if bad:
        lines.append("⚠️ Sklepy nie odpowiadają: " + ", ".join(bad[:8]))
    return "\n".join(lines)


def diagnose_ai(cfg):
    """Próbna wycena przez Gemini (pokazuje surową odpowiedź, źródła i wyliczoną cenę sprzedaży)."""
    import json
    print("=== AI ===")
    st = {}
    g = ai_mod.Gemini(dict(cfg, ai=dict(cfg.get("ai", {}), min_gap_s=0)), st)
    if not g.enabled:
        print(g.status_text())
        return
    print("modele dostępne dla klucza:", g.models() if g.discover() else "nie udało się pobrać listy", )
    cat = importlib.import_module(cfg["category"])
    title, price = ("LEGO Technic 42151 Bugatti Bolide za 99 zł", 99.0) if cfg["category"] == "lego" else \
                   ("Głośnik JBL Flip 6 za 299 zł", 299.0)
    d = {"title": title, "desc": "", "kind": "rss", "is_err": False, "temp": None, "pct": None, "price_pln": price}
    product = cat.match(d, cfg)
    data, sources = g.ask(ai_mod.SYSTEM_PRICE, ai_mod.PROMPT_PRICE.format(name=product["name"], query=product["query"],
                                                                         price=price, extra=""))
    print("odpowiedź:", json.dumps(data, ensure_ascii=False))
    print("źródła:", sources[:6])
    print("wycena skanera:", g.estimate(data, sources, price))
    for m, code, msg in getattr(g, "tried", []):
        print(f"  model {m}: {code} {msg}")
    print(g.status_text())


def loop(args):
    start, head, n, last_err = time.time(), core.git_out("rev-parse", "HEAD"), 0, {}
    every = max(1, args.full_every)
    while True:
        t0 = time.time()
        n += 1
        full = (n - 1) % every == 0
        res = None
        try:
            res = run(args, full=full)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            sig = repr(exc)[:120]
            if last_err.get(sig, 0) < time.time() - 3600:
                last_err[sig] = time.time()
                notify(f"⚠️ <b>Błąd skanera</b>: {html.escape(sig)}", dry=args.dry_run, silent=True)
        print(f"Iteracja {n} ({'pełna' if full else 'lekka'}) trwała {time.time() - t0:.0f} s")
        if os.environ.get("GITHUB_ACTIONS") and not args.no_save and (full or (res and res.get("sent"))):
            print("stan zapisany" if core.push_state(args.state) else "UWAGA: nie udało się zapisać stanu")
        if time.time() - start + args.interval * 60 + 180 > args.max_minutes * 60:
            return n
        if core.code_changed(head):
            print("Nowy kod na main – kończę pętlę.")
            return n
        time.sleep(max(60, args.interval * 60 - (time.time() - t0)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default=str(ROOT / "state.json"))
    ap.add_argument("--dry-run", action="store_true", help="nie wysyłaj na Telegram, tylko wypisz")
    ap.add_argument("--no-save", action="store_true")
    ap.add_argument("--no-summary", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=float, default=5)
    ap.add_argument("--full-every", type=int, default=3)
    ap.add_argument("--max-minutes", type=float, default=335)
    ap.add_argument("--get-chat-id", action="store_true")
    ap.add_argument("--test-telegram", action="store_true")
    ap.add_argument("--diagnoza", action="store_true", help="sprawdź, które adresy źródeł działają")
    args = ap.parse_args()
    if args.diagnoza:
        cfg = load_cfg()
        core.diagnose(cfg)
        return diagnose_ai(cfg)
    if args.get_chat_id:
        sys.exit(0 if core.get_chat_id() else 1)
    if args.test_telegram:
        missing = [k for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if not os.environ.get(k)]
        if missing:
            print("Brak sekretów:", ", ".join(missing))
            sys.exit(1)
        cat = importlib.import_module(load_cfg()["category"])
        sys.exit(0 if notify(f"✅ {cat.NAME}: połączenie z Telegramem działa.") else 1)
    if args.loop:
        loop(args)
    else:
        run(args)


if __name__ == "__main__":
    main()
