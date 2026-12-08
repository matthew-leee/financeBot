"""SPEC-W7-06c offline tests: causal Engine 2B / Engine 3 historical replays.

100% offline: every replay input is an injected mapping/fixture, the
Hyperliquid fetcher uses an injected transport, and no test touches a live
venue.  Adversarial cases cover same-bar lookahead, anti-crowding, taker stop
costs, PIT leakage, hard bans, SGOV carry separation, provenance honesty,
canonical hashing, graduation-gate compatibility and the AST zero-signing
guard.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import math
import re
import socket
import sys
import urllib.request
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


replays = _load_module(
    "run_w7_replays_w706c", PROJECT_ROOT / "ops" / "run_w7_replays.py"
)
graduation_gate = _load_module(
    "graduation_gate_w706c", PROJECT_ROOT / "ops" / "graduation_gate.py"
)

UTC = timezone.utc
CAPITAL = 10_000.0


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _stamp(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


def _rising_bars(
    count: int = 62,
    *,
    funding_apr: float | None = 0.05,
    start: date = date(2025, 1, 1),
) -> list:
    """A noisy uptrend, with the strict t+1 fill bar dipping below the limit."""
    bars = []
    close = 100.0
    for index in range(count):
        day = start + timedelta(days=index)
        if index == count - 1 and count >= 62:
            # The entry bar: gaps flat then dips below yesterday's close.
            open_price = close
            high = close * 1.02
            low = close * 0.996
            close_price = close * 1.01
        else:
            step = 1.004 + 0.0015 * math.sin(index * 1.7)
            close_price = close * step
            open_price = close * 0.999
            high = close_price * 1.004
            low = close * 0.996
        bars.append(
            replays.DailyBar(
                timestamp=_stamp(day),
                open=open_price,
                high=max(high, open_price, close_price),
                low=min(low, open_price, close_price),
                close=close_price,
                funding_apr=funding_apr,
                spread_bps=2.0,
            )
        )
        close = close_price
    return bars


def _dataset(bars_by_coin, provenance: str = "synthetic_fixture"):
    return replays.HlDataset(coins=bars_by_coin, data_provenance=provenance)


def _mid1_bars(*, crash_index: int | None = None, sessions: int = 40) -> list:
    """A single mid-cap equity path with an optional -25% crash session."""
    days = [date(2025, 1, 1) + timedelta(days=index) for index in range(sessions)]
    bars = []
    close = 100.0
    for index, day in enumerate(days):
        if crash_index is not None and index == crash_index:
            crash_entry = bars[21].open
            open_price = crash_entry * 0.95
            high = crash_entry * 0.96
            low = crash_entry * 0.70
            close_price = crash_entry * 0.75
        else:
            step = 1.001 + 0.001 * math.sin(index)
            close_price = close * step
            open_price = close * 0.999
            high = close_price * 1.005
            low = close * 0.995
        bars.append(
            replays.DailyBar(
                timestamp=_stamp(day),
                open=open_price,
                high=max(high, open_price, close_price),
                low=min(low, open_price, close_price),
                close=close_price,
                spread_bps=8.0,
            )
        )
        close = close_price
    return bars


def _mid1_dataset(event, *, bars=None, universe=None):
    return replays.AlpacaDataset(
        events=(event,),
        bars={"MID1": tuple(bars if bars is not None else _mid1_bars())},
        sgov_bars=(),
        universe=universe
        or {
            "MID1": {
                "market_cap_usd": 1_500_000_000.0,
                "price": 100.0,
                "adv_usd": 8_000_000.0,
                "quoted_spread_bps": 8.0,
            }
        },
        data_provenance="synthetic_fixture",
    )


def _max_concurrent(trades) -> int:
    """Peak overlapping positions (entries counted before same-day exits)."""
    events = []
    for trade in trades:
        events.append((trade["entry_date"], 1))
        events.append((trade["exit_date"], -1))
    events.sort(key=lambda item: (item[0], -item[1]))
    count = peak = 0
    for _day, delta in events:
        count += delta
        peak = max(peak, count)
    return peak


@pytest.fixture(scope="module")
def synthetic_hl():
    return replays.build_synthetic_hl_dataset(seed=42)


@pytest.fixture(scope="module")
def synthetic_alpaca():
    return replays.build_synthetic_alpaca_dataset(seed=43)


@pytest.fixture(scope="module")
def baseline_hl_report(synthetic_hl):
    return replays.run_hl_tsmom_replay(synthetic_hl)


@pytest.fixture(scope="module")
def baseline_alpaca_report(synthetic_alpaca):
    return replays.run_alpaca_catalyst_replay(synthetic_alpaca)


# ---------------------------------------------------------------------------
# 1. Deterministic day-blocked bootstrap CI
# ---------------------------------------------------------------------------


def test_day_blocked_bootstrap_is_seeded_and_trade_weighted():
    days = [
        date(2025, 1, 2),
        date(2025, 1, 2),
        date(2025, 1, 2),
        date(2025, 1, 3),
    ]
    values = [1.0, 1.0, 1.0, 9.0]
    first = replays.day_blocked_bootstrap_ci(values, days, seed=42, resamples=200)
    second = replays.day_blocked_bootstrap_ci(values, days, seed=42, resamples=200)
    assert first == second
    ci_low, ci_high, mean, p_positive = first
    # The mean is trade-weighted (3.0), never a mean-of-day-means (5.0).
    assert mean == pytest.approx(3.0)
    assert ci_low is not None and ci_high is not None
    assert ci_low <= mean <= ci_high
    assert p_positive == pytest.approx(1.0)


def test_day_blocked_bootstrap_fails_closed():
    one_day = date(2025, 1, 2)
    assert replays.day_blocked_bootstrap_ci(
        [1.0, 2.0], [one_day, one_day], seed=42, resamples=50
    ) == (None, None, None, None)
    two_days = [date(2025, 1, 2), date(2025, 1, 3)]
    assert replays.day_blocked_bootstrap_ci(
        [1.0, math.nan], two_days, seed=42, resamples=50
    ) == (None, None, None, None)
    assert replays.day_blocked_bootstrap_ci(
        [1.0, math.inf], two_days, seed=42, resamples=50
    ) == (None, None, None, None)
    assert replays.day_blocked_bootstrap_ci([], [], seed=42) == (
        None,
        None,
        None,
        None,
    )
    # Naive datetime stamps are ambiguous and refused.
    assert replays.day_blocked_bootstrap_ci(
        [1.0, 2.0],
        [datetime(2025, 1, 2), datetime(2025, 1, 3)],
        seed=42,
        resamples=50,
    ) == (None, None, None, None)
    with pytest.raises(ValueError):
        replays.day_blocked_bootstrap_ci([1.0], two_days)


def test_day_blocked_bootstrap_seed_changes_draws_but_stays_finite():
    days = [date(2025, 1, 1) + timedelta(days=index % 5) for index in range(40)]
    values = [(-1.0) ** index * (index + 1) / 10.0 for index in range(40)]
    low_a, high_a, mean, p_a = replays.day_blocked_bootstrap_ci(
        values, days, seed=42, resamples=500
    )
    low_b, high_b, mean_b, p_b = replays.day_blocked_bootstrap_ci(
        values, days, seed=7, resamples=500
    )
    assert mean == pytest.approx(mean_b)
    assert math.isfinite(low_a) and math.isfinite(high_a)
    assert math.isfinite(low_b) and math.isfinite(high_b)
    assert low_a <= mean <= high_a
    assert low_b <= mean_b <= high_b
    assert 0.0 <= p_a <= 1.0 and 0.0 <= p_b <= 1.0


# ---------------------------------------------------------------------------
# 2. Engine 2B causal execution
# ---------------------------------------------------------------------------


def test_hl_tsmom_fills_only_on_the_strict_next_bar():
    bars = _rising_bars(62)
    report = replays.run_hl_tsmom_replay(_dataset({"BTC": bars}))
    assert report.trade_count == 1
    trade = report.trades[0]
    assert trade["signal_index"] == 60
    assert trade["entry_index"] == 61
    assert trade["entry_fill_mode"] == "trade_through_maker"
    assert trade["entry_date"] > trade["signal_date"]
    assert trade["entry_price"] == pytest.approx(
        bars[60].close * (1.0 - 2.0 / 2.0 / 1e4)
    )
    assert report.replay_completed is False  # one coin, far under a year
    assert report.significance == "insufficient_evidence"


def test_hl_tsmom_rejects_same_bar_wick_fill():
    """A bar-60 wick alone must never fill; only the bar-61 range counts."""
    bars = []
    close = 100.0
    for index in range(60):
        day = date(2025, 1, 1) + timedelta(days=index)
        step = 1.004 + 0.0015 * math.sin(index * 1.7)
        close_price = close * step
        bars.append(
            replays.DailyBar(
                timestamp=_stamp(day),
                open=close * 0.999,
                high=close_price * 1.004,
                low=close * 0.996,
                close=close_price,
                funding_apr=0.05,
                spread_bps=2.0,
            )
        )
        close = close_price
    day = date(2025, 1, 1) + timedelta(days=60)
    bars.append(
        replays.DailyBar(
            timestamp=_stamp(day),
            open=close,
            high=close * 1.002,
            low=close * 0.80,  # huge intrabar wick below the limit
            close=close,
            funding_apr=0.05,
            spread_bps=2.0,
        )
    )
    bars.append(
        replays.DailyBar(
            timestamp=_stamp(day + timedelta(days=1)),
            open=close * 1.10,
            high=close * 1.12,
            low=close * 1.09,  # t+1 never trades through the maker limit
            close=close * 1.11,
            funding_apr=0.05,
            spread_bps=2.0,
        )
    )
    limit = close * (1.0 - 1.0 / 1e4)
    # Same-bar lookahead *would* have filled, which is exactly the bug.
    assert (
        replays.maker_limit_fill(
            side="LONG",
            limit_price=limit,
            next_bar={"high": bars[60].high, "low": bars[60].low},
        )
        is True
    )
    assert (
        replays.maker_limit_fill(
            side="LONG",
            limit_price=limit,
            next_bar={"high": bars[61].high, "low": bars[61].low},
        )
        is False
    )
    report = replays.run_hl_tsmom_replay(_dataset({"BTC": bars}))
    assert report.trade_count == 0
    assert report.trades == ()


def test_hl_tsmom_anti_crowding_skips_above_30pct_apr():
    bars = _rising_bars(62)
    bars[60] = replace(bars[60], funding_apr=0.60)  # long pays 60% APR
    report = replays.run_hl_tsmom_replay(_dataset({"BTC": bars}))
    assert report.trade_count == 0
    assert report.crowding_skips >= 1
    assert report.funding_missing_skips == 0


def test_hl_tsmom_missing_funding_fails_closed():
    bars = _rising_bars(62)
    bars[60] = replace(bars[60], funding_apr=None)
    report = replays.run_hl_tsmom_replay(_dataset({"BTC": bars}))
    assert report.trade_count == 0
    assert report.funding_missing_skips == 1
    assert report.crowding_skips == 1


def test_hl_tsmom_three_atr_hard_stop_is_taker_costed():
    bars = _rising_bars(63)
    last_close = bars[60].close
    bars[61] = replays.DailyBar(
        timestamp=bars[61].timestamp,
        open=last_close,
        high=last_close * 1.01,
        low=last_close * 0.996,
        close=last_close * 1.005,
        funding_apr=0.05,
        spread_bps=2.0,
    )
    bars[62] = replays.DailyBar(
        timestamp=bars[62].timestamp,
        open=last_close * 0.96,
        high=last_close * 0.965,
        low=last_close * 0.90,
        close=last_close * 0.92,
        funding_apr=0.05,
        spread_bps=2.0,
    )
    report = replays.run_hl_tsmom_replay(_dataset({"BTC": bars}))
    assert report.trade_count == 1
    assert report.taker_stop_exits == 1
    trade = report.trades[0]
    assert trade["exit_reason"] == "three_atr_hard_stop"
    assert trade["exit_fill_mode"] == "taker"
    atr_bps = trade["atr_bps"]
    expected_cost = 4.5 + 2.0 + atr_bps
    assert trade["exit_cost_bps"] == pytest.approx(
        replays.stop_exit_cost_bps(
            spread_bps=2.0, atr_bps=atr_bps, taker_fee_bps=4.5
        )
    )
    assert trade["exit_cost_bps"] == pytest.approx(expected_cost)
    assert trade["exit_cost_bps"] >= 4.5 + 2.0
    quantity = trade["quantity"]
    exit_price = trade["exit_price"]
    assert trade["exit_fee_usd"] == pytest.approx(
        quantity * exit_price * 4.5 / 1e4
    )
    assert trade["slippage_usd"] == pytest.approx(
        quantity * exit_price * (2.0 + atr_bps) / 1e4
    )
    maker_cost = quantity * exit_price * 1.5 / 1e4
    assert trade["exit_fee_usd"] > maker_cost
    assert trade["exit_fee_usd"] == pytest.approx(maker_cost * 3.0)
    assert (trade["entry_price"] - trade["stop_price"]) / trade["entry_price"] == (
        pytest.approx(3.0 * atr_bps / 1e4)
    )
    assert trade["net_pnl_usd"] == pytest.approx(
        trade["gross_pnl_usd"]
        + trade["funding_usd"]
        - trade["entry_fee_usd"]
        - trade["exit_fee_usd"]
        - trade["slippage_usd"]
    )


def test_hl_tsmom_report_contract_and_sizing(baseline_hl_report):
    report = baseline_hl_report
    assert report.data_provenance == "synthetic_fixture"
    assert report.real_market_verified is False
    assert report.coins == ("BTC", "ETH", "HYPE", "SOL")
    assert report.trade_count == len(report.trades) > 0
    assert report.replay_completed is True
    assert report.window_days >= 300
    assert set(report.graduation_fields) == {"replay_ci_low", "replay_completed"}
    assert report.graduation_fields["replay_completed"] is report.replay_completed
    assert report.graduation_replay_fields == report.graduation_fields
    assert report.taker_stop_exits == sum(
        1
        for trade in report.trades
        if trade["exit_reason"] == "three_atr_hard_stop"
    )
    assert _max_concurrent(report.trades) <= 3
    for trade in report.trades:
        assert trade["entry_index"] == trade["signal_index"] + 1
        assert trade["entry_fill_mode"] == "trade_through_maker"
        assert trade["notional_usd"] <= 2.0 * CAPITAL + 1e-6
        risk = trade["notional_usd"] * abs(
            trade["entry_price"] - trade["stop_price"]
        ) / trade["entry_price"]
        assert risk <= 0.02 * CAPITAL + 1e-6
    assert report.reproducibility_sha256() == replays.compute_reproducibility_sha256(
        report.to_dict()
    )


# ---------------------------------------------------------------------------
# 3. Engine 3 PIT enforcement, hard bans and SGOV separation
# ---------------------------------------------------------------------------


def _with_events(dataset, extra_events):
    return replace(dataset, events=dataset.events + tuple(extra_events))


def test_alpaca_pit_future_dated_event_is_blocked_without_leakage(
    synthetic_alpaca, baseline_alpaca_report
):
    first_event = dict(synthetic_alpaca.events[0])
    decision = datetime.fromisoformat(first_event["decision_time"])
    event = {
        "symbol": first_event["symbol"],
        "catalyst_type": "pead",
        "decision_time": decision.isoformat(),
        "available_at": (decision + timedelta(days=1)).isoformat(),
        "hold_days_min": 2,
        "hold_days_max": 10,
        "trailing_stop_atr_mult": 2.5,
        "expected_return": 0.50,
        "score": 1.0,
        "metadata": {"intel:pead_gap_z": 3.0},
    }
    altered = _with_events(synthetic_alpaca, [event])
    report = replays.run_alpaca_catalyst_replay(altered)
    assert report.pit_violations_blocked == (
        baseline_alpaca_report.pit_violations_blocked + 1
    )
    assert report.replay_events == baseline_alpaca_report.replay_events
    assert report.trading_net_pnl_usd == pytest.approx(
        baseline_alpaca_report.trading_net_pnl_usd
    )
    assert report.replay_ci_low == pytest.approx(
        baseline_alpaca_report.replay_ci_low
    ) or (
        report.replay_ci_low is None and baseline_alpaca_report.replay_ci_low is None
    )


def test_alpaca_pit_naive_timestamp_is_blocked(synthetic_alpaca, baseline_alpaca_report):
    event = {
        "symbol": "MID2",
        "catalyst_type": "material_8k",
        "decision_time": "2025-06-02T20:00:00+00:00",
        "available_at": "2025-06-02T18:00:00",  # naive: rejected
        "hold_days_min": 2,
        "hold_days_max": 10,
        "trailing_stop_atr_mult": 2.5,
        "expected_return": 0.50,
        "score": 1.0,
        "metadata": {"intel:digest_signed_score": 0.9},
    }
    report = replays.run_alpaca_catalyst_replay(
        _with_events(synthetic_alpaca, [event])
    )
    assert report.pit_violations_blocked == (
        baseline_alpaca_report.pit_violations_blocked + 1
    )
    assert report.replay_events == baseline_alpaca_report.replay_events
    assert report.trading_net_pnl_usd == pytest.approx(
        baseline_alpaca_report.trading_net_pnl_usd
    )


def test_alpaca_all_events_missing_timestamps_are_blocked(synthetic_alpaca):
    event = {
        "symbol": "MID1",
        "catalyst_type": "pead",
        "hold_days_max": 10,
        "expected_return": 0.05,
        "score": 1.0,
    }
    report = replays.run_alpaca_catalyst_replay(
        _with_events(synthetic_alpaca, [event])
    )
    assert report.pit_violations_blocked >= 1


def test_alpaca_hard_bans_and_inverse_etfs(baseline_alpaca_report):
    report = baseline_alpaca_report
    assert report.banned_symbol_blocks >= 6
    banned = {"TLT", "IEF", "LQD", "HYG", "PSQ", "SQQQ"}
    assert not {trade["symbol"] for trade in report.trades} & banned
    for trade in report.trades:
        assert trade["reduce_only"] is True
        assert trade["entry_date"] > trade["decision_time"][:10]


def test_alpaca_sgov_carry_is_separate_from_trading_pnl(
    synthetic_alpaca, baseline_alpaca_report
):
    alternate = tuple(
        replays.DailyBar(
            timestamp=bar.timestamp,
            open=100.0 * (1.01 ** index) / 1.01,
            high=100.0 * (1.01 ** index),
            low=100.0 * (1.01 ** index) / 1.01,
            close=100.0 * (1.01 ** index),
            spread_bps=1.0,
        )
        for index, bar in enumerate(synthetic_alpaca.sgov_bars)
    )
    altered = replace(synthetic_alpaca, sgov_bars=alternate)
    report = replays.run_alpaca_catalyst_replay(altered)
    assert report.replay_events == baseline_alpaca_report.replay_events
    assert report.trading_net_pnl_usd == pytest.approx(
        baseline_alpaca_report.trading_net_pnl_usd
    )
    assert report.replay_ci_low == pytest.approx(
        baseline_alpaca_report.replay_ci_low
    ) or (report.replay_ci_low is None and baseline_alpaca_report.replay_ci_low is None)
    assert report.sgov_carry_usd != pytest.approx(
        baseline_alpaca_report.sgov_carry_usd
    )
    assert report.max_drawdown == pytest.approx(
        baseline_alpaca_report.max_drawdown
    )


def test_alpaca_report_contract(baseline_alpaca_report):
    report = baseline_alpaca_report
    assert report.data_provenance == "synthetic_fixture"
    assert report.real_market_verified is False
    assert report.replay_events == len(report.trades) > 0
    assert report.pit_violations_blocked == 3  # 2 future + 1 naive fixture leaks
    assert report.banned_symbol_blocks == 6
    assert report.mean_slippage_bps <= 25.0
    assert report.max_drawdown >= 0.0
    assert report.significance == "insufficient_evidence"
    assert set(report.graduation_fields) == {"replay_events", "replay_ci_low"}
    assert report.graduation_fields["replay_events"] == report.replay_events
    assert report.graduation_replay_fields == report.graduation_fields
    assert _max_concurrent(report.trades) <= 8
    for trade in report.trades:
        assert trade["notional_usd"] <= (
            0.25 * trade["equity_at_entry"] + 1e-6
        )
    assert report.reproducibility_sha256() == replays.compute_reproducibility_sha256(
        report.to_dict()
    )


def test_alpaca_hard_stop_minus_12pct_exits_reduce_only():
    bars = _mid1_bars(crash_index=25)
    event = {
        "symbol": "MID1",
        "catalyst_type": "form4_cluster",
        "decision_time": "2025-01-21T20:30:00+00:00",
        "available_at": "2025-01-21T18:30:00+00:00",
        "hold_days_min": 2,
        "hold_days_max": 10,
        "trailing_stop_atr_mult": 50.0,  # isolate the -12% hard stop
        "expected_return": 0.05,
        "score": 0.8,
        "metadata": {"intel:insider_cluster_usd_pct_mcap": 0.003},
    }
    report = replays.run_alpaca_catalyst_replay(
        _mid1_dataset(event, bars=bars)
    )
    assert report.replay_events == 1
    trade = report.trades[0]
    assert trade["exit_reason"] == "hard_stop_-12pct"
    assert trade["reduce_only"] is True
    assert trade["exit_price"] <= trade["entry_price"] * 0.88
    assert report.max_drawdown > 0.0
    assert trade["notional_usd"] <= 0.25 * trade["equity_at_entry"] + 1e-6


def test_alpaca_broken_thesis_at_p_ge_070_exits_reduce_only():
    event = {
        "symbol": "MID1",
        "catalyst_type": "pead",
        "decision_time": "2025-01-21T20:30:00+00:00",
        "available_at": "2025-01-21T18:30:00+00:00",
        "hold_days_min": 2,
        "hold_days_max": 10,
        "trailing_stop_atr_mult": 50.0,
        "expected_return": 0.05,
        "score": 0.8,
        "metadata": {"intel:pead_gap_z": 2.5},
        "thesis_integrity": {
            "broken_at": "2025-01-24T20:00:00+00:00",
            "p": 0.80,
        },
    }
    report = replays.run_alpaca_catalyst_replay(_mid1_dataset(event))
    assert report.replay_events == 1
    trade = report.trades[0]
    assert trade["exit_reason"] == "thesis_integrity_broken"
    assert trade["reduce_only"] is True


def test_alpaca_universe_band_rejects_out_of_band_market_cap():
    event = {
        "symbol": "MID1",
        "catalyst_type": "pead",
        "decision_time": "2025-01-21T20:30:00+00:00",
        "available_at": "2025-01-21T18:30:00+00:00",
        "hold_days_min": 2,
        "hold_days_max": 10,
        "trailing_stop_atr_mult": 2.5,
        "expected_return": 0.05,
        "score": 0.8,
        "metadata": {"intel:pead_gap_z": 2.5},
    }
    report = replays.run_alpaca_catalyst_replay(
        _mid1_dataset(
            event,
            universe={
                "MID1": {
                    "market_cap_usd": 10_000_000_000_000.0,  # above $5T (SPEC-W7-07d)
                    "price": 100.0,
                    "adv_usd": 8_000_000.0,
                    "quoted_spread_bps": 8.0,
                }
            },
        )
    )
    assert report.replay_events == 0
    assert report.universe_filter_blocks == 1
    assert report.banned_symbol_blocks == 0


# ---------------------------------------------------------------------------
# 4. Canonical hash determinism + provenance honesty
# ---------------------------------------------------------------------------


def test_reproducibility_sha256_is_byte_identical_across_runs(
    synthetic_hl, synthetic_alpaca
):
    first = replays.build_w7_replays_report(
        hl_dataset=synthetic_hl,
        alpaca_dataset=synthetic_alpaca,
        now=datetime(2026, 1, 1, tzinfo=UTC),
    )
    second = replays.build_w7_replays_report(
        hl_dataset=synthetic_hl,
        alpaca_dataset=synthetic_alpaca,
        now=datetime(2026, 6, 1, tzinfo=UTC),
    )
    assert first.generated_at != second.generated_at
    assert first.reproducibility_sha256 == second.reproducibility_sha256
    assert first.reproducibility_sha256 == replays.compute_reproducibility_sha256(
        first.to_dict()
    )
    tampered = first.to_dict()
    tampered["generated_at"] = "1999-01-01T00:00:00+00:00"
    assert replays.compute_reproducibility_sha256(tampered) == first.reproducibility_sha256


def test_synthetic_provenance_guard_forces_real_market_verified_false(
    baseline_hl_report, baseline_alpaca_report, synthetic_hl, synthetic_alpaca
):
    forced_hl = replace(baseline_hl_report, real_market_verified=True)
    assert forced_hl.real_market_verified is False
    assert any(
        "synthetic_fixture" in item for item in forced_hl.what_remains_unproven
    )
    forced_catalyst = replace(baseline_alpaca_report, real_market_verified=True)
    assert forced_catalyst.real_market_verified is False
    combined = replays.build_w7_replays_report(
        hl_dataset=synthetic_hl, alpaca_dataset=synthetic_alpaca
    )
    forced_combined = replace(combined, real_market_verified=True)
    assert forced_combined.real_market_verified is False
    assert forced_combined.data_provenance == "synthetic_fixture"
    assert any(
        "never graduate live capital" in item
        for item in forced_combined.what_remains_unproven
    )


def test_synthetic_report_cannot_submit_graduation_metrics(synthetic_hl, synthetic_alpaca):
    combined = replays.build_w7_replays_report(
        hl_dataset=synthetic_hl, alpaca_dataset=synthetic_alpaca
    )
    assert combined.to_graduation_inputs() == {}
    gate = graduation_gate.evaluate_graduation_gate(combined.to_graduation_inputs())
    for engine in ("2B", "3"):
        assert gate.engines[engine].verdict == "CONTINUE_PAPER"


def test_graduation_gate_consumes_real_verified_replay_fields(
    baseline_hl_report, baseline_alpaca_report, synthetic_hl, synthetic_alpaca
):
    hl_real = replace(
        baseline_hl_report,
        data_provenance="real_market_history",
        real_market_verified=True,
        replay_ci_low=0.5,
        replay_completed=True,
        max_drawdown=0.05,
        net_expectancy_usd=1.0,
    )
    catalyst_real = replace(
        baseline_alpaca_report,
        data_provenance="real_market_history",
        real_market_verified=True,
        replay_ci_low=0.5,
        replay_events=120,
        trading_net_pnl_usd=100.0,
        mean_slippage_bps=9.0,
        window_days=500,
    )
    combined = replays.W7ReplaysReport(
        hl_tsmom=hl_real,
        alpaca_catalyst=catalyst_real,
        data_provenance="real_market_history",
        real_market_verified=True,
        generated_at="2026-12-07T00:00:00+00:00",
    )
    inputs = combined.to_graduation_inputs()
    assert set(inputs) == {"2B", "3"}
    assert inputs["2B"]["live_paper_round_trips"] == 0
    assert inputs["3"]["live_paper_round_trips"] == 0
    gate = graduation_gate.evaluate_graduation_gate(inputs)
    # No live-paper round trips: never graduate, never kill on replay alone.
    assert gate.engines["2B"].verdict == "CONTINUE_PAPER"
    assert gate.engines["3"].verdict == "CONTINUE_PAPER"


# ---------------------------------------------------------------------------
# 5. Read-only Hyperliquid fetcher allow-list + AST guard
# ---------------------------------------------------------------------------


def test_replays_make_zero_network_calls(
    monkeypatch, synthetic_hl, synthetic_alpaca
):
    def _no_network(*_args, **_kwargs):
        raise AssertionError("replay code must never touch the network")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    hl_report = replays.run_hl_tsmom_replay(synthetic_hl)
    catalyst_report = replays.run_alpaca_catalyst_replay(synthetic_alpaca)
    assert hl_report.trade_count > 0
    assert catalyst_report.replay_events > 0


def test_fetch_hl_live_history_uses_only_allow_listed_requests(monkeypatch):
    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = datetime(2025, 1, 4, tzinfo=UTC)
    calls: list[tuple[str, dict, float]] = []
    start_ms = int(start.timestamp() * 1000)
    day_ms = 86_400_000

    def fake_transport(url, payload, timeout):
        calls.append((url, dict(payload), timeout))
        if payload["type"] == "candleSnapshot":
            window = payload["req"]
            return [
                {
                    "t": candle_ms,
                    "o": "100",
                    "h": "102",
                    "l": "99",
                    "c": "101",
                }
                for candle_ms in (
                    start_ms,
                    start_ms + day_ms,
                    start_ms + 2 * day_ms,
                )
                if window["startTime"] <= candle_ms < window["endTime"]
            ]
        return [
            {
                "coin": payload["coin"],
                "time": funding_ms,
                "fundingRate": "0.00001",
            }
            for funding_ms in (
                start_ms + 3_600_000,
                start_ms + day_ms + 3_600_000,
                start_ms + 2 * day_ms + 3_600_000,
            )
            if payload["startTime"] <= funding_ms < payload["endTime"]
        ]

    def _no_network(*_args, **_kwargs):
        raise AssertionError("pytest must never open a network socket")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    dataset = replays.fetch_hl_live_history(
        coins=("BTC",), start=start, end=end, transport=fake_transport
    )
    assert dataset.data_provenance == "real_market_history"
    assert dataset.source["endpoint"] == replays.HL_INFO_URL
    assert dataset.source["cost_usd"] == 0.0
    assert dataset.source["coins"] == ["BTC"]
    assert len(dataset.source["checksum_sha256"]) == 64
    assert len(dataset.coins["BTC"]) == 3
    assert all(bar.funding_apr is not None for bar in dataset.coins["BTC"])
    assert calls
    for url, payload, _timeout in calls:
        assert url == replays.HL_INFO_URL
        assert payload["type"] in {"candleSnapshot", "fundingHistory"}
        assert not {
            "privateKey",
            "signature",
            "action",
            "nonce",
            "orders",
            "exchange",
        } & set(payload)
    candle_calls = [
        payload for _url, payload, _timeout in calls
        if payload["type"] == "candleSnapshot"
    ]
    assert candle_calls
    for payload in candle_calls:
        assert set(payload) == {"type", "req"}
        assert payload["req"]["coin"] == "BTC"
        assert payload["req"]["interval"] == "1d"
        assert set(payload["req"]) == {"coin", "startTime", "endTime", "interval"}
    assert {payload["type"] for _url, payload, _t in calls} == {
        "candleSnapshot",
        "fundingHistory",
    }


def test_fetch_hl_live_history_paginates_hourly_funding(monkeypatch):
    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = start + timedelta(hours=5)
    start_ms = int(start.timestamp() * 1000)
    hour_ms = 3_600_000
    calls: list[tuple[str, dict, float]] = []

    def fake_transport(url, payload, timeout):
        calls.append((url, dict(payload), timeout))
        if payload["type"] == "candleSnapshot":
            window = payload["req"]
            if window["startTime"] <= start_ms < window["endTime"]:
                return [{"t": start_ms, "o": "100", "h": "102", "l": "99", "c": "101"}]
            return []
        eligible = [
            start_ms + index * hour_ms
            for index in range(5)
            if payload["startTime"] <= start_ms + index * hour_ms < payload["endTime"]
        ]
        return [
            {
                "coin": payload["coin"],
                "time": stamp,
                "fundingRate": "0.00001",
            }
            for stamp in eligible[:2]  # HL caps time-range responses at 500
        ]

    def _no_network(*_args, **_kwargs):
        raise AssertionError("pytest must never open a network socket")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    dataset = replays.fetch_hl_live_history(
        coins=("BTC",), start=start, end=end, transport=fake_transport
    )
    funding_calls = [
        payload
        for _url, payload, _timeout in calls
        if payload["type"] == "fundingHistory"
    ]
    assert len(funding_calls) >= 3  # all five hourly records were paged in
    bars = dataset.coins["BTC"]
    assert len(bars) == 1
    assert bars[0].funding_apr == pytest.approx(0.00001 * 24 * 365)


def test_fetch_allow_list_rejects_other_urls_and_payload_types():
    valid = {
        "type": "candleSnapshot",
        "coin": "BTC",
        "startTime": 1,
        "endTime": 2,
        "interval": "1d",
    }
    assert replays.validate_hl_info_request(replays.HL_INFO_URL, valid)[
        "type"
    ] == "candleSnapshot"
    nested = {
        "type": "candleSnapshot",
        "req": {
            "coin": "BTC",
            "startTime": 1,
            "endTime": 2,
            "interval": "1d",
        },
    }
    assert replays.validate_hl_info_request(replays.HL_INFO_URL, nested)["req"][
        "coin"
    ] == "BTC"
    funding = {
        "type": "fundingHistory",
        "coin": "ETH",
        "startTime": 1,
        "endTime": 2,
    }
    assert replays.validate_hl_info_request(replays.HL_INFO_URL, funding)["type"] == (
        "fundingHistory"
    )
    with pytest.raises(ValueError):
        replays.validate_hl_info_request(
            "https://api.hyperliquid.xyz/exchange", valid
        )
    with pytest.raises(ValueError):
        replays.validate_hl_info_request(
            "https://api.hyperliquid.xyz/info",
            {"type": "order", "coin": "BTC", "startTime": 1, "endTime": 2},
        )
    with pytest.raises(ValueError):
        replays.validate_hl_info_request(
            "https://api.hyperliquid.xyz/info",
            {"type": "exchange", "coin": "BTC", "startTime": 1, "endTime": 2},
        )
    with pytest.raises(ValueError):
        replays.validate_hl_info_request(
            replays.HL_INFO_URL, {**valid, "privateKey": "0xdeadbeef"}
        )
    with pytest.raises(ValueError):
        replays.validate_hl_info_request(
            replays.HL_INFO_URL, {**valid, "signature": "0xdeadbeef"}
        )
    with pytest.raises(ValueError):
        replays.validate_hl_info_request(
            replays.HL_INFO_URL, {**valid, "unknown": 1}
        )
    with pytest.raises(ValueError):
        replays.validate_hl_info_request(
            replays.HL_INFO_URL,
            {
                "type": "candleSnapshot",
                "req": {
                    "coin": "BTC",
                    "startTime": 1,
                    "endTime": 2,
                    "interval": "1d",
                    "privateKey": "0xdeadbeef",
                },
            },
        )
    with pytest.raises(ValueError):
        replays.validate_hl_info_request(
            replays.HL_INFO_URL,
            {**nested, "signature": "0xdeadbeef"},
        )


def _enclosing_functions(tree: ast.AST) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                if hasattr(child, "lineno"):
                    mapping.setdefault(child.lineno, node.name)
    return mapping


def test_ast_guard_is_zero_signing_zero_write_and_single_url():
    source = (PROJECT_ROOT / "ops" / "run_w7_replays.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden_modules = {
        "eth_account",
        "eth_keys",
        "web3",
        "hyperliquid",
        "requests",
        "httpx",
        "aiohttp",
        "websocket",
        "websockets",
        "ccxt",
        "socket",
    }
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not imported & forbidden_modules

    urls = set(
        re.findall(r"https?://[^\s`'\")\]]+", source)
    )
    assert urls == {replays.HL_INFO_URL}
    assert "api.hyperliquid.xyz/exchange" not in source

    forbidden_names = {
        "private_key",
        "privateKey",
        "secret_key",
        "api_secret",
        "sign_order",
        "place_order",
        "submit_order",
        "cancel_order",
        "create_order",
    }
    identifiers = {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
    } | {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }
    assert not identifiers & forbidden_names

    urlopen_lines = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "urlopen"
    ]
    assert len(urlopen_lines) == 1
    enclosing = _enclosing_functions(tree)
    assert enclosing[urlopen_lines[0]] == "_default_hl_transport"


# ---------------------------------------------------------------------------
# 6. CLI self-check
# ---------------------------------------------------------------------------


def test_cli_synthetic_fixture_writes_report_and_markdown(tmp_path, capsys):
    json_path = tmp_path / "w7_replays.json"
    md_path = tmp_path / "w7_replays.md"
    exit_code = replays.main(
        [
            "--synthetic-fixture",
            "--output-json",
            str(json_path),
            "--output-md",
            str(md_path),
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "[w7-replays] reproducibility_sha256=" in captured.out
    document = json.loads(json_path.read_text(encoding="utf-8"))
    assert document["data_provenance"] == "synthetic_fixture"
    assert document["real_market_verified"] is False
    assert document["reproducibility_sha256"] == replays.compute_reproducibility_sha256(
        document
    )
    assert document["hl_tsmom"]["data_provenance"] == "synthetic_fixture"
    assert document["alpaca_catalyst"]["data_provenance"] == "synthetic_fixture"
    markdown = md_path.read_text(encoding="utf-8")
    assert markdown.startswith("# Wave 7 — Historical Causal Replay Report")
    assert document["reproducibility_sha256"] in markdown
    output_names = {path.name for path in tmp_path.iterdir()}
    assert {"w7_replays.json", "w7_replays.md"}.issubset(output_names)


def test_cli_rejects_mixed_or_missing_sources():
    assert replays.main([]) == 2
    assert (
        replays.main(["--synthetic-fixture", "--hl-data", "ignored.json"]) == 2
    )
    assert (
        replays.main(
            ["--synthetic-fixture", "--alpaca-data", "ignored.json"]
        )
        == 2
    )


# ---------------------------------------------------------------------------
# 7. JSON data loading is fail-closed on provenance / shape
# ---------------------------------------------------------------------------


def test_json_loader_requires_explicit_provenance(tmp_path):
    path = tmp_path / "hl.json"
    path.write_text(json.dumps({"coins": {"BTC": []}}), encoding="utf-8")
    with pytest.raises(replays.ReplayDataError):
        replays.load_hl_dataset(path)


def test_real_provenance_requires_a_source_block(tmp_path):
    hl_path = tmp_path / "hl.json"
    hl_path.write_text(
        json.dumps(
            {
                "data_provenance": "real_market_history",
                "coins": {
                    "BTC": [
                        {
                            "timestamp": "2025-01-01T00:00:00+00:00",
                            "open": 100,
                            "high": 101,
                            "low": 99,
                            "close": 100,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(replays.ReplayDataError):
        replays.load_hl_dataset(hl_path)
    alpaca_path = tmp_path / "alpaca.json"
    alpaca_path.write_text(
        json.dumps(
            {
                "data_provenance": "real_market_history",
                "events": [],
                "bars": {
                    "MID1": [
                        {
                            "timestamp": "2025-01-01T00:00:00+00:00",
                            "open": 100,
                            "high": 101,
                            "low": 99,
                            "close": 100,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(replays.ReplayDataError):
        replays.load_alpaca_dataset(alpaca_path)


def test_json_loader_rejects_missing_open_price(tmp_path):
    path = tmp_path / "hl.json"
    path.write_text(
        json.dumps(
            {
                "data_provenance": "synthetic_fixture",
                "coins": {
                    "BTC": [
                        {
                            "timestamp": "2025-01-01T00:00:00+00:00",
                            "high": 101,
                            "low": 99,
                            "close": 100,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(replays.ReplayDataError):
        replays.load_hl_dataset(path)


def test_json_loader_rejects_naive_bar_timestamps(tmp_path):
    path = tmp_path / "hl.json"
    path.write_text(
        json.dumps(
            {
                "data_provenance": "real_market_history",
                "coins": {
                    "BTC": [
                        {
                            "timestamp": "2025-01-01T00:00:00",  # naive
                            "open": 100,
                            "high": 101,
                            "low": 99,
                            "close": 100,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(replays.ReplayDataError):
        replays.load_hl_dataset(path)


def test_json_loader_round_trips_a_synthetic_alpaca_dataset(tmp_path):
    bars = _mid1_bars()
    event = {
        "symbol": "MID1",
        "catalyst_type": "pead",
        "decision_time": "2025-01-21T20:30:00+00:00",
        "available_at": "2025-01-21T18:30:00+00:00",
        "hold_days_min": 2,
        "hold_days_max": 10,
        "trailing_stop_atr_mult": 2.5,
        "expected_return": 0.05,
        "score": 0.8,
        "metadata": {"intel:pead_gap_z": 2.5},
    }
    document = {
        "data_provenance": "synthetic_fixture",
        "events": [event],
        "bars": {
            "MID1": [
                {
                    "timestamp": bar.timestamp.isoformat(),
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                }
                for bar in bars
            ]
        },
        "sgov": [],
        "universe": {
            "MID1": {
                "market_cap_usd": 1_500_000_000.0,
                "price": 100.0,
                "adv_usd": 8_000_000.0,
                "quoted_spread_bps": 8.0,
            }
        },
    }
    path = tmp_path / "alpaca.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    loaded = replays.load_alpaca_dataset(path)
    report = replays.run_alpaca_catalyst_replay(loaded)
    assert report.data_provenance == "synthetic_fixture"
    assert report.pit_violations_blocked == 0
    assert report.replay_events == 1
    assert report.trades[0]["entry_date"] > report.trades[0]["decision_time"][:10]


def test_json_loader_round_trips_a_synthetic_dataset(tmp_path, synthetic_hl):
    document = {
        "data_provenance": "synthetic_fixture",
        "coins": {
            coin: {
                "bars": [
                    {
                        "timestamp": bar.timestamp.isoformat(),
                        "open": bar.open,
                        "high": bar.high,
                        "low": bar.low,
                        "close": bar.close,
                        "funding_apr": bar.funding_apr,
                        "spread_bps": bar.spread_bps,
                    }
                    for bar in bars
                ]
            }
            for coin, bars in synthetic_hl.coins.items()
        },
    }
    path = tmp_path / "hl.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    loaded = replays.load_hl_dataset(path)
    direct = replays.run_hl_tsmom_replay(synthetic_hl)
    reloaded = replays.run_hl_tsmom_replay(loaded)
    assert reloaded.trade_count == direct.trade_count
    assert reloaded.net_expectancy_usd == pytest.approx(direct.net_expectancy_usd)
    assert reloaded.reproducibility_sha256() == direct.reproducibility_sha256()


def test_fetch_hl_live_history_handles_duplicate_in_progress_final_candle(monkeypatch):
    """Hyperliquid echoes the in-progress daily bar when cursor > bar open."""
    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=1, hours=3)
    day0_ms = int(start.timestamp() * 1000)
    day1_ms = int((start + timedelta(days=1)).timestamp() * 1000)
    candle_calls = 0

    def fake_transport(url, payload, timeout):
        nonlocal candle_calls
        if payload["type"] == "candleSnapshot":
            candle_calls += 1
            if candle_calls == 1:
                return [
                    {"t": day0_ms, "o": "100", "h": "102", "l": "99", "c": "101"},
                    {"t": day1_ms, "o": "101", "h": "103", "l": "100", "c": "102"},
                ]
            # Page 2 echoes the same in-progress day1 candle (t < cursor)
            return [{"t": day1_ms, "o": "101", "h": "103", "l": "100", "c": "102"}]
        if payload["startTime"] <= day0_ms:
            return [{"coin": "BTC", "time": day0_ms, "fundingRate": "0.00001"}]
        return []

    def _no_network(*_args, **_kwargs):
        raise AssertionError("pytest must never open a network socket")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    dataset = replays.fetch_hl_live_history(
        coins=("BTC",), start=start, end=end, transport=fake_transport
    )
    assert len(dataset.coins["BTC"]) == 2
    assert candle_calls == 2


def test_default_hl_transport_backs_off_on_http_429(monkeypatch):
    """HTTP 429 retries with bounded backoff and rate-limit sleeps."""
    import io
    import urllib.error

    attempts = 0
    sleeps: list[float] = []

    class _FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def fake_urlopen(req, timeout=30.0):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"")
            )
        return _FakeResp(b'[{"ok": true}]')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    out = replays._default_hl_transport(
        replays.HL_INFO_URL,
        {"type": "fundingHistory", "coin": "BTC", "startTime": 1, "endTime": 2},
        timeout=5.0,
        sleep_fn=sleeps.append,
    )
    assert out == [{"ok": True}]
    assert attempts == 3
    assert sleeps == [0.45, 1.0, 0.45, 2.0, 0.45]


def test_default_hl_transport_exhausts_429_retries_and_reraises(monkeypatch):
    """429 retries are strictly bounded and re-raise HTTPError on exhaustion."""
    import io
    import urllib.error

    attempts = 0
    sleeps: list[float] = []

    def always_429(req, timeout=30.0):
        nonlocal attempts
        attempts += 1
        raise urllib.error.HTTPError(
            req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"")
        )

    monkeypatch.setattr(urllib.request, "urlopen", always_429)
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        replays._default_hl_transport(
            replays.HL_INFO_URL,
            {"type": "fundingHistory", "coin": "BTC", "startTime": 1, "endTime": 2},
            timeout=5.0,
            sleep_fn=sleeps.append,
        )
    assert exc_info.value.code == 429
    assert attempts == replays._HL_MAX_429_RETRIES + 1
    assert sleeps == [0.45, 1.0, 0.45, 2.0, 0.45, 4.0, 0.45, 8.0, 0.45, 16.0, 0.45]


def test_fetch_hl_live_history_rejects_mid_range_duplicate_truncation(monkeypatch):
    """A duplicate page before end_ms - interval_ms must raise, never truncate."""
    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=300)
    day_ms = 86_400_000
    start_ms = int(start.timestamp() * 1000)
    calls = 0

    def truncated_transport(url, payload, timeout):
        nonlocal calls
        if payload["type"] == "candleSnapshot":
            calls += 1
            if calls == 1:
                return [
                    {
                        "t": start_ms + i * day_ms,
                        "o": "100",
                        "h": "102",
                        "l": "99",
                        "c": "101",
                    }
                    for i in range(100)
                ]
            # Echoes bar 99 (200 days short of end_ms)
            return [
                {
                    "t": start_ms + 99 * day_ms,
                    "o": "100",
                    "h": "102",
                    "l": "99",
                    "c": "101",
                }
            ]
        return []

    def _no_network(*_args, **_kwargs):
        raise AssertionError("pytest must never open a network socket")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    with pytest.raises(replays.ReplayDataError, match="did not advance"):
        replays.fetch_hl_live_history(
            coins=("BTC",), start=start, end=end, transport=truncated_transport
        )


def test_fetch_hl_live_history_rejects_page0_stall(monkeypatch):
    """A page-0 response whose max_stamp < start_ms must fail closed."""
    start = datetime(2025, 1, 10, tzinfo=UTC)
    end = start + timedelta(days=5)
    stale_ms = int((start - timedelta(days=2)).timestamp() * 1000)

    def stale_transport(url, payload, timeout):
        return [{"t": stale_ms, "o": "100", "h": "102", "l": "99", "c": "101"}]

    def _no_network(*_args, **_kwargs):
        raise AssertionError("pytest must never open a network socket")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    with pytest.raises(replays.ReplayDataError, match="did not advance"):
        replays.fetch_hl_live_history(
            coins=("BTC",), start=start, end=end, transport=stale_transport
        )
