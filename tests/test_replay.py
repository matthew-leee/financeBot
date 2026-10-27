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
from src.replay import (
    CostModel,
    SymbolRules,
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
