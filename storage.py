"""Obsługa trwałego stanu bota w pliku JSON (state.json)."""

from __future__ import annotations

import json
import os
import tempfile
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Domyślna struktura pliku stanu
DEFAULT_STATE: dict[str, Any] = {
    "initialized": False,
    "consecutive_failures": 0,
    "failure_alert_sent": False,
    "known_stores": [],
    "products": {},
    "price_history": {},
    "cardmarket_pc_etbs": {},
    "seen_news": {},
    "etags": {},
    "last_run_utc": None,
}


def utc_now_iso() -> str:
    """Zwraca bieżący czas UTC w formacie ISO-8601."""
    return datetime.now(timezone.utc).isoformat()


def _new_default_state() -> dict[str, Any]:
    """Tworzy świeżą kopię domyślnego stanu."""
    return deepcopy(DEFAULT_STATE)


def load_state(path: Path) -> dict[str, Any]:
    """Wczytuje stan z pliku JSON lub zwraca bezpieczny stan domyślny."""
    if not path.exists():
        return _new_default_state()

    try:
        with path.open("r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        return _new_default_state()

    if not isinstance(raw, dict):
        return _new_default_state()

    state = _new_default_state()
    state["initialized"] = bool(raw.get("initialized", False))
    state["consecutive_failures"] = int(raw.get("consecutive_failures", 0) or 0)
    state["failure_alert_sent"] = bool(raw.get("failure_alert_sent", False))
    state["products"] = raw.get("products") if isinstance(raw.get("products"), dict) else {}
    state["price_history"] = raw.get("price_history") if isinstance(raw.get("price_history"), dict) else {}
    state["cardmarket_pc_etbs"] = (
        raw.get("cardmarket_pc_etbs") if isinstance(raw.get("cardmarket_pc_etbs"), dict) else {}
    )
    state["seen_news"] = raw.get("seen_news") if isinstance(raw.get("seen_news"), dict) else {}
    state["etags"] = raw.get("etags") if isinstance(raw.get("etags"), dict) else {}
    state["last_run_utc"] = raw.get("last_run_utc") if isinstance(raw.get("last_run_utc"), str) else None

    # Jeśli starszy state.json nie miał jeszcze `known_stores`, uzupełniamy go
    # na podstawie już śledzonych sklepów (nowe sklepy dostaną jeden cichy baseline).
    if isinstance(raw.get("known_stores"), list):
        state["known_stores"] = sorted({str(x) for x in raw["known_stores"] if str(x).strip()})
    else:
        inferred = {
            str(meta.get("store")).strip()
            for meta in state["products"].values()
            if isinstance(meta, dict) and meta.get("store")
        }
        state["known_stores"] = sorted(inferred)
    return state


def _prune_dict_by_timestamp(
    items: dict[str, Any],
    max_items: int,
    ts_key: str,
) -> dict[str, Any]:
    """Ogranicza słownik do `max_items` najnowszych wpisów według pola timestamp."""
    if len(items) <= max_items:
        return items

    sorted_pairs = sorted(
        items.items(),
        key=lambda kv: str(kv[1].get(ts_key) or "") if isinstance(kv[1], dict) else "",
        reverse=True,
    )
    return dict(sorted_pairs[:max_items])


def save_state(
    path: Path,
    state: dict[str, Any],
    max_news: int = 1500,
    max_products: int = 25000,
) -> None:
    """Zapisuje stan atomowo do pliku JSON wraz z przycięciem najstarszych wpisów."""
    path.parent.mkdir(parents=True, exist_ok=True)

    # Przycinamy historię, żeby plik state.json w repo nie rósł w nieskończoność
    if isinstance(state.get("seen_news"), dict):
        state["seen_news"] = _prune_dict_by_timestamp(state["seen_news"], max_news, "seen_at")
    if isinstance(state.get("products"), dict):
        state["products"] = _prune_dict_by_timestamp(state["products"], max_products, "last_seen")
    if isinstance(state.get("price_history"), dict):
        state["price_history"] = _prune_dict_by_timestamp(
            state["price_history"], max_products, "seen_at"
        )

    state["last_run_utc"] = utc_now_iso()

    # Atomowy zapis przez plik tymczasowy + os.replace chroni przed uszkodzeniem JSON
    fd, tmp_name = tempfile.mkstemp(prefix=".state_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            json.dump(state, tmp_file, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
