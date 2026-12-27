"""Pobieranie produktów ze sklepów Pokémon TCG opartych o Shopify (/products.json)."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any

import requests

# Standardowy nagłówek User-Agent dla czystych zapytań HTTP do sklepów Shopify
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}


@dataclass
class ShopifyProduct:
    """Pojedynczy produkt pobrany ze sklepu Shopify."""

    product_key: str
    product_id: str
    store_name: str
    region: str
    title: str
    handle: str
    url: str
    product_type: str
    vendor: str
    tags: list[str]
    available: bool
    price: float | None
    currency: str
    created_at: str | None
    updated_at: str | None


@dataclass
class ShopifyFetchResult:
    """Wynik pojedynczego zapytania do sklepu Shopify."""

    store_name: str
    region: str
    url: str
    status_code: int
    not_modified: bool = False
    ok: bool = False
    error: str | None = None
    etag: str | None = None
    products: list[ShopifyProduct] = field(default_factory=list)


def _normalize_tags(raw_tags: Any) -> list[str]:
    """Normalizuje tagi Shopify (mogą być listą lub ciągiem rozdzielonym przecinkami)."""
    if isinstance(raw_tags, list):
        return [str(t).strip() for t in raw_tags if str(t).strip()]
    if isinstance(raw_tags, str):
        return [t.strip() for t in raw_tags.split(",") if t.strip()]
    return []


def _parse_price(raw_price: Any) -> float | None:
    """Konwertuje cenę tekstową z wariantu Shopify na liczbę float."""
    if raw_price is None:
        return None
    try:
        return float(str(raw_price).replace(",", ".").strip())
    except ValueError:
        return None


def _extract_availability_and_price(variants: list[dict[str, Any]]) -> tuple[bool, float | None]:
    """Wyznacza dostępność produktu oraz najniższą cenę (preferując dostępne warianty)."""
    if not variants:
        return False, None

    available_prices: list[float] = []
    all_prices: list[float] = []
    is_available = False

    for variant in variants:
        if not isinstance(variant, dict):
            continue
        v_avail = bool(variant.get("available", False))
        v_price = _parse_price(variant.get("price"))
        if v_price is not None:
            all_prices.append(v_price)
        if v_avail:
            is_available = True
            if v_price is not None:
                available_prices.append(v_price)

    if available_prices:
        return True, min(available_prices)
    if all_prices:
        return is_available, min(all_prices)
    return is_available, None


def build_store_url(store_cfg: dict[str, Any]) -> str:
    """Buduje pełny URL do endpointu JSON produktów sklepu."""
    base_url = str(store_cfg.get("base_url", "")).rstrip("/")
    endpoint = str(store_cfg.get("products_endpoint", "/products.json?limit=50"))
    if not endpoint.startswith("/"):
        endpoint = "/" + endpoint
    return base_url + endpoint


# Delikatny odstęp między zapytaniami do sklepów Shopify (ochrona przed wspólnym limitem HTTP 429)
_SHOPIFY_LOCK = threading.Lock()
_SHOPIFY_LAST_REQ = 0.0
_SHOPIFY_MIN_INTERVAL = 0.35


def fetch_store_products(
    store_cfg: dict[str, Any],
    etag_cache: dict[str, str],
    timeout: int = 15,
    use_etag: bool = True,
) -> ShopifyFetchResult:
    """Pobiera produkty jednego sklepu Shopify z opcjonalnym cache ETag/304."""
    global _SHOPIFY_LAST_REQ
    store_name = str(store_cfg.get("name", "Unknown Store"))
    region = str(store_cfg.get("region", "EU"))
    base_url = str(store_cfg.get("base_url", "")).rstrip("/")
    currency = str(store_cfg.get("currency", ""))
    url = build_store_url(store_cfg)

    headers = dict(DEFAULT_HEADERS)
    if use_etag and url in etag_cache and etag_cache[url]:
        headers["If-None-Match"] = etag_cache[url]

    resp: requests.Response | None = None
    for attempt in range(2):
        with _SHOPIFY_LOCK:
            now = time.monotonic()
            wait_s = _SHOPIFY_MIN_INTERVAL - (now - _SHOPIFY_LAST_REQ)
            if wait_s > 0:
                time.sleep(wait_s)
            _SHOPIFY_LAST_REQ = time.monotonic()

        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            return ShopifyFetchResult(
                store_name=store_name,
                region=region,
                url=url,
                status_code=0,
                ok=False,
                error=str(exc),
            )
        if resp.status_code == 429 and attempt == 0:
            retry_after = resp.headers.get("Retry-After")
            try:
                delay = min(max(float(retry_after), 1.5), 6.0) if retry_after else 3.0
            except ValueError:
                delay = 3.0
            time.sleep(delay)
            continue
        break

    assert resp is not None
    new_etag = resp.headers.get("ETag")

    # HTTP 304: katalog nie zmienił się od ostatniego sprawdzenia
    if resp.status_code == 304:
        return ShopifyFetchResult(
            store_name=store_name,
            region=region,
            url=url,
            status_code=304,
            not_modified=True,
            ok=True,
            etag=new_etag or etag_cache.get(url),
        )

    if resp.status_code != 200:
        return ShopifyFetchResult(
            store_name=store_name,
            region=region,
            url=url,
            status_code=resp.status_code,
            ok=False,
            error=f"HTTP {resp.status_code}",
        )

    try:
        payload = resp.json()
    except ValueError as exc:
        return ShopifyFetchResult(
            store_name=store_name,
            region=region,
            url=url,
            status_code=resp.status_code,
            ok=False,
            error=f"Nieprawidłowy JSON: {exc}",
        )

    raw_products = payload.get("products")
    if not isinstance(raw_products, list):
        return ShopifyFetchResult(
            store_name=store_name,
            region=region,
            url=url,
            status_code=resp.status_code,
            ok=False,
            error="Brak listy 'products' w odpowiedzi JSON",
        )

    store_key = store_name.lower().strip()
    products: list[ShopifyProduct] = []

    for item in raw_products:
        if not isinstance(item, dict):
            continue
        product_id = str(item.get("id", "")).strip()
        title = str(item.get("title", "")).strip()
        handle = str(item.get("handle", "")).strip()
        if not product_id or not title:
            continue

        variants = item.get("variants") if isinstance(item.get("variants"), list) else []
        available, price = _extract_availability_and_price(variants)
        product_url = f"{base_url}/products/{handle}" if handle else base_url

        products.append(
            ShopifyProduct(
                product_key=f"{store_key}::{product_id}",
                product_id=product_id,
                store_name=store_name,
                region=region,
                title=title,
                handle=handle,
                url=product_url,
                product_type=str(item.get("product_type", "") or "").strip(),
                vendor=str(item.get("vendor", "") or "").strip(),
                tags=_normalize_tags(item.get("tags")),
                available=available,
                price=price,
                currency=currency,
                created_at=item.get("created_at"),
                updated_at=item.get("updated_at"),
            )
        )

    return ShopifyFetchResult(
        store_name=store_name,
        region=region,
        url=url,
        status_code=200,
        not_modified=False,
        ok=True,
        etag=new_etag,
        products=products,
    )


def fetch_all_shopify(
    stores: list[dict[str, Any]],
    etag_cache: dict[str, str],
    max_workers: int = 8,
    timeout: int = 15,
    use_etag: bool = True,
) -> list[ShopifyFetchResult]:
    """Równolegle pobiera produkty ze wszystkich aktywnych sklepów Shopify."""
    enabled_stores = [s for s in stores if s.get("enabled", True)]
    if not enabled_stores:
        return []

    results: list[ShopifyFetchResult] = []
    workers = max(1, min(max_workers, len(enabled_stores)))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(fetch_store_products, store, etag_cache, timeout, use_etag): store
            for store in enabled_stores
        }
        for future in as_completed(futures):
            results.append(future.result())

    # Zachowujemy stałą kolejność wyników według konfiguracji (czytelne logi)
    order = {str(s.get("name", "")): idx for idx, s in enumerate(enabled_stores)}
    results.sort(key=lambda r: order.get(r.store_name, 9999))
    return results
