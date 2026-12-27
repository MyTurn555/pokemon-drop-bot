"""Pobieranie oficjalnych cen Cardmarket (S3 JSON) z rozróżnieniem EN/JP.

Bezpośredni `cardmarket.com` jest za twardym Cloudflare (HTTP 403), dlatego
korzystamy z oficjalnych, publicznych eksportów dziennych na `downloads.s3.cardmarket.com`.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests

from analyzer import (
    _any_keyword_matches,
    detect_language,
    is_language_enabled,
    is_pokemon_center_exclusive,
    product_demand_signature,
)

PRODUCTS_URL = "https://downloads.s3.cardmarket.com/productCatalog/productList/products_nonsingles_6.json"
PRICE_GUIDE_URL = "https://downloads.s3.cardmarket.com/productCatalog/priceGuide/price_guide_6.json"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

# ID języków w filtrze URL na cardmarket.com (?language=...)
_CM_LANG_IDS = {
    "EN": 1,
    "JP": 7,
}


def build_cardmarket_search_url(name: str, language: str) -> str:
    """Buduje bezpośredni link do wyszukiwarki Cardmarket z filtrem języka EN lub JP."""
    lang_id = _CM_LANG_IDS.get((language or "EN").upper(), 1)
    return (
        f"https://www.cardmarket.com/en/Pokemon/Products/Search"
        f"?searchString={quote_plus(name)}&language={lang_id}"
    )


def _extract_trend_eur(guide: dict[str, Any]) -> float | None:
    """Zwraca cenę `trend` (fallback `avg`), nigdy zaniżonego `low`."""
    for key in ("trend", "avg"):
        val = guide.get(key)
        if val is None:
            continue
        try:
            fval = float(val)
        except (ValueError, TypeError):
            continue
        if fval > 0:
            return fval
    return None


def _extract_low_eur(guide: dict[str, Any]) -> float | None:
    val = guide.get("low")
    if val is None:
        return None
    try:
        fval = float(val)
    except (ValueError, TypeError):
        return None
    return fval if fval > 0 else None


def _is_cache_fresh(cache_path: Path, ttl_hours: float) -> bool:
    if not cache_path.exists():
        return False
    age_s = time.time() - cache_path.stat().st_mtime
    return age_s < max(1.0, ttl_hours) * 3600.0


def _read_cache(cache_path: Path) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Odczytuje cache `{index, pc_etbs}` (obsługuje też stary płaski format)."""
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}, {}
        if "index" in data and isinstance(data["index"], dict):
            pc_etbs = data.get("pc_etbs") if isinstance(data.get("pc_etbs"), dict) else {}
            return data["index"], pc_etbs
        return data, {}
    except (OSError, json.JSONDecodeError):
        return {}, {}


def _write_cache_atomic(
    cache_path: Path,
    index: dict[str, dict[str, Any]],
    pc_etbs: dict[str, dict[str, Any]],
) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"index": index, "pc_etbs": pc_etbs}
    fd, tmp_name = tempfile.mkstemp(prefix=".cm_cache_", suffix=".tmp", dir=str(cache_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            json.dump(payload, tmp_file, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_name, cache_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def extract_cardmarket_pc_etbs(
    products_list: list[dict[str, Any]],
    price_guides_list: list[dict[str, Any]],
    min_year: int = 2023,
) -> dict[str, dict[str, Any]]:
    """Wyciąga listę angielskich Pokémon Center Elite Trainer Box z katalogu Cardmarket S3."""
    guides_by_id: dict[int, dict[str, Any]] = {}
    for g in price_guides_list:
        if not isinstance(g, dict):
            continue
        pid = g.get("idProduct")
        if pid is not None:
            try:
                guides_by_id[int(pid)] = g
            except (ValueError, TypeError):
                continue

    pc_etbs: dict[str, dict[str, Any]] = {}
    cutoff_date = f"{min_year}-01-01"
    non_en_markers = (
        "top-trainer-box",
        "top trainer box",
        "german",
        "deutsch",
        "french",
        "italian",
        "spanish",
        "chinese",
        "korean",
        "case",
    )

    for p in products_list:
        if not isinstance(p, dict):
            continue
        name = str(p.get("name", "") or "").strip()
        if not name:
            continue
        low = name.lower()
        if not is_pokemon_center_exclusive(name):
            continue
        if "elite trainer box" not in low:
            continue
        if any(marker in low for marker in non_en_markers):
            continue

        date_added = str(p.get("dateAdded", "") or "")[:10]
        if date_added and date_added < cutoff_date:
            continue

        try:
            pid = int(p.get("idProduct"))
        except (ValueError, TypeError):
            continue

        guide = guides_by_id.get(pid) or {}
        low_eur = _extract_low_eur(guide)
        trend_eur = _extract_trend_eur(guide)
        avg_raw = guide.get("avg")
        avg_eur: float | None = None
        if avg_raw is not None:
            try:
                fv = float(avg_raw)
                avg_eur = round(fv, 2) if fv > 0 else None
            except (ValueError, TypeError):
                pass

        pc_etbs[str(pid)] = {
            "id_product": pid,
            "name": name,
            "date_added": date_added,
            "low_eur": round(low_eur, 2) if low_eur is not None else None,
            "trend_eur": round(trend_eur, 2) if trend_eur is not None else None,
            "avg_eur": avg_eur,
            # Wymuszamy filtr ?language=1 (English), żeby uniknąć niemieckich ofert na Cardmarket
            "search_url": build_cardmarket_search_url(name, "EN"),
        }

    return pc_etbs


def build_cardmarket_index_from_data(
    products_list: list[dict[str, Any]],
    price_guides_list: list[dict[str, Any]],
    config: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Buduje indeks `{demand_sig: {trend_eur, low_eur, is_pure_lang, search_url, ...}}`."""
    include_kw = config.get("sealed_include_keywords", [])
    exclude_kw = config.get("exclude_keywords", [])

    guides_by_id: dict[int, dict[str, Any]] = {}
    for g in price_guides_list:
        if not isinstance(g, dict):
            continue
        pid = g.get("idProduct")
        if pid is not None:
            try:
                guides_by_id[int(pid)] = g
            except (ValueError, TypeError):
                continue

    index: dict[str, dict[str, Any]] = {}

    for p in products_list:
        if not isinstance(p, dict):
            continue
        name = str(p.get("name", "") or "").strip()
        if not name:
            continue
        name_low = name.lower()

        # Filtrujemy wyłącznie formaty sealed i odrzucamy śmieci / obce języki
        if _any_keyword_matches(name_low, exclude_kw):
            continue
        if not _any_keyword_matches(name_low, include_kw):
            continue

        lang = detect_language(name, default_lang="EN")
        if not is_language_enabled(lang, config, is_news=False):
            continue

        try:
            pid = int(p.get("idProduct"))
        except (ValueError, TypeError):
            continue

        guide = guides_by_id.get(pid)
        if not guide:
            continue
        trend_eur = _extract_trend_eur(guide)
        if trend_eur is None:
            continue

        low_eur = _extract_low_eur(guide)
        sig = product_demand_signature(name, lang)
        if not sig:
            continue

        is_pc = is_pokemon_center_exclusive(name)
        is_pure_lang = (lang == "JP") or is_pc

        entry = {
            "id_product": pid,
            "name": name,
            "language": lang,
            "is_pure_lang": is_pure_lang,
            "trend_eur": round(trend_eur, 2),
            "low_eur": round(low_eur, 2) if low_eur is not None else None,
            "search_url": build_cardmarket_search_url(name, lang),
        }

        # Jeśli kilka wpisów CM ma tę samą sygnaturę, wybieramy ostrożniejszy (wyższy `trend`)
        prev = index.get(sig)
        if prev is None or trend_eur > float(prev["trend_eur"]):
            index[sig] = entry

    return index


def load_cardmarket_data(
    config: dict[str, Any],
    base_dir: Path,
    timeout: int = 25,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Ładuje indeks cen Cardmarket oraz listę angielskich Pokémon Center ETB (cache z TTL)."""
    if not bool(config.get("cardmarket_enabled", True)):
        return {}, {}

    cache_name = str(config.get("cardmarket_cache_file", "cardmarket_cache.json"))
    cache_path = Path(cache_name)
    if not cache_path.is_absolute():
        cache_path = base_dir / cache_path
    ttl_hours = float(config.get("cardmarket_cache_ttl_hours", 6))

    if _is_cache_fresh(cache_path, ttl_hours):
        idx, pc_etbs = _read_cache(cache_path)
        if pc_etbs:
            return idx, pc_etbs

    try:
        r_prod = requests.get(PRODUCTS_URL, headers=DEFAULT_HEADERS, timeout=timeout)
        r_price = requests.get(PRICE_GUIDE_URL, headers=DEFAULT_HEADERS, timeout=timeout)
        if r_prod.status_code != 200 or r_price.status_code != 200:
            raise RuntimeError(
                f"HTTP products={r_prod.status_code}, priceGuide={r_price.status_code}"
            )
        products_list = r_prod.json().get("products", [])
        price_guides_list = r_price.json().get("priceGuides", [])
        index = build_cardmarket_index_from_data(products_list, price_guides_list, config)
        pc_etbs = extract_cardmarket_pc_etbs(products_list, price_guides_list, min_year=2023)
        if index or pc_etbs:
            _write_cache_atomic(cache_path, index, pc_etbs)
        return index, pc_etbs
    except Exception as exc:
        print(f"[Cardmarket] Ostrzeżenie: nie udało się pobrać S3 JSON ({exc}).")
        # Bezpieczny fallback na starszy cache, żeby bot nigdy się nie wywrócił
        return _read_cache(cache_path)


def load_cardmarket_index(
    config: dict[str, Any],
    base_dir: Path,
    timeout: int = 25,
) -> dict[str, dict[str, Any]]:
    """Wrapper wstecznie kompatybilny zwracający sam indeks cenowy Cardmarket."""
    index, _ = load_cardmarket_data(config, base_dir, timeout=timeout)
    return index
