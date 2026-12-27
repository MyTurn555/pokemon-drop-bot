"""Silnik filtrowania, kategoryzacji, wykrywania języka/setów i anty-spamu."""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sources_rss import NewsItem, RssFetchResult
from sources_shopify import ShopifyFetchResult, ShopifyProduct
from storage import utc_now_iso

# Stałe typów alertów
ALERT_REPRINT = "reprint"
ALERT_NEW_PRODUCT_NEWS = "new_product_news"
ALERT_NEW_STORE_PRODUCT = "new_product"
ALERT_PREDROP = "predrop"
ALERT_RESTOCK = "restock"
ALERT_PRICE_DROP = "price_drop"
ALERT_CM_PC_ETB_NEW = "cm_pc_etb_new"
ALERT_CM_PC_ETB_LISTED = "cm_pc_etb_listed"
ALERT_CM_PC_ETB_DIP = "cm_pc_etb_dip"

ALERT_BADGES = {
    ALERT_REPRINT: "🖨️ REPRINT / DODRUK / ALOKACJA",
    ALERT_NEW_PRODUCT_NEWS: "📰 ZAPOWIEDŹ NOWEGO SETU / PRODUKTU",
    ALERT_NEW_STORE_PRODUCT: "🆕 NOWY PRODUKT / PRE-ORDER",
    ALERT_PREDROP: "👀 PRE-DROP (CHWILOWO BRAK)",
    ALERT_RESTOCK: "♻️ RESTOCK",
    ALERT_PRICE_DROP: "📉 NOWY DOŁEK CENOWY",
    ALERT_CM_PC_ETB_NEW: "💎🆕 NOWE PC ETB (EN) NA CARDMARKET",
    ALERT_CM_PC_ETB_LISTED: "💎🚀 PIERWSZE OFERTY PC ETB (EN) NA CARDMARKET",
    ALERT_CM_PC_ETB_DIP: "💎📉 DOŁEK PC ETB (EN) NA CARDMARKET",
}

ALERT_SORT_ORDER = {
    ALERT_CM_PC_ETB_LISTED: 0,
    ALERT_CM_PC_ETB_DIP: 1,
    ALERT_CM_PC_ETB_NEW: 2,
    ALERT_REPRINT: 3,
    ALERT_NEW_PRODUCT_NEWS: 4,
    ALERT_PRICE_DROP: 5,
    ALERT_RESTOCK: 6,
    ALERT_NEW_STORE_PRODUCT: 7,
    ALERT_PREDROP: 8,
}

# Zestawy typowo japońskie — pomagają wykryć język JP nawet bez słowa "Japanese"
_JP_SET_MARKERS = (
    "terastal festival",
    "vstar universe",
    "shiny treasure",
    "heat wave arena",
    "battle partners",
    "glory of team rocket",
    "ninja spinner",
    "sv8a",
    "sv9",
    "sv10",
    "sv11",
    "m2a",
    "m4",
)

# Wyrażenia regularne do wykrywania języka produktu/newsa
_LANG_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("CN", re.compile(r"\b(simplified chinese|traditional chinese|chinese|chińsk\w*|s-chinese|t-chinese|s-chinesisch|t-chinesisch|chinesisch|s-ch|t-ch|s-chn|t-chn|chn|gem pack|cbb\d*|cs\d+[a-z]?|151c)\b|\[s-chn\]|\[t-chn\]", re.I)),
    ("KR", re.compile(r"\b(korean|korea|koreańsk\w*|kr ver|kr edition|kor)\b|\[kr\]|\(kr\)", re.I)),
    ("DE", re.compile(r"\[de\]|\(de\)|\b(deutsch|auf deutsch|deutsche version|de-version|german version|deutschland exklusiv|niemieck\w*|german|figuren-kollektion|top-trainer-box|top trainer box|ultra-premium-kollektion|kollektion|mega-entwicklungen|30 jahre|sammelbox|tins deutsch|display de|verpackung de)\b|\b(?:bundle|box|display|etb|tag|nacht)\s+de\b|\sde$", re.I)),
    ("FR", re.compile(r"\[fr\]|\(fr\)|\b(français|francais|french|francusk\w*|coffret|etb fr)\b", re.I)),
    ("IT", re.compile(r"\[it\]|\(it\)|\b(italiano|italian|włosk\w*)\b", re.I)),
    ("ES", re.compile(r"\[es\]|\(es\)|\b(español|espanol|spanish|hiszpańsk\w*)\b", re.I)),
    ("JP", re.compile(r"\[jpn?\]|\(jpn?\)|\b(japanese|japanes|japońsk\w*|japan import|jp ver|jp edition|jp|jpn|jap)\b", re.I)),
]

# Słowa potwierdzające, że artykuł z ogólnego feedu dotyczy karcianki Pokémon TCG
_TCG_CONTEXT_RE = re.compile(
    r"\b(tcg|trading card|booster|elite trainer box|etb|upc|ultra-premium|reprint|dodruk|card game|karciank\w*|set)\b",
    re.I,
)

# Zabezpieczenie przed dopasowaniem krótkiego "151" do cen ($151), numerów kart (#151/165) itp.
_SET_151_RE = re.compile(r"(?<![\d$#€£])151(?![\d/])")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9ąćęłńóśźż ]+")
_WS_RE = re.compile(r"\s+")

# Wykrywanie ekskluzywnych wydań Pokémon Center (najwyższy priorytet kolekcjonerski)
_PC_EXCLUSIVE_RE = re.compile(
    r"\b(pokemon center|pokémon center|pc etb|pc exclusive|pokemon center exclusive)\b",
    re.I,
)

# Krótkie tokeny wymagające dopasowania na granicach słów
_SHORT_BOUNDARY_KEYWORDS = {"etb", "upc", "spc", "tin", "case", "psa ", "bgs ", "cgc "}


@dataclass
class Alert:
    """Gotowy alert przekazywany do modułu powiadomień lub konsoli."""

    alert_type: str
    badge: str
    title: str
    url: str
    priority: bool = False
    is_pokemon_center: bool = False
    is_pc_etb_en: bool = False
    matched_set: str | None = None
    language: str = "EN"
    source_name: str = ""
    region: str | None = None
    price: float | None = None
    currency: str | None = None
    available: bool | None = None
    publisher: str | None = None
    published_at: datetime | None = None
    reason: str | None = None
    price_note: str | None = None
    cm_note: str | None = None
    cm_url: str | None = None
    ai_analysis: str | None = None
    ai_model: str | None = None
    market_ctx: dict[str, Any] | None = None


_DEFAULT_RATES_PLN = {
    "PLN": 1.0,
    "EUR": 4.30,
    "GBP": 5.10,
    "USD": 4.00,
    "CAD": 2.90,
}


def to_pln(price: float | None, currency: str | None, config: dict[str, Any]) -> float | None:
    """Przelicza cenę w EUR/GBP/USD/CAD na przybliżoną wartość w PLN do porównania."""
    if price is None:
        return None
    rates = config.get("currency_rates_pln", _DEFAULT_RATES_PLN)
    cur = (currency or "PLN").upper().strip()
    try:
        rate = float(rates.get(cur, _DEFAULT_RATES_PLN.get(cur, 1.0)))
    except (ValueError, TypeError):
        rate = 1.0
    return float(price) * rate


_SIG_FILLER_TOKENS = {
    "pokemon",
    "tcg",
    "scarlet",
    "violet",
    "sword",
    "shield",
    "mega",
    "evolution",
    "evolutions",
    "wersja",
    "angielska",
    "japonska",
    "english",
    "japanese",
    "preorder",
    "pre",
    "order",
    "przedsprzedaz",
    "sealed",
    "box",
    "display",
    "pack",
    "packs",
    "szt",
    "boosterow",
    "en",
    "jp",
    "jpn",
    "jap",
    "the",
    "and",
    "of",
    "with",
    "new",
    "nowosc",
    "zestaw",
    "collection",
}


def product_demand_signature(title: str, language: str = "EN") -> str:
    """Tworzy znormalizowaną sygnaturę produktu do wykrywania „gorących” setów między sklepami."""
    if not title:
        return ""
    norm = unicodedata.normalize("NFKD", title.lower())
    text = "".join(ch for ch in norm if not unicodedata.combining(ch))
    text = _NON_ALNUM_RE.sub(" ", text)
    text = _WS_RE.sub(" ", text).strip()

    # Najpierw ujednolicamy bardziej szczegółowe formaty (case / bundle display / PC ETB / half box)
    replacements = [
        (r"\b(pokemon center\s+(?:elite trainer box|etb)|pc etb)\b", " pc_etb "),
        (r"\b(10x\s*elite trainer box|10\s*elite trainer box(?:es)?|6\s*booster box(?:es)?|sealed case|booster case|etb case|box case)\b", " sealed_case "),
        (r"\b(booster bundle display|bundle display)\b", " bundle_display "),
        (r"\b(18\s*boosters?|18\s*packs?|half booster)\b", " half_box "),
        (r"\b(pokemon center)\b", " pokemon_center "),
        (r"\b(elite trainer box|etb)\b", " etb "),
        (r"\b(ultra premium|upc)\b", " upc "),
        (r"\b(super premium|spc)\b", " spc "),
        (r"\bbooster bundle\b", " booster_bundle "),
        (r"\b(booster display|booster box|display box|pokemon display)\b", " booster_box "),
    ]
    for pattern, repl in replacements:
        text = re.sub(pattern, repl, text)

    tokens = [
        tok
        for tok in text.split()
        if tok not in _SIG_FILLER_TOKENS and (len(tok) >= 2 or tok.isdigit())
    ]
    unique_tokens = sorted(set(tokens))
    if len(unique_tokens) < 2:
        return ""
    return f"{language.upper()}::{' '.join(unique_tokens)}"


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_within_days(ts_iso: str | None, days: int, now_utc: datetime) -> bool:
    if days <= 0:
        return False
    dt = _parse_iso_utc(ts_iso)
    if dt is None:
        return False
    return (now_utc - dt) <= timedelta(days=days)


def _cooldown_active(last_alert_iso: str | None, cooldown_hours: int, now_utc: datetime) -> bool:
    if cooldown_hours <= 0:
        return False
    dt = _parse_iso_utc(last_alert_iso)
    if dt is None:
        return False
    return (now_utc - dt) < timedelta(hours=cooldown_hours)


_ETB_RE = re.compile(r"\b(elite trainer box|etb|pc etb)\b", re.I)


def is_pokemon_center_exclusive(text: str) -> bool:
    """Sprawdza, czy tekst dotyczy ekskluzywnego wydania Pokémon Center (np. PC ETB)."""
    return bool(text and _PC_EXCLUSIVE_RE.search(text))


def is_english_pc_etb(text: str, language: str = "EN") -> bool:
    """Najwyższy priorytet #1: wyłącznie ANGIELSKIE Pokémon Center Elite Trainer Box."""
    return (
        (language or "").upper() == "EN"
        and is_pokemon_center_exclusive(text)
        and bool(_ETB_RE.search(text or ""))
    )


def _keyword_matches(text_lower: str, keyword: str) -> bool:
    """Dopasowuje słowo kluczowe (z granicą słowa dla krótkich skrótów typu ETB/UPC)."""
    kw = keyword.lower()
    if not kw:
        return False
    stripped = kw.strip()
    if kw in _SHORT_BOUNDARY_KEYWORDS or (len(stripped) <= 3 and stripped.isalpha()):
        return re.search(rf"\b{re.escape(stripped)}\b", text_lower) is not None
    return kw in text_lower


def _any_keyword_matches(text_lower: str, keywords: list[str]) -> bool:
    return any(_keyword_matches(text_lower, kw) for kw in keywords)


def detect_language(text: str, default_lang: str = "EN") -> str:
    """Wykrywa język produktu lub artykułu na podstawie tytułu i tagów."""
    if not text:
        return default_lang

    for lang_code, pattern in _LANG_PATTERNS:
        if pattern.search(text):
            return lang_code

    text_lower = text.lower()
    if any(marker in text_lower for marker in _JP_SET_MARKERS):
        return "JP"

    return default_lang


def is_language_enabled(lang: str, config: dict[str, Any], is_news: bool = False) -> bool:
    """Sprawdza, czy dany język jest włączony w `config.json`."""
    languages_enabled = config.get("languages_enabled", {"EN": True, "JP": True})
    # Polskie kanały newsowe opisują zwykle wydania EN/JP, więc przepuszczamy PL w newsach
    if is_news and lang == "PL":
        return True
    return bool(languages_enabled.get(lang, False))


def match_priority_set(text: str, priority_sets: list[str]) -> str | None:
    """Sprawdza, czy tekst dotyczy jednego z najbardziej pożądanych setów."""
    if not text:
        return None
    text_lower = text.lower()
    for set_name in priority_sets:
        s_clean = set_name.strip()
        if not s_clean:
            continue
        if s_clean == "151":
            if _SET_151_RE.search(text_lower):
                return "151"
            continue
        if re.search(rf"\b{re.escape(s_clean.lower())}\b", text_lower):
            return s_clean
    return None


def is_pokemon_product(product: ShopifyProduct, priority_sets: list[str]) -> bool:
    """Pilnuje, żeby ze sklepów multi-TCG trafiały WYŁĄCZNIE produkty Pokémon."""
    combined = " ".join(
        [product.title, product.product_type, product.vendor, " ".join(product.tags)]
    ).lower()

    if any(marker in combined for marker in ("pokemon", "pokémon", "pkmn")):
        return True

    # Dopasowanie wielowyrazowej nazwy priorytetowego setu (np. "Prismatic Evolutions")
    for set_name in priority_sets:
        if " " in set_name.strip() and set_name.strip().lower() in combined:
            return True

    return False


def is_sealed_product(product: ShopifyProduct, config: dict[str, Any]) -> tuple[bool, str, str | None]:
    """Weryfikuje, czy produkt ze sklepu jest sealed Pokémon w dozwolonym języku.

    Zwraca krotkę: (czy_pasuje, wykryty_język, dopasowany_set_priorytetowy).
    """
    priority_sets = config.get("priority_sets", [])
    include_kw = config.get("sealed_include_keywords", [])
    exclude_kw = config.get("exclude_keywords", [])

    if not is_pokemon_product(product, priority_sets):
        return False, "EN", None

    # Wykluczenia i słowa sealed sprawdzamy na tytule i typie produktu (nie na tagach!)
    title_and_type = f"{product.title} {product.product_type}".lower()

    if _any_keyword_matches(title_and_type, exclude_kw):
        return False, "EN", None

    if not _any_keyword_matches(title_and_type, include_kw):
        return False, "EN", None

    lang_context = f"{product.title} {' '.join(product.tags)}"
    lang = detect_language(lang_context, default_lang="EN")
    if not is_language_enabled(lang, config, is_news=False):
        return False, lang, None

    matched_set = match_priority_set(product.title, priority_sets)
    return True, lang, matched_set


def normalize_title(title: str) -> str:
    """Normalizuje tytuł artykułu do porównywania podobieństwa (deduplikacja)."""
    lowered = title.lower()
    cleaned = _NON_ALNUM_RE.sub(" ", lowered)
    return _WS_RE.sub(" ", cleaned).strip()


def _title_similarity(norm_a: str, norm_b: str) -> float:
    """Oblicza podobieństwo dwóch znormalizowanych tytułów (SequenceMatcher + Jaccard)."""
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0

    seq_ratio = difflib.SequenceMatcher(None, norm_a, norm_b).ratio()

    tokens_a = {t for t in norm_a.split() if len(t) > 2}
    tokens_b = {t for t in norm_b.split() if len(t) > 2}
    if tokens_a and tokens_b:
        jaccard = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
    else:
        jaccard = 0.0

    return max(seq_ratio, jaccard)


def is_duplicate_news(
    norm_title: str,
    existing_norm_titles: list[str],
    threshold: float = 0.72,
) -> bool:
    """Sprawdza, czy bardzo podobny tytuł newsa był już wcześniej zgłoszony."""
    for prev in existing_norm_titles:
        if _title_similarity(norm_title, prev) >= threshold:
            return True
    return False


def classify_news_item(
    item: NewsItem,
    config: dict[str, Any],
) -> tuple[str | None, str | None, str, bool, bool]:
    """Kategoryzuje artykuł RSS jako reprint, zapowiedź nowego produktu lub odrzuca.

    Zwraca: (alert_type | None, matched_priority_set | None, detected_language, is_pc, is_pc_etb_en).
    """
    priority_sets = config.get("priority_sets", [])
    exclude_kw = config.get("exclude_keywords", [])
    news_exclude_kw = config.get("news_exclude_keywords", [])
    reprint_kw = config.get("reprint_keywords", [])
    new_prod_kw = config.get("new_product_news_keywords", [])

    text_title_lower = item.title.lower()
    text_title_pub_lower = f"{item.title} {item.publisher}".lower()
    text_full = f"{item.title} {item.summary}".strip()
    text_full_lower = text_full.lower()

    is_pc = is_pokemon_center_exclusive(item.title) or is_pokemon_center_exclusive(item.summary)

    # Twarde wykluczenie TCG Pocket zawsze
    if _any_keyword_matches(text_title_pub_lower, ["tcg pocket", "pokemon pocket"]):
        return None, None, item.lang, False, False

    # Spam sprzedażowy USA (Amazon/Walmart/Mashable) blokujemy, CHYBA ŻE dotyczy Pokémon Center!
    if not is_pc and _any_keyword_matches(text_title_pub_lower, news_exclude_kw):
        return None, None, item.lang, False, False

    if _any_keyword_matches(text_title_lower, exclude_kw):
        hard_news_excludes = (
            "psa ",
            "bgs ",
            "cgc ",
            "graded",
            "slab",
            "code card",
            "online code",
            "plush",
            "funko",
            "mystery",
            "repack",
            "proxy",
            "tcg pocket",
            "pokemon pocket",
        )
        if _any_keyword_matches(text_title_lower, list(hard_news_excludes)):
            return None, None, item.lang, False, False

    # Ogólne feedy (np. Dexerto) wymagają kontekstu karcianki TCG
    if item.require_tcg_context and not _TCG_CONTEXT_RE.search(text_full_lower):
        return None, None, item.lang, False, False

    # Wykrycie języka na podstawie tytułu (twardo odrzucamy niemieckie Top-Trainer-Box itp.)
    detected_lang = detect_language(item.title, default_lang=item.lang)
    if not is_language_enabled(detected_lang, config, is_news=True):
        return None, None, detected_lang, False, False

    is_pc_en = is_pc and detected_lang == "EN" and bool(
        re.search(r"\b(etb|elite trainer box|preorder|pre-order|queue|restock|drop|live)\b", text_full_lower)
    )

    alert_type: str | None = None
    if _any_keyword_matches(text_title_lower, reprint_kw) or _any_keyword_matches(
        text_full_lower, reprint_kw
    ):
        alert_type = ALERT_REPRINT
    elif _any_keyword_matches(text_title_lower, new_prod_kw) or _any_keyword_matches(
        text_full_lower, new_prod_kw
    ):
        alert_type = ALERT_NEW_PRODUCT_NEWS
    elif is_pc:
        alert_type = ALERT_NEW_PRODUCT_NEWS

    if alert_type is None:
        return None, None, detected_lang, False, False

    matched_set = match_priority_set(item.title, priority_sets)
    return alert_type, matched_set, detected_lang, is_pc, is_pc_en


def _is_recent(published_at: datetime | None, max_age_hours: int, now_utc: datetime) -> bool:
    """Sprawdza, czy artykuł mieści się w oknie świeżości (domyślnie 48h)."""
    if published_at is None:
        return True
    cutoff = now_utc - timedelta(hours=max_age_hours)
    return published_at >= cutoff


def _sort_alerts(alerts: list[Alert]) -> list[Alert]:
    """Sortuje alerty: #1 angielskie PC ETB, potem PC Exclusive, priorytetowe sety i kategoria."""
    alerts.sort(
        key=lambda a: (
            0 if a.is_pc_etb_en else 1,
            0 if a.is_pokemon_center else 1,
            0 if a.priority else 1,
            ALERT_SORT_ORDER.get(a.alert_type, 99),
            a.source_name.lower(),
            a.title.lower(),
        )
    )
    return alerts


def analyze_cycle(
    rss_results: list[RssFetchResult],
    shopify_results: list[ShopifyFetchResult],
    state: dict[str, Any],
    config: dict[str, Any],
    dry_run: bool = False,
    cardmarket_index: dict[str, dict[str, Any]] | None = None,
    cardmarket_pc_etbs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Analizuje wyniki z RSS i sklepów Shopify oraz wyznacza listę alertów.

    W trybie `dry_run=True` nie modyfikuje obiektu `state`.
    """
    now_utc = datetime.now(timezone.utc)
    max_age_hours = int(config.get("rss_max_age_hours", config.get("rss_max_age_hours_initial", 48)))
    sim_threshold = float(config.get("news_similarity_threshold", 0.72))
    silent_first_run = bool(config.get("silent_first_run", True))

    is_first_run = not bool(state.get("initialized", False))
    suppress_alerts = is_first_run and silent_first_run and not dry_run

    seen_news: dict[str, Any] = {} if dry_run else state.setdefault("seen_news", {})
    tracked_products: dict[str, Any] = (
        dict(state.get("products", {})) if dry_run else state.setdefault("products", {})
    )
    known_stores: set[str] = {str(s) for s in state.get("known_stores", []) if str(s).strip()}
    new_stores_baselined = 0

    # Lista znormalizowanych tytułów do deduplikacji podobnych newsów
    existing_norm_titles: list[str] = [
        str(meta.get("norm_title", ""))
        for meta in state.get("seen_news", {}).values()
        if isinstance(meta, dict) and meta.get("norm_title")
    ]
    cycle_norm_titles: list[str] = []

    alerts: list[Alert] = []
    sealed_snapshot: list[dict[str, Any]] = []
    baseline_news_count = 0
    baseline_products_count = 0
    deduped_news_count = 0

    # --- 1. Analiza kanałów RSS ---
    for rss_res in rss_results:
        if not rss_res.ok or rss_res.not_modified:
            continue

        for item in rss_res.items:
            # ZAWSZE odrzucamy stare artykuły (starsze niż rss_max_age_hours, domyślnie 48h),
            # aby historyczne wyniki wyszukiwania Google News (np. z 2022 r.) nigdy nie wywołały alertów.
            if not _is_recent(item.published_at, max_age_hours, now_utc):
                continue

            if not dry_run and item.news_id in seen_news:
                continue

            alert_type, matched_set, detected_lang, is_pc, is_pc_en = classify_news_item(item, config)
            if alert_type is None:
                continue

            norm_title = normalize_title(item.title)

            if not dry_run:
                seen_news[item.news_id] = {
                    "title": item.title,
                    "norm_title": norm_title,
                    "source": item.source_name,
                    "seen_at": utc_now_iso(),
                }
                baseline_news_count += 1

            if suppress_alerts:
                if norm_title:
                    cycle_norm_titles.append(norm_title)
                continue

            # Deduplikacja niemal identycznych tytułów z różnych portali
            if norm_title and is_duplicate_news(
                norm_title, existing_norm_titles + cycle_norm_titles, sim_threshold
            ):
                deduped_news_count += 1
                continue

            if norm_title:
                cycle_norm_titles.append(norm_title)

            alerts.append(
                Alert(
                    alert_type=alert_type,
                    badge=ALERT_BADGES[alert_type],
                    title=item.title,
                    url=item.url,
                    priority=bool(matched_set) or is_pc or is_pc_en,
                    is_pokemon_center=is_pc,
                    is_pc_etb_en=is_pc_en,
                    matched_set=matched_set,
                    language=detected_lang,
                    source_name=item.source_name,
                    publisher=item.publisher,
                    published_at=item.published_at,
                )
            )

    # --- 2. Analiza sklepów (Shopify + polskie multi-engine) ---
    hot_threshold = int(config.get("auto_hot_oos_store_threshold", 3))
    fresh_days = int(config.get("auto_restock_fresh_days", 90))
    cooldown_hours = int(config.get("restock_cooldown_hours", 12))

    # Ustawienia strażnika cen (porównanie między sklepami + pamięć najniższej ceny w historii)
    price_guard_enabled = bool(config.get("price_guard_enabled", True))
    min_valid_price = float(config.get("min_valid_sealed_price_pln", 80.0))
    store_tol_pct = float(config.get("price_compare_tolerance_pct", 0.0))
    hist_tol_pct = float(config.get("historical_price_tolerance_pct", 0.0))
    price_drop_min_pct = float(config.get("price_drop_min_pct", 5.0))

    price_history: dict[str, Any] = (
        dict(state.get("price_history", {}))
        if dry_run
        else state.setdefault("price_history", {})
    )

    # Jednorazowe zasilenie historii cen ze starszego state.json (tylko dostępne i realne ceny)
    if not price_history:
        for meta in tracked_products.values():
            if not isinstance(meta, dict) or not meta.get("available"):
                continue
            p_pln = to_pln(meta.get("price"), meta.get("currency"), config)
            if p_pln is None or p_pln < min_valid_price:
                continue
            sig_val = str(meta.get("demand_sig", "") or "").strip()
            if not sig_val and meta.get("title"):
                sig_val = product_demand_signature(
                    str(meta.get("title", "")), str(meta.get("language", "EN"))
                )
            if not sig_val:
                continue
            cur_hist = price_history.get(sig_val)
            if not cur_hist or p_pln < float(cur_hist.get("lowest_pln", float("inf"))):
                price_history[sig_val] = {
                    "lowest_pln": round(p_pln, 2),
                    "store": str(meta.get("store", "")),
                    "title": str(meta.get("title", "")),
                    "seen_at": str(meta.get("last_seen") or utc_now_iso()),
                }

    # Zestaw sklepów odświeżonych w tym cyklu (żeby nie mieszać ich starych cen ze świeżymi)
    refreshed_stores = {
        s.store_name for s in shopify_results if s.ok and not s.not_modified
    }

    # Mapa OOS (popyt) oraz mapa aktualnie dostępnych najniższych cen w każdym sklepie
    oos_stores_by_sig: dict[str, set[str]] = {}
    in_stock_prices_by_sig: dict[str, dict[str, float]] = {}

    for meta in tracked_products.values():
        if not isinstance(meta, dict):
            continue
        store_nm = str(meta.get("store", "") or "").strip()
        sig_val = str(meta.get("demand_sig", "") or "").strip()
        if not sig_val and meta.get("title"):
            sig_val = product_demand_signature(
                str(meta.get("title", "")), str(meta.get("language", "EN"))
            )
        if not sig_val or not store_nm:
            continue
        if not meta.get("available", True):
            oos_stores_by_sig.setdefault(sig_val, set()).add(store_nm)
        elif store_nm not in refreshed_stores:
            p_pln = to_pln(meta.get("price"), meta.get("currency"), config)
            if p_pln is not None and p_pln >= min_valid_price:
                by_store = in_stock_prices_by_sig.setdefault(sig_val, {})
                if store_nm not in by_store or p_pln < by_store[store_nm]:
                    by_store[store_nm] = p_pln

    for shop_res in shopify_results:
        if not shop_res.ok or shop_res.not_modified:
            continue
        for product in shop_res.products:
            ok_sealed, lang, _ = is_sealed_product(product, config)
            if not ok_sealed:
                continue
            sig_val = product_demand_signature(product.title, lang)
            if not sig_val:
                continue
            if not product.available:
                oos_stores_by_sig.setdefault(sig_val, set()).add(product.store_name)
            else:
                p_pln = to_pln(product.price, product.currency, config)
                if p_pln is not None and p_pln >= min_valid_price:
                    by_store = in_stock_prices_by_sig.setdefault(sig_val, {})
                    if product.store_name not in by_store or p_pln < by_store[product.store_name]:
                        by_store[product.store_name] = p_pln

    # Zamrażamy stan historii cen z początku cyklu, aby porównania w tym samym cyklu były spójne
    hist_before = {
        k: dict(v) for k, v in price_history.items() if isinstance(v, dict)
    }

    skipped_more_expensive_store = 0
    skipped_more_expensive_history = 0
    skipped_more_expensive_cardmarket = 0

    cm_enabled = bool(config.get("cardmarket_enabled", True)) and bool(cardmarket_index)
    cm_en_max_over = float(config.get("cardmarket_en_max_over_trend_pct", 10.0))
    cm_pure_max_over = float(config.get("cardmarket_pure_max_over_trend_pct", 5.0))
    cm_idx = cardmarket_index or {}

    def _evaluate_price_guard(
        sig: str,
        store_name: str,
        approx_pln: float | None,
        is_available: bool,
    ) -> tuple[bool, str | None, str | None, str | None, str | None]:
        """Sprawdza ofertę względem innych sklepów, historii oraz Cardmarket `trend`."""
        cm_note: str | None = None
        cm_url: str | None = None

        if (
            not price_guard_enabled
            or not sig
            or approx_pln is None
            or approx_pln < min_valid_price
        ):
            # Nawet dla placeholderów podpinamy link Cardmarket, jeśli jest dopasowanie
            cm_entry = cm_idx.get(sig) if (cm_enabled and sig) else None
            if cm_entry:
                cm_url = cm_entry.get("search_url")
            return True, None, None, None, cm_url

        other_offers = [
            (p, s)
            for s, p in in_stock_prices_by_sig.get(sig, {}).items()
            if s != store_name
        ]
        other_cheapest = min(other_offers, key=lambda x: x[0]) if other_offers else None

        if other_cheapest is not None:
            limit_store = other_cheapest[0] * (1.0 + store_tol_pct / 100.0)
            if approx_pln > limit_store + 0.01:
                return False, "more_expensive_store", None, None, None

        hist = hist_before.get(sig)
        if hist is not None and hist.get("lowest_pln") is not None:
            hist_low = float(hist["lowest_pln"])
            limit_hist = hist_low * (1.0 + hist_tol_pct / 100.0)
            if approx_pln > limit_hist + 0.01:
                return False, "more_expensive_history", None, None, None

        # Porównanie z oficjalnym Cardmarket `trend` (z buforem na tańszą wysyłkę lokalną)
        cm_entry = cm_idx.get(sig) if cm_enabled else None
        if cm_entry and cm_entry.get("trend_eur"):
            cm_trend_eur = float(cm_entry["trend_eur"])
            cm_trend_pln = to_pln(cm_trend_eur, "EUR", config) or 0.0
            if cm_trend_pln > 0:
                is_pure = bool(cm_entry.get("is_pure_lang"))
                max_over = cm_pure_max_over if is_pure else cm_en_max_over
                if approx_pln > cm_trend_pln * (1.0 + max_over / 100.0) + 0.01:
                    return False, "more_expensive_cardmarket", None, None, None
                diff_pct = (approx_pln - cm_trend_pln) / cm_trend_pln * 100.0
                lang_label = f"czysto {cm_entry.get('language', 'EN')}" if is_pure else "UE"
                cm_note = (
                    f"📊 Cardmarket trend ({lang_label}): "
                    f"{cm_trend_eur:.0f} € (~{cm_trend_pln:.0f} PLN) | Sklep: {diff_pct:+.0f}%"
                )
                cm_url = cm_entry.get("search_url")

        if hist is not None and hist.get("lowest_pln") is not None:
            hist_low = float(hist["lowest_pln"])
            if approx_pln < hist_low - 0.01:
                return (
                    True,
                    None,
                    f"📉 NOWY DOŁEK! Poprzednio min. {hist_low:.0f} PLN ({hist.get('store', '?')})",
                    cm_note,
                    cm_url,
                )

        if other_cheapest is not None:
            return (
                True,
                None,
                f"🏆 Najtaniej (kolejna: {other_cheapest[0]:.0f} PLN w {other_cheapest[1]})",
                cm_note,
                cm_url,
            )
        if is_available:
            return True, None, "🏆 Najniższa / jedyna dostępna oferta", cm_note, cm_url
        return True, None, None, cm_note, cm_url

    def _build_market_ctx(
        product: ShopifyProduct,
        sig: str,
        lang: str,
        matched_set: str | None,
        is_pc: bool,
        approx_pln: float | None,
        alert_type: str,
    ) -> dict[str, Any]:
        """Składa kontekst rynkowy z 171 sklepów, historii cen, Cardmarket i newsów dla AI."""
        by_store = in_stock_prices_by_sig.get(sig, {}) if sig else {}
        other_offers = [(p, s) for s, p in by_store.items() if s != product.store_name]
        other_cheapest = min(other_offers, key=lambda x: x[0]) if other_offers else None
        hist = hist_before.get(sig) if sig else None
        cm_entry = cm_idx.get(sig) if (cm_enabled and sig) else None
        cm_trend_eur = float(cm_entry["trend_eur"]) if (cm_entry and cm_entry.get("trend_eur")) else None
        cm_trend_pln = to_pln(cm_trend_eur, "EUR", config) if cm_trend_eur else None

        reprint_news: list[str] = []
        if matched_set:
            ms_low = matched_set.lower()
            for meta in state.get("seen_news", {}).values():
                if not isinstance(meta, dict):
                    continue
                t_str = str(meta.get("title", "") or "")
                if ms_low in t_str.lower() and any(
                    kw in t_str.lower() for kw in ("reprint", "dodruk", "wave", "restock", "allocation")
                ):
                    reprint_news.append(t_str)
                    if len(reprint_news) >= 3:
                        break

        return {
            "title": product.title,
            "matched_set": matched_set,
            "language": lang,
            "is_pokemon_center": is_pc,
            "alert_type": alert_type,
            "store_name": product.store_name,
            "region": product.region,
            "price": product.price,
            "currency": product.currency,
            "approx_pln": approx_pln,
            "in_stock_stores": len(by_store),
            "oos_stores": len(oos_stores_by_sig.get(sig, set())) if sig else 0,
            "other_cheapest_pln": other_cheapest[0] if other_cheapest else None,
            "other_cheapest_store": other_cheapest[1] if other_cheapest else None,
            "hist_lowest_pln": float(hist["lowest_pln"]) if (hist and hist.get("lowest_pln") is not None) else None,
            "cm_trend_eur": cm_trend_eur,
            "cm_trend_pln": cm_trend_pln,
            "cm_low_eur": cm_entry.get("low_eur") if cm_entry else None,
            "cm_is_pure_lang": bool(cm_entry.get("is_pure_lang")) if cm_entry else False,
            "recent_reprint_news": reprint_news,
        }

    for shop_res in shopify_results:
        # Dla błędów i HTTP 304 nie ruszamy zapisanych produktów tego sklepu
        if not shop_res.ok or shop_res.not_modified:
            continue

        # Cichy baseline dla każdego NOWO dodanego sklepu (chroni przed spamem po dopisaniu listy PL)
        is_new_store = shop_res.store_name not in known_stores
        suppress_store = suppress_alerts or (silent_first_run and not dry_run and is_new_store)

        for product in shop_res.products:
            ok_sealed, lang, matched_set = is_sealed_product(product, config)
            if not ok_sealed:
                continue

            is_pc = is_pokemon_center_exclusive(product.title)
            is_pc_en = is_english_pc_etb(product.title, lang)
            demand_sig = product_demand_signature(product.title, lang)
            approx_pln = to_pln(product.price, product.currency, config)

            if dry_run:
                sealed_snapshot.append(
                    {
                        "store_name": product.store_name,
                        "region": product.region,
                        "title": product.title,
                        "available": product.available,
                        "price": product.price,
                        "currency": product.currency,
                        "approx_pln": approx_pln,
                        "demand_sig": demand_sig,
                        "language": lang,
                        "matched_set": matched_set,
                        "is_pokemon_center": is_pc,
                        "is_pc_etb_en": is_pc_en,
                        "priority": bool(matched_set) or is_pc,
                        "url": product.url,
                    }
                )

            prev = tracked_products.get(product.product_key)
            now_iso = utc_now_iso()

            first_seen = (
                str(prev.get("first_seen"))
                if (isinstance(prev, dict) and prev.get("first_seen"))
                else now_iso
            )
            # Starsze wpisy ze state.json bez pola `is_baseline` traktujemy bezpiecznie jako baseline
            is_baseline_item = (
                bool(prev.get("is_baseline", True))
                if isinstance(prev, dict)
                else bool(suppress_store)
            )
            last_restock_alert_at = (
                prev.get("last_restock_alert_at") if isinstance(prev, dict) else None
            )

            if not dry_run:
                tracked_products[product.product_key] = {
                    "title": product.title,
                    "store": product.store_name,
                    "region": product.region,
                    "available": product.available,
                    "price": product.price,
                    "currency": product.currency,
                    "url": product.url,
                    "matched_set": matched_set,
                    "is_pokemon_center": is_pc,
                    "language": lang,
                    "demand_sig": demand_sig,
                    "first_seen": first_seen,
                    "is_baseline": is_baseline_item,
                    "last_restock_alert_at": last_restock_alert_at,
                    "last_seen": now_iso,
                }
                baseline_products_count += 1

                # Aktualizujemy najniższą historyczną cenę dostępną (ignorując placeholdery 0/1 zł)
                if (
                    product.available
                    and demand_sig
                    and approx_pln is not None
                    and approx_pln >= min_valid_price
                ):
                    cur_hist = price_history.get(demand_sig)
                    if not cur_hist or approx_pln < float(cur_hist.get("lowest_pln", float("inf"))):
                        price_history[demand_sig] = {
                            "lowest_pln": round(approx_pln, 2),
                            "store": product.store_name,
                            "title": product.title,
                            "seen_at": now_iso,
                        }

            if suppress_store:
                continue

            if prev is None:
                # Zupełnie nowy produkt w sklepie: dostępny vs pre-drop (chwilowo brak)
                allowed, block_reason, price_note, cm_note, cm_url = _evaluate_price_guard(
                    demand_sig, product.store_name, approx_pln, product.available
                )
                # Angielskie PC ETB ZAWSZE wysyłamy (nigdy nie tłumimy strażnikiem cen!)
                if not allowed and not is_pc_en:
                    if block_reason == "more_expensive_store":
                        skipped_more_expensive_store += 1
                    elif block_reason == "more_expensive_history":
                        skipped_more_expensive_history += 1
                    elif block_reason == "more_expensive_cardmarket":
                        skipped_more_expensive_cardmarket += 1
                    continue
                if not allowed and is_pc_en and not cm_note:
                    cm_e_pc = cm_idx.get(demand_sig) if (cm_enabled and demand_sig) else None
                    if cm_e_pc and cm_e_pc.get("trend_eur"):
                        t_eur = float(cm_e_pc["trend_eur"])
                        t_pln = to_pln(t_eur, "EUR", config) or 0.0
                        d_pct = ((approx_pln - t_pln) / t_pln * 100.0) if (approx_pln and t_pln > 0) else 0.0
                        cm_note = f"📊 Cardmarket trend (czysto EN): {t_eur:.0f} € (~{t_pln:.0f} PLN) | Sklep: {d_pct:+.0f}% (wysłano mimo ceny — priorytet #1)"
                        cm_url = cm_e_pc.get("search_url")

                alert_type = ALERT_NEW_STORE_PRODUCT if product.available else ALERT_PREDROP
                alerts.append(
                    Alert(
                        alert_type=alert_type,
                        badge=ALERT_BADGES[alert_type],
                        title=product.title,
                        url=product.url,
                        priority=bool(matched_set) or is_pc,
                        is_pokemon_center=is_pc,
                        is_pc_etb_en=is_pc_en,
                        matched_set=matched_set,
                        language=lang,
                        source_name=product.store_name,
                        region=product.region,
                        price=product.price,
                        currency=product.currency,
                        available=product.available,
                        price_note=price_note,
                        cm_note=cm_note,
                        cm_url=cm_url,
                        market_ctx=_build_market_ctx(
                            product, demand_sig, lang, matched_set, is_pc, approx_pln, alert_type
                        ),
                    )
                )
            else:
                was_available = bool(prev.get("available", False))
                oos_count = len(oos_stores_by_sig.get(demand_sig, set())) if demand_sig else 0
                is_hot_by_demand = bool(demand_sig) and oos_count >= hot_threshold
                is_fresh_new = (not is_baseline_item) and _is_within_days(
                    first_seen, fresh_days, now_utc
                )
                eff_cooldown = (
                    int(config.get("pc_etb_cooldown_hours", 1)) if is_pc_en else cooldown_hours
                )

                if not was_available and product.available:
                    should_alert_restock = bool(
                        is_pc_en or matched_set or is_pc or is_hot_by_demand or is_fresh_new
                    )
                    if should_alert_restock and not _cooldown_active(
                        last_restock_alert_at, eff_cooldown, now_utc
                    ):
                        allowed, block_reason, price_note, cm_note, cm_url = _evaluate_price_guard(
                            demand_sig, product.store_name, approx_pln, True
                        )
                        # Angielskie PC ETB ZAWSZE wysyłamy przy każdym restocku w sklepie!
                        if not allowed and not is_pc_en:
                            if block_reason == "more_expensive_store":
                                skipped_more_expensive_store += 1
                            elif block_reason == "more_expensive_history":
                                skipped_more_expensive_history += 1
                            elif block_reason == "more_expensive_cardmarket":
                                skipped_more_expensive_cardmarket += 1
                            continue
                        if not allowed and is_pc_en and not cm_note:
                            cm_e_pc = cm_idx.get(demand_sig) if (cm_enabled and demand_sig) else None
                            if cm_e_pc and cm_e_pc.get("trend_eur"):
                                t_eur = float(cm_e_pc["trend_eur"])
                                t_pln = to_pln(t_eur, "EUR", config) or 0.0
                                d_pct = ((approx_pln - t_pln) / t_pln * 100.0) if (approx_pln and t_pln > 0) else 0.0
                                cm_note = f"📊 Cardmarket trend (czysto EN): {t_eur:.0f} € (~{t_pln:.0f} PLN) | Sklep: {d_pct:+.0f}% (wysłano mimo ceny — priorytet #1)"
                                cm_url = cm_e_pc.get("search_url")

                        if is_pc_en:
                            reason = "💎🚨 PRIORYTET #1 — Angielskie Pokémon Center ETB (restock!)"
                        elif is_pc:
                            reason = "💎 Pokémon Center Exclusive"
                        elif matched_set:
                            reason = f"🔥 Priorytetowy set ({matched_set})"
                        elif is_hot_by_demand:
                            reason = f"📈 Gorący produkt (wyprzedany w {oos_count} sklepach)"
                        else:
                            reason = f"🆕 Świeży produkt (<{fresh_days} dni od premiery w sklepie)"

                        if not dry_run:
                            tracked_products[product.product_key]["last_restock_alert_at"] = now_iso

                        alerts.append(
                            Alert(
                                alert_type=ALERT_RESTOCK,
                                badge=ALERT_BADGES[ALERT_RESTOCK],
                                title=product.title,
                                url=product.url,
                                priority=bool(is_pc_en or matched_set or is_pc or is_hot_by_demand),
                                is_pokemon_center=is_pc,
                                is_pc_etb_en=is_pc_en,
                                matched_set=matched_set,
                                language=lang,
                                source_name=product.store_name,
                                region=product.region,
                                price=product.price,
                                currency=product.currency,
                                available=True,
                                reason=reason,
                                price_note=price_note,
                                cm_note=cm_note,
                                cm_url=cm_url,
                                market_ctx=_build_market_ctx(
                                    product, demand_sig, lang, matched_set, is_pc, approx_pln, ALERT_RESTOCK
                                ),
                            )
                        )
                elif (
                    was_available
                    and product.available
                    and (matched_set or is_pc or is_hot_by_demand)
                    and demand_sig
                    and approx_pln is not None
                    and approx_pln >= min_valid_price
                ):
                    # Alert o nowym dołku cenowym na już dostępnym produkcie priorytetowym/PC/gorącym
                    hist = hist_before.get(demand_sig)
                    if hist is not None and hist.get("lowest_pln") is not None:
                        hist_low = float(hist["lowest_pln"])
                        if approx_pln <= hist_low * (1.0 - price_drop_min_pct / 100.0):
                            if not _cooldown_active(last_restock_alert_at, cooldown_hours, now_utc):
                                allowed, block_reason, price_note, cm_note, cm_url = _evaluate_price_guard(
                                    demand_sig, product.store_name, approx_pln, True
                                )
                                if allowed:
                                    drop_pct = (hist_low - approx_pln) / hist_low * 100.0
                                    if not dry_run:
                                        tracked_products[product.product_key][
                                            "last_restock_alert_at"
                                        ] = now_iso
                                    alerts.append(
                                        Alert(
                                            alert_type=ALERT_PRICE_DROP,
                                            badge=ALERT_BADGES[ALERT_PRICE_DROP],
                                            title=product.title,
                                            url=product.url,
                                            priority=True,
                                            is_pokemon_center=is_pc,
                                            matched_set=matched_set,
                                            language=lang,
                                            source_name=product.store_name,
                                            region=product.region,
                                            price=product.price,
                                            currency=product.currency,
                                            available=True,
                                            reason=f"📉 Spadek o {drop_pct:.0f}% poniżej dotychczasowego dołka ({hist_low:.0f} PLN)",
                                            price_note=price_note,
                                            cm_note=cm_note,
                                            cm_url=cm_url,
                                            market_ctx=_build_market_ctx(
                                                product, demand_sig, lang, matched_set, is_pc, approx_pln, ALERT_PRICE_DROP
                                            ),
                                        )
                                    )
                                elif block_reason == "more_expensive_store":
                                    skipped_more_expensive_store += 1
                                elif block_reason == "more_expensive_cardmarket":
                                    skipped_more_expensive_cardmarket += 1

        if not dry_run and is_new_store:
            known_stores.add(shop_res.store_name)
            new_stores_baselined += 1

    # --- 3. Radar Cardmarket: nowe, pierwsze oferty i dołki cenowe PC ETB (EN) ---
    cm_pc_etbs = cardmarket_pc_etbs or {}
    cm_pc_dip_pct = float(config.get("cardmarket_pc_etb_drop_pct", 5.0))
    tracked_cm_pc: dict[str, Any] = (
        dict(state.get("cardmarket_pc_etbs", {}))
        if dry_run
        else state.setdefault("cardmarket_pc_etbs", {})
    )
    cm_pc_baseline_run = (len(tracked_cm_pc) == 0) and not dry_run
    now_iso_cm = utc_now_iso()

    for pid_str, cm_item in cm_pc_etbs.items():
        name = str(cm_item.get("name", "") or "")
        low_eur = cm_item.get("low_eur")
        trend_eur = cm_item.get("trend_eur")
        search_url = str(cm_item.get("search_url", "") or "")
        matched_set = match_priority_set(name, config.get("priority_sets", []))
        prev_cm = tracked_cm_pc.get(pid_str)

        if prev_cm is None:
            if not dry_run:
                tracked_cm_pc[pid_str] = {
                    "name": name,
                    "date_added": cm_item.get("date_added"),
                    "low_eur": low_eur,
                    "trend_eur": trend_eur,
                    "min_low_eur": low_eur,
                    "min_trend_eur": trend_eur,
                    "last_alert_at": None,
                    "last_seen": now_iso_cm,
                }
            if cm_pc_baseline_run or dry_run:
                continue

            ref_eur = low_eur or trend_eur
            ref_pln = to_pln(ref_eur, "EUR", config) if ref_eur else None
            alerts.append(
                Alert(
                    alert_type=ALERT_CM_PC_ETB_NEW,
                    badge=ALERT_BADGES[ALERT_CM_PC_ETB_NEW],
                    title=name,
                    url=search_url,
                    priority=True,
                    is_pokemon_center=True,
                    is_pc_etb_en=True,
                    matched_set=matched_set,
                    language="EN",
                    source_name="Cardmarket",
                    region="EU",
                    price=ref_eur,
                    currency="EUR",
                    available=bool(low_eur),
                    reason="Nowy wpis angielskiego PC ETB na Cardmarket — obserwuj pierwsze oferty po premierze!",
                    cm_note="⚠️ Na Cardmarket zawsze sprawdź filtr języka: English (?language=1)!",
                    cm_url=search_url,
                    market_ctx={
                        "title": name,
                        "matched_set": matched_set,
                        "language": "EN",
                        "is_pokemon_center": True,
                        "alert_type": "nowe PC ETB na Cardmarket",
                        "store_name": "Cardmarket",
                        "region": "EU",
                        "price": ref_eur,
                        "currency": "EUR",
                        "approx_pln": ref_pln,
                        "cm_trend_eur": trend_eur,
                        "cm_trend_pln": to_pln(trend_eur, "EUR", config) if trend_eur else None,
                        "cm_low_eur": low_eur,
                        "cm_is_pure_lang": True,
                    },
                )
            )
            continue

        prev_low = prev_cm.get("low_eur")
        prev_min_low = prev_cm.get("min_low_eur")
        prev_min_trend = prev_cm.get("min_trend_eur")
        last_cm_alert = prev_cm.get("last_alert_at")

        new_min_low = (
            min(float(prev_min_low), float(low_eur))
            if (prev_min_low is not None and low_eur is not None)
            else (low_eur if low_eur is not None else prev_min_low)
        )
        new_min_trend = (
            min(float(prev_min_trend), float(trend_eur))
            if (prev_min_trend is not None and trend_eur is not None)
            else (trend_eur if trend_eur is not None else prev_min_trend)
        )

        if prev_low is None and low_eur is not None and not dry_run:
            low_pln = to_pln(low_eur, "EUR", config)
            trend_pln = to_pln(trend_eur, "EUR", config) if trend_eur else None
            alerts.append(
                Alert(
                    alert_type=ALERT_CM_PC_ETB_LISTED,
                    badge=ALERT_BADGES[ALERT_CM_PC_ETB_LISTED],
                    title=name,
                    url=search_url,
                    priority=True,
                    is_pokemon_center=True,
                    is_pc_etb_en=True,
                    matched_set=matched_set,
                    language="EN",
                    source_name="Cardmarket",
                    region="EU",
                    price=low_eur,
                    currency="EUR",
                    available=True,
                    reason="Pojawiły się pierwsze oferty na Cardmarket (często najtaniej 2–4 dni po premierze)!",
                    cm_note=f"📊 Low: {low_eur:.2f} € (~{low_pln:.0f} PLN) | Uważaj na oferty DE — filtr ustawiony na EN (?language=1)",
                    cm_url=search_url,
                    market_ctx={
                        "title": name,
                        "matched_set": matched_set,
                        "language": "EN",
                        "is_pokemon_center": True,
                        "alert_type": "pierwsze oferty PC ETB na Cardmarket",
                        "store_name": "Cardmarket",
                        "region": "EU",
                        "price": low_eur,
                        "currency": "EUR",
                        "approx_pln": low_pln,
                        "cm_trend_eur": trend_eur,
                        "cm_trend_pln": trend_pln,
                        "cm_low_eur": low_eur,
                        "cm_is_pure_lang": True,
                    },
                )
            )
            last_cm_alert = now_iso_cm
        elif not dry_run and not _cooldown_active(last_cm_alert, cooldown_hours, now_utc):
            low_dip = (
                prev_min_low is not None
                and low_eur is not None
                and float(low_eur) <= float(prev_min_low) * (1.0 - cm_pc_dip_pct / 100.0)
            )
            trend_dip = (
                prev_min_trend is not None
                and trend_eur is not None
                and float(trend_eur) <= float(prev_min_trend) * (1.0 - cm_pc_dip_pct / 100.0)
            )
            if low_dip or trend_dip:
                if low_dip:
                    old_v, new_v, metric = float(prev_min_low), float(low_eur), "low"
                else:
                    old_v, new_v, metric = float(prev_min_trend), float(trend_eur), "trend"
                drop_pct = (old_v - new_v) / old_v * 100.0
                new_pln = to_pln(new_v, "EUR", config) or 0.0
                old_pln = to_pln(old_v, "EUR", config) or 0.0
                alerts.append(
                    Alert(
                        alert_type=ALERT_CM_PC_ETB_DIP,
                        badge=ALERT_BADGES[ALERT_CM_PC_ETB_DIP],
                        title=name,
                        url=search_url,
                        priority=True,
                        is_pokemon_center=True,
                        is_pc_etb_en=True,
                        matched_set=matched_set,
                        language="EN",
                        source_name="Cardmarket",
                        region="EU",
                        price=new_v,
                        currency="EUR",
                        available=True,
                        reason=f"Spadek {metric} o {drop_pct:.0f}%: {old_v:.2f} € (~{old_pln:.0f} PLN) → {new_v:.2f} € (~{new_pln:.0f} PLN)",
                        cm_note="⚠️ Sprawdź filtr języka English (?language=1), bo najtańsze `low` bywają niemieckie!",
                        cm_url=search_url,
                        market_ctx={
                            "title": name,
                            "matched_set": matched_set,
                            "language": "EN",
                            "is_pokemon_center": True,
                            "alert_type": f"dołek cenowy ({metric}) PC ETB na Cardmarket",
                            "store_name": "Cardmarket",
                            "region": "EU",
                            "price": new_v,
                            "currency": "EUR",
                            "approx_pln": new_pln,
                            "hist_lowest_pln": old_pln,
                            "cm_trend_eur": trend_eur,
                            "cm_trend_pln": to_pln(trend_eur, "EUR", config) if trend_eur else None,
                            "cm_low_eur": low_eur,
                            "cm_is_pure_lang": True,
                        },
                    )
                )
                last_cm_alert = now_iso_cm

        if not dry_run:
            tracked_cm_pc[pid_str] = {
                "name": name,
                "date_added": cm_item.get("date_added"),
                "low_eur": low_eur,
                "trend_eur": trend_eur,
                "min_low_eur": new_min_low,
                "min_trend_eur": new_min_trend,
                "last_alert_at": last_cm_alert,
                "last_seen": now_iso_cm,
            }

    cm_pc_etbs_snapshot = sorted(
        cm_pc_etbs.values(),
        key=lambda x: str(x.get("date_added") or ""),
        reverse=True,
    )

    if not dry_run:
        if is_first_run:
            state["initialized"] = True
        state["known_stores"] = sorted(known_stores)
        state["price_history"] = price_history
        state["cardmarket_pc_etbs"] = tracked_cm_pc

    # Podsumowanie najtańszych dostępnych ofert S-tier / PC dla raportu --dry-run
    cheapest_by_sig: list[dict[str, Any]] = []
    if dry_run:
        groups: dict[str, list[dict[str, Any]]] = {}
        for item in sealed_snapshot:
            if not item["available"] or not item["priority"]:
                continue
            p_pln = item.get("approx_pln")
            sig_val = item.get("demand_sig")
            if not sig_val or p_pln is None or p_pln < min_valid_price:
                continue
            groups.setdefault(sig_val, []).append(item)
        for sig_val, grp in groups.items():
            grp.sort(key=lambda x: x["approx_pln"])
            best = grp[0]
            stores_cnt = len({x["store_name"] for x in grp})
            cm_entry = cm_idx.get(sig_val) if cm_enabled else None
            cm_trend_eur = float(cm_entry["trend_eur"]) if (cm_entry and cm_entry.get("trend_eur")) else None
            cm_trend_pln = to_pln(cm_trend_eur, "EUR", config) if cm_trend_eur else None
            cm_diff_pct = (
                ((best["approx_pln"] - cm_trend_pln) / cm_trend_pln * 100.0)
                if (cm_trend_pln and cm_trend_pln > 0)
                else None
            )
            cheapest_by_sig.append(
                {
                    "sig": sig_val,
                    "title": best["title"],
                    "store_name": best["store_name"],
                    "region": best["region"],
                    "price": best["price"],
                    "currency": best["currency"],
                    "approx_pln": best["approx_pln"],
                    "stores_count": stores_cnt,
                    "is_pc": best["is_pokemon_center"],
                    "cm_trend_eur": cm_trend_eur,
                    "cm_trend_pln": cm_trend_pln,
                    "cm_diff_pct": cm_diff_pct,
                }
            )
        cheapest_by_sig.sort(key=lambda x: (0 if x["is_pc"] else 1, -x["stores_count"], x["approx_pln"]))

    alerts = _sort_alerts(alerts)

    return {
        "alerts": alerts,
        "suppressed_first_run": suppress_alerts,
        "new_stores_baselined": new_stores_baselined,
        "baseline_news_count": baseline_news_count,
        "baseline_products_count": baseline_products_count,
        "deduped_news_count": deduped_news_count,
        "skipped_more_expensive_store": skipped_more_expensive_store,
        "skipped_more_expensive_history": skipped_more_expensive_history,
        "skipped_more_expensive_cardmarket": skipped_more_expensive_cardmarket,
        "cheapest_by_sig": cheapest_by_sig,
        "cm_pc_etbs_snapshot": cm_pc_etbs_snapshot,
        "sealed_snapshot": sealed_snapshot,
    }
