"""Kalshi read-only paper collector and fee model (SPEC-W7-02).

Paper-only public market-data track.  The single outbound path is a
standard-library GET to allow-listed public market, order-book and
candlestick endpoints.  There is no credential handling and no trading
capability in this module.
"""

from __future__ import annotations

import json
import math
import numbers
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import urlparse

from src.intel.models import ensure_utc
from src.intel.recorder import BookSnapshot, InsufficientDepth

KALSHI_PAPER_VERSION = "1.0.0"
KALSHI_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "api.elections.kalshi.com",
        "trading-api.kalshi.com",
        "demo-api.kalshi.co",
    }
)
KALSHI_ALLOWED_READ_PATHS: frozenset[str] = frozenset(
    {
        "/trade-api/v2/markets",
        "/trade-api/v2/events",
        "/trade-api/v2/series",
        "/markets",
        "/events",
        "/series",
    }
)
# Read-only nested suffixes allowed under a series root, e.g.
# /trade-api/v2/series/{series_ticker}/markets/{ticker}/candlesticks.
KALSHI_SERIES_SUFFIXES: frozenset[str] = frozenset(
    {"markets", "events", "candlesticks", "candlestick", "orderbook"}
)
KALSHI_FORBIDDEN_SEGMENTS: frozenset[str] = frozenset(
    {
        "order",
        "orders",
        "cancel",
        "fill",
        "fills",
        "portfolio",
        "positions",
        "balance",
        "withdraw",
        "deposit",
    }
)
KALSHI_TAKER_FEE_RATE = 0.07
KALSHI_MAKER_FEE_RATE = 0.0175

Transport = Callable[[str, float], Any]


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    return number


def _non_empty_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def validate_kalshi_url(url: str) -> str:
    """Return ``url`` when it is an allow-listed read-only Kalshi URL."""

    if not isinstance(url, str) or not url:
        raise ValueError("url must be a non-empty string")
    if url != url.strip() or any(ch.isspace() for ch in url):
        raise ValueError("url must not contain whitespace")
    if "\\" in url:
        raise ValueError("url must not contain backslashes")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("url must not contain control characters")
    try:
        parsed = urlparse(url)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError as exc:
        raise ValueError(f"invalid url {url!r}: {exc}") from exc
    if parsed.scheme.lower() != "https":
        raise ValueError("url must use https")
    if hostname is None or hostname.lower() not in KALSHI_ALLOWED_HOSTS:
        raise ValueError("url host is not in the read-only allow-list")
    if parsed.username is not None or parsed.password is not None or port is not None:
        raise ValueError("url must not carry credentials or a port")
    if parsed.fragment:
        raise ValueError("url must not carry a fragment")
    path = parsed.path or ""
    if not path.startswith("/"):
        raise ValueError("url path must be absolute")
    lowered = path.lower()
    if ".." in path or "%2e" in lowered or "//" in path:
        raise ValueError("url path contains traversal sequences")
    segments = [seg for seg in path.split("/") if seg != ""]
    lowered_segments = [seg.lower() for seg in segments]
    for segment in lowered_segments:
        if segment in KALSHI_FORBIDDEN_SEGMENTS:
            raise ValueError("url path is a forbidden write endpoint")
    allowed = False
    for root in KALSHI_ALLOWED_READ_PATHS:
        if path == root:
            allowed = True
            break
        if path.startswith(root + "/"):
            remainder = path[len(root) + 1 :]
            parts = [p for p in remainder.split("/") if p != ""]
            if len(parts) == 1:
                allowed = True
                break
            if len(parts) == 2 and parts[1].lower() in {
                "orderbook",
                "candlesticks",
                "candlestick",
            }:
                allowed = True
                break
            # Series-scoped reads, e.g.
            # /trade-api/v2/series/{series_ticker}/markets/{ticker}/candlesticks
            # (and the legacy /series/{series_ticker}/markets/{ticker}/candlesticks).
            if (
                len(parts) in (3, 4)
                and parts[1].lower() in ("markets", "events")
                and (len(parts) == 3 or parts[3].lower() in {
                    "orderbook",
                    "candlesticks",
                    "candlestick",
                })
            ):
                allowed = True
                break
    if not allowed:
        raise ValueError("url path is not in the read-only allow-list")
    return url


def ceil_cent(raw: float) -> float:
    """Ceiling to the next cent with artifact-safe rounding."""

    value = _finite_number(raw, "raw")
    if value < 0.0:
        raise ValueError("raw must be non-negative")
    if value == 0.0:
        return 0.0
    return math.ceil(round(value * 100.0, 9)) / 100.0


def _kalshi_quadratic_fee(*, contracts: float, price: float, rate: float) -> float:
    n_contracts = _finite_number(contracts, "contracts")
    px = _finite_number(price, "price")
    coefficient = _finite_number(rate, "rate")
    if n_contracts < 0.0:
        raise ValueError("contracts must be non-negative")
    if not 0.0 <= px <= 1.0:
        raise ValueError("price must be between 0.0 and 1.0 inclusive")
    if coefficient < 0.0:
        raise ValueError("rate must be non-negative")
    raw = coefficient * n_contracts * px * (1.0 - px)
    if not math.isfinite(raw) or raw < 0.0:
        raise ValueError("fee must be finite and non-negative")
    return ceil_cent(raw)


def compute_kalshi_taker_fee_usd(*, contracts: float, price: float) -> float:
    """``ceil_cent(0.07 * N * P * (1 - P))``."""

    return _kalshi_quadratic_fee(
        contracts=contracts, price=price, rate=KALSHI_TAKER_FEE_RATE
    )


def compute_kalshi_maker_fee_usd(*, contracts: float, price: float) -> float:
    """``ceil_cent(0.0175 * N * P * (1 - P))``."""

    return _kalshi_quadratic_fee(
        contracts=contracts, price=price, rate=KALSHI_MAKER_FEE_RATE
    )


def compute_kalshi_fee_usd(
    *, contracts: float, price: float, taker: bool = True
) -> float:
    if not isinstance(taker, bool):
        raise ValueError("taker must be a bool")
    if taker:
        return compute_kalshi_taker_fee_usd(contracts=contracts, price=price)
    return compute_kalshi_maker_fee_usd(contracts=contracts, price=price)


@dataclass(frozen=True)
class KalshiExecutionCost:
    side: str
    requested_notional_usd: float
    filled_notional_usd: float
    contracts: float
    vwap: float
    worst_price: float
    levels_consumed: int
    venue_fee_usd: float
    all_in_cost_per_contract: float

    def __post_init__(self) -> None:
        if self.side not in ("YES", "NO", "buy", "sell"):
            raise ValueError("side must be YES/NO or buy/sell")
        for name in (
            "requested_notional_usd",
            "filled_notional_usd",
            "contracts",
            "vwap",
            "worst_price",
            "venue_fee_usd",
            "all_in_cost_per_contract",
        ):
            object.__setattr__(self, name, _finite_number(getattr(self, name), name))
        if isinstance(self.levels_consumed, bool) or not isinstance(
            self.levels_consumed, int
        ) or self.levels_consumed < 0:
            raise ValueError("levels_consumed must be a non-negative integer")
        if self.requested_notional_usd <= 0.0 or self.filled_notional_usd <= 0.0:
            raise ValueError("notionals must be positive")
        if self.contracts <= 0.0:
            raise ValueError("contracts must be positive")
        if not 0.0 < self.vwap < 1.0 or not 0.0 < self.worst_price < 1.0:
            raise ValueError("vwap and worst_price must be in (0, 1)")
        if self.venue_fee_usd < 0.0:
            raise ValueError("venue_fee_usd must be non-negative")
        if self.all_in_cost_per_contract <= 0.0:
            raise ValueError("all_in_cost_per_contract must be positive")


def _coerce_levels(
    raw: Iterable[Any], field: str
) -> list[tuple[float, float]]:
    if isinstance(raw, (str, bytes)):
        raise ValueError(f"{field} must be an iterable of pairs")
    try:
        items = list(raw)
    except TypeError as exc:
        raise ValueError(f"{field} must be an iterable of pairs") from exc
    levels: list[tuple[float, float]] = []
    for index, item in enumerate(items):
        if isinstance(item, Mapping):
            price_raw = item.get("price", item.get("px"))
            size_raw = item.get("size", item.get("quantity", item.get("qty")))
            if price_raw is None or size_raw is None:
                raise ValueError(f"{field}[{index}] missing price/size")
            price, size = price_raw, size_raw
        else:
            try:
                pair = tuple(item)  # type: ignore[arg-type]
            except TypeError as exc:
                raise ValueError(f"{field}[{index}] must be a pair") from exc
            if len(pair) != 2:
                raise ValueError(f"{field}[{index}] must contain exactly price and size")
            price, size = pair
        price_v = _finite_number(price, f"{field}[{index}] price")
        size_v = _finite_number(size, f"{field}[{index}] size")
        if not 0.0 < price_v < 1.0:
            raise ValueError(f"{field}[{index}] price must be in (0, 1)")
        if size_v <= 0.0:
            raise ValueError(f"{field}[{index}] size must be greater than zero")
        levels.append((price_v, size_v))
    return levels


def depth_walked_cost(
    snapshot: BookSnapshot | Iterable[Any],
    *,
    side: str = "YES",
    notional_usd: float,
    taker: bool = True,
    fee_rate: float | None = None,
    bids: Iterable[Any] | None = None,
    asks: Iterable[Any] | None = None,
) -> KalshiExecutionCost:
    """Walk visible depth for ``notional_usd``; never extrapolate.

    ``snapshot`` may be a :class:`BookSnapshot` or raw bid/ask levels
    supplied via ``bids``/``asks``.  Levels are sorted strictly
    (asks ascending, bids descending) before walking.  If the visible
    depth cannot fill the request, :class:`InsufficientDepth` is raised.
    """

    if not isinstance(taker, bool):
        raise ValueError("taker must be a bool")
    if isinstance(side, str) and side.lower() in {"yes", "buy"}:
        normalized = "YES"
    elif isinstance(side, str) and side.lower() in {"no", "sell"}:
        normalized = "NO"
    else:
        raise ValueError("side must be YES/NO or buy/sell")
    if isinstance(notional_usd, bool) or not isinstance(notional_usd, numbers.Real):
        raise InsufficientDepth("notional_usd must be a finite number")
    requested = float(notional_usd)
    if not math.isfinite(requested) or requested <= 0.0:
        raise InsufficientDepth("notional_usd must be finite and greater than zero")
    if fee_rate is not None:
        rate_v = _finite_number(fee_rate, "fee_rate")
        if rate_v < 0.0:
            raise ValueError("fee_rate must be non-negative")
    else:
        rate_v = KALSHI_TAKER_FEE_RATE if taker else KALSHI_MAKER_FEE_RATE

    bid_levels: list[tuple[float, float]]
    ask_levels: list[tuple[float, float]]
    if isinstance(snapshot, BookSnapshot):
        bid_levels = [(float(p), float(s)) for p, s in snapshot.bids]
        ask_levels = [(float(p), float(s)) for p, s in snapshot.asks]
    elif bids is not None or asks is not None:
        bid_levels = _coerce_levels(bids or (), "bids")
        ask_levels = _coerce_levels(asks or (), "asks")
    else:
        raise ValueError("snapshot must be a BookSnapshot or supply bids/asks")

    bid_levels = [
        (p, s) for p, s in bid_levels
        if 0.0 < p < 1.0 and s > 0.0 and math.isfinite(p) and math.isfinite(s)
    ]
    ask_levels = [
        (p, s) for p, s in ask_levels
        if 0.0 < p < 1.0 and s > 0.0 and math.isfinite(p) and math.isfinite(s)
    ]
    bid_levels.sort(key=lambda item: item[0], reverse=True)
    ask_levels.sort(key=lambda item: item[0])

    if normalized == "YES":
        levels = ask_levels
    else:
        # Buying NO consumes NO asks, derived as 1 - YES bids.
        levels = sorted(
            ((1.0 - p, s) for p, s in bid_levels), key=lambda item: item[0]
        )
    if not levels:
        raise InsufficientDepth("visible depth is empty; refusing to extrapolate")
    visible = math.fsum(p * s for p, s in levels)
    if not math.isfinite(visible) or visible <= 0.0:
        raise InsufficientDepth("visible depth is empty; refusing to extrapolate")
    if requested > visible + 1e-9:
        raise InsufficientDepth(
            f"requested {requested!r} exceeds visible depth {visible!r}"
        )
    filled = min(requested, visible)
    remaining = filled
    contracts = 0.0
    levels_consumed = 0
    worst: float | None = None
    for price, size in levels:
        if remaining <= 0.0:
            break
        level_notional = price * size
        take = min(level_notional, remaining)
        contracts += take / price
        remaining -= take
        worst = price
        levels_consumed += 1
    if remaining > 1e-9:
        raise InsufficientDepth("requested notional exceeds visible depth")
    if worst is None or contracts <= 0.0:
        raise InsufficientDepth("no fillable depth")
    vwap = filled / contracts
    if not 0.0 < vwap < 1.0:
        raise InsufficientDepth("computed vwap is outside (0, 1)")
    venue_fee = _kalshi_quadratic_fee(
        contracts=contracts, price=vwap, rate=rate_v
    )
    all_in = vwap + venue_fee / contracts
    return KalshiExecutionCost(
        side=normalized,
        requested_notional_usd=requested,
        filled_notional_usd=filled,
        contracts=contracts,
        vwap=vwap,
        worst_price=worst,
        levels_consumed=levels_consumed,
        venue_fee_usd=venue_fee,
        all_in_cost_per_contract=all_in,
    )


def _payload_number(raw: Any, field: str) -> float:
    """Parse finite real numbers and Kalshi v3 fixed-point decimal strings."""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError(f"{field} must be a number")
        try:
            value = float(text)
        except ValueError as exc:
            raise ValueError(f"{field} must be a number") from exc
        if not math.isfinite(value):
            raise ValueError(f"{field} must be finite")
        return value
    return _finite_number(raw, field)


def _price_from_payload(raw: Any, *, dollars_only: bool = False) -> float:
    value = _payload_number(raw, "price")
    if dollars_only or isinstance(raw, str):
        if not 0.0 < value < 1.0:
            raise ValueError("dollar price out of range")
        return value
    if value > 1.0:
        # Legacy Kalshi payloads quote numeric prices in cents (0-100).
        if value > 100.0:
            raise ValueError("price out of range")
        return value / 100.0
    return value


def parse_kalshi_orderbook(
    payload: Mapping[str, Any],
    *,
    ticker: str,
    received_at: datetime,
    exchange_ts: datetime | None = None,
) -> BookSnapshot:
    """Parse a public Kalshi order-book payload into a BookSnapshot."""

    _non_empty_text(ticker, "ticker")
    received = ensure_utc(received_at, "received_at")
    exch = None if exchange_ts is None else ensure_utc(exchange_ts, "exchange_ts")
    if not isinstance(payload, Mapping):
        raise ValueError("payload must be a mapping")
    book = payload.get("orderbook")
    if book is None:
        book = payload.get("orderbook_fp", payload)
    if not isinstance(book, Mapping):
        raise ValueError("orderbook payload must be a mapping")

    def _levels(
        value: Any, field: str, *, dollars_only: bool = False
    ) -> list[tuple[float, float]]:
        if value is None:
            return []
        if isinstance(value, (str, bytes)):
            raise ValueError(f"{field} must be a sequence")
        try:
            items = list(value)
        except TypeError as exc:
            raise ValueError(f"{field} must be a sequence") from exc
        out: list[tuple[float, float]] = []
        for item in items:
            if isinstance(item, Mapping):
                price_raw = item.get("price", item.get("px"))
                size_raw = item.get("size", item.get("quantity", item.get("qty")))
                if price_raw is None or size_raw is None:
                    raise ValueError(f"{field} entry missing price/size")
                price = _price_from_payload(price_raw, dollars_only=dollars_only)
                size = _payload_number(size_raw, f"{field} size")
            else:
                pair = tuple(item)  # type: ignore[arg-type]
                if len(pair) != 2:
                    raise ValueError(f"{field} entry must be a pair")
                price = _price_from_payload(pair[0], dollars_only=dollars_only)
                size = _payload_number(pair[1], f"{field} size")
            if not 0.0 < price < 1.0 or size <= 0.0:
                raise ValueError(f"{field} entry out of range")
            out.append((price, size))
        return out

    yes_bids_dollars_only = False
    yes_bids_raw = book.get("yes_bids")
    if yes_bids_raw is None:
        # Canonical Kalshi v2 carries YES bids under "yes"; v3 carries "yes_dollars".
        yes_bids_raw = book.get("yes")
    if yes_bids_raw is None and book.get("yes_dollars") is not None:
        yes_bids_raw = book.get("yes_dollars")
        yes_bids_dollars_only = True
    if yes_bids_raw is None:
        yes_bids_raw = book.get("bids")
    yes_asks_raw = book.get("yes_asks")
    if yes_asks_raw is None:
        yes_asks_raw = book.get("asks")
    no_bids_dollars_only = False
    no_bids_raw = book.get("no_bids")
    if no_bids_raw is None:
        no_bids_raw = book.get("no")
    if no_bids_raw is None and book.get("no_dollars") is not None:
        no_bids_raw = book.get("no_dollars")
        no_bids_dollars_only = True
    yes_bids = _levels(yes_bids_raw, "bids", dollars_only=yes_bids_dollars_only)
    yes_asks = _levels(yes_asks_raw, "asks")
    no_bids = _levels(no_bids_raw, "no_bids", dollars_only=no_bids_dollars_only)
    if not yes_asks and no_bids:
        yes_asks = sorted(((1.0 - p, s) for p, s in no_bids), key=lambda x: x[0])
    # "no" bids convert to YES asks only; YES bids stay as YES bids so
    # sell/unwind valuation keeps visible depth.
    yes_bids.sort(key=lambda x: x[0], reverse=True)
    yes_asks.sort(key=lambda x: x[0])
    if not yes_bids and not yes_asks:
        raise ValueError("orderbook payload has no visible depth")
    # BookSnapshot requires strictly ordered levels; deduplicate prices
    # by keeping the first (best) size per price after sorting.
    def _dedupe(levels: list[tuple[float, float]]) -> tuple[tuple[float, float], ...]:
        seen: dict[float, float] = {}
        for price, size in levels:
            seen.setdefault(price, size)
        return tuple(sorted(seen.items(), key=lambda x: x[0], reverse=True)) if levels is yes_bids else tuple(sorted(seen.items(), key=lambda x: x[0]))

    bids = _dedupe(yes_bids)
    asks = _dedupe(yes_asks)
    # Re-sort asks ascending explicitly (dedupe helper preserves order).
    asks = tuple(sorted(asks, key=lambda x: x[0]))
    bids = tuple(sorted(bids, key=lambda x: x[0], reverse=True))
    if bids and asks and not bids[0][0] < asks[0][0]:
        raise ValueError("crossed book in orderbook payload")
    checksum = f"kalshi:{ticker}:{received.isoformat()}"
    return BookSnapshot(
        venue="kalshi",
        market_id=ticker,
        exchange_ts=exch,
        received_at=received,
        bids=bids,
        asks=asks,
        checksum=checksum,
        raw_hash=checksum,
    )


def _default_transport(url: str, timeout: float) -> Any:
    request = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8")
    else:
        text = str(body)
    return json.loads(text)


class KalshiPaperCollector:
    """Read-only Kalshi market-data collector (GET endpoints only)."""

    def __init__(
        self,
        transport: Transport | None = None,
        *,
        timeout: float = 10.0,
        base_host: str = "api.elections.kalshi.com",
    ) -> None:
        if transport is not None and not callable(transport):
            raise ValueError("transport must be callable or None")
        timeout_v = _finite_number(timeout, "timeout")
        if timeout_v <= 0.0:
            raise ValueError("timeout must be greater than zero")
        _non_empty_text(base_host, "base_host")
        if base_host.lower() not in KALSHI_ALLOWED_HOSTS:
            raise ValueError("base_host is not in the read-only allow-list")
        self._transport: Transport = transport or _default_transport
        self._timeout = timeout_v
        self._base_host = base_host.lower()

    def _url(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError("path must be an absolute path")
        query = ""
        if params:
            clean = {
                str(k): str(v) for k, v in params.items() if v is not None
            }
            if clean:
                query = "?" + urllib.parse.urlencode(clean)
        url = f"https://{self._base_host}{path}{query}"
        return validate_kalshi_url(url)

    def get_json(self, url: str) -> Any:
        validate_kalshi_url(url)
        return self._transport(url, self._timeout)

    def get_market(self, ticker: str) -> Any:
        _non_empty_text(ticker, "ticker")
        return self.get_json(
            self._url(f"/trade-api/v2/markets/{urllib.parse.quote(ticker, safe='')}")
        )

    def get_orderbook(self, ticker: str) -> Any:
        _non_empty_text(ticker, "ticker")
        return self.get_json(
            self._url(
                f"/trade-api/v2/markets/{urllib.parse.quote(ticker, safe='')}/orderbook"
            )
        )

    def get_candlesticks(
        self,
        ticker: str,
        *,
        series_ticker: str | None = None,
        start_ts: Any = None,
        end_ts: Any = None,
        period_interval: Any = None,
    ) -> Any:
        _non_empty_text(ticker, "ticker")
        if series_ticker is None:
            resolved_series = ticker.split("-", 1)[0]
        else:
            _non_empty_text(series_ticker, "series_ticker")
            resolved_series = series_ticker
        params = {
            "start_ts": start_ts,
            "end_ts": end_ts,
            "period_interval": period_interval,
        }
        return self.get_json(
            self._url(
                f"/trade-api/v2/series/{urllib.parse.quote(resolved_series, safe='')}"
                f"/markets/{urllib.parse.quote(ticker, safe='')}/candlesticks",
                params,
            )
        )

    def fetch_orderbook_snapshot(
        self,
        ticker: str,
        *,
        received_at: datetime,
        exchange_ts: datetime | None = None,
    ) -> BookSnapshot:
        payload = self.get_orderbook(ticker)
        if isinstance(payload, (bytes, bytearray)):
            payload = json.loads(bytes(payload).decode("utf-8"))
        if not isinstance(payload, Mapping):
            raise ValueError("orderbook payload must be a mapping")
        return parse_kalshi_orderbook(
            payload, ticker=ticker, received_at=received_at, exchange_ts=exchange_ts
        )


# Alias used by some callers.
KalshiReadOnlyClient = KalshiPaperCollector

__all__ = [
    "KALSHI_ALLOWED_HOSTS",
    "KALSHI_ALLOWED_READ_PATHS",
    "KALSHI_FORBIDDEN_SEGMENTS",
    "KALSHI_SERIES_SUFFIXES",
    "KALSHI_MAKER_FEE_RATE",
    "KALSHI_PAPER_VERSION",
    "KALSHI_TAKER_FEE_RATE",
    "BookSnapshot",
    "InsufficientDepth",
    "KalshiExecutionCost",
    "KalshiPaperCollector",
    "KalshiReadOnlyClient",
    "ceil_cent",
    "compute_kalshi_fee_usd",
    "compute_kalshi_maker_fee_usd",
    "compute_kalshi_taker_fee_usd",
    "depth_walked_cost",
    "parse_kalshi_orderbook",
    "validate_kalshi_url",
]
