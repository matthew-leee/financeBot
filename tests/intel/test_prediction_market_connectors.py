"""SPEC-W3-07: offline tests for Polymarket + Kalshi backfill connectors.

Every test injects ``http_get``/``sleeper`` so the suite makes zero network
calls.  Coverage tracks the spec invariants: probability validation (I2),
bucket-close availability (I1), idempotent/resumable/rate-limited backfill
(I3), coverage/gap reports (I4) and the read-only URL allow-list (I5).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import config
from src.intel import IntelStore
from src.intel.connectors import kalshi as kalshi_module
from src.intel.connectors import polymarket as polymarket_module
from src.intel.connectors.kalshi import (
    KALSHI_CONNECTOR_VERSION,
    PENDING_FILTER_VERSION as KALSHI_PENDING,
    BackfillResult as KalshiBackfillResult,
    MarketPricePoint as KalshiPoint,
    fetch_candlesticks,
)
from src.intel.connectors.polymarket import (
    PENDING_FILTER_VERSION as POLY_PENDING,
    POLYMARKET_CONNECTOR_VERSION,
    BackfillCoverage,
    BackfillResult,
    MarketPricePoint,
    build_market_metadata_url as poly_metadata_url,
    fetch_prices_history,
    validate_outbound_url as validate_poly_url,
)
from src.intel.connectors.kalshi import (
    build_market_metadata_url as kalshi_metadata_url,
    validate_outbound_url as validate_kalshi_url,
)
from src.intel.models import IntelValidationError

UTC = timezone.utc
START = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
END = datetime(2026, 1, 1, 3, 0, tzinfo=UTC)  # 3 buckets at 60m
T0 = START
T1 = datetime(2026, 1, 1, 1, 0, tzinfo=UTC)
T2 = datetime(2026, 1, 1, 2, 0, tzinfo=UTC)
TOKEN = "12345"
SERIES = "KXTEST"
MARKET = "KXTEST-260101T00"


def _epoch(ts: datetime) -> int:
    return int(ts.timestamp())


def _poly_payload(points: list[tuple[datetime, object]]) -> dict:
    return {"history": [{"t": _epoch(ts), "p": p} for ts, p in points]}


class _Capture:
    """Recording http_get double; optionally filters points per chunk URL."""

    def __init__(self, payload, *, filter_poly_points=None, filter_candles=None):
        self.payload = payload
        self.urls: list[str] = []
        self.filter_poly_points = filter_poly_points
        self.filter_candles = filter_candles

    def __call__(self, url: str):
        self.urls.append(url)
        from urllib.parse import parse_qs, urlsplit

        query = parse_qs(urlsplit(url).query)
        start_s = query.get("startTs", query.get("start_ts", [None]))[0]
        end_s = query.get("endTs", query.get("end_ts", [None]))[0]
        if self.filter_poly_points is not None and start_s is not None:
            lo, hi = int(start_s), int(end_s)
            pts = [
                p
                for p in self.payload["history"]
                if lo <= p["t"] < hi
            ]
            return {"history": pts}
        if self.filter_candles is not None and start_s is not None:
            lo, hi = int(start_s), int(end_s)
            candles = [
                c
                for c in self.payload["candlesticks"]
                if lo <= c["start_period_ts"] < hi
            ]
            return {"candlesticks": candles}
        return self.payload


def _poly_fetch(payload, **overrides) -> BackfillResult:
    hook = payload if callable(payload) else (lambda _url: payload)
    kwargs = {
        "token_id": TOKEN,
        "start": START,
        "end": END,
        "http_get": hook,
        "sleeper": lambda _s: None,
        "retrieved_at": None,
    }
    kwargs.update(overrides)
    return fetch_prices_history(**kwargs)


def _kalshi_fetch(payload, **overrides) -> KalshiBackfillResult:
    hook = payload if callable(payload) else (lambda _url: payload)
    kwargs = {
        "series_ticker": SERIES,
        "market_ticker": MARKET,
        "start": START,
        "end": END,
        "http_get": hook,
        "sleeper": lambda _s: None,
        "retrieved_at": None,
    }
    kwargs.update(overrides)
    return fetch_candlesticks(**kwargs)


def _candle(ts: datetime, **extra) -> dict:
    candle = {"start_period_ts": _epoch(ts)}
    candle.update(extra)
    return candle


def _end_candle(end_ts: datetime, **extra) -> dict:
    """Real Kalshi shape: bucket close only, no ``start_period_ts``."""
    candle = {"end_period_ts": _epoch(end_ts)}
    candle.update(extra)
    return candle


# ---------------------------------------------------------------------------
# Constants and shared types
# ---------------------------------------------------------------------------


def test_constants_and_shared_types() -> None:
    assert POLYMARKET_CONNECTOR_VERSION == "1.0.0"
    assert KALSHI_CONNECTOR_VERSION == "1.0.0"
    assert POLY_PENDING == "4g-pending"
    assert KALSHI_PENDING == "4g-pending"
    assert polymarket_module.PENDING_FILTER_VERSION == "4g-pending"
    assert kalshi_module.PENDING_FILTER_VERSION == "4g-pending"
    # Kalshi re-exports identical types (no duplicate definitions).
    assert kalshi_module.MarketPricePoint is MarketPricePoint
    assert kalshi_module.BackfillCoverage is BackfillCoverage
    assert kalshi_module.BackfillResult is BackfillResult
    assert KalshiPoint is MarketPricePoint
    assert KalshiBackfillResult is BackfillResult


def test_metadata_urls_are_allowlisted() -> None:
    poly_url = poly_metadata_url(TOKEN)
    validate_poly_url(poly_url)
    assert poly_url == f"https://clob.polymarket.com/markets/{TOKEN}"

    kalshi_url = kalshi_metadata_url(MARKET)
    validate_kalshi_url(kalshi_url)
    assert (
        kalshi_url
        == f"https://api.elections.kalshi.com/trade-api/v2/markets/{MARKET}"
    )


# ---------------------------------------------------------------------------
# URL allow-list (I5)
# ---------------------------------------------------------------------------


def test_poly_validator_rejects_order_endpoints_and_bad_hosts() -> None:
    validate_poly_url("https://clob.polymarket.com/prices-history?market=1")
    validate_poly_url("https://clob.polymarket.com/markets/12345")
    validate_poly_url("https://clob.polymarket.com/markets")
    forbidden = [
        "https://clob.polymarket.com/order",
        "https://clob.polymarket.com/orders",
        "https://clob.polymarket.com/portfolio/orders",
        "https://clob.polymarket.com/cancel",
        "https://clob.polymarket.com/trade",
        "https://clob.polymarket.com/anything",
        "http://clob.polymarket.com/prices-history",
        "https://evil.com/prices-history",
        "https://clob.polymarket.com:443/prices-history",
        "https://user@clob.polymarket.com/prices-history",
        "https://clob.polymarket.com/prices-history#frag",
        "https://clob.polymarket.com/../prices-history",
        "https://clob.polymarket.com//prices-history",
    ]
    for url in forbidden:
        with pytest.raises((IntelValidationError, ValueError)):
            validate_poly_url(url)


def test_kalshi_validator_allows_trade_api_but_rejects_orders() -> None:
    base = "https://api.elections.kalshi.com"
    validate_kalshi_url(
        f"{base}/trade-api/v2/series/{SERIES}/markets/{MARKET}/candlesticks"
    )
    validate_kalshi_url(f"{base}/trade-api/v2/markets/{MARKET}")
    forbidden = [
        f"{base}/trade-api/v2/orders",
        f"{base}/trade-api/v2/portfolio/orders",
        f"{base}/trade-api/v2/markets/{MARKET}/cancel",
        f"{base}/trade",
        f"{base}/order",
        f"{base}/trade-api/v2/markets",
        f"{base}/trade-api/v2/series/a/markets/b/extra",
        "http://api.elections.kalshi.com/trade-api/v2/markets/X",
        "https://evil.com/trade-api/v2/markets/X",
    ]
    for url in forbidden:
        with pytest.raises((IntelValidationError, ValueError)):
            validate_kalshi_url(url)


@pytest.mark.parametrize(
    "bad",
    ["../order", "a/b", "a?b", "a#b", "a b", "", "  ", "a\\b", "a%2Fb"],
)
def test_poly_identifier_traversal_rejected(bad: str) -> None:
    with pytest.raises((IntelValidationError, ValueError)):
        _poly_fetch(_poly_payload([(T0, 0.5)]), token_id=bad)


@pytest.mark.parametrize(
    "bad",
    ["../x", "a/b", "a?x", "a#x", "a b", "", "x y"],
)
def test_kalshi_identifier_traversal_rejected(bad: str) -> None:
    with pytest.raises((IntelValidationError, ValueError)):
        _kalshi_fetch(
            {"candlesticks": []}, series_ticker=bad
        )
    with pytest.raises((IntelValidationError, ValueError)):
        _kalshi_fetch(
            {"candlesticks": []}, market_ticker=bad
        )


def test_polymarket_fetch_urls_are_allowlisted() -> None:
    payload = _poly_payload([(T0, 0.5), (T1, 0.4), (T2, 0.6)])
    capture = _Capture(payload, filter_poly_points=True)
    result = _poly_fetch(capture, max_buckets_per_request=1)
    assert result.errors == ()
    assert len(capture.urls) == 3
    from urllib.parse import parse_qs, urlsplit

    for url in capture.urls:
        validate_poly_url(url)
        assert "/order" not in url and "/cancel" not in url
        query = parse_qs(urlsplit(url).query)
        # Real CLOB contract: ``fidelity=<minutes>`` with explicit window;
        # ``interval`` must never be combined with ``startTs``/``endTs``.
        assert query.get("fidelity") == ["60"]
        assert "interval" not in query
        assert "startTs" in query and "endTs" in query
        assert "market" in query


def test_polymarket_prices_history_uses_fidelity_not_interval() -> None:
    payload = _poly_payload([(T0, 0.5)])
    capture = _Capture(payload)
    result = _poly_fetch(capture, fidelity_minutes=30)
    assert result.errors == ()
    assert len(capture.urls) == 1
    from urllib.parse import parse_qs, urlsplit

    query = parse_qs(urlsplit(capture.urls[0]).query)
    assert query.get("fidelity") == ["30"]
    assert "interval" not in query
    assert query.get("startTs") == [str(_epoch(START))]
    assert query.get("endTs") == [str(_epoch(END))]
    validate_poly_url(capture.urls[0])


def test_kalshi_fetch_urls_are_allowlisted() -> None:
    payload = {
        "candlesticks": [
            _candle(T0, yes_bid=0.4, yes_ask=0.6),
            _candle(T1, yes_bid=0.3, yes_ask=0.5),
            _candle(T2, price=0.7),
        ]
    }
    capture = _Capture(payload, filter_candles=True)
    result = _kalshi_fetch(capture, max_buckets_per_request=1)
    assert result.errors == ()
    assert len(capture.urls) == 3
    for url in capture.urls:
        validate_kalshi_url(url)
        assert "/orders" not in url and "/cancel" not in url


# ---------------------------------------------------------------------------
# Polymarket: shape, probability validation (I2), bucket close (I1)
# ---------------------------------------------------------------------------


def test_polymarket_valid_backfill_shape() -> None:
    payload = _poly_payload([(T0, 0.5), (T1, 0.4), (T2, 0.6)])
    result = _poly_fetch(payload)
    assert result.errors == ()
    assert result.rejected_count == 0
    assert len(result.points) == 3
    assert len(result.events) == 3
    assert result.coverage is not None
    assert result.coverage.market_id == TOKEN
    assert result.coverage.expected_buckets == 3
    assert result.coverage.stored_buckets == 3
    assert result.coverage.missing_timestamps == ()
    first = result.points[0]
    assert first.market_id == TOKEN
    assert first.event_time == T0
    assert first.probability == pytest.approx(0.5)
    assert first.bid is None and first.ask is None and first.volume is None
    # I1: available at bucket close.
    assert first.available_at == T0 + timedelta(minutes=60)
    assert first.revision_id
    event = result.events[0]
    assert event.source == "polymarket"
    assert event.source_version == POLYMARKET_CONNECTOR_VERSION
    assert event.event_time == T0
    assert event.available_at == T0 + timedelta(minutes=60)
    assert event.retrieved_at == event.available_at
    assert event.entity_ids == ()
    assert event.filter_version == POLY_PENDING
    assert event.raw["price_basis"] == "last"
    assert float(event.raw["probability"]) == pytest.approx(0.5)
    assert event.raw["market_id"] == TOKEN
    assert event.raw["token_id"] == TOKEN
    assert event.raw["bucket_minutes"] == 60
    assert "natural_key" in event.raw


def test_polymarket_boundary_probabilities_are_valid() -> None:
    result = _poly_fetch(_poly_payload([(T0, 0.0), (T1, 1.0)]))
    assert result.errors == ()
    assert result.rejected_count == 0
    assert [p.probability for p in result.points] == [0.0, 1.0]


@pytest.mark.parametrize(
    "bad_p",
    [-0.1, 1.1, 2, float("nan"), float("inf"), float("-inf"), True, False, "0.5", None],
)
def test_polymarket_invalid_probabilities_rejected(bad_p: object) -> None:
    result = _poly_fetch(_poly_payload([(T0, 0.5), (T1, bad_p)]))
    assert result.rejected_count == 1
    assert len(result.points) == 1
    assert result.points[0].event_time == T0
    assert any("invalid p" in e for e in result.errors)
    # The rejected bucket shows as missing.
    assert result.coverage is not None
    assert result.coverage.stored_buckets == 1
    assert list(result.coverage.missing_timestamps) == sorted(
        result.coverage.missing_timestamps
    )


def test_polymarket_bucket_close_and_explicit_close_clamped() -> None:
    payload = {
        "history": [
            {"t": _epoch(T0), "p": 0.5},
            # Explicit close after bucket close is honored.
            {"t": _epoch(T1), "p": 0.5, "close_ts": _epoch(T1) + 7200},
            # Explicit close before bucket close is clamped up.
            {"t": _epoch(T2), "p": 0.5, "close_ts": _epoch(T2) + 60},
        ]
    }
    result = _poly_fetch(payload)
    assert result.errors == ()
    assert result.points[0].available_at == T0 + timedelta(minutes=60)
    assert result.points[1].available_at == T1 + timedelta(minutes=120)
    assert result.points[2].available_at == T2 + timedelta(minutes=60)


def test_polymarket_iso_timestamp_and_json_string_payload() -> None:
    payload = {
        "history": [
            {"t": "2026-01-01T00:00:00Z", "p": 0.5},
            {"t": "2026-01-01T01:00:00+00:00", "p": 0.4},
        ]
    }
    result = _poly_fetch(lambda _url: json.dumps(payload))
    assert result.errors == ()
    assert [p.event_time for p in result.points] == [T0, T1]


# ---------------------------------------------------------------------------
# Polymarket: idempotency, determinism, resume (I3), store compatibility
# ---------------------------------------------------------------------------


def test_polymarket_retrieved_defaults_to_available_and_store_idempotent(
    tmp_path,
) -> None:
    payload = _poly_payload([(T0, 0.5), (T1, 0.4), (T2, 0.6)])
    first = _poly_fetch(payload)
    second = _poly_fetch(payload)
    assert [e.event_id for e in first.events] == [
        e.event_id for e in second.events
    ]
    assert first.events == second.events  # identical incl. retrieved_at
    for event in first.events:
        assert event.retrieved_at == event.available_at
    store = IntelStore(tmp_path / "intel.sqlite")
    assert store.append(first.events) == 3
    assert store.append(second.events) == 0  # no conflict, zero new rows
    assert store.append(first.events) == 0
    before = store.events_as_of(T0 + timedelta(minutes=59, seconds=59))
    assert before == ()
    at_close = store.events_as_of(T0 + timedelta(minutes=60))
    assert len(at_close) == 1


def test_polymarket_explicit_retrieved_at_is_used() -> None:
    fetched_at = datetime(2026, 2, 1, tzinfo=UTC)
    result = _poly_fetch(
        _poly_payload([(T0, 0.5)]), retrieved_at=fetched_at
    )
    assert result.events[0].retrieved_at == fetched_at


def test_polymarket_deterministic_revision_and_event_ids() -> None:
    payload = _poly_payload([(T0, 0.5)])
    a = _poly_fetch(payload)
    b = _poly_fetch(payload)
    assert a.points[0].revision_id == b.points[0].revision_id
    assert a.events[0].event_id == b.events[0].event_id
    other_bucket = _poly_fetch(payload, fidelity_minutes=30)
    assert other_bucket.points[0].revision_id != a.points[0].revision_id
    other_market = _poly_fetch(payload, token_id="99999")
    assert other_market.points[0].revision_id != a.points[0].revision_id


def test_polymarket_dedupes_within_fetch() -> None:
    result = _poly_fetch(_poly_payload([(T0, 0.5), (T0, 0.5), (T1, 0.4)]))
    assert result.errors == ()
    assert len(result.points) == 2
    assert len(result.events) == 2
    assert len({e.revision_id for e in result.events}) == 2


def test_polymarket_coverage_gaps_listed_sorted() -> None:
    result = _poly_fetch(_poly_payload([(T0, 0.5), (T2, 0.5)]))
    assert result.coverage is not None
    assert result.coverage.expected_buckets == 3
    assert result.coverage.stored_buckets == 2
    assert result.coverage.missing_timestamps == (T1,)


def test_polymarket_existing_revision_ids_resume() -> None:
    payload = _poly_payload([(T0, 0.5), (T1, 0.4), (T2, 0.6)])
    first = _poly_fetch(payload)
    existing = {p.revision_id for p in first.points}
    resumed = _poly_fetch(payload, existing_revision_ids=existing)
    assert resumed.points == ()
    assert resumed.events == ()
    assert resumed.coverage is not None
    assert resumed.coverage.stored_buckets == 3
    assert resumed.coverage.missing_timestamps == ()


def test_polymarket_chunking_same_events_and_rate_limit() -> None:
    payload = _poly_payload([(T0, 0.5), (T1, 0.4), (T2, 0.6)])
    single = _poly_fetch(payload)
    sleep_calls: list[float] = []
    capture = _Capture(payload, filter_poly_points=True)
    chunked = _poly_fetch(
        capture,
        max_buckets_per_request=1,
        sleeper=sleep_calls.append,
        delay=2.5,
    )
    assert len(capture.urls) == 3
    assert sleep_calls == [2.5, 2.5]  # between requests only
    assert [e.event_id for e in chunked.events] == [
        e.event_id for e in single.events
    ]
    assert chunked.coverage == single.coverage


def test_polymarket_chunk_hours_smoke() -> None:
    payload = _poly_payload([(T0, 0.5), (T1, 0.4), (T2, 0.6)])
    sleep_calls: list[float] = []
    capture = _Capture(payload, filter_poly_points=True)
    result = _poly_fetch(capture, chunk_hours=1, sleeper=sleep_calls.append)
    assert result.errors == ()
    assert len(result.events) == 3
    assert len(capture.urls) == 3
    assert len(sleep_calls) == 2


def test_polymarket_single_request_makes_no_sleeper_call() -> None:
    sleep_calls: list[float] = []
    _poly_fetch(
        _poly_payload([(T0, 0.5)]), sleeper=sleep_calls.append
    )
    assert sleep_calls == []


def test_polymarket_default_delay_is_config_value() -> None:
    payload = _poly_payload([(T0, 0.5), (T1, 0.4), (T2, 0.6)])
    sleep_calls: list[float] = []
    capture = _Capture(payload, filter_poly_points=True)
    _poly_fetch(capture, max_buckets_per_request=1, sleeper=sleep_calls.append)
    assert sleep_calls == [
        float(config.API_CALL_DELAY_SECONDS),
        float(config.API_CALL_DELAY_SECONDS),
    ]


def test_polymarket_empty_window_makes_no_requests() -> None:
    capture = _Capture(_poly_payload([]))
    result = _poly_fetch(capture, start=START, end=START)
    assert capture.urls == []
    assert result.points == () and result.events == ()
    assert result.coverage is not None
    assert result.coverage.expected_buckets == 0
    assert result.coverage.stored_buckets == 0
    assert result.coverage.missing_timestamps == ()


# ---------------------------------------------------------------------------
# Polymarket: errors and fail-closed arguments
# ---------------------------------------------------------------------------


def test_polymarket_nonfatal_errors_degrade() -> None:
    def boom(_url: str):
        raise RuntimeError("connection reset")

    result = _poly_fetch(boom)
    assert result.points == () and result.events == ()
    assert len(result.errors) == 1
    assert "polymarket fetch failed" in result.errors[0]

    bad_json = _poly_fetch(lambda _url: b"{not-json")
    assert bad_json.points == ()
    assert len(bad_json.errors) == 1

    missing = _poly_fetch({"status": "ok"})
    assert missing.points == ()
    assert len(missing.errors) == 1

    mixed = _poly_fetch(
        {
            "history": [
                "not-an-object",
                {"p": 0.5},
                {"t": "yesterday", "p": 0.5},
                {"t": _epoch(T0), "p": 0.5},
            ]
        }
    )
    assert len(mixed.points) == 1
    assert mixed.rejected_count == 3
    assert len(mixed.errors) == 3


def test_polymarket_invalid_args_fail_closed() -> None:
    naive = datetime(2026, 1, 1, 0, 0)
    payload = _poly_payload([(T0, 0.5)])
    with pytest.raises((IntelValidationError, ValueError)):
        _poly_fetch(payload, start=naive)
    with pytest.raises((IntelValidationError, ValueError)):
        _poly_fetch(payload, end=naive)
    with pytest.raises((IntelValidationError, ValueError)):
        _poly_fetch(payload, retrieved_at=naive)
    with pytest.raises((IntelValidationError, ValueError)):
        _poly_fetch(payload, start=END, end=START)
    for bad_fidelity in (0, -60, True, "60"):
        with pytest.raises((IntelValidationError, ValueError)):
            _poly_fetch(payload, fidelity_minutes=bad_fidelity)
    for bad_chunk in (0, -1):
        with pytest.raises((IntelValidationError, ValueError)):
            _poly_fetch(payload, max_buckets_per_request=bad_chunk)
    with pytest.raises((IntelValidationError, ValueError)):
        _poly_fetch(payload, existing_revision_ids="not-iterable-str")
    with pytest.raises((IntelValidationError, ValueError)):
        _poly_fetch(payload, market_metadata=["not", "mapping"])


def test_polymarket_market_metadata_persisted() -> None:
    metadata = {
        "question": "Will X happen?",
        "resolution_rules": "Resolves Yes if ...",
        "close_time": "2026-06-01T00:00:00+00:00",
    }
    result = _poly_fetch(
        _poly_payload([(T0, 0.5)]), market_metadata=metadata
    )
    assert dict(result.events[0].raw["market_metadata"]) == metadata

    # Payload-embedded market metadata is used when the caller omits it.
    payload = {
        "history": [{"t": _epoch(T0), "p": 0.5}],
        "market": metadata,
    }
    from_payload = _poly_fetch(payload)
    assert dict(from_payload.events[0].raw["market_metadata"]) == metadata


# ---------------------------------------------------------------------------
# Kalshi: mid/last basis, crossed, probability validation
# ---------------------------------------------------------------------------


def test_kalshi_mid_from_flat_bid_ask() -> None:
    payload = {"candlesticks": [_candle(T0, yes_bid=0.4, yes_ask=0.6)]}
    result = _kalshi_fetch(payload)
    assert result.errors == ()
    (point,) = result.points
    assert point.probability == pytest.approx(0.5)
    assert point.bid == pytest.approx(0.4)
    assert point.ask == pytest.approx(0.6)
    event = result.events[0]
    assert event.raw["price_basis"] == "mid"
    assert event.source == "kalshi"
    assert event.raw["market_id"] == MARKET
    assert event.raw["series_ticker"] == SERIES
    assert event.raw["market_ticker"] == MARKET


def test_kalshi_mid_from_nested_close() -> None:
    payload = {
        "candlesticks": [
            _candle(
                T0,
                yes_bid={"close": 0.2},
                yes_ask={"close": 0.8},
                volume=42,
            )
        ]
    }
    result = _kalshi_fetch(payload)
    (point,) = result.points
    assert point.probability == pytest.approx(0.5)
    assert point.volume == pytest.approx(42.0)
    assert result.events[0].raw["price_basis"] == "mid"


def test_kalshi_price_only_basis_is_last_never_mid() -> None:
    payload = {"candlesticks": [_candle(T0, price=0.7)]}
    result = _kalshi_fetch(payload)
    (point,) = result.points
    assert point.probability == pytest.approx(0.7)
    assert point.bid is None and point.ask is None
    assert result.events[0].raw["price_basis"] == "last"


def test_kalshi_crossed_book_rejected() -> None:
    payload = {"candlesticks": [_candle(T0, yes_bid=0.6, yes_ask=0.4)]}
    result = _kalshi_fetch(payload)
    assert result.points == ()
    assert result.rejected_count == 1
    assert any("crossed" in e.lower() for e in result.errors)


def test_kalshi_equal_bid_ask_is_valid() -> None:
    payload = {"candlesticks": [_candle(T0, yes_bid=0.5, yes_ask=0.5)]}
    result = _kalshi_fetch(payload)
    assert result.rejected_count == 0
    assert result.points[0].probability == pytest.approx(0.5)


@pytest.mark.parametrize(
    "candle",
    [
        {"yes_bid": 1.5, "yes_ask": 0.5},
        {"yes_bid": 0.4, "yes_ask": float("nan")},
        {"yes_bid": float("inf"), "yes_ask": 0.5},
        {"yes_bid": True, "yes_ask": 0.5},
        {"yes_bid": "0.4", "yes_ask": 0.6},
        {"price": 50},  # never silently divided by 100
        {"price": -0.1},
        {"price": float("nan")},
        {"price": False},
    ],
)
def test_kalshi_out_of_range_probabilities_rejected(candle: dict) -> None:
    result = _kalshi_fetch({"candlesticks": [_candle(T0, **candle)]})
    assert result.points == ()
    assert result.rejected_count == 1
    assert result.errors != ()


def test_kalshi_single_sided_and_missing_price_rejected() -> None:
    only_bid = _kalshi_fetch({"candlesticks": [_candle(T0, yes_bid=0.4)]})
    assert only_bid.points == () and only_bid.rejected_count == 1
    missing = _kalshi_fetch({"candlesticks": [_candle(T0)]})
    assert missing.points == () and missing.rejected_count == 1


def test_kalshi_bucket_close_and_explicit_end_clamped() -> None:
    payload = {
        "candlesticks": [
            _candle(T0, price=0.5),
            _candle(T1, price=0.5, end_period_ts=_epoch(T1) + 7200),
            _candle(T2, price=0.5, end_period_ts=_epoch(T2) + 60),
        ]
    }
    result = _kalshi_fetch(payload)
    assert result.errors == ()
    assert result.points[0].available_at == T0 + timedelta(minutes=60)
    assert result.points[1].available_at == T1 + timedelta(minutes=120)
    assert result.points[2].available_at == T2 + timedelta(minutes=60)


def test_kalshi_iso_start_timestamp() -> None:
    payload = {
        "candlesticks": [
            {"start_period_ts": "2026-01-01T00:00:00Z", "price": 0.5}
        ]
    }
    result = _kalshi_fetch(payload)
    assert result.points[0].event_time == T0


def test_kalshi_realistic_end_only_mid_from_close_dollars() -> None:
    # Real Kalshi shape: ``end_period_ts`` only (no ``start_period_ts``),
    # legs as ``{"close_dollars": "0.52"}`` decimal strings.
    payload = {
        "candlesticks": [
            _end_candle(
                T1,
                yes_bid={"close_dollars": "0.5200"},
                yes_ask={"close_dollars": "0.5600"},
            ),
            _end_candle(
                T2,
                yes_bid={"close_dollars": 0.30},
                yes_ask={"close_dollars": 0.50},
            ),
        ]
    }
    result = _kalshi_fetch(payload)
    assert result.errors == ()
    assert result.rejected_count == 0
    assert len(result.points) == 2
    first, second = result.points
    # Derived: event_time = end - period, available_at = end.
    assert first.event_time == T0
    assert first.available_at == T1
    assert first.probability == pytest.approx(0.54)
    assert first.bid == pytest.approx(0.52)
    assert first.ask == pytest.approx(0.56)
    assert second.event_time == T1
    assert second.available_at == T2
    assert second.probability == pytest.approx(0.40)
    assert result.events[0].raw["price_basis"] == "mid"
    assert result.events[0].retrieved_at == result.events[0].available_at


def test_kalshi_realistic_end_only_price_close_dollars_is_last() -> None:
    payload = {
        "candlesticks": [
            _end_candle(
                T1, price={"close_dollars": "0.5400"}
            ),
            _end_candle(T2, price={"close_dollars": 0.70}),
            _end_candle(
                T0 + timedelta(hours=3),
                price={"close": 0.65},
            ),
        ]
    }
    result = _kalshi_fetch(payload)
    assert result.errors == ()
    assert result.rejected_count == 0
    assert len(result.points) == 3
    assert result.points[0].probability == pytest.approx(0.54)
    assert result.points[0].event_time == T0
    assert result.points[0].available_at == T1
    assert result.points[0].bid is None and result.points[0].ask is None
    assert result.points[1].probability == pytest.approx(0.70)
    assert result.points[2].probability == pytest.approx(0.65)
    assert result.points[2].event_time == T2
    assert result.points[2].available_at == T0 + timedelta(hours=3)
    assert all(e.raw["price_basis"] == "last" for e in result.events)


@pytest.mark.parametrize(
    "leg",
    [
        {"close_dollars": "1.25"},
        {"close_dollars": "-0.01"},
        {"close_dollars": "NaN"},
        {"close_dollars": "Infinity"},
        {"close_dollars": "abc"},
        {"close_dollars": True},
        {"close_dollars": 55},
        {"close": 55},  # cents never divided by 100
        {"close": "0.55"},  # bare string on ``close`` rejected
        {"close": float("nan")},
    ],
)
def test_kalshi_realistic_out_of_range_close_rejected(leg: dict) -> None:
    # Invalid ``price`` leg -> rejected and counted, never a fallback.
    result = _kalshi_fetch(
        {"candlesticks": [_end_candle(T1, price=leg)]}
    )
    assert result.points == ()
    assert result.rejected_count == 1
    assert result.errors != ()
    # Invalid bid leg in a mid pair -> rejected and counted.
    mid_result = _kalshi_fetch(
        {
            "candlesticks": [
                _end_candle(
                    T1,
                    yes_bid=leg,
                    yes_ask={"close_dollars": "0.6000"},
                )
            ]
        }
    )
    assert mid_result.points == ()
    assert mid_result.rejected_count == 1
    assert mid_result.errors != ()


def test_kalshi_end_only_bad_end_rejected_and_mixed() -> None:
    payload = {
        "candlesticks": [
            {"end_period_ts": "not-a-timestamp", "price": 0.5},
            _end_candle(T1, yes_bid={"close_dollars": "0.5200"},
                        yes_ask={"close_dollars": "0.5600"}),
            # Missing both start and end -> rejected (pre-existing rule).
            {"price": 0.5},
        ]
    }
    result = _kalshi_fetch(payload)
    assert len(result.points) == 1
    assert result.rejected_count == 2
    assert result.points[0].event_time == T0
    assert result.points[0].available_at == T1


# ---------------------------------------------------------------------------
# Kalshi: idempotency, coverage, chunking, errors, metadata
# ---------------------------------------------------------------------------


def test_kalshi_store_idempotent_and_available_gated(tmp_path) -> None:
    payload = {
        "candlesticks": [
            _candle(T0, yes_bid=0.4, yes_ask=0.6),
            _candle(T1, price=0.7),
        ]
    }
    first = _kalshi_fetch(payload)
    second = _kalshi_fetch(payload)
    assert first.events == second.events
    for event in first.events:
        assert event.retrieved_at == event.available_at
    store = IntelStore(tmp_path / "intel.sqlite")
    assert store.append(first.events) == 2
    assert store.append(second.events) == 0
    assert store.events_as_of(T0 + timedelta(minutes=59)) == ()
    assert len(store.events_as_of(T0 + timedelta(minutes=60))) == 1


def test_kalshi_coverage_gaps() -> None:
    payload = {"candlesticks": [_candle(T0, price=0.5), _candle(T2, price=0.5)]}
    result = _kalshi_fetch(payload)
    assert result.coverage is not None
    assert result.coverage.market_id == MARKET
    assert result.coverage.expected_buckets == 3
    assert result.coverage.stored_buckets == 2
    assert result.coverage.missing_timestamps == (T1,)


def test_kalshi_chunking_rate_limit_and_same_events() -> None:
    payload = {
        "candlesticks": [
            _candle(T0, price=0.5),
            _candle(T1, price=0.4),
            _candle(T2, price=0.6),
        ]
    }
    single = _kalshi_fetch(payload)
    sleep_calls: list[float] = []
    capture = _Capture(payload, filter_candles=True)
    chunked = _kalshi_fetch(
        capture, max_buckets_per_request=1, sleeper=sleep_calls.append
    )
    assert len(capture.urls) == 3
    assert sleep_calls == [
        float(config.API_CALL_DELAY_SECONDS),
        float(config.API_CALL_DELAY_SECONDS),
    ]
    assert [e.event_id for e in chunked.events] == [
        e.event_id for e in single.events
    ]


def test_kalshi_existing_revision_ids_resume() -> None:
    payload = {"candlesticks": [_candle(T0, price=0.5)]}
    first = _kalshi_fetch(payload)
    resumed = _kalshi_fetch(
        payload,
        existing_revision_ids={p.revision_id for p in first.points},
    )
    assert resumed.events == () and resumed.points == ()
    assert resumed.coverage is not None
    assert resumed.coverage.stored_buckets == 1


def test_kalshi_nonfatal_errors_degrade() -> None:
    def boom(_url: str):
        raise RuntimeError("reset")

    result = _kalshi_fetch(boom)
    assert result.points == () and len(result.errors) == 1

    missing = _kalshi_fetch({"status": "ok"})
    assert missing.points == () and len(missing.errors) == 1

    mixed = _kalshi_fetch(
        {
            "candlesticks": [
                "bad",
                _candle(T0, price=0.5),
                {"price": 0.5},
            ]
        }
    )
    assert len(mixed.points) == 1
    assert mixed.rejected_count == 2


def test_kalshi_invalid_args_fail_closed() -> None:
    naive = datetime(2026, 1, 1, 0, 0)
    payload = {"candlesticks": [_candle(T0, price=0.5)]}
    with pytest.raises((IntelValidationError, ValueError)):
        _kalshi_fetch(payload, start=naive)
    with pytest.raises((IntelValidationError, ValueError)):
        _kalshi_fetch(payload, end=naive)
    with pytest.raises((IntelValidationError, ValueError)):
        _kalshi_fetch(payload, retrieved_at=naive)
    with pytest.raises((IntelValidationError, ValueError)):
        _kalshi_fetch(payload, start=END, end=START)
    for bad_period in (0, -60, False, 60.5):
        with pytest.raises((IntelValidationError, ValueError)):
            _kalshi_fetch(payload, period_minutes=bad_period)


def test_kalshi_market_metadata_persisted() -> None:
    metadata = {
        "question": "Will Y happen?",
        "resolution_rules": "Resolves per ...",
        "close_time": "2026-07-01T00:00:00+00:00",
    }
    result = _kalshi_fetch(
        {"candlesticks": [_candle(T0, price=0.5)]},
        market_metadata=metadata,
    )
    assert dict(result.events[0].raw["market_metadata"]) == metadata
