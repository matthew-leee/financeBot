from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import backtest
import config


class StubModel:
    """Deterministic model: always emits a strong BUY probability."""

    def predict_up_proba(self, features_row: pd.DataFrame) -> float:
        return config.BUY_THRESHOLD + 0.1


def _bars_over_days(days: int = 5, per_day: int = 6) -> pd.DataFrame:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    index = pd.date_range(start, periods=days * per_day, freq="h")
    price = 100.0
    closes: list[float] = []
    for i in range(len(index)):
        price += 0.8 if i % 3 else -0.6
        closes.append(price)
    close = pd.Series(closes, index=index, dtype="float64")
    return pd.DataFrame(
        {
            "open": close - 0.5,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": [1000 + (i % 7) * 25 for i in range(len(index))],
        },
        index=index,
    )


def _sentiment_frame() -> pd.DataFrame:
    raw = pd.DataFrame(
        {
            "date": ["2026-01-01", "2026-01-02", "2026-01-03"],
            "ticker": ["SPY", "SPY", "SPY"],
            "score": [9.0, 2.0, 8.0],  # pass, block, pass
        }
    )
    raw["date"] = pd.to_datetime(raw["date"]).dt.date
    raw["ticker"] = raw["ticker"].astype(str)
    raw["score"] = pd.to_numeric(raw["score"])
    return raw


def test_merge_sentiment_aligns_by_date_without_misalignment() -> None:
    bars = _bars_over_days()
    sentiment = _sentiment_frame()

    scores = backtest.merge_sentiment(bars, sentiment, "SPY")

    # 1:1 alignment with bars index -- no shifting or reindex drift.
    assert list(scores.index) == list(bars.index)
    assert len(scores) == len(bars)

    # Every bar maps to its OWN calendar day''s score.
    for ts in bars.index:
        day = pd.Timestamp(ts).date()
        expected = {
            pd.Timestamp("2026-01-01").date(): 9.0,
            pd.Timestamp("2026-01-02").date(): 2.0,
            pd.Timestamp("2026-01-03").date(): 8.0,
        }.get(day, np.nan)
        actual = scores.loc[ts]
        if np.isnan(expected):
            assert np.isnan(actual)
        else:
            assert actual == expected


def test_simulate_respects_historical_sentiment_gate() -> None:
    bars = _bars_over_days()
    sentiment = _sentiment_frame()
    model = StubModel()

    trades = backtest.simulate(bars, model, sentiment, "SPY", min_score=5.0)

    assert list(trades.columns) == backtest.SIMULATE_COLUMNS

    # No buy DECISION may ever be taken on a blocked (score < 5) calendar day.
    buys = trades[trades["side"] == "buy"]
    assert not buys.empty
    for ts in pd.to_datetime(buys["decision_time"]):
        assert ts.date() != pd.Timestamp("2026-01-02").date()

    # SPEC-W2-06 I1: every fill is priced on the bar AFTER its decision bar.
    assert (
        pd.to_datetime(trades["timestamp"]) > pd.to_datetime(trades["decision_time"])
    ).all()


def test_simulate_never_fills_on_the_decision_bar() -> None:
    bars = _bars_over_days(days=5, per_day=6)
    sentiment = _sentiment_frame()
    trades = backtest.simulate(bars, StubModel(), sentiment, "SPY", min_score=5.0)

    assert not trades.empty
    fills = pd.to_datetime(trades["timestamp"])
    decisions = pd.to_datetime(trades["decision_time"])
    assert (fills > decisions).all()
    bar_list = list(bars.index)
    # The FIRST (signal-driven) fill is the open of the bar right after the
    # decision bar -- the legacy loop's next-bar contract.
    first_decision, first_fill = decisions.iloc[0], fills.iloc[0]
    assert first_fill == bar_list[bar_list.index(first_decision) + 1]
    # Every fill (including a later rebalance) is priced at ITS OWN bar's open
    # and strictly after its decision -- never at the decision bar's price.
    for decision, fill, price in zip(decisions, fills, trades["price"]):
        assert fill in bar_list
        assert fill > decision
        assert price == pytest.approx(round(float(bars.loc[fill, "open"]), 6))
        assert price != pytest.approx(float(bars.loc[decision, "close"]))


def test_simulate_crypto_symbol_uses_base_asset_sentiment() -> None:
    bars = _bars_over_days()
    sentiment = pd.DataFrame(
        {
            "date": [pd.Timestamp("2026-01-01").date()],
            "ticker": ["BTC"],
            "score": [9.0],
        }
    )
    scores = backtest.merge_sentiment(bars, sentiment, "BTC/USD")
    day1 = [ts for ts in bars.index if pd.Timestamp(ts).date() == pd.Timestamp("2026-01-01").date()]
    assert all(scores.loc[ts] == 9.0 for ts in day1)


def test_load_historical_sentiment_reads_bundled_csv() -> None:
    df = backtest.load_historical_sentiment(config.HISTORICAL_SENTIMENT_PATH)
    assert {"date", "ticker", "score"}.issubset(df.columns)
    assert (df["score"].between(1, 10)).all()


def test_generate_historical_sentiment_aligns_to_bar_dates(tmp_path) -> None:
    bars = _bars_over_days(days=5, per_day=6)
    out = tmp_path / "historical_sentiment.csv"

    df = backtest.generate_historical_sentiment(
        {"BTC/USD": bars}, path=str(out), seed=7
    )

    # Base-asset keying: 'BTC/USD' -> 'BTC'.
    assert set(df["ticker"].unique()) == {"BTC"}

    # One row per unique calendar date in the bars -- exact alignment.
    bar_dates = sorted({pd.Timestamp(ts).date().isoformat() for ts in bars.index})
    assert sorted(df["date"].tolist()) == bar_dates

    # Scores are within the requested 1.0..10.0 band.
    assert df["score"].between(1.0, 10.0).all()

    # File persisted and reloads cleanly.
    reloaded = backtest.load_historical_sentiment(str(out))
    assert len(reloaded) == len(bar_dates)


def test_generate_is_deterministic_with_seed(tmp_path) -> None:
    bars = _bars_over_days()
    a = backtest.generate_historical_sentiment(
        {"AAPL": bars}, path=str(tmp_path / "a.csv"), seed=42
    )
    b = backtest.generate_historical_sentiment(
        {"AAPL": bars}, path=str(tmp_path / "b.csv"), seed=42
    )
    assert a["score"].tolist() == b["score"].tolist()


def test_generated_sentiment_yields_alignable_gate(tmp_path) -> None:
    """End-to-end: aligned sentiment must actually intersect the bars (no misses)."""
    bars = _bars_over_days(days=6, per_day=6)
    out = tmp_path / "hist.csv"
    backtest.generate_historical_sentiment({"SPY": bars}, path=str(out), seed=1)
    sentiment = backtest.load_historical_sentiment(str(out))

    scores = backtest.merge_sentiment(bars, sentiment, "SPY")
    # Every bar now maps to a real score -- zero NaNs (the original bug).
    assert scores.notna().all()


def test_generate_handles_multiple_symbols(tmp_path) -> None:
    bars = _bars_over_days()
    out = tmp_path / "multi.csv"
    df = backtest.generate_historical_sentiment(
        {"AAPL": bars, "MSFT": bars, "BTC/USD": bars, "ETH/USD": bars},
        path=str(out),
        seed=3,
    )
    assert set(df["ticker"].unique()) == {"AAPL", "MSFT", "BTC", "ETH"}


# ===========================================================================
# SPEC-W2-06: run_dual_backtest delegates to the ONE causal replay engine
# ===========================================================================


class _StrategyRow:
    def __init__(self, symbol: str, target_weight: float) -> None:
        self.symbol = symbol
        self.target_weight = target_weight


class _Allocation:
    def __init__(self, weights: dict[str, float]) -> None:
        self.rows = {sym: _StrategyRow(sym, w) for sym, w in weights.items()}


class _StaticStrategist:
    """Deterministic daily allocation double (no model artifacts, no network)."""

    def __init__(self, weights: dict[str, float]) -> None:
        self._weights = weights
        self.calls: list = []

    def generate_allocation(self, *, as_of):
        self.calls.append(as_of)
        return _Allocation(self._weights)


def _causal_panel() -> pd.DataFrame:
    index = pd.date_range("2026-06-01 13:30", periods=3, freq="h", tz="UTC")
    return pd.DataFrame(
        {
            "timestamp": list(index),
            "symbol": ["AAA"] * 3,
            "open": [100.0, 101.0, 102.0],
            "close": [101.0, 102.0, 103.0],
            "volume": [1_000.0] * 3,
        }
    )


def test_run_dual_backtest_returns_causal_replay_result() -> None:
    from src.replay import ReplayResult, assert_causal_fills

    strategist = _StaticStrategist({"AAA": 1.0})
    result = backtest.run_dual_backtest(
        price_panel=_causal_panel(),
        strategist=strategist,
        initial_cash=10_000.0,
        min_trade_notional=0.0,
    )

    assert isinstance(result, ReplayResult)
    assert len(strategist.calls) == 1  # one decision for one trading day
    assert not result.trades.empty
    assert_causal_fills(result.trades)
    trade = result.trades.iloc[0]
    # The decision is stamped at its ACTUAL as_of (the day's first bar, 13:30)
    # and executes at the next bar's OPEN (101.0) -- never at the decision bar
    # and never through a backdated 1 ns stamp.
    assert trade["decision_time"] == _causal_panel()["timestamp"].iloc[0]
    assert trade["decision_time"] == strategist.calls[0]
    assert trade["timestamp"] == _causal_panel()["timestamp"].iloc[1]
    assert trade["reference_price"] == pytest.approx(101.0)
    assert trade["timestamp"] > trade["decision_time"]
    assert result.metrics["evidence_valid"] is True
    assert result.diagnostics["cost_inputs"]["spread_bps"] > 0.0
    assert "rate_guard_thresholds" in result.diagnostics


def test_run_dual_backtest_charges_the_declared_cost_model() -> None:
    from src.replay import CostModel

    zero = backtest.run_dual_backtest(
        price_panel=_causal_panel(),
        strategist=_StaticStrategist({"AAA": 1.0}),
        initial_cash=10_000.0,
        min_trade_notional=0.0,
        cost_model=CostModel.zero_costs(),
    )
    costed = backtest.run_dual_backtest(
        price_panel=_causal_panel(),
        strategist=_StaticStrategist({"AAA": 1.0}),
        initial_cash=10_000.0,
        min_trade_notional=0.0,
        cost_model=CostModel(
            spread_bps=20.0, commission_bps=5.0, slippage_bps=10.0
        ),
    )

    assert zero.metrics["evidence_valid"] is False
    assert costed.metrics["evidence_valid"] is True
    assert costed.metrics["total_costs"] > zero.metrics["total_costs"]
    assert costed.metrics["final_equity"] < zero.metrics["final_equity"]


def test_run_dual_backtest_derives_a_causal_open_without_an_open_column() -> None:
    """A close-only panel is still replayed causally.

    The execution reference for a bar without an ``open`` is the PREVIOUS
    close (knowable when the bar starts), never the filling bar's own close.
    """
    from src.replay import assert_causal_fills

    panel = _causal_panel().drop(columns=["open"])
    result = backtest.run_dual_backtest(
        price_panel=panel,
        strategist=_StaticStrategist({"AAA": 1.0}),
        initial_cash=10_000.0,
        min_trade_notional=0.0,
    )

    assert_causal_fills(result.trades)
    trade = result.trades.iloc[0]
    closes = _causal_panel().set_index("timestamp")["close"]
    decision_close = float(closes.loc[trade["decision_time"]])
    fill_close = float(closes.loc[trade["timestamp"]])
    # Priced at the carried-forward previous close, not the fill bar's close.
    assert trade["reference_price"] == pytest.approx(decision_close)
    assert trade["reference_price"] != pytest.approx(fill_close)
    assert trade["timestamp"] > trade["decision_time"]


def test_run_dual_backtest_rejects_short_targets() -> None:
    # The replay engine is long-only (documented): a short target is a hard
    # error, never a silently-flattened position.
    with pytest.raises(ValueError, match="negative weight"):
        backtest.run_dual_backtest(
            price_panel=_causal_panel(),
            strategist=_StaticStrategist({"AAA": -0.5}),
            initial_cash=10_000.0,
        )
