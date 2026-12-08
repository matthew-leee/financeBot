"""SPEC-W6-02 — offline tests for the Hyperliquid read-only paper venue.

Every test here is fully offline: the collector's transport is always an
injected fake and the repository-wide conftest additionally blocks nonlocal
sockets.  The five pinned test IDs cover the read-only collector, the
delta-neutral funding-arb plan/simulator, the maker-limit breakout
plan/simulator, and the hard no-mainnet-write safety guard.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import json
import re
import socket
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import src.venues.hyperliquid_paper as hl
from src.edge import SymbolCostModel
from src.intel.recorder import CLOCK_SKEW_THRESHOLD_SECONDS, BookSnapshot

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = Path(__file__).parent / "fixtures" / "venue_protocols_verified.json"
SOURCE_PATH = PROJECT_ROOT / "src" / "venues" / "hyperliquid_paper.py"
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _load_fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _exchange_ts_from_ms(value: int) -> datetime:
    seconds, milliseconds = divmod(value, 1000)
    return datetime.fromtimestamp(seconds, tz=timezone.utc) + timedelta(
        milliseconds=milliseconds
    )


def _meta_response(sample: dict) -> list:
    return [
        {"universe": [{"name": coin, "szDecimals": 5} for coin in sample]},
        [dict(context) for context in sample.values()],
    ]


def _book_payload(
    coin: str, mid: float, time_ms: int, *, tick: float = 0.5
) -> dict:
    return {
        "coin": coin,
        "time": time_ms,
        "levels": [
            [
                {"px": str(mid - tick), "sz": "1.0", "n": 1},
                {"px": str(mid - 3.0 * tick), "sz": "2.0", "n": 2},
            ],
            [
                {"px": str(mid + tick), "sz": "1.0", "n": 1},
                {"px": str(mid + 3.0 * tick), "sz": "2.0", "n": 2},
            ],
        ],
    }


def _fixture_transport(fixture: dict, books: dict | None = None):
    sample = fixture["hyperliquid"]["meta_and_asset_ctxs_sample"]
    book_payloads = {"BTC": fixture["hyperliquid"]["l2_book_btc_sample"]}
    if books:
        book_payloads.update(books)

    def transport(url, payload, timeout):
        assert url == hl.HYPERLIQUID_INFO_URL
        if payload["type"] == "metaAndAssetCtxs":
            return _meta_response(sample)
        if payload["type"] == "l2Book":
            return book_payloads[payload["coin"]]
        raise AssertionError(f"unexpected information type {payload['type']!r}")

    return transport


def _make_snapshot(
    *,
    symbol: str = "BTC",
    mid_price: float = 100.0,
    mark_price: float = 100.0,
    funding_hourly: float = 0.30 / (24.0 * 365.0),
    spread_bps: float = 2.0,
) -> hl.HlMarketSnapshot:
    bid = mid_price * (1.0 - spread_bps / 2.0 / 1e4)
    ask = mid_price * (1.0 + spread_bps / 2.0 / 1e4)
    exchange_ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    received_at = exchange_ts + timedelta(milliseconds=250)
    bids = ((bid, 1.0), (bid - 1.0, 2.0))
    asks = ((ask, 1.0), (ask + 1.0, 2.0))
    book = BookSnapshot(
        venue="hyperliquid",
        market_id=symbol,
        exchange_ts=exchange_ts,
        received_at=received_at,
        bids=bids,
        asks=asks,
        checksum="c" * 64,
        raw_hash="a" * 64,
    )
    return hl.HlMarketSnapshot(
        symbol=symbol,
        exchange_ts=exchange_ts,
        received_at=received_at,
        clock_skew_seconds=0.25,
        clock_skew_flagged=False,
        mark_price=mark_price,
        mid_price=mid_price,
        bid=bid,
        ask=ask,
        funding_hourly=funding_hourly,
        funding_apr=funding_hourly * 24.0 * 365.0,
        open_interest=1_000.0,
        book=book,
    )


def _maker_plan(**overrides) -> hl.MakerBreakoutPlan:
    parameters = dict(
        symbol="BTC",
        side="LONG",
        entry_limit_price=100.0,
        mark_price=100.0,
        spread_bps=2.0,
        atr_bps=50.0,
        breakout_expected_move_bps=300.0,
        expected_hold_days=3.0,
        expected_funding_hourly=0.0000125,
        equity_usd=10_000.0,
        notional_usd=2_000.0,
        leverage=2.0,
        max_leverage=3.0,
        maintenance_margin_rate=0.05,
        maker_fee_bps=1.0,
        taker_fee_bps=4.5,
        allow_taker_fallback=False,
        max_taker_fee_bps=4.5,
        fill_mode="trade_through",
    )
    parameters.update(overrides)
    return hl.plan_maker_breakout(**parameters)


# ---------------------------------------------------------------------------
# 1. Read-only collector
# ---------------------------------------------------------------------------


def test_readonly_collector_parses_verified_fixture_skew_and_rejects_malformed():
    fixture = _load_fixture()
    sample = fixture["hyperliquid"]["meta_and_asset_ctxs_sample"]
    book_payload = fixture["hyperliquid"]["l2_book_btc_sample"]
    exchange_ts = _exchange_ts_from_ms(book_payload["time"])
    received_at = exchange_ts + timedelta(seconds=2.0)
    seen: list[tuple[str, dict, float]] = []

    def transport(url, payload, timeout):
        seen.append((url, dict(payload), timeout))
        if payload["type"] == "metaAndAssetCtxs":
            return _meta_response(sample)
        return book_payload

    collector = hl.HyperliquidReadOnlyCollector(
        transport=transport, clock=lambda: received_at
    )
    snapshots = collector.fetch_snapshots(["BTC"])

    assert len(snapshots) == 1
    snapshot = snapshots[0]
    assert snapshot.symbol == "BTC"
    assert snapshot.mark_price == pytest.approx(43854.0)
    assert snapshot.bid == pytest.approx(43855.0)
    assert snapshot.ask == pytest.approx(43856.0)
    assert snapshot.mid_price == pytest.approx(43855.5)
    assert snapshot.bid <= snapshot.mid_price <= snapshot.ask
    assert snapshot.mid_price != pytest.approx(float(sample["BTC"]["midPx"]))
    assert snapshot.funding_hourly == pytest.approx(0.0000125)
    assert snapshot.funding_apr == pytest.approx(0.0000125 * 24.0 * 365.0)
    assert snapshot.open_interest == pytest.approx(51791.1958000001)
    assert snapshot.exchange_ts == exchange_ts
    assert snapshot.received_at == received_at
    assert snapshot.clock_skew_seconds == pytest.approx(2.0)
    assert snapshot.clock_skew_flagged is False

    assert snapshot.book.venue == "hyperliquid"
    assert snapshot.book.market_id == "BTC"
    assert snapshot.book.exchange_ts == exchange_ts
    assert snapshot.book.received_at == received_at
    assert snapshot.book.bids[0] == pytest.approx((43855.0, 8.19504))
    assert snapshot.book.asks[0] == pytest.approx((43856.0, 6.80366))
    assert HEX64.fullmatch(snapshot.book.checksum)
    assert HEX64.fullmatch(snapshot.book.raw_hash)

    assert {payload["type"] for _, payload, _ in seen} == {
        "metaAndAssetCtxs",
        "l2Book",
    }
    assert all(url == hl.HYPERLIQUID_INFO_URL for url, _, _ in seen)
    assert all(timeout == 15.0 for _, _, timeout in seen)

    # The offline injection point accepts the documented three-argument call
    # shape and the common short two-argument fake without retrying failures.
    def short_transport(url, payload):
        assert url == hl.HYPERLIQUID_INFO_URL
        if payload["type"] == "metaAndAssetCtxs":
            return _meta_response(sample)
        return book_payload

    short = hl.HyperliquidReadOnlyCollector(
        transport=short_transport, clock=lambda: received_at
    ).fetch_snapshots(["BTC"])
    assert len(short) == 1
    assert short[0].mid_price == pytest.approx(43855.5)

    # A future venue stamp is preserved verbatim (never clamped) and flagged.
    future_clock = exchange_ts - timedelta(seconds=7.0)
    negative = hl.HyperliquidReadOnlyCollector(
        transport=_fixture_transport(fixture), clock=lambda: future_clock
    ).fetch_snapshots(["BTC"])[0]
    assert negative.received_at == future_clock
    assert negative.received_at < negative.exchange_ts
    assert negative.clock_skew_seconds == pytest.approx(-7.0)
    assert negative.clock_skew_flagged is True
    assert negative.book.received_at == future_clock
    assert negative.book.exchange_ts == exchange_ts

    # The Wave 3 threshold is strict: exactly +5 s is not flagged, +5.1 s is.
    boundary = hl.HyperliquidReadOnlyCollector(
        transport=_fixture_transport(fixture),
        clock=lambda: exchange_ts + timedelta(seconds=CLOCK_SKEW_THRESHOLD_SECONDS),
    ).fetch_snapshots(["BTC"])[0]
    assert boundary.clock_skew_seconds == pytest.approx(
        CLOCK_SKEW_THRESHOLD_SECONDS
    )
    assert boundary.clock_skew_flagged is False
    late = hl.HyperliquidReadOnlyCollector(
        transport=_fixture_transport(fixture),
        clock=lambda: exchange_ts + timedelta(seconds=5.1),
    ).fetch_snapshots(["BTC"])[0]
    assert late.clock_skew_flagged is True

    # -- malformed payloads: every path raises, never a partial snapshot ----
    def collect(book, *, meta=None, symbols=("BTC",)):
        meta_payload = _meta_response(sample) if meta is None else meta

        def transport(_url, payload, _timeout):
            if payload["type"] == "metaAndAssetCtxs":
                return meta_payload
            return book

        return hl.HyperliquidReadOnlyCollector(
            transport=transport, clock=lambda: received_at
        ).fetch_snapshots(list(symbols))

    crossed = copy.deepcopy(book_payload)
    crossed["levels"][0][0]["px"] = "43857.0"
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(crossed)

    nan_price = copy.deepcopy(book_payload)
    nan_price["levels"][1][0]["px"] = "NaN"
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(nan_price)

    missing_side = copy.deepcopy(book_payload)
    missing_side["levels"] = [missing_side["levels"][0]]
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(missing_side)

    bad_time = copy.deepcopy(book_payload)
    bad_time["time"] = "1796548078539"
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(bad_time)

    huge_time = copy.deepcopy(book_payload)
    huge_time["time"] = 10**30
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(huge_time)

    with pytest.raises(hl.HyperliquidPayloadError):
        collect(book_payload, meta=[{"universe": []}, []])

    broken_meta = _meta_response(sample)
    broken_meta[1][0] = {"funding": "0.0000125", "markPx": "NaN"}
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(book_payload, meta=broken_meta)

    # BTC parses, then ETH is crossed: the whole call still fails with zero
    # snapshots returned, proving there is no partial result.
    eth_crossed = _book_payload("ETH", 1394.25, book_payload["time"])
    eth_crossed["levels"][0][0]["px"] = "1395.0"
    mixed = _fixture_transport(fixture, books={"ETH": eth_crossed})
    with pytest.raises(hl.HyperliquidPayloadError):
        hl.HyperliquidReadOnlyCollector(
            transport=mixed, clock=lambda: received_at
        ).fetch_snapshots(["BTC", "ETH"])

    with pytest.raises(hl.HyperliquidEndpointError):
        hl.HyperliquidReadOnlyCollector(
            transport=lambda *_: (_ for _ in ()).throw(RuntimeError("offline")),
            clock=lambda: received_at,
        ).fetch_snapshots(["BTC"])

    with pytest.raises(hl.HyperliquidPayloadError):
        hl.HyperliquidReadOnlyCollector(
            transport=lambda *_: "not-json", clock=lambda: received_at
        ).fetch_snapshots(["BTC"])

    # -- URL / payload type allow-lists fail closed -------------------------
    assert hl.HYPERLIQUID_ALLOWED_URLS == frozenset({hl.HYPERLIQUID_INFO_URL})
    assert hl.validate_hyperliquid_url(hl.HYPERLIQUID_INFO_URL) == (
        hl.HYPERLIQUID_INFO_URL
    )
    for bad_url in (
        "https://api.hyperliquid.xyz/exchange",
        "http://api.hyperliquid.xyz/info",
        hl.HYPERLIQUID_INFO_URL + "/",
        hl.HYPERLIQUID_INFO_URL + "?coin=BTC",
        hl.HYPERLIQUID_INFO_URL + "/../exchange",
        " https://api.hyperliquid.xyz/info",
    ):
        with pytest.raises(hl.HyperliquidEndpointError):
            hl.validate_hyperliquid_url(bad_url)
    with pytest.raises(hl.HyperliquidEndpointError):
        hl.HyperliquidReadOnlyCollector(
            endpoint="https://api.hyperliquid.xyz/exchange"
        )

    assert hl.HYPERLIQUID_ALLOWED_INFO_TYPES == frozenset(
        {
            "metaAndAssetCtxs",
            "spotMetaAndAssetCtxs",
            "l2Book",
            "fundingHistory",
            "candleSnapshot",
        }
    )
    for good_type in (
        "metaAndAssetCtxs",
        "spotMetaAndAssetCtxs",
        "l2Book",
        "fundingHistory",
        "candleSnapshot",
    ):
        assert hl.validate_info_payload({"type": good_type}) == {
            "type": good_type
        }
    for bad_type in ("exchange", "order", "cancelOrder", "modifyOrder", "sign"):
        with pytest.raises(hl.HyperliquidPayloadError):
            hl.validate_info_payload({"type": bad_type})
    with pytest.raises(hl.HyperliquidPayloadError):
        hl.validate_info_payload({})


# ---------------------------------------------------------------------------
# 2. Funding-arb plan
# ---------------------------------------------------------------------------


def test_funding_arb_plan_hurdle_signed_basis_delta_neutrality_and_liq_buffer():
    snapshot = _make_snapshot(funding_hourly=0.30 / (24.0 * 365.0))
    plan = hl.plan_funding_arb(
        snapshot,
        spot_mid_price=100.0,
        equity_usd=10_000.0,
        notional_usd=2_000.0,
        leverage=2.0,
        max_leverage=3.0,
    )

    assert plan.authorized is True
    assert plan.reasons == ()
    assert plan.symbol == "BTC"
    assert plan.spot_qty == pytest.approx(20.0)
    assert plan.perp_qty == pytest.approx(-20.0)
    assert abs(plan.spot_qty + plan.perp_qty) <= 1e-9
    assert plan.notional_usd == pytest.approx(2_000.0)
    assert plan.entry_basis_bps == pytest.approx(0.0)
    assert plan.adverse_basis_drag_bps == pytest.approx(0.0)
    assert plan.funding_apr == pytest.approx(0.30)
    assert plan.fees_round_trip_bps == pytest.approx(6.0)
    expected_net = 0.30 - (6.0 / 1e4) * 12.0
    assert plan.expected_net_apr == pytest.approx(expected_net)
    # Spot outlay 2,000 plus perp initial margin 2,000 / 2.
    assert plan.margin_required_usd == pytest.approx(3_000.0)
    assert plan.liq_price == pytest.approx(100.0 * (1.0 + 0.5 - 0.05))
    assert plan.liquidation_buffer_bps == pytest.approx(4_500.0)

    # Positive contango is NOT charged as adverse drag (D-035).
    contango = hl.plan_funding_arb(
        snapshot,
        spot_mid_price=99.6,
        equity_usd=10_000.0,
        notional_usd=2_000.0,
        leverage=2.0,
    )
    assert contango.entry_basis_bps == pytest.approx(
        (100.0 / 99.6 - 1.0) * 1e4
    )
    assert contango.entry_basis_bps > 0.0
    assert contango.adverse_basis_drag_bps == pytest.approx(0.0)
    assert contango.expected_net_apr == pytest.approx(expected_net)
    assert contango.authorized is True

    # Negative backwardation basis IS a drag on Long Spot + Short Perp.
    backwardation = hl.plan_funding_arb(
        snapshot,
        spot_mid_price=100.4,
        equity_usd=10_000.0,
        notional_usd=2_000.0,
        leverage=2.0,
    )
    drag = (100.0 / 100.4 - 1.0) * 1e4
    assert backwardation.entry_basis_bps == pytest.approx(drag)
    assert backwardation.entry_basis_bps < 0.0
    assert backwardation.adverse_basis_drag_bps == pytest.approx(-drag)
    assert backwardation.expected_net_apr == pytest.approx(
        0.30 - (6.0 / 1e4) * 12.0 - (-drag / 1e4) * 12.0
    )
    assert backwardation.expected_net_apr < contango.expected_net_apr

    # Funding below fees + hurdle is refused.
    low_funding = _make_snapshot(funding_hourly=0.04 / (24.0 * 365.0))
    below_hurdle = hl.plan_funding_arb(
        low_funding,
        spot_mid_price=100.0,
        equity_usd=10_000.0,
        notional_usd=2_000.0,
        leverage=2.0,
    )
    assert below_hurdle.expected_net_apr < 0.05
    assert below_hurdle.authorized is False
    assert "expected_net_apr_below_hurdle" in below_hurdle.reasons

    # Basis outside the maximum is refused even when funding clears.
    wide_basis = hl.plan_funding_arb(
        snapshot,
        spot_mid_price=99.0,
        equity_usd=10_000.0,
        notional_usd=2_000.0,
        leverage=2.0,
        max_basis_bps=50.0,
    )
    assert abs(wide_basis.entry_basis_bps) > 50.0
    assert wide_basis.authorized is False
    assert "entry_basis_above_max" in wide_basis.reasons

    # A 3x isolated short-perp liquidation buffer is ~2,833 bps; demand 3,000.
    thin_buffer = hl.plan_funding_arb(
        snapshot,
        spot_mid_price=100.0,
        equity_usd=10_000.0,
        notional_usd=2_000.0,
        leverage=3.0,
        max_leverage=3.0,
        min_liq_buffer_bps=3_000.0,
    )
    assert thin_buffer.liquidation_buffer_bps < 3_000.0
    assert thin_buffer.authorized is False
    assert "liquidation_buffer_below_min" in thin_buffer.reasons

    over_max = hl.plan_funding_arb(
        snapshot,
        spot_mid_price=100.0,
        equity_usd=10_000.0,
        notional_usd=2_000.0,
        leverage=2.0,
        max_leverage=1.5,
    )
    assert over_max.authorized is False
    assert "leverage_above_max" in over_max.reasons

    oversized = hl.plan_funding_arb(
        snapshot,
        spot_mid_price=100.0,
        equity_usd=1_000.0,
        notional_usd=10_000.0,
        leverage=2.0,
    )
    assert oversized.margin_required_usd > 1_000.0
    assert oversized.authorized is False
    assert "margin_exceeds_equity" in oversized.reasons

    negative_funding = _make_snapshot(
        funding_hourly=-0.00001
    )
    assert negative_funding.funding_apr < 0.0
    negative = hl.plan_funding_arb(
        negative_funding,
        spot_mid_price=100.0,
        equity_usd=10_000.0,
        notional_usd=2_000.0,
        leverage=2.0,
    )
    assert negative.authorized is False
    assert "funding_apr_not_positive" in negative.reasons

    # Omitting notional fully deploys equity but never exceeds it.
    deployed = hl.plan_funding_arb(
        snapshot,
        spot_mid_price=100.0,
        equity_usd=10_000.0,
        leverage=2.0,
    )
    assert deployed.margin_required_usd <= 10_000.0 + 1e-6
    assert deployed.authorized is True

    with pytest.raises(dataclasses.FrozenInstanceError):
        plan.authorized = False  # type: ignore[misc]
    with pytest.raises(ValueError):
        hl.plan_funding_arb(
            snapshot,
            spot_mid_price=0.0,
            equity_usd=10_000.0,
        )
    with pytest.raises(TypeError):
        hl.plan_funding_arb(
            object(),  # type: ignore[arg-type]
            spot_mid_price=100.0,
            equity_usd=10_000.0,
        )


# ---------------------------------------------------------------------------
# 3. Funding-arb simulator
# ---------------------------------------------------------------------------


def test_funding_arb_simulator_hourly_accrual_sign_and_liquidation_trigger():
    snapshot = _make_snapshot(funding_hourly=0.30 / (24.0 * 365.0))
    plan = hl.plan_funding_arb(
        snapshot,
        spot_mid_price=100.0,
        equity_usd=10_000.0,
        notional_usd=1_000.0,
        leverage=2.0,
    )
    assert plan.authorized is True

    positive_ticks = [
        {"spot_price": 100.0, "mark_price": 100.0, "funding_hourly": 1e-4},
        {"spot_price": 100.0, "mark_price": 100.0, "funding_hourly": 1e-4},
        {"spot_price": 100.0, "mark_price": 100.0, "funding_hourly": 1e-4},
    ]
    positive = hl.simulate_funding_arb(
        plan,
        entry_spot_price=100.0,
        entry_perp_price=100.0,
        equity_usd=10_000.0,
        hourly_ticks=positive_ticks,
    )
    # short 10 units at 100: each 1e-4 hourly funding pays +0.10.
    assert positive.cumulative_funding_usd == pytest.approx(0.30)
    assert positive.cumulative_funding_usd > 0.0
    assert positive.mtm_pnl_usd == pytest.approx(0.0)
    assert positive.total_fees_usd == pytest.approx(1.2)
    assert positive.net_pnl_usd == pytest.approx(-0.90)
    assert positive.final_equity_usd == pytest.approx(9_999.10)
    assert positive.liquidated is False
    assert positive.liquidation_price is None
    assert positive.liquidation_step is None
    assert positive.residual_delta == pytest.approx(0.0)

    negative_ticks = [
        {"spot_price": 100.0, "mark_price": 100.0, "funding_hourly": -1e-4},
        {"spot_price": 100.0, "mark_price": 100.0, "funding_hourly": -1e-4},
        {"spot_price": 100.0, "mark_price": 100.0, "funding_hourly": -1e-4},
    ]
    negative = hl.simulate_funding_arb(
        plan,
        entry_spot_price=100.0,
        entry_perp_price=100.0,
        equity_usd=10_000.0,
        hourly_ticks=negative_ticks,
    )
    assert negative.cumulative_funding_usd == pytest.approx(-0.30)
    assert negative.cumulative_funding_usd < 0.0
    assert negative.net_pnl_usd == pytest.approx(-1.50)
    assert negative.final_equity_usd == pytest.approx(9_998.50)

    # Spot + perp mark-to-market is exact before fees and funding.
    marked = hl.simulate_funding_arb(
        plan,
        entry_spot_price=100.0,
        entry_perp_price=100.0,
        equity_usd=10_000.0,
        hourly_ticks=[
            {"spot_price": 101.0, "mark_price": 102.0, "funding_hourly": 0.0}
        ],
    )
    assert marked.mtm_pnl_usd == pytest.approx(10.0 - 20.0)
    assert marked.cumulative_funding_usd == pytest.approx(0.0)
    assert marked.net_pnl_usd == pytest.approx(-10.0 - 1.209)

    # Short-perp liquidation closes at the planned price and stops the track.
    liquidation_ticks = [
        {"spot_price": 100.0, "mark_price": 100.0, "funding_hourly": 1e-4},
        {"spot_price": 100.0, "mark_price": 150.0, "funding_hourly": 0.0},
        {"spot_price": 100.0, "mark_price": 1_000.0, "funding_hourly": 100.0},
    ]
    liquidated = hl.simulate_funding_arb(
        plan,
        entry_spot_price=100.0,
        entry_perp_price=100.0,
        equity_usd=10_000.0,
        hourly_ticks=liquidation_ticks,
    )
    assert liquidated.liquidated is True
    assert liquidated.liquidation_step == 1
    assert liquidated.liquidation_price == pytest.approx(plan.liq_price)
    assert liquidated.liquidation_price == pytest.approx(145.0)
    # The third (absurd) tick is ignored after the liquidation stop.
    assert liquidated.cumulative_funding_usd == pytest.approx(0.10)
    assert liquidated.mtm_pnl_usd == pytest.approx(-450.0)
    assert liquidated.total_fees_usd == pytest.approx(0.60 + 0.735)
    assert liquidated.net_pnl_usd == pytest.approx(-450.0 + 0.10 - 1.335)
    assert liquidated.final_equity_usd == pytest.approx(9_548.765)
    assert liquidated.residual_delta == pytest.approx(0.0)

    # Just below the liquidation mark survives with a large but finite loss.
    below = hl.simulate_funding_arb(
        plan,
        entry_spot_price=100.0,
        entry_perp_price=100.0,
        equity_usd=10_000.0,
        hourly_ticks=[
            {"spot_price": 100.0, "mark_price": 144.0, "funding_hourly": 0.0}
        ],
    )
    assert below.liquidated is False
    assert below.liquidation_price is None
    assert below.mtm_pnl_usd == pytest.approx(-440.0)
    assert below.net_pnl_usd > liquidated.net_pnl_usd

    empty = hl.simulate_funding_arb(
        plan,
        entry_spot_price=100.0,
        entry_perp_price=100.0,
        equity_usd=10_000.0,
        hourly_ticks=[],
    )
    assert empty.liquidated is False
    assert empty.mtm_pnl_usd == pytest.approx(0.0)
    assert empty.total_fees_usd == pytest.approx(1.2)
    assert empty.net_pnl_usd == pytest.approx(-1.2)

    override = hl.simulate_funding_arb(
        plan,
        entry_spot_price=100.0,
        entry_perp_price=100.0,
        equity_usd=10_000.0,
        hourly_ticks=[],
        exit_fee_bps_round_trip=0.0,
    )
    assert override.total_fees_usd == pytest.approx(0.6)

    with pytest.raises(ValueError):
        hl.simulate_funding_arb(
            plan,
            entry_spot_price=100.0,
            entry_perp_price=100.0,
            equity_usd=10_000.0,
            hourly_ticks=[{"spot_price": -1.0, "mark_price": 100.0,
                           "funding_hourly": 0.0}],
        )
    with pytest.raises(TypeError):
        hl.simulate_funding_arb(
            object(),  # type: ignore[arg-type]
            entry_spot_price=100.0,
            entry_perp_price=100.0,
            equity_usd=10_000.0,
            hourly_ticks=[],
        )


# ---------------------------------------------------------------------------
# 4. Maker-limit breakout plan and simulator
# ---------------------------------------------------------------------------


def test_maker_breakout_1bp_and_tier0_fees_taker_refusal_funding_and_fill_modes():
    one_bp = _maker_plan(maker_fee_bps=1.0)
    assert one_bp.authorized is True
    assert one_bp.reasons == ()
    assert hl.HYPERLIQUID_TARGET_MAKER_FEE_BPS == 1.0
    assert hl.HYPERLIQUID_TIER0_MAKER_FEE_BPS == 1.5
    assert hl.HYPERLIQUID_TIER0_TAKER_FEE_BPS == 4.5
    # spread 2 + 2 * slippage(max(2, 0.1 * 50) = 5) + 2 * maker fee.
    assert one_bp.venue_round_trip_cost_bps == pytest.approx(14.0)
    assert one_bp.maker_round_trip_cost_bps == pytest.approx(14.0)
    assert one_bp.taker_round_trip_cost_bps == pytest.approx(21.0)
    assert one_bp.funding_cost_bps == pytest.approx(9.0)
    assert one_bp.net_edge_bps == pytest.approx(300.0 - 14.0 - 9.0)
    assert one_bp.quantity == pytest.approx(20.0)
    assert one_bp.margin_required_usd == pytest.approx(1_000.0)
    assert one_bp.liquidation_price == pytest.approx(55.0)
    assert one_bp.liquidation_buffer_bps == pytest.approx(4_500.0)
    assert one_bp.active_fee_bps == pytest.approx(1.0)
    assert one_bp.taker_fallback_used is False

    tier0 = _maker_plan(maker_fee_bps=1.5)  # verified Tier-0 maker fee
    assert tier0.authorized is True
    assert tier0.maker_fee_bps == pytest.approx(1.5)
    assert tier0.venue_round_trip_cost_bps == pytest.approx(15.0)
    assert tier0.net_edge_bps == pytest.approx(276.0)
    assert tier0.net_edge_bps == pytest.approx(one_bp.net_edge_bps - 1.0)

    # The plan uses the shared Wave 2 SymbolCostModel formula, not a fork.
    shared = SymbolCostModel(
        commission_bps=0.0,
        venue_fee_bps=1.0,
        safety_margin_bps=0.0,
        per_symbol_commission_bps={"BTC": 0.0},
    )
    assert one_bp.venue_round_trip_cost_bps == pytest.approx(
        shared.all_in_round_trip_bps(
            spread_bps=2.0, atr_bps=50.0, symbol="BTC"
        )
    )

    # Multi-day funding: long pays positive funding, short receives it.
    long_one_day = _maker_plan(expected_hold_days=1.0)
    long_five_days = _maker_plan(expected_hold_days=5.0)
    assert long_one_day.funding_cost_bps == pytest.approx(3.0)
    assert long_five_days.funding_cost_bps == pytest.approx(15.0)
    short = _maker_plan(side="SHORT")
    assert short.funding_cost_bps == pytest.approx(-9.0)
    assert short.net_edge_bps == pytest.approx(300.0 - 14.0 + 9.0)
    assert short.liquidation_price == pytest.approx(145.0)
    assert short.liquidation_buffer_bps == pytest.approx(4_500.0)
    assert short.authorized is True

    # Taker fallback is refused by default and when the recheck is negative.
    low_edge = _maker_plan(breakout_expected_move_bps=10.0)
    assert low_edge.net_edge_bps == pytest.approx(10.0 - 14.0 - 9.0)
    assert low_edge.taker_net_edge_bps == pytest.approx(10.0 - 21.0 - 9.0)
    assert low_edge.authorized is False
    assert "taker_fallback_not_allowed" in low_edge.reasons
    assert "net_edge_not_positive" in low_edge.reasons

    opted_in = _maker_plan(
        breakout_expected_move_bps=10.0, allow_taker_fallback=True
    )
    assert opted_in.authorized is False
    assert "taker_net_edge_not_positive" in opted_in.reasons
    assert opted_in.taker_fallback_used is False

    fee_above_cap = _maker_plan(
        breakout_expected_move_bps=10.0,
        allow_taker_fallback=True,
        taker_fee_bps=5.0,
        max_taker_fee_bps=4.5,
    )
    assert fee_above_cap.authorized is False
    assert "taker_fee_above_max" in fee_above_cap.reasons

    # A positive recheck can authorize the far more expensive taker path only
    # when it is explicitly enabled; the plan then records the active fee.
    fallback = _maker_plan(
        breakout_expected_move_bps=40.0,
        maker_fee_bps=20.0,
        allow_taker_fallback=True,
    )
    assert fallback.authorized is True
    assert fallback.taker_fallback_used is True
    assert fallback.active_fee_bps == pytest.approx(4.5)
    assert fallback.maker_round_trip_cost_bps == pytest.approx(52.0)
    assert fallback.taker_round_trip_cost_bps == pytest.approx(21.0)
    assert fallback.venue_round_trip_cost_bps == pytest.approx(21.0)
    assert fallback.net_edge_bps == pytest.approx(40.0 - 21.0 - 9.0)
    assert fallback.net_edge_bps > 0.0

    max_leverage = _maker_plan(leverage=2.0, max_leverage=1.5)
    assert max_leverage.authorized is False
    assert "leverage_above_max" in max_leverage.reasons

    under_collateralised = _maker_plan(notional_usd=100_000.0)
    assert under_collateralised.margin_required_usd > 10_000.0
    assert under_collateralised.authorized is False
    assert "margin_exceeds_equity" in under_collateralised.reasons

    invalid_liquidation = _maker_plan(leverage=0.5)
    assert invalid_liquidation.liquidation_price <= 0.0
    assert invalid_liquidation.authorized is False
    assert "liquidation_buffer_invalid" in invalid_liquidation.reasons

    with pytest.raises(ValueError):
        _maker_plan(fill_mode="paper")
    with pytest.raises(dataclasses.FrozenInstanceError):
        one_bp.authorized = False  # type: ignore[misc]

    # -- fill modes and simulation accounting ------------------------------
    bars = [
        {"high": 101.0, "low": 100.0, "close": 100.5,
         "funding_hourly": 1e-4, "hours_per_bar": 24.0},
        {"high": 102.0, "low": 99.0, "close": 101.0,
         "funding_hourly": 1e-4, "hours_per_bar": 24.0},
        {"high": 103.0, "low": 100.0, "close": 102.0,
         "funding_hourly": 1e-4, "hours_per_bar": 24.0},
    ]
    touch_plan = _maker_plan(fill_mode="touch")
    through_plan = _maker_plan(fill_mode="trade_through")
    touch = hl.simulate_maker_breakout(
        touch_plan, bars=bars, equity_usd=10_000.0
    )
    through = hl.simulate_maker_breakout(
        through_plan, bars=bars, equity_usd=10_000.0
    )
    assert touch.entered is True
    assert touch.entry_bar_index == 0
    assert through.entry_bar_index == 1
    assert through.entry_bar_index > touch.entry_bar_index
    # Touch pays two holding bars of funding; trade-through pays one.
    assert touch.funding_pnl_usd == pytest.approx(-9.744)
    assert through.funding_pnl_usd == pytest.approx(-4.896)
    assert touch.funding_pnl_usd < 0.0
    assert through.net_pnl_usd > touch.net_pnl_usd
    assert touch.gross_pnl_usd == pytest.approx(40.0)
    assert touch.fees_usd == pytest.approx(0.404)
    assert touch.net_pnl_usd == pytest.approx(40.0 - 9.744 - 0.404)
    assert touch.exit_bar_index == 2
    assert touch.exit_price == pytest.approx(102.0)
    assert touch.bars_held == 2
    assert touch.liquidated is False

    short_bars = [
        {"high": 100.0, "low": 98.0, "close": 99.0,
         "funding_hourly": 1e-4, "hours_per_bar": 24.0},
        {"high": 99.0, "low": 97.0, "close": 98.0,
         "funding_hourly": 1e-4, "hours_per_bar": 24.0},
    ]
    short_result = hl.simulate_maker_breakout(
        _maker_plan(side="SHORT", fill_mode="touch"),
        bars=short_bars,
        equity_usd=10_000.0,
    )
    assert short_result.gross_pnl_usd == pytest.approx(40.0)
    assert short_result.funding_pnl_usd == pytest.approx(4.704)
    assert short_result.funding_pnl_usd > 0.0
    assert short_result.fees_usd == pytest.approx(0.396)

    # "trade_through" is stricter for shorts too: a touch of 100 does not
    # fill, while a strictly higher high would.
    short_through = hl.simulate_maker_breakout(
        _maker_plan(side="SHORT", fill_mode="trade_through"),
        bars=short_bars,
        equity_usd=10_000.0,
    )
    assert short_through.entered is False
    assert short_through.fees_usd == pytest.approx(0.0)
    assert short_through.net_pnl_usd == pytest.approx(0.0)
    assert short_through.final_equity_usd == pytest.approx(10_000.0)

    liquidation_bars = [
        {"high": 101.0, "low": 100.0, "close": 100.5,
         "funding_hourly": 0.0, "hours_per_bar": 24.0},
        {"high": 101.0, "low": 50.0, "close": 60.0,
         "funding_hourly": 0.0, "hours_per_bar": 24.0},
    ]
    liquidated = hl.simulate_maker_breakout(
        _maker_plan(), bars=liquidation_bars, equity_usd=10_000.0
    )
    assert liquidated.liquidated is True
    assert liquidated.liquidation_bar_index == 1
    assert liquidated.exit_bar_index == 1
    assert liquidated.exit_price == pytest.approx(55.0)
    assert liquidated.liquidation_price == pytest.approx(55.0)
    assert liquidated.gross_pnl_usd == pytest.approx(-900.0)
    assert liquidated.fees_usd == pytest.approx(0.31)
    assert liquidated.net_pnl_usd == pytest.approx(-900.31)
    assert liquidated.final_equity_usd == pytest.approx(9_099.69)

    no_fill = hl.simulate_maker_breakout(
        _maker_plan(),
        bars=[{"high": 110.0, "low": 105.0, "close": 108.0,
               "funding_hourly": 0.0, "hours_per_bar": 24.0}],
        equity_usd=10_000.0,
    )
    assert no_fill.entered is False
    assert no_fill.entry_price is None
    assert no_fill.fees_usd == pytest.approx(0.0)
    assert no_fill.final_equity_usd == pytest.approx(10_000.0)

    # hours_per_bar scales the hourly funding exactly.
    one_hour = hl.simulate_maker_breakout(
        _maker_plan(fill_mode="touch"),
        bars=[
            {"high": 101.0, "low": 100.0, "close": 100.0,
             "funding_hourly": 1e-4, "hours_per_bar": 24.0},
            {"high": 102.0, "low": 100.0, "close": 101.0,
             "funding_hourly": 1e-4, "hours_per_bar": 1.0},
        ],
        equity_usd=10_000.0,
    )
    one_day = hl.simulate_maker_breakout(
        _maker_plan(fill_mode="touch"),
        bars=[
            {"high": 101.0, "low": 100.0, "close": 100.0,
             "funding_hourly": 1e-4, "hours_per_bar": 24.0},
            {"high": 102.0, "low": 100.0, "close": 101.0,
             "funding_hourly": 1e-4, "hours_per_bar": 24.0},
        ],
        equity_usd=10_000.0,
    )
    assert one_day.funding_pnl_usd == pytest.approx(
        24.0 * one_hour.funding_pnl_usd
    )

    with pytest.raises(ValueError):
        hl.simulate_maker_breakout(
            _maker_plan(),
            bars=[{"high": 90.0, "low": 100.0, "close": 95.0}],
            equity_usd=10_000.0,
        )
    with pytest.raises(ValueError):
        hl.simulate_maker_breakout(
            _maker_plan(), bars=bars, equity_usd=100.0
        )


# ---------------------------------------------------------------------------
# 5. Hard no-mainnet-write safety guard
# ---------------------------------------------------------------------------


CLOSURE_TOKENS = (
    "PRIVATE_KEY",
    "Exchange(",
    "submit_order",
    "post_order",
    "eth_account",
    "py_clob_client",
)
FORBIDDEN_NAME_TOKENS = (
    "order",
    "exchange",
    "sign",
    "cancel",
    "modify",
    "private_key",
    "Exchange",
    "eth_account",
)
TIMESTAMP_FIELD_EXEMPTION = "exchange_ts"
ALLOWED_IMPORT_ROOTS = {
    "__future__",
    "collections",
    "dataclasses",
    "datetime",
    "hashlib",
    "inspect",
    "json",
    "math",
    "numbers",
    "typing",
    "urllib",
    "src",
}


def _name_hits(names) -> set[tuple[str, str]]:
    hits: set[tuple[str, str]] = set()
    for name in names:
        if name == TIMESTAMP_FIELD_EXEMPTION:
            # The verbatim Wave 3 timestamp field is mandated by SPEC-W6-02
            # itself. It is a read-only datetime value, never a callable.
            continue
        lowered = name.lower()
        for token in FORBIDDEN_NAME_TOKENS:
            if token.lower() in lowered:
                hits.add((name, token))
    return hits


def test_hyperliquid_hard_no_mainnet_write_ast_attr_and_url_allowlist(monkeypatch):
    source = SOURCE_PATH.read_text(encoding="utf-8")
    for token in CLOSURE_TOKENS:
        assert token not in source

    tree = ast.parse(source)
    assert not [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and any(token in node.value for token in CLOSURE_TOKENS)
    ]
    assert not [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "/exchange" in node.value
    ]

    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_roots.update(
                alias.name.split(".")[0] for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert imported_roots <= ALLOWED_IMPORT_ROOTS, imported_roots
    for forbidden_root in (
        "hyperliquid",
        "eth_account",
        "web3",
        "eth_keys",
        "coincurve",
        "py_clob_client",
        "requests",
    ):
        assert forbidden_root not in imported_roots

    defined_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            defined_names.add(node.name)
        elif isinstance(node, ast.Name):
            defined_names.add(node.id)
        elif isinstance(node, ast.Attribute):
            defined_names.add(node.attr)
        elif isinstance(node, ast.arg):
            defined_names.add(node.arg)
        elif isinstance(node, ast.keyword) and node.arg:
            defined_names.add(node.arg)
    assert _name_hits(defined_names) == set(), _name_hits(defined_names)

    # Runtime `dir()` guard over the module, the collector instance, the
    # snapshots and every plan/result type.
    snapshot = _make_snapshot()
    funding_plan = hl.plan_funding_arb(
        snapshot,
        spot_mid_price=100.0,
        equity_usd=10_000.0,
        notional_usd=1_000.0,
        leverage=2.0,
    )
    maker_plan = _maker_plan()
    funding_result = hl.simulate_funding_arb(
        funding_plan,
        entry_spot_price=100.0,
        entry_perp_price=100.0,
        equity_usd=10_000.0,
        hourly_ticks=[],
    )
    maker_result = hl.simulate_maker_breakout(
        maker_plan,
        bars=[{"high": 101.0, "low": 99.0, "close": 100.0}],
        equity_usd=10_000.0,
    )
    runtime_objects = {
        "module": hl,
        "collector": hl.HyperliquidReadOnlyCollector(),
        "snapshot": snapshot,
        "funding_plan": funding_plan,
        "funding_result": funding_result,
        "maker_plan": maker_plan,
        "maker_result": maker_result,
    }
    for label, runtime_object in runtime_objects.items():
        assert _name_hits(dir(runtime_object)) == set(), (
            label,
            _name_hits(dir(runtime_object)),
        )
    assert not callable(snapshot.exchange_ts)
    assert isinstance(snapshot.exchange_ts, datetime)
    # The mandated read-only timestamp field is the ONLY `exchange`-bearing
    # name on a snapshot; everything else is clean.
    assert [
        name for name in dir(snapshot) if "exchange" in name.lower()
    ] == ["exchange_ts"]

    # URL and information-type allow-lists are exact, not prefix matches.
    assert hl.HYPERLIQUID_ALLOWED_URLS == frozenset({hl.HYPERLIQUID_INFO_URL})
    assert hl.validate_hyperliquid_url(hl.HYPERLIQUID_INFO_URL) == (
        hl.HYPERLIQUID_INFO_URL
    )
    for bad_url in (
        "https://api.hyperliquid.xyz/exchange",
        "https://api.hyperliquid.xyz/info/../exchange",
        "https://api.hyperliquid.xyz/info/",
        "http://api.hyperliquid.xyz/info",
        "https://evil.example/info",
    ):
        with pytest.raises(hl.HyperliquidEndpointError):
            hl.validate_hyperliquid_url(bad_url)
    for bad_type in ("exchange", "order", "cancelOrder", "modifyOrder"):
        with pytest.raises(hl.HyperliquidPayloadError):
            hl.validate_info_payload({"type": bad_type})

    # Zero live sockets: the collector must work through injected transport
    # even while every socket / urlopen entry point is poisoned.
    fixture = _load_fixture()
    sample = fixture["hyperliquid"]["meta_and_asset_ctxs_sample"]
    fixture_book = fixture["hyperliquid"]["l2_book_btc_sample"]
    exchange_ts = _exchange_ts_from_ms(fixture_book["time"])

    def _forbidden_network(*_args, **_kwargs):
        raise AssertionError("test attempted a live network call")

    monkeypatch.setattr(socket.socket, "connect", _forbidden_network)
    monkeypatch.setattr(socket.socket, "connect_ex", _forbidden_network)
    monkeypatch.setattr(socket, "create_connection", _forbidden_network)
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_network)

    offline = hl.HyperliquidReadOnlyCollector(
        transport=_fixture_transport(fixture),
        clock=lambda: exchange_ts + timedelta(seconds=1.0),
    ).fetch_snapshots(["BTC"])
    assert len(offline) == 1
    assert offline[0].symbol == "BTC"

    # The default stdlib transport is exercised through an offline fake too:
    # its only requests are the allow-listed information reads.
    request_payloads: list[dict] = []

    class _FakeResponse:
        status = 200

        def getcode(self):
            return 200

        def read(self):
            body = request_payloads[-1]
            data = (
                _meta_response(sample)
                if body["type"] == "metaAndAssetCtxs"
                else fixture_book
            )
            return json.dumps(data).encode("utf-8")

        def close(self):
            return None

    def _fake_urlopen(request, timeout=None):
        assert timeout == 15.0
        assert request.full_url == hl.HYPERLIQUID_INFO_URL
        request_payloads.append(json.loads(request.data.decode("utf-8")))
        return _FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    default_transport = hl.HyperliquidReadOnlyCollector(
        clock=lambda: exchange_ts + timedelta(seconds=1.0)
    ).fetch_snapshots(["BTC"])
    assert len(default_transport) == 1
    assert default_transport[0].mid_price == pytest.approx(43855.5)
    assert [payload["type"] for payload in request_payloads] == [
        "metaAndAssetCtxs",
        "l2Book",
    ]
    assert all(
        payload["type"] in hl.HYPERLIQUID_ALLOWED_INFO_TYPES
        for payload in request_payloads
    )

    # No SQLite/database artifact is produced by this offline suite.
    assert not list((PROJECT_ROOT / "tests" / "venues").rglob("*.db"))


# ---------------------------------------------------------------------------
# SPEC-W7-07k: verbatim wire coins + per-coin fault isolation
# ---------------------------------------------------------------------------


def _w707k_meta(sample: dict) -> list:
    return [
        {"universe": [{"name": coin, "szDecimals": 5} for coin in sample]},
        [dict(context) for context in sample.values()],
    ]


def _w707k_book(coin: str, mid: float, time_ms: int, tick: float) -> dict:
    return {
        "coin": coin,
        "time": time_ms,
        "levels": [
            [
                {"px": str(mid - tick), "sz": "1.0", "n": 1},
                {"px": str(mid - 3.0 * tick), "sz": "2.0", "n": 2},
            ],
            [
                {"px": str(mid + tick), "sz": "1.0", "n": 1},
                {"px": str(mid + 3.0 * tick), "sz": "2.0", "n": 2},
            ],
        ],
    }


def test_w7_07k_verbatim_wire_coins_and_isolated_partial():
    time_ms = 1_700_000_000_000
    exchange_ts = _exchange_ts_from_ms(time_ms)
    received_at = exchange_ts + timedelta(milliseconds=250)
    sample = {
        "BTC": {
            "markPx": "60000",
            "midPx": "60000",
            "oraclePx": "60000",
            "prevDayPx": "59000",
            "funding": "0.0000125",
            "openInterest": "10000",
        },
        "kPEPE": {
            "markPx": "0.00001",
            "midPx": "0.00001",
            "oraclePx": "0.00001",
            "prevDayPx": "0.00001",
            "funding": "0.0000125",
            "openInterest": "1000000000000",
        },
    }
    books = {
        "BTC": _w707k_book("BTC", 60000.0, time_ms, 0.5),
        "kPEPE": _w707k_book("kPEPE", 0.00001, time_ms, 0.000001),
    }
    wire_coins: list[str] = []

    def transport(url, payload, timeout):
        assert url == hl.HYPERLIQUID_INFO_URL
        if payload["type"] == "metaAndAssetCtxs":
            return _w707k_meta(sample)
        if payload["type"] == "l2Book":
            wire_coins.append(str(payload["coin"]))
            return books[payload["coin"]]
        raise AssertionError(f"unexpected type {payload['type']!r}")

    collector = hl.HyperliquidReadOnlyCollector(
        transport=transport, clock=lambda: received_at
    )
    # Mapping-shape parser preserves verbatim keys.
    parsed_map = hl._parse_meta_and_asset_contexts(dict(sample))
    assert set(parsed_map) == {"BTC", "kPEPE"}
    # Discovery preserves verbatim wire names.
    discovered = collector.discover_liquid_coins(min_oi_usd=1000.0)
    assert set(discovered) == {"BTC", "kPEPE"}
    assert "kPEPE" in discovered
    # Case-insensitive resolution: lowercase BTC + mixed-case input.
    snaps = collector.fetch_snapshots(["btc", "KPEPE"])
    assert [s.symbol for s in snaps] == ["BTC", "kPEPE"]
    assert wire_coins[-2:] == ["BTC", "kPEPE"]
    # Duplicate case variants collapse to one wire snapshot.
    one = collector.fetch_snapshots(["KPEPE", "kpepe", "kPEPE"])
    assert len(one) == 1 and one[0].symbol == "kPEPE"

    # Isolated partial failure: KPEPE book raises, BTC still succeeds.
    def flaky_transport(url, payload, timeout):
        assert url == hl.HYPERLIQUID_INFO_URL
        if payload["type"] == "metaAndAssetCtxs":
            return _w707k_meta(sample)
        if payload["type"] == "l2Book":
            if payload["coin"] == "kPEPE":
                raise RuntimeError("kPEPE book down")
            return books[payload["coin"]]
        raise AssertionError(f"unexpected type {payload['type']!r}")

    flaky = hl.HyperliquidReadOnlyCollector(
        transport=flaky_transport, clock=lambda: received_at
    )
    healthy, errors = flaky.fetch_snapshots_isolated(["BTC", "kPEPE"])
    assert [s.symbol for s in healthy] == ["BTC"]
    assert set(errors) == {"kPEPE"}
    assert "RuntimeError" in errors["kPEPE"]
    # Strict path still aborts on the same failure.
    with pytest.raises(hl.HyperliquidEndpointError):
        flaky.fetch_snapshots(["BTC", "kPEPE"])

    # Funding history: mixed-case wire preserved, lowercase normalizes.
    funding_seen: list[str] = []
    start_ms = time_ms
    end_ms = time_ms + 3_600_000

    def funding_transport(url, payload, timeout):
        funding_seen.append(str(payload["coin"]))
        coin = str(payload["coin"])
        return [
            {
                "coin": coin,
                "time": start_ms + index * 600_000,
                "fundingRate": "0.0000125",
            }
            for index in range(3)
        ]

    fcollector = hl.HyperliquidReadOnlyCollector(transport=funding_transport)
    pts = fcollector.fetch_funding_history("kPEPE", start_ms, end_ms)
    assert funding_seen == ["kPEPE"]
    assert all(p.coin == "kPEPE" for p in pts)
    pts2 = fcollector.fetch_funding_history("btc", start_ms, end_ms)
    assert funding_seen[-1] == "BTC"
    assert all(p.coin == "BTC" for p in pts2)
    assert hl.FundingHistoryPoint(
        coin="kPEPE", time_ms=start_ms, funding_rate=0.0001
    ).coin == "kPEPE"
    assert hl.FundingHistoryPoint(
        coin="btc", time_ms=start_ms, funding_rate=0.0001
    ).coin == "BTC"

    # Candles: wire coin preserved / normalized the same way.
    candle_seen: list[str] = []

    def candle_transport(url, payload, timeout):
        coin = str(payload["req"]["coin"])
        candle_seen.append(coin)
        return [{"coin": coin, "open": "1", "high": "1", "low": "1", "close": "1", "time": start_ms}]

    ccollector = hl.HyperliquidReadOnlyCollector(transport=candle_transport)
    ccollector.fetch_candles("kPEPE", interval="1d", start_ms=start_ms, end_ms=end_ms)
    ccollector.fetch_candles("btc", interval="1d", start_ms=start_ms, end_ms=end_ms)
    assert candle_seen == ["kPEPE", "BTC"]
