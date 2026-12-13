"""SPEC-W3-08: BookSnapshot, DepthQuote, and walk_book_depth invariants."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest

from src.intel.models import IntelValidationError
from src.intel.recorder import (
    CLOCK_SKEW_THRESHOLD_SECONDS,
    GENESIS_PREV_HASH,
    VALID_VENUES,
    BookSnapshot,
    DepthQuote,
    InsufficientDepth,
    walk_book_depth,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
DEFAULT_BIDS = ((0.45, 100.0), (0.44, 200.0))
DEFAULT_ASKS = ((0.46, 100.0), (0.47, 200.0))


def make_snapshot(
    *,
    venue: str = "polymarket",
    market_id: str = "market-1",
    exchange_ts: datetime | None = T0,
    received_at: datetime = T0 + timedelta(seconds=1),
    bids=DEFAULT_BIDS,
    asks=DEFAULT_ASKS,
    checksum: str = "checksum-1",
    raw_hash: str = "raw-hash-1",
) -> BookSnapshot:
    return BookSnapshot(
        venue=venue,
        market_id=market_id,
        exchange_ts=exchange_ts,
        received_at=received_at,
        bids=bids,
        asks=asks,
        checksum=checksum,
        raw_hash=raw_hash,
    )


def test_constants_match_contract():
    assert VALID_VENUES == frozenset({"polymarket", "kalshi", "hyperliquid"})
    assert CLOCK_SKEW_THRESHOLD_SECONDS == 5.0
    assert GENESIS_PREV_HASH == "0" * 64


def test_book_snapshot_accepts_valid_book_and_freezes_levels():
    snapshot = make_snapshot(bids=[[0.45, 100], [0.44, 200]])
    assert snapshot.bids == ((0.45, 100.0), (0.44, 200.0))
    assert snapshot.asks == DEFAULT_ASKS
    assert snapshot.exchange_ts == T0
    assert snapshot.received_at == T0 + timedelta(seconds=1)
    with pytest.raises(AttributeError):
        snapshot.bids.append((0.40, 1.0))


def test_book_snapshot_allows_missing_exchange_timestamp():
    snapshot = make_snapshot(exchange_ts=None)
    assert snapshot.exchange_ts is None


@pytest.mark.parametrize("field", ["received_at", "exchange_ts"])
def test_book_snapshot_rejects_naive_datetimes(field):
    kwargs = {field: datetime(2026, 1, 1, 12, 0, 0)}
    with pytest.raises(ValueError, match="timezone-aware"):
        make_snapshot(**kwargs)


def test_book_snapshot_normalizes_aware_offsets_preserving_the_instant():
    plus_two = timezone(timedelta(hours=2))
    received = datetime(2026, 1, 1, 14, 0, 0, tzinfo=plus_two)
    exchange = datetime(2026, 1, 1, 13, 59, 0, tzinfo=plus_two)
    snapshot = make_snapshot(received_at=received, exchange_ts=exchange)
    assert snapshot.received_at.utcoffset() == timedelta(0)
    assert snapshot.received_at == received
    assert snapshot.exchange_ts == exchange


@pytest.mark.parametrize(
    "kwargs",
    [
        {"venue": "binance"},
        {"venue": ""},
        {"market_id": ""},
        {"market_id": "   "},
        {"checksum": ""},
        {"raw_hash": "  "},
    ],
)
def test_book_snapshot_rejects_bad_identity_fields(kwargs):
    with pytest.raises(IntelValidationError):
        make_snapshot(**kwargs)


@pytest.mark.parametrize(
    ("bids", "asks"),
    [
        (((0.40, 0.0),), DEFAULT_ASKS),
        (((0.40, -1.0),), DEFAULT_ASKS),
        (((True, 1.0),), DEFAULT_ASKS),
        (((math.nan, 1.0),), DEFAULT_ASKS),
        (((0.40, math.inf),), DEFAULT_ASKS),
        (((0.40, 1.0), (0.45, 1.0)), DEFAULT_ASKS),
        (((0.40, 1.0), (0.40, 1.0)), DEFAULT_ASKS),
        (DEFAULT_BIDS, ((0.47, 1.0), (0.46, 1.0))),
        (((0.46, 1.0),), ((0.46, 1.0),)),
        (((0.47, 1.0),), ((0.46, 1.0),)),
        (((0.40,),), DEFAULT_ASKS),
        (("not-a-pair",), DEFAULT_ASKS),
    ],
)
def test_book_snapshot_rejects_invalid_levels_or_crossed_book(bids, asks):
    with pytest.raises(ValueError):
        make_snapshot(bids=bids, asks=asks)


def test_book_snapshot_rejects_non_iterable_sides():
    with pytest.raises(ValueError):
        make_snapshot(bids="nope")


def test_depth_quote_validates_fields_and_is_frozen():
    quote = DepthQuote(
        vwap=0.5, levels_consumed=2, worst_price=0.6, filled=10.0
    )
    with pytest.raises(AttributeError):
        quote.vwap = 1.0
    with pytest.raises(IntelValidationError):
        DepthQuote(vwap=0.0, levels_consumed=1, worst_price=1.0, filled=1.0)
    with pytest.raises(IntelValidationError):
        DepthQuote(vwap=1.0, levels_consumed=0, worst_price=1.0, filled=1.0)


def test_walk_book_depth_buy_matches_hand_computed_ladder():
    snapshot = make_snapshot(
        bids=((99.0, 1.0),), asks=((100.0, 2.0), (101.0, 3.0))
    )
    quote = walk_book_depth(snapshot, "buy", 250.0)
    expected_vwap = 250.0 / (2.0 + 50.0 / 101.0)
    assert quote.vwap == pytest.approx(expected_vwap, rel=1e-15)
    assert quote.levels_consumed == 2
    assert quote.worst_price == 101.0
    assert quote.filled == 250.0


def test_walk_book_depth_sell_matches_hand_computed_ladder():
    snapshot = make_snapshot(
        bids=((100.0, 2.0), (99.0, 3.0)), asks=((101.0, 1.0),)
    )
    quote = walk_book_depth(snapshot, "sell", 250.0)
    expected_vwap = 250.0 / (2.0 + 50.0 / 99.0)
    assert quote.vwap == pytest.approx(expected_vwap, rel=1e-15)
    assert quote.levels_consumed == 2
    assert quote.worst_price == 99.0
    assert quote.filled == 250.0


def test_walk_book_depth_exact_level_boundaries():
    snapshot = make_snapshot(
        bids=((99.0, 1.0),), asks=((100.0, 2.0), (101.0, 3.0))
    )
    first = walk_book_depth(snapshot, "buy", 200.0)
    assert (first.vwap, first.levels_consumed, first.worst_price) == (
        100.0,
        1,
        100.0,
    )
    whole = walk_book_depth(snapshot, "buy", 503.0)
    assert whole.levels_consumed == 2
    assert whole.worst_price == 101.0
    assert whole.vwap == pytest.approx(503.0 / 5.0, rel=1e-15)


def test_walk_book_depth_fractional_boundary_never_false_raises():
    asks = ((0.1, 1.0), (0.2, 1.0))
    snapshot = make_snapshot(bids=((0.05, 1.0),), asks=asks)
    float_total = sum(price * size for price, size in asks)
    assert float_total == 0.30000000000000004

    quote = walk_book_depth(snapshot, "buy", float_total)
    assert quote.filled == float_total
    assert quote.levels_consumed == 2
    assert quote.worst_price == 0.2

    single = make_snapshot(bids=((0.05, 1.0),), asks=((0.1, 3.0),))
    single_total = 0.1 * 3.0
    single_quote = walk_book_depth(single, "buy", single_total)
    assert single_quote.filled == single_total
    assert single_quote.levels_consumed == 1
    assert single_quote.worst_price == 0.1


def test_walk_book_depth_insufficient_depth_never_extrapolates():
    snapshot = make_snapshot(
        bids=((99.0, 1.0),), asks=((100.0, 2.0), (101.0, 3.0))
    )
    with pytest.raises(InsufficientDepth):
        walk_book_depth(snapshot, "buy", 503.01)
    with pytest.raises(InsufficientDepth):
        walk_book_depth(snapshot, "sell", 99.01)
    with pytest.raises(ValueError):
        walk_book_depth(snapshot, "buy", 503.0 + 1e-9)
    assert issubclass(InsufficientDepth, ValueError)


def test_walk_book_depth_empty_side_raises_insufficient_depth():
    snapshot = make_snapshot(bids=(), asks=((0.5, 10.0),))
    with pytest.raises(InsufficientDepth):
        walk_book_depth(snapshot, "sell", 1.0)


@pytest.mark.parametrize(
    ("side", "notional"),
    [
        ("BUY", 1.0),
        ("hold", 1.0),
        ("", 1.0),
        ("buy", 0.0),
        ("buy", -1.0),
        ("buy", math.nan),
        ("buy", math.inf),
        ("buy", -math.inf),
        ("buy", True),
        ("buy", "10"),
    ],
)
def test_walk_book_depth_rejects_invalid_side_and_notional(side, notional):
    snapshot = make_snapshot()
    with pytest.raises(ValueError):
        walk_book_depth(snapshot, side, notional)


def test_walk_book_depth_revalidates_a_tampered_book():
    snapshot = make_snapshot()
    object.__setattr__(snapshot, "bids", ((0.47, 1.0),))
    with pytest.raises(ValueError, match="crossed"):
        walk_book_depth(snapshot, "sell", 1.0)

    snapshot = make_snapshot()
    object.__setattr__(snapshot, "bids", ((0.44, 1.0), (0.45, 1.0)))
    with pytest.raises(ValueError, match="descending"):
        walk_book_depth(snapshot, "sell", 1.0)

    snapshot = make_snapshot()
    object.__setattr__(snapshot, "asks", ((0.0, 1.0),))
    with pytest.raises(ValueError, match="greater than zero"):
        walk_book_depth(snapshot, "buy", 1.0)
