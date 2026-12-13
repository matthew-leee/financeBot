"""SPEC-W7-03 offline tests: Hyperliquid carry, TSMOM and shadow squeeze."""

from __future__ import annotations

import ast
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import src.venues.hl_offensive_engine as eng
import src.venues.hyperliquid_paper as hl

PROJECT_ROOT = Path(__file__).resolve().parents[2]
HL_SOURCE = PROJECT_ROOT / "src" / "venues" / "hyperliquid_paper.py"
ENGINE_SOURCE = PROJECT_ROOT / "src" / "venues" / "hl_offensive_engine.py"
START_MS = 1_700_000_000_000
HOUR_MS = 3_600_000


def _funding_points(count: int, rate: float = 0.0000125):
    return [
        hl.FundingHistoryPoint(
            coin="BTC",
            time_ms=START_MS + index * HOUR_MS,
            funding_rate=rate,
        )
        for index in range(count)
    ]


def _expected_ema(points, window_hours: int) -> float:
    end_ms = points[-1].time_ms
    selected = [
        point
        for point in points
        if point.time_ms >= end_ms - window_hours * HOUR_MS
    ]
    alpha = 2.0 / (window_hours + 1.0)
    value = selected[0].funding_rate
    for point in selected[1:]:
        value = alpha * point.funding_rate + (1.0 - alpha) * value
    return value * 24.0 * 365.0


def _carry_plan(**overrides):
    parameters = dict(
        coin="BTC",
        spot_pair="BTC/USDC",
        spot_price=100.0,
        perp_price=100.0,
        funding_ema_72h_apr=0.25,
        notional_usd=500.0,
        sleeve_capital_usd=1_000.0,
        leverage=2.0,
        margin_mode="isolated",
        maintenance_margin_rate=0.05,
        spread_bps=2.0,
    )
    parameters.update(overrides)
    return eng.plan_carry_entry(**parameters)


def _tsmom_plan(**overrides):
    parameters = dict(
        coin="BTC",
        sleeve_capital_usd=1_000.0,
        reference_price=100.0,
        spread_bps=2.0,
        atr_bps=50.0,
        r_20=0.1,
        r_60=0.2,
        sigma_ann=0.5,
        funding_apr=0.05,
    )
    parameters.update(overrides)
    return eng.plan_tsmom_entry(**parameters)


# ---------------------------------------------------------------------------
# fundingHistory collector + deterministic analytics
# ---------------------------------------------------------------------------


def test_funding_history_collector_uses_readonly_info_payload_and_parses():
    end_ms = START_MS + 24 * HOUR_MS
    records = [
        {
            "coin": "BTC",
            "time": START_MS + index * HOUR_MS,
            "fundingRate": "0.0000125",
            "premium": "0.000001",
        }
        for index in range(24)
    ]
    seen: list[tuple[str, dict, float]] = []

    def transport(url, payload, timeout):
        seen.append((url, dict(payload), timeout))
        return records

    collector = hl.HyperliquidReadOnlyCollector(transport=transport)
    points = collector.fetch_funding_history("btc", START_MS, end_ms)

    assert len(points) == 24
    assert seen == [
        (
            hl.HYPERLIQUID_INFO_URL,
            {
                "type": "fundingHistory",
                "coin": "BTC",
                "startTime": START_MS,
                "endTime": end_ms,
            },
            15.0,
        )
    ]
    assert points[0].coin == "BTC"
    assert points[0].funding_rate == pytest.approx(0.0000125)
    assert points[0].premium == pytest.approx(0.000001)
    assert points[0].funding_apr == pytest.approx(0.1095)
    assert points[0].timestamp == datetime.fromtimestamp(
        START_MS / 1000.0, tz=timezone.utc
    )
    assert points[-1].time_ms == START_MS + 23 * HOUR_MS

    empty = hl.HyperliquidReadOnlyCollector(transport=lambda *_: []).fetch_funding_history(
        "BTC", START_MS, end_ms
    )
    assert empty == ()
    wrapped = hl.fetch_funding_history(
        "BTC", START_MS, end_ms, transport=lambda *_: records
    )
    assert len(wrapped) == 24
    with pytest.raises(TypeError):
        hl.fetch_funding_history(
            "BTC",
            START_MS,
            end_ms,
            collector=hl.HyperliquidReadOnlyCollector(transport=lambda *_: []),
            transport=lambda *_: records,
        )

    with pytest.raises(ValueError):
        collector.fetch_funding_history("", START_MS, end_ms)
    with pytest.raises(ValueError):
        collector.fetch_funding_history("BTC", end_ms, end_ms)
    with pytest.raises(ValueError):
        collector.fetch_funding_history("BTC", "bad", end_ms)

    with pytest.raises(hl.HyperliquidPayloadError):
        hl.HyperliquidReadOnlyCollector(
            transport=lambda *_: {"not": "a list"}
        ).fetch_funding_history("BTC", START_MS, end_ms)
    with pytest.raises(hl.HyperliquidPayloadError):
        hl.HyperliquidReadOnlyCollector(
            transport=lambda *_: [
                {
                    "coin": "ETH",
                    "time": START_MS,
                    "fundingRate": 0.0001,
                }
            ]
        ).fetch_funding_history("BTC", START_MS, end_ms)
    duplicate = records + [records[0]]
    with pytest.raises(hl.HyperliquidPayloadError):
        hl.HyperliquidReadOnlyCollector(
            transport=lambda *_: duplicate
        ).fetch_funding_history("BTC", START_MS, end_ms)


def test_funding_ema_and_oi_zscore_math_and_fail_closed():
    points_24 = _funding_points(24, rate=0.000025)
    points_72 = _funding_points(72, rate=0.0000125)

    assert hl.funding_ema_24h_apr(points_24) == pytest.approx(
        _expected_ema(points_24, 24)
    )
    assert hl.funding_ema_72h_apr(points_72) == pytest.approx(
        _expected_ema(points_72, 72)
    )
    assert hl.funding_ema_24h_apr(points_24) == pytest.approx(0.219)
    assert hl.funding_ema_72h_apr(points_72) == pytest.approx(0.1095)

    assert hl.funding_ema_24h_apr(_funding_points(23)) is None
    assert hl.funding_ema_72h_apr(_funding_points(71)) is None
    assert hl.funding_ema_24h_apr([]) is None
    with pytest.raises(ValueError):
        hl.funding_ema_apr(points_24, 0)

    values = list(range(1, 15))
    mean = sum(values) / 14.0
    variance = sum((value - mean) ** 2 for value in values) / 14.0
    expected_z = (values[-1] - mean) / math.sqrt(variance)
    assert hl.oi_zscore_14d(values) == pytest.approx(expected_z)
    assert hl.oi_zscore_14d(values[:13]) is None
    assert hl.oi_zscore_14d([5.0] * 14) is None
    assert hl.oi_zscore_14d(
        [{"time_ms": START_MS + i * 86_400_000, "openInterest": value}
         for i, value in enumerate(values)]
    ) == pytest.approx(expected_z)
    with pytest.raises(ValueError):
        hl.oi_zscore_14d([-1.0] * 14)

    metrics = hl.funding_history_metrics(points_72, values)
    assert metrics.complete is True
    assert metrics.funding_ema_24h_apr == pytest.approx(
        _expected_ema(points_72, 24)
    )
    assert metrics.funding_ema_72h_apr == pytest.approx(0.1095)
    assert metrics.oi_zscore_14d == pytest.approx(expected_z)
    assert metrics.reasons == ()

    missing = hl.funding_history_metrics(_funding_points(10), values[:5])
    assert missing.complete is False
    assert missing.funding_ema_24h_apr is None
    assert missing.funding_ema_72h_apr is None
    assert missing.oi_zscore_14d is None
    assert "funding_history_insufficient_for_24h" in missing.reasons
    assert "open_interest_history_insufficient_for_14d" in missing.reasons


def test_funding_ema_tolerates_venue_timestamp_jitter():
    # Live Hyperliquid fundingHistory stamps drift by milliseconds per hour;
    # an exactly-hourly grader must not fail a 72h window by tens of ms.
    rate = 0.0000125

    def jittered(count: int):
        points = []
        for index in range(count):
            jitter_ms = ((index * 37) % 201) - 100
            points.append(
                hl.FundingHistoryPoint(
                    coin="BTC",
                    time_ms=START_MS + index * HOUR_MS + jitter_ms,
                    funding_rate=rate,
                )
            )
        return points

    points_80 = jittered(80)
    assert hl.funding_ema_24h_apr(points_80) == pytest.approx(rate * 8760.0)
    assert hl.funding_ema_72h_apr(points_80) == pytest.approx(rate * 8760.0)
    assert hl.funding_ema_72h_apr(jittered(72)) == pytest.approx(rate * 8760.0)
    # Clustered bursts must still fail closed (span check preserved).
    bursty = [
        hl.FundingHistoryPoint(
            coin="BTC",
            time_ms=START_MS + index * 60_000,
            funding_rate=rate,
        )
        for index in range(72)
    ]
    assert hl.funding_ema_72h_apr(bursty) is None
    assert hl.funding_ema_24h_apr(jittered(23)) is None
    assert hl.funding_ema_72h_apr(jittered(71)) is None


def test_native_spot_perp_universe_filter_and_oi_floor():
    contexts = {
        "BTC": {"markPx": "50000", "openInterest": "100000"},
        "ETH": {"markPx": "3000", "openInterest": "60000"},
        "SOL": {"markPx": "150", "openInterest": "1000000"},
        "HYPE": {"markPx": "30", "openInterest": "500000"},
        "DOGE": {"markPx": "0.2", "openInterest": "10000000"},
        "WIF": {"markPx": "2", "openInterest": "50000000"},
        "PEPE": {"markPx": "0.00001", "openInterest": "1000000000"},
        "BROKEN": {"markPx": "NaN", "openInterest": "1"},
    }
    spot_assets = {
        "BTC": {"pair": "BTC/USDC", "native": True},
        "ETH": {"pair": "ETH/USDC", "native": True},
        "SOL": {"pair": "SOL/USDC", "native": True},
        "HYPE": {"pair": "HYPE/USDC", "native": True},
        "DOGE": {"pair": "DOGE/USDC", "native": True},
        "WIF": {"pair": "WIF/USDC", "native": False},
    }

    entries = hl.select_spot_perp_universe(contexts, spot_assets)
    assert [entry.coin for entry in entries] == ["BTC", "ETH", "SOL", "HYPE"]
    assert all(entry.native is True for entry in entries)
    assert entries[0].perp_open_interest_usd == pytest.approx(5_000_000_000.0)
    assert entries[1].perp_open_interest_usd == pytest.approx(180_000_000.0)
    assert entries[2].perp_open_interest_usd == pytest.approx(150_000_000.0)
    assert entries[3].perp_open_interest_usd == pytest.approx(15_000_000.0)

    large = hl.select_spot_perp_universe(
        contexts, spot_assets, min_oi_usd=100_000_000.0
    )
    assert [entry.coin for entry in large] == ["BTC", "ETH", "SOL"]

    wrapper = hl.select_spot_perp_universe(
        {"PEPE": {"markPx": "0.00001", "openInterest": "1000000000000"}},
        {"PEPE": {"pair": "PEPE/USDC", "native": True}},
    )
    assert [entry.coin for entry in wrapper] == ["PEPE"]
    assert wrapper[0].perp_open_interest_usd == pytest.approx(10_000_000.0)
    canonical_wrapper = hl.select_spot_perp_universe(
        {"PURR": {"markPx": "0.2", "openInterest": "50000000"}},
        {"PURR": {"name": "PURR/USDC", "canonical": True}},
    )
    assert [entry.coin for entry in canonical_wrapper] == ["PURR"]

    assert hl.select_spot_perp_universe(contexts, {}) == ()
    assert [
        entry.coin
        for entry in hl.select_spot_perp_universe(contexts, ["BTC", "ETH"])
    ] == ["BTC", "ETH"]
    assert [
        entry.coin
        for entry in hl.select_spot_perp_universe(
            contexts, [{"name": "BTC/USDC", "native": True}]
        )
    ] == ["BTC"]
    assert [
        entry.coin
        for entry in hl.select_spot_perp_universe(
            contexts,
            {
                "universe": [
                    {"name": "BTC/USDC", "native": True},
                    {"name": "ETH/USDC", "native": True},
                ]
            },
        )
    ] == ["BTC", "ETH"]
    assert "WIF" not in {
        entry.coin
        for entry in hl.select_spot_perp_universe(contexts, spot_assets)
    }
    with pytest.raises(ValueError):
        hl.select_spot_perp_universe(contexts, spot_assets, min_oi_usd=-1.0)


def test_verified_fee_schedule_and_rd10_baseline_interest_decomposition():
    assert hl.HYPERLIQUID_SPOT_MAKER_FEE_BPS == 4.0
    assert hl.HYPERLIQUID_SPOT_TAKER_FEE_BPS == 7.0
    assert hl.HYPERLIQUID_PERP_MAKER_FEE_BPS == 1.5
    assert hl.HYPERLIQUID_PERP_TAKER_FEE_BPS == 4.5
    assert hl.HYPERLIQUID_GAS_COST_USD == 0.0
    assert hl.HYPERLIQUID_BASELINE_FUNDING_RATE_HOURLY == pytest.approx(
        0.0000125
    )
    assert hl.HYPERLIQUID_BASELINE_INTEREST_APR == 0.1095

    decomposition = hl.decompose_carry_apr(0.25, fee_drag_apr=0.02)
    assert decomposition.funding_apr == pytest.approx(0.25)
    assert decomposition.baseline_interest_apr == 0.1095
    assert decomposition.excess_over_baseline_apr == pytest.approx(0.1405)
    assert decomposition.fee_drag_apr == pytest.approx(0.02)
    assert decomposition.net_carry_apr == pytest.approx(0.23)
    with pytest.raises(ValueError):
        hl.decompose_carry_apr(float("nan"))


# ---------------------------------------------------------------------------
# Sleeve 2A - spot+perp carry
# ---------------------------------------------------------------------------


def test_carry_entry_gate_fees_baseline_and_fail_closed_bounds():
    plan = _carry_plan()
    assert plan.authorized is True
    assert plan.reasons == ()
    assert plan.coin == "BTC"
    assert plan.spot_pair == "BTC/USDC"
    assert plan.spot_qty == pytest.approx(5.0)
    assert plan.perp_qty == pytest.approx(-5.0)
    assert plan.round_trip_fee_bps == pytest.approx(11.0)
    assert plan.round_trip_spread_bps == pytest.approx(4.0)
    assert plan.expected_7d_funding_usd == pytest.approx(
        500.0 * 0.25 * 7.0 / 365.0
    )
    assert plan.expected_7d_carry_usd == pytest.approx(
        500.0 * 0.25 * 7.0 / 365.0 - 500.0 * 15.0 / 1e4
    )
    assert plan.expected_7d_carry_pct == pytest.approx(
        plan.expected_7d_carry_usd / 500.0
    )
    assert plan.expected_7d_carry_pct > 0.0015
    assert plan.margin_required_usd == pytest.approx(750.0)
    assert plan.liquidation_price == pytest.approx(100.0 * 1.5 / 1.05)
    assert plan.liquidation_buffer_pct == pytest.approx((100.0 * 1.5 / 1.05 - 100.0) / 100.0)
    assert plan.baseline_interest_apr == 0.1095
    assert plan.excess_over_baseline_apr == pytest.approx(0.1405)
    assert plan.baseline_interest_7d_usd == pytest.approx(1.05)
    assert plan.excess_carry_7d_usd == pytest.approx(
        plan.expected_7d_carry_usd - 1.05
    )

    low_funding = _carry_plan(funding_ema_72h_apr=0.139)
    assert low_funding.authorized is False
    assert "funding_below_entry_hurdle" in low_funding.reasons
    # The funding gate itself is inclusive at exactly 14%.  The default
    # 15 bps round-trip cost over seven days would make 14% fail the separate
    # net-carry gate, so isolate the funding threshold with zero costs.
    assert _carry_plan(
        funding_ema_72h_apr=0.14,
        spot_maker_fee_bps=0.0,
        perp_maker_fee_bps=0.0,
        spread_bps=0.0,
    ).authorized is True

    wide_spread = _carry_plan(spread_bps=50.0)
    assert wide_spread.expected_7d_carry_pct <= 0.0015
    assert "net_carry_below_hurdle" in wide_spread.reasons

    assert "cross_margin_forbidden" in _carry_plan(
        margin_mode="cross"
    ).reasons
    for leverage in (1.99, 2.51):
        assert "leverage_out_of_bounds" in _carry_plan(
            leverage=leverage
        ).reasons

    exactly_25 = _carry_plan(leverage=2.5, maintenance_margin_rate=0.12)
    assert exactly_25.liquidation_buffer_pct == pytest.approx(0.25)
    assert exactly_25.authorized is True
    below_25 = _carry_plan(leverage=2.5, maintenance_margin_rate=0.13)
    assert below_25.liquidation_buffer_pct < 0.25
    assert "liquidation_buffer_below_min" in below_25.reasons

    assert "capital_exceeds_sleeve" in _carry_plan(
        sleeve_capital_usd=700.0
    ).reasons
    assert "spot_pair_mismatch" in _carry_plan(
        spot_pair="ETH/USDC"
    ).reasons
    outside = _carry_plan(coin="DOGE", spot_pair="DOGE/USDC")
    assert outside.authorized is False
    assert "coin_outside_carry_universe" in outside.reasons
    assert _carry_plan(
        coin="DOGE",
        spot_pair="DOGE/USDC",
        allowed_coins=("BTC", "ETH", "SOL", "HYPE", "DOGE"),
    ).authorized is True
    with pytest.raises(ValueError):
        _carry_plan(spot_price=0.0)


def test_carry_isolated_buffer_15pct_auto_rebalance_and_shortfall_close():
    plan = _carry_plan()

    healthy = eng.check_carry_collateral(
        plan,
        mark_price=120.0,
        current_margin_usd=250.0,
        available_cash_usd=100.0,
    )
    liq_px = 100.0 * 1.5 / 1.05
    assert healthy.current_buffer_pct == pytest.approx((liq_px - 120.0) / 120.0)
    assert healthy.current_buffer_pct > 0.15
    assert healthy.rebalance_required is False
    assert healthy.action == "none"
    assert healthy.top_up_usd == pytest.approx(0.0)
    assert healthy.new_margin_usd == pytest.approx(250.0)

    trigger = eng.check_carry_collateral(
        plan,
        mark_price=130.0,
        current_margin_usd=250.0,
        available_cash_usd=150.0,
    )
    assert trigger.current_buffer_pct == pytest.approx((liq_px - 130.0) / 130.0)
    assert trigger.current_buffer_pct <= 0.15
    assert trigger.rebalance_required is True
    assert trigger.action == "top_up"
    assert trigger.can_fund is True
    assert trigger.top_up_usd == pytest.approx(103.125)
    assert trigger.new_margin_usd == pytest.approx(353.125)
    assert trigger.target_buffer_pct == 0.25

    shortfall = eng.check_carry_collateral(
        plan,
        mark_price=130.0,
        current_margin_usd=250.0,
        available_cash_usd=50.0,
    )
    assert shortfall.rebalance_required is True
    assert shortfall.can_fund is False
    assert shortfall.action == "close"
    assert "insufficient_collateral" in shortfall.reasons

    liquidated = eng.check_carry_collateral(
        plan,
        mark_price=145.0,
        current_margin_usd=250.0,
        available_cash_usd=100.0,
    )
    assert liquidated.action == "close"
    assert "liquidation_price_reached" in liquidated.reasons

    with pytest.raises(ValueError):
        eng.check_carry_collateral(
            plan,
            mark_price=130.0,
            current_margin_usd=250.0,
            available_cash_usd=100.0,
            trigger_pct=0.30,
            target_pct=0.25,
        )


def test_carry_hourly_funding_and_24h_ema_exit_hysteresis():
    plan = _carry_plan()
    ticks = [
        {
            "spot_price": 100.0,
            "mark_price": 100.0,
            "funding_hourly": 0.00005,
            "funding_ema_24h_apr": 0.04,
            "hours_per_bar": 1.0,
        }
        for _ in range(30)
    ]
    result = eng.simulate_spot_perp_carry(
        plan, hourly_ticks=ticks, equity_usd=1_000.0
    )

    assert result.entered is True
    assert result.entry_hour == 0
    assert result.exit_hour == 23
    assert result.hours_held == 24
    assert result.exit_reason == "funding_ema_below_5pct_24h"
    assert result.funding_usd == pytest.approx(24 * 5.0 * 100.0 * 0.00005)
    assert result.fees_usd == pytest.approx(0.55)
    assert result.gross_pnl_usd == pytest.approx(0.0)
    assert result.net_pnl_usd == pytest.approx(0.05)
    assert result.final_equity_usd == pytest.approx(1_000.05)
    assert result.baseline_interest_usd == pytest.approx(0.15)
    assert result.excess_over_baseline_usd == pytest.approx(0.45)
    assert result.liquidated is False
    # The isolated entry fee is paid immediately, so the mark-to-market
    # equity curve starts just below the pre-trade cash balance.
    assert 0.0 < result.max_drawdown_pct < 0.0003

    # A single high EMA hour resets the 24h streak: the replay runs to the end.
    reset_ticks = [
        {
            "spot_price": 100.0,
            "mark_price": 100.0,
            "funding_hourly": 0.00005,
            "funding_ema_24h_apr": 0.04 if index != 10 else 0.20,
            "hours_per_bar": 1.0,
        }
        for index in range(30)
    ]
    reset = eng.simulate_spot_perp_carry(
        plan, hourly_ticks=reset_ticks, equity_usd=1_000.0
    )
    assert reset.exit_reason == "end_of_replay"
    assert reset.exit_hour == 29


def test_carry_six_negative_funding_hours_and_isolated_liquidation():
    plan = _carry_plan()
    negative_ticks = [
        {
            "spot_price": 100.0,
            "mark_price": 100.0,
            "funding_hourly": -0.00005,
            "funding_ema_24h_apr": 0.20,
            "hours_per_bar": 1.0,
        }
        for _ in range(8)
    ]
    negative = eng.simulate_spot_perp_carry(
        plan, hourly_ticks=negative_ticks, equity_usd=1_000.0
    )
    assert negative.exit_hour == 5
    assert negative.exit_reason == "six_consecutive_negative_funding_hours"
    assert negative.funding_usd == pytest.approx(-0.15)
    assert negative.fees_usd == pytest.approx(0.55)
    assert negative.net_pnl_usd == pytest.approx(-0.70)

    liquidation_ticks = [
        {
            "spot_price": 100.0,
            "mark_price": 100.0,
            "funding_hourly": 0.00005,
            "funding_ema_24h_apr": 0.20,
            "hours_per_bar": 1.0,
        },
        {
            "spot_price": 100.0,
            "mark_price": 146.0,
            "funding_hourly": 0.00005,
            "funding_ema_24h_apr": 0.20,
            "hours_per_bar": 1.0,
        },
    ]
    liquidated = eng.simulate_spot_perp_carry(
        plan, hourly_ticks=liquidation_ticks, equity_usd=1_000.0
    )
    liq_px = 100.0 * 1.5 / 1.05
    qty = 5.0
    liq_gross = -qty * (146.0 - 100.0)
    liq_fees = 500.0 * 5.5 / 1e4 + 500.0 * 7.0 / 1e4 + (qty * 146.0) * 4.5 / 1e4
    liq_funding = 5.0 * 100.0 * 0.00005 + 5.0 * 146.0 * 0.00005
    assert liquidated.liquidated is True
    assert liquidated.liquidation_price == pytest.approx(liq_px)
    assert liquidated.exit_reason == "liquidation"
    assert liquidated.exit_perp_price == pytest.approx(146.0)
    assert liquidated.gross_pnl_usd == pytest.approx(liq_gross)
    # The liquidation tick still accrues funding on its observed mark.
    assert liquidated.funding_usd == pytest.approx(liq_funding)
    assert liquidated.fees_usd == pytest.approx(liq_fees)
    assert liquidated.net_pnl_usd == pytest.approx(liq_gross + liq_funding - liq_fees)

    empty = eng.simulate_spot_perp_carry(
        plan, hourly_ticks=[], equity_usd=1_000.0
    )
    assert empty.entry_hour is None
    assert empty.exit_hour is None
    assert empty.hours_held == 0
    assert empty.fees_usd == pytest.approx(0.55)
    assert empty.net_pnl_usd == pytest.approx(-0.55)

    unauthorized = _carry_plan(funding_ema_72h_apr=0.10)
    with pytest.raises(ValueError):
        eng.simulate_spot_perp_carry(
            unauthorized, hourly_ticks=[], equity_usd=1_000.0
        )


# ---------------------------------------------------------------------------
# Sleeve 2B - carry-aligned TSMOM
# ---------------------------------------------------------------------------


def test_tsmom_universe_base_four_and_replay_gated_top8_expansion():
    contexts = {
        "BTC": {"markPx": "50000", "openInterest": "20000"},
        "ETH": {"markPx": "3000", "openInterest": "200000"},
        "SOL": {"markPx": "150", "openInterest": "2000000"},
        "HYPE": {"markPx": "30", "openInterest": "3000000"},
        "DOGE": {"markPx": "0.2", "openInterest": "300000000"},
        "WIF": {"markPx": "2", "openInterest": "20000000"},
        "PEPE": {"markPx": "0.00001", "openInterest": "1000000000"},
        "ARB": {"markPx": "1", "openInterest": "30000000"},
        "OP": {"markPx": "2", "openInterest": "20000000"},
        "BROKEN": {"markPx": "NaN", "openInterest": "1"},
    }
    base = eng.select_tsmom_universe(contexts)
    assert [entry.coin for entry in base] == ["BTC", "ETH", "SOL", "HYPE"]
    assert all(entry.base_universe is True for entry in base)

    replay = {
        "BTC": 0.50,
        "ETH": 0.40,
        "SOL": 0.30,
        "HYPE": 0.20,
        "DOGE": 0.80,
        "WIF": 0.10,
        "PEPE": 1.50,
        "ARB": 0.90,
        "OP": 0.95,
    }
    expanded = eng.select_tsmom_universe(contexts, replay)
    coins = [entry.coin for entry in expanded]
    assert coins[:4] == ["BTC", "ETH", "SOL", "HYPE"]
    assert "DOGE" in coins
    assert "ARB" in coins
    assert "OP" in coins
    assert "WIF" not in coins
    assert "PEPE" not in coins
    assert all(entry.base_universe is False for entry in expanded[4:])
    assert len(expanded) <= 8

    capped = eng.select_tsmom_universe(contexts, replay, max_total=5)
    assert len(capped) == 5
    assert capped[4].coin == "DOGE"

    low_oi = {
        "BTC": {"markPx": "50000", "openInterest": "20000"},
        "DOGE": {"markPx": "0.2", "openInterest": "100000"},
    }
    assert eng.select_tsmom_universe(low_oi, {"BTC": 0.1, "DOGE": 9.0}) == (
        eng.TsmomUniverseEntry(
            coin="BTC",
            mark_price=50_000.0,
            open_interest_usd=1_000_000_000.0,
            base_universe=True,
            replay_sharpe=0.1,
        ),
    )


def test_tsmom_signal_vol_sizing_and_missing_inputs_fail_flat():
    up = eng.tsmom_signal(0.10, 0.20, 0.50)
    assert up.valid is True
    assert up.direction == 1
    assert up.raw_score == pytest.approx(0.15)
    assert up.notional_multiplier == pytest.approx(0.80)

    down = eng.tsmom_signal(-0.10, -0.20, 0.20)
    assert down.direction == -1
    assert down.notional_multiplier == pytest.approx(2.0)

    flat = eng.tsmom_signal(0.10, -0.10, 0.50)
    assert flat.valid is True
    assert flat.direction == 0
    assert flat.reasons == ("flat_signal",)

    for r_20, r_60, sigma in (
        (None, 0.2, 0.5),
        (0.1, None, 0.5),
        (0.1, 0.2, None),
        (0.1, 0.2, 0.0),
        (0.1, 0.2, -0.1),
        ("bad", 0.2, 0.5),
    ):
        invalid = eng.tsmom_signal(r_20, r_60, sigma)
        assert invalid.valid is False
        assert invalid.direction == 0
        assert invalid.notional_multiplier == 0.0
        assert invalid.reasons


def test_tsmom_entry_sizing_risk_cap_isolated_margin_and_concurrency():
    plan = _tsmom_plan()
    assert plan.authorized is True
    assert plan.reasons == ()
    assert plan.direction == 1
    assert plan.vol_multiplier == pytest.approx(0.80)
    assert plan.crowding_multiplier == pytest.approx(1.0)
    assert plan.notional_usd == pytest.approx(800.0)
    assert plan.leverage == pytest.approx(1.0)
    assert plan.margin_mode == "isolated"
    assert plan.margin_required_usd == pytest.approx(800.0)
    assert plan.risk_usd == pytest.approx(12.0)
    assert plan.risk_pct == pytest.approx(0.012)
    assert plan.risk_capped is False
    assert plan.entry_limit_price == pytest.approx(99.99)
    assert plan.stop_distance_pct == pytest.approx(0.015)
    assert plan.stop_price == pytest.approx(99.99 * 0.985)
    assert plan.entry_fill_mode == "trade_through_maker"
    assert plan.exit_fill_mode == "taker"

    capped = _tsmom_plan(atr_bps=100.0)
    assert capped.risk_capped is True
    assert capped.notional_usd == pytest.approx(20.0 / 0.03)
    assert capped.risk_usd == pytest.approx(20.0)
    assert capped.risk_pct == pytest.approx(0.02)

    levered = _tsmom_plan(sigma_ann=0.20, atr_bps=50.0)
    assert levered.notional_usd == pytest.approx(1_333.3333333333333)
    assert levered.leverage == pytest.approx(1.3333333333333333)
    assert levered.margin_required_usd == pytest.approx(1_000.0)
    assert levered.risk_usd == pytest.approx(20.0)

    blocked = _tsmom_plan(open_positions=3)
    assert blocked.authorized is False
    assert "max_concurrent_positions" in blocked.reasons
    assert "cross_margin_forbidden" in _tsmom_plan(
        margin_mode="cross"
    ).reasons
    assert "atr_non_positive" in _tsmom_plan(atr_bps=0.0).reasons
    assert "stop_distance_above_price" in _tsmom_plan(atr_bps=4_000.0).reasons

    outside = _tsmom_plan(coin="DOGE")
    assert outside.authorized is False
    assert "coin_outside_tsmom_universe" in outside.reasons
    expanded = _tsmom_plan(
        coin="DOGE",
        allowed_coins=("BTC", "ETH", "SOL", "HYPE", "DOGE"),
    )
    assert expanded.authorized is True
    with pytest.raises(ValueError):
        _tsmom_plan(open_positions=-1)


def test_tsmom_anti_crowding_blocks_over_30pct_paid_funding():
    long_pays = _tsmom_plan(funding_apr=0.31)
    assert long_pays.authorized is False
    assert "paying_funding_above_30pct_apr" in long_pays.reasons

    long_allowed = _tsmom_plan(funding_apr=0.30)
    assert long_allowed.authorized is True

    long_receives = _tsmom_plan(funding_apr=-0.31)
    assert long_receives.authorized is True

    short_pays = _tsmom_plan(
        funding_apr=-0.31, r_20=-0.1, r_60=-0.2
    )
    assert short_pays.direction == -1
    assert short_pays.authorized is False
    assert "paying_funding_above_30pct_apr" in short_pays.reasons

    short_receives = _tsmom_plan(
        funding_apr=0.31, r_20=-0.1, r_60=-0.2
    )
    assert short_receives.direction == -1
    assert short_receives.authorized is True


def test_tsmom_gpr_oi_and_system1_crowding_veto_and_modulation():
    gpr_veto = _tsmom_plan(gpr_shock_z=2.1)
    assert gpr_veto.authorized is False
    assert "gpr_shock_veto" in gpr_veto.reasons

    gpr_modulated = _tsmom_plan(gpr_shock_z=1.5)
    assert gpr_modulated.authorized is True
    assert gpr_modulated.crowding_multiplier == pytest.approx(0.5)
    assert gpr_modulated.notional_usd == pytest.approx(400.0)
    assert "gpr_shock_modulation" in eng.evaluate_crowding(
        1, 0.05, gpr_shock_z=1.5
    ).reasons

    oi_veto = _tsmom_plan(oi_zscore_14d=3.0)
    assert oi_veto.authorized is False
    assert "oi_zscore_crowding_veto" in oi_veto.reasons
    oi_modulated = _tsmom_plan(oi_zscore_14d=2.2)
    assert oi_modulated.authorized is True
    assert oi_modulated.crowding_multiplier == pytest.approx(0.5)

    squeeze_up_short = _tsmom_plan(
        r_20=-0.1, r_60=-0.2, crypto_crowding_regime="squeeze_up"
    )
    assert squeeze_up_short.authorized is False
    assert "system1_squeeze_up_veto_short" in squeeze_up_short.reasons
    squeeze_up_long = _tsmom_plan(crypto_crowding_regime="squeeze_up")
    assert squeeze_up_long.authorized is True
    assert squeeze_up_long.crowding_multiplier == pytest.approx(0.5)

    squeeze_down_long = _tsmom_plan(crypto_crowding_regime="squeeze_down")
    assert squeeze_down_long.authorized is False
    assert "system1_squeeze_down_veto_long" in squeeze_down_long.reasons
    squeeze_down_short = _tsmom_plan(
        r_20=-0.1, r_60=-0.2, crypto_crowding_regime="squeeze_down"
    )
    assert squeeze_down_short.authorized is True
    assert squeeze_down_short.crowding_multiplier == pytest.approx(0.5)

    abstain = eng.evaluate_crowding(
        1, 0.05, crypto_crowding_regime="abstain"
    )
    assert abstain.allowed is True
    assert abstain.size_multiplier == pytest.approx(1.0)

    class _Verdict:
        decision = "squeeze_up"

    assert eng.evaluate_crowding(
        -1, 0.05, crypto_crowding_regime=_Verdict()
    ).allowed is False
    assert eng.evaluate_crowding(
        1, 0.05, crypto_crowding_regime={"decision": "squeeze_up"}
    ).allowed is True
    unknown = eng.evaluate_crowding(
        1, 0.05, crypto_crowding_regime="not-a-regime"
    )
    assert unknown.allowed is False
    assert "system1_regime_unknown" in unknown.reasons
    combined = eng.evaluate_crowding(
        1, 0.05, gpr_shock_z=1.2, oi_zscore_14d=2.5,
        crypto_crowding_regime="squeeze_up",
    )
    assert combined.allowed is True
    assert combined.size_multiplier == pytest.approx(0.125)


def test_tsmom_trade_through_maker_entries_never_fill_at_mid():
    long_limit = 100.0
    assert (
        eng.maker_limit_fill(
            side="LONG",
            limit_price=long_limit,
            next_book={"mid_price": 99.5, "bids": [[99.0, 1.0]], "asks": [[101.0, 1.0]]},
        )
        is False
    )
    assert (
        eng.maker_limit_fill(
            side="LONG",
            limit_price=long_limit,
            next_book={"trade_price": 99.99, "mid_price": 100.0},
        )
        is True
    )
    assert (
        eng.maker_limit_fill(
            side="LONG",
            limit_price=long_limit,
            next_book={"asks": [[100.0, 1.0]], "mid_price": 100.0},
        )
        is False
    )
    assert (
        eng.maker_limit_fill(
            side="LONG",
            limit_price=long_limit,
            next_book={"asks": [[99.99, 1.0]], "mid_price": 100.0},
        )
        is True
    )
    assert (
        eng.maker_limit_fill(
            side="LONG",
            limit_price=long_limit,
            next_bar={"high": 101.0, "low": 100.0},
        )
        is False
    )
    assert (
        eng.maker_limit_fill(
            side="LONG",
            limit_price=long_limit,
            next_bar={"high": 101.0, "low": 99.99},
        )
        is True
    )

    short_limit = 100.0
    assert (
        eng.maker_limit_fill(
            side="SHORT",
            limit_price=short_limit,
            next_book={"mid_price": 100.5, "bids": [[99.0, 1.0]], "asks": [[101.0, 1.0]]},
        )
        is False
    )
    assert (
        eng.maker_limit_fill(
            side="SHORT",
            limit_price=short_limit,
            next_book={"trade_price": 100.01},
        )
        is True
    )
    assert (
        eng.maker_limit_fill(
            side="SHORT",
            limit_price=short_limit,
            next_book={"bids": [[100.0, 1.0]]},
        )
        is False
    )
    assert (
        eng.maker_limit_fill(
            side="SHORT",
            limit_price=short_limit,
            next_book={"bids": [[100.01, 1.0]]},
        )
        is True
    )
    assert (
        eng.maker_limit_fill(
            side="SHORT",
            limit_price=short_limit,
            next_bar={"high": 100.0, "low": 99.0},
        )
        is False
    )
    with pytest.raises(ValueError):
        eng.maker_limit_fill(side="FLAT", limit_price=100.0)


def test_tsmom_three_atr_hard_stop_is_always_taker_costed():
    plan = _tsmom_plan(sigma_ann=2.0, atr_bps=100.0)
    assert plan.notional_usd == pytest.approx(200.0)
    bars = [
        {
            "high": 101.0,
            "low": 99.9,
            "close": 100.0,
            "funding_hourly": 0.0,
            "hours_per_bar": 24.0,
        },
        {
            "high": 100.0,
            "low": 90.0,
            "close": 92.0,
            "funding_hourly": 0.0,
            "hours_per_bar": 24.0,
        },
    ]
    result = eng.simulate_tsmom(plan, bars=bars, equity_usd=1_000.0)

    assert result.entered is True
    assert result.stop_triggered is True
    assert result.entry_index == 0
    assert result.exit_index == 1
    assert result.entry_price == pytest.approx(99.99)
    assert result.exit_price == pytest.approx(plan.stop_price)
    assert result.exit_fill_mode == "taker"
    assert result.entry_fill_mode == "trade_through_maker"
    assert result.exit_reason == "three_atr_hard_stop"
    assert result.exit_cost_bps == pytest.approx(106.5)
    assert result.exit_cost_bps == pytest.approx(
        eng.stop_exit_cost_bps(
            spread_bps=2.0,
            atr_bps=100.0,
            taker_fee_bps=4.5,
        )
    )
    assert result.exit_cost_bps != pytest.approx(1.5)
    quantity = 200.0 / 99.99
    assert result.quantity == pytest.approx(quantity)
    assert result.gross_pnl_usd == pytest.approx(-6.0)
    assert result.slippage_usd == pytest.approx(
        quantity * plan.stop_price * (2.0 + 100.0) / 1e4
    )
    assert result.exit_fee_usd == pytest.approx(
        quantity * plan.stop_price * 4.5 / 1e4
    )
    assert result.entry_fee_usd == pytest.approx(200.0 * 1.5 / 1e4)
    assert result.fees_usd == pytest.approx(
        result.entry_fee_usd + result.exit_fee_usd + result.slippage_usd
    )
    assert result.fees_usd > result.entry_fee_usd * 2.0
    assert result.net_pnl_usd == pytest.approx(
        result.gross_pnl_usd - result.fees_usd
    )

    # A maker-priced stop would materially understate the loss.
    maker_only = quantity * plan.stop_price * 1.5 / 1e4
    assert result.exit_fee_usd > maker_only
    assert result.slippage_usd > 0.0

    no_fill = eng.simulate_tsmom(
        plan,
        bars=[
            {
                "high": 110.0,
                "low": 105.0,
                "close": 108.0,
                "funding_hourly": 0.0,
                "hours_per_bar": 24.0,
            }
        ],
        equity_usd=1_000.0,
    )
    assert no_fill.entered is False
    assert no_fill.exit_reason == "no_fill"
    assert no_fill.final_equity_usd == pytest.approx(1_000.0)

    normal = eng.simulate_tsmom(
        plan,
        bars=[
            {
                "high": 101.0,
                "low": 99.9,
                "close": 100.0,
                "funding_hourly": 0.0,
                "hours_per_bar": 24.0,
            },
            {
                "high": 105.0,
                "low": 99.0,
                "close": 104.0,
                "funding_hourly": 0.0,
                "hours_per_bar": 24.0,
            },
        ],
        equity_usd=1_000.0,
    )
    assert normal.stop_triggered is False
    assert normal.exit_fill_mode == "maker"
    assert normal.exit_cost_bps == pytest.approx(1.5)
    assert normal.exit_reason == "end_of_replay"

    with pytest.raises(ValueError):
        eng.simulate_tsmom(
            _tsmom_plan(funding_apr=0.31), bars=bars, equity_usd=1_000.0
        )


# ---------------------------------------------------------------------------
# Sleeve 2C - shadow-only alt carry
# ---------------------------------------------------------------------------


def test_sleeve_2c_is_permanently_shadow_locked_and_capped_at_1_25x():
    config = eng.ShadowAltCarryConfig()
    assert config.sleeve == "2C"
    assert config.live_eligible is False
    assert config.live_weight == 0.0
    assert config.margin_mode == "isolated"
    assert config.max_leverage == 1.25
    assert eng.SLEEVE_2C_LIVE_WEIGHT == 0.0

    assert eng.ShadowAltCarryConfig(max_leverage=1.25).max_leverage == 1.25
    for kwargs in (
        {"live_eligible": True},
        {"live_weight": 0.10},
        {"live_weight": -0.01},
        {"margin_mode": "cross"},
        {"max_leverage": 1.26},
        {"sleeve": "2B"},
    ):
        with pytest.raises(ValueError):
            eng.ShadowAltCarryConfig(**kwargs)

    shadow = eng.plan_shadow_alt_carry(
        coin="DOGE", notional_usd=100.0, leverage=1.25
    )
    assert shadow.authorized is True
    assert shadow.live_eligible is False
    assert shadow.live_weight == 0.0
    assert shadow.margin_required_usd == pytest.approx(80.0)
    assert eng.plan_shadow_alt_carry(
        coin="DOGE", notional_usd=100.0, leverage=1.26
    ).authorized is False
    assert "leverage_above_1_25x" in eng.plan_shadow_alt_carry(
        coin="DOGE", notional_usd=100.0, leverage=1.26
    ).reasons
    assert "cross_margin_forbidden" in eng.plan_shadow_alt_carry(
        coin="DOGE", notional_usd=100.0, leverage=1.0, margin_mode="cross"
    ).reasons


def test_sleeve_2c_shadow_graduation_requires_30_episodes_and_stays_zero_weight():
    def episode(index: int, **overrides):
        parameters = dict(
            episode_id=f"ep-{index:03d}",
            coin="DOGE",
            worst_stop_multiple=1.20,
            max_drawdown_pct=0.08,
            net_pnl_usd=5.0,
            squeeze_label="alt_short_squeeze",
        )
        parameters.update(overrides)
        return eng.ShadowCarryEpisode(**parameters)

    too_few = eng.shadow_graduation_check(
        [episode(index) for index in range(29)], ci_low_usd=1.0
    )
    assert too_few.criteria_met is False
    assert "episode_count_below_30" in too_few.reasons
    assert too_few.live_eligible is False
    assert too_few.live_weight == 0.0

    bad_worst = eng.shadow_graduation_check(
        [episode(index, worst_stop_multiple=1.5) for index in range(30)],
        ci_low_usd=1.0,
    )
    assert bad_worst.criteria_met is False
    assert "worst_episode_at_or_above_1_5x_stop" in bad_worst.reasons

    bad_dd = eng.shadow_graduation_check(
        [episode(index, max_drawdown_pct=0.12) for index in range(30)],
        ci_low_usd=1.0,
    )
    assert bad_dd.criteria_met is False
    assert "max_drawdown_at_or_above_12pct" in bad_dd.reasons

    bad_ci = eng.shadow_graduation_check(
        [episode(index) for index in range(30)], ci_low_usd=0.0
    )
    assert bad_ci.criteria_met is False
    assert "ci_low_not_positive" in bad_ci.reasons

    passing = eng.shadow_graduation_check(
        [episode(index) for index in range(30)], ci_low_usd=2.0
    )
    assert passing.criteria_met is True
    assert passing.eligible_for_live_proposal is True
    assert passing.live_eligible is False
    assert passing.live_weight == 0.0
    assert passing.wave7_locked is True
    assert passing.reasons == ()

    mapped = eng.shadow_graduation_check(
        [
            {
                "episode_id": f"map-{index:03d}",
                "coin": "DOGE",
                "worst_stop_multiple": 1.1,
                "max_drawdown_pct": 0.05,
                "net_pnl_usd": 1.0,
            }
            for index in range(30)
        ],
        ci_low_usd=1.0,
    )
    assert mapped.criteria_met is True
    assert mapped.live_weight == 0.0

    with pytest.raises(TypeError):
        eng.shadow_graduation_check([object()])  # type: ignore[list-item]


# ---------------------------------------------------------------------------
# SQLite tournament state + engine orchestration
# ---------------------------------------------------------------------------


def test_sqlite_state_persists_positions_telemetry_and_shadow_episodes(tmp_path):
    db_path = tmp_path / "hl_paper.db"
    started = datetime(2026, 1, 1, tzinfo=timezone.utc)
    store = eng.HlOffensiveStateStore(db_path)
    assert store.schema_version() == eng.HL_OFFENSIVE_SCHEMA_VERSION

    store.record_sleeve_state(
        sleeve="2A",
        capital_usd=500.0,
        live_eligible=True,
        live_weight=0.5,
        realized_pnl_usd=3.0,
        fees_usd=0.5,
        funding_usd=4.0,
        round_trips=1,
        updated_at=started,
    )
    store.record_sleeve_state(
        sleeve="2C",
        capital_usd=0.0,
        live_eligible=False,
        live_weight=0.0,
        updated_at=started,
    )
    store.record_position(
        position_id="2a-open",
        sleeve="2A",
        coin="BTC",
        side="LONG",
        status="OPEN",
        live_eligible=True,
        entry_ts=started,
        entry_price=100.0,
        quantity=5.0,
        notional_usd=500.0,
        leverage=2.0,
        margin_mode="isolated",
        entry_fee_bps=4.0,
        meta={"pair": "BTC/USDC"},
    )
    store.record_position(
        position_id="2b-closed",
        sleeve="2B",
        coin="ETH",
        side="SHORT",
        status="CLOSED",
        live_eligible=True,
        entry_ts=started,
        exit_ts=started + timedelta(hours=6),
        entry_price=3_000.0,
        exit_price=2_900.0,
        quantity=0.2,
        notional_usd=600.0,
        leverage=1.0,
        margin_mode="isolated",
        entry_fee_bps=1.5,
        exit_fee_bps=4.5,
        fee_usd=0.36,
        funding_usd=0.10,
        gross_pnl_usd=20.0,
        net_pnl_usd=19.74,
        exit_reason="three_atr_hard_stop",
    )
    store.record_equity_point(
        sleeve="2A",
        equity_usd=503.0,
        ts=started,
        realized_pnl_usd=3.0,
        drawdown_pct=0.0,
    )
    store.record_telemetry(
        sleeve="2A",
        metric="baseline_interest_apr",
        value=hl.HYPERLIQUID_BASELINE_INTEREST_APR,
        ts=started,
        meta={"source": "verified"},
    )
    store.record_shadow_episode(
        eng.ShadowCarryEpisode(
            episode_id="squeeze-001",
            coin="DOGE",
            worst_stop_multiple=1.1,
            max_drawdown_pct=0.05,
            net_pnl_usd=2.5,
            squeeze_label="alt_short_squeeze",
            ci_low_usd=0.5,
            entry_ts=started,
            exit_ts=started + timedelta(hours=1),
        )
    )

    snapshot = store.tournament_snapshot()
    assert snapshot["schema_version"] == eng.HL_OFFENSIVE_SCHEMA_VERSION
    assert snapshot["live_weights"] == {"2A": 0.5, "2B": 0.5, "2C": 0.0}
    assert snapshot["sleeves"]["2A"]["capital_usd"] == pytest.approx(500.0)
    assert snapshot["sleeves"]["2C"]["live_eligible"] == 0
    assert snapshot["sleeves"]["2C"]["live_weight"] == 0.0
    assert snapshot["totals"]["realized_pnl_usd"] == pytest.approx(19.74)
    assert snapshot["totals"]["fees_usd"] == pytest.approx(0.36)
    assert snapshot["totals"]["funding_usd"] == pytest.approx(0.10)
    assert snapshot["totals"]["open_positions"] == 1
    assert snapshot["totals"]["closed_positions"] == 1
    assert len(snapshot["shadow_episodes"]) == 1
    assert snapshot["shadow_episodes"][0]["ci_low_usd"] == pytest.approx(0.5)
    assert snapshot["telemetry"][0]["metric"] == "baseline_interest_apr"
    assert store.load_positions(sleeve="2A", status="OPEN")[0][
        "position_id"
    ] == "2a-open"
    assert store.load_telemetry(sleeve="2A")[0]["metric"] == (
        "baseline_interest_apr"
    )
    store.close()

    reopened = eng.HlOffensiveStateStore(db_path)
    assert reopened.schema_version() == eng.HL_OFFENSIVE_SCHEMA_VERSION
    assert reopened.load_positions(sleeve="2B", status="CLOSED")[0][
        "exit_reason"
    ] == "three_atr_hard_stop"
    assert reopened.load_shadow_episodes()[0].episode_id == "squeeze-001"
    reopened.close()

    with pytest.raises(ValueError):
        reopened.record_sleeve_state(
            sleeve="2C",
            capital_usd=0.0,
            live_eligible=True,
            live_weight=0.0,
        )
    with pytest.raises(ValueError):
        reopened.record_sleeve_state(
            sleeve="2A",
            capital_usd=500.0,
            live_eligible=True,
            live_weight=0.90,
        )
    assert not list((PROJECT_ROOT / "tests" / "venues").rglob("*.db"))


def test_engine_splits_50_50_locks_2c_and_blocks_fourth_tsmom(tmp_path):
    engine = eng.HlOffensivePaperEngine(
        state_path=tmp_path / "hl_engine.db",
        hl_capital_usd=1_000.0,
    )
    try:
        assert engine.allocation() == {"2A": 0.5, "2B": 0.5, "2C": 0.0}
        assert engine.sleeve_2a_capital_usd == pytest.approx(500.0)
        assert engine.sleeve_2b_capital_usd == pytest.approx(500.0)
        summary = engine.store.load_sleeve_summary()
        assert summary["2A"]["capital_usd"] == pytest.approx(500.0)
        assert summary["2B"]["capital_usd"] == pytest.approx(500.0)
        assert summary["2C"]["capital_usd"] == pytest.approx(0.0)
        assert summary["2C"]["live_eligible"] == 0
        assert summary["2C"]["live_weight"] == 0.0

        carry = engine.plan_carry_entry(
            coin="BTC",
            spot_pair="BTC/USDC",
            spot_price=100.0,
            perp_price=100.0,
            funding_ema_72h_apr=0.25,
            notional_usd=250.0,
        )
        assert carry.authorized is True
        rebalance = engine.auto_rebalance_carry_collateral(
            carry,
            mark_price=130.0,
            current_margin_usd=125.0,
            available_cash_usd=100.0,
        )
        assert rebalance.action == "top_up"
        assert rebalance.top_up_usd == pytest.approx(51.5625)
        telemetry = engine.store.load_telemetry(sleeve="2A")
        assert telemetry[0]["metric"] == "carry_collateral_top_up_usd"
        assert telemetry[0]["value"] == pytest.approx(51.5625)

        tsmom = engine.plan_tsmom_entry(
            coin="BTC",
            reference_price=100.0,
            spread_bps=2.0,
            atr_bps=50.0,
            r_20=0.1,
            r_60=0.2,
            sigma_ann=0.5,
            funding_apr=0.05,
        )
        assert tsmom.authorized is True
        assert tsmom.sleeve_capital_usd == pytest.approx(500.0)

        for index in range(3):
            engine.store.record_position(
                position_id=f"open-{index}",
                sleeve="2B",
                coin="BTC",
                side="LONG",
                status="OPEN",
                live_eligible=True,
                entry_ts=datetime(2026, 1, 1, tzinfo=timezone.utc),
                entry_price=100.0,
                quantity=1.0,
                notional_usd=100.0,
                leverage=1.0,
                margin_mode="isolated",
                entry_fee_bps=1.5,
            )
        blocked = engine.plan_tsmom_entry(
            coin="BTC",
            reference_price=100.0,
            spread_bps=2.0,
            atr_bps=50.0,
            r_20=0.1,
            r_60=0.2,
            sigma_ann=0.5,
            funding_apr=0.05,
        )
        assert blocked.authorized is False
        assert "max_concurrent_positions" in blocked.reasons

        carry_result = eng.simulate_spot_perp_carry(
            carry,
            hourly_ticks=[
                {
                    "spot_price": 100.0,
                    "mark_price": 100.0,
                    "funding_hourly": 0.00005,
                    "funding_ema_24h_apr": 0.20,
                }
            ],
            equity_usd=500.0,
        )
        engine.record_carry_result(
            position_id="carry-closed",
            plan=carry,
            result=carry_result,
            entry_ts=datetime(2026, 1, 1, tzinfo=timezone.utc),
            exit_ts=datetime(2026, 1, 1, 1, tzinfo=timezone.utc),
        )
        assert engine.store.load_positions(sleeve="2A", status="CLOSED")[0][
            "position_id"
        ] == "carry-closed"

        tsmom_result = eng.simulate_tsmom(
            tsmom,
            bars=[
                {
                    "high": 101.0,
                    "low": 99.9,
                    "close": 100.0,
                    "funding_hourly": 0.0,
                    "hours_per_bar": 24.0,
                },
                {
                    "high": 105.0,
                    "low": 99.0,
                    "close": 104.0,
                    "funding_hourly": 0.0,
                    "hours_per_bar": 24.0,
                },
            ],
            equity_usd=500.0,
        )
        engine.record_tsmom_result(
            position_id="tsmom-closed",
            plan=tsmom,
            result=tsmom_result,
            entry_ts=datetime(2026, 1, 2, tzinfo=timezone.utc),
            exit_ts=datetime(2026, 1, 3, tzinfo=timezone.utc),
        )
        tsmom_rows = engine.store.load_positions(
            sleeve="2B", status="CLOSED"
        )
        assert tsmom_rows[0]["position_id"] == "tsmom-closed"
        assert tsmom_rows[0]["exit_reason"] == "end_of_replay"

        for index in range(30):
            engine.record_shadow_episode(
                eng.ShadowCarryEpisode(
                    episode_id=f"shadow-{index:03d}",
                    coin="DOGE",
                    worst_stop_multiple=1.2,
                    max_drawdown_pct=0.08,
                    net_pnl_usd=1.0,
                )
            )
        graduation = engine.shadow_graduation(ci_low_usd=1.0)
        assert graduation.criteria_met is True
        assert graduation.live_eligible is False
        assert graduation.live_weight == 0.0
        assert engine.snapshot()["live_weights"]["2C"] == 0.0
    finally:
        engine.close()


# ---------------------------------------------------------------------------
# AST paper-purity guard across both W7-03 modules
# ---------------------------------------------------------------------------


def test_ast_zero_mainnet_write_guard_across_both_w7_03_modules():
    forbidden_imports = {
        "eth_account",
        "eth_keys",
        "web3",
        "hyperliquid",
        "cryptography",
        "coincurve",
        "py_clob_client",
        "requests",
        "socket",
        "http",
    }
    forbidden_call_names = {
        "sign",
        "sign_order",
        "sign_transaction",
        "submit_order",
        "post_order",
        "place_order",
        "cancel_order",
        "modify_order",
        "Exchange",
    }
    forbidden_tokens = (
        "private_key",
        "PRIVATE_KEY",
        "eth_account",
        "eth_keys",
        "py_clob_client",
        "submit_order",
        "post_order",
        "/exchange",
    )
    for path in (HL_SOURCE, ENGINE_SOURCE):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.add(node.module.split(".")[0])
        assert roots & forbidden_imports == set(), (path, roots)
        if path == HL_SOURCE:
            assert roots <= {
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
        else:
            assert roots <= {
                "__future__",
                "collections",
                "dataclasses",
                "datetime",
                "json",
                "math",
                "numbers",
                "pathlib",
                "sqlite3",
                "typing",
                "src",
            }
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for token in forbidden_tokens:
                    assert token not in node.value, (path, token, node.value)
            if isinstance(node, ast.Call):
                function = node.func
                if isinstance(function, ast.Name):
                    assert function.id not in forbidden_call_names, (
                        path,
                        function.id,
                    )
                elif isinstance(function, ast.Attribute):
                    assert function.attr not in forbidden_call_names, (
                        path,
                        function.attr,
                    )

    assert hl.HYPERLIQUID_ALLOWED_URLS == frozenset(
        {hl.HYPERLIQUID_INFO_URL}
    )
    assert hl.validate_hyperliquid_url(hl.HYPERLIQUID_INFO_URL) == (
        hl.HYPERLIQUID_INFO_URL
    )
    with pytest.raises(hl.HyperliquidEndpointError):
        hl.validate_hyperliquid_url("https://api.hyperliquid.xyz/exchange")

    engine_roots: set[str] = set()
    engine_tree = ast.parse(ENGINE_SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(engine_tree):
        if isinstance(node, ast.Import):
            engine_roots.update(
                alias.name.split(".")[0] for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom) and node.module:
            engine_roots.add(node.module.split(".")[0])
    assert "urllib" not in engine_roots
    assert "requests" not in engine_roots
    assert "sqlite3" in engine_roots
    assert not list((PROJECT_ROOT / "tests" / "venues").rglob("*.db"))
