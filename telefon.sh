#!/data/data/com.termux/files/usr/bin/bash
# Skan z telefonu z Androidem (Termux) – z domowego/komórkowego internetu OLX i Vinted działają, więc jest pełna wycena.
# Sekrety w pliku telefon.env (nie trafia do repo):
#   export TELEGRAM_BOT_TOKEN=...
#   export TELEGRAM_CHAT_ID=...
#   export BRICKSET_API_KEY=...      # tylko LEGO
cd "$(dirname "$0")" || exit 1
termux-wake-lock 2>/dev/null          # telefon nie usypia skanera
. ./telefon.env
while true; do
  git pull -q 2>/dev/null             # nowa wersja z GitHuba wchodzi sama
  python skaner.py --loop --interval 5 --full-every 3 --max-minutes 720
  sleep 30
done
