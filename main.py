"""Punkt startowy bota pokemon-radar-bot."""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from analyzer import Alert, analyze_cycle
from notifier import send_alert, send_failure_alert, send_test_notification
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
    analysis: dict[str, Any],
) -> None:
    """Wypisuje czytelny raport z przebiegu --dry-run (bez zapisu state.json)."""
    print("\n=== STATUS KANAŁÓW RSS ===")
    rss_ok = 0
    for r in rss_results:
        mark = "OK" if r.ok else "FAIL"
        if r.ok:
            rss_ok += 1
        extra = f"items={len(r.items)}" if r.ok else f"error={r.error}"
        print(f"[{mark}] ({r.status_code:3d}) {r.source_name:42s} {extra}")
    print(f"Podsumowanie RSS: {rss_ok}/{len(rss_results)} poprawnych (HTTP 200)")

    print("\n=== STATUS SKLEPÓW SHOPIFY ===")
    shop_ok = 0
    for s in shopify_results:
        mark = "OK" if s.ok else "FAIL"
        if s.ok:
            shop_ok += 1
        etag_info = "ETag" if s.etag else "brak-ETag"
        extra = f"produkty={len(s.products):2d} {etag_info}" if s.ok else f"error={s.error}"
        print(f"[{mark}] [{s.region:2s}] ({s.status_code:3d}) {s.store_name:26s} {extra}")
    print(f"Podsumowanie Shopify: {shop_ok}/{len(shopify_results)} poprawnych (HTTP 200)")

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

    print(f"\n=== PRZYKŁADOWE PRODUKTY SEALED ZE SKLEPÓW (łącznie po filtrach: {len(snapshot)}) ===")
    for store_name in sorted(by_store.keys()):
        items = by_store[store_name]
        # Pokémon Center Exclusive, priorytetowe sety oraz dostępne produkty w pierwszej kolejności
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
        for prod in items[:5]:
            prio = "💎 PC EXCLUSIVE " if prod.get("is_pokemon_center") else ("🔥 " if prod["priority"] else "")
            status = "IN STOCK" if prod["available"] else "OOS/PRE-DROP"
            price = f"{prod['price']:.2f} {prod['currency']}" if prod["price"] is not None else "brak ceny"
            print(f"  - {prio}[{prod['language']}] [{status}] {prod['title']} — {price}")


def run_cycle(
    config: dict[str, Any],
    state: dict[str, Any],
    etag_cache: dict[str, str],
    dry_run: bool = False,
    use_etag: bool = True,
) -> dict[str, Any]:
    """Wykonuje pojedynczy cykl sprawdzania RSS + sklepów Shopify."""
    timeout = int(config.get("http_timeout_seconds", 15))
    rss_workers = int(config.get("rss_max_workers", 6))
    shop_workers = int(config.get("shopify_max_workers", 8))

    rss_sources = config.get("rss_sources", [])
    shopify_stores = config.get("shopify_stores", [])

    rss_results = fetch_all_rss(
        rss_sources, etag_cache=etag_cache, max_workers=rss_workers, timeout=timeout, use_etag=use_etag
    )
    shopify_results = fetch_all_shopify(
        shopify_stores, etag_cache=etag_cache, max_workers=shop_workers, timeout=timeout, use_etag=use_etag
    )

    total_sources = len(rss_results) + len(shopify_results)
    ok_sources = sum(1 for r in rss_results if r.ok) + sum(1 for s in shopify_results if s.ok)
    not_modified_count = sum(1 for r in rss_results if r.not_modified) + sum(
        1 for s in shopify_results if s.not_modified
    )

    if not dry_run:
        _update_etag_cache(etag_cache, rss_results, shopify_results)

    analysis = analyze_cycle(
        rss_results=rss_results,
        shopify_results=shopify_results,
        state=state,
        config=config,
        dry_run=dry_run,
    )

    if dry_run:
        _print_dry_run_report(rss_results, shopify_results, analysis)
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
            details = f"Nie odpowiedziało żadne z {total_sources} źródeł (RSS + Shopify)."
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

    alerts: list[Alert] = analysis["alerts"]
    max_alerts = int(config.get("max_alerts_per_cycle", 15))
    alerts_to_send = alerts[:max_alerts]
    dropped_count = max(0, len(alerts) - len(alerts_to_send))

    sent_count = 0
    for alert in alerts_to_send:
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
        f"Alerty: {len(alerts)} (wysłano: {sent_count}) | Pominięte duplikaty newsów: {analysis['deduped_news_count']}"
    )
    return analysis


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
        run_cycle(config=config, state=state, etag_cache={}, dry_run=True, use_etag=False)
        return 0

    state = load_state(state_path)
    etag_cache: dict[str, str] = state.setdefault("etags", {})

    if args.watch:
        interval = max(15, int(args.interval))
        print(f"[WATCH] Uruchomiono pętlę monitoringu co {interval}s (Ctrl+C aby zatrzymać).")
        try:
            while True:
                run_cycle(config=config, state=state, etag_cache=etag_cache, dry_run=False, use_etag=True)
                save_state(state_path, state)
                time.sleep(interval)
        except KeyboardInterrupt:
            print("\n[WATCH] Zatrzymano bota przez użytkownika.")
            save_state(state_path, state)
            return 0

    # Pojedynczy przebieg (idealny dla GitHub Actions / cron)
    run_cycle(config=config, state=state, etag_cache=etag_cache, dry_run=False, use_etag=True)
    save_state(state_path, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
