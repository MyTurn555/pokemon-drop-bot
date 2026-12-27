"""Pobieranie i parsowanie kanałów RSS 2.0 oraz Atom (bez zewnętrznego feedparser)."""

from __future__ import annotations

import hashlib
import html
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import requests

# Przestrzeń nazw Atom 1.0
ATOM_NS = "{http://www.w3.org/2005/Atom}"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


@dataclass
class NewsItem:
    """Pojedynczy wpis z kanału RSS lub Atom."""

    news_id: str
    source_name: str
    lang: str
    title: str
    raw_title: str
    publisher: str
    url: str
    published_at: datetime | None
    summary: str
    require_tcg_context: bool = False


@dataclass
class RssFetchResult:
    """Wynik pobrania pojedynczego kanału RSS/Atom."""

    source_name: str
    url: str
    status_code: int
    not_modified: bool = False
    ok: bool = False
    error: str | None = None
    etag: str | None = None
    items: list[NewsItem] = field(default_factory=list)


def clean_google_news_title(raw_title: str) -> tuple[str, str]:
    """Odcina nazwę wydawcy po ostatnim ' - ' w tytule Google News RSS.

    Dzięki temu nazwa portalu (np. ' - PokeBeach' lub ' - RestockWatch')
    nie wywołuje fałszywych dopasowań słów kluczowych.
    """
    text = raw_title.strip()
    if " - " in text:
        clean_title, publisher = text.rsplit(" - ", 1)
        clean_title = clean_title.strip()
        publisher = publisher.strip()
        if clean_title:
            return clean_title, publisher
    return text, ""


def _strip_html(raw: str) -> str:
    """Usuwa tagi HTML i normalizuje białe znaki."""
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    no_tags = _HTML_TAG_RE.sub(" ", unescaped)
    return _WS_RE.sub(" ", no_tags).strip()


def _parse_datetime(raw_date: str | None) -> datetime | None:
    """Parsuje daty RFC 2822 (RSS) oraz ISO-8601 (Atom) do strefy UTC."""
    if not raw_date:
        return None
    text = raw_date.strip()
    if not text:
        return None

    # Próba 1: format RFC 2822 (standard RSS 2.0)
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        pass

    # Próba 2: format ISO-8601 (standard Atom)
    try:
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _make_news_id(url: str, clean_title: str) -> str:
    """Tworzy stabilny identyfikator sha1 dla artykułu."""
    basis = (url.strip() or clean_title.strip().lower()).encode("utf-8", errors="ignore")
    return hashlib.sha1(basis).hexdigest()


def _find_text(element: ET.Element, *tags: str) -> str:
    """Zwraca tekst pierwszego pasującego dziecka XML."""
    for tag in tags:
        child = element.find(tag)
        if child is not None and child.text:
            return child.text.strip()
    return ""


def parse_feed_xml(xml_bytes: bytes, source_cfg: dict[str, Any]) -> list[NewsItem]:
    """Parsuje XML w formacie RSS 2.0 lub Atom do listy obiektów NewsItem."""
    source_name = str(source_cfg.get("name", "RSS Feed"))
    lang = str(source_cfg.get("lang", "EN")).upper()
    is_google_news = bool(source_cfg.get("is_google_news", False))
    require_tcg_context = bool(source_cfg.get("require_tcg_context", False))

    root = ET.fromstring(xml_bytes)
    items: list[NewsItem] = []

    rss_items = root.findall(".//item")
    if rss_items:
        for entry in rss_items:
            raw_title = html.unescape(_find_text(entry, "title"))
            desc_raw = _find_text(
                entry,
                "description",
                "{http://purl.org/rss/1.0/modules/content/}encoded",
            )
            # Bluesky RSS zostawia pusty `<title>` i wrzuca treść posta w `<description>`
            if not raw_title and desc_raw:
                clean_desc = _strip_html(desc_raw)
                first_line = clean_desc.splitlines()[0].strip() if clean_desc else ""
                raw_title = (first_line or clean_desc)[:180].strip()
            if not raw_title:
                continue

            publisher = ""
            if is_google_news:
                clean_title, publisher = clean_google_news_title(raw_title)
                src_el = entry.find("source")
                if not publisher and src_el is not None and src_el.text:
                    publisher = src_el.text.strip()
            else:
                clean_title = raw_title

            url = _find_text(entry, "link", "guid")
            pub_raw = _find_text(
                entry,
                "pubDate",
                "{http://purl.org/dc/elements/1.1/}date",
            )

            # W Google News opis bywa powtórzeniem tytułu z wydawcą, więc nie szukamy w nim ślepo
            summary = "" if is_google_news else _strip_html(desc_raw)[:600]

            items.append(
                NewsItem(
                    news_id=_make_news_id(url, clean_title),
                    source_name=source_name,
                    lang=lang,
                    title=clean_title,
                    raw_title=raw_title,
                    publisher=publisher or source_name,
                    url=url,
                    published_at=_parse_datetime(pub_raw),
                    summary=summary,
                    require_tcg_context=require_tcg_context,
                )
            )
        return items

    # Format Atom (np. blogi Shopify: /blogs/news.atom)
    atom_entries = root.findall(f".//{ATOM_NS}entry")
    for entry in atom_entries:
        raw_title = html.unescape(_find_text(entry, f"{ATOM_NS}title"))
        if not raw_title:
            continue

        clean_title, publisher = (
            clean_google_news_title(raw_title) if is_google_news else (raw_title, source_name)
        )

        # Wybieramy link alternate lub pierwszy dostępny href
        url = ""
        for link_el in entry.findall(f"{ATOM_NS}link"):
            href = (link_el.attrib.get("href") or "").strip()
            rel = (link_el.attrib.get("rel") or "alternate").strip()
            if href and rel == "alternate":
                url = href
                break
            if href and not url:
                url = href
        if not url:
            url = _find_text(entry, f"{ATOM_NS}id")

        pub_raw = _find_text(entry, f"{ATOM_NS}published", f"{ATOM_NS}updated")
        desc_raw = _find_text(entry, f"{ATOM_NS}summary", f"{ATOM_NS}content")
        summary = "" if is_google_news else _strip_html(desc_raw)[:600]

        items.append(
            NewsItem(
                news_id=_make_news_id(url, clean_title),
                source_name=source_name,
                lang=lang,
                title=clean_title,
                raw_title=raw_title,
                publisher=publisher or source_name,
                url=url,
                published_at=_parse_datetime(pub_raw),
                summary=summary,
                require_tcg_context=require_tcg_context,
            )
        )

    return items


# Limit równoległości dla news.google.com, żeby uniknąć chwilowych błędów HTTP 429
_GNEWS_LOCK = threading.Lock()
_GNEWS_LAST_REQUEST = 0.0
_GNEWS_MIN_INTERVAL = 1.2


def fetch_rss_feed(
    source_cfg: dict[str, Any],
    etag_cache: dict[str, str],
    timeout: int = 15,
    use_etag: bool = True,
) -> RssFetchResult:
    """Pobiera i parsuje pojedynczy kanał RSS/Atom z opcjonalnym cache ETag/304."""
    global _GNEWS_LAST_REQUEST
    source_name = str(source_cfg.get("name", "RSS Feed"))
    url = str(source_cfg.get("url", "")).strip()

    headers = dict(DEFAULT_HEADERS)
    if use_etag and url in etag_cache and etag_cache[url]:
        headers["If-None-Match"] = etag_cache[url]

    # Delikatny odstęp między zapytaniami do Google News RSS chroni przed HTTP 429
    if "news.google.com" in url:
        with _GNEWS_LOCK:
            now = time.monotonic()
            wait_s = _GNEWS_MIN_INTERVAL - (now - _GNEWS_LAST_REQUEST)
            if wait_s > 0:
                time.sleep(wait_s)
            _GNEWS_LAST_REQUEST = time.monotonic()

    resp: requests.Response | None = None
    for attempt in range(2):
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            return RssFetchResult(
                source_name=source_name,
                url=url,
                status_code=0,
                ok=False,
                error=str(exc),
            )
        if resp.status_code == 429 and attempt == 0:
            time.sleep(2.5)
            continue
        break

    assert resp is not None
    new_etag = resp.headers.get("ETag")

    if resp.status_code == 304:
        return RssFetchResult(
            source_name=source_name,
            url=url,
            status_code=304,
            not_modified=True,
            ok=True,
            etag=new_etag or etag_cache.get(url),
        )

    if resp.status_code != 200:
        return RssFetchResult(
            source_name=source_name,
            url=url,
            status_code=resp.status_code,
            ok=False,
            error=f"HTTP {resp.status_code}",
        )

    try:
        items = parse_feed_xml(resp.content, source_cfg)
    except ET.ParseError as exc:
        return RssFetchResult(
            source_name=source_name,
            url=url,
            status_code=resp.status_code,
            ok=False,
            error=f"Błąd parsowania XML: {exc}",
        )

    return RssFetchResult(
        source_name=source_name,
        url=url,
        status_code=200,
        not_modified=False,
        ok=True,
        etag=new_etag,
        items=items,
    )


def fetch_all_rss(
    sources: list[dict[str, Any]],
    etag_cache: dict[str, str],
    max_workers: int = 6,
    timeout: int = 15,
    use_etag: bool = True,
) -> list[RssFetchResult]:
    """Równolegle pobiera wszystkie aktywne kanały RSS/Atom."""
    enabled_sources = [s for s in sources if s.get("enabled", True)]
    if not enabled_sources:
        return []

    results: list[RssFetchResult] = []
    workers = max(1, min(max_workers, len(enabled_sources)))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(fetch_rss_feed, src, etag_cache, timeout, use_etag): src
            for src in enabled_sources
        }
        for future in as_completed(futures):
            results.append(future.result())

    order = {str(s.get("name", "")): idx for idx, s in enumerate(enabled_sources)}
    results.sort(key=lambda r: order.get(r.source_name, 9999))
    return results
