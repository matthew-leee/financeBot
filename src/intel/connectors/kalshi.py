"""Kalshi historical backfill (SPEC-W3-07, FBOT-04(e)).

Read-only candlesticks only: every outbound URL is validated against a
strict HTTPS allow-list before the injected transport is called, and no
order or trading endpoint is ever reachable.  Candlesticks prefer
``yes_bid``/``yes_ask`` closes (``mid = (bid + ask) / 2``); a ``price``-
only candle is recorded as ``price_basis="last"`` and is never presented
as a mid.  All probabilities are validated to ``[0.0, 1.0]`` and crossed
book candles (``bid > ask``) are rejected and counted.  Bucket-close
availability, deterministic revision/event ids, resumable chunking,
rate limiting and coverage reporting match the Polymarket connector.

Trust boundary (D-029/D-030): validation is strict at the external
payload/URL boundary and fails closed; in-process Python callers are
trusted.  When ``retrieved_at`` is not supplied each event records
``retrieved_at == available_at`` so a re-run produces identical events
that :class:`IntelStore` accepts idempotently.
"""

from __future__ import annotations

import math
import numbers
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from ..models import IntelEvent, IntelValidationError, ensure_utc
from ..ontology import ONTOLOGY_VERSION
from .polymarket import (
    PENDING_FILTER_VERSION as _POLY_PENDING,
)
from .polymarket import (
    BackfillCoverage,
    BackfillResult,
    MarketPricePoint,
)
from .polymarket import (
    _build_event,
    _build_grid,
    _coerce_payload,
    _compute_coverage,
    _contains_forbidden_segment,
    _default_http_get,
    _extract_payload_metadata,
    _json_safe_metadata,
    _normalize_existing,
    _parse_timestamp_value,
    _plan_chunks,
    _revision_id,
    _validate_chunk_hours,
    _validate_delay,
    _validate_identifier,
    _validate_max_buckets,
    _validate_positive_int,
    _validate_probability,
)

# Re-export shared contract types so callers can import from either module.
__all__ = [
    "PENDING_FILTER_VERSION",
    "KALSHI_CONNECTOR_VERSION",
    "KALSHI_BASE_URL",
    "KALSHI_HOST",
    "KALSHI_CANDLESTICKS_PATH_TEMPLATE",
    "KALSHI_MARKET_METADATA_PATH_TEMPLATE",
    "BackfillCoverage",
    "BackfillResult",
    "MarketPricePoint",
    "build_market_metadata_url",
    "fetch_candlesticks",
    "validate_outbound_url",
]

KALSHI_CONNECTOR_VERSION = "1.0.0"

#: The 4-gate filter (SPEC-W3-09) re-stamps events before they are actionable.
PENDING_FILTER_VERSION = "4g-pending"

assert PENDING_FILTER_VERSION == _POLY_PENDING  # noqa: S101 - contract pin

KALSHI_HOST = "api.elections.kalshi.com"
KALSHI_BASE_URL = "https://api.elections.kalshi.com"
KALSHI_CANDLESTICKS_PATH_TEMPLATE = (
    "/trade-api/v2/series/{series_ticker}/markets/{market_ticker}"
    "/candlesticks"
)
KALSHI_MARKET_METADATA_PATH_TEMPLATE = "/trade-api/v2/markets/{market_ticker}"

_CANDLESTICKS_PATH_RE = re.compile(
    r"^/trade-api/v2/series/[^/]+/markets/[^/]+/candlesticks$"
)
_MARKET_PATH_RE = re.compile(r"^/trade-api/v2/markets/[^/]+$")

_BID_KEYS = ("yes_bid", "yes_bid_close", "bid", "bid_close")
_ASK_KEYS = ("yes_ask", "yes_ask_close", "ask", "ask_close")
_PRICE_KEYS = ("price", "close", "last_price", "last", "yes_price")
_START_KEYS = (
    "start_period_ts",
    "start_ts",
    "timestamp",
    "t",
    "event_time",
    "start_time",
    "period_start_ts",
)
_END_KEYS = (
    "end_period_ts",
    "end_ts",
    "close_ts",
    "end_time",
    "period_end_ts",
)
_VOLUME_KEYS = ("volume", "traded_volume", "liquidity")


def _validate_outbound_url(url: str) -> str:
    """Validate an outbound URL against the read-only allow-list (I5).

    Only HTTPS on ``api.elections.kalshi.com`` with
    ``/trade-api/v2/series/{s}/markets/{m}/candlesticks`` or
    ``/trade-api/v2/markets/{m}`` is allowed.  The bare ``trade`` segment
    is forbidden while the ``trade-api`` prefix segment of the read-only
    paths is allowed.  Order/trading segments, traversal, credentials,
    ports and fragments are rejected.
    """
    from urllib.parse import urlparse

    if not isinstance(url, str) or not url:
        raise IntelValidationError("outbound URL must be a non-empty string")
    try:
        parsed = urlparse(url)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError as exc:
        raise IntelValidationError(
            f"invalid outbound URL {url!r}: {exc}"
        ) from exc
    if parsed.scheme.lower() != "https":
        raise IntelValidationError(f"outbound URL must use https: {url!r}")
    if hostname is None or hostname.lower() != KALSHI_HOST:
        raise IntelValidationError(
            f"outbound URL host must be {KALSHI_HOST!r}: {url!r}"
        )
    if (
        parsed.username is not None
        or parsed.password is not None
        or port is not None
    ):
        raise IntelValidationError(
            f"outbound URL must not carry credentials or a port: {url!r}"
        )
    if parsed.fragment:
        raise IntelValidationError(
            f"outbound URL must not carry a fragment: {url!r}"
        )
    path = parsed.path or ""
    lowered = path.lower()
    if ".." in path or "%2e" in lowered or "\\" in path or "//" in path:
        raise IntelValidationError(
            f"outbound URL path contains traversal sequences: {path!r}"
        )
    if _contains_forbidden_segment(path):
        raise IntelValidationError(
            f"outbound URL path is a forbidden order/trading endpoint: "
            f"{path!r}"
        )
    if _CANDLESTICKS_PATH_RE.fullmatch(path):
        segments = path.split("/")
        # ["", "trade-api", "v2", "series", series, "markets", market, "candlesticks"]
        try:
            _validate_identifier(segments[4], "series_ticker")
            _validate_identifier(segments[6], "market_ticker")
        except IntelValidationError as exc:
            raise IntelValidationError(
                f"invalid candlesticks path segment: {exc}"
            ) from exc
        return url
    if _MARKET_PATH_RE.fullmatch(path):
        segment = path.split("/")[-1]
        try:
            _validate_identifier(segment, "market_ticker")
        except IntelValidationError as exc:
            raise IntelValidationError(
                f"invalid market metadata path segment: {exc}"
            ) from exc
        return url
    raise IntelValidationError(
        f"outbound URL path is not in the read-only allow-list: {path!r}"
    )


#: Public alias for tests/reviewers that need to assert the allow-list.
validate_outbound_url = _validate_outbound_url


def _build_candlesticks_url(
    series_ticker: str,
    market_ticker: str,
    start: datetime,
    end: datetime,
    period_minutes: int,
) -> str:
    path = KALSHI_CANDLESTICKS_PATH_TEMPLATE.format(
        series_ticker=quote(series_ticker, safe="-_."),
        market_ticker=quote(market_ticker, safe="-_."),
    )
    params = {
        "start_ts": str(int(start.timestamp())),
        "end_ts": str(int(end.timestamp())),
        "period_interval": str(period_minutes),
    }
    return f"{KALSHI_BASE_URL}{path}?{urlencode(params)}"


def build_market_metadata_url(market_ticker: str) -> str:
    """Read-only market metadata URL (allow-listed, validated)."""
    market = _validate_identifier(market_ticker, "market_ticker")
    url = (
        f"{KALSHI_BASE_URL}"
        + KALSHI_MARKET_METADATA_PATH_TEMPLATE.format(
            market_ticker=quote(market, safe="-_.")
        )
    )
    _validate_outbound_url(url)
    return url


def _extract_close(value: Any) -> Any:
    """Unwrap a nested candlestick leg, preferring ``close_dollars``.

    The real Kalshi API carries ``yes_bid``/``yes_ask``/``price`` as
    ``{"close_dollars": "0.5500"}`` (decimal string or number in
    ``[0.0, 1.0]``) or ``{"close": 0.55}`` (strict finite non-bool real
    in ``[0.0, 1.0]``).  ``close_dollars`` is checked first; a decimal
    string is converted to ``float`` here so downstream probability
    validation can range-check it.  Unparseable dollar values are
    returned verbatim so downstream strict validation rejects them
    (never silently scaled, never divided by 100).  A ``close`` string
    or cents value passes through untouched and is rejected downstream.
    """
    if isinstance(value, Mapping):
        if "close_dollars" in value and value["close_dollars"] is not None:
            dollars = value["close_dollars"]
            if isinstance(dollars, str):
                try:
                    return float(dollars.strip())
                except ValueError:
                    return dollars
            return dollars
        if "close" in value:
            return value["close"]
    return value


def _first_present(
    mapping: Mapping[str, Any], keys: tuple[str, ...]
) -> tuple[bool, Any]:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return True, mapping[key]
    return False, None


def _parse_volume(value: Any) -> float | None:
    """Best-effort volume (None when absent/invalid; never rejects a candle)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return None
    if not isinstance(value, numbers.Real):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        return None
    return number


def _extract_candlesticks_list(payload: Any) -> tuple[list[Any] | None, str | None]:
    if isinstance(payload, list):
        return payload, None
    if isinstance(payload, Mapping):
        for key in ("candlesticks", "candles", "data", "points"):
            if key in payload:
                value = payload[key]
                if isinstance(value, list):
                    return value, None
                return None, (
                    f"kalshi response '{key}' is not a list"
                )
        return None, "kalshi response is missing 'candlesticks' list"
    return None, "kalshi response is not a JSON object or list"


def fetch_candlesticks(
    *,
    series_ticker: str,
    market_ticker: str,
    start: datetime,
    end: datetime,
    period_minutes: int = 60,
    http_get: Callable[[str], Any] | None = None,
    sleeper: Callable[[float], None] | None = None,
    delay: float | None = None,
    retrieved_at: datetime | None = None,
    existing_revision_ids: Iterable[str] | None = None,
    chunk_hours: float | int | None = None,
    max_buckets_per_request: int | None = None,
    market_metadata: Mapping[str, Any] | None = None,
) -> BackfillResult:
    """Backfill Kalshi candlesticks into PIT events.

    ``http_get(url)`` and ``sleeper(seconds)`` are injected (tests never
    touch the network).  Feed/network/JSON failures degrade into
    ``errors``; invalid caller arguments (naive timestamps, ``start``
    after ``end``, non-positive period, traversal identifiers,
    disallowed URL paths) raise :class:`IntelValidationError`.
    """
    series = _validate_identifier(series_ticker, "series_ticker")
    market = _validate_identifier(market_ticker, "market_ticker")
    start_utc = ensure_utc(start, "start")
    end_utc = ensure_utc(end, "end")
    if start_utc > end_utc:
        raise IntelValidationError("start must be on or before end")
    period = _validate_positive_int(period_minutes, "period_minutes")
    bucket = timedelta(minutes=period)
    retrieved_utc = (
        None
        if retrieved_at is None
        else ensure_utc(retrieved_at, "retrieved_at")
    )
    effective_delay = _validate_delay(delay)
    existing_ids = _normalize_existing(existing_revision_ids)
    chunk_hours_val = _validate_chunk_hours(chunk_hours)
    max_buckets_val = _validate_max_buckets(max_buckets_per_request)
    caller_metadata = (
        None if market_metadata is None else _json_safe_metadata(market_metadata)
    )

    grid = _build_grid(start_utc, end_utc, bucket)
    chunks = _plan_chunks(
        grid,
        bucket,
        start=start_utc,
        end=end_utc,
        chunk_hours=chunk_hours_val,
        max_buckets_per_request=max_buckets_val,
    )
    sleep_fn = time.sleep if sleeper is None else sleeper
    get_fn = _default_http_get if http_get is None else http_get

    errors: list[str] = []
    rejected_count = 0
    parsed: list[tuple[datetime, float, float | None, float | None, float | None, str, datetime, str]] = []
    payload_metadata: dict[str, Any] | None = None

    for index, (chunk_start, chunk_end) in enumerate(chunks):
        if index > 0:
            sleep_fn(effective_delay)
        url = _build_candlesticks_url(series, market, chunk_start, chunk_end, period)
        _validate_outbound_url(url)
        try:
            raw_payload = get_fn(url)
        except Exception as exc:  # noqa: BLE001 - feed errors are non-fatal
            errors.append(
                f"kalshi fetch failed for chunk {index} "
                f"[{chunk_start.isoformat()}, {chunk_end.isoformat()}): {exc}"
            )
            continue
        try:
            payload = _coerce_payload(raw_payload)
        except Exception as exc:  # noqa: BLE001 - bad JSON is non-fatal
            errors.append(
                f"kalshi response is not valid JSON for chunk {index}: {exc}"
            )
            continue
        if payload_metadata is None:
            extracted = _extract_payload_metadata(payload)
            if extracted is not None:
                payload_metadata = extracted
        candles, schema_error = _extract_candlesticks_list(payload)
        if schema_error is not None:
            errors.append(schema_error)
            continue
        assert candles is not None
        for position, candle in enumerate(candles):
            if not isinstance(candle, Mapping):
                rejected_count += 1
                errors.append(
                    f"kalshi candle {position} is not a JSON object"
                )
                continue
            found_start, start_value = _first_present(candle, _START_KEYS)
            found_end, end_value = _first_present(candle, _END_KEYS)
            # The real Kalshi API returns only ``end_period_ts`` (bucket
            # close) with no ``start_period_ts``; derive the bucket start.
            # When a start IS present, ``end_period_ts`` is an explicit
            # close used only to clamp ``available_at`` upward.
            explicit_close: datetime | None = None
            if found_start:
                try:
                    event_time = _parse_timestamp_value(start_value)
                except (ValueError, OverflowError, OSError) as exc:
                    rejected_count += 1
                    errors.append(
                        f"kalshi candle {position} bad start timestamp: {exc}"
                    )
                    continue
                if found_end:
                    try:
                        explicit_close = _parse_timestamp_value(end_value)
                    except (ValueError, OverflowError, OSError) as exc:
                        errors.append(
                            f"kalshi candle {position} bad end timestamp "
                            f"ignored: {exc}"
                        )
                        explicit_close = None
            elif found_end:
                try:
                    end_parsed = _parse_timestamp_value(end_value)
                except (ValueError, OverflowError, OSError) as exc:
                    rejected_count += 1
                    errors.append(
                        f"kalshi candle {position} bad end timestamp: {exc}"
                    )
                    continue
                try:
                    event_time = end_parsed - bucket
                except OverflowError as exc:
                    rejected_count += 1
                    errors.append(
                        f"kalshi candle {position} bucket start overflows: "
                        f"{exc}"
                    )
                    continue
                explicit_close = end_parsed
            else:
                rejected_count += 1
                errors.append(
                    f"kalshi candle {position} is missing a start timestamp"
                )
                continue
            if not (start_utc <= event_time < end_utc):
                continue

            found_bid, bid_value = _first_present(candle, _BID_KEYS)
            found_ask, ask_value = _first_present(candle, _ASK_KEYS)
            found_price, price_value = _first_present(candle, _PRICE_KEYS)

            probability: float | None = None
            bid_val: float | None = None
            ask_val: float | None = None
            price_basis = "last"

            if found_bid and found_ask:
                bid_raw = _extract_close(bid_value)
                ask_raw = _extract_close(ask_value)
                try:
                    bid_val = _validate_probability(bid_raw, "yes_bid")
                except IntelValidationError as exc:
                    rejected_count += 1
                    errors.append(
                        f"kalshi candle {position} invalid yes_bid: {exc}"
                    )
                    continue
                try:
                    ask_val = _validate_probability(ask_raw, "yes_ask")
                except IntelValidationError as exc:
                    rejected_count += 1
                    errors.append(
                        f"kalshi candle {position} invalid yes_ask: {exc}"
                    )
                    continue
                if bid_val > ask_val:
                    rejected_count += 1
                    errors.append(
                        f"kalshi candle {position} crossed book "
                        f"bid {bid_val} > ask {ask_val}"
                    )
                    continue
                probability = (bid_val + ask_val) / 2.0
                price_basis = "mid"
            elif found_bid or found_ask:
                # A single-sided book without a price is not a probability.
                rejected_count += 1
                errors.append(
                    f"kalshi candle {position} has only one of yes_bid/"
                    f"yes_ask and no price"
                )
                continue
            elif found_price:
                price_raw = _extract_close(price_value)
                try:
                    probability = _validate_probability(price_raw, "price")
                except IntelValidationError as exc:
                    rejected_count += 1
                    errors.append(
                        f"kalshi candle {position} invalid price: {exc}"
                    )
                    continue
                price_basis = "last"
            else:
                rejected_count += 1
                errors.append(
                    f"kalshi candle {position} has no yes_bid/yes_ask or price"
                )
                continue

            # probability is non-None here (all paths continue or set it).
            assert probability is not None

            found_volume, volume_value = _first_present(candle, _VOLUME_KEYS)
            volume_val = (
                _parse_volume(_extract_close(volume_value))
                if found_volume
                else None
            )

            # ``explicit_close`` was resolved above: for end-only candles
            # it is the derived bucket close itself; for start candles it
            # is an optional explicit close that can only push
            # ``available_at`` later, never before the bucket close.
            try:
                bucket_close = event_time + bucket
            except OverflowError as exc:
                rejected_count += 1
                errors.append(
                    f"kalshi candle {position} bucket close overflows: {exc}"
                )
                continue
            available_at = (
                bucket_close
                if explicit_close is None
                else max(bucket_close, explicit_close)
            )
            revision = _revision_id("kalshi", market, event_time, period)
            parsed.append(
                (
                    event_time,
                    probability,
                    bid_val,
                    ask_val,
                    volume_val,
                    price_basis,
                    available_at,
                    revision,
                )
            )

    effective_metadata = (
        caller_metadata if caller_metadata is not None else payload_metadata
    )
    extra_raw: dict[str, Any] = {
        "series_ticker": series,
        "market_ticker": market,
    }

    parsed.sort(key=lambda row: (row[0], row[7]))
    points: list[MarketPricePoint] = []
    events: list[IntelEvent] = []
    seen: set[str] = set()
    fetched_ids: list[str] = []
    for (
        event_time,
        probability,
        bid_val,
        ask_val,
        volume_val,
        price_basis,
        available_at,
        revision,
    ) in parsed:
        if revision in seen:
            continue
        seen.add(revision)
        fetched_ids.append(revision)
        if revision in existing_ids:
            continue
        point = MarketPricePoint(
            market_id=market,
            event_time=event_time,
            probability=probability,
            bid=bid_val,
            ask=ask_val,
            volume=volume_val,
            available_at=available_at,
            revision_id=revision,
        )
        try:
            event = _build_event(
                source="kalshi",
                source_version=KALSHI_CONNECTOR_VERSION,
                market_id=market,
                point=point,
                bucket_minutes=period,
                price_basis=price_basis,
                retrieved_at=retrieved_utc,
                market_metadata=effective_metadata,
                extra_raw=extra_raw,
            )
        except (TypeError, ValueError, OverflowError) as exc:
            rejected_count += 1
            errors.append(
                f"kalshi event build failed at "
                f"{event_time.isoformat()}: {exc}"
            )
            continue
        points.append(point)
        events.append(event)

    coverage = _compute_coverage(
        source="kalshi",
        market_id=market,
        grid=grid,
        fetched_ids=fetched_ids,
        existing_ids=frozenset(existing_ids),
        bucket_minutes=period,
    )
    return BackfillResult(
        points=tuple(points),
        events=tuple(events),
        rejected_count=rejected_count,
        coverage=coverage,
        errors=tuple(errors),
    )
