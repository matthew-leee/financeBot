"""Hyperliquid paper venue adapter (SPEC-W6-02).

The module is deliberately read-only and paper-only.  Its only outbound
traffic is a standard-library ``POST`` to the single allow-listed public
information URL, restricted to the three allow-listed payload types.  There
is no credential handling and no trading capability.  The funding-arbitrage
and maker-breakout helpers are offline paper accounting over a
:class:`HlMarketSnapshot` captured by the read-only collector.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import numbers
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from src.edge import SymbolCostModel
from src.intel.recorder import CLOCK_SKEW_THRESHOLD_SECONDS, BookSnapshot

HYPERLIQUID_VENUE_VERSION = "1.0.0"
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
HYPERLIQUID_ALLOWED_URLS: frozenset[str] = frozenset({HYPERLIQUID_INFO_URL})
HYPERLIQUID_ALLOWED_INFO_TYPES: frozenset[str] = frozenset(
    {
        "metaAndAssetCtxs",
        "spotMetaAndAssetCtxs",
        "l2Book",
        "fundingHistory",
        "candleSnapshot",
    }
)
HYPERLIQUID_TIER0_MAKER_FEE_BPS = 1.5
HYPERLIQUID_TIER0_TAKER_FEE_BPS = 4.5
HYPERLIQUID_TARGET_MAKER_FEE_BPS = 1.0
# Wave 7 verified native-spot fee schedule (zero gas on Hyperliquid).
HYPERLIQUID_SPOT_MAKER_FEE_BPS = 4.0
HYPERLIQUID_SPOT_TAKER_FEE_BPS = 7.0
HYPERLIQUID_PERP_MAKER_FEE_BPS = HYPERLIQUID_TIER0_MAKER_FEE_BPS
HYPERLIQUID_PERP_TAKER_FEE_BPS = HYPERLIQUID_TIER0_TAKER_FEE_BPS
HYPERLIQUID_GAS_COST_USD = 0.0
# 0.01% per 8h interest component == 0.0000125 per hour == 10.95% APR.
HYPERLIQUID_BASELINE_FUNDING_RATE_HOURLY = 0.0001 / 8.0
HYPERLIQUID_BASELINE_FUNDING_INTERVALS_PER_DAY = 3
HYPERLIQUID_BASELINE_INTEREST_APR = 0.1095
HYPERLIQUID_NATIVE_SPOT_BASES: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE")
HYPERLIQUID_WRAPPED_SPOT_BASE_MAP: dict[str, str] = {
    "UBTC": "BTC",
    "UETH": "ETH",
    "USOL": "SOL",
    "UFART": "FARTCOIN",
    "UPUMP": "PUMP",
    "UXPL": "XPL",
}


def canonical_perp_base_for_spot(token_name: str) -> str:
    """Map a spot token/pair base to its canonical perpetual base.

    Wrapped Hyperliquid spot bases (``UBTC``, ``UETH``, ``USOL`` ...) map
    to their perpetual equivalent; native bases pass through unchanged.
    """

    if not isinstance(token_name, str) or not token_name.strip():
        raise ValueError("token_name must be a non-empty string")
    head = token_name.strip().upper().split("/")[0].strip()
    if not head:
        raise ValueError("token_name must be a non-empty string")
    return HYPERLIQUID_WRAPPED_SPOT_BASE_MAP.get(head, head)

_BPS_PER_UNIT = 1e4
_HOURS_PER_DAY = 24.0
_DAYS_PER_YEAR = 365.0
_DELTA_TOLERANCE = 1e-9
# Venue ``fundingHistory`` timestamps drift by milliseconds per hour; a
# 5-minute slack keeps exactly-hourly grids from failing the trailing-window
# span check by tens of milliseconds while still rejecting clustered bursts.
_FUNDING_WINDOW_TOLERANCE_MS = 300_000

Transport = Callable[[str, Mapping[str, Any], float], Any]


class HyperliquidError(RuntimeError):
    """Base class for every Hyperliquid paper-venue failure."""


class HyperliquidEndpointError(HyperliquidError):
    """The request URL or the HTTP interaction with the information service failed."""


class HyperliquidPayloadError(HyperliquidError):
    """A response body was missing, malformed, crossed or numerically invalid."""


# ---------------------------------------------------------------------------
# Boundary validation
# ---------------------------------------------------------------------------


def validate_hyperliquid_url(url: str) -> str:
    """Return ``url`` when it is the one allow-listed public information URL.

    Membership is exact: a prefix match would accept an attacker-controlled
    path such as ``https://api.hyperliquid.xyz/info/...`` and a suffix match
    would accept a different host.  Anything else fails closed.
    """

    if not isinstance(url, str) or url not in HYPERLIQUID_ALLOWED_URLS:
        raise HyperliquidEndpointError(
            f"URL {url!r} is not the allow-listed Hyperliquid information URL"
        )
    return url


def validate_info_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an information request body and return a plain ``dict`` copy.

    Only the three read-only information types are accepted.  A trading
    payload type can therefore never be shaped by this module.
    """

    if not isinstance(payload, Mapping):
        raise HyperliquidPayloadError("information payload must be a mapping")
    payload_type = payload.get("type")
    if not isinstance(payload_type, str):
        raise HyperliquidPayloadError("information payload type must be a string")
    if payload_type not in HYPERLIQUID_ALLOWED_INFO_TYPES:
        raise HyperliquidPayloadError(
            f"information payload type {payload_type!r} is not allow-listed"
        )
    return dict(payload)


# ---------------------------------------------------------------------------
# Small numeric / time helpers
# ---------------------------------------------------------------------------


def _finite_real(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _positive_real(value: Any, name: str) -> float:
    number = _finite_real(value, name)
    if number <= 0.0:
        raise ValueError(f"{name} must be greater than zero")
    return number


def _nonnegative_real(value: Any, name: str) -> float:
    number = _finite_real(value, name)
    if number < 0.0:
        raise ValueError(f"{name} must be non-negative")
    return number


def _payload_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or value is None:
        raise HyperliquidPayloadError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HyperliquidPayloadError(f"{name} must be a finite number") from exc
    if not math.isfinite(number):
        raise HyperliquidPayloadError(f"{name} must be finite")
    return number


def _payload_positive(value: Any, name: str) -> float:
    number = _payload_number(value, name)
    if number <= 0.0:
        raise HyperliquidPayloadError(f"{name} must be greater than zero")
    return number


def _payload_nonnegative(value: Any, name: str) -> float:
    number = _payload_number(value, name)
    if number < 0.0:
        raise HyperliquidPayloadError(f"{name} must be non-negative")
    return number


def _as_utc(value: Any, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{name} must be a datetime")
    try:
        offset = value.utcoffset()
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} has an invalid timezone") from exc
    if value.tzinfo is None or offset is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _milliseconds_to_datetime(value: Any) -> datetime:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise HyperliquidPayloadError("time must be a positive integer millisecond stamp")
    seconds, milliseconds = divmod(value, 1000)
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc) + timedelta(
            milliseconds=milliseconds
        )
    except (OverflowError, OSError, ValueError) as exc:
        raise HyperliquidPayloadError(
            "time is outside the representable datetime range"
        ) from exc


def _positive_millisecond(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer millisecond stamp")
    return value


def _canonical_hash(value: Any) -> str:
    try:
        encoded = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise HyperliquidPayloadError("payload cannot be canonicalised") from exc
    return hashlib.sha256(encoded).hexdigest()


def _is_crossed(
    bids: tuple[tuple[float, float], ...],
    asks: tuple[tuple[float, float], ...],
) -> bool:
    return bool(bids and asks and not bids[0][0] < asks[0][0])


# ---------------------------------------------------------------------------
# Immutable market snapshot
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HlMarketSnapshot:
    """One immutable read-only Hyperliquid perpetual market observation.

    ``exchange_ts`` is the verbatim UTC instant decoded from the public book
    time stamp and ``received_at`` is the local receipt instant.  Neither is
    clamped: a future venue stamp is reported as a negative skew and a
    positive skew above the Wave 3 threshold is flagged, never repaired.
    """

    symbol: str
    exchange_ts: datetime
    received_at: datetime
    clock_skew_seconds: float
    clock_skew_flagged: bool
    mark_price: float
    mid_price: float
    bid: float
    ask: float
    funding_hourly: float
    funding_apr: float
    open_interest: float
    book: BookSnapshot

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        exchange_ts = _as_utc(self.exchange_ts, "exchange_ts")
        received_at = _as_utc(self.received_at, "received_at")
        object.__setattr__(self, "exchange_ts", exchange_ts)
        object.__setattr__(self, "received_at", received_at)
        if not isinstance(self.clock_skew_flagged, bool):
            raise ValueError("clock_skew_flagged must be a boolean")
        skew = _finite_real(self.clock_skew_seconds, "clock_skew_seconds")
        expected_skew = (received_at - exchange_ts).total_seconds()
        if not math.isclose(
            skew, expected_skew, rel_tol=1e-9, abs_tol=1e-6
        ):
            raise ValueError("clock_skew_seconds does not match the timestamps")
        expected_flag = (
            skew < 0.0 or skew > CLOCK_SKEW_THRESHOLD_SECONDS
        )
        if self.clock_skew_flagged is not expected_flag:
            raise ValueError(
                "clock_skew_flagged does not match the Wave 3 threshold rule"
            )
        for name in ("mark_price", "mid_price", "bid", "ask"):
            _positive_real(getattr(self, name), name)
        _finite_real(self.funding_hourly, "funding_hourly")
        _finite_real(self.funding_apr, "funding_apr")
        _nonnegative_real(self.open_interest, "open_interest")
        if not self.bid <= self.mid_price <= self.ask:
            raise ValueError("mid_price must lie between bid and ask")
        if not isinstance(self.book, BookSnapshot):
            raise TypeError("book must be a BookSnapshot")
        if self.book.venue != "hyperliquid" or self.book.market_id != self.symbol:
            raise ValueError("book must be the Hyperliquid book for this symbol")


# ---------------------------------------------------------------------------
# Read-only public information collector
# ---------------------------------------------------------------------------


def _stdlib_info_transport(
    url: str, payload: Mapping[str, Any], timeout_seconds: float
) -> Any:
    """The only network code in this module: a plain HTTPS information read."""

    validate_hyperliquid_url(url)
    body = json.dumps(
        validate_info_payload(payload), separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": f"financebot-hyperliquid-paper/{HYPERLIQUID_VENUE_VERSION}",
        },
    )
    try:
        response = urllib.request.urlopen(request, timeout=timeout_seconds)
    except urllib.error.HTTPError as exc:
        raise HyperliquidEndpointError(
            f"information URL returned HTTP status {exc.code}"
        ) from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise HyperliquidEndpointError(
            f"information URL is unreachable: {exc}"
        ) from exc
    try:
        getcode = getattr(response, "getcode", None)
        status = getcode() if callable(getcode) else getattr(response, "status", None)
        raw = response.read()
    except (OSError, TimeoutError) as exc:
        raise HyperliquidEndpointError(
            f"information URL read failed: {exc}"
        ) from exc
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except OSError:
                pass
    if status != 200:
        raise HyperliquidEndpointError(
            f"information URL returned HTTP status {status!r}"
        )
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HyperliquidPayloadError("response body is not valid JSON") from exc


def _parse_asset_context(
    context: Any, field_prefix: str
) -> tuple[float, float, float]:
    if not isinstance(context, Mapping):
        raise HyperliquidPayloadError(f"{field_prefix} must be an object")
    mark_price = _payload_positive(context.get("markPx"), f"{field_prefix}.markPx")
    funding = _payload_number(context.get("funding"), f"{field_prefix}.funding")
    open_interest = _payload_nonnegative(
        context.get("openInterest"), f"{field_prefix}.openInterest"
    )
    # Optional venue price fields are validated when present: a NaN in any
    # published price is malformed even if this module derives mid from the
    # book instead of trusting the lagging context mid.
    for optional in ("midPx", "oraclePx", "prevDayPx"):
        if optional in context and context[optional] is not None:
            _payload_positive(context[optional], f"{field_prefix}.{optional}")
    return mark_price, funding, open_interest


def _normalize_coin_input(coin: str) -> str:
    """Return the wire coin name for a caller-supplied coin string.

    Mixed-case wire names keep their verbatim spelling (for example a
    mixed-case listing stays as published by the venue) while a
    purely lowercase convenience input normalizes to uppercase.
    """

    text = coin.strip()
    if text == text.lower():
        return text.upper()
    return text


def _parse_meta_and_asset_contexts(payload: Any) -> dict[str, dict[str, Any]]:
    """Return ``{coin: context}`` from either the live wire shape or fixture.

    The live endpoint answers with ``[meta, assetCtxs]`` where ``meta`` holds
    a ``universe`` list and ``assetCtxs`` is positionally aligned with it.
    The committed live-verified fixture records the same data as a
    ``{coin: context}`` mapping; that convenience shape is accepted here so
    the exact verified payload can be replayed offline.
    """

    if isinstance(payload, Mapping):
        if "universe" in payload and "assetCtxs" in payload:
            meta = payload
            contexts = payload.get("assetCtxs")
        else:
            result: dict[str, dict[str, Any]] = {}
            seen_folded: set[str] = set()
            if not payload:
                raise HyperliquidPayloadError(
                    "metaAndAssetCtxs context mapping is empty"
                )
            for coin, context in payload.items():
                if not isinstance(coin, str) or not coin.strip():
                    raise HyperliquidPayloadError(
                        "metaAndAssetCtxs coin key must be a non-empty string"
                    )
                if not isinstance(context, Mapping):
                    raise HyperliquidPayloadError(
                        f"metaAndAssetCtxs context for {coin!r} must be an object"
                    )
                key = coin.strip()
                folded = key.casefold()
                if folded in seen_folded:
                    raise HyperliquidPayloadError(
                        f"duplicate asset context for {key!r}"
                    )
                seen_folded.add(folded)
                result[key] = dict(context)
            return result
    else:
        meta = None
        contexts = None

    if isinstance(payload, (list, tuple)):
        if len(payload) != 2:
            raise HyperliquidPayloadError(
                "metaAndAssetCtxs response must hold meta and asset contexts"
            )
        meta, contexts = payload[0], payload[1]

    if not isinstance(meta, Mapping):
        raise HyperliquidPayloadError("metaAndAssetCtxs meta must be an object")
    universe = meta.get("universe")
    if not isinstance(universe, (list, tuple)) or not universe:
        raise HyperliquidPayloadError(
            "metaAndAssetCtxs universe must be a non-empty list"
        )
    if not isinstance(contexts, (list, tuple)):
        raise HyperliquidPayloadError(
            "metaAndAssetCtxs asset contexts must be a list"
        )
    if len(contexts) != len(universe):
        raise HyperliquidPayloadError(
            "metaAndAssetCtxs universe and asset contexts must align"
        )

    result = {}
    seen_folded: set[str] = set()
    for index, (entry, context) in enumerate(zip(universe, contexts)):
        if not isinstance(entry, Mapping):
            raise HyperliquidPayloadError(
                f"metaAndAssetCtxs universe[{index}] must be an object"
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise HyperliquidPayloadError(
                f"metaAndAssetCtxs universe[{index}].name must be a string"
            )
        key = name.strip()
        folded = key.casefold()
        if folded in seen_folded:
            raise HyperliquidPayloadError(f"duplicate asset context for {key!r}")
        seen_folded.add(folded)
        if not isinstance(context, Mapping):
            raise HyperliquidPayloadError(
                f"metaAndAssetCtxs context for {key!r} must be an object"
            )
        result[key] = dict(context)
    return result


def _parse_l2_book(
    payload: Any, symbol: str
) -> tuple[int, tuple[tuple[float, float], ...], tuple[tuple[float, float], ...]]:
    if not isinstance(payload, Mapping):
        raise HyperliquidPayloadError(f"l2Book response for {symbol} must be an object")
    coin = payload.get("coin")
    if not isinstance(coin, str) or coin.strip().casefold() != symbol.strip().casefold():
        raise HyperliquidPayloadError(
            f"l2Book response coin {coin!r} does not match {symbol!r}"
        )
    time_value = payload.get("time")
    if isinstance(time_value, bool) or not isinstance(time_value, int):
        raise HyperliquidPayloadError("l2Book time must be an integer millisecond stamp")
    if time_value <= 0:
        raise HyperliquidPayloadError("l2Book time must be positive")
    levels = payload.get("levels")
    if not isinstance(levels, (list, tuple)) or len(levels) != 2:
        raise HyperliquidPayloadError(
            "l2Book levels must hold one bid side and one ask side"
        )

    parsed_sides: list[tuple[tuple[float, float], ...]] = []
    for side_index, side_levels in enumerate(levels):
        if not isinstance(side_levels, (list, tuple)) or not side_levels:
            raise HyperliquidPayloadError(
                f"l2Book side {side_index} must be a non-empty list"
            )
        side: list[tuple[float, float]] = []
        for level_index, level in enumerate(side_levels):
            if not isinstance(level, Mapping):
                raise HyperliquidPayloadError(
                    f"l2Book level {side_index}/{level_index} must be an object"
                )
            price = _payload_positive(
                level.get("px"), f"l2Book level {side_index}/{level_index} price"
            )
            size = _payload_positive(
                level.get("sz"), f"l2Book level {side_index}/{level_index} size"
            )
            side.append((price, size))
        parsed_sides.append(tuple(side))

    bids, asks = parsed_sides
    for index in range(len(bids) - 1):
        if not bids[index][0] > bids[index + 1][0]:
            raise HyperliquidPayloadError("l2Book bids must be strictly descending")
    for index in range(len(asks) - 1):
        if not asks[index][0] < asks[index + 1][0]:
            raise HyperliquidPayloadError("l2Book asks must be strictly ascending")
    if _is_crossed(bids, asks):
        raise HyperliquidPayloadError(
            f"l2Book for {symbol} is crossed: best bid {bids[0][0]!r} "
            f"is not below best ask {asks[0][0]!r}"
        )
    return time_value, bids, asks


def _call_transport(
    transport: Transport, url: str, payload: Mapping[str, Any], timeout: float
) -> Any:
    """Call an injected transport using the arity its callable declares.

    The documented injection shape is ``(url, payload, timeout_seconds)`` but
    a short two-argument fake is common in offline tests; both are supported
    without retrying a deliberately failing call.
    """

    if not (
        inspect.isfunction(transport) or inspect.ismethod(transport)
    ):
        return transport(url, payload, timeout)
    try:
        parameters = inspect.getfullargspec(transport)
    except (TypeError, ValueError):
        return transport(url, payload, timeout)
    positional = list(parameters.args)
    if inspect.ismethod(transport) and positional and positional[0] == "self":
        positional = positional[1:]
    variadic = parameters.varargs is not None
    if variadic or len(positional) >= 3:
        return transport(url, payload, timeout)
    if len(positional) == 2:
        return transport(url, payload)
    return transport(url)


class HyperliquidReadOnlyCollector:
    """Read-only collector for public Hyperliquid perpetual market data.

    ``transport`` is an offline injection point with the calling shape
    ``(url, payload, timeout_seconds) -> decoded JSON value``.  The default
    transport performs the single allow-listed HTTPS ``POST /info`` read.
    ``clock`` supplies the local receipt instant and defaults to the current
    UTC time.
    """

    def __init__(
        self,
        *,
        endpoint: str = HYPERLIQUID_INFO_URL,
        transport: Transport | None = None,
        clock: Callable[[], datetime] | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.endpoint = validate_hyperliquid_url(endpoint)
        if transport is not None and not callable(transport):
            raise TypeError("transport must be callable or None")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable or None")
        self.transport: Transport = transport or _stdlib_info_transport
        self.clock: Callable[[], datetime] = clock or _utc_now
        self.timeout_seconds = _positive_real(timeout_seconds, "timeout_seconds")

    def _snapshot_for_wire(
        self, symbol: str, contexts: Mapping[str, Mapping[str, Any]]
    ) -> HlMarketSnapshot:
        """Fetch and validate one snapshot for an exact wire coin name."""

        book_payload = self._info_request({"type": "l2Book", "coin": symbol})
        received_at = self._received_at()
        time_value, bids, asks = _parse_l2_book(book_payload, symbol)
        exchange_ts = _milliseconds_to_datetime(time_value)
        mark_price, funding_hourly, open_interest = _parse_asset_context(
            contexts[symbol], f"metaAndAssetCtxs[{symbol}]"
        )
        bid = bids[0][0]
        ask = asks[0][0]
        mid_price = (bid + ask) / 2.0
        if not bid <= mid_price <= ask:
            raise HyperliquidPayloadError(
                f"derived mid {mid_price!r} is outside {bid!r}/{ask!r}"
            )
        funding_apr = funding_hourly * _HOURS_PER_DAY * _DAYS_PER_YEAR
        if not math.isfinite(funding_apr):
            raise HyperliquidPayloadError("funding APR overflowed")
        clock_skew_seconds = (received_at - exchange_ts).total_seconds()
        clock_skew_flagged = (
            clock_skew_seconds < 0.0
            or clock_skew_seconds > CLOCK_SKEW_THRESHOLD_SECONDS
        )

        checksum = _canonical_hash(
            {
                "coin": symbol,
                "time": time_value,
                "bids": bids,
                "asks": asks,
            }
        )
        raw_hash = _canonical_hash(book_payload)
        try:
            book = BookSnapshot(
                venue="hyperliquid",
                market_id=symbol,
                exchange_ts=exchange_ts,
                received_at=received_at,
                bids=bids,
                asks=asks,
                checksum=checksum,
                raw_hash=raw_hash,
            )
        except (TypeError, ValueError) as exc:
            raise HyperliquidPayloadError(
                f"book for {symbol!r} failed Wave 3 validation: {exc}"
            ) from exc

        return HlMarketSnapshot(
            symbol=symbol,
            exchange_ts=exchange_ts,
            received_at=received_at,
            clock_skew_seconds=clock_skew_seconds,
            clock_skew_flagged=clock_skew_flagged,
            mark_price=mark_price,
            mid_price=mid_price,
            bid=bid,
            ask=ask,
            funding_hourly=funding_hourly,
            funding_apr=funding_apr,
            open_interest=open_interest,
            book=book,
        )

    def fetch_snapshots(
        self, symbols: Sequence[str] = ("BTC", "ETH")
    ) -> tuple[HlMarketSnapshot, ...]:
        """Collect one fully validated snapshot per requested symbol.

        Every symbol's book is parsed and validated before the tuple is
        returned.  A malformed response therefore raises
        :class:`HyperliquidPayloadError` with zero partial snapshots.
        """

        if isinstance(symbols, (str, bytes)):
            raise TypeError("symbols must be a sequence of symbol strings")
        raw_texts: list[str] = []
        for symbol in symbols:
            if not isinstance(symbol, str) or not symbol.strip():
                raise ValueError("symbols must contain non-empty strings")
            raw_texts.append(symbol.strip())
        if not raw_texts:
            raise ValueError("symbols must contain at least one symbol")
        unique_texts: list[str] = []
        seen_folded: set[str] = set()
        for text in raw_texts:
            folded = text.casefold()
            if folded not in seen_folded:
                seen_folded.add(folded)
                unique_texts.append(text)

        contexts = _parse_meta_and_asset_contexts(
            self._info_request({"type": "metaAndAssetCtxs"})
        )
        wire_by_fold = {wire.casefold(): wire for wire in contexts}
        resolved: list[str] = []
        seen_wire: set[str] = set()
        for text in unique_texts:
            wire = wire_by_fold.get(text.casefold())
            if wire is None:
                raise HyperliquidPayloadError(
                    f"metaAndAssetCtxs published no asset context for {text!r}"
                )
            if wire not in seen_wire:
                seen_wire.add(wire)
                resolved.append(wire)

        snapshots: list[HlMarketSnapshot] = []
        for symbol in resolved:
            snapshots.append(self._snapshot_for_wire(symbol, contexts))
        return tuple(snapshots)

    def fetch_snapshots_isolated(
        self, symbols: Sequence[str]
    ) -> tuple[tuple[HlMarketSnapshot, ...], dict[str, str]]:
        """Collect snapshots with per-coin fault isolation.

        The meta read runs once and a failure there raises.  Each
        coin's book read then runs in its own guard so one broken or
        delisted coin never aborts the healthy coins.
        """

        if isinstance(symbols, (str, bytes)):
            raise TypeError("symbols must be a sequence of symbol strings")
        raw_texts: list[str] = []
        for symbol in symbols:
            if not isinstance(symbol, str) or not symbol.strip():
                raise ValueError("symbols must contain non-empty strings")
            raw_texts.append(symbol.strip())
        if not raw_texts:
            raise ValueError("symbols must contain at least one symbol")
        unique_texts: list[str] = []
        seen_folded: set[str] = set()
        for text in raw_texts:
            folded = text.casefold()
            if folded not in seen_folded:
                seen_folded.add(folded)
                unique_texts.append(text)

        contexts = _parse_meta_and_asset_contexts(
            self._info_request({"type": "metaAndAssetCtxs"})
        )
        wire_by_fold = {wire.casefold(): wire for wire in contexts}
        healthy: list[HlMarketSnapshot] = []
        coin_errors: dict[str, str] = {}
        for text in unique_texts:
            wire = wire_by_fold.get(text.casefold())
            if wire is None:
                coin_errors[text] = (
                    "HyperliquidPayloadError: metaAndAssetCtxs published "
                    f"no asset context for {text!r}"
                )
                continue
            try:
                healthy.append(self._snapshot_for_wire(wire, contexts))
            except Exception as exc:  # noqa: BLE001 - per-coin isolation
                coin_errors[wire] = f"{type(exc).__name__}: {exc}"
        return (tuple(healthy), dict(coin_errors))

    def fetch_funding_history(
        self, coin: str, start_ms: int, end_ms: int
    ) -> tuple["FundingHistoryPoint", ...]:
        """Read the allow-listed public ``fundingHistory`` series.

        Hyperliquid publishes one hourly funding rate per record.  Each point
        is validated before it is returned; a malformed record fails the whole
        read with zero partial points.  An empty venue series is represented
        by an explicit empty tuple, never by a fabricated zero rate.
        """

        if not isinstance(coin, str) or not coin.strip():
            raise ValueError("coin must be a non-empty string")
        begin = _positive_millisecond(start_ms, "start_ms")
        finish = _positive_millisecond(end_ms, "end_ms")
        if not begin < finish:
            raise ValueError("start_ms must be strictly below end_ms")
        _milliseconds_to_datetime(begin)
        _milliseconds_to_datetime(finish)
        symbol = _normalize_coin_input(coin)
        response = self._info_request(
            {
                "type": "fundingHistory",
                "coin": symbol,
                "startTime": begin,
                "endTime": finish,
            }
        )
        if not isinstance(response, (list, tuple)):
            raise HyperliquidPayloadError(
                "fundingHistory response must be a list of records"
            )
        points: list[FundingHistoryPoint] = []
        for index, record in enumerate(response):
            if not isinstance(record, Mapping):
                raise HyperliquidPayloadError(
                    f"fundingHistory[{index}] must be an object"
                )
            record_coin = record.get("coin")
            if (
                not isinstance(record_coin, str)
                or record_coin.strip().casefold() != symbol.casefold()
            ):
                raise HyperliquidPayloadError(
                    f"fundingHistory[{index}].coin does not match {symbol!r}"
                )
            time_value = record.get("time")
            if (
                isinstance(time_value, bool)
                or not isinstance(time_value, int)
                or time_value <= 0
            ):
                raise HyperliquidPayloadError(
                    f"fundingHistory[{index}].time must be a positive "
                    "integer millisecond stamp"
                )
            rate = _payload_number(
                record.get("fundingRate"),
                f"fundingHistory[{index}].fundingRate",
            )
            premium_value = record.get("premium")
            premium = (
                None
                if premium_value is None
                else _payload_number(
                    premium_value, f"fundingHistory[{index}].premium"
                )
            )
            points.append(
                FundingHistoryPoint(
                    coin=symbol,
                    time_ms=time_value,
                    funding_rate=rate,
                    premium=premium,
                )
            )
        points.sort(key=lambda point: point.time_ms)
        for index in range(1, len(points)):
            if points[index - 1].time_ms == points[index].time_ms:
                raise HyperliquidPayloadError(
                    "fundingHistory returned duplicate timestamps"
                )
        return tuple(points)

    def discover_liquid_coins(
        self, min_oi_usd: float = 5_000_000.0
    ) -> tuple[str, ...]:
        """Return liquid perpetual coins from the single meta read.

        Coins are sorted by ``openInterest * markPx`` in USD descending;
        only coins at or above ``min_oi_usd`` are returned.  Malformed
        contexts are skipped, never priced with a default.
        """

        floor = _nonnegative_real(min_oi_usd, "min_oi_usd")
        contexts = _parse_meta_and_asset_contexts(
            self._info_request({"type": "metaAndAssetCtxs"})
        )
        ranked: list[tuple[float, str]] = []
        for coin, context in contexts.items():
            try:
                mark_price = _payload_positive(
                    context.get("markPx"), f"metaAndAssetCtxs[{coin}].markPx"
                )
                oi_coin = _payload_nonnegative(
                    context.get("openInterest"),
                    f"metaAndAssetCtxs[{coin}].openInterest",
                )
            except HyperliquidPayloadError:
                continue
            oi_usd = oi_coin * mark_price
            if not math.isfinite(oi_usd) or oi_usd < floor:
                continue
            ranked.append((oi_usd, coin))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return tuple(coin for _oi, coin in ranked)

    def fetch_spot_market_prices(self) -> dict[str, float]:
        """Return ``{canonical_perp_base: spot_mid_price}`` from spot ctxs.

        Each ``spotMeta`` universe entry is matched to its asset context
        strictly by ``ctx["coin"] == entry["name"]`` via a coin lookup
        map -- never positionally -- because the live spot universe is
        not aligned with the context list.  Wrapped bases (``UBTC`` ...)
        map to their canonical perpetual base; entries without a usable
        positive mid price are skipped, never zero-filled.

        Live ``spotMetaAndAssetCtxs`` entries look like
        ``{"name": "@142", "tokens": [197, 0]}`` where
        ``meta["tokens"]`` maps token ``index`` -> token ``name``
        (``UBTC``, ``UETH``, ``USOL``, ``HYPE``, ``USDC``, ``PURR``).
        Base/quote are resolved through that map; only USDC-quoted
        pairs are kept so USDH/USDE/USDT0 pairs never overwrite USDC
        prices.  Legacy fixtures without ``tokens`` (``"PURR/USDC"``,
        ``"UBTC/USDC"``) fall back to splitting ``entry["name"]``.
        """

        payload = self._info_request({"type": "spotMetaAndAssetCtxs"})
        universe: Any = None
        ctxs: Any = None
        meta_tokens: Any = []
        if isinstance(payload, (list, tuple)):
            if len(payload) != 2:
                raise HyperliquidPayloadError(
                    "spotMetaAndAssetCtxs response must hold meta and contexts"
                )
            meta_value, ctxs = payload[0], payload[1]
            if isinstance(meta_value, Mapping):
                universe = meta_value.get("universe")
                meta_tokens = meta_value.get("tokens", [])
            else:
                universe = meta_value
        elif isinstance(payload, Mapping):
            universe = payload.get("universe", payload.get("spotMeta"))
            if isinstance(universe, Mapping):
                universe = universe.get("universe")
            ctxs = payload.get("assetCtxs", payload.get("spotAssetCtxs"))
            meta_tokens = payload.get("tokens", [])
        if not isinstance(universe, (list, tuple)) or not universe:
            raise HyperliquidPayloadError(
                "spotMetaAndAssetCtxs universe must be a non-empty list"
            )
        if not isinstance(ctxs, (list, tuple)):
            raise HyperliquidPayloadError(
                "spotMetaAndAssetCtxs asset contexts must be a list"
            )
        token_names: dict[int, str] = {}
        if isinstance(meta_tokens, (list, tuple)):
            for token in meta_tokens:
                if not isinstance(token, Mapping):
                    continue
                index_value = token.get("index")
                token_name = token.get("name")
                if isinstance(index_value, bool):
                    continue
                try:
                    index_key = int(index_value)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                if not isinstance(token_name, str) or not token_name.strip():
                    continue
                token_names[index_key] = token_name.strip().upper()
        by_coin: dict[str, Mapping[str, Any]] = {}
        for entry_ctx in ctxs:
            if not isinstance(entry_ctx, Mapping):
                continue
            coin_value = entry_ctx.get("coin")
            if not isinstance(coin_value, str) or not coin_value.strip():
                continue
            by_coin[coin_value.strip()] = entry_ctx
        prices: dict[str, float] = {}
        for entry in universe:
            if isinstance(entry, Mapping):
                name_value = entry.get("name", entry.get("coin"))
                entry_tokens = entry.get("tokens")
            elif isinstance(entry, str):
                name_value = entry
                entry_tokens = None
            else:
                continue
            if not isinstance(name_value, str) or not name_value.strip():
                continue
            name = name_value.strip()
            entry_ctx = by_coin.get(name)
            if entry_ctx is None:
                continue
            # Resolve base/quote: tokens map first, name split as fallback.
            base_tok: str | None = None
            quote_tok: str | None = None
            if isinstance(entry_tokens, (list, tuple)) and len(entry_tokens) == 2:
                token_a, token_b = entry_tokens[0], entry_tokens[1]
                if not isinstance(token_a, bool) and not isinstance(
                    token_b, bool
                ):
                    try:
                        base_tok = token_names.get(int(token_a))  # type: ignore[arg-type]
                        quote_tok = token_names.get(int(token_b))  # type: ignore[arg-type]
                    except (TypeError, ValueError):
                        base_tok = None
                        quote_tok = None
                if base_tok is None or quote_tok is None:
                    continue
            elif "/" in name and not name.startswith("@"):
                base_part, _, quote_part = name.partition("/")
                base_tok = base_part.strip().upper() or None
                quote_tok = quote_part.strip().upper() or None
                if base_tok is None or quote_tok is None:
                    continue
            else:
                continue
            if quote_tok != "USDC":
                continue
            raw_price = entry_ctx.get("midPx", entry_ctx.get("markPx"))
            try:
                price = _payload_positive(
                    raw_price, f"spotAssetCtxs[{name}].midPx"
                )
            except HyperliquidPayloadError:
                continue
            try:
                canonical = canonical_perp_base_for_spot(base_tok)
            except ValueError:
                continue
            if canonical in prices and prices[canonical] != price:
                continue
            prices[canonical] = price
        return prices

    def fetch_candles(
        self,
        coin: str,
        interval: str = "1d",
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Read the allow-listed public ``candleSnapshot`` series."""

        if not isinstance(coin, str) or not coin.strip():
            raise ValueError("coin must be a non-empty string")
        if not isinstance(interval, str) or not interval.strip():
            raise ValueError("interval must be a non-empty string")
        symbol = _normalize_coin_input(coin)
        if end_ms is None:
            end_value = int(self._received_at().timestamp() * 1000)
        else:
            end_value = _positive_millisecond(end_ms, "end_ms")
        if start_ms is None:
            start_value = end_value - 90 * 24 * 3_600_000
        else:
            start_value = _positive_millisecond(start_ms, "start_ms")
        if not start_value < end_value:
            raise ValueError("start_ms must be strictly below end_ms")
        _milliseconds_to_datetime(start_value)
        _milliseconds_to_datetime(end_value)
        response = self._info_request(
            {
                "type": "candleSnapshot",
                "req": {
                    "coin": symbol,
                    "interval": interval.strip(),
                    "startTime": start_value,
                    "endTime": end_value,
                },
            }
        )
        if not isinstance(response, (list, tuple)):
            raise HyperliquidPayloadError(
                "candleSnapshot response must be a list of records"
            )
        candles: list[dict[str, Any]] = []
        for index, record in enumerate(response):
            if not isinstance(record, Mapping):
                raise HyperliquidPayloadError(
                    f"candleSnapshot[{index}] must be an object"
                )
            candles.append(dict(record))
        return tuple(candles)

    def _info_request(self, payload: Mapping[str, Any]) -> Any:
        validate_hyperliquid_url(self.endpoint)
        validated = validate_info_payload(payload)
        try:
            response = _call_transport(
                self.transport, self.endpoint, validated, self.timeout_seconds
            )
        except HyperliquidError:
            raise
        except Exception as exc:
            raise HyperliquidEndpointError(
                f"information transport failed: {type(exc).__name__}: {exc}"
            ) from exc
        if isinstance(response, (bytes, str)):
            try:
                response = json.loads(
                    response.decode("utf-8")
                    if isinstance(response, bytes)
                    else response
                )
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HyperliquidPayloadError(
                    "information transport returned invalid JSON"
                ) from exc
        return response

    def _received_at(self) -> datetime:
        try:
            return _as_utc(self.clock(), "clock")
        except (TypeError, ValueError) as exc:
            raise HyperliquidError(f"clock returned an invalid instant: {exc}") from exc


# ---------------------------------------------------------------------------
# Read-only fundingHistory analytics and native spot+perp universe
# ---------------------------------------------------------------------------


def fetch_funding_history(
    coin: str,
    start_ms: int,
    end_ms: int,
    *,
    collector: "HyperliquidReadOnlyCollector | None" = None,
    transport: Transport | None = None,
    clock: Callable[[], datetime] | None = None,
    endpoint: str = HYPERLIQUID_INFO_URL,
) -> tuple["FundingHistoryPoint", ...]:
    """Read ``fundingHistory`` through the read-only collector.

    Callers may inject a collector (preferred in offline tests) or the same
    transport/clock injection points used by
    :class:`HyperliquidReadOnlyCollector`.  No trading capability is exposed.
    """

    if collector is not None:
        if transport is not None or clock is not None:
            raise TypeError(
                "pass either collector or transport/clock, not both"
            )
        if not isinstance(collector, HyperliquidReadOnlyCollector):
            raise TypeError("collector must be a HyperliquidReadOnlyCollector")
    else:
        collector = HyperliquidReadOnlyCollector(
            endpoint=endpoint, transport=transport, clock=clock
        )
    return collector.fetch_funding_history(coin, start_ms, end_ms)


@dataclass(frozen=True)
class FundingHistoryPoint:
    """One verbatim hourly funding observation read from ``fundingHistory``.

    ``funding_rate`` is the venue's hourly rate.  ``funding_apr`` applies the
    same ``24 * 365`` annualisation used by :class:`HlMarketSnapshot`.
    """

    coin: str
    time_ms: int
    funding_rate: float
    premium: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.coin, str) or not self.coin.strip():
            raise ValueError("coin must be a non-empty string")
        object.__setattr__(self, "coin", _normalize_coin_input(self.coin))
        if (
            isinstance(self.time_ms, bool)
            or not isinstance(self.time_ms, int)
            or self.time_ms <= 0
        ):
            raise ValueError("time_ms must be a positive integer millisecond stamp")
        object.__setattr__(
            self, "funding_rate", _finite_real(self.funding_rate, "funding_rate")
        )
        if self.premium is not None:
            object.__setattr__(
                self, "premium", _finite_real(self.premium, "premium")
            )

    @property
    def timestamp(self) -> datetime:
        return _milliseconds_to_datetime(self.time_ms)

    @property
    def funding_apr(self) -> float:
        return self.funding_rate * _HOURS_PER_DAY * _DAYS_PER_YEAR


@dataclass(frozen=True)
class FundingHistoryMetrics:
    """RD-10 funding metrics; ``None`` means the series was insufficient."""

    funding_ema_24h_apr: float | None
    funding_ema_72h_apr: float | None
    oi_zscore_14d: float | None
    reasons: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return (
            self.funding_ema_24h_apr is not None
            and self.funding_ema_72h_apr is not None
            and self.oi_zscore_14d is not None
        )


@dataclass(frozen=True)
class SpotPerpUniverseEntry:
    """A live-eligible perp with a verified native Hyperliquid spot pair."""

    coin: str
    spot_pair: str
    mark_price: float
    perp_open_interest_coin: float
    perp_open_interest_usd: float
    native: bool


@dataclass(frozen=True)
class CarryAprDecomposition:
    """RD-10 baseline-interest decomposition for a funding carry series."""

    funding_apr: float
    baseline_interest_apr: float
    excess_over_baseline_apr: float
    fee_drag_apr: float
    net_carry_apr: float


def _coerce_funding_points(
    points: Sequence[FundingHistoryPoint] | Sequence[Mapping[str, Any]],
) -> tuple[FundingHistoryPoint, ...]:
    if isinstance(points, (str, bytes)):
        raise TypeError("funding points must be an iterable of records")
    try:
        items = list(points)
    except TypeError as exc:
        raise TypeError("funding points must be an iterable of records") from exc
    parsed: list[FundingHistoryPoint] = []
    for index, item in enumerate(items):
        if isinstance(item, FundingHistoryPoint):
            parsed.append(item)
            continue
        if isinstance(item, Mapping):
            coin_value = item.get("coin", "UNSPECIFIED")
            time_value = item.get(
                "time_ms", item.get("time", item.get("timestamp_ms"))
            )
            rate_value = item.get(
                "funding_rate", item.get("fundingRate", item.get("rate"))
            )
            parsed.append(
                FundingHistoryPoint(
                    coin=str(coin_value),
                    time_ms=time_value,  # type: ignore[arg-type]
                    funding_rate=rate_value,  # type: ignore[arg-type]
                    premium=item.get("premium"),
                )
            )
            continue
        if isinstance(item, (tuple, list)) and len(item) == 2:
            parsed.append(
                FundingHistoryPoint(
                    coin="UNSPECIFIED",
                    time_ms=item[0],
                    funding_rate=item[1],
                )
            )
            continue
        raise TypeError(f"funding point {index} is not a supported record")
    parsed.sort(key=lambda point: point.time_ms)
    for index in range(1, len(parsed)):
        if parsed[index - 1].time_ms == parsed[index].time_ms:
            raise ValueError("funding points contain duplicate timestamps")
    return tuple(parsed)


def funding_ema_apr(
    points: Sequence[FundingHistoryPoint] | Sequence[Mapping[str, Any]],
    window_hours: int,
) -> float | None:
    """Return the trailing hourly-funding EMA annualised to APR.

    A window needs at least ``window_hours`` hourly observations spanning at
    least ``window_hours - 1`` hours.  An empty or insufficient series returns
    ``None``; it is never coerced to a zero rate.
    """

    if (
        isinstance(window_hours, bool)
        or not isinstance(window_hours, int)
        or window_hours <= 0
    ):
        raise ValueError("window_hours must be a positive integer")
    parsed = _coerce_funding_points(points)
    if not parsed:
        return None
    end_ms = parsed[-1].time_ms
    start_ms = end_ms - window_hours * 3_600_000 - _FUNDING_WINDOW_TOLERANCE_MS
    window = [point for point in parsed if point.time_ms >= start_ms]
    if len(window) < window_hours:
        return None
    if (
        window[-1].time_ms - window[0].time_ms
        < (window_hours - 1) * 3_600_000 - _FUNDING_WINDOW_TOLERANCE_MS
    ):
        return None
    alpha = 2.0 / (window_hours + 1.0)
    value = window[0].funding_rate
    for point in window[1:]:
        value = alpha * point.funding_rate + (1.0 - alpha) * value
    apr = value * _HOURS_PER_DAY * _DAYS_PER_YEAR
    return apr if math.isfinite(apr) else None


def funding_ema_24h_apr(
    points: Sequence[FundingHistoryPoint] | Sequence[Mapping[str, Any]],
) -> float | None:
    return funding_ema_apr(points, 24)


def funding_ema_72h_apr(
    points: Sequence[FundingHistoryPoint] | Sequence[Mapping[str, Any]],
) -> float | None:
    return funding_ema_apr(points, 72)


def _coerce_oi_points(
    observations: Sequence[Any],
) -> tuple[tuple[int, float], ...]:
    if isinstance(observations, (str, bytes)):
        raise TypeError(
            "open-interest observations must be an iterable of records"
        )
    try:
        items = list(observations)
    except TypeError as exc:
        raise TypeError(
            "open-interest observations must be an iterable of records"
        ) from exc
    parsed: list[tuple[int, float]] = []
    for index, item in enumerate(items):
        if isinstance(item, bool):
            raise TypeError("open-interest observations must be numeric")
        if isinstance(item, numbers.Real):
            time_value = index + 1
            oi_value = float(item)
        elif isinstance(item, Mapping):
            time_value = item.get(
                "time_ms", item.get("time", item.get("timestamp_ms", index + 1))
            )
            oi_value = item.get(
                "open_interest",
                item.get("openInterest", item.get("oi")),
            )
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            time_value, oi_value = item[0], item[1]
        else:
            raise TypeError(
                f"open-interest observation {index} is not a supported record"
            )
        if (
            isinstance(time_value, bool)
            or not isinstance(time_value, int)
            or time_value <= 0
        ):
            raise ValueError(
                "open-interest timestamps must be positive integer millisecond "
                "stamps or observation indices"
            )
        if isinstance(oi_value, bool) or oi_value is None:
            raise ValueError("open_interest must be a finite number")
        try:
            oi_number = float(oi_value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("open_interest must be a finite number") from exc
        if not math.isfinite(oi_number) or oi_number < 0.0:
            raise ValueError("open_interest must be finite and non-negative")
        parsed.append((time_value, oi_number))
    parsed.sort(key=lambda pair: pair[0])
    for index in range(1, len(parsed)):
        if parsed[index - 1][0] == parsed[index][0]:
            raise ValueError(
                "open-interest observations contain duplicate timestamps"
            )
    return tuple(parsed)


def oi_zscore_14d(observations: Sequence[Any]) -> float | None:
    """Population z-score of the latest 14-day open-interest observation.

    Fewer than 14 observations, a non-positive standard deviation, or a
    non-finite result all return ``None`` rather than a fabricated score.
    """

    parsed = _coerce_oi_points(observations)
    if len(parsed) < 14:
        return None
    window = parsed[-14:]
    values = [value for _time_value, value in window]
    mean = math.fsum(values) / float(len(values))
    variance = (
        math.fsum((value - mean) ** 2 for value in values)
        / float(len(values))
    )
    if variance <= 0.0:
        return None
    std = math.sqrt(variance)
    if not math.isfinite(std) or std <= 0.0:
        return None
    score = (values[-1] - mean) / std
    return score if math.isfinite(score) else None


def funding_history_metrics(
    points: Sequence[FundingHistoryPoint] | Sequence[Mapping[str, Any]],
    open_interest: Sequence[Any] = (),
) -> FundingHistoryMetrics:
    """Compute the RD-10 24h/72h funding and 14d OI metrics."""

    ema_24h = funding_ema_24h_apr(points)
    ema_72h = funding_ema_72h_apr(points)
    oi_score = oi_zscore_14d(open_interest)
    reasons: list[str] = []
    if ema_24h is None:
        reasons.append("funding_history_insufficient_for_24h")
    if ema_72h is None:
        reasons.append("funding_history_insufficient_for_72h")
    if oi_score is None:
        reasons.append("open_interest_history_insufficient_for_14d")
    return FundingHistoryMetrics(
        funding_ema_24h_apr=ema_24h,
        funding_ema_72h_apr=ema_72h,
        oi_zscore_14d=oi_score,
        reasons=tuple(reasons),
    )


def _spot_pair_metadata(base: str, value: Any) -> tuple[str, bool] | None:
    canonical_base = canonical_perp_base_for_spot(base)

    def _native_for_pair(pair_text: str) -> bool:
        token = pair_text.split("/")[0].strip().upper() if "/" in pair_text else pair_text.strip().upper()
        if token in HYPERLIQUID_WRAPPED_SPOT_BASE_MAP:
            return canonical_perp_base_for_spot(token) == canonical_base
        return canonical_base in HYPERLIQUID_NATIVE_SPOT_BASES

    if isinstance(value, str):
        pair = value.strip().upper()
        if "/" not in pair:
            if pair == canonical_base and canonical_base in HYPERLIQUID_NATIVE_SPOT_BASES:
                pair = f"{canonical_base}/USDC"
            else:
                return None
        native = _native_for_pair(pair)
    elif value is True:
        pair = f"{canonical_base}/USDC"
        native = True
    elif isinstance(value, Mapping):
        pair_value = value.get(
            "pair",
            value.get("spot_pair", value.get("market", value.get("name"))),
        )
        native_value = value.get("native", value.get("is_native"))
        canonical_value = value.get(
            "canonical", value.get("is_canonical")
        )
        if native_value is None and isinstance(canonical_value, bool):
            native_value = canonical_value
        verified_value = value.get("verified")
        if verified_value is not None and verified_value is not True:
            return None
        if native_value is None and verified_value is True:
            native_value = True
        if pair_value is not None and isinstance(pair_value, str) and "/" in pair_value:
            pair_probe = pair_value.strip().upper()
            if native_value is None:
                native_value = _native_for_pair(pair_probe)
        if native_value is None:
            native = canonical_base in HYPERLIQUID_NATIVE_SPOT_BASES
        elif isinstance(native_value, bool):
            native = native_value
        else:
            return None
        if pair_value is None:
            if not native:
                return None
            pair = f"{canonical_base}/USDC"
        elif isinstance(pair_value, str):
            pair = pair_value.strip().upper()
        else:
            return None
    else:
        return None
    parts = pair.split("/")
    if len(parts) != 2:
        return None
    pair_token = parts[0].strip()
    if not pair_token or not parts[1].strip():
        return None
    try:
        if canonical_perp_base_for_spot(pair_token) != canonical_base:
            return None
    except ValueError:
        return None
    return f"{pair_token}/{parts[1].strip()}", native


def _spot_asset_registry(spot_assets: Any) -> dict[str, tuple[str, bool]]:
    registry: dict[str, tuple[str, bool]] = {}
    token_names: dict[int, str] = {}
    if isinstance(spot_assets, (list, tuple)) and len(spot_assets) == 2:
        first_value, second_value = spot_assets[0], spot_assets[1]
        if (
            isinstance(first_value, Mapping)
            and isinstance(first_value.get("universe"), (list, tuple))
            and isinstance(second_value, (list, tuple))
        ):
            for token in first_value.get("tokens", []) or []:
                if not isinstance(token, Mapping):
                    continue
                token_index = token.get("index")
                token_name = token.get("name")
                if isinstance(token_index, bool):
                    continue
                try:
                    index_key = int(token_index)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                if not isinstance(token_name, str) or not token_name.strip():
                    continue
                token_names[index_key] = token_name.strip().upper()
            spot_assets = first_value["universe"]
    if isinstance(spot_assets, Mapping) and isinstance(
        spot_assets.get("universe"), (list, tuple)
    ):
        for token in spot_assets.get("tokens", []) or []:
            if not isinstance(token, Mapping):
                continue
            token_index = token.get("index")
            token_name = token.get("name")
            if isinstance(token_index, bool):
                continue
            try:
                index_key = int(token_index)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if not isinstance(token_name, str) or not token_name.strip():
                continue
            token_names[index_key] = token_name.strip().upper()
        spot_assets = spot_assets["universe"]
    if isinstance(spot_assets, Mapping):
        source: list[tuple[Any, Any]] = list(spot_assets.items())
    elif isinstance(spot_assets, (list, tuple)):
        source = []
        for entry in spot_assets:
            if isinstance(entry, str):
                pair = entry.strip().upper()
                base = pair.split("/")[0]
                if not base:
                    raise ValueError("spot asset entry must name a base")
                if "/" not in pair:
                    pair = f"{base}/USDC"
                # A sequence is an explicit verified-pair whitelist.
                source.append((base, {"pair": pair, "native": True}))
            elif isinstance(entry, Mapping):
                entry_tokens = entry.get("tokens")
                if (
                    isinstance(entry_tokens, (list, tuple))
                    and len(entry_tokens) == 2
                    and token_names
                ):
                    token_a, token_b = entry_tokens[0], entry_tokens[1]
                    base_tok: str | None = None
                    quote_tok: str | None = None
                    if not isinstance(token_a, bool) and not isinstance(
                        token_b, bool
                    ):
                        try:
                            base_tok = token_names.get(int(token_a))  # type: ignore[arg-type]
                            quote_tok = token_names.get(int(token_b))  # type: ignore[arg-type]
                        except (TypeError, ValueError):
                            base_tok = None
                            quote_tok = None
                    if base_tok is None or quote_tok is None or quote_tok != "USDC":
                        continue
                    source.append(
                        (base_tok, {"pair": f"{base_tok}/USDC", "native": True})
                    )
                    continue
                base_value = entry.get("coin", entry.get("base"))
                if not isinstance(base_value, str) or not base_value.strip():
                    pair_value = entry.get("name", entry.get("pair"))
                    if isinstance(pair_value, str) and "/" in pair_value:
                        base_value = pair_value.split("/")[0]
                if not isinstance(base_value, str) or not base_value.strip():
                    raise ValueError("spot asset entry must carry a base")
                source.append((base_value, entry))
            else:
                raise TypeError("spot asset entries must be strings or mappings")
    else:
        raise TypeError("spot_assets must be a mapping or a sequence")
    for key, value in source:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("spot asset keys must be non-empty strings")
        base = canonical_perp_base_for_spot(key.strip())
        metadata = _spot_pair_metadata(base, value)
        if metadata is None:
            continue
        if base in registry and registry[base] != metadata:
            raise ValueError(f"conflicting spot asset metadata for {base!r}")
        registry[base] = metadata
    return registry


def select_spot_perp_universe(
    contexts: Mapping[str, Mapping[str, Any]],
    spot_assets: Any,
    min_oi_usd: float = 5_000_000.0,
) -> tuple[SpotPerpUniverseEntry, ...]:
    """Return live-eligible carry perps with verified native spot pairs.

    A perp is eligible only when its base has a verified native Hyperliquid
    spot pair in ``spot_assets`` and its mark-to-market open interest is at
    least ``min_oi_usd``.  The four canonical bases are verified by name; any
    other wrapper must carry ``native``/``canonical``/``verified`` metadata.
    Malformed or unverified contexts are omitted, never promoted with a
    default price or a fabricated open interest.
    """

    if not isinstance(contexts, Mapping):
        raise TypeError("contexts must be a mapping of coin to asset context")
    floor = _nonnegative_real(min_oi_usd, "min_oi_usd")
    registry = _spot_asset_registry(spot_assets)
    if not registry:
        return ()
    entries: list[SpotPerpUniverseEntry] = []
    seen: set[str] = set()
    for key, context in contexts.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("context keys must be non-empty strings")
        if not isinstance(context, Mapping):
            raise HyperliquidPayloadError(
                f"asset context for {key!r} must be an object"
            )
        base = key.strip().upper()
        if base in seen:
            raise HyperliquidPayloadError(
                f"duplicate asset context for {base!r}"
            )
        seen.add(base)
        metadata = registry.get(base)
        if metadata is None:
            continue
        spot_pair, native = metadata
        if not native:
            continue
        try:
            mark_price = _payload_positive(
                context.get("markPx"), f"metaAndAssetCtxs[{base}].markPx"
            )
            oi_coin = _payload_nonnegative(
                context.get("openInterest"),
                f"metaAndAssetCtxs[{base}].openInterest",
            )
        except HyperliquidPayloadError:
            continue
        oi_usd = oi_coin * mark_price
        if not math.isfinite(oi_usd) or oi_usd < floor:
            continue
        entries.append(
            SpotPerpUniverseEntry(
                coin=base,
                spot_pair=spot_pair,
                mark_price=mark_price,
                perp_open_interest_coin=oi_coin,
                perp_open_interest_usd=oi_usd,
                native=True,
            )
        )
    return tuple(entries)


def decompose_carry_apr(
    funding_apr: float, fee_drag_apr: float = 0.0
) -> CarryAprDecomposition:
    """Split carry APR into its 0.01%/8h baseline and excess components."""

    funding = _finite_real(funding_apr, "funding_apr")
    fee_drag = _nonnegative_real(fee_drag_apr, "fee_drag_apr")
    baseline = HYPERLIQUID_BASELINE_INTEREST_APR
    return CarryAprDecomposition(
        funding_apr=funding,
        baseline_interest_apr=baseline,
        excess_over_baseline_apr=funding - baseline,
        fee_drag_apr=fee_drag,
        net_carry_apr=funding - fee_drag,
    )


# ---------------------------------------------------------------------------
# Delta-neutral funding-rate arbitrage
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FundingArbPlan:
    symbol: str
    spot_qty: float
    perp_qty: float
    notional_usd: float
    entry_basis_bps: float
    adverse_basis_drag_bps: float
    funding_apr: float
    fees_round_trip_bps: float
    expected_net_apr: float
    margin_required_usd: float
    liq_price: float
    liquidation_buffer_bps: float
    authorized: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class FundingArbSimulationResult:
    cumulative_funding_usd: float
    total_fees_usd: float
    mtm_pnl_usd: float
    net_pnl_usd: float
    final_equity_usd: float
    liquidated: bool
    liquidation_price: float | None
    liquidation_step: int | None
    residual_delta: float


def plan_funding_arb(
    snapshot: HlMarketSnapshot,
    *,
    spot_mid_price: float,
    equity_usd: float,
    notional_usd: float | None = None,
    leverage: float = 2.0,
    max_leverage: float = 3.0,
    spot_fee_bps_one_way: float = 1.5,
    perp_fee_bps_one_way: float = HYPERLIQUID_TIER0_MAKER_FEE_BPS,
    hurdle_apr: float = 0.05,
    max_basis_bps: float = 50.0,
    min_liq_buffer_bps: float = 2000.0,
    maintenance_margin_rate: float = 0.05,
    turnover_per_year: float = 12.0,
    convergence_per_year: float = 12.0,
) -> FundingArbPlan:
    """Plan long spot + short perpetual delta-neutral funding capture.

    ``notional_usd`` is the per-leg notional.  When omitted it defaults to
    the largest fully deployed size whose spot outlay plus perpetual initial
    margin fit inside ``equity_usd``.  ``margin_required_usd`` reports that
    total capital requirement (spot cost plus perp initial margin).
    """

    if not isinstance(snapshot, HlMarketSnapshot):
        raise TypeError("snapshot must be an HlMarketSnapshot")
    spot_mid = _positive_real(spot_mid_price, "spot_mid_price")
    equity = _positive_real(equity_usd, "equity_usd")
    lev = _positive_real(leverage, "leverage")
    max_lev = _positive_real(max_leverage, "max_leverage")
    spot_fee = _nonnegative_real(
        spot_fee_bps_one_way, "spot_fee_bps_one_way"
    )
    perp_fee = _nonnegative_real(
        perp_fee_bps_one_way, "perp_fee_bps_one_way"
    )
    hurdle = _finite_real(hurdle_apr, "hurdle_apr")
    max_basis = _nonnegative_real(max_basis_bps, "max_basis_bps")
    min_liq_buffer = _nonnegative_real(
        min_liq_buffer_bps, "min_liq_buffer_bps"
    )
    margin_rate = _nonnegative_real(
        maintenance_margin_rate, "maintenance_margin_rate"
    )
    if margin_rate >= 1.0:
        raise ValueError("maintenance_margin_rate must be below 1.0")
    turnover = _nonnegative_real(turnover_per_year, "turnover_per_year")
    convergence = _nonnegative_real(convergence_per_year, "convergence_per_year")

    if notional_usd is None:
        notional = equity / (1.0 + 1.0 / lev)
    else:
        notional = _positive_real(notional_usd, "notional_usd")

    spot_qty = notional / spot_mid
    perp_qty = -spot_qty
    if abs(spot_qty + perp_qty) > _DELTA_TOLERANCE:
        raise ValueError("delta-neutral sizing failed")

    entry_basis_bps = (snapshot.mid_price / spot_mid - 1.0) * _BPS_PER_UNIT
    adverse_basis_drag_bps = max(0.0, -entry_basis_bps)
    fees_round_trip_bps = 2.0 * spot_fee + 2.0 * perp_fee
    expected_net_apr = (
        snapshot.funding_apr
        - (fees_round_trip_bps / _BPS_PER_UNIT) * turnover
        - (adverse_basis_drag_bps / _BPS_PER_UNIT) * convergence
    )
    margin_required_usd = notional * (1.0 + 1.0 / lev)
    liq_price = snapshot.mid_price * (1.0 + 1.0 / lev - margin_rate)
    liquidation_buffer_bps = (
        liq_price / snapshot.mark_price - 1.0
    ) * _BPS_PER_UNIT

    reasons: list[str] = []
    if not snapshot.funding_apr > 0.0:
        reasons.append("funding_apr_not_positive")
    if not expected_net_apr > hurdle:
        reasons.append("expected_net_apr_below_hurdle")
    if abs(entry_basis_bps) > max_basis + _DELTA_TOLERANCE:
        reasons.append("entry_basis_above_max")
    if liquidation_buffer_bps < min_liq_buffer:
        reasons.append("liquidation_buffer_below_min")
    if lev > max_lev:
        reasons.append("leverage_above_max")
    equity_tolerance = _DELTA_TOLERANCE * max(1.0, equity)
    if margin_required_usd > equity + equity_tolerance:
        reasons.append("margin_exceeds_equity")

    return FundingArbPlan(
        symbol=snapshot.symbol,
        spot_qty=spot_qty,
        perp_qty=perp_qty,
        notional_usd=notional,
        entry_basis_bps=entry_basis_bps,
        adverse_basis_drag_bps=adverse_basis_drag_bps,
        funding_apr=snapshot.funding_apr,
        fees_round_trip_bps=fees_round_trip_bps,
        expected_net_apr=expected_net_apr,
        margin_required_usd=margin_required_usd,
        liq_price=liq_price,
        liquidation_buffer_bps=liquidation_buffer_bps,
        authorized=not reasons,
        reasons=tuple(reasons),
    )


def simulate_funding_arb(
    plan: FundingArbPlan,
    *,
    entry_spot_price: float,
    entry_perp_price: float,
    equity_usd: float,
    hourly_ticks: Sequence[Mapping[str, float]],
    exit_fee_bps_round_trip: float | None = None,
) -> FundingArbSimulationResult:
    """Paper-account one funding-arb plan over hourly ticks.

    Entry fees are half of the planned round-trip fee schedule.  A short
    perpetual liquidates when its mark reaches ``plan.liq_price``; that tick's
    funding still accrues, both legs close, and the track stops.  When no
    liquidation happens the legs are marked to the final tick and exit fees
    are deducted.  ``exit_fee_bps_round_trip`` overrides the default exit fee
    (half of ``plan.fees_round_trip_bps``) in bps of exit notional.
    """

    if not isinstance(plan, FundingArbPlan):
        raise TypeError("plan must be a FundingArbPlan")
    entry_spot = _positive_real(entry_spot_price, "entry_spot_price")
    entry_perp = _positive_real(entry_perp_price, "entry_perp_price")
    equity = _positive_real(equity_usd, "equity_usd")
    if plan.spot_qty <= 0.0:
        raise ValueError("plan.spot_qty must be positive")
    if abs(plan.spot_qty + plan.perp_qty) > _DELTA_TOLERANCE:
        raise ValueError("plan is not delta neutral")
    entry_fee_bps = _nonnegative_real(
        plan.fees_round_trip_bps / 2.0, "plan.fees_round_trip_bps"
    )
    if exit_fee_bps_round_trip is None:
        exit_fee_bps = entry_fee_bps
    else:
        exit_fee_bps = _nonnegative_real(
            exit_fee_bps_round_trip, "exit_fee_bps_round_trip"
        )

    entry_notional = (
        plan.spot_qty * entry_spot + abs(plan.perp_qty) * entry_perp
    )
    entry_fees = (entry_fee_bps / _BPS_PER_UNIT) * entry_notional
    funding_payments: list[float] = []
    spot_mark = entry_spot
    perp_mark = entry_perp
    liquidated = False
    liquidation_step: int | None = None

    for index, tick in enumerate(hourly_ticks):
        if not isinstance(tick, Mapping):
            raise TypeError("each hourly tick must be a mapping")
        tick_spot = _positive_real(tick.get("spot_price"), "spot_price")
        tick_mark = _positive_real(tick.get("mark_price"), "mark_price")
        funding_hourly = _finite_real(
            tick.get("funding_hourly"), "funding_hourly"
        )
        spot_mark = tick_spot
        perp_mark = tick_mark
        funding_payments.append(
            -plan.perp_qty * tick_mark * funding_hourly
        )
        if plan.perp_qty < 0.0 and tick_mark >= plan.liq_price:
            liquidated = True
            liquidation_step = index
            perp_mark = plan.liq_price
            break

    spot_pnl = plan.spot_qty * (spot_mark - entry_spot)
    perp_pnl = plan.perp_qty * (perp_mark - entry_perp)
    mtm_pnl = spot_pnl + perp_pnl
    cumulative_funding = math.fsum(funding_payments)
    exit_notional = (
        plan.spot_qty * spot_mark + abs(plan.perp_qty) * perp_mark
    )
    exit_fees = (exit_fee_bps / _BPS_PER_UNIT) * exit_notional
    total_fees = entry_fees + exit_fees
    net_pnl = mtm_pnl + cumulative_funding - total_fees
    residual_delta = plan.spot_qty + plan.perp_qty

    return FundingArbSimulationResult(
        cumulative_funding_usd=cumulative_funding,
        total_fees_usd=total_fees,
        mtm_pnl_usd=mtm_pnl,
        net_pnl_usd=net_pnl,
        final_equity_usd=equity + net_pnl,
        liquidated=liquidated,
        liquidation_price=plan.liq_price if liquidated else None,
        liquidation_step=liquidation_step,
        residual_delta=residual_delta,
    )


# ---------------------------------------------------------------------------
# Maker-limit multi-day breakouts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MakerBreakoutPlan:
    symbol: str
    side: Literal["LONG", "SHORT"]
    entry_limit_price: float
    mark_price: float
    spread_bps: float
    atr_bps: float
    breakout_expected_move_bps: float
    expected_hold_days: float
    expected_funding_hourly: float
    equity_usd: float
    notional_usd: float
    leverage: float
    max_leverage: float
    maintenance_margin_rate: float
    maker_fee_bps: float
    taker_fee_bps: float
    allow_taker_fallback: bool
    max_taker_fee_bps: float
    fill_mode: Literal["touch", "trade_through"]
    quantity: float
    margin_required_usd: float
    liquidation_price: float
    liquidation_buffer_bps: float
    maker_round_trip_cost_bps: float
    taker_round_trip_cost_bps: float
    venue_round_trip_cost_bps: float
    funding_cost_bps: float
    gross_edge_bps: float
    net_edge_bps: float
    active_fee_bps: float
    taker_fallback_used: bool
    taker_net_edge_bps: float | None
    authorized: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class MakerBreakoutResult:
    symbol: str
    side: Literal["LONG", "SHORT"]
    entered: bool
    entry_bar_index: int | None
    exit_bar_index: int | None
    entry_price: float | None
    exit_price: float | None
    quantity: float
    gross_pnl_usd: float
    funding_pnl_usd: float
    fees_usd: float
    net_pnl_usd: float
    final_equity_usd: float
    liquidated: bool
    liquidation_price: float | None
    liquidation_bar_index: int | None
    bars_held: int


def _breakout_cost_model(
    symbol: str, active_fee_bps: float
) -> SymbolCostModel:
    """Shared Wave 2 cost model with explicit zero commission and safety."""

    return SymbolCostModel(
        commission_bps=0.0,
        venue_fee_bps=active_fee_bps,
        safety_margin_bps=0.0,
        per_symbol_commission_bps={symbol: 0.0},
    )


def plan_maker_breakout(
    *,
    symbol: str,
    side: Literal["LONG", "SHORT"],
    entry_limit_price: float,
    mark_price: float,
    spread_bps: float,
    atr_bps: float,
    breakout_expected_move_bps: float,
    expected_hold_days: float,
    expected_funding_hourly: float,
    equity_usd: float,
    notional_usd: float,
    leverage: float = 2.0,
    max_leverage: float = 3.0,
    maintenance_margin_rate: float = 0.05,
    maker_fee_bps: float = HYPERLIQUID_TIER0_MAKER_FEE_BPS,
    taker_fee_bps: float = HYPERLIQUID_TIER0_TAKER_FEE_BPS,
    allow_taker_fallback: bool = False,
    max_taker_fee_bps: float = HYPERLIQUID_TIER0_TAKER_FEE_BPS,
    fill_mode: Literal["touch", "trade_through"] = "trade_through",
) -> MakerBreakoutPlan:
    """Plan a paper maker-limit multi-day breakout with full cost accounting.

    The all-in round-trip cost comes from the shared Wave 2
    :class:`src.edge.SymbolCostModel` formula (full quoted spread, ATR-scaled
    slippage per side and the explicit maker fee per side).  Multi-day hourly
    funding is charged to longs and credited to shorts.  A taker fallback is
    refused unless it is explicitly enabled, the taker fee is inside its cap
    and the rechecked net edge stays strictly positive.
    """

    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string")
    if side not in ("LONG", "SHORT"):
        raise ValueError("side must be 'LONG' or 'SHORT'")
    if fill_mode not in ("touch", "trade_through"):
        raise ValueError("fill_mode must be 'touch' or 'trade_through'")
    entry = _positive_real(entry_limit_price, "entry_limit_price")
    mark = _positive_real(mark_price, "mark_price")
    spread = _nonnegative_real(spread_bps, "spread_bps")
    atr = _nonnegative_real(atr_bps, "atr_bps")
    expected_move = _finite_real(
        breakout_expected_move_bps, "breakout_expected_move_bps"
    )
    hold_days = _positive_real(expected_hold_days, "expected_hold_days")
    funding_hourly = _finite_real(
        expected_funding_hourly, "expected_funding_hourly"
    )
    equity = _positive_real(equity_usd, "equity_usd")
    notional = _positive_real(notional_usd, "notional_usd")
    lev = _positive_real(leverage, "leverage")
    max_lev = _positive_real(max_leverage, "max_leverage")
    margin_rate = _nonnegative_real(
        maintenance_margin_rate, "maintenance_margin_rate"
    )
    if margin_rate >= 1.0:
        raise ValueError("maintenance_margin_rate must be below 1.0")
    maker_fee = _nonnegative_real(maker_fee_bps, "maker_fee_bps")
    taker_fee = _nonnegative_real(taker_fee_bps, "taker_fee_bps")
    max_taker_fee = _nonnegative_real(
        max_taker_fee_bps, "max_taker_fee_bps"
    )
    if not isinstance(allow_taker_fallback, bool):
        raise ValueError("allow_taker_fallback must be a boolean")

    direction = 1.0 if side == "LONG" else -1.0
    funding_cost_bps = (
        direction
        * funding_hourly
        * hold_days
        * _HOURS_PER_DAY
        * _BPS_PER_UNIT
    )
    maker_model = _breakout_cost_model(symbol, maker_fee)
    maker_cost_bps = maker_model.all_in_round_trip_bps(
        spread_bps=spread, atr_bps=atr, symbol=symbol
    )
    maker_net_edge_bps = expected_move - maker_cost_bps - funding_cost_bps

    taker_model = _breakout_cost_model(symbol, taker_fee)
    taker_cost_bps = taker_model.all_in_round_trip_bps(
        spread_bps=spread, atr_bps=atr, symbol=symbol
    )
    taker_net_edge_bps = expected_move - taker_cost_bps - funding_cost_bps

    quantity = notional / entry
    if side == "LONG":
        liquidation_price = entry * (1.0 - 1.0 / lev + margin_rate)
        liquidation_buffer_bps = (
            (entry - liquidation_price) / entry
        ) * _BPS_PER_UNIT
    else:
        liquidation_price = entry * (1.0 + 1.0 / lev - margin_rate)
        liquidation_buffer_bps = (
            (liquidation_price - entry) / entry
        ) * _BPS_PER_UNIT
    margin_required = notional / lev

    reasons: list[str] = []
    active_fee = maker_fee
    active_cost_bps = maker_cost_bps
    net_edge_bps = maker_net_edge_bps
    taker_fallback_used = False

    if not maker_net_edge_bps > 0.0:
        if not allow_taker_fallback:
            reasons.append("taker_fallback_not_allowed")
        elif taker_fee > max_taker_fee:
            reasons.append("taker_fee_above_max")
        elif not taker_net_edge_bps > 0.0:
            reasons.append("taker_net_edge_not_positive")
        else:
            active_fee = taker_fee
            active_cost_bps = taker_cost_bps
            net_edge_bps = taker_net_edge_bps
            taker_fallback_used = True
    if not net_edge_bps > 0.0:
        reasons.append("net_edge_not_positive")
    if lev > max_lev:
        reasons.append("leverage_above_max")
    if liquidation_price <= 0.0 or liquidation_buffer_bps <= 0.0:
        reasons.append("liquidation_buffer_invalid")
    equity_tolerance = _DELTA_TOLERANCE * max(1.0, equity)
    if margin_required > equity + equity_tolerance:
        reasons.append("margin_exceeds_equity")

    return MakerBreakoutPlan(
        symbol=symbol.strip().upper(),
        side=side,
        entry_limit_price=entry,
        mark_price=mark,
        spread_bps=spread,
        atr_bps=atr,
        breakout_expected_move_bps=expected_move,
        expected_hold_days=hold_days,
        expected_funding_hourly=funding_hourly,
        equity_usd=equity,
        notional_usd=notional,
        leverage=lev,
        max_leverage=max_lev,
        maintenance_margin_rate=margin_rate,
        maker_fee_bps=maker_fee,
        taker_fee_bps=taker_fee,
        allow_taker_fallback=allow_taker_fallback,
        max_taker_fee_bps=max_taker_fee,
        fill_mode=fill_mode,
        quantity=quantity,
        margin_required_usd=margin_required,
        liquidation_price=liquidation_price,
        liquidation_buffer_bps=liquidation_buffer_bps,
        maker_round_trip_cost_bps=maker_cost_bps,
        taker_round_trip_cost_bps=taker_cost_bps,
        venue_round_trip_cost_bps=active_cost_bps,
        funding_cost_bps=funding_cost_bps,
        gross_edge_bps=expected_move,
        net_edge_bps=net_edge_bps,
        active_fee_bps=active_fee,
        taker_fallback_used=taker_fallback_used,
        taker_net_edge_bps=taker_net_edge_bps,
        authorized=not reasons,
        reasons=tuple(reasons),
    )


def _filled(
    side: str, fill_mode: str, high: float, low: float, limit_price: float
) -> bool:
    if side == "LONG":
        return low < limit_price if fill_mode == "trade_through" else low <= limit_price
    return high > limit_price if fill_mode == "trade_through" else high >= limit_price


def _parse_breakout_bar(
    bar: Mapping[str, float], index: int, plan: MakerBreakoutPlan
) -> tuple[float, float, float, float, float, float]:
    if not isinstance(bar, Mapping):
        raise TypeError(f"bar {index} must be a mapping")
    high = _positive_real(bar.get("high"), f"bars[{index}].high")
    low = _positive_real(bar.get("low"), f"bars[{index}].low")
    close = _positive_real(bar.get("close"), f"bars[{index}].close")
    if high < low:
        raise ValueError(f"bars[{index}] high must be at or above low")
    funding = bar.get("funding_hourly", plan.expected_funding_hourly)
    funding_hourly = _finite_real(funding, f"bars[{index}].funding_hourly")
    hours_value = bar.get("hours_per_bar", bar.get("hours", _HOURS_PER_DAY))
    hours_per_bar = _positive_real(hours_value, f"bars[{index}].hours_per_bar")
    mark_value = bar.get("mark_price", close)
    mark_price = _positive_real(mark_value, f"bars[{index}].mark_price")
    return high, low, close, funding_hourly, hours_per_bar, mark_price


def simulate_maker_breakout(
    plan: MakerBreakoutPlan,
    *,
    bars: Sequence[Mapping[str, float]],
    equity_usd: float,
) -> MakerBreakoutResult:
    """Replay a maker-limit breakout over daily/holding bars.

    Fill semantics are explicit: ``"touch"`` fills on a non-strict touch of
    the resting limit, while ``"trade_through"`` requires the bar to trade
    strictly through it (honest adverse-selection modelling).  Each holding
    bar accrues ``funding_hourly * hours_per_bar`` (default 24 hours) and
    isolated liquidation is checked against the bar high/low.
    """

    if not isinstance(plan, MakerBreakoutPlan):
        raise TypeError("plan must be a MakerBreakoutPlan")
    equity = _positive_real(equity_usd, "equity_usd")
    if plan.quantity <= 0.0:
        raise ValueError("plan.quantity must be positive")
    if plan.margin_required_usd > equity + _DELTA_TOLERANCE * max(1.0, equity):
        raise ValueError("equity does not cover the plan's initial margin")

    parsed = [
        _parse_breakout_bar(bar, index, plan)
        for index, bar in enumerate(bars)
    ]
    entry_index: int | None = None
    for index, (high, low, _close, _funding, _hours, _mark) in enumerate(parsed):
        if _filled(
            plan.side, plan.fill_mode, high, low, plan.entry_limit_price
        ):
            entry_index = index
            break

    if entry_index is None:
        return MakerBreakoutResult(
            symbol=plan.symbol,
            side=plan.side,
            entered=False,
            entry_bar_index=None,
            exit_bar_index=None,
            entry_price=None,
            exit_price=None,
            quantity=plan.quantity,
            gross_pnl_usd=0.0,
            funding_pnl_usd=0.0,
            fees_usd=0.0,
            net_pnl_usd=0.0,
            final_equity_usd=equity,
            liquidated=False,
            liquidation_price=None,
            liquidation_bar_index=None,
            bars_held=0,
        )

    direction = 1.0 if plan.side == "LONG" else -1.0
    entry_price = plan.entry_limit_price
    entry_fee = (
        plan.quantity * entry_price * plan.active_fee_bps / _BPS_PER_UNIT
    )
    funding_payments: list[float] = []
    liquidated = False
    liquidation_index: int | None = None
    exit_index = len(parsed) - 1
    exit_price = parsed[exit_index][2]

    for index in range(entry_index, len(parsed)):
        high, low, close, funding_hourly, hours_per_bar, mark_price = parsed[index]
        if plan.side == "LONG":
            liquidated_now = low <= plan.liquidation_price
        else:
            liquidated_now = high >= plan.liquidation_price
        if index > entry_index:
            funding_payments.append(
                -direction
                * plan.quantity
                * mark_price
                * funding_hourly
                * hours_per_bar
            )
        if liquidated_now:
            liquidated = True
            liquidation_index = index
            exit_index = index
            exit_price = plan.liquidation_price
            break
        if index == len(parsed) - 1:
            exit_price = close

    exit_fee = (
        plan.quantity * exit_price * plan.active_fee_bps / _BPS_PER_UNIT
    )
    total_fees = entry_fee + exit_fee
    funding_pnl = math.fsum(funding_payments)
    gross_pnl = direction * plan.quantity * (exit_price - entry_price)
    net_pnl = gross_pnl + funding_pnl - total_fees

    return MakerBreakoutResult(
        symbol=plan.symbol,
        side=plan.side,
        entered=True,
        entry_bar_index=entry_index,
        exit_bar_index=exit_index,
        entry_price=entry_price,
        exit_price=exit_price,
        quantity=plan.quantity,
        gross_pnl_usd=gross_pnl,
        funding_pnl_usd=funding_pnl,
        fees_usd=total_fees,
        net_pnl_usd=net_pnl,
        final_equity_usd=equity + net_pnl,
        liquidated=liquidated,
        liquidation_price=plan.liquidation_price if liquidated else None,
        liquidation_bar_index=liquidation_index,
        bars_held=exit_index - entry_index,
    )


__all__ = [
    "HYPERLIQUID_ALLOWED_INFO_TYPES",
    "HYPERLIQUID_ALLOWED_URLS",
    "HYPERLIQUID_BASELINE_FUNDING_INTERVALS_PER_DAY",
    "HYPERLIQUID_BASELINE_FUNDING_RATE_HOURLY",
    "HYPERLIQUID_BASELINE_INTEREST_APR",
    "HYPERLIQUID_GAS_COST_USD",
    "HYPERLIQUID_INFO_URL",
    "HYPERLIQUID_NATIVE_SPOT_BASES",
    "HYPERLIQUID_PERP_MAKER_FEE_BPS",
    "HYPERLIQUID_PERP_TAKER_FEE_BPS",
    "HYPERLIQUID_SPOT_MAKER_FEE_BPS",
    "HYPERLIQUID_SPOT_TAKER_FEE_BPS",
    "HYPERLIQUID_TARGET_MAKER_FEE_BPS",
    "HYPERLIQUID_TIER0_MAKER_FEE_BPS",
    "HYPERLIQUID_TIER0_TAKER_FEE_BPS",
    "HYPERLIQUID_VENUE_VERSION",
    "HYPERLIQUID_WRAPPED_SPOT_BASE_MAP",
    "CarryAprDecomposition",
    "FundingArbPlan",
    "FundingArbSimulationResult",
    "FundingHistoryMetrics",
    "FundingHistoryPoint",
    "HlMarketSnapshot",
    "HyperliquidEndpointError",
    "HyperliquidError",
    "HyperliquidPayloadError",
    "HyperliquidReadOnlyCollector",
    "MakerBreakoutPlan",
    "MakerBreakoutResult",
    "SpotPerpUniverseEntry",
    "canonical_perp_base_for_spot",
    "decompose_carry_apr",
    "fetch_funding_history",
    "funding_ema_24h_apr",
    "funding_ema_72h_apr",
    "funding_ema_apr",
    "funding_history_metrics",
    "oi_zscore_14d",
    "plan_funding_arb",
    "plan_maker_breakout",
    "select_spot_perp_universe",
    "simulate_funding_arb",
    "simulate_maker_breakout",
    "validate_hyperliquid_url",
    "validate_info_payload",
]
