# pokemon-radar-bot

Modułowy, w 100% darmowy bot w Pythonie monitorujący 24/7:
1. **🖨️ REPRINT / DODRUK / ALOKACJA** — świeże newsy (max 48h) o dodrukach, nowych falach alokacji (`wave 2`, `wave 3`, `restock wave`) i wznowieniach setów Pokémon TCG (wyróżnienie 🔥 dla setów z `priority_sets`).
2. **📰 ZAPOWIEDŹ NOWEGO SETU / PRODUKTU** — świeże zapowiedzi nowych setów, ETB, Ultra-Premium Collection i **💎 ekskluzywów Pokémon Center**.
3. **🆕 NOWY PRODUKT / PRE-ORDER** oraz **👀 PRE-DROP (CHWILOWO BRAK)** — nowe produkty sealed o potencjale inwestycyjnym (Booster Box, Display, ETB, Pokémon Center ETB, UPC, SPC, Booster Bundle, Case) w otwartych sklepach TCG z **PL, EU i UK**.
4. **♻️ RESTOCK** — powrót na stan (`available: False → True`) produktu sealed z listy `priority_sets` lub wydania **Pokémon Center Exclusive**.

Powiadomienia trafiają natychmiast na **Telegram** (HTML) oraz opcjonalnie na **ntfy.sh** (JSON).

---

## Architektura projektu

- `config.json` — cała konfiguracja w jednym miejscu (źródła RSS, sklepy Shopify PL/EU/UK, słowa kluczowe, priorytetowe sety, przełączniki języków `EN`/`JP` i kanałów powiadomień).
- `pl_shops.json` — lista zweryfikowanych polskich sklepów TCG na innych silnikach (**WooCommerce Store API, WooCommerce HTML, Shoper V2, Shoper Classic, IdoSell, PrestaShop, Sky-Shop**).
- `sources_rss.py` — równoległe pobieranie i parsowanie kanałów RSS 2.0 / Atom (z odcinaniem nazwy wydawcy po ostatnim ` - ` w Google News RSS oraz obsługą `ETag / If-None-Match`).
- `sources_shopify.py` — równoległe pobieranie `/products.json?limit=50` ze zweryfikowanych sklepów Shopify (PL, EU, UK) bez blokad anty-botowych, z cache `ETag / 304`.
- `sources_pl_shops.py` — równoległe pobieranie z polskich sklepów multi-engine (WooCommerce API/HTML, Shoper V2/Classic, IdoSell, PrestaShop, Sky-Shop).
- `sources_cardmarket.py` — oficjalny katalog i przewodnik cenowy **Cardmarket S3 JSON** (cache 6h) z porównaniem do `trend`, dedykowanym radarem dołków cenowych **💎 angielskich Pokémon Center ETB** po premierze oraz bezpośrednim linkiem z filtrem języka `?language=1` (EN) / `?language=7` (JP).
- `ai_analyst.py` — darmowy analityk inwestycyjny **Google Gemini API** (oparty o twarde dane ze 171 sklepów, historii cen i Cardmarket + wyszukiwarkę Google).
- `analyzer.py` — filtrowanie wyłącznie produktów **sealed** o najwyższym potencjale (wykluczenie singli, graded, akcesoriów, blasterów/tinów, Rip & Ship, spamu z USA/Amazon/Walmart, TCG Pocket i niechcianych języków), priorytet VIP **💎 Pokémon Center Exclusive**, rygorystyczny filtr świeżości newsów (`rss_max_age_hours`: 48h na każdym przebiegu), deduplikacja podobnych tytułów newsów oraz automatyczny cichy baseline dla każdego nowo dodanego sklepu (`known_stores`).
- `notifier.py` — formatowanie i wysyłka alertów HTML na Telegram oraz JSON na ntfy.sh + jednorazowy alert awaryjny po 3 kolejnych całkowicie nieudanych przebiegach.
- `storage.py` — atomowa obsługa pliku `state.json`.
- `main.py` — CLI (`--dry-run`, `--test-notify`, `--watch --interval 60`).
- `.github/workflows/monitor.yml` — darmowe uruchamianie 24/7 co 10 minut na publicznym repozytorium GitHub Actions z automatycznym zapisem `state.json`.

---

## Szybki start lokalnie (Windows PowerShell)

```powershell
# 1. Utwórz środowisko wirtualne i zainstaluj zależności
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt

# 2. Skopiuj .env.example do .env i wpisz swoje dane Telegrama
Copy-Item .env.example .env

# 3. Test na żywo (bez wysyłania alertów i bez zapisu state.json)
.\.venv\Scripts\python main.py --dry-run

# 4. Test powiadomienia na Telegram
.\.venv\Scripts\python main.py --test-notify

# 5. Tryb lokalny "snajperski" (co 60 s z cache ETag/304)
.\.venv\Scripts\python main.py --watch --interval 60

# 6. Lokalna wyszukiwarka na żądanie (171 sklepów PL/EU/UK, nie zmienia state.json)
.\.venv\Scripts\python main.py --search "pokemon center"
.\.venv\Scripts\python main.py --search "destined rivals etb" --ai
.\.venv\Scripts\python main.py --test-ai
# ...albo po prostu kliknij dwukrotnie plik szukaj.bat w folderze projektu!
```

> **Czy mogę użyć starego pliku `.env` z Telegramem?**  
> Tak. Bot automatycznie odczytuje `TELEGRAM_BOT_TOKEN` (oraz alternatywne nazwy `TG_BOT_TOKEN` / `BOT_TOKEN`) i `TELEGRAM_CHAT_ID` (oraz `TG_CHAT_ID` / `CHAT_ID`).

---

## Darmowe działanie 24/7 na GitHub Actions

1. Utwórz **publiczne** repozytorium na GitHubie i wypchnij kod (plik `.env` jest chroniony przez `.gitignore`).
2. Wejdź w **Settings → Secrets and variables → Actions** i dodaj:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
   - opcjonalnie: `NTFY_TOPIC`, `NTFY_SERVER`, `NTFY_TOKEN`
3. Wejdź w **Settings → Actions → General → Workflow permissions** i zaznacz **Read and write permissions** (wymagane, aby bot zapisywał `state.json` w repozytorium).
4. Workflow `Pokemon Radar Bot 24/7` uruchomi się automatycznie co 10 minut. Możesz go też odpalić ręcznie w zakładce **Actions → Run workflow**.
   - Pierwszy przebieg jest **cichy** (`silent_first_run: true`) — zapisuje aktualny stan jako bazę bez spamowania.

---

## Dostosowanie konfiguracji (`config.json`)

- **Wyłączenie japońskich produktów:** ustaw `"JP": false` w sekcji `"languages_enabled"`.
- **Dodanie nowych setów priorytetowych:** dopisz nazwę do tablicy `"priority_sets"` (np. `"Ascended Heroes"`). Dodatkowo bot sam wykrywa „gorące” nowe sety:
  - `"auto_hot_oos_store_threshold": 3` — jeśli dany produkt sealed jest wyprzedany (`BRAK`) w co najmniej 3 sklepach naraz, bot automatycznie pilnuje jego `♻️ RESTOCK`.
  - `"auto_restock_fresh_days": 90` — dla świeżych produktów dodanych po baseline bot automatycznie pilnuje restocków przez 90 dni.
  - `"restock_cooldown_hours": 12` — blokada spamu przy wahaniach stanu magazynowego w tym samym sklepie.
- **Strażnik cen (zero gonienia droższych ofert):**
  - `"price_guard_enabled": true` — porównuje każdą ofertę ze wszystkimi innymi dostępnymi sklepami oraz z najniższą historyczną ceną w `state.json` (`price_history`). Jeśli produkt jest droższy, bot **nie wysyła powiadomienia**.
  - `"min_valid_sealed_price_pln": 80.0` — ignoruje placeholdery typu `0.00 EUR` / `1.00 PLN`, żeby nie psuły historii cen.
  - `"price_drop_min_pct": 5.0` — wysyła alert **`📉 NOWY DOŁEK CENOWY`**, gdy produkt S-tier / PC / gorący spadnie min. 5% poniżej dotychczasowego minimum.
- **Włączenie ntfy.sh:** ustaw `"ntfy_enabled": true` w `"notifications"` i uzupełnij `NTFY_TOPIC` w `.env` lub GitHub Secrets.
- **Szybkość i równoległość:** parametry `"shopify_max_workers"`, `"rss_max_workers"` oraz `"news_similarity_threshold"` (deduplikacja newsów).
