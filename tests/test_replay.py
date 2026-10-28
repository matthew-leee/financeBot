"""Economic acceptance tests for the offline portfolio replay engine.

SPEC-W2-06 makes ``src/replay.py`` the ONLY accepted evidence path: decisions at
``t`` may only be filled at a bar STRICTLY after ``t``, costs are never zero by
default, and ``backtest.run_dual_backtest`` delegates here instead of owning a
fill loop. The causal invariants have dedicated tests at the bottom of this
module (``test_fill_is_strictly_after_decision`` and friends).
"""

from __future__ import annotations

import random
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import backtest
import config
from src.replay import (
    CostModel,
    SymbolRules,
    _causal_atr_bps,
    _execute_fill,
    assert_causal_fills,
    buy_and_hold_comparator,
    cash_baseline,
    constant_weight_targets,
    portfolio_metrics,
    replay_portfolio,
)

START = pd.Timestamp("2026-01-05 14:30", tz="UTC")


def make_bars(
    prices: list[float],
    *,
    symbol: str = "AAA",
    freq: str = "h",
    opens: list[float] | None = None,
    volume: float = 1_000.0,
) -> pd.DataFrame:
    index = pd.date_range(START, periods=len(prices), freq=freq)
    if opens is None:
        opens = [prices[0]] + prices[:-1]
    return pd.DataFrame(
        {
            "open": opens,
            "high": [max(o, c) for o, c in zip(opens, prices)],
            "low": [min(o, c) for o, c in zip(opens, prices)],
            "close": prices,
            "volume": [volume] * len(prices),
        },
        index=index,
    )


def targets(index: pd.DatetimeIndex, symbol: str, weight: float) -> pd.DataFrame:
    return pd.DataFrame({symbol: [float(weight)]}, index=pd.DatetimeIndex([index[0]]))


def test_zero_target_emits_full_exit_and_returns_all_cash() -> None:
    bars = make_bars([100.0, 110.0, 120.0, 130.0])
    schedule = pd.DataFrame({"AAA": [1.0, 0.0]}, index=bars.index[[0, 2]])

    result = replay_portfolio({"AAA": bars}, schedule, initial_cash=10_000.0, min_trade_notional=0.0)

    assert list(result.trades["side"]) == ["buy", "sell"]
    buy, sell = result.trades.iloc[0], result.trades.iloc[1]
    assert sell["timestamp"] == bars.index[3]
    assert sell["qty"] == pytest.approx(buy["qty"])
    final = result.equity_curve.iloc[-1]
    assert final["cash"] == pytest.approx(final["equity"])
    assert final["gross_exposure"] == pytest.approx(0.0)


def test_zero_target_on_first_decision_makes_no_phantom_sell() -> None:
    bars = make_bars([100.0, 101.0, 102.0])
    schedule = pd.DataFrame({"AAA": [0.0]}, index=[bars.index[0]])

    result = replay_portfolio({"AAA": bars}, schedule, initial_cash=1_000.0)

    assert result.trades.empty
    assert result.metrics["final_equity"] == pytest.approx(1_000.0)


def test_decision_is_executed_at_next_open_and_never_at_close() -> None:
    bars = make_bars([100.0, 200.0, 300.0], opens=[90.0, 111.0, 222.0])
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[0]])

    result = replay_portfolio({"AAA": bars}, schedule, initial_cash=10_000.0, min_trade_notional=0.0)

    trade = result.trades.iloc[0]
    assert trade["timestamp"] == bars.index[1]
    assert trade["reference_price"] == pytest.approx(bars.iloc[1]["open"])
    assert trade["reference_price"] != pytest.approx(bars.iloc[0]["close"])


def test_missing_open_defers_and_never_falls_back_to_close() -> None:
    bars = make_bars([100.0, 100.0, 100.0, 100.0])
    missing_bar = bars.drop(bars.index[1])
    other = make_bars([10.0, 10.0, 10.0, 10.0], symbol="BBB")
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[0]])

    result = replay_portfolio(
        {"AAA": missing_bar, "BBB": other},
        schedule,
        initial_cash=10_000.0,
        min_trade_notional=0.0,
    )

    assert len(result.trades) == 1
    assert result.trades.iloc[0]["timestamp"] == bars.index[2]
    assert result.trades.iloc[0]["reference_price"] == pytest.approx(bars.iloc[2]["open"])
    assert result.diagnostics["deferred_order_events"] >= 1


def test_sparse_off_grid_event_is_executed_once_at_first_later_open() -> None:
    bars = make_bars([100.0, 100.0, 100.0])
    event_ts = bars.index[0] + pd.Timedelta(minutes=5)
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[event_ts])

    result = replay_portfolio({"AAA": bars}, schedule, initial_cash=10_000.0, min_trade_notional=0.0)

    assert len(result.trades) == 1
    assert result.trades.iloc[0]["timestamp"] == bars.index[1]
    assert result.diagnostics["off_grid_target_events"] == 1


def test_sparse_target_events_do_not_rebalance_every_bar() -> None:
    bars = make_bars([100.0, 110.0, 120.0, 130.0, 140.0])
    schedule = pd.DataFrame({"AAA": [0.5]}, index=[bars.index[0]])

    result = replay_portfolio({"AAA": bars}, schedule, initial_cash=10_000.0, min_trade_notional=0.0)

    assert len(result.trades) == 1
    assert result.metrics["total_trades"] == 1


def test_full_rotation_sells_before_buys_and_keeps_cash_nonnegative() -> None:
    index = pd.date_range(START, periods=4, freq="h")
    bars = {
        "AAA": make_bars([100.0, 100.0, 100.0, 100.0], symbol="AAA"),
        "ZZZ": make_bars([50.0, 50.0, 50.0, 50.0], symbol="ZZZ"),
    }
    schedule = pd.DataFrame(
        {"AAA": [0.0, 1.0], "ZZZ": [1.0, 0.0]},
        index=index[[0, 1]],
    )

    result = replay_portfolio(
        bars,
        schedule,
        initial_cash=10_000.0,
        cost_model=CostModel(commission_bps=20.0, slippage_bps=20.0),
        min_trade_notional=0.0,
    )

    assert (result.equity_curve["cash"] >= -1e-9).all()
    rotation = result.trades[result.trades["timestamp"] == index[2]]
    assert list(rotation["side"]) == ["sell", "buy"]
    assert (result.equity_curve["gross_exposure"] <= result.equity_curve["equity"] + 1e-6).all()


def test_slippage_and_commission_are_both_in_costs_and_cash() -> None:
    bars = make_bars([100.0, 100.0, 100.0])
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[0]])
    costs = CostModel(commission_bps=10.0, slippage_bps=50.0, spread_bps=4.0)

    result = replay_portfolio({"AAA": bars}, schedule, initial_cash=10_000.0, cost_model=costs, min_trade_notional=0.0)

    trade = result.trades.iloc[0]
    # Half the quoted spread (2 bps) plus 50 bps of slippage move the buy price.
    assert trade["price"] == pytest.approx(trade["reference_price"] * 1.0052)
    assert trade["commission"] > 0.0
    assert trade["slippage"] > 0.0
    assert trade["spread"] > 0.0
    assert trade["total_cost"] == pytest.approx(
        trade["commission"] + trade["spread"] + trade["slippage"] + trade["venue_fee"]
    )
    assert result.metrics["total_commission"] == pytest.approx(trade["commission"])
    assert result.metrics["total_spread"] == pytest.approx(trade["spread"])
    assert result.metrics["total_slippage"] == pytest.approx(trade["slippage"])
    assert result.metrics["total_costs"] == pytest.approx(trade["total_cost"])


def test_first_fill_costs_reduce_return_from_initial_equity() -> None:
    bars = make_bars([100.0, 100.0])
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[0]])

    result = replay_portfolio(
        {"AAA": bars},
        schedule,
        initial_cash=10_000.0,
        cost_model=CostModel(commission_bps=10.0, slippage_bps=10.0),
        min_trade_notional=0.0,
    )

    assert result.metrics["total_return"] < 0.0
    assert result.equity_curve.iloc[-1]["equity"] < 10_000.0


def test_whole_share_and_minimum_order_rules_are_respected() -> None:
    bars = make_bars([100.0, 100.0, 100.0])
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[0]])
    rules = {"AAA": SymbolRules(fractional=False, min_order_notional=250.0)}

    result = replay_portfolio(
        {"AAA": bars},
        schedule,
        initial_cash=1_000.0,
        cost_model=CostModel(commission_bps=10.0),
        min_trade_notional=0.0,
        symbol_rules=rules,
    )

    assert len(result.trades) == 1
    assert result.trades.iloc[0]["qty"] == pytest.approx(9.0)


def test_bounded_participation_partially_fills_and_retries() -> None:
    bars = make_bars([100.0, 100.0, 100.0, 100.0], volume=2.0)
    schedule = pd.DataFrame({"AAA": [1.0, 0.0]}, index=bars.index[[0, 2]])
    rules = {"AAA": SymbolRules(max_participation=0.5)}

    result = replay_portfolio(
        {"AAA": bars},
        schedule,
        initial_cash=1_000.0,
        min_trade_notional=0.0,
        symbol_rules=rules,
    )

    buys = result.trades[result.trades["side"] == "buy"]
    assert len(buys) >= 2
    assert buys["qty"].sum() < 10.0
    sells = result.trades[result.trades["side"] == "sell"]
    assert not sells.empty
    assert result.diagnostics["pending_order_events"] >= 1


def test_missing_mark_uses_prior_close_and_reports_stale() -> None:
    aaa = make_bars([100.0, 101.0, 102.0])
    bbb = make_bars([50.0, 50.0], symbol="BBB")
    schedule = pd.DataFrame(
        {"AAA": [0.0], "BBB": [1.0]},
        index=[bbb.index[0]],
    )

    result = replay_portfolio(
        {"AAA": aaa, "BBB": bbb},
        schedule,
        initial_cash=1_000.0,
        min_trade_notional=0.0,
    )

    stale = result.equity_curve[result.equity_curve["timestamp"] == aaa.index[-1]].iloc[0]
    assert stale["stale_mark_symbols"] == "BBB"
    assert result.metrics["stale_mark_rows"] == 1


def test_buy_and_hold_comparator_has_one_initial_buy_and_no_rebalance() -> None:
    bars = make_bars([100.0, 110.0, 120.0, 130.0])

    result = buy_and_hold_comparator(
        {"AAA": bars},
        initial_cash=10_000.0,
        cost_model=CostModel(commission_bps=5.0, slippage_bps=5.0),
        min_trade_notional=0.0,
    )

    assert len(result.trades) == 1
    assert result.trades.iloc[0]["side"] == "buy"
    # SPEC-W2-06 I1: the decision is stamped at index[0] (its real as_of) and
    # therefore fills at index[1]'s open -- never at the decision bar.
    assert result.trades.iloc[0]["decision_time"] == bars.index[0]
    assert result.trades.iloc[0]["timestamp"] == bars.index[1]
    assert result.trades.iloc[0]["timestamp"] > result.trades.iloc[0]["decision_time"]
    assert result.metrics["total_trades"] == 1


def test_cash_baseline_is_flat_and_unaltered() -> None:
    index = pd.date_range(START, periods=4, freq="h")

    result = cash_baseline(index, initial_cash=2_500.0)

    assert (result.equity_curve["equity"] == 2_500.0).all()
    assert result.metrics["total_return"] == 0.0
    assert result.trades.empty


def test_negative_nan_and_infinite_targets_are_rejected() -> None:
    bars = make_bars([100.0, 100.0])
    for bad in (-0.1, np.nan, np.inf):
        schedule = pd.DataFrame({"AAA": [bad]}, index=[bars.index[0]])
        with pytest.raises(ValueError):
            replay_portfolio({"AAA": bars}, schedule)


def test_duplicate_or_bad_bar_timestamps_are_rejected() -> None:
    bars = make_bars([100.0, 100.0])
    duplicated = pd.concat([bars, bars.iloc[[0]]])
    with pytest.raises(ValueError):
        replay_portfolio({"AAA": duplicated}, targets(bars.index, "AAA", 1.0))

    bad = bars.copy()
    bad.index = pd.Index([bars.index[0], None])
    with pytest.raises(ValueError):
        replay_portfolio({"AAA": bad}, targets(bars.index, "AAA", 1.0))


def test_timezone_naive_index_is_normalized_once_to_utc() -> None:
    # A naive index has no tz: it is read ONCE as UTC wall clock, and decision
    # vs fill ordering is preserved rather than shifted by an implicit offset.
    naive = pd.date_range("2026-01-05 14:30", periods=3, freq="h")
    assert naive.tz is None
    bars = pd.DataFrame(
        {
            "open": [100.0, 110.0, 120.0],
            "close": [101.0, 111.0, 121.0],
            "volume": [1_000.0] * 3,
        },
        index=naive,
    )
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[naive[0]])

    result = replay_portfolio(
        {"AAA": bars}, schedule, initial_cash=10_000.0, min_trade_notional=0.0
    )

    trade = result.trades.iloc[0]
    assert trade["decision_time"] == pd.Timestamp(naive[0], tz="UTC")
    assert trade["timestamp"] == pd.Timestamp(naive[1], tz="UTC")
    assert trade["timestamp"] > trade["decision_time"]


def test_single_non_utc_zone_across_dst_is_accepted() -> None:
    # One consistent zone is NOT "mixed" just because its UTC offset changes:
    # a New York calendar spans EST and EDT and must still replay normally.
    index = pd.DatetimeIndex(
        ["2026-01-05 09:30", "2026-07-06 09:30"], tz="America/New_York"
    )
    bars = pd.DataFrame(
        {
            "open": [100.0, 110.0],
            "close": [101.0, 111.0],
            "volume": [1_000.0, 1_000.0],
        },
        index=index,
    )
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[index[0]])

    result = replay_portfolio(
        {"AAA": bars}, schedule, initial_cash=10_000.0, min_trade_notional=0.0
    )

    assert result.trades.iloc[0]["timestamp"] == index[1].tz_convert("UTC")


def test_mixed_timezone_bar_index_is_rejected() -> None:
    # Partially aware (naive + aware) and two distinct zones are both
    # ambiguous. Coercing either with utc=True would silently shift rows.
    naive_mix = pd.Index(
        [
            pd.Timestamp("2026-01-05 14:30"),
            pd.Timestamp("2026-01-05 15:30", tz="UTC"),
        ],
        dtype=object,
    )
    zone_mix = pd.Index(
        [
            pd.Timestamp("2026-01-05 14:30", tz="UTC"),
            pd.Timestamp("2026-01-05 17:30", tz="Europe/Berlin"),
        ],
        dtype=object,
    )

    for index in (naive_mix, zone_mix):
        bars = pd.DataFrame(
            {
                "open": [100.0, 110.0],
                "close": [101.0, 111.0],
                "volume": [1_000.0, 1_000.0],
            },
            index=index,
        )
        with pytest.raises(ValueError, match="mix timezones"):
            replay_portfolio(
                {"AAA": bars},
                pd.DataFrame({"AAA": [1.0]}, index=[pd.Timestamp("2026-01-05", tz="UTC")]),
                initial_cash=10_000.0,
            )


def test_mixed_timezone_targets_are_rejected() -> None:
    bars = make_bars([100.0, 110.0])
    mixed_targets = pd.DataFrame(
        {"AAA": [1.0, 1.0]},
        index=pd.Index(
            [
                pd.Timestamp("2026-01-05 14:30", tz="UTC"),
                pd.Timestamp("2026-01-05 16:30", tz="Europe/Berlin"),
            ],
            dtype=object,
        ),
    )

    with pytest.raises(ValueError, match="mix timezones"):
        replay_portfolio({"AAA": bars}, mixed_targets, initial_cash=10_000.0)


def test_bad_prices_and_duplicate_decisions_are_rejected() -> None:
    bars = make_bars([100.0, 100.0])
    schedule = pd.DataFrame({"AAA": [1.0, 1.0]}, index=[bars.index[0], bars.index[0]])
    with pytest.raises(ValueError):
        replay_portfolio({"AAA": bars}, schedule)

    broken = bars.copy()
    broken.loc[broken.index[1], "open"] = np.inf
    with pytest.raises(ValueError):
        replay_portfolio({"AAA": broken}, targets(bars.index, "AAA", 1.0))


def test_gross_cap_clamps_row_and_rejects_leverage_parameters() -> None:
    aaa = make_bars([100.0, 100.0, 100.0], symbol="AAA")
    bbb = make_bars([100.0, 100.0, 100.0], symbol="BBB")
    schedule = pd.DataFrame({"AAA": [1.0], "BBB": [1.0]}, index=[aaa.index[0]])

    result = replay_portfolio(
        {"AAA": aaa, "BBB": bbb},
        schedule,
        initial_cash=1_000.0,
        max_gross_exposure=1.0,
        min_trade_notional=0.0,
    )

    assert result.equity_curve["gross_exposure"].max() <= 1_000.0 + 1e-6
    with pytest.raises(ValueError):
        replay_portfolio({"AAA": aaa}, targets(aaa.index, "AAA", 1.0), max_gross_exposure=1.5)


def test_metrics_adapter_includes_initial_equity_and_periods() -> None:
    bars = make_bars([100.0, 110.0, 120.0])
    result = replay_portfolio(
        {"AAA": bars},
        targets(bars.index, "AAA", 1.0),
        initial_cash=10_000.0,
        periods_per_year=365.0,
        min_trade_notional=0.0,
    )

    assert result.metrics["periods_per_year"] == 365.0
    assert result.metrics["initial_equity"] == 10_000.0
    assert result.metrics["final_equity"] > 10_000.0
    assert result.metrics["returns_observations"] == len(bars)


def test_replay_is_deterministic_and_respects_no_shorting() -> None:
    bars = make_bars([100.0, 90.0, 80.0, 70.0])
    schedule = pd.DataFrame({"AAA": [1.0, 0.0]}, index=bars.index[[0, 2]])
    costs = CostModel(commission_bps=2.0, slippage_bps=3.0)

    first = replay_portfolio({"AAA": bars}, schedule, initial_cash=5_000.0, cost_model=costs, min_trade_notional=0.0)
    second = replay_portfolio({"AAA": bars}, schedule, initial_cash=5_000.0, cost_model=costs, min_trade_notional=0.0)

    pd.testing.assert_frame_equal(first.trades, second.trades)
    pd.testing.assert_frame_equal(first.equity_curve, second.equity_curve)
    assert first.metrics == second.metrics
    assert (first.equity_curve["net_exposure"] >= -1e-9).all()


def test_empty_inputs_and_flat_replay_are_fail_safe() -> None:
    bars = make_bars([100.0, 100.0, 100.0])
    with pytest.raises(ValueError):
        replay_portfolio({}, targets(bars.index, "AAA", 1.0))

    flat = replay_portfolio({"AAA": bars}, targets(bars.index, "AAA", 0.0), initial_cash=1_000.0)
    assert flat.trades.empty
    assert flat.metrics["sharpe"] == 0.0
    assert flat.metrics["final_equity"] == pytest.approx(1_000.0)


# ---------------------------------------------------------------------------
# SPEC-W2-06 -- causal fills, determinism, delegation, cost opt-in
# ---------------------------------------------------------------------------


def test_fill_is_strictly_after_decision() -> None:
    """Property-style: over random schedules, NO fill may share a bar with its
    decision (invariant I1)."""
    rng = random.Random(20260601)
    bars_index = pd.date_range(START, periods=8, freq="h")
    for _ in range(30):
        bars = make_bars([100.0 + rng.uniform(-3.0, 3.0) for _ in range(8)])
        stamps = sorted(rng.sample(list(bars_index), rng.randint(1, 4)))
        schedule = pd.DataFrame(
            {"AAA": [rng.choice([0.0, 0.25, 0.5, 1.0]) for _ in stamps]},
            index=pd.DatetimeIndex(stamps),
        )
        result = replay_portfolio(
            {"AAA": bars},
            schedule,
            initial_cash=10_000.0,
            min_trade_notional=0.0,
        )

        assert_causal_fills(result.trades)
        for _, trade in result.trades.iterrows():
            assert pd.Timestamp(trade["timestamp"]) > pd.Timestamp(trade["decision_time"])


def test_same_bar_fill_is_rejected() -> None:
    bars = make_bars([100.0, 110.0, 120.0])
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[0]])

    result = replay_portfolio(
        {"AAA": bars}, schedule, initial_cash=10_000.0, min_trade_notional=0.0
    )

    # The decision at bar 0 fills at bar 1 -- never at its own bar.
    trade = result.trades.iloc[0]
    assert trade["decision_time"] == bars.index[0]
    assert trade["timestamp"] == bars.index[1]

    # A blotter that claims a same-bar fill is refused outright.
    forged = result.trades.copy()
    forged.loc[forged.index[0], "timestamp"] = forged.loc[forged.index[0], "decision_time"]
    with pytest.raises(RuntimeError, match="non-causal fill"):
        assert_causal_fills(forged)

    backwards = result.trades.copy()
    backwards.loc[backwards.index[0], "timestamp"] = bars.index[0] - pd.Timedelta(hours=1)
    with pytest.raises(RuntimeError, match="non-causal fill"):
        assert_causal_fills(backwards)


def test_pending_order_retries_next_open() -> None:
    # AAA has no bar at index[1]; the order must stay pending and fill at the
    # NEXT available open -- never at the decision bar's close.
    bars = make_bars([100.0, 101.0, 102.0, 103.0])
    gap = bars.drop(bars.index[1])
    other = make_bars([10.0, 10.0, 10.0, 10.0], symbol="BBB")
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[0]])

    result = replay_portfolio(
        {"AAA": gap, "BBB": other},
        schedule,
        initial_cash=10_000.0,
        min_trade_notional=0.0,
    )

    assert len(result.trades) == 1
    trade = result.trades.iloc[0]
    assert trade["timestamp"] == bars.index[2]
    assert trade["reference_price"] == pytest.approx(bars.iloc[2]["open"])
    assert trade["reference_price"] != pytest.approx(bars.iloc[0]["close"])
    assert trade["timestamp"] > trade["decision_time"]
    assert result.diagnostics["deferred_order_events"] >= 1
    assert any(result.orders["reason"] == "missing_open")


def test_deterministic_replay() -> None:
    bars = make_bars([100.0, 105.0, 95.0, 110.0, 100.0])
    schedule = pd.DataFrame({"AAA": [0.5, 0.0]}, index=bars.index[[0, 2]])
    costs = CostModel(spread_bps=4.0, commission_bps=2.0, slippage_bps=3.0)

    first = replay_portfolio(
        {"AAA": bars}, schedule, initial_cash=5_000.0, cost_model=costs
    )
    second = replay_portfolio(
        {"AAA": bars}, schedule, initial_cash=5_000.0, cost_model=costs
    )

    pd.testing.assert_frame_equal(first.trades, second.trades)
    pd.testing.assert_frame_equal(first.equity_curve, second.equity_curve)
    pd.testing.assert_frame_equal(first.orders, second.orders)
    assert first.metrics == second.metrics
    assert first.diagnostics == second.diagnostics


class _StubAllocation:
    rows = {"AAA": SimpleNamespace(symbol="AAA", target_weight=0.5)}


class _StubStrategist:
    def __init__(self) -> None:
        self.calls: list = []

    def generate_allocation(self, *, as_of):
        self.calls.append(as_of)
        return _StubAllocation()


def _panel() -> pd.DataFrame:
    timestamps = pd.date_range(START, periods=4, freq="h")
    return pd.DataFrame(
        {
            "timestamp": list(timestamps) + list(timestamps),
            "symbol": ["AAA"] * 4 + ["BBB"] * 4,
            "open": [100.0, 101.0, 102.0, 103.0] * 2,
            "close": [101.0, 102.0, 103.0, 104.0] * 2,
            "volume": [1_000.0] * 8,
        }
    )


def test_legacy_backtest_delegates_to_replay(monkeypatch) -> None:
    """`run_dual_backtest` owns NO fill loop: it builds a causal schedule and
    calls `replay_portfolio` exactly once (SPEC-W2-06 I2)."""
    import src.replay as replay_module

    calls: list = []
    sentinel = object()

    def spy(bars_by_symbol, targets, **kwargs):
        calls.append((bars_by_symbol, targets, kwargs))
        return sentinel

    monkeypatch.setattr(replay_module, "replay_portfolio", spy)
    strategist = _StubStrategist()

    result = backtest.run_dual_backtest(
        price_panel=_panel(), strategist=strategist, initial_cash=10_000.0
    )

    assert result is sentinel
    assert len(calls) == 1
    bars_by_symbol, targets, kwargs = calls[0]
    assert set(bars_by_symbol) == {"AAA", "BBB"}
    assert kwargs["initial_cash"] == 10_000.0
    # The schedule is causal WITHOUT timestamp laundering: every decision stamp
    # is a REAL bar timestamp (no ``-1 ns`` offset), so the replay engine can
    # only execute it at a strictly later bar.
    bar_timestamps = {
        stamp for frame in bars_by_symbol.values() for stamp in frame.index
    }
    assert set(targets.index).issubset(bar_timestamps)
    assert all(stamp.nanosecond == 0 for stamp in targets.index)
    first_bar = min(frame.index.min() for frame in bars_by_symbol.values())
    assert (targets.index >= first_bar).all()
    assert list(targets.columns) == ["AAA"]
    assert targets.iloc[0]["AAA"] == pytest.approx(0.5)


def test_zero_cost_model_requires_explicit_opt_in() -> None:
    # An accidentally free book cannot even be constructed.
    with pytest.raises(ValueError, match="all-zero"):
        CostModel(spread_bps=0.0, commission_bps=0.0, slippage_bps=0.0)

    # The default research model charges real costs...
    default = CostModel()
    assert default.is_zero_cost is False
    assert default.evidence_valid is True

    # ...and the explicit fixture is labelled invalid evidence everywhere.
    bars = make_bars([100.0, 100.0, 110.0])
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[0]])
    result = replay_portfolio(
        {"AAA": bars},
        schedule,
        initial_cash=1_000.0,
        cost_model=CostModel.zero_costs(),
    )

    assert result.metrics["evidence_valid"] is False
    assert result.diagnostics["evidence_valid"] is False
    assert result.diagnostics["cost_inputs"]["is_zero_cost"] is True
    assert result.trades.iloc[0]["total_cost"] == pytest.approx(0.0)


def test_portfolio_metrics_drawdown_and_manual_portfolio_sharpe() -> None:
    equity = pd.Series([100.0, 120.0, 90.0, 150.0])

    metrics = portfolio_metrics(equity, periods_per_year=252.0)

    assert metrics["max_drawdown"] == pytest.approx(90.0 / 120.0 - 1.0)
    assert metrics["total_return"] == pytest.approx(0.5)
    assert metrics["final_equity"] == pytest.approx(150.0)


def test_constant_weight_targets_is_a_single_event() -> None:
    bars = make_bars([100.0, 110.0, 120.0])
    schedule = constant_weight_targets(bars.index, ["AAA"], 1.0)

    assert len(schedule) == 1
    assert schedule.index[0] == bars.index[0]
    result = replay_portfolio({"AAA": bars}, schedule, initial_cash=1_000.0, min_trade_notional=0.0)
    assert len(result.trades) == 1


# ---------------------------------------------------------------------------
# SPEC-W2-06 I1: the ACTUAL decision as_of is strictly before every fill
# ---------------------------------------------------------------------------


class _MultiDayAllocation:
    def __init__(self, weight: float) -> None:
        self.rows = {"AAA": SimpleNamespace(symbol="AAA", target_weight=weight)}


class _RecordingStrategist:
    """Records the ACTUAL ``as_of`` it was asked to decide at."""

    def __init__(self, weight: float = 1.0) -> None:
        self._weight = weight
        self.as_of_calls: list[pd.Timestamp] = []

    def generate_allocation(self, *, as_of):
        self.as_of_calls.append(pd.Timestamp(as_of))
        return _MultiDayAllocation(self._weight)


def _multi_day_panel(*, days: int = 4, per_day: int = 3) -> pd.DataFrame:
    index = pd.date_range(
        "2026-06-01 14:30", periods=days * per_day, freq="1h", tz="UTC"
    )
    rows = []
    for position, stamp in enumerate(index):
        rows.append(
            {
                "timestamp": stamp,
                "symbol": "AAA",
                "open": 100.0 + position,
                "close": 100.5 + position,
                "volume": 5_000.0,
            }
        )
    return pd.DataFrame(rows)


def test_multi_day_dual_backtest_actual_as_of_is_strictly_before_every_fill() -> None:
    """The recorded decision stamp is the REAL ``as_of``, never backdated.

    Over a multi-day panel the strategist is asked to decide at each day's first
    bar. Every fill must be priced at a bar strictly after that *actual* as_of
    (not merely after a ``-1 ns`` laundered copy of it), which is what
    ``fill_time > actual_as_of`` means.
    """
    panel = _multi_day_panel()
    bar_stamps = set(pd.to_datetime(panel["timestamp"], utc=True))
    strategist = _RecordingStrategist()

    result = backtest.run_dual_backtest(
        price_panel=panel,
        strategist=strategist,
        initial_cash=10_000.0,
        min_trade_notional=0.0,
    )

    assert_causal_fills(result.trades)
    assert strategist.as_of_calls, "the strategist must be asked to decide"
    # 1) No decision timestamp is a shifted copy of a bar: every as_of is a real
    #    bar timestamp with a zero nanosecond component.
    for as_of in strategist.as_of_calls:
        assert as_of.nanosecond == 0
        assert as_of.tz_convert("UTC") in bar_stamps
    # 2) One decision per trading day, all distinct.
    assert len({as_of.date() for as_of in strategist.as_of_calls}) == len(
        strategist.as_of_calls
    )

    # 3) The invariant: for every fill, the ACTUAL as_of that produced it is
    #    strictly earlier than the fill time (a multi-day panel must exercise
    #    more than one decision day, otherwise the test proves nothing).
    assert not result.trades.empty
    assert len(set(pd.to_datetime(result.trades["decision_time"]).dt.date)) > 1
    for _, trade in result.trades.iterrows():
        actual_as_of = pd.Timestamp(trade["decision_time"])
        fill_time = pd.Timestamp(trade["timestamp"])
        assert actual_as_of.nanosecond == 0
        assert actual_as_of in strategist.as_of_calls
        assert actual_as_of < fill_time


def test_multi_day_simulate_decisions_precede_their_fills() -> None:
    """``simulate`` delegates to the replay engine, so its fills are next-bar."""

    class _AlwaysBuy:
        def predict_up_proba(self, features_row: pd.DataFrame) -> float:
            return 0.95

    index = pd.date_range("2026-06-01 14:00", periods=60, freq="2h", tz="UTC")
    # A monotone series makes every down-day count zero, so the RSI feature is
    # undefined; a small oscillation keeps every legacy feature well-defined.
    close = pd.Series(
        [
            100.0 + 0.35 * np.sin(position / 2.0) + 0.02 * position
            for position in range(len(index))
        ],
        index=index,
    )
    bars = pd.DataFrame(
        {
            "open": close - 0.4,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            # Volume must vary: a constant series has zero variance, so the
            # volume_z_24 feature is NaN and build_features().dropna() is empty.
            "volume": [10_000.0 + (i % 7) * 250.0 for i in range(len(index))],
        },
        index=index,
    )
    sentiment = pd.DataFrame(
        {
            "date": sorted({pd.Timestamp(ts).date() for ts in index}),
            "ticker": ["SPY"] * len({pd.Timestamp(ts).date() for ts in index}),
            "score": [9.0] * len({pd.Timestamp(ts).date() for ts in index}),
        }
    )

    trades = backtest.simulate(bars, _AlwaysBuy(), sentiment, "SPY", min_score=5.0)

    assert not trades.empty
    decisions = pd.to_datetime(trades["decision_time"], utc=True)
    fills = pd.to_datetime(trades["timestamp"], utc=True)
    assert (fills > decisions).all()
    # The decision bar is the bar whose features produced the order; every fill
    # is priced at its own bar's open, strictly after that decision.
    for decision, fill, price in zip(decisions, fills, trades["price"]):
        assert decision in list(index)
        assert fill in list(index)
        assert fill > decision
        assert price == pytest.approx(round(float(bars.loc[fill, "open"]), 6))


def test_backtest_result_alias_is_the_replay_result() -> None:
    """SPEC-W2-06 I5: ``from backtest import BacktestResult`` must work.

    ``backtest.py`` no longer owns fill logic, so its public result name is an
    alias of the canonical :class:`src.replay.ReplayResult` -- never a
    divergent copy that could quietly reintroduce a second evidence path.
    """
    from backtest import BacktestResult
    from src.replay import BacktestResult as ReplayBacktestResult
    from src.replay import ReplayResult

    assert BacktestResult is ReplayResult
    assert ReplayBacktestResult is ReplayResult


# ---------------------------------------------------------------------------
# SPEC-W2-04 I6 (defect F2): the replay pays the LIVE ATR-scaled slippage
# ---------------------------------------------------------------------------


def _range_bars(
    *,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
    closes: list[float] | None = None,
) -> pd.DataFrame:
    """Four flat-$100 bars whose WICKS (not closes) carry the volatility."""
    index = pd.date_range(START, periods=4, freq="h")
    return pd.DataFrame(
        {
            "open": [100.0] * 4,
            "high": highs if highs is not None else [100.0, 110.0, 100.0, 100.0],
            "low": lows if lows is not None else [100.0, 90.0, 100.0, 100.0],
            "close": closes if closes is not None else [100.0] * 4,
            "volume": [1_000.0] * 4,
        },
        index=index,
    )


def _atr_cost_model(**overrides: float) -> CostModel:
    params = dict(
        spread_bps=4.0,
        commission_bps=0.0,
        slippage_bps=config.SLIPPAGE_MIN_BPS,
        k_atr=config.SLIPPAGE_ATR_COEFF,
        venue_fee_bps=0.0,
    )
    params.update(overrides)
    return CostModel(**params)


def test_atr_slippage_is_imported_from_the_live_hurdle() -> None:
    """The ATR term is ONE implementation: ``src.edge.slippage_per_side_bps``."""
    from src.edge import SymbolCostModel, slippage_per_side_bps

    live = SymbolCostModel()
    replay = _atr_cost_model(
        commission_bps=live.commission_bps,
        slippage_bps=live.slippage_min_bps,
        k_atr=live.k_atr,
        venue_fee_bps=live.venue_fee_bps,
        safety_margin_bps=live.safety_margin_bps,
    )

    for atr_bps in (None, 0.0, 5.0, 500.0):
        assert replay.slippage_bps_for("AAA", atr_bps=atr_bps) == pytest.approx(
            slippage_per_side_bps(
                atr_bps, min_bps=live.slippage_min_bps, k_atr=live.k_atr
            ),
            abs=1e-9,
        )
        assert replay.round_trip_cost_bps("AAA", atr_bps=atr_bps) == pytest.approx(
            live.all_in_round_trip_bps(spread_bps=4.0, atr_bps=atr_bps, symbol="AAA"),
            abs=1e-9,
        )

    # A zero ATR pays the FLOOR, never zero; a high ATR pays the volatility
    # term (plus the spread charged once and the safety margin charged once).
    base = 4.0 + 2.0 * config.SLIPPAGE_MIN_BPS + live.safety_margin_bps
    assert replay.round_trip_cost_bps("AAA", atr_bps=0.0) == pytest.approx(base)
    assert replay.round_trip_cost_bps("AAA", atr_bps=500.0) == pytest.approx(
        base - 2.0 * config.SLIPPAGE_MIN_BPS
        + 2.0 * config.SLIPPAGE_ATR_COEFF * 500.0
    )
    # k_atr=0.0 is the flat-floor model (used by explicit zero-cost fixtures).
    flat = _atr_cost_model(k_atr=0.0)
    assert flat.round_trip_cost_bps("AAA", atr_bps=500.0) == pytest.approx(
        flat.round_trip_cost_bps("AAA")
    )
    # A negative/non-finite coefficient is a programming error, not a discount.
    with pytest.raises(ValueError):
        CostModel(k_atr=-0.1)
    with pytest.raises(ValueError):
        CostModel(k_atr=float("nan"))


def test_execution_price_charges_the_supplied_atr() -> None:
    costs = _atr_cost_model()

    # Floor only (no ATR supplied): half the 4 bps spread + the 2 bps floor.
    assert costs.execution_price("buy", 100.0) == pytest.approx(100.0 * 1.0004)
    # 500 bps ATR: half-spread 2 + 0.10 * 500 = 52 bps of one-way impact.
    assert costs.execution_price("buy", 100.0, atr_bps=500.0) == pytest.approx(
        100.0 * 1.0052
    )
    assert costs.execution_price("sell", 100.0, atr_bps=500.0) == pytest.approx(
        100.0 * 0.9948
    )

    trade = _execute_fill(
        decision_time=pd.date_range(START, periods=4, freq="h")[1],
        ts=pd.date_range(START, periods=4, freq="h")[2],
        symbol="AAA",
        side="buy",
        qty=10.0,
        reference_price=100.0,
        costs=costs,
        target_weight=1.0,
        atr_bps=500.0,
    )

    assert trade["price"] == pytest.approx(100.52)
    # The attributed slippage column reflects the ATR term actually paid.
    assert trade["slippage"] == pytest.approx(10.0 * 100.0 * 50.0 / 10_000.0)
    assert trade["spread"] == pytest.approx(10.0 * 100.0 * 2.0 / 10_000.0)
    assert trade["total_cost"] == pytest.approx(
        trade["commission"] + trade["spread"] + trade["slippage"] + trade["venue_fee"]
    )


def test_replay_prices_a_volatile_fill_with_the_causal_atr() -> None:
    """The fill pays the ATR that was KNOWN at the decision, not the fill bar's."""
    from src.replay import _causal_atr_bps

    bars = _range_bars()
    # Decision on the wide-wick bar (index[1]); fill at index[2]'s open.
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[1]])

    result = replay_portfolio(
        {"AAA": bars},
        schedule,
        initial_cash=1_000.0,
        cost_model=_atr_cost_model(),
        min_trade_notional=0.0,
    )

    trade = result.trades.iloc[0]
    assert trade["timestamp"] == bars.index[2]
    # Known at index[1]: TR of the wick bar is 20 bps of $100 => 2000 bps range,
    # averaged with the flat first bar => 1000 bps ATR, 100 bps per-side impact.
    assert _causal_atr_bps(bars, bars.index[1]) == pytest.approx(1_000.0)
    assert trade["price"] == pytest.approx(100.0 * 1.0102)
    assert trade["slippage"] == pytest.approx(trade["qty"] * 100.0 * 100.0 / 10_000.0)

    # Look-ahead guard: changing ONLY bars at/after the fill cannot change the
    # price of that fill, because their volatility was not knowable yet.
    future_shock = _range_bars(
        highs=[100.0, 110.0, 400.0, 400.0],
        lows=[100.0, 90.0, 10.0, 10.0],
    )
    same = replay_portfolio(
        {"AAA": future_shock},
        schedule,
        initial_cash=1_000.0,
        cost_model=_atr_cost_model(),
        min_trade_notional=0.0,
    )
    assert same.trades.iloc[0]["price"] == pytest.approx(trade["price"])
    assert same.trades.iloc[0]["slippage"] == pytest.approx(trade["slippage"])

    # A wider DECISION bar does raise the price: the ATR is really being used.
    wider = _range_bars(highs=[100.0, 120.0, 100.0, 100.0], lows=[100.0, 80.0, 100.0, 100.0])
    repriced = replay_portfolio(
        {"AAA": wider},
        schedule,
        initial_cash=1_000.0,
        cost_model=_atr_cost_model(),
        min_trade_notional=0.0,
    )
    assert repriced.trades.iloc[0]["price"] > trade["price"]


def test_replay_falls_back_to_the_slippage_floor_without_history() -> None:
    """No causal ATR available => the FLOOR, never a free fill."""
    from src.replay import _causal_atr_bps

    bars = _range_bars()
    costs = _atr_cost_model()
    # The first bar has no prior close, so only that bar is known: no ATR.
    assert _causal_atr_bps(bars, bars.index[0]) is None

    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[0]])
    result = replay_portfolio(
        {"AAA": bars},
        schedule,
        initial_cash=1_000.0,
        cost_model=costs,
        min_trade_notional=0.0,
    )

    trade = result.trades.iloc[0]
    assert trade["price"] == pytest.approx(costs.execution_price("buy", 100.0))
    assert trade["slippage"] == pytest.approx(
        trade["qty"] * 100.0 * config.SLIPPAGE_MIN_BPS / 10_000.0
    )


def test_zero_cost_fixture_stays_free_on_a_volatile_bar() -> None:
    """``CostModel.zero_costs()`` charges nothing even with a non-zero ATR."""
    bars = _range_bars()
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[1]])

    result = replay_portfolio(
        {"AAA": bars},
        schedule,
        initial_cash=1_000.0,
        cost_model=CostModel.zero_costs(),
        min_trade_notional=0.0,
    )

    trade = result.trades.iloc[0]
    assert trade["price"] == pytest.approx(100.0)
    assert trade["total_cost"] == pytest.approx(0.0)
    assert result.diagnostics["evidence_valid"] is False


def _close_only_bars(closes: list[float] | None = None) -> pd.DataFrame:
    """Bars with NO range evidence: open/close only (the ablation fixture shape)."""
    index = pd.date_range(START, periods=4, freq="h")
    series = closes if closes is not None else [100.0, 130.0, 90.0, 95.0]
    return pd.DataFrame(
        {
            "open": series,
            "close": series,
            "volume": [1_000.0] * len(series),
        },
        index=index,
    )


def test_causal_atr_is_undefined_without_range_evidence() -> None:
    """Lead F2: a close-only frame has NO honest ATR -- never a fabricated one.

    Deriving a "range" from close-to-close moves double-counts the very move a
    signal trades on (and silently repriced every fill of a close-only fixture).
    ``None`` makes the cost model charge its slippage FLOOR instead.
    """
    bars = _close_only_bars()

    for as_of in bars.index:
        assert _causal_atr_bps(bars, as_of) is None

    costs = _atr_cost_model()
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[bars.index[1]])
    result = replay_portfolio(
        {"AAA": bars},
        schedule,
        initial_cash=1_000.0,
        cost_model=costs,
        min_trade_notional=0.0,
    )

    trade = result.trades.iloc[0]
    # The fill pays ONLY the half-spread + slippage FLOOR (no ATR term at all).
    assert trade["price"] == pytest.approx(
        costs.execution_price("buy", float(bars["open"].iloc[2]))
    )
    assert trade["slippage"] == pytest.approx(
        trade["qty"] * float(bars["open"].iloc[2]) * config.SLIPPAGE_MIN_BPS / 10_000.0
    )


def test_causal_atr_prefers_a_published_atr_bps_column() -> None:
    """A frame that PUBLISHES ``atr_bps`` is used verbatim (no re-derivation)."""
    index = pd.date_range(START, periods=4, freq="h")
    bars = pd.DataFrame(
        {
            "open": [100.0] * 4,
            "close": [100.0] * 4,
            "atr_bps": [100.0, 200.0, 200.0, 9_999.0],
            "volume": [1_000.0] * 4,
        },
        index=index,
    )

    # Causal mean of the bars at or before the stamp; the 9999 bps bar at the
    # END can never affect an earlier decision.
    assert _causal_atr_bps(bars, index[1]) == pytest.approx(150.0)
    assert _causal_atr_bps(bars, index[2]) == pytest.approx(500.0 / 3.0)
    assert _causal_atr_bps(bars, index[0]) is None  # one bar is not a statistic


def test_replay_precomputes_the_causal_atr_once_per_symbol(monkeypatch) -> None:
    """Performance contract: the ATR series is built BEFORE the bar loop.

    The retired implementation sliced + converted the whole history on every
    bar (O(bars^2) and only apparently causal).
    """
    from src import replay as replay_module

    calls: list[str] = []
    original = replay_module._causal_atr_series

    def _counting(frame, lookback=replay_module.ATR_LOOKBACK_BARS):
        calls.append(frame.index[0].isoformat())
        return original(frame, lookback=lookback)

    monkeypatch.setattr(replay_module, "_causal_atr_series", _counting)

    bars_by_symbol = {
        "AAA": _range_bars(),
        "BBB": _range_bars(),
    }
    schedule = pd.DataFrame(
        {"AAA": [0.5], "BBB": [0.5]},
        index=[bars_by_symbol["AAA"].index[0], bars_by_symbol["AAA"].index[2]],
    )
    replay_portfolio(
        bars_by_symbol,
        schedule,
        initial_cash=1_000.0,
        cost_model=_atr_cost_model(),
        min_trade_notional=0.0,
    )

    assert len(calls) == len(bars_by_symbol)  # once per symbol, not per bar/event


# ---------------------------------------------------------------------------
# Sub-task 0A-4a: the replay pays the LIVE crypto commission and never inherits
# an older bar's ATR for a corrupt decision bar
# ---------------------------------------------------------------------------


def test_replay_commission_uses_the_live_symbol_lookup() -> None:
    """I6: ``CostModel`` charges exactly what ``SymbolCostModel`` charges.

    A bare ``per_symbol_commission_bps`` dict lookup made a default crypto pair
    commission-free in replay (0 bps) while the live hurdle charged 15 bps per
    side -- a 30 bps round-trip advantage invented by the research path.
    """
    from src.edge import SymbolCostModel

    replay_model = CostModel(
        spread_bps=4.0,
        slippage_bps=config.SLIPPAGE_MIN_BPS,
        safety_margin_bps=config.TRADE_SAFETY_MARGIN_BPS,
        venue_fee_bps=0.0,
    )
    live_model = replay_model.to_symbol_cost_model()

    for symbol in ("BTC/USD", "btc-usd", "BTC-USD", "eth/usd"):
        assert replay_model.commission_bps_for(symbol) == pytest.approx(
            config.CRYPTO_COMMISSION_BPS
        )
        assert replay_model.commission_bps_for(symbol) == pytest.approx(
            SymbolCostModel().commission_bps_for(symbol)
        )
    # Equities keep the (zero) equity commission on both sides.
    for symbol in ("AAA", "SPY"):
        assert replay_model.commission_bps_for(symbol) == pytest.approx(
            config.EQUITY_COMMISSION_BPS
        )

    # The whole round trip agrees: 4 spread + 2*(15 commission + 2 slippage)
    # + 5 safety = 43 bps on BOTH paths.
    for symbol in ("BTC/USD", "btc-usd"):
        assert replay_model.round_trip_cost_bps(symbol) == pytest.approx(43.0)
        assert replay_model.round_trip_cost_bps(symbol) == pytest.approx(
            live_model.all_in_round_trip_bps(spread_bps=4.0, symbol=symbol)
        )

    # An explicit override still wins, under either spelling.
    overridden = CostModel(per_symbol_commission_bps={"BTC/USD": 7.5})
    assert overridden.commission_bps_for("BTC-USD") == pytest.approx(7.5)


def test_replay_atr_lookup_agrees_with_the_live_hurdle_on_a_corrupt_bar() -> None:
    """0A-4a: a corrupt decision bar is UNKNOWN on both paths, never inherited.

    ``Series.asof`` skips NaN, so the precomputed rolling-ATR lookup used to
    return an OLDER bar's ATR for a bar whose high/low/close is missing, while
    ``src.edge.causal_atr_bps`` returned ``None`` for the same stamp. The replay
    therefore priced a fill with volatility the live hurdle refused to claim.
    """
    from src.edge import causal_atr_bps
    from src.replay import _asof_value, _causal_atr_series

    index = pd.date_range(START, periods=5, freq="h")
    # ``replay_portfolio`` refuses a NaN/non-positive CLOSE outright, so the
    # reachable corruption is a missing RANGE (high/low) on an otherwise valid
    # bar -- exactly the case ``rolling.mean(min_periods=2)`` averaged around.
    bars = pd.DataFrame(
        {
            "open": [100.0] * 5,
            "high": [100.5, 101.5, float("nan"), 102.5, 103.5],
            "low": [99.5, 100.5, float("nan"), 101.5, 102.5],
            "close": [100.0, 101.0, 102.0, 102.0, 103.0],
            "volume": [1_000.0] * 5,
        },
        index=index,
    )
    series = _causal_atr_series(bars)

    # Bars 0-1 are real: the rolling ATR at bar 1 is known on both paths.
    assert _asof_value(series, index[1]) == pytest.approx(
        causal_atr_bps(bars, index[1])
    )
    # Bar 2 has no range evidence of its own: every path must say UNKNOWN,
    # never the average of bars 0-1.
    assert _causal_atr_bps(bars, index[2]) is None
    assert causal_atr_bps(bars, index[2]) is None
    assert _asof_value(series, index[2]) is None

    # The fill still happens, paying the slippage FLOOR -- not an inherited ATR.
    costs = _atr_cost_model()
    schedule = pd.DataFrame({"AAA": [1.0]}, index=[index[2]])
    result = replay_portfolio(
        {"AAA": bars},
        schedule,
        initial_cash=1_000.0,
        cost_model=costs,
        min_trade_notional=0.0,
    )
    trade = result.trades.iloc[0]
    assert trade["timestamp"] == index[3]
    assert trade["slippage"] == pytest.approx(
        trade["qty"] * float(bars["open"].iloc[3]) * config.SLIPPAGE_MIN_BPS / 10_000.0,
        rel=1e-6,
    )


def test_replay_and_live_agree_when_only_ONE_range_leg_is_corrupt() -> None:
    """0A-5 / I6: a PARTIAL bar (NaN high, finite low) has no true range.

    ``max(axis=1, skipna=True)`` used to report ``|low - prev_close|`` as that
    bar's true range -- a fabricated volatility that both paths then priced into
    the fill. Both the replay's precomputed series and the live
    ``causal_atr_bps`` must say UNKNOWN at that bar and use the older window for
    the bars that are genuinely intact.
    """
    from src.edge import causal_atr_bps, causal_atr_series, true_range_bps_series
    from src.replay import _asof_value, _causal_atr_series

    index = pd.date_range(START, periods=5, freq="h")
    bars = pd.DataFrame(
        {
            "open": [100.0] * 5,
            "high": [100.5, 101.5, 102.5, float("nan"), 104.5],
            "low": [99.5, 100.5, 101.5, 90.0, 103.5],
            "close": [100.0, 101.0, 102.0, 103.0, 104.0],
            "volume": [1_000.0] * 5,
        },
        index=index,
    )

    # The lone ``low`` (13 points under the previous close) is NOT a range.
    ranges = true_range_bps_series(bars)
    assert ranges is not None
    assert np.isnan(float(ranges.loc[index[3]]))

    # The replay's precomputed series IS the live series (one implementation).
    replay_series = _causal_atr_series(bars)
    live_series = causal_atr_series(bars)
    pd.testing.assert_series_equal(replay_series, live_series)

    # Both paths report UNKNOWN at the corrupt bar and the same real value at
    # the last (healthy) bar.
    assert causal_atr_bps(bars, index[3]) is None
    assert _asof_value(replay_series, index[3]) is None
    assert _causal_atr_bps(bars, index[3]) is None
    assert _asof_value(replay_series, index[4]) == pytest.approx(
        causal_atr_bps(bars, index[4])
    )
    assert _causal_atr_bps(bars, index[4]) == pytest.approx(
        causal_atr_bps(bars, index[4])
    )
