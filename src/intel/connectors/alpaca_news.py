"""Real-time Alpaca News (Benzinga wire) read-only connector (SPEC-W7-06l).

Reads live breaking stock and crypto headlines from Alpaca's official market-data
news endpoint (``https://data.alpaca.markets/v1beta1/news``) using existing
``APCA_API_KEY_ID`` / ``APCA_API_SECRET_KEY`` environment variables.

Strictly read-only (GET only; zero order or broker write endpoints).
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

ALPACA_NEWS_REST_URL = "https://data.alpaca.markets/v1beta1/news"
ALPACA_NEWS_WS_URL = "wss://stream.data.alpaca.markets/v1beta1/news"
_UTC = timezone.utc


@dataclass(frozen=True)
class AlpacaNewsItem:
    news_id: str
    headline: str
    summary: str
    source: str
    author: str
    url: str
    symbols: tuple[str, ...]
    created_at: datetime
    updated_at: datetime

    def to_news_jsonl_record(self) -> dict[str, Any]:
        return {
            "id": f"alpaca:{self.news_id}",
            "source": f"alpaca_news:{self.source or 'benzinga'}",
            "title": self.headline,
            "summary": self.summary[:500],
            "url": self.url,
            "symbols": list(self.symbols),
            "timestamp": self.created_at.astimezone(_UTC).isoformat(),
            "available_at": self.created_at.astimezone(_UTC).isoformat(),
            "updated_at": self.updated_at.astimezone(_UTC).isoformat(),
        }


@dataclass(frozen=True)
class AlpacaNewsFetchResult:
    items: tuple[AlpacaNewsItem, ...] = ()
    errors: tuple[str, ...] = ()


def _parse_iso_utc(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing timestamp")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return dt.astimezone(_UTC)


def _normalize_symbol(sym: str) -> str:
    clean = sym.strip().upper()
    if clean.endswith("/USD"):
        clean = clean.replace("/", "")
    return clean


def _default_http_get(url: str, headers: Mapping[str, str]) -> Any:
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    with urllib.request.urlopen(req, timeout=20.0) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def fetch_alpaca_news(
    *,
    symbols: Sequence[str] | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 50,
    include_content: bool = False,
    api_key: str | None = None,
    api_secret: str | None = None,
    http_get: Callable[[str, Mapping[str, str]], Any] | None = None,
    sleeper: Callable[[float], None] | None = None,
    delay: float = 0.0,
) -> AlpacaNewsFetchResult:
    """Fetch real-time headlines from Alpaca News API (fail-closed into errors)."""
    key = (api_key if api_key is not None else os.environ.get("APCA_API_KEY_ID", "")).strip()
    secret = (
        api_secret if api_secret is not None else os.environ.get("APCA_API_SECRET_KEY", "")
    ).strip()
    if http_get is None and (not key or not secret):
        return AlpacaNewsFetchResult(
            errors=("alpaca_news missing APCA_API_KEY_ID or APCA_API_SECRET_KEY",)
        )

    params: dict[str, str] = {
        "limit": str(max(1, min(int(limit), 50))),
        "sort": "desc",
    }
    if symbols:
        norm_syms = []
        seen: set[str] = set()
        for s in symbols:
            if isinstance(s, str) and s.strip():
                ns = _normalize_symbol(s)
                if ns and ns not in seen:
                    seen.add(ns)
                    norm_syms.append(ns)
        if norm_syms:
            params["symbols"] = ",".join(norm_syms)
    if start is not None:
        params["start"] = start.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if end is not None:
        params["end"] = end.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if include_content:
        params["include_content"] = "true"

    url = f"{ALPACA_NEWS_REST_URL}?{urlencode(params)}"
    headers = {
        "APCA-API-KEY-ID": key,
        "APCA-API-SECRET-KEY": secret,
        "Accept": "application/json",
        "User-Agent": "financeBot/1.0",
    }
    if delay > 0:
        (sleeper or time.sleep)(delay)

    getter = _default_http_get if http_get is None else http_get
    try:
        payload = getter(url, headers)
    except Exception as exc:  # noqa: BLE001
        return AlpacaNewsFetchResult(errors=(f"alpaca_news fetch failed: {exc}",))

    if not isinstance(payload, Mapping):
        return AlpacaNewsFetchResult(errors=("alpaca_news response is not a JSON object",))
    raw_list = payload.get("news")
    if not isinstance(raw_list, list):
        return AlpacaNewsFetchResult(errors=("alpaca_news response missing 'news' list",))

    items: list[AlpacaNewsItem] = []
    errors: list[str] = []
    seen_ids: set[str] = set()
    for idx, row in enumerate(raw_list):
        if not isinstance(row, Mapping):
            errors.append(f"alpaca_news[{idx}] is not a dict")
            continue
        nid = str(row.get("id") or "").strip()
        headline = str(row.get("headline") or "").strip()
        if not nid or not headline:
            continue
        if nid in seen_ids:
            continue
        try:
            created_at = _parse_iso_utc(row.get("created_at"))
            updated_at = (
                _parse_iso_utc(row.get("updated_at"))
                if row.get("updated_at")
                else created_at
            )
        except ValueError as exc:
            errors.append(f"alpaca_news[{idx}] bad timestamp: {exc}")
            continue
        raw_syms = row.get("symbols") or []
        sym_tuple = tuple(
            str(s).strip().upper()
            for s in raw_syms
            if isinstance(s, str) and s.strip()
        )
        seen_ids.add(nid)
        items.append(
            AlpacaNewsItem(
                news_id=nid,
                headline=headline,
                summary=str(row.get("summary") or "").strip(),
                source=str(row.get("source") or "benzinga").strip(),
                author=str(row.get("author") or "").strip(),
                url=str(row.get("url") or "").strip(),
                symbols=sym_tuple,
                created_at=created_at,
                updated_at=updated_at,
            )
        )

    return AlpacaNewsFetchResult(items=tuple(items), errors=tuple(errors))


__all__ = [
    "ALPACA_NEWS_REST_URL",
    "ALPACA_NEWS_WS_URL",
    "AlpacaNewsFetchResult",
    "AlpacaNewsItem",
    "fetch_alpaca_news",
]
