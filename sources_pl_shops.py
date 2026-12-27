"""Pobieranie produktów z polskich sklepów TCG (WooCommerce, Shoper V2/Classic, IdoSell).

Wszystkie parsery zwracają ujednolicone obiekty `ShopifyProduct` / `ShopifyFetchResult`,
dzięki czemu `analyzer.py`, `notifier.py` i `storage.py` działają bez zmian dla 5 silników.
"""

from __future__ import annotations

import html
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import quote, quote_plus, urljoin

import requests

from sources_shopify import ShopifyFetchResult, ShopifyProduct

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html, application/xhtml+xml;q=0.9, */*;q=0.8",
    "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
}

_ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')
_PRICE_PLN_RE = re.compile(r"(\d[\d\s\xa0]*[,\.]\d{2})\s*(?:zł|PLN)", re.I)
_PRICE_NUM_RE = re.compile(r"(\d[\d\s\xa0]*(?:[,\.]\d{1,2})?)")

_SHOPER_BUY_RE = re.compile(r'is-buyable="1"|<buy-button|addtobasket|do koszyka|basket-add', re.I)
_SHOPER_OOS_RE = re.compile(
    r"btn_special-disabled|chwilowo niedostępny|brak towaru|powiadom|niedostępny|chwilowo brak",
    re.I,
)


def _parse_attrs(tag_attrs: str) -> dict[str, str]:
    return {k.lower(): html.unescape(v).strip() for k, v in _ATTR_RE.findall(tag_attrs)}


def _parse_float_price(raw: str | None) -> float | None:
    if not raw:
        return None
    cleaned = raw.replace("\xa0", "").replace(" ", "").replace(",", ".").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None


def _extract_pln_price(fragment: str) -> float | None:
    unescaped = html.unescape(fragment)
    m = _PRICE_PLN_RE.search(unescaped)
    if m:
        return _parse_float_price(m.group(1))
    return None


def _build_pl_url(store_cfg: dict[str, Any], search_query: str | None = None) -> str:
    base_url = str(store_cfg.get("base_url", "")).rstrip("/")
    engine = str(store_cfg.get("engine", "")).lower()
    endpoint = str(store_cfg.get("endpoint", "")).strip()
    query = (search_query or "").strip()

    if query:
        if engine == "woocommerce":
            if endpoint == "latest":
                return f"{base_url}/wp-json/wc/store/v1/products?per_page=30&orderby=date&order=desc"
            return f"{base_url}/wp-json/wc/store/v1/products?per_page=30&orderby=date&order=desc&search={quote_plus(query)}"
        if engine.startswith("shoper"):
            return f"{base_url}/pl/searchquery/{quote(query, safe='')}/1/desc/5"
        if engine == "idosell":
            return f"{base_url}/search.php?text={quote_plus(query)}&order=d"
        if engine == "prestashop":
            return f"{base_url}/szukaj?controller=search&s={quote_plus(query)}"
        if engine == "woo_html":
            return f"{base_url}/?s={quote_plus(query)}&post_type=product&orderby=date"
        if engine == "skyshop":
            return f"{base_url}/szukaj?q={quote_plus(query)}"

    if engine == "woocommerce":
        if endpoint == "search=pokemon":
            return f"{base_url}/wp-json/wc/store/v1/products?per_page=30&orderby=date&order=desc&search=pokemon"
        if endpoint == "latest" or not endpoint:
            return f"{base_url}/wp-json/wc/store/v1/products?per_page=30&orderby=date&order=desc"
        return urljoin(base_url + "/", endpoint.lstrip("/"))

    if not endpoint:
        if engine.startswith("shoper"):
            endpoint = "/pl/searchquery/pokemon/1/desc/5"
        elif engine == "idosell":
            endpoint = "/search.php?text=pokemon&order=d"
        elif engine == "prestashop":
            endpoint = "/szukaj?controller=search&s=pokemon"
        elif engine == "woo_html":
            endpoint = "/?s=pokemon&post_type=product&orderby=date"
        elif engine == "skyshop":
            endpoint = "/szukaj?q=pokemon"
    if not endpoint.startswith("/"):
        endpoint = "/" + endpoint
    return base_url + endpoint


def parse_woocommerce_products(
    payload: Any,
    store_name: str,
    region: str,
    default_currency: str,
    base_url: str,
) -> list[ShopifyProduct]:
    """Parsuje odpowiedź publicznego API WooCommerce Store v1."""
    if not isinstance(payload, list):
        return []

    store_key = store_name.lower().strip()
    products: list[ShopifyProduct] = []

    for item in payload:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id", "")).strip()
        title = html.unescape(str(item.get("name", "") or "")).strip()
        if not pid or not title:
            continue

        prices = item.get("prices") if isinstance(item.get("prices"), dict) else {}
        raw_price = prices.get("price")
        minor_raw = prices.get("currency_minor_unit", 2)
        price: float | None = None
        if raw_price is not None and str(raw_price).strip() != "":
            try:
                minor = int(minor_raw if minor_raw is not None else 2)
                price = int(str(raw_price).strip()) / (10**minor)
            except (ValueError, TypeError):
                price = _parse_float_price(str(raw_price))

        currency = str(prices.get("currency_code") or default_currency or "PLN").strip()
        available = bool(item.get("is_in_stock", False))
        url = str(item.get("permalink") or base_url).strip()

        tags: list[str] = []
        cats = item.get("categories") if isinstance(item.get("categories"), list) else []
        for c in cats:
            if isinstance(c, dict) and c.get("name"):
                tags.append(html.unescape(str(c["name"])).strip())
        raw_tags = item.get("tags") if isinstance(item.get("tags"), list) else []
        for t in raw_tags:
            if isinstance(t, dict) and t.get("name"):
                tags.append(html.unescape(str(t["name"])).strip())

        product_type = tags[0] if tags else ""
        handle = str(item.get("slug") or pid).strip()

        products.append(
            ShopifyProduct(
                product_key=f"{store_key}::{pid}",
                product_id=pid,
                store_name=store_name,
                region=region,
                title=title,
                handle=handle,
                url=url,
                product_type=product_type,
                vendor="",
                tags=tags,
                available=available,
                price=price,
                currency=currency,
                created_at=None,
                updated_at=None,
            )
        )
    return products


def parse_shoper_v2_html(
    html_text: str,
    store_name: str,
    region: str,
    default_currency: str,
    base_url: str,
) -> list[ShopifyProduct]:
    """Parsuje nowoczesny szablon Shoper Storefront V2 (`<product-tile>` / `<product-link>`)."""
    store_key = store_name.lower().strip()
    products: list[ShopifyProduct] = []
    seen_ids: set[str] = set()

    # Preferujemy pełne kafelki `<product-tile>...</product-tile>`
    blocks = re.findall(r"<product-tile\b[^>]*>.*?</product-tile>", html_text, re.S | re.I)
    if not blocks:
        # Fallback: dzielimy po znaczniku `<product-link`
        parts = re.split(r"(?=<product-link\b)", html_text, flags=re.I)
        blocks = [p for p in parts[1:] if "<product-link" in p[:40].lower()]

    for block in blocks:
        # Atrybuty produktu mogą leżeć na `<product-tile>` lub na `<product-link>`
        attrs: dict[str, str] = {}
        tile_open = re.match(r"<product-tile\b([^>]*)>", block, re.I)
        if tile_open:
            attrs.update(_parse_attrs(tile_open.group(1)))
        link_open = re.search(r"<product-link\b([^>]*)>", block, re.I)
        if link_open:
            for k, v in _parse_attrs(link_open.group(1)).items():
                attrs.setdefault(k, v)

        pid = (attrs.get("product-id") or attrs.get("id") or "").strip()
        title = (attrs.get("name") or "").strip()
        if not pid or not title or pid in seen_ids:
            continue
        seen_ids.add(pid)

        href_match = re.search(r'href="(/pl/p/[^"]+)"', block, re.I)
        if not href_match:
            href_match = re.search(r'product-path="(/pl/p/[^"]+)"', block, re.I)
        href = html.unescape(href_match.group(1)).strip() if href_match else ""
        url = urljoin(base_url.rstrip("/") + "/", href.lstrip("/")) if href else base_url

        price = _parse_float_price(attrs.get("price"))
        if price is None:
            price = _extract_pln_price(block)

        currency = (attrs.get("currency") or default_currency or "PLN").strip()
        vendor = (attrs.get("producer") or "").strip()
        category = (attrs.get("category") or "").strip()

        has_buy = bool(_SHOPER_BUY_RE.search(block))
        has_oos = bool(_SHOPER_OOS_RE.search(block))
        available = has_buy and not has_oos

        tags = [t for t in (category, vendor) if t]

        products.append(
            ShopifyProduct(
                product_key=f"{store_key}::{pid}",
                product_id=pid,
                store_name=store_name,
                region=region,
                title=title,
                handle=href or pid,
                url=url,
                product_type=category,
                vendor=vendor,
                tags=tags,
                available=available,
                price=price,
                currency=currency,
                created_at=None,
                updated_at=None,
            )
        )
    return products


def parse_shoper_classic_html(
    html_text: str,
    store_name: str,
    region: str,
    default_currency: str,
    base_url: str,
) -> list[ShopifyProduct]:
    """Parsuje klasyczny szablon Shoper (`data-product-id="..."`)."""
    store_key = store_name.lower().strip()
    products: list[ShopifyProduct] = []
    seen_ids: set[str] = set()

    parts = re.split(r'(?=data-product-id="\d+")', html_text, flags=re.I)
    for block in parts[1:]:
        pid_m = re.match(r'data-product-id="(\d+)"', block, re.I)
        if not pid_m:
            continue
        pid = pid_m.group(1)
        if pid in seen_ids:
            continue

        # Ograniczamy zasięg bloku do pojedynczej karty produktu
        snippet = block[:4500]
        href_m = re.search(r'<a\b[^>]*href="(/pl/p/[^"]+)"[^>]*title="([^"]+)"', snippet, re.I)
        if not href_m:
            href_m = re.search(r'<a\b[^>]*title="([^"]+)"[^>]*href="(/pl/p/[^"]+)"', snippet, re.I)
            if href_m:
                raw_title, href = href_m.group(1), href_m.group(2)
            else:
                link_only = re.search(r'href="(/pl/p/[^"]+)"', snippet, re.I)
                name_only = re.search(r'class="[^"]*productname[^"]*"[^>]*>([^<]+)<', snippet, re.I)
                if not link_only or not name_only:
                    continue
                href, raw_title = link_only.group(1), name_only.group(1)
        else:
            href, raw_title = href_m.group(1), href_m.group(2)

        title = html.unescape(raw_title).strip()
        if not title:
            continue
        seen_ids.add(pid)

        url = urljoin(base_url.rstrip("/") + "/", html.unescape(href).lstrip("/"))
        price = _extract_pln_price(snippet)

        cat_m = re.search(r'data-category="([^"]*)"', snippet, re.I)
        prod_m = re.search(r'data-producer="([^"]*)"', snippet, re.I)
        category = html.unescape(cat_m.group(1)).strip() if cat_m else ""
        vendor = html.unescape(prod_m.group(1)).strip() if prod_m else ""

        has_buy = bool(_SHOPER_BUY_RE.search(snippet))
        has_oos = bool(_SHOPER_OOS_RE.search(snippet))
        available = has_buy and not has_oos

        tags = [t for t in (category, vendor) if t]

        products.append(
            ShopifyProduct(
                product_key=f"{store_key}::{pid}",
                product_id=pid,
                store_name=store_name,
                region=region,
                title=title,
                handle=href,
                url=url,
                product_type=category,
                vendor=vendor,
                tags=tags,
                available=available,
                price=price,
                currency=default_currency or "PLN",
                created_at=None,
                updated_at=None,
            )
        )
    return products


def parse_idosell_html(
    html_text: str,
    store_name: str,
    region: str,
    default_currency: str,
    base_url: str,
) -> list[ShopifyProduct]:
    """Parsuje listę wyników wyszukiwania w sklepach IdoSell (`data-product_id="..."`)."""
    store_key = store_name.lower().strip()
    products: list[ShopifyProduct] = []
    seen_ids: set[str] = set()

    parts = re.split(r'(?=<div[^>]+data-product_id="\d+")', html_text, flags=re.I)
    for block in parts[1:]:
        pid_m = re.search(r'data-product_id="(\d+)"', block[:350], re.I)
        if not pid_m:
            continue
        pid = pid_m.group(1)
        if pid in seen_ids:
            continue

        snippet = block[:4500]
        # Preferujemy link nazwy produktu, fallback na link ikony
        link_m = re.search(
            r'<a\b[^>]*class="[^"]*product__name[^"]*"[^>]*href="([^"]+)"[^>]*title="([^"]*)"',
            snippet,
            re.I,
        )
        if not link_m:
            link_m = re.search(
                r'<a\b[^>]*class="[^"]*product__name[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
                snippet,
                re.I | re.S,
            )
        if not link_m:
            link_m = re.search(
                r'<a\b[^>]*class="[^"]*product__icon[^"]*"[^>]*href="([^"]+)"[^>]*title="([^"]+)"',
                snippet,
                re.I,
            )
        if not link_m:
            continue

        href = html.unescape(link_m.group(1)).strip()
        raw_title = re.sub(r"<[^>]+>", " ", link_m.group(2))
        title = re.sub(r"\s+", " ", html.unescape(raw_title)).strip()
        if not title:
            continue
        seen_ids.add(pid)

        url = urljoin(base_url.rstrip("/") + "/", href)
        price: float | None = None
        price_block = re.search(r'class="price\s+--main"[^>]*>(.*?)</strong', snippet, re.I | re.S)
        if price_block:
            price = _extract_pln_price(price_block.group(1))
            if price is None:
                m_num = _PRICE_NUM_RE.search(price_block.group(1))
                if m_num:
                    price = _parse_float_price(m_num.group(1))
        if price is None:
            price = _extract_pln_price(snippet)

        snip_low = snippet.lower()
        is_disabled = (
            'data-product_disable="true"' in snip_low
            or "--disable" in snip_low
            or "chwilowo niedostępny" in snip_low
            or "brak towaru" in snip_low
            or "wyprzedan" in snip_low
        )
        available = not is_disabled

        products.append(
            ShopifyProduct(
                product_key=f"{store_key}::{pid}",
                product_id=pid,
                store_name=store_name,
                region=region,
                title=title,
                handle=pid,
                url=url,
                product_type="",
                vendor="",
                tags=[],
                available=available,
                price=price,
                currency=default_currency or "PLN",
                created_at=None,
                updated_at=None,
            )
        )
    return products


def parse_prestashop_html(
    html_text: str,
    store_name: str,
    region: str,
    default_currency: str,
    base_url: str,
    json_prices: dict[str, float] | None = None,
) -> list[ShopifyProduct]:
    """Parsuje listę wyników wyszukiwania w sklepach PrestaShop (`data-id-product`)."""
    store_key = store_name.lower().strip()
    products: list[ShopifyProduct] = []
    seen_ids: set[str] = set()

    parts = re.split(r'(?=data-id-product="\d+")', html_text, flags=re.I)
    for block in parts[1:]:
        pid_m = re.match(r'data-id-product="(\d+)"', block, re.I)
        if not pid_m:
            continue
        pid = pid_m.group(1)
        if pid in seen_ids:
            continue

        snippet = block[:4500]
        href = ""
        title = ""

        # Preferujemy nagłówek tytułu produktu (h2/h3/h4/h5 ... title ... > <a>)
        title_m = re.search(
            r'<h[2-5][^>]*class="[^"]*title[^"]*"[^>]*>\s*<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            snippet,
            re.I | re.S,
        )
        if title_m:
            href = html.unescape(title_m.group(1)).strip()
            raw_title = re.sub(r"<[^>]+>", " ", title_m.group(2))
            title = re.sub(r"\s+", " ", html.unescape(raw_title)).strip()
        else:
            thumb_m = re.search(
                r'<a\b[^>]*href="([^"]+)"[^>]*class="[^"]*product-thumbnail[^"]*"[^>]*>(.*?)</a>',
                snippet,
                re.I | re.S,
            )
            if not thumb_m:
                thumb_m = re.search(
                    r'<a\b[^>]*class="[^"]*product-thumbnail[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
                    snippet,
                    re.I | re.S,
                )
            if thumb_m:
                href = html.unescape(thumb_m.group(1)).strip()
                alt_m = re.search(r'(?:title|alt)="([^"]+)"', thumb_m.group(2), re.I)
                if alt_m:
                    title = html.unescape(alt_m.group(1)).strip()

        if not title or not href:
            continue
        seen_ids.add(pid)

        url = urljoin(base_url.rstrip("/") + "/", href)

        # Cena: preferujemy dokładną liczbę `price_amount` z JSON PrestaShop (chroni przed etykietą "Oszczędzasz X zł"),
        # a dopiero w razie jej braku parsujemy HTML.
        price: float | None = json_prices.get(pid) if json_prices else None
        if price is None:
            for price_pat in (
                r'class="[^"]*current-price-discount[^"]*"[^>]*>([^<]+)<',
                r'class="[^"]*price--listing[^"]*"[^>]*>([^<]+)<',
                r'<span[^>]*class="[^"]*\bprice\b[^"]*"[^>]*>([^<]+)<',
            ):
                pm = re.search(price_pat, snippet, re.I)
                if pm:
                    price = _extract_pln_price(pm.group(1))
                    if price is not None:
                        break
        if price is None:
            price = _extract_pln_price(snippet)

        snip_low = snippet.lower()
        is_oos = (
            "out-of-stock" in snip_low
            or "brak w magazynie" in snip_low
            or "chwilowo brak" in snip_low
            or "produkt niedostępny" in snip_low
            or "niedostępny" in snip_low
            or bool(re.search(r'class="[^"]*add-to-cart[^"]*"[^>]*\bdisabled\b', snippet, re.I))
        )

        products.append(
            ShopifyProduct(
                product_key=f"{store_key}::{pid}",
                product_id=pid,
                store_name=store_name,
                region=region,
                title=title,
                handle=pid,
                url=url,
                product_type="",
                vendor="",
                tags=[],
                available=not is_oos,
                price=price,
                currency=default_currency or "PLN",
                created_at=None,
                updated_at=None,
            )
        )
    return products


def parse_woo_html(
    html_text: str,
    store_name: str,
    region: str,
    default_currency: str,
    base_url: str,
) -> list[ShopifyProduct]:
    """Parsuje HTML wyników wyszukiwania WooCommerce (`type-product post-ID`)."""
    store_key = store_name.lower().strip()
    products: list[ShopifyProduct] = []
    seen_ids: set[str] = set()

    parts = re.split(r'(?=class="[^"]*\btype-product\b[^"]*\bpost-\d+)', html_text, flags=re.I)
    for block in parts[1:]:
        cls_m = re.match(r'class="([^"]*)"', block, re.I)
        if not cls_m:
            continue
        cls_str = cls_m.group(1)
        pid_m = re.search(r"\bpost-(\d+)\b", cls_str)
        if not pid_m:
            continue
        pid = pid_m.group(1)
        if pid in seen_ids:
            continue

        snippet = block[:4500]
        href = ""
        url_m = re.search(
            r'<a\b[^>]*href="(https?://[^"]+/(?:produkt|product)/[^"]+)"',
            snippet,
            re.I,
        )
        if not url_m:
            url_m = re.search(
                r'<a\b[^>]*href="([^"]+)"[^>]*class="[^"]*woocommerce-LoopProduct-link[^"]*"',
                snippet,
                re.I,
            )
        if not url_m:
            url_m = re.search(
                r'<a\b[^>]*class="[^"]*woocommerce-LoopProduct-link[^"]*"[^>]*href="([^"]+)"',
                snippet,
                re.I,
            )
        if url_m:
            href = html.unescape(url_m.group(1)).strip()

        title = ""
        t_m = re.search(
            r'<h[23][^>]*class="[^"]*(?:woocommerce-loop-product__title|wd-entities-title|product-title)[^"]*"[^>]*>(.*?)</h[23]>',
            snippet,
            re.I | re.S,
        )
        if t_m:
            raw_title = re.sub(r"<[^>]+>", " ", t_m.group(1))
            title = re.sub(r"\s+", " ", html.unescape(raw_title)).strip()
        if not title:
            alt_m = re.search(r'<img\b[^>]*alt="([^"]{4,})"', snippet, re.I)
            if alt_m:
                title = html.unescape(alt_m.group(1)).strip()
        if not title or not href:
            continue
        seen_ids.add(pid)

        url = urljoin(base_url.rstrip("/") + "/", href)

        # Cena promocyjna (<ins>) ma pierwszeństwo przed przekreśloną
        price: float | None = None
        ins_m = re.search(r"<ins\b[^>]*>(.*?)</ins>", snippet, re.I | re.S)
        if ins_m:
            price = _extract_pln_price(re.sub(r"<[^>]+>", " ", ins_m.group(1)))
        if price is None:
            price = _extract_pln_price(re.sub(r"<[^>]+>", " ", snippet))

        cls_low = cls_str.lower()
        snip_low = snippet.lower()
        if "outofstock" in cls_low:
            available = False
        elif "instock" in cls_low:
            available = True
        else:
            available = not any(x in snip_low for x in ("out-of-stock", "niedostępny", "brak towaru"))

        products.append(
            ShopifyProduct(
                product_key=f"{store_key}::{pid}",
                product_id=pid,
                store_name=store_name,
                region=region,
                title=title,
                handle=pid,
                url=url,
                product_type="",
                vendor="",
                tags=[],
                available=available,
                price=price,
                currency=default_currency or "PLN",
                created_at=None,
                updated_at=None,
            )
        )
    return products


def parse_skyshop_html(
    html_text: str,
    store_name: str,
    region: str,
    default_currency: str,
    base_url: str,
) -> list[ShopifyProduct]:
    """Parsuje listę wyników wyszukiwania w sklepach Sky-Shop (`c-product-box`)."""
    store_key = store_name.lower().strip()
    products: list[ShopifyProduct] = []
    seen_ids: set[str] = set()

    parts = re.split(r'(?=<div[^>]+class="[^"]*\bc-product-box\b[^"]*"[^>]*data-id="\d+")', html_text, flags=re.I)
    for block in parts[1:]:
        open_m = re.match(r"<div\b([^>]*)>", block, re.I)
        if not open_m:
            continue
        attrs = _parse_attrs(open_m.group(1))
        pid = attrs.get("data-id", "").strip()
        if not pid or pid in seen_ids:
            continue
        category = attrs.get("data-category", "").strip()

        snippet = block[:4500]
        href = ""
        url_m = re.search(
            r'<a\b[^>]*href="([^"]+)"[^>]*class="[^"]*js-product-scope-url[^"]*"',
            snippet,
            re.I,
        )
        if not url_m:
            url_m = re.search(r'<a\b[^>]*href="([^"]+)"', snippet, re.I)
        if url_m:
            href = html.unescape(url_m.group(1)).strip()

        title = ""
        t_m = re.search(r'class="[^"]*c-product-box__title[^"]*"[^>]*>(.*?)</', snippet, re.I | re.S)
        if t_m:
            title = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t_m.group(1)))).strip()
        if not title:
            attr_t = re.search(r'(?:title|alt)="([^"]{4,})"', snippet, re.I)
            if attr_t:
                title = html.unescape(attr_t.group(1)).strip()

        if not title or not href:
            continue
        seen_ids.add(pid)

        url = urljoin(base_url.rstrip("/") + "/", href)
        price: float | None = None
        pr_m = re.search(r'class="[^"]*c-product-box__prices[^"]*"[^>]*>(.*?)</div>\s*</div>', snippet, re.I | re.S)
        if pr_m:
            price = _extract_pln_price(re.sub(r"<[^>]+>", " ", pr_m.group(1)))
        if price is None:
            price = _extract_pln_price(re.sub(r"<[^>]+>", " ", snippet))

        snip_low = snippet.lower()
        is_oos = any(
            x in snip_low
            for x in ("niedostępny", "brak towaru", "wyprzedan", "out-of-stock", "powiadom")
        )

        products.append(
            ShopifyProduct(
                product_key=f"{store_key}::{pid}",
                product_id=pid,
                store_name=store_name,
                region=region,
                title=title,
                handle=pid,
                url=url,
                product_type=category,
                vendor="",
                tags=[category] if category else [],
                available=not is_oos,
                price=price,
                currency=default_currency or "PLN",
                created_at=None,
                updated_at=None,
            )
        )
    return products


def fetch_pl_shop(
    store_cfg: dict[str, Any],
    etag_cache: dict[str, str],
    timeout: int = 12,
    use_etag: bool = True,
    search_query: str | None = None,
) -> ShopifyFetchResult:
    """Pobiera produkty z jednego polskiego sklepu (WooCommerce / Shoper / IdoSell / Presta / Sky-Shop)."""
    store_name = str(store_cfg.get("name", "Unknown PL Shop"))
    region = str(store_cfg.get("region", "PL"))
    currency = str(store_cfg.get("currency", "PLN"))
    base_url = str(store_cfg.get("base_url", "")).rstrip("/")
    engine = str(store_cfg.get("engine", "")).lower().strip()
    url = _build_pl_url(store_cfg, search_query=search_query)

    headers = dict(DEFAULT_HEADERS)
    if use_etag and url in etag_cache and etag_cache[url]:
        headers["If-None-Match"] = etag_cache[url]

    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        return ShopifyFetchResult(
            store_name=store_name,
            region=region,
            url=url,
            status_code=0,
            ok=False,
            error=str(exc)[:140],
        )

    new_etag = resp.headers.get("ETag")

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

    if engine == "woocommerce":
        try:
            payload = resp.json()
        except ValueError as exc:
            return ShopifyFetchResult(
                store_name=store_name,
                region=region,
                url=url,
                status_code=200,
                ok=False,
                error=f"Nieprawidłowy JSON WooCommerce: {exc}",
            )
        products = parse_woocommerce_products(payload, store_name, region, currency, base_url)
    elif engine == "shoper_v2":
        products = parse_shoper_v2_html(resp.text, store_name, region, currency, base_url)
    elif engine == "shoper_classic":
        products = parse_shoper_classic_html(resp.text, store_name, region, currency, base_url)
    elif engine == "idosell":
        products = parse_idosell_html(resp.text, store_name, region, currency, base_url)
    elif engine == "prestashop":
        # Wiele sklepów PrestaShop zwraca JSON z polem `rendered_products` (HTML listy)
        # oraz dokładnym `price_amount` w liście `products`
        html_body = resp.text
        json_prices: dict[str, float] = {}
        ct = resp.headers.get("Content-Type", "").lower()
        if "application/json" in ct or resp.text.lstrip().startswith("{"):
            try:
                js = resp.json()
                if isinstance(js, dict):
                    if isinstance(js.get("rendered_products"), str):
                        html_body = js["rendered_products"]
                    raw_ps_prods = js.get("products")
                    if isinstance(raw_ps_prods, list):
                        for pp in raw_ps_prods:
                            if not isinstance(pp, dict):
                                continue
                            pid_ps = str(pp.get("id_product", "") or "").strip()
                            amt = pp.get("price_amount")
                            if pid_ps and amt is not None:
                                try:
                                    fval = float(amt)
                                    if fval > 0:
                                        json_prices[pid_ps] = fval
                                except (ValueError, TypeError):
                                    pass
            except ValueError:
                pass
        products = parse_prestashop_html(
            html_body, store_name, region, currency, base_url, json_prices=json_prices
        )
    elif engine == "woo_html":
        products = parse_woo_html(resp.text, store_name, region, currency, base_url)
    elif engine == "skyshop":
        products = parse_skyshop_html(resp.text, store_name, region, currency, base_url)
    else:
        return ShopifyFetchResult(
            store_name=store_name,
            region=region,
            url=url,
            status_code=200,
            ok=False,
            error=f"Nieznany silnik sklepu: {engine}",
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


def fetch_all_pl_shops(
    stores: list[dict[str, Any]],
    etag_cache: dict[str, str],
    max_workers: int = 18,
    timeout: int = 12,
    use_etag: bool = True,
    search_query: str | None = None,
) -> list[ShopifyFetchResult]:
    """Równolegle pobiera produkty ze wszystkich aktywnych polskich sklepów multi-engine."""
    enabled_stores = [s for s in stores if s.get("enabled", True)]
    if not enabled_stores:
        return []

    results: list[ShopifyFetchResult] = []
    workers = max(1, min(max_workers, len(enabled_stores)))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(
                fetch_pl_shop, store, etag_cache, timeout, use_etag, search_query
            ): store
            for store in enabled_stores
        }
        for future in as_completed(futures):
            results.append(future.result())

    order = {str(s.get("name", "")): idx for idx, s in enumerate(enabled_stores)}
    results.sort(key=lambda r: order.get(r.store_name, 9999))
    return results
