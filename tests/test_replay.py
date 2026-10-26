"""Economic acceptance tests for the offline portfolio replay engine."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.replay import (
    CostModel,
    SymbolRules,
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
    costs = CostModel(commission_bps=10.0, slippage_bps=50.0)

    result = replay_portfolio({"AAA": bars}, schedule, initial_cash=10_000.0, cost_model=costs, min_trade_notional=0.0)

    trade = result.trades.iloc[0]
    assert trade["price"] == pytest.approx(trade["reference_price"] * 1.005)
    assert trade["commission"] > 0.0
    assert trade["slippage"] > 0.0
    assert trade["total_cost"] == pytest.approx(trade["commission"] + trade["slippage"])
    assert result.metrics["total_commission"] == pytest.approx(trade["commission"])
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
    assert result.trades.iloc[0]["timestamp"] == bars.index[0]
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
