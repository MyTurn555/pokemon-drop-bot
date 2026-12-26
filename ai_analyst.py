"""Darmowy analityk inwestycyjny Pokémon TCG oparty o Google Gemini API.

Klucz API przekazywany jest wyłącznie przez nagłówek `x-goog-api-key`
(nigdy w URL), dzięki czemu nie wycieknie do logów w razie błędu sieciowego.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any

import requests

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_MODELS = [
    "gemini-flash-lite-latest",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
]

_MD_CLEAN_RE = re.compile(r"[*`]+")


def get_gemini_api_key() -> str:
    """Odczytuje klucz API Gemini ze zmiennych środowiskowych."""
    return (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()


def build_market_prompt(product_ctx: dict[str, Any]) -> str:
    """Buduje zwięzły prompt oparty wyłącznie na twardych faktach zebranych na żywo."""
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    title = str(product_ctx.get("title", "Nieznany produkt"))
    matched_set = str(product_ctx.get("matched_set") or "brak / nieokreślony")
    lang = str(product_ctx.get("language") or "EN")
    is_pc = bool(product_ctx.get("is_pokemon_center"))
    alert_type = str(product_ctx.get("alert_type") or "oferta")
    store_name = str(product_ctx.get("store_name") or "sklep")
    region = str(product_ctx.get("region") or "PL")

    price = product_ctx.get("price")
    currency = str(product_ctx.get("currency") or "PLN")
    approx_pln = product_ctx.get("approx_pln")
    if price is not None and approx_pln is not None:
        price_line = f"{float(price):.2f} {currency} (~{float(approx_pln):.0f} PLN)"
    elif price is not None:
        price_line = f"{float(price):.2f} {currency}"
    else:
        price_line = "brak ceny (placeholder / pre-drop)"

    in_stock_cnt = product_ctx.get("in_stock_stores", 0)
    oos_cnt = product_ctx.get("oos_stores", 0)
    other_pln = product_ctx.get("other_cheapest_pln")
    other_store = product_ctx.get("other_cheapest_store")
    hist_pln = product_ctx.get("hist_lowest_pln")

    cm_trend_eur = product_ctx.get("cm_trend_eur")
    cm_trend_pln = product_ctx.get("cm_trend_pln")
    cm_low_eur = product_ctx.get("cm_low_eur")
    cm_is_pure = bool(product_ctx.get("cm_is_pure_lang"))

    recent_news = product_ctx.get("recent_reprint_news") or []

    facts = [
        f"Data analizy: {today_utc}",
        f"Produkt: {title}",
        f"Set: {matched_set} | Język: {lang} | Pokemon Center Exclusive: {'TAK' if is_pc else 'NIE'}",
        f"Typ zdarzenia: {alert_type}",
        f"Sklep: {store_name} ({region}) | Cena: {price_line}",
        f"Dostępność na 171 sklepach PL/EU/UK: dostępny w {in_stock_cnt}, wyprzedany w {oos_cnt}",
    ]
    if other_pln is not None:
        facts.append(f"Najtańsza konkurencja (IN STOCK): ~{float(other_pln):.0f} PLN ({other_store or '?'})")
    if hist_pln is not None:
        facts.append(f"Najniższa historyczna cena w bocie: ~{float(hist_pln):.0f} PLN")
    if cm_trend_eur is not None and cm_trend_pln is not None:
        diff_txt = ""
        if approx_pln is not None and float(cm_trend_pln) > 0:
            diff_pct = (float(approx_pln) - float(cm_trend_pln)) / float(cm_trend_pln) * 100.0
            diff_txt = f" (sklep: {diff_pct:+.0f}% vs trend)"
        low_txt = f", low={float(cm_low_eur):.2f} EUR" if cm_low_eur is not None else ""
        lang_tag = "czysto " + lang if cm_is_pure else "mieszane języki UE"
        facts.append(
            f"Cardmarket ({lang_tag}): trend={float(cm_trend_eur):.2f} EUR "
            f"(~{float(cm_trend_pln):.0f} PLN){low_txt}{diff_txt}"
        )
    if recent_news:
        facts.append("Ostatnie newsy o dodrukach/secie: " + " | ".join(str(n) for n in recent_news[:3]))

    facts_block = "\n".join(f"- {line}" for line in facts)

    return (
        "Jesteś doświadczonym inwestorem w produkty sealed Pokémon TCG z perspektywy kupującego w Polsce/UE "
        "(horyzont trzymania 3-5 lat). Przeanalizuj poniższe dane rynkowe. Jeśli masz dostęp do wyszukiwarki, "
        "uwzględnij datę premiery setu i ryzyko kolejnych fal dodruku (reprint / wave 2).\n\n"
        f"{facts_block}\n\n"
        "Odpowiedz po polsku w DOKŁADNIE 4 krótkich liniach (czysty tekst bez Markdowna, bez gwiazdek, maks. 450 znaków łącznie):\n"
        "Werdykt: 🟢 KUPUJ albo 🟡 CZEKAJ NA DOŁEK albo 🔴 OMIŃ (X/10)\n"
        "Cena: (krótko czy to dołek vs Cardmarket i konkurencja)\n"
        "Ryzyko dodruku: (niskie/średnie/wysokie + krótko dlaczego)\n"
        "Hold 3-5 lat: (potencjał i główny argument)"
    )


def _extract_response_text(payload: dict[str, Any]) -> str:
    """Wyciąga tekst z odpowiedzi Gemini REST API i czyści pozostałości Markdowna."""
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    first = candidates[0] if isinstance(candidates[0], dict) else {}
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    chunks = [str(p.get("text", "")).strip() for p in parts if isinstance(p, dict) and p.get("text")]
    text = "\n".join(chunks).strip()
    text = _MD_CLEAN_RE.sub("", text)
    # Usuwamy puste linie i przycinamy do rozsądnej długości pod Telegram
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    cleaned = "\n".join(lines)
    if len(cleaned) > 700:
        cleaned = cleaned[:697].rstrip() + "..."
    return cleaned


def analyze_product_with_ai(
    product_ctx: dict[str, Any],
    config: dict[str, Any],
) -> str | None:
    """Wywołuje Gemini API z fallbackiem modeli; w razie błędu zwraca None (nie blokuje alertu)."""
    if not bool(config.get("ai_analysis_enabled", True)):
        return None

    api_key = get_gemini_api_key()
    if not api_key:
        return None

    models = config.get("ai_models") or DEFAULT_MODELS
    if not isinstance(models, list) or not models:
        models = DEFAULT_MODELS

    use_search = bool(config.get("ai_use_google_search", True))
    timeout = int(config.get("ai_timeout_seconds", 15))
    prompt = build_market_prompt(product_ctx)

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }

    for model_name in models:
        model = str(model_name).strip()
        if not model:
            continue
        url = f"{GEMINI_API_BASE}/{model}:generateContent"

        # Najpierw próbujemy z Google Search grounding (jeśli włączone), przy HTTP 400 ponawiamy bez narzędzi
        tool_attempts = [True, False] if use_search else [False]
        for with_search in tool_attempts:
            body: dict[str, Any] = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.2,
                    "maxOutputTokens": 1500,
                },
            }
            if with_search:
                body["tools"] = [{"google_search": {}}]

            try:
                resp = requests.post(url, headers=headers, json=body, timeout=timeout)
            except requests.RequestException as exc:
                print(f"[AI] Błąd sieci ({model}): {exc}")
                # Przechodzimy do kolejnego modelu w liście fallback
                break

            if resp.status_code == 200:
                try:
                    text = _extract_response_text(resp.json())
                except ValueError:
                    text = ""
                if text:
                    return text
                break

            if resp.status_code == 400 and with_search:
                # Część modeli darmowych nie obsługuje narzędzia google_search — ponawiamy bez niego
                continue

            if resp.status_code in (429, 404, 503):
                # Limit lub niedostępny model — przechodzimy do kolejnego w liście fallback
                break

            print(f"[AI] Błąd HTTP {resp.status_code} ({model}): {resp.text[:180]}")
            return None

    return None
