# Perełki LEGO 🧱

Skaner okazji na zestawy LEGO pod odsprzedaż na OLX/Vinted. Działa za darmo w GitHub Actions (repo publiczne) i wysyła alerty na **osobny czat Telegram**.

## Konfiguracja (ok. 5 min)
1. **Nowy bot**: w Telegramie `@BotFather` → `/newbot` → skopiuj token. Użyj **osobnego bota** dla tego repo
   (nie tego od ciuchów) – wtedy działają przyciski 👍/👎 pod alertami. Jeśli wolisz wspólnego bota, dodaj w repo zmienną
   *Settings → Secrets and variables → Actions → Variables* `FEEDBACK` = `0` (alerty dojdą, ale bez przycisków ocen).
2. **Czat**: napisz cokolwiek do bota (albo stwórz grupę, dodaj bota i napisz w niej `/start`).
3. W repo: **Settings → Secrets and variables → Actions → New repository secret** – wpisz `TELEGRAM_BOT_TOKEN`.
   Potem **Actions → Skan okazji → Run workflow → tryb: pokaz_chat_id** – **bot odpisze Ci na Telegramie Twój `chat_id`**
   (jest też w logu kroku „Pokaż chat_id"; dla grupy jest ujemny, np. `-1001234567890`). Działający skan robi to samo co ~5 min,
   dopóki chat_id nie jest ustawiony. Wpisz go jako sekret `TELEGRAM_CHAT_ID`.
   Jeśli bot nic nie odpisuje: napisz do niego jeszcze raz `/start` i sprawdź, czy to **nie jest ten sam bot co w innym skanerze**.
4. **Run workflow → tryb: test_telegram** – powinna przyjść wiadomość testowa.
5. **Run workflow → tryb: skan** (albo poczekaj na harmonogram). Od teraz działa samo.

### Klucz Brickset (zalecany, darmowy)
Zarejestruj się na brickset.com → *Account → API key* (klucz przychodzi mailem). Wpisz go jako sekret `BRICKSET_API_KEY`.
Daje: nazwę i zdjęcie zestawu, **cenę katalogową** (LEGO.com DE w € przeliczoną na zł), liczbę elementów i **datę wycofania z produkcji**.
Bez klucza skaner działa, ale cenę katalogową bierze tylko z treści okazji („było …"). Limit: 80 zapytań dziennie, wynik pamiętany 30 dni.

## Wycena z OLX/Vinted – skan z Twojego komputera (zalecane)
OLX i Vinted blokują serwery GitHuba (adresy centrów danych), więc na `ubuntu-latest` alerty przychodzą jako 🧪 *bez wyceny*.
Z domowego łącza działają normalnie. GitHub pozwala uruchamiać workflow na własnym komputerze (*self-hosted runner*, za darmo):

1. Komputer, który może chodzić stale (PC, stary laptop, Raspberry Pi). Na Windows zainstaluj **Git for Windows** (daje `bash`).
2. W repo: **Settings → Actions → Runners → New self-hosted runner** → wybierz system i wykonaj po kolei pokazane polecenia
   (pobranie, `config` z tokenem). Na Windows przy pytaniu *run as service* odpowiedz **Y** – runner wstanie sam po restarcie.
   Na Linux/Raspberry Pi po `config.sh` uruchom `sudo ./svc.sh install && sudo ./svc.sh start`.
3. W repo: **Settings → Secrets and variables → Actions → Variables → New repository variable**: `RUNNER` = `self-hosted`.
4. **Actions → Skan okazji → Run workflow → tryb: diagnoza** – w logu przy „Wycena" powinny być liczby ogłoszeń zamiast „BŁĄD".

Runner rejestruje się osobno dla każdego repo (dwa repo = dwa runnery, mogą być na tym samym komputerze w osobnych folderach).
Gdy komputer jest wyłączony, skany czekają w kolejce. Żeby wrócić na serwery GitHuba (bez wyceny), usuń zmienną `RUNNER`.
Workflow uruchamia się tylko z harmonogramu i ręcznie (nie z pull requestów), więc obcy kod nie trafi na Twój komputer.

## Jak szuka (LEGO)
1. **Źródła okazji** (`feeds` w `config.json`): Pepper – wszystkie nowe i gorące okazje (co 5 min, więc nic nie ucieka; błędy cenowe wyłapywane po słowach-kluczach),
   oraz mydealz LEGO (Amazon.de i inne sklepy z DE często wysyłają do PL; doliczana jest dostawa z UE ~35 zł).
   Opcjonalnie sklepy na Shopify/WooCommerce w `shops.json` (np. `[{"domain": "sklep.pl", "currency": "PLN"}]`, dla Woo dodaj `"type": "woo"`).
2. **Rozpoznanie zestawu po numerze** (np. 42151, 75367, 10316) – to identyfikator 1:1, więc wycena jest dokładna.
   Odrzucane: klocki „kompatybilne", Cobi/Cada/Mould King, oświetlenie LED, gadżety z logo LEGO (kubki, książki, breloki).
   Promocje bez jednego numeru („1+1", „druga sztuka −50%", ≥40% albo ≥300°) przychodzą jako krótkie 📢 info.
3. **Cena katalogowa i wycofanie** – Brickset. Zestawy wycofane lub wycofywane w ciągu 9 mies. mają niższy próg zysku (×0,7) – można je przetrzymać, bo drożeją.
4. **Wycena odsprzedaży** – OLX (API) + Vinted: tylko ogłoszenia z **tym samym numerem zestawu**, bez „bez figurek", „niekompletny",
   „instrukcja", „kupię", podróbek itp. Najpierw **nowe** (≥3 oferty); gdy ich brak – wszystkie ×0,75 (używane LEGO jest tańsze).
   Cena sprzedaży = 40. percentyl ×0,92 (ostrożnie: chcesz sprzedać szybko, a nie czekać na najdroższego kupca).
5. **Zysk** = sprzedaż − 3% prowizji − 3 zł pakowanie − (cena + dostawa). Alert, gdy zysk ≥ 30 zł i ROI ≥ 20%. 🔴 Głośny przy zysku ≥ 80 zł albo błędzie cenowym.
6. **Historia cen** – skaner pamięta najniższą cenę danego zestawu, jaką widział (120 dni) i pisze, czy to nowy dołek.

## Alert
Nazwa, sklep i źródło (🌡 temperatura z Pepper), 💰 cena + dostawa i kod rabatowy, 🏷 cena katalogowa i realny rabat,
📈 za ile realnie sprzedasz (ile ofert, nowe czy mieszane) → zysk i ROI, 📉 historia ceny, przyciski: okazja, OLX, Vinted, 👍/👎.
🧪 *Okazja bez wyceny* = za mało ofert na OLX/Vinted, ale rabat ≥45% – sprawdź ręcznie.

Zaraz po pierwszym skanie przychodzi pierwszy raport, potem codziennie rano raport dzienny, a w dowolnej chwili możesz napisać w czacie **/raport** (odpowiedź w ciągu ~5 min). Raport: ile wpisów, ile rozpoznanych, co odpadło i dlaczego, czy działają źródła i wycena, trafność wg 👍/👎.

## Strojenie (`config.json`)
- `min_price_pln` / `max_price_pln` – przedział cen zakupu (domyślnie 40–200 zł; błędy cenowe przechodzą zawsze),
- `thresholds` – minimalny zysk, ROI, próg głośnego alertu, próg „bez wyceny",
- `ship_pln` – zakładany koszt dostawy (PL / UE), `sale_fee_pct`, `sale_cost_pln` – koszty sprzedaży,
- `comps` – liczba wycen na skan, ile ofert potrzeba, percentyl, haircut, słowa wykluczające ogłoszenia,
- `feeds` – kanały RSS (`full_only: true` = tylko co 15 min).

## Testy
`python -I -m unittest discover -s tests -t tests`

## Uwaga prawna
Regularne kupowanie w celu odsprzedaży to handel: do limitu przychodu działalność nierejestrowana (z ewidencją), powyżej – firma.
Vinted i OLX raportują do skarbówki sprzedawców z ≥30 transakcjami lub ≥2000 € rocznie (DAC7).

