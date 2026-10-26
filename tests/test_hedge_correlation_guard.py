"""Hedge selection must fail closed instead of buying a co-moving asset."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.sentiment import select_hedge_asset


def _bars(returns):
    n = len(returns)
    index = pd.date_range("2026-01-01", periods=n, freq="D", tz="UTC")
    close = pd.Series(100.0 * np.cumprod(1.0 + np.asarray(returns)), index=index, dtype="float64")
    return pd.DataFrame(
        {"open": close, "high": close * 1.01, "low": close * 0.99,
         "close": close, "volume": [1000 + i for i in range(n)]},
        index=index,
    )


def test_all_positive_candidates_yield_none():
    rng = np.random.default_rng(5)
    r = rng.normal(0.0, 0.01, 40)
    universe = {
        "AAPL": _bars(r),
        "SH": _bars(0.3 * r + rng.normal(0.0, 0.005, 40)),   # corr > 0
        "PSQ": _bars(0.6 * r + rng.normal(0.0, 0.005, 40)),  # corr > 0
    }

    def fetch(symbol, lookback_days):
        return universe.get(symbol, pd.DataFrame())

    # Previously the "least positively correlated" name was bought as a hedge.
    assert select_hedge_asset("AAPL", safe_list=["SH", "PSQ"], bar_fetcher=fetch) is None


def test_negative_candidate_still_selected():
    rng = np.random.default_rng(6)
    r = rng.normal(0.0, 0.01, 40)
    universe = {
        "AAPL": _bars(r),
        "SH": _bars(0.3 * r + rng.normal(0.0, 0.005, 40)),
        "PSQ": _bars(-r),  # corr -1 -> qualifies
    }

    def fetch(symbol, lookback_days):
        return universe.get(symbol, pd.DataFrame())

    assert select_hedge_asset("AAPL", safe_list=["SH", "PSQ"], bar_fetcher=fetch) == "PSQ"


def test_max_corr_override_is_honoured():
    rng = np.random.default_rng(7)
    r = rng.normal(0.0, 0.01, 40)
    universe = {"AAPL": _bars(r), "SH": _bars(0.5 * r + rng.normal(0.0, 0.002, 40))}

    def fetch(symbol, lookback_days):
        return universe.get(symbol, pd.DataFrame())

    assert select_hedge_asset("AAPL", safe_list=["SH"], bar_fetcher=fetch) is None
    # Explicitly widening the bound admits the weakly positive name.
    assert select_hedge_asset(
        "AAPL", safe_list=["SH"], bar_fetcher=fetch, max_corr=0.99
    ) == "SH"


def test_max_corr_default_reads_config_at_call_time(monkeypatch):
    """An env/monkeypatch change must take effect without reimporting the module."""
    import config

    rng = np.random.default_rng(9)
    r = rng.normal(0.0, 0.01, 40)
    universe = {"AAPL": _bars(r), "SH": _bars(0.5 * r + rng.normal(0.0, 0.002, 40))}

    def fetch(symbol, lookback_days):
        return universe.get(symbol, pd.DataFrame())

    monkeypatch.setattr(config, "HEDGE_MAX_CORR", 0.0)
    assert select_hedge_asset("AAPL", safe_list=["SH"], bar_fetcher=fetch) is None

    # Widening the CONFIG bound (not passing max_corr) must now admit the name.
    monkeypatch.setattr(config, "HEDGE_MAX_CORR", 0.99)
    assert select_hedge_asset("AAPL", safe_list=["SH"], bar_fetcher=fetch) == "SH"


def test_candidate_exactly_at_the_bound_is_rejected():
    """The bound is inclusive (>=): a candidate AT max_corr is not admitted."""
    from src.sentiment import daily_returns

    rng = np.random.default_rng(13)
    r = rng.normal(0.0, 0.01, 40)
    target_bars, etf_bars = _bars(r), _bars(-r)  # corr == -1.0
    pair = pd.concat([daily_returns(target_bars), daily_returns(etf_bars)], axis=1).dropna()
    observed_corr = float(pair.iloc[:, 0].corr(pair.iloc[:, 1]))
    assert observed_corr == pytest.approx(-1.0)
    universe = {"AAPL": target_bars, "SH": etf_bars}

    def fetch(symbol, lookback_days):
        return universe.get(symbol, pd.DataFrame())

    # Default bound (0.0) admits a genuinely inverse name...
    assert select_hedge_asset("AAPL", safe_list=["SH"], bar_fetcher=fetch) == "SH"
    # ...but a bound set exactly AT the observed correlation rejects it.
    assert (
        select_hedge_asset(
            "AAPL", safe_list=["SH"], bar_fetcher=fetch, max_corr=observed_corr
        )
        is None
    )
