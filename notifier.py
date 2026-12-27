"""Wysyłanie powiadomień na Telegram (HTML) oraz opcjonalnie ntfy.sh (JSON)."""

from __future__ import annotations

import html
import os
import time
from typing import Any

import requests

from analyzer import (
    ALERT_CM_PC_ETB_DIP,
    ALERT_CM_PC_ETB_LISTED,
    ALERT_CM_PC_ETB_NEW,
    ALERT_NEW_PRODUCT_NEWS,
    ALERT_NEW_STORE_PRODUCT,
    ALERT_PREDROP,
    ALERT_PRICE_DROP,
    ALERT_REPRINT,
    ALERT_RESTOCK,
    Alert,
)


def get_telegram_credentials() -> tuple[str, str]:
    """Odczytuje token i chat ID Telegrama z .env (obsługuje typowe nazwy zmiennych)."""
    token = (
        os.getenv("TELEGRAM_BOT_TOKEN")
        or os.getenv("TG_BOT_TOKEN")
        or os.getenv("BOT_TOKEN")
        or ""
    ).strip()
    chat_id = (
        os.getenv("TELEGRAM_CHAT_ID")
        or os.getenv("TG_CHAT_ID")
        or os.getenv("CHAT_ID")
        or ""
    ).strip()
    return token, chat_id


def get_ntfy_credentials() -> tuple[str, str, str]:
    """Odczytuje konfigurację opcjonalnego kanału ntfy.sh ze zmiennych środowiskowych."""
    topic = (os.getenv("NTFY_TOPIC") or "").strip()
    server = (os.getenv("NTFY_SERVER") or "https://ntfy.sh").strip().rstrip("/")
    token = (os.getenv("NTFY_TOKEN") or "").strip()
    return server, topic, token


def _format_price(price: float | None, currency: str | None) -> str:
    if price is None:
        return "brak ceny"
    cur = (currency or "").strip()
    return f"{price:.2f} {cur}".strip()


def format_telegram_html(alert: Alert) -> str:
    """Buduje czytelną wiadomość HTML na Telegram z pełnym escapowaniem znaków."""
    lines: list[str] = []

    if alert.is_pc_etb_en:
        lines.append("💎🚨 <b>PRIORYTET #1 — POKÉMON CENTER ETB (EN)</b>")
    elif alert.is_pokemon_center:
        lines.append("💎 <b>POKÉMON CENTER EXCLUSIVE</b>")
    elif alert.priority:
        lines.append("🔥 <b>PRIORYTETOWY SET</b>")

    lines.append(f"<b>{html.escape(alert.badge)}</b>")
    lines.append(f"<b>{html.escape(alert.title)}</b>")

    meta_parts: list[str] = []
    if alert.matched_set:
        meta_parts.append(f"Set: <b>{html.escape(alert.matched_set)}</b>")
    meta_parts.append(f"Język: <b>{html.escape(alert.language)}</b>")
    lines.append(" | ".join(meta_parts))

    if alert.reason:
        lines.append(f"Powód: {html.escape(alert.reason)}")
    if alert.price_note:
        lines.append(f"{html.escape(alert.price_note)}")
    if alert.cm_note:
        lines.append(f"{html.escape(alert.cm_note)}")
    if alert.ai_analysis:
        model_label = html.escape(alert.ai_model or "Gemini")
        lines.append(f"🤖 <b>ANALIZA AI ({model_label}):</b>\n{html.escape(alert.ai_analysis)}")

    if alert.alert_type in (
        ALERT_NEW_STORE_PRODUCT,
        ALERT_PREDROP,
        ALERT_RESTOCK,
        ALERT_PRICE_DROP,
        ALERT_CM_PC_ETB_NEW,
        ALERT_CM_PC_ETB_LISTED,
        ALERT_CM_PC_ETB_DIP,
    ):
        region_txt = f" ({html.escape(alert.region)})" if alert.region else ""
        lines.append(f"Sklep: {html.escape(alert.source_name)}{region_txt}")
        if alert.alert_type in (ALERT_CM_PC_ETB_NEW, ALERT_CM_PC_ETB_LISTED, ALERT_CM_PC_ETB_DIP):
            status_txt = "DOSTĘPNY" if alert.available else "BRAK OFERT (CZEKAJ NA PREMIERĘ)"
        else:
            status_txt = "DOSTĘPNY" if alert.available else "BRAK (PRE-DROP)"
        price_txt = html.escape(_format_price(alert.price, alert.currency))
        lines.append(f"Cena: <b>{price_txt}</b> | Stan: <b>{status_txt}</b>")
    else:
        pub = alert.publisher or alert.source_name
        lines.append(f"Źródło: {html.escape(pub)}")
        if alert.published_at is not None:
            lines.append(f"Data (UTC): {alert.published_at.strftime('%Y-%m-%d %H:%M')}")

    if alert.url:
        safe_url = html.escape(alert.url, quote=True)
        lines.append(f'<a href="{safe_url}">🔗 Otwórz link</a>')
    if alert.cm_url:
        safe_cm_url = html.escape(alert.cm_url, quote=True)
        lines.append(f'<a href="{safe_cm_url}">📊 Sprawdź na Cardmarket ({html.escape(alert.language)})</a>')

    return "\n".join(lines)


def send_telegram_message(html_text: str, timeout: int = 15) -> bool:
    """Wysyła pojedynczą wiadomość HTML przez Bot API Telegrama."""
    token, chat_id = get_telegram_credentials()
    if not token or not chat_id:
        print("[Telegram] Brak TELEGRAM_BOT_TOKEN lub TELEGRAM_CHAT_ID w zmiennych środowiskowych.")
        return False

    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }

    for attempt in range(2):
        try:
            resp = requests.post(api_url, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            print(f"[Telegram] Błąd sieci: {exc}")
            return False

        if resp.status_code == 200:
            return True

        # Obsługa limitu zapytań Telegram API (HTTP 429)
        if resp.status_code == 429 and attempt == 0:
            try:
                retry_after = int(resp.json().get("parameters", {}).get("retry_after", 3))
            except (ValueError, TypeError):
                retry_after = 3
            time.sleep(min(max(retry_after, 1), 15))
            continue

        print(f"[Telegram] Błąd HTTP {resp.status_code}: {resp.text[:250]}")
        return False

    return False


def _ntfy_tags(alert_type: str, priority: bool, is_pokemon_center: bool = False) -> list[str]:
    tags: list[str] = []
    if is_pokemon_center:
        tags.append("gem")
    elif priority:
        tags.append("fire")
    mapping = {
        ALERT_REPRINT: "loudspeaker",
        ALERT_NEW_PRODUCT_NEWS: "newspaper",
        ALERT_NEW_STORE_PRODUCT: "new",
        ALERT_PREDROP: "eyes",
        ALERT_RESTOCK: "recycle",
        ALERT_PRICE_DROP: "chart_with_downwards_trend",
        ALERT_CM_PC_ETB_NEW: "gem",
        ALERT_CM_PC_ETB_LISTED: "rocket",
        ALERT_CM_PC_ETB_DIP: "chart_with_downwards_trend",
    }
    tags.append(mapping.get(alert_type, "bell"))
    return tags


def send_ntfy_alert(alert: Alert, timeout: int = 15) -> bool:
    """Wysyła powiadomienie JSON na serwer ntfy.sh."""
    server, topic, token = get_ntfy_credentials()
    if not topic:
        print("[ntfy] Brak NTFY_TOPIC w zmiennych środowiskowych.")
        return False

    lines = [alert.title]
    if alert.matched_set:
        lines.append(f"Set: {alert.matched_set} | Język: {alert.language}")
    else:
        lines.append(f"Język: {alert.language}")
    if alert.reason:
        lines.append(f"Powód: {alert.reason}")
    if alert.price_note:
        lines.append(alert.price_note)
    if alert.cm_note:
        lines.append(alert.cm_note)
    if alert.ai_analysis:
        model_label = alert.ai_model or "Gemini"
        lines.append(f"ANALIZA AI ({model_label}):\n{alert.ai_analysis}")

    if alert.alert_type in (
        ALERT_NEW_STORE_PRODUCT,
        ALERT_PREDROP,
        ALERT_RESTOCK,
        ALERT_PRICE_DROP,
        ALERT_CM_PC_ETB_NEW,
        ALERT_CM_PC_ETB_LISTED,
        ALERT_CM_PC_ETB_DIP,
    ):
        region_txt = f" ({alert.region})" if alert.region else ""
        lines.append(f"Sklep: {alert.source_name}{region_txt}")
        lines.append(f"Cena: {_format_price(alert.price, alert.currency)}")
    else:
        lines.append(f"Źródło: {alert.publisher or alert.source_name}")

    prefix = "💎 " if alert.is_pokemon_center else ("🔥 " if alert.priority else "")
    payload: dict[str, Any] = {
        "topic": topic,
        "title": f"{prefix}{alert.badge}",
        "message": "\n".join(lines),
        "priority": 5 if alert.is_pokemon_center else (4 if alert.priority else 3),
        "tags": _ntfy_tags(alert.alert_type, alert.priority, alert.is_pokemon_center),
    }
    if alert.url:
        payload["click"] = alert.url

    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        resp = requests.post(server, json=payload, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        print(f"[ntfy] Błąd sieci: {exc}")
        return False

    if 200 <= resp.status_code < 300:
        return True

    print(f"[ntfy] Błąd HTTP {resp.status_code}: {resp.text[:250]}")
    return False


def send_alert(alert: Alert, config: dict[str, Any]) -> bool:
    """Wysyła alert na wszystkie aktywne kanały powiadomień."""
    notif_cfg = config.get("notifications", {})
    tg_enabled = bool(notif_cfg.get("telegram_enabled", True))
    ntfy_enabled = bool(notif_cfg.get("ntfy_enabled", False))

    any_sent = False
    if tg_enabled:
        if send_telegram_message(format_telegram_html(alert)):
            any_sent = True
    if ntfy_enabled:
        if send_ntfy_alert(alert):
            any_sent = True
    return any_sent


def send_test_notification(config: dict[str, Any]) -> dict[str, bool]:
    """Wysyła testowe powiadomienie do włączonych kanałów."""
    notif_cfg = config.get("notifications", {})
    results: dict[str, bool] = {}

    test_alert = Alert(
        alert_type=ALERT_NEW_PRODUCT_NEWS,
        badge="✅ TEST POKEMON RADAR BOT",
        title="Połączenie działa poprawnie! Bot jest gotowy do monitorowania dropów i reprintów.",
        url="https://www.pokebeach.com",
        priority=True,
        matched_set="151",
        language="EN",
        source_name="pokemon-radar-bot",
        publisher="Test lokalny",
    )

    if notif_cfg.get("telegram_enabled", True):
        results["telegram"] = send_telegram_message(format_telegram_html(test_alert))
    if notif_cfg.get("ntfy_enabled", False):
        results["ntfy"] = send_ntfy_alert(test_alert)
    return results


def send_failure_alert(
    config: dict[str, Any],
    consecutive_failures: int,
    details: str,
) -> bool:
    """Wysyła jednorazowy alert awaryjny po serii całkowicie nieudanych przebiegów."""
    notif_cfg = config.get("notifications", {})
    msg_html = (
        f"⚠️ <b>ALARM: pokemon-radar-bot</b>\n"
        f"Liczba kolejnych całkowicie nieudanych przebiegów: <b>{consecutive_failures}</b>\n"
        f"Szczegóły: {html.escape(details[:400])}\n"
        f"Sprawdź połączenie z internetem lub logi GitHub Actions."
    )

    any_sent = False
    if notif_cfg.get("telegram_enabled", True):
        if send_telegram_message(msg_html):
            any_sent = True
    if notif_cfg.get("ntfy_enabled", False):
        server, topic, token = get_ntfy_credentials()
        if topic:
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            try:
                resp = requests.post(
                    server,
                    json={
                        "topic": topic,
                        "title": "⚠️ pokemon-radar-bot: błędy pobierania",
                        "message": f"{consecutive_failures} nieudanych przebiegów z rzędu. {details[:300]}",
                        "priority": 4,
                        "tags": ["warning"],
                    },
                    headers=headers,
                    timeout=15,
                )
                if 200 <= resp.status_code < 300:
                    any_sent = True
            except requests.RequestException:
                pass
    return any_sent
