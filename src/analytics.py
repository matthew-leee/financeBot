"""
Shared performance analytics.

Pure, dependency-light (pandas/numpy only) helpers used by BOTH the read-only
Streamlit dashboard and the backtester, so the two can never disagree on how
PnL, win rate, drawdown, or Sharpe are computed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Callable

import numpy as np
import pandas as pd

import config
from src.fifo import FIFOInventory
from src.trade_log import TRADE_LOG_COLUMNS

# Column order for the dashboard's Open Positions table.
INVENTORY_COLUMNS: list[str] = [
    "ticker",
    "position_type",
    "open_qty",
    "avg_price",
    "last_price",
    "unrealized_pnl",
]


def classify_position(ticker: str) -> str:
    """
    Label a held ticker as a hedge vs. a direct hold.

    A position is a "Hedge" if its base asset is one of the inverse ETFs in
    config.INVERSE_SAFE_LIST (these are what the Active Pivot buys); everything
    else is a "Direct Hold".
    """
    base = str(ticker).split("/")[0]
    return "Hedge" if base in config.INVERSE_SAFE_LIST else "Direct Hold"


def load_trades(path: str) -> pd.DataFrame:
    """
    Load a trades CSV into a normalized DataFrame.

    Always returns a frame with TRADE_LOG_COLUMNS, even when the file is missing,
    empty, or header-only. This is what lets the dashboard render safely with no
    data instead of crashing.
    """
    empty = pd.DataFrame(columns=TRADE_LOG_COLUMNS)

    try:
        if not path:
            return empty
        df = pd.read_csv(path)
    except (FileNotFoundError, pd.errors.EmptyDataError):
        return empty
    except Exception:  # noqa: BLE001 -- a corrupt log should not crash the viewer
        return empty

    if df.empty:
        return empty

    # Guarantee all expected columns exist and are ordered consistently.
    for col in TRADE_LOG_COLUMNS:
        if col not in df.columns:
            df[col] = np.nan
    df = df[TRADE_LOG_COLUMNS]

    for col in ("price", "size", "pnl"):
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)

    return df


def equity_curve(trades: pd.DataFrame) -> pd.DataFrame:
    """Return a frame with a cumulative PnL column (empty-safe)."""
    if trades.empty:
        return pd.DataFrame(columns=["timestamp", "pnl", "cumulative_pnl"])
    out = trades.copy()
    out["cumulative_pnl"] = out["pnl"].cumsum()
    return out[["timestamp", "pnl", "cumulative_pnl"]]


def compute_metrics(trades: pd.DataFrame) -> dict:
    """
    Summary metrics from a trades frame. Safe on empty input (returns zeros).

    Win rate counts only PnL-bearing (closing) trades: entries logged with
    pnl == 0 are neutral and excluded from the win/loss denominator.
    """
    total_trades = int(len(trades))
    if total_trades == 0:
        return {
            "total_trades": 0,
            "win_rate": 0.0,
            "total_pnl": 0.0,
            "max_drawdown": 0.0,
            "sharpe": 0.0,
        }

    pnl = trades["pnl"].astype(float)
    realized = pnl[pnl != 0.0]

    wins = int((realized > 0).sum())
    win_rate = float(wins / len(realized)) if len(realized) > 0 else 0.0

    cumulative = pnl.cumsum()
    running_max = cumulative.cummax()
    drawdown = cumulative - running_max
    max_drawdown = float(drawdown.min()) if len(drawdown) else 0.0

    # Sharpe on per-trade PnL (not annualized): mean / std. Zero if no variance.
    # NOTE: this is a trade-level ratio, NOT the portfolio Sharpe. It ignores
    # equity, time between trades, and annualization, so it cannot be compared
    # to a benchmark Sharpe. Use portfolio_sharpe() below for that.
    if len(realized) > 1 and realized.std(ddof=1) > 0:
        sharpe = float(realized.mean() / realized.std(ddof=1))
    else:
        sharpe = 0.0

    return {
        "total_trades": total_trades,
        "win_rate": round(win_rate, 4),
        "total_pnl": round(float(pnl.sum()), 6),
        "max_drawdown": round(max_drawdown, 6),
        "sharpe": round(sharpe, 4),
    }


@dataclass(frozen=True)
class EquityMetrics:
    """
    Auditable metrics from periodic, cash-flow-adjusted account equity.

    Conventions:
      * ``equity`` is observed at the END of every period and INCLUDES any
        external cash flow that occurred during that period.
      * An external flow at period end is removed before that period's return:
        ``r_t = (equity_t - cash_flow_t) / equity_{t-1} - 1``. A deposit
        therefore raises the account balance without being counted as profit;
        a withdrawal is added back before the return calculation.
      * ``max_drawdown`` is a negative percentage as a fraction of the running
        peak (``-0.20`` means a 20% drawdown).
      * Undefined statistics are ``None``. In particular, a single return has
        no sample standard deviation and therefore no Sharpe.
    """

    observations: int
    return_observations: int
    initial_equity: float
    final_equity: float
    total_cash_flows: float
    total_return: float | None
    annualized_return: float | None
    annualized_volatility: float | None
    sharpe: float | None
    max_drawdown: float | None
    sharpe_standard_error: float | None
    annualized_return_standard_error: float | None
    periods_per_year: float
    risk_free_rate: float

    def to_dict(self) -> dict:
        return asdict(self)


def _finite_positive_number(value: float, *, name: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric, got {value!r}.") from exc
    if not np.isfinite(out) or out <= 0.0:
        raise ValueError(f"{name} must be finite and positive, got {value!r}.")
    return out


def _validated_periodic_equity(
    equity: pd.Series | list[float],
    *,
    cash_flows: pd.Series | list[float] | None,
    initial_equity: float | None,
) -> tuple[pd.Series, pd.Series, float]:
    """Validate a complete periodic equity/cash-flow pair without filling gaps."""
    if isinstance(equity, pd.Series):
        series = equity.copy()
    else:
        series = pd.Series(list(equity), dtype="float64")
    if isinstance(series.index, pd.DatetimeIndex):
        if series.index.has_duplicates:
            raise ValueError("equity contains duplicate period timestamps.")
        if not series.index.is_monotonic_increasing:
            raise ValueError("equity timestamps must be strictly increasing.")
    if series.empty:
        raise ValueError("equity must contain at least one periodic observation.")
    try:
        values = series.astype("float64")
    except (TypeError, ValueError) as exc:
        raise ValueError("equity contains non-numeric observations.") from exc
    arr = values.to_numpy(dtype="float64")
    if not np.isfinite(arr).all() or (arr <= 0.0).any():
        raise ValueError("equity must contain only finite, positive observations.")

    if cash_flows is None:
        flows = pd.Series(0.0, index=series.index, dtype="float64")
    elif isinstance(cash_flows, pd.Series):
        flows = cash_flows.reindex(series.index)
        if flows.isna().any():
            raise ValueError("cash_flows must be aligned with every equity observation.")
    else:
        flow_values = list(cash_flows)
        if len(flow_values) != len(series):
            raise ValueError(
                f"cash_flows length {len(flow_values)} != equity length {len(series)}."
            )
        flows = pd.Series(flow_values, index=series.index, dtype="float64")
    try:
        flows = flows.astype("float64")
    except (TypeError, ValueError) as exc:
        raise ValueError("cash_flows contains non-numeric observations.") from exc
    flow_arr = flows.to_numpy(dtype="float64")
    if not np.isfinite(flow_arr).all():
        raise ValueError("cash_flows must contain only finite observations.")

    if initial_equity is None:
        base = _finite_positive_number(values.iloc[0], name="initial equity")
        if float(flow_arr[0]) != 0.0:
            raise ValueError(
                "cash_flows[0] must be zero when initial_equity is omitted; "
                "the first equity observation is the period-start base."
            )
    else:
        base = _finite_positive_number(initial_equity, name="initial_equity")
    return values, flows, base


def validated_equity_metrics(
    equity: pd.Series | list[float],
    *,
    periods_per_year: float,
    cash_flows: pd.Series | list[float] | None = None,
    risk_free_rate: float = 0.0,
    initial_equity: float | None = None,
) -> EquityMetrics:
    """
    Compute strict performance metrics from complete periodic equity marks.

    Unlike the legacy helpers, this API raises on missing, non-finite, or
    non-positive equity rather than silently dropping periods. ``periods_per_year``
    is required, must be finite and positive, and defines the annualization
    cadence. External flows use the end-of-period convention documented on
    :class:`EquityMetrics`.
    """
    ppy = _finite_positive_number(periods_per_year, name="periods_per_year")
    try:
        rf = float(risk_free_rate)
    except (TypeError, ValueError) as exc:
        raise ValueError("risk_free_rate must be numeric.") from exc
    if not np.isfinite(rf) or rf <= -1.0:
        raise ValueError("risk_free_rate must be finite and greater than -1.")

    values, flows, base = _validated_periodic_equity(
        equity, cash_flows=cash_flows, initial_equity=initial_equity
    )
    include_first = initial_equity is not None
    if include_first:
        prior = np.concatenate([[base], values.to_numpy(dtype="float64")[:-1]])
        ends = values.to_numpy(dtype="float64")
        period_flows = flows.to_numpy(dtype="float64")
    else:
        if len(values) < 2:
            raise ValueError("at least two equity observations are required.")
        prior = values.to_numpy(dtype="float64")[:-1]
        ends = values.to_numpy(dtype="float64")[1:]
        period_flows = flows.to_numpy(dtype="float64")[1:]

    adjusted_ends = ends - period_flows
    if (adjusted_ends <= 0.0).any():
        raise ValueError("cash-flow-adjusted end-of-period equity must remain positive.")
    returns = adjusted_ends / prior - 1.0
    return_series = pd.Series(returns, dtype="float64")
    n_returns = len(return_series)

    total_return = float(np.prod(1.0 + return_series) - 1.0)
    annualized_return = (
        float((1.0 + total_return) ** (ppy / n_returns) - 1.0)
        if n_returns > 0 and total_return > -1.0
        else None
    )
    annualized_vol = (
        float(return_series.std(ddof=1) * np.sqrt(ppy))
        if n_returns > 1
        else None
    )
    rf_per_period = (1.0 + rf) ** (1.0 / ppy) - 1.0
    excess = return_series - rf_per_period
    std = float(excess.std(ddof=1)) if n_returns > 1 else None
    sharpe = (
        float(excess.mean() / std * np.sqrt(ppy))
        if std is not None and np.isfinite(std) and std > 0.0
        else None
    )
    wealth = (1.0 + return_series).cumprod()
    drawdown = wealth / wealth.cummax() - 1.0
    max_drawdown = float(drawdown.min()) if n_returns else None
    sharpe_se = (
        float(np.sqrt((1.0 + 0.5 * sharpe**2) / n_returns))
        if sharpe is not None
        else None
    )
    annualized_return_se = (
        float(annualized_vol / np.sqrt(n_returns))
        if annualized_vol is not None and n_returns > 0
        else None
    )

    return EquityMetrics(
        observations=int(len(values)),
        return_observations=int(n_returns),
        initial_equity=float(base),
        final_equity=float(values.iloc[-1]),
        total_cash_flows=float(flows.sum()),
        total_return=total_return,
        annualized_return=annualized_return,
        annualized_volatility=annualized_vol,
        sharpe=sharpe,
        max_drawdown=max_drawdown,
        sharpe_standard_error=sharpe_se,
        annualized_return_standard_error=annualized_return_se,
        periods_per_year=ppy,
        risk_free_rate=rf,
    )


def portfolio_sharpe(
    equity: pd.Series | list[float],
    periods_per_year: int = 252,
    risk_free_rate: float = 0.0,
) -> float:
    """
    Annualized Sharpe ratio of a marked-to-market EQUITY series.

    This is the ratio that matters for "is this worth real money": returns are
    computed from account equity at a fixed cadence (daily equity marks), so
    idle cash and time-between-trades are both accounted for. ``risk_free_rate``
    is an ANNUAL rate, converted to the observation cadence before subtraction.

    Returns 0.0 when the series is too short or has zero variance (an undefined
    Sharpe must never be reported as an impressive number).

    Input is expected to be a Python-level series (not money-weighted), i.e.
    ``equity_t`` already includes deposits/withdrawals as they occurred. Feed a
    return series directly to ``sharpe_from_returns`` when cash flows are messy.
    """
    values = pd.Series(list(equity), dtype="float64").dropna()
    # Guard non-positive equity (a blown-up account has no meaningful ratio).
    if len(values) < 3 or (values <= 0).any():
        return 0.0

    returns = values.pct_change().dropna()
    periods = max(int(periods_per_year), 1)
    rf_per_period = (1.0 + float(risk_free_rate)) ** (1.0 / periods) - 1.0
    excess = returns - rf_per_period

    std = float(excess.std(ddof=1))
    if std == 0.0 or np.isnan(std) or len(excess) < 2:
        return 0.0
    return float(excess.mean() / std * np.sqrt(periods))


def sharpe_from_returns(
    returns: pd.Series | list[float],
    periods_per_year: int = 252,
    risk_free_rate: float = 0.0,
) -> float:
    """
    Annualized Sharpe ratio from an already-computed periodic RETURN series.

    Use this when equity is distorted by cash flows or when returns come from a
    paper portfolio (e.g. panel validation). Same zero-variance / short-series
    fail-safe as ``portfolio_sharpe``.
    """
    values = pd.Series(list(returns), dtype="float64").dropna()
    if len(values) < 2:
        return 0.0

    periods = max(int(periods_per_year), 1)
    rf_per_period = (1.0 + float(risk_free_rate)) ** (1.0 / periods) - 1.0
    excess = values - rf_per_period

    std = float(excess.std(ddof=1))
    if std == 0.0 or np.isnan(std):
        return 0.0
    return float(excess.mean() / std * np.sqrt(periods))


def realized_pnl_breakdown(trades: pd.DataFrame) -> pd.DataFrame:
    """
    Split realized PnL by position type (Hedge vs Direct Hold).

    Classifies every trade row by its ticker (via classify_position) and
    aggregates realized PnL, trade count, and win rate per bucket. Only
    PnL-bearing rows (closing SELLs, pnl != 0) count toward win rate; BUY
    entries with pnl == 0 are neutral. Empty-safe.

    Returns a frame with columns:
      position_type, realized_pnl, trades, wins, win_rate
    """
    columns = ["position_type", "realized_pnl", "trades", "wins", "win_rate"]
    if trades is None or trades.empty:
        return pd.DataFrame(columns=columns)

    df = trades.copy()
    df["pnl"] = pd.to_numeric(df["pnl"], errors="coerce").fillna(0.0)
    df["position_type"] = df["ticker"].map(classify_position)

    rows: list[dict] = []
    for ptype in ("Direct Hold", "Hedge"):
        subset = df[df["position_type"] == ptype]
        if subset.empty:
            continue
        realized = subset["pnl"][subset["pnl"] != 0.0]
        wins = int((realized > 0).sum())
        win_rate = float(wins / len(realized)) if len(realized) > 0 else 0.0
        rows.append(
            {
                "position_type": ptype,
                "realized_pnl": round(float(subset["pnl"].sum()), 6),
                "trades": int(len(subset)),
                "wins": wins,
                "win_rate": round(win_rate, 4),
            }
        )

    return pd.DataFrame(rows, columns=columns)


def load_inventory(path: str | None = None) -> FIFOInventory:
    """Load the persisted FIFO inventory save-state (empty/flat on any failure)."""
    return FIFOInventory.load(path or config.INVENTORY_STATE_PATH)


def open_inventory_summary(
    inventory: FIFOInventory,
    price_lookup: Callable[[str], float | None] | None = None,
) -> pd.DataFrame:
    """
    Build the Open Positions table with unrealized PnL.

    price_lookup(ticker) -> current price (or None). When a price is unavailable
    we fall back to the average entry price, which yields an unrealized PnL of 0
    rather than a crash or a misleading number.

    Unrealized PnL per position = open_qty * (last_price - avg_price).
    """
    positions = inventory.positions()
    if not positions:
        return pd.DataFrame(columns=INVENTORY_COLUMNS)

    rows: list[dict] = []
    for ticker, pos in positions.items():
        qty = float(pos["open_qty"])
        avg_price = float(pos["avg_price"])

        last_price = None
        if price_lookup is not None:
            try:
                last_price = price_lookup(ticker)
            except Exception:  # noqa: BLE001 -- a bad price feed must not crash the view
                last_price = None
        if last_price is None or (isinstance(last_price, float) and np.isnan(last_price)):
            last_price = avg_price  # fallback -> unrealized 0

        last_price = float(last_price)
        unrealized = qty * (last_price - avg_price)
        rows.append(
            {
                "ticker": ticker,
                "position_type": classify_position(ticker),
                "open_qty": round(qty, 6),
                "avg_price": round(avg_price, 6),
                "last_price": round(last_price, 6),
                "unrealized_pnl": round(unrealized, 6),
            }
        )

    return pd.DataFrame(rows, columns=INVENTORY_COLUMNS)

