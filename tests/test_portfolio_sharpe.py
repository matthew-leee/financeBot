"""Portfolio-level Sharpe: annualized, equity-based, fail-safe."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.analytics import portfolio_sharpe, sharpe_from_returns


def test_manual_sharpe_matches_definition():
    returns = np.array([0.01, -0.005, 0.02, 0.0, -0.01, 0.015])
    # Leading base value so equity.pct_change() reproduces `returns` exactly.
    equity = pd.Series(np.concatenate([[100.0], 100.0 * np.cumprod(1.0 + returns)]))
    expected = returns.mean() / returns.std(ddof=1) * np.sqrt(252)
    assert portfolio_sharpe(equity) == pytest.approx(expected)


def test_constant_equity_has_zero_sharpe():
    assert portfolio_sharpe(pd.Series([100.0] * 10)) == 0.0


def test_short_or_broken_series_is_zero():
    assert portfolio_sharpe(pd.Series([100.0, 101.0])) == 0.0
    assert portfolio_sharpe(pd.Series([100.0, 0.0, -5.0])) == 0.0
    assert portfolio_sharpe(pd.Series([], dtype="float64")) == 0.0


def test_risk_free_rate_reduces_sharpe():
    returns = np.array([0.01, -0.005, 0.02, 0.0, -0.01, 0.015])
    equity = pd.Series(np.concatenate([[100.0], 100.0 * np.cumprod(1.0 + returns)]))
    assert portfolio_sharpe(equity, risk_free_rate=0.04) < portfolio_sharpe(equity)


def test_trade_pnl_sharpe_is_not_portfolio_sharpe():
    """The legacy metric ignores idle time; the new one reflects it."""
    from src.analytics import compute_metrics
    from src.trade_log import TRADE_LOG_COLUMNS

    trades = pd.DataFrame(
        [
            {"timestamp": "t1", "ticker": "SPY", "side": "sell", "price": 10, "size": 1, "pnl": 5.0},
            {"timestamp": "t2", "ticker": "SPY", "side": "sell", "price": 10, "size": 1, "pnl": -2.0},
        ],
        columns=TRADE_LOG_COLUMNS,
    )
    assert compute_metrics(trades)["sharpe"] != portfolio_sharpe(pd.Series([100.0] * 8))


def test_sharpe_from_returns_matches_portfolio_version():
    returns = [0.01, -0.005, 0.02, 0.0, -0.01, 0.015]
    equity = pd.Series(np.concatenate([[100.0], 100.0 * np.cumprod(1.0 + np.array(returns))]))
    assert sharpe_from_returns(returns) == pytest.approx(portfolio_sharpe(equity))
