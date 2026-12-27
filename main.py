"""Punkt startowy bota pokemon-radar-bot."""

from __future__ import annotations

import argparse
import json
import sys
import time
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from ai_analyst import analyze_product_with_ai_meta, get_gemini_api_key
from analyzer import (
    Alert,
    _any_keyword_matches,
    analyze_cycle,
    detect_language,
    is_language_enabled,
    is_pokemon_center_exclusive,
    is_pokemon_product,
    is_sealed_product,
    match_priority_set,
    product_demand_signature,
    to_pln,
)
from notifier import send_alert, send_failure_alert, send_test_notification
from sources_cardmarket import load_cardmarket_data
from sources_pl_shops import fetch_all_pl_shops
from sources_rss import RssFetchResult, fetch_all_rss
from sources_shopify import ShopifyFetchResult, fetch_all_shopify
from storage import load_state, save_state


def _configure_utf8_console() -> None:
    """Zapewnia poprawne wyświetlanie polskich znaków i emoji w Windows PowerShell."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def load_config(path: Path) -> dict[str, Any]:
    """Wczytuje plik konfiguracyjny JSON."""
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_pl_shops(config: dict[str, Any], config_path: Path) -> list[dict[str, Any]]:
    """Wczytuje listę polskich sklepów multi-engine (WooCommerce/Shoper/IdoSell)."""
    pl_file_name = str(config.get("pl_shops_file", "") or "").strip()
    if not pl_file_name:
        return []
    pl_path = Path(pl_file_name)
    if not pl_path.is_absolute():
        pl_path = config_path.parent / pl_path
    if not pl_path.exists():
        return []
    with pl_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def _update_etag_cache(
    etag_cache: dict[str, str],
    rss_results: list[RssFetchResult],
    shopify_results: list[ShopifyFetchResult],
) -> None:
    """Aktualizuje mapę ETag dla źródeł, które zwróciły nagłówek ETag."""
    for res in rss_results:
        if res.ok and res.etag:
            etag_cache[res.url] = res.etag
    for res in shopify_results:
        if res.ok and res.etag:
            etag_cache[res.url] = res.etag


def _print_dry_run_report(
    rss_results: list[RssFetchResult],
    shopify_results: list[ShopifyFetchResult],
    pl_results: list[ShopifyFetchResult],
    analysis: dict[str, Any],
) -> None:
    """Wypisuje czytelny raport z przebiegu --dry-run (bez zapisu state.json)."""
    print("\n=== STATUS KANAŁÓW RSS ===")
    rss_ok = sum(1 for r in rss_results if r.ok)
    for r in rss_results:
        mark = "OK" if r.ok else "FAIL"
        extra = f"items={len(r.items)}" if r.ok else f"error={r.error}"
        print(f"[{mark}] ({r.status_code:3d}) {r.source_name:42s} {extra}")
    print(f"Podsumowanie RSS: {rss_ok}/{len(rss_results)} poprawnych (HTTP 200)")

    print("\n=== STATUS SKLEPÓW SHOPIFY (PL + EU + UK) ===")
    shop_ok = sum(1 for s in shopify_results if s.ok)
    for s in shopify_results:
        if not s.ok:
            print(f"[FAIL] [{s.region:2s}] ({s.status_code:3d}) {s.store_name:26s} error={s.error}")
    print(f"Podsumowanie Shopify: {shop_ok}/{len(shopify_results)} poprawnych (HTTP 200)")

    print("\n=== STATUS POLSKICH SKLEPÓW MULTI-ENGINE (WooCommerce / Shoper / IdoSell) ===")
    pl_ok = sum(1 for s in pl_results if s.ok)
    pl_failed = [s for s in pl_results if not s.ok]
    pl_zero = [s for s in pl_results if s.ok and len(s.products) == 0]
    for s in pl_failed:
        print(f"[FAIL] ({s.status_code:3d}) {s.store_name:28s} {s.url} error={s.error}")
    if pl_zero:
        print(f"[WARN] Sklepy HTTP 200 z 0 sparsowanych produktów ({len(pl_zero)}):")
        for s in pl_zero:
            print(f"  - {s.store_name} ({s.url})")
    print(f"Podsumowanie PL multi-engine: {pl_ok}/{len(pl_results)} poprawnych (HTTP 200, z produktami: {pl_ok - len(pl_zero)})")

    alerts: list[Alert] = analysis["alerts"]
    news_alerts = [a for a in alerts if a.alert_type in ("reprint", "new_product_news")]
    print(f"\n=== ZNALEZIONE NEWSY (reprinty / zapowiedzi, po deduplikacji: {len(news_alerts)}, odrzucone duplikaty: {analysis['deduped_news_count']}) ===")
    if not news_alerts:
        print("(Brak świeżych newsów spełniających filtry w ostatnich 48h)")
    for a in news_alerts[:25]:
        prio = " [PC EXCLUSIVE]" if a.is_pokemon_center else (" [PRIORYTET]" if a.priority else "")
        set_txt = f" | set={a.matched_set}" if a.matched_set else ""
        pub = a.publisher or a.source_name
        print(f"- {a.badge}{prio} [{a.language}{set_txt}] {a.title}")
        print(f"  Źródło: {pub} | {a.url}")

    snapshot = analysis["sealed_snapshot"]
    by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in snapshot:
        by_store[item["store_name"]].append(item)

    pc_items = [x for x in snapshot if x.get("is_pokemon_center")]
    print(f"\n=== PODSUMOWANIE SEALED (łącznie po filtrach: {len(snapshot)} produktów z {len(by_store)} sklepów, w tym PC Exclusive: {len(pc_items)}) ===")
    if pc_items:
        print("\n💎 WYKRYTE POKÉMON CENTER EXCLUSIVE:")
        for prod in pc_items[:10]:
            status = "IN STOCK" if prod["available"] else "OOS/PRE-DROP"
            price = f"{prod['price']:.2f} {prod['currency']}" if prod["price"] is not None else "brak ceny"
            print(f"  - [{prod['region']}] {prod['store_name']} | [{status}] {prod['title']} — {price}")

    cm_pc = analysis.get("cm_pc_etbs_snapshot", [])
    if cm_pc:
        print(f"\n💎 RADAR CARDMARKET: NAJNOWSZE POKÉMON CENTER ETB (EN) (śledzone: {len(cm_pc)}):")
        for e in cm_pc[:8]:
            low_txt = f"{e['low_eur']:.0f}€ (~{to_pln(e['low_eur'], 'EUR', {}) or 0:.0f} PLN)" if e.get("low_eur") else "brak ofert"
            trend_txt = f"{e['trend_eur']:.0f}€ (~{to_pln(e['trend_eur'], 'EUR', {}) or 0:.0f} PLN)" if e.get("trend_eur") else "brak"
            print(f"  - {e.get('date_added','')} | low={low_txt:22s} | trend={trend_txt:22s} | {e['name']}")

    cheapest = analysis.get("cheapest_by_sig", [])
    if cheapest:
        print("\n🏆 NAJTAŃSZE DOSTĘPNE OFERTY DLA S-TIER SETÓW (porównanie 171 sklepów + Cardmarket):")
        for c in cheapest[:12]:
            badge = "💎 PC " if c["is_pc"] else "🔥 "
            p_txt = f"{c['price']:.2f} {c['currency']}"
            if str(c["currency"]).upper() != "PLN":
                p_txt += f" (~{c['approx_pln']:.0f} PLN)"
            cm_txt = ""
            if c.get("cm_trend_eur") is not None and c.get("cm_trend_pln") is not None:
                cm_txt = (
                    f" | CM trend: {c['cm_trend_eur']:.0f}€ (~{c['cm_trend_pln']:.0f} PLN, "
                    f"{c['cm_diff_pct']:+.0f}%)"
                )
            print(
                f"  - {badge}{p_txt} | [{c['region']}] {c['store_name']} "
                f"(sklepy: {c['stores_count']}){cm_txt} | {c['title']}"
            )

    # Pokazujemy przykładowe sklepy z największą liczbą / priorytetem (bez zalewania konsoli)
    ranked_stores = sorted(
        by_store.keys(),
        key=lambda sn: (
            0 if any(i.get("is_pokemon_center") for i in by_store[sn]) else 1,
            0 if by_store[sn][0]["region"] == "PL" else 1,
            -len(by_store[sn]),
            sn.lower(),
        ),
    )
    for store_name in ranked_stores[:25]:
        items = by_store[store_name]
        items.sort(
            key=lambda x: (
                0 if x.get("is_pokemon_center") else 1,
                0 if x["priority"] else 1,
                0 if x["available"] else 1,
                x["title"],
            )
        )
        avail_cnt = sum(1 for x in items if x["available"])
        print(f"\n* {store_name} ({items[0]['region']}) — sealed={len(items)}, dostępne={avail_cnt}")
        for prod in items[:3]:
            prio = "💎 PC EXCLUSIVE " if prod.get("is_pokemon_center") else ("🔥 " if prod["priority"] else "")
            status = "IN STOCK" if prod["available"] else "OOS/PRE-DROP"
            price = f"{prod['price']:.2f} {prod['currency']}" if prod["price"] is not None else "brak ceny"
            print(f"  - {prio}[{prod['language']}] [{status}] {prod['title']} — {price}")
    if len(ranked_stores) > 25:
        print(f"\n... (+{len(ranked_stores) - 25} kolejnych sklepów ze sealed produktami)")


def run_cycle(
    config: dict[str, Any],
    state: dict[str, Any],
    etag_cache: dict[str, str],
    pl_shops: list[dict[str, Any]] | None = None,
    cardmarket_index: dict[str, dict[str, Any]] | None = None,
    cardmarket_pc_etbs: dict[str, dict[str, Any]] | None = None,
    dry_run: bool = False,
    use_etag: bool = True,
) -> dict[str, Any]:
    """Wykonuje pojedynczy cykl sprawdzania RSS + sklepów Shopify + polskich multi-engine."""
    timeout = int(config.get("http_timeout_seconds", 15))
    rss_workers = int(config.get("rss_max_workers", 6))
    shop_workers = int(config.get("shopify_max_workers", 12))
    pl_workers = int(config.get("pl_shops_max_workers", 18))

    rss_sources = config.get("rss_sources", [])
    shopify_stores = config.get("shopify_stores", [])
    pl_stores = pl_shops or []

    rss_results = fetch_all_rss(
        rss_sources, etag_cache=etag_cache, max_workers=rss_workers, timeout=timeout, use_etag=use_etag
    )
    shopify_results = fetch_all_shopify(
        shopify_stores, etag_cache=etag_cache, max_workers=shop_workers, timeout=timeout, use_etag=use_etag
    )
    pl_results = fetch_all_pl_shops(
        pl_stores, etag_cache=etag_cache, max_workers=pl_workers, timeout=min(timeout, 12), use_etag=use_etag
    )

    all_shop_results = shopify_results + pl_results

    total_sources = len(rss_results) + len(all_shop_results)
    ok_sources = sum(1 for r in rss_results if r.ok) + sum(1 for s in all_shop_results if s.ok)
    not_modified_count = sum(1 for r in rss_results if r.not_modified) + sum(
        1 for s in all_shop_results if s.not_modified
    )

    if not dry_run:
        _update_etag_cache(etag_cache, rss_results, all_shop_results)

    analysis = analyze_cycle(
        rss_results=rss_results,
        shopify_results=all_shop_results,
        state=state,
        config=config,
        dry_run=dry_run,
        cardmarket_index=cardmarket_index,
        cardmarket_pc_etbs=cardmarket_pc_etbs,
    )

    if dry_run:
        _print_dry_run_report(rss_results, shopify_results, pl_results, analysis)
        return analysis

    # Obsługa jednorazowego alertu po N całkowicie nieudanych przebiegach
    max_failures = int(config.get("max_consecutive_failures_alert", 3))
    if total_sources > 0 and ok_sources == 0:
        state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
        print(
            f"[ALARM] Wszystkie źródła zawiodły ({state['consecutive_failures']}/{max_failures})."
        )
        if (
            state["consecutive_failures"] >= max_failures
            and not state.get("failure_alert_sent", False)
        ):
            details = f"Nie odpowiedziało żadne z {total_sources} źródeł (RSS + sklepy)."
            if send_failure_alert(config, state["consecutive_failures"], details):
                state["failure_alert_sent"] = True
    else:
        state["consecutive_failures"] = 0
        state["failure_alert_sent"] = False

    if analysis["suppressed_first_run"]:
        print(
            f"[START] Cichy pierwszy przebieg zakończony: zaindeksowano "
            f"{analysis['baseline_news_count']} newsów i {analysis['baseline_products_count']} produktów sealed. "
            f"Kolejne uruchomienia będą wysyłać tylko nowości, reprinty i restocki."
        )
        return analysis

    if analysis.get("new_stores_baselined", 0) > 0:
        print(
            f"[ONBOARDING] Cichy baseline dla {analysis['new_stores_baselined']} nowo dodanych sklepów "
            f"(łącznie zapisanych produktów w cyklu: {analysis['baseline_products_count']})."
        )

    alerts: list[Alert] = analysis["alerts"]
    max_alerts = int(config.get("max_alerts_per_cycle", 15))
    alerts_to_send = alerts[:max_alerts]
    dropped_count = max(0, len(alerts) - len(alerts_to_send))

    ai_max_calls = int(config.get("ai_max_calls_per_cycle", 5))
    ai_calls_used = 0
    sent_count = 0
    for alert in alerts_to_send:
        if (
            alert.market_ctx is not None
            and ai_calls_used < ai_max_calls
            and config.get("ai_analysis_enabled", True)
            and get_gemini_api_key()
        ):
            alert.ai_analysis, alert.ai_model = analyze_product_with_ai_meta(alert.market_ctx, config)
            ai_calls_used += 1
        print(f"[ALERT] {alert.badge} | {alert.title} ({alert.source_name})")
        if send_alert(alert, config):
            sent_count += 1
        # Delikatna pauza, żeby nie uderzyć w rate-limit Telegrama przy dużym dropie
        time.sleep(0.25)

    if dropped_count > 0:
        print(
            f"[LIMIT] Przycięto {dropped_count} mniej priorytetowych alertów "
            f"(limit max_alerts_per_cycle={max_alerts})."
        )

    print(
        f"[CYKL] Źródła OK: {ok_sources}/{total_sources} (HTTP 304: {not_modified_count}) | "
        f"Alerty: {len(alerts)} (wysłano: {sent_count}) | "
        f"Pominięte duplikaty newsów: {analysis['deduped_news_count']} | "
        f"Pominięte droższe (inne sklepy: {analysis.get('skipped_more_expensive_store', 0)}, "
        f"historia: {analysis.get('skipped_more_expensive_history', 0)}, "
        f"Cardmarket: {analysis.get('skipped_more_expensive_cardmarket', 0)})"
    )
    return analysis


_PLN_RATES = {
    "PLN": 1.0,
    "EUR": 4.30,
    "GBP": 5.10,
    "USD": 4.00,
    "CAD": 2.90,
}


def _strip_accents(text: str) -> str:
    """Usuwa znaki diakrytyczne, żeby 'pokemon' pasowało do 'Pokémon'."""
    norm = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


def _approx_pln(price: float | None, currency: str) -> float:
    if price is None:
        return float("inf")
    rate = _PLN_RATES.get((currency or "PLN").upper(), 1.0)
    return price * rate


def _matches_search(
    product: Any,
    tokens: list[str],
    config: dict[str, Any],
    all_formats: bool,
) -> tuple[bool, bool, str | None, str]:
    """Sprawdza, czy produkt pasuje do lokalnej wyszukiwarki `--search`."""
    priority_sets = config.get("priority_sets", [])
    exclude_kw = config.get("exclude_keywords", [])

    title_norm = _strip_accents(product.title)
    is_pc = is_pokemon_center_exclusive(product.title)

    # Dopasowanie wszystkich słów zapytania (z wyjątkiem 'pokemon center', gdzie łapiemy też PC ETB)
    if tokens == ["pokemon", "center"]:
        if not is_pc:
            return False, False, None, "EN"
    elif not all(tok in title_norm for tok in tokens):
        return False, False, None, "EN"

    if not all_formats:
        ok_sealed, lang, matched_set = is_sealed_product(product, config)
        if not ok_sealed:
            return False, False, None, lang
        return True, is_pc, matched_set, lang

    # Tryb rozszerzony (--all-formats): nadal pilnujemy Pokémonów, śmieci i języków
    if not is_pokemon_product(product, priority_sets):
        return False, False, None, "EN"
    title_type_low = f"{product.title} {product.product_type}".lower()
    if _any_keyword_matches(title_type_low, exclude_kw):
        return False, False, None, "EN"
    lang = detect_language(f"{product.title} {' '.join(product.tags)}", default_lang="EN")
    if not is_language_enabled(lang, config, is_news=False):
        return False, False, None, lang
    matched_set = match_priority_set(product.title, priority_sets)
    return True, is_pc, matched_set, lang


def run_search(
    config: dict[str, Any],
    pl_shops: list[dict[str, Any]],
    query: str,
    only_in_stock: bool = False,
    all_formats: bool = False,
    cardmarket_index: dict[str, dict[str, Any]] | None = None,
    with_ai: bool = False,
) -> list[dict[str, Any]]:
    """Przeszukuje na żywo wszystkie 171 sklepów PL/EU/UK pod konkretną frazę."""
    clean_query = query.strip()
    if not clean_query:
        print("Podaj niepustą frazę do wyszukania.")
        return []

    tokens = [t for t in _strip_accents(clean_query).split() if t]
    timeout = int(config.get("http_timeout_seconds", 15))
    shop_workers = int(config.get("shopify_max_workers", 12))
    pl_workers = int(config.get("pl_shops_max_workers", 18))

    print(f"\nSzukam '{clean_query}' w sklepach PL/EU/UK... (ok. 15-20 s)")
    t0 = time.monotonic()

    shopify_results = fetch_all_shopify(
        config.get("shopify_stores", []),
        etag_cache={},
        max_workers=shop_workers,
        timeout=timeout,
        use_etag=False,
    )
    pl_results = fetch_all_pl_shops(
        pl_shops,
        etag_cache={},
        max_workers=pl_workers,
        timeout=min(timeout, 12),
        use_etag=False,
        search_query=clean_query,
    )

    elapsed = time.monotonic() - t0
    all_results = shopify_results + pl_results
    ok_stores = sum(1 for r in all_results if r.ok)

    matches: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for res in all_results:
        if not res.ok:
            continue
        for prod in res.products:
            dedup_key = (prod.store_name, prod.product_id)
            if dedup_key in seen_keys:
                continue
            ok, is_pc, matched_set, lang = _matches_search(
                prod, tokens, config, all_formats=all_formats
            )
            if not ok:
                continue
            if only_in_stock and not prod.available:
                continue
            cm_idx = cardmarket_index or {}
            sig_val = product_demand_signature(prod.title, lang)
            cm_entry = cm_idx.get(sig_val) if sig_val else None
            seen_keys.add(dedup_key)
            matches.append(
                {
                    "store_name": prod.store_name,
                    "region": prod.region,
                    "title": prod.title,
                    "url": prod.url,
                    "available": prod.available,
                    "price": prod.price,
                    "currency": prod.currency or "PLN",
                    "approx_pln": _approx_pln(prod.price, prod.currency or "PLN"),
                    "is_pc": is_pc,
                    "matched_set": matched_set,
                    "language": lang,
                    "cm_entry": cm_entry,
                }
            )

    matches.sort(
        key=lambda m: (
            0 if m["available"] else 1,
            0 if m["is_pc"] else 1,
            m["approx_pln"],
            m["store_name"].lower(),
        )
    )

    avail_cnt = sum(1 for m in matches if m["available"])
    print(
        f"\n=== WYNIKI DLA: '{clean_query}' ===\n"
        f"Sprawdzone sklepy OK: {ok_stores}/{len(all_results)} | Czas: {elapsed:.1f}s | "
        f"Znalezione: {len(matches)} (dostępne teraz: {avail_cnt})\n"
    )

    if not matches:
        print("Brak dopasowań. Spróbuj krótszej frazy lub dodaj flagę --all-formats.")
        return matches

    for idx, m in enumerate(matches[:60], start=1):
        status = "✅ DOSTĘPNY" if m["available"] else "❌ BRAK"
        badge = "💎 PC " if m["is_pc"] else ("🔥 " if m["matched_set"] else "")
        if m["price"] is not None:
            price_txt = f"{m['price']:.2f} {m['currency']}"
            if m["currency"].upper() != "PLN":
                price_txt += f" (~{m['approx_pln']:.0f} PLN)"
        else:
            price_txt = "brak ceny"
        print(
            f"{idx:2d}. {status} | {badge}[{m['language']}] {price_txt} | "
            f"[{m['region']}] {m['store_name']}"
        )
        print(f"    {m['title']}")
        cm_e = m.get("cm_entry")
        if cm_e and cm_e.get("trend_eur"):
            cm_eur = float(cm_e["trend_eur"])
            cm_pln = to_pln(cm_eur, "EUR", config) or 0.0
            diff_txt = ""
            if cm_pln > 0 and m["price"] is not None and m["approx_pln"] >= 80.0:
                diff_pct = (m["approx_pln"] - cm_pln) / cm_pln * 100.0
                diff_txt = f" ({diff_pct:+.0f}%)"
            print(f"    📊 CM trend: {cm_eur:.0f} € (~{cm_pln:.0f} PLN){diff_txt} | {cm_e.get('search_url', '')}")
        print(f"    {m['url']}")

    if len(matches) > 60:
        print(f"\n... (+{len(matches) - 60} kolejnych wyników)")

    if with_ai and matches:
        best = matches[0]
        cm_idx = cardmarket_index or {}
        best_sig = product_demand_signature(best["title"], best["language"])
        in_stock_stores: set[str] = set()
        oos_stores: set[str] = set()
        other_prices: list[tuple[float, str]] = []
        for res in all_results:
            if not res.ok:
                continue
            for p in res.products:
                p_lang = detect_language(f"{p.title} {' '.join(p.tags)}", default_lang="EN")
                if product_demand_signature(p.title, p_lang) != best_sig:
                    continue
                if p.available:
                    in_stock_stores.add(p.store_name)
                    p_pln = _approx_pln(p.price, p.currency or "PLN")
                    if p.store_name != best["store_name"] and p_pln >= 80.0 and p_pln != float("inf"):
                        other_prices.append((p_pln, p.store_name))
                else:
                    oos_stores.add(p.store_name)
        other_cheapest = min(other_prices, key=lambda x: x[0]) if other_prices else None
        cm_e = best.get("cm_entry")
        cm_eur = float(cm_e["trend_eur"]) if (cm_e and cm_e.get("trend_eur")) else None
        cm_pln = to_pln(cm_eur, "EUR", config) if cm_eur else None
        ctx = {
            "title": best["title"],
            "matched_set": best.get("matched_set"),
            "language": best["language"],
            "is_pokemon_center": best["is_pc"],
            "alert_type": "wyszukiwanie lokalne",
            "store_name": best["store_name"],
            "region": best["region"],
            "price": best["price"],
            "currency": best["currency"],
            "approx_pln": best["approx_pln"] if best["approx_pln"] != float("inf") else None,
            "in_stock_stores": len(in_stock_stores),
            "oos_stores": len(oos_stores),
            "other_cheapest_pln": other_cheapest[0] if other_cheapest else None,
            "other_cheapest_store": other_cheapest[1] if other_cheapest else None,
            "cm_trend_eur": cm_eur,
            "cm_trend_pln": cm_pln,
            "cm_low_eur": cm_e.get("low_eur") if cm_e else None,
            "cm_is_pure_lang": bool(cm_e.get("is_pure_lang")) if cm_e else False,
        }
        run_ai_print(ctx, config)
    return matches


def run_ai_print(ctx: dict[str, Any], config: dict[str, Any]) -> bool:
    """Uruchamia i wypisuje analizę Gemini AI dla podanego kontekstu produktu."""
    if not get_gemini_api_key():
        print("\n[AI] Brak GEMINI_API_KEY w pliku .env.")
        return False
    print(f"\n🤖 ANALIZA AI dla: {ctx.get('title')}...")
    text, model_used = analyze_product_with_ai_meta(ctx, config)
    if not text:
        print("[AI] Nie udało się uzyskać odpowiedzi z Gemini API.")
        return False
    print(f"[Model: {model_used}]")
    print(text)
    return True


def run_interactive(
    config: dict[str, Any],
    pl_shops: list[dict[str, Any]],
    cardmarket_index: dict[str, dict[str, Any]] | None = None,
) -> int:
    """Prosty interaktywny tryb lokalnego sprawdzania sklepów (pod szukaj.bat)."""
    shortcuts = {
        "1": "pokemon center",
        "2": "prismatic evolutions",
        "3": "151",
        "4": "destined rivals",
        "5": "30th celebration",
    }
    print("=== POKEMON RADAR — LOKALNA WYSZUKIWARKA (171 SKLEPÓW PL/EU/UK) ===")
    while True:
        print("\nSkróty:")
        for k, v in shortcuts.items():
            print(f"  {k} -> {v}")
        print("  q -> wyjście")
        try:
            raw = input("\nWpisz frazę lub numer skrótu: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nDo zobaczenia!")
            return 0
        if not raw or raw.lower() in ("q", "exit", "quit"):
            print("Do zobaczenia!")
            return 0
        query = shortcuts.get(raw, raw)
        try:
            stock_ans = input("Pokazać tylko DOSTĘPNE teraz? [t/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return 0
        only_stock = stock_ans in ("t", "tak", "y", "yes")
        matches = run_search(
            config=config,
            pl_shops=pl_shops,
            query=query,
            only_in_stock=only_stock,
            all_formats=False,
            cardmarket_index=cardmarket_index,
        )
        if matches and get_gemini_api_key():
            try:
                ai_ans = input("\nPrzeanalizować najlepszą ofertę przez AI (Gemini)? [T/n]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                return 0
            if ai_ans not in ("n", "nie", "no"):
                best = matches[0]
                cm_e = best.get("cm_entry")
                cm_eur = float(cm_e["trend_eur"]) if (cm_e and cm_e.get("trend_eur")) else None
                cm_pln = to_pln(cm_eur, "EUR", config) if cm_eur else None
                run_ai_print(
                    {
                        "title": best["title"],
                        "matched_set": best.get("matched_set"),
                        "language": best["language"],
                        "is_pokemon_center": best["is_pc"],
                        "alert_type": "wyszukiwanie lokalne",
                        "store_name": best["store_name"],
                        "region": best["region"],
                        "price": best["price"],
                        "currency": best["currency"],
                        "approx_pln": best["approx_pln"] if best["approx_pln"] != float("inf") else None,
                        "in_stock_stores": sum(1 for m in matches if m["available"]),
                        "oos_stores": sum(1 for m in matches if not m["available"]),
                        "cm_trend_eur": cm_eur,
                        "cm_trend_pln": cm_pln,
                        "cm_low_eur": cm_e.get("low_eur") if cm_e else None,
                        "cm_is_pure_lang": bool(cm_e.get("is_pure_lang")) if cm_e else False,
                    },
                    config,
                )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="pokemon-radar-bot — monitoring newsów, reprintów i dropów Pokémon TCG."
    )
    parser.add_argument(
        "--config",
        default="config.json",
        help="Ścieżka do pliku konfiguracji JSON (domyślnie: config.json).",
    )
    parser.add_argument(
        "--state",
        default="state.json",
        help="Ścieżka do pliku stanu JSON (domyślnie: state.json).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Testuje realne źródła, wypisuje wyniki w konsoli; nie wysyła alertów i nie zapisuje state.json.",
    )
    parser.add_argument(
        "--test-notify",
        action="store_true",
        help="Wysyła testowe powiadomienie do włączonych kanałów (Telegram / ntfy.sh).",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Tryb lokalny ciągłego nasłuchu z cache ETag/304.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=60,
        help="Interwał w sekundach dla trybu --watch (domyślnie: 60).",
    )
    parser.add_argument(
        "--search",
        default=None,
        help="Przeszukuje na żywo wszystkie sklepy PL/EU/UK pod podaną frazę (nie zmienia state.json).",
    )
    parser.add_argument(
        "--in-stock",
        action="store_true",
        help="Z flagą --search pokazuje wyłącznie produkty dostępne teraz.",
    )
    parser.add_argument(
        "--all-formats",
        action="store_true",
        help="Z flagą --search rozluźnia filtr formatów sealed (np. dla konkretnych tinów/zestawów).",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Uruchamia interaktywną wyszukiwarkę lokalną z gotowymi skrótami.",
    )
    parser.add_argument(
        "--ai",
        action="store_true",
        help="Z flagą --search uruchamia analizę inwestycyjną Gemini AI dla najlepszej oferty.",
    )
    parser.add_argument(
        "--test-ai",
        action="store_true",
        help="Testuje połączenie z darmowym Google Gemini API na przykładowym produkcie.",
    )
    return parser.parse_args()


def main() -> int:
    _configure_utf8_console()
    load_dotenv()

    args = parse_args()
    config_path = Path(args.config)
    state_path = Path(args.state)

    if not config_path.exists():
        print(f"Błąd: nie znaleziono pliku konfiguracji {config_path}", file=sys.stderr)
        return 1

    config = load_config(config_path)
    pl_shops = load_pl_shops(config, config_path)
    if args.test_ai:
        sample_ctx = {
            "title": "Pokémon TCG: Scarlet & Violet – Destined Rivals – Elite Trainer Box",
            "matched_set": "Destined Rivals",
            "language": "EN",
            "is_pokemon_center": False,
            "alert_type": "restock",
            "store_name": "Hej Mistrzu",
            "region": "PL",
            "price": 430.0,
            "currency": "PLN",
            "approx_pln": 430.0,
            "in_stock_stores": 4,
            "oos_stores": 7,
            "other_cheapest_pln": 459.0,
            "other_cheapest_store": "Card Dojo",
            "hist_lowest_pln": 430.0,
            "cm_trend_eur": 109.0,
            "cm_trend_pln": 468.7,
            "cm_low_eur": 85.0,
            "cm_is_pure_lang": False,
        }
        return 0 if run_ai_print(sample_ctx, config) else 1

    cardmarket_index, cardmarket_pc_etbs = (
        load_cardmarket_data(config, config_path.parent)
        if config.get("cardmarket_enabled", True) and not args.test_notify
        else ({}, {})
    )

    if args.interactive:
        return run_interactive(
            config=config, pl_shops=pl_shops, cardmarket_index=cardmarket_index
        )

    if args.search is not None:
        run_search(
            config=config,
            pl_shops=pl_shops,
            query=args.search,
            only_in_stock=args.in_stock,
            all_formats=args.all_formats,
            cardmarket_index=cardmarket_index,
            with_ai=args.ai,
        )
        return 0

    if args.test_notify:
        results = send_test_notification(config)
        if not results:
            print("Brak aktywnych kanałów powiadomień w config.json.")
            return 1
        for channel, ok in results.items():
            print(f"[{channel}] {'WYSŁANO ✅' if ok else 'BŁĄD ❌'}")
        return 0 if all(results.values()) else 1

    if args.dry_run:
        state = load_state(state_path)
        run_cycle(
            config=config,
            state=state,
            etag_cache={},
            pl_shops=pl_shops,
            cardmarket_index=cardmarket_index,
            cardmarket_pc_etbs=cardmarket_pc_etbs,
            dry_run=True,
            use_etag=False,
        )
        return 0

    state = load_state(state_path)
    etag_cache: dict[str, str] = state.setdefault("etags", {})

    if args.watch:
        interval = max(15, int(args.interval))
        print(f"[WATCH] Uruchomiono pętlę monitoringu co {interval}s (Ctrl+C aby zatrzymać).")
        try:
            while True:
                run_cycle(
                    config=config,
                    state=state,
                    etag_cache=etag_cache,
                    pl_shops=pl_shops,
                    cardmarket_index=cardmarket_index,
                    cardmarket_pc_etbs=cardmarket_pc_etbs,
                    dry_run=False,
                    use_etag=True,
                )
                save_state(state_path, state)
                time.sleep(interval)
        except KeyboardInterrupt:
            print("\n[WATCH] Zatrzymano bota przez użytkownika.")
            save_state(state_path, state)
            return 0

    # Pojedynczy przebieg (idealny dla GitHub Actions / cron)
    run_cycle(
        config=config,
        state=state,
        etag_cache=etag_cache,
        pl_shops=pl_shops,
        cardmarket_index=cardmarket_index,
        cardmarket_pc_etbs=cardmarket_pc_etbs,
        dry_run=False,
        use_etag=True,
    )
    save_state(state_path, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
