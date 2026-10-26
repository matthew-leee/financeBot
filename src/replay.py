"""
Offline, cost-aware portfolio replay for archived target weights.

The replay is deliberately simpler than the live strategy. It does not fetch
market data, call Alpaca, or synthesize signals. It consumes local bars and a
timestamped target-weight schedule, then applies these execution rules:

* A target event is known when it is stamped. It becomes executable only at a
  later bar open (strictly later than the decision timestamp).
* Target rows are sparse events. If no new event is active, the replay holds the
  previous decision instead of rebalancing every bar.
* Missing execution opens defer the order. A bar close is never used as a fill.
* Sells are processed before buys, and buys are sized from post-sell cash with
  commission and slippage included.
* Positions are long-only and gross exposure cannot exceed ``max_gross_exposure``.
* A zero target exits the position. Missing marks carry the last known close and
  are reported as stale diagnostics.

The module is a research accounting tool, not a claim that the live LLM strategy
has been replayed. Callers must provide archived targets or a causal adapter.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping

import numpy as np
import pandas as pd

from src.analytics import sharpe_from_returns

TRADE_COLUMNS: list[str] = [
    "timestamp",
    "symbol",
    "side",
    "qty",
    "price",
    "reference_price",
    "notional",
    "commission",
    "slippage",
    "total_cost",
    "cost",
    "target_weight",
]

EQUITY_COLUMNS: list[str] = [
    "timestamp",
    "equity",
    "cash",
    "gross_exposure",
    "net_exposure",
    "stale_mark_symbols",
]

ORDER_COLUMNS: list[str] = [
    "timestamp",
    "symbol",
    "side",
    "requested_qty",
    "filled_qty",
    "reference_price",
    "reason",
    "target_weight",
]

_EPS = 1e-12


@dataclass(frozen=True)
class CostModel:
    """Explicit per-fill costs.

    ``commission_bps`` is charged on fill notional. ``slippage_bps`` moves the
    fill price against the trade. There are no implicit "realistic" defaults:
    callers must choose and record both numbers.
    """

    commission_bps: float = 0.0
    slippage_bps: float = 0.0
    per_symbol_commission_bps: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_nonnegative_finite("commission_bps", self.commission_bps)
        _validate_nonnegative_finite("slippage_bps", self.slippage_bps)
        if self.slippage_bps >= 10_000.0:
            raise ValueError("slippage_bps must be less than 10000 (a non-positive fill price).")
        per_symbol = {str(symbol): float(value) for symbol, value in self.per_symbol_commission_bps.items()}
        for symbol, value in per_symbol.items():
            _validate_nonnegative_finite(f"per_symbol_commission_bps[{symbol!r}]", value)
        object.__setattr__(self, "per_symbol_commission_bps", per_symbol)

    @property
    def round_trip_bps(self) -> float:
        """Total bps paid to open and later close one unit of base notional."""
        return 2.0 * (self.commission_bps + self.slippage_bps)

    def commission_bps_for(self, symbol: str) -> float:
        """Commission in bps for ``symbol``, falling back to the model default."""
        return float(self.per_symbol_commission_bps.get(symbol, self.commission_bps))

    def execution_price(self, side: str, reference_price: float) -> float:
        """Apply slippage to an execution reference price."""
        if not np.isfinite(reference_price) or reference_price <= 0.0:
            raise ValueError(f"reference_price must be positive, got {reference_price!r}.")
        slip = self.slippage_bps / 10_000.0
        if side == "buy":
            return float(reference_price) * (1.0 + slip)
        if side == "sell":
            return float(reference_price) * (1.0 - slip)
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}.")

    def commission(self, symbol: str, notional: float) -> float:
        """Commission charged on the absolute fill notional."""
        return abs(float(notional)) * (self.commission_bps_for(symbol) / 10_000.0)

    def cost(self, notional: float) -> float:
        """Backward-compatible base-model commission helper."""
        return abs(float(notional)) * (self.commission_bps / 10_000.0)


@dataclass(frozen=True)
class SymbolRules:
    """Optional tradability constraints for one symbol."""

    fractional: bool = True
    lot_size: float | None = None
    min_order_qty: float = 0.0
    min_order_notional: float = 0.0
    max_participation: float | None = None

    def __post_init__(self) -> None:
        if self.lot_size is not None:
            _validate_positive_finite("lot_size", self.lot_size)
        _validate_nonnegative_finite("min_order_qty", self.min_order_qty)
        _validate_nonnegative_finite("min_order_notional", self.min_order_notional)
        if self.max_participation is not None:
            _validate_positive_finite("max_participation", self.max_participation)
            if self.max_participation > 1.0:
                raise ValueError("max_participation must be within (0, 1].")

    @property
    def effective_lot_size(self) -> float | None:
        """Quantity increment, or ``None`` when arbitrary fractional fills are allowed."""
        if self.lot_size is not None:
            return float(self.lot_size)
        return None if self.fractional else 1.0


@dataclass
class ReplayResult:
    """Outputs of one replay: blotter, equity curve, orders, metrics, diagnostics."""

    trades: pd.DataFrame
    equity_curve: pd.DataFrame
    metrics: dict = field(default_factory=dict)
    orders: pd.DataFrame = field(default_factory=pd.DataFrame)
    diagnostics: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.trades.empty:
            self.trades = pd.DataFrame(columns=TRADE_COLUMNS)
        if self.equity_curve.empty:
            self.equity_curve = pd.DataFrame(columns=EQUITY_COLUMNS)
        if self.orders.empty:
            self.orders = pd.DataFrame(columns=ORDER_COLUMNS)


def _validate_nonnegative_finite(name: str, value: float) -> None:
    if not np.isfinite(value) or value < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}.")


def _validate_positive_finite(name: str, value: float) -> None:
    if not np.isfinite(value) or value <= 0.0:
        raise ValueError(f"{name} must be a finite positive number, got {value!r}.")


def portfolio_metrics(
    equity: pd.Series,
    *,
    periods_per_year: float = 252.0,
    initial_equity: float | None = None,
) -> dict:
    """Metrics from a marked-to-market equity level series.

    ``initial_equity`` is prepended before computing returns so costs paid on
    the first fill are part of the strategy return. The adapter remains local
    until the shared analytics performance API is available.
    """
    _validate_positive_finite("periods_per_year", periods_per_year)
    series = pd.Series(equity, dtype="float64")
    if series.empty:
        return {
            "observations": 0,
            "total_return": 0.0,
            "annualized_return": 0.0,
            "annualized_volatility": 0.0,
            "sharpe": 0.0,
            "max_drawdown": 0.0,
            "final_equity": 0.0,
            "initial_equity": 0.0 if initial_equity is None else float(initial_equity),
        }
    if not np.isfinite(series.to_numpy()).all():
        raise ValueError("equity series contains NaN or infinity.")

    if initial_equity is None:
        level_series = series.copy()
        start = float(series.iloc[0])
    else:
        _validate_positive_finite("initial_equity", initial_equity)
        level_series = pd.concat([pd.Series([float(initial_equity)]), series], ignore_index=True)
        start = float(initial_equity)

    final = float(series.iloc[-1])
    returns = level_series.pct_change().dropna()
    n_returns = len(returns)
    total_return = (final / start - 1.0) if start > 0.0 else 0.0
    if n_returns > 0 and start > 0.0 and final > 0.0:
        annualized_return = (final / start) ** (periods_per_year / n_returns) - 1.0
    else:
        annualized_return = 0.0

    annualized_vol = (
        float(returns.std(ddof=1)) * float(np.sqrt(periods_per_year))
        if n_returns > 1
        else 0.0
    )
    if not np.isfinite(annualized_vol):
        annualized_vol = 0.0

    running_peak = level_series.cummax()
    drawdown = level_series / running_peak.replace(0.0, np.nan) - 1.0
    max_drawdown = float(drawdown.min()) if drawdown.notna().any() else 0.0

    return {
        "observations": int(len(series)),
        "returns_observations": int(n_returns),
        "initial_equity": round(start, 6),
        "total_return": round(float(total_return), 6),
        "annualized_return": round(float(annualized_return), 6),
        "annualized_volatility": round(float(annualized_vol), 6),
        "sharpe": round(
            sharpe_from_returns(returns, periods_per_year=max(int(round(periods_per_year)), 1)),
            6,
        ),
        "max_drawdown": round(max_drawdown, 6),
        "final_equity": round(final, 6),
    }


def _align_frames(
    bars_by_symbol: Mapping[str, pd.DataFrame],
) -> tuple[pd.DatetimeIndex, dict[str, pd.DataFrame]]:
    """Validate symbol frames and return their sorted union timeline."""
    if not bars_by_symbol:
        raise ValueError("bars_by_symbol must contain at least one symbol.")

    frames: dict[str, pd.DataFrame] = {}
    for raw_symbol, bars in bars_by_symbol.items():
        if not isinstance(raw_symbol, str) or not raw_symbol:
            raise ValueError(f"symbol names must be non-empty strings, got {raw_symbol!r}.")
        if bars is None or len(bars) == 0:
            continue
        if not isinstance(bars, pd.DataFrame):
            raise TypeError(f"bars for {raw_symbol!r} must be a pandas DataFrame.")

        frame = bars.copy()
        parsed_index = pd.to_datetime(frame.index, utc=True, errors="coerce")
        if parsed_index.isna().any():
            raise ValueError(f"Bars for {raw_symbol} contain invalid timestamps.")
        if parsed_index.duplicated().any():
            duplicates = parsed_index[parsed_index.duplicated()].unique().tolist()[:3]
            raise ValueError(
                f"Bars for {raw_symbol} contain duplicate timestamps: {duplicates}."
            )
        frame.index = parsed_index
        frame = frame.sort_index()

        missing = {"open", "close"} - set(frame.columns)
        if missing:
            raise ValueError(f"Bars for {raw_symbol} are missing columns: {sorted(missing)}.")
        for column in ("open", "close"):
            numeric = pd.to_numeric(frame[column], errors="coerce")
            values = numeric.to_numpy(dtype=float)
            if not np.isfinite(values).all() or (values <= 0.0).any():
                raise ValueError(
                    f"Bars for {raw_symbol} contain a non-finite or non-positive {column}."
                )
            frame[column] = numeric.astype(float)
        if "volume" in frame.columns:
            volume = pd.to_numeric(frame["volume"], errors="coerce")
            volume_values = volume.to_numpy(dtype=float)
            bad_volume = np.isfinite(volume_values) & (volume_values < 0.0)
            if bad_volume.any():
                raise ValueError(f"Bars for {raw_symbol} contain negative volume.")
            frame["volume"] = volume.astype(float)
        else:
            frame["volume"] = np.nan
        frames[raw_symbol] = frame

    if not frames:
        raise ValueError("No usable bars supplied (all frames were empty).")

    index: pd.DatetimeIndex | None = None
    for frame in frames.values():
        index = frame.index if index is None else index.union(frame.index)
    assert index is not None
    return index.sort_values(), frames


def _prepare_targets(
    targets: pd.DataFrame,
    symbols: list[str],
    max_gross_exposure: float,
) -> pd.DataFrame:
    if targets is None or not isinstance(targets, pd.DataFrame):
        raise TypeError("targets must be a pandas DataFrame.")
    if targets.empty:
        raise ValueError("targets must contain at least one decision row.")

    parsed_index = pd.to_datetime(targets.index, utc=True, errors="coerce")
    if parsed_index.isna().any():
        raise ValueError("targets contain invalid timestamps.")
    if parsed_index.duplicated().any():
        duplicates = parsed_index[parsed_index.duplicated()].unique().tolist()[:3]
        raise ValueError(f"targets contain duplicate decision timestamps: {duplicates}.")

    unknown = [str(column) for column in targets.columns if str(column) not in symbols]
    if unknown:
        raise ValueError(f"targets contain unknown symbols: {unknown}.")

    frame = targets.copy()
    frame.index = parsed_index
    frame = frame.sort_index()
    for symbol in symbols:
        if symbol not in frame.columns:
            frame[symbol] = 0.0
        numeric = pd.to_numeric(frame[symbol], errors="coerce")
        values = numeric.to_numpy(dtype=float)
        if not np.isfinite(values).all():
            raise ValueError(f"targets for {symbol} contain NaN or infinity.")
        if (values < 0.0).any():
            raise ValueError(f"targets for {symbol} contain a negative weight.")
        if (values > 1.0 + _EPS).any():
            raise ValueError(f"targets for {symbol} contain a weight greater than 1.0.")
        frame[symbol] = numeric.astype(float)

    gross = frame.sum(axis=1)
    if (gross > max_gross_exposure + 1e-10).any():
        scale = np.minimum(1.0, max_gross_exposure / gross.replace(0.0, np.nan))
        frame = frame.mul(scale.fillna(1.0), axis=0)
    return frame[symbols]


def _scaled_event_weights(row: pd.Series, max_gross_exposure: float) -> pd.Series:
    weights = row.astype(float)
    gross = float(weights.sum())
    if gross > max_gross_exposure + _EPS and gross > 0.0:
        weights = weights * (max_gross_exposure / gross)
    return weights


def _price_at(frame: pd.DataFrame, ts: pd.Timestamp, column: str) -> float:
    if ts not in frame.index:
        return float("nan")
    try:
        return float(frame.at[ts, column])
    except (TypeError, ValueError):
        return float("nan")


def _last_valid(frame: pd.DataFrame, ts: pd.Timestamp, column: str) -> float:
    """Most recent valid price at or before ``ts``, or NaN when unavailable."""
    if column not in frame.columns:
        return float("nan")
    window = frame[column].loc[:ts]
    try:
        window = window[np.isfinite(window.astype(float))]
    except (TypeError, ValueError):
        return float("nan")
    if window.empty:
        return float("nan")
    return float(window.iloc[-1])


def _quantize_down(qty: float, rules: SymbolRules) -> float:
    if qty <= 0.0:
        return 0.0
    lot = rules.effective_lot_size
    if lot is None:
        return float(qty)
    return float(math.floor((qty + _EPS) / lot) * lot)


def _volume_cap_qty(frame: pd.DataFrame, ts: pd.Timestamp, rules: SymbolRules, qty: float) -> tuple[float, bool]:
    if rules.max_participation is None:
        return qty, True
    volume = _price_at(frame, ts, "volume")
    if not np.isfinite(volume) or volume <= 0.0:
        return 0.0, False
    return min(qty, volume * rules.max_participation), True


def _below_min_order(qty: float, reference_price: float, rules: SymbolRules, global_min_notional: float) -> bool:
    if qty <= _EPS:
        return True
    if qty < rules.min_order_qty - _EPS:
        return True
    min_notional = max(rules.min_order_notional, global_min_notional)
    return qty * reference_price < min_notional - _EPS


def _record_order(
    orders: list[dict],
    *,
    ts: pd.Timestamp,
    symbol: str,
    side: str,
    requested_qty: float,
    filled_qty: float,
    reference_price: float,
    reason: str,
    target_weight: float,
) -> None:
    orders.append(
        {
            "timestamp": ts,
            "symbol": symbol,
            "side": side,
            "requested_qty": round(float(requested_qty), 10),
            "filled_qty": round(float(filled_qty), 10),
            "reference_price": round(float(reference_price), 10)
            if np.isfinite(reference_price)
            else np.nan,
            "reason": reason,
            "target_weight": round(float(target_weight), 8),
        }
    )


def _execute_fill(
    *,
    ts: pd.Timestamp,
    symbol: str,
    side: str,
    qty: float,
    reference_price: float,
    costs: CostModel,
    target_weight: float,
) -> dict:
    fill_price = costs.execution_price(side, reference_price)
    notional = qty * fill_price
    commission = costs.commission(symbol, notional)
    slippage = abs(qty) * abs(fill_price - reference_price)
    return {
        "timestamp": ts,
        "symbol": symbol,
        "side": side,
        "qty": round(qty, 10),
        "price": round(fill_price, 10),
        "reference_price": round(reference_price, 10),
        "notional": round(notional, 10),
        "commission": round(commission, 10),
        "slippage": round(slippage, 10),
        "total_cost": round(commission + slippage, 10),
        "cost": round(commission + slippage, 10),
        "target_weight": round(target_weight, 8),
    }


def _known_portfolio_value(cash: float, positions: Mapping[str, float], last_closes: Mapping[str, float]) -> float:
    value = float(cash)
    for symbol, qty in positions.items():
        if abs(qty) <= _EPS:
            continue
        mark = last_closes.get(symbol)
        if mark is None or not np.isfinite(mark) or mark <= 0.0:
            raise RuntimeError(f"No known previous close available to value held position {symbol}.")
        value += qty * mark
    return value


def replay_portfolio(
    bars_by_symbol: Mapping[str, pd.DataFrame],
    targets: pd.DataFrame,
    *,
    initial_cash: float = 100_000.0,
    cost_model: CostModel | None = None,
    periods_per_year: float = 252.0,
    min_trade_notional: float = 1.0,
    max_gross_exposure: float = 1.0,
    symbol_rules: Mapping[str, SymbolRules] | None = None,
    default_symbol_rules: SymbolRules | None = None,
) -> ReplayResult:
    """Replay a sparse target-weight schedule over local bars.

    A target row at ``t`` is executable only at an open strictly after ``t``.
    When a symbol has no bar at that open, the order stays pending and can retry
    at the next available open. Cash clamps and participation caps also remain
    pending. A buy that is below the configured minimum order is recorded and
    skipped until a new target event. Marks use the current close when available
    and the last prior close otherwise; stale marks are named in the equity curve.
    """
    _validate_positive_finite("initial_cash", initial_cash)
    _validate_positive_finite("periods_per_year", periods_per_year)
    _validate_nonnegative_finite("min_trade_notional", min_trade_notional)
    if not np.isfinite(max_gross_exposure) or not 0.0 <= max_gross_exposure <= 1.0:
        raise ValueError("max_gross_exposure must be within [0, 1].")
    costs = cost_model or CostModel()
    if not isinstance(costs, CostModel):
        raise TypeError("cost_model must be a CostModel.")

    index, frames = _align_frames(bars_by_symbol)
    symbols = sorted(frames)
    target_frame = _prepare_targets(targets, symbols, max_gross_exposure)

    rules_by_symbol = {symbol: (default_symbol_rules or SymbolRules()) for symbol in symbols}
    if symbol_rules:
        for symbol, rules in symbol_rules.items():
            if symbol not in frames:
                raise ValueError(f"symbol_rules contains unknown symbol {symbol!r}.")
            if not isinstance(rules, SymbolRules):
                raise TypeError(f"symbol_rules[{symbol!r}] must be a SymbolRules instance.")
            rules_by_symbol[symbol] = rules

    cash = float(initial_cash)
    positions: dict[str, float] = {symbol: 0.0 for symbol in symbols}
    last_closes: dict[str, float] = {}
    trades: list[dict] = []
    orders: list[dict] = []
    equity_rows: list[dict] = []
    diagnostics = {
        "stale_mark_rows": 0,
        "stale_mark_symbols": [],
        "pending_order_events": 0,
        "off_grid_target_events": int((~target_frame.index.isin(index)).sum()),
        "unexecuted_target_events": 0,
        "deferred_order_events": 0,
    }

    pending = False
    active_event_ts: pd.Timestamp | None = None
    active_weights = pd.Series(0.0, index=symbols, dtype=float)

    for ts in index:
        event_position = target_frame.index.searchsorted(ts, side="left") - 1
        event_ts = target_frame.index[event_position] if event_position >= 0 else None

        if event_ts != active_event_ts:
            active_event_ts = event_ts
            if event_ts is None:
                active_weights = pd.Series(0.0, index=symbols, dtype=float)
            else:
                active_weights = _scaled_event_weights(target_frame.loc[event_ts], max_gross_exposure)
            pending = True

        if pending:
            known_value = _known_portfolio_value(cash, positions, last_closes)
            desired: dict[str, float | None] = {}
            for symbol in symbols:
                weight = float(active_weights[symbol])
                open_price = _price_at(frames[symbol], ts, "open")
                if not np.isfinite(open_price) or open_price <= 0.0:
                    desired[symbol] = None
                    continue
                desired[symbol] = _quantize_down(weight * known_value / open_price, rules_by_symbol[symbol])

            unresolved = False
            for symbol in symbols:
                wanted = desired[symbol]
                current = float(positions[symbol])
                if wanted is None:
                    if float(active_weights[symbol]) > _EPS or current > _EPS:
                        unresolved = True
                        diagnostics["deferred_order_events"] += 1
                        current_open = _price_at(frames[symbol], ts, "open")
                        estimated_price = current_open if np.isfinite(current_open) and current_open > 0.0 else _last_valid(frames[symbol], ts, "close")
                        if float(active_weights[symbol]) * known_value > current * max(estimated_price, _EPS):
                            deferred_side = "buy"
                        elif current > _EPS:
                            deferred_side = "sell"
                        else:
                            deferred_side = "buy"
                        _record_order(
                            orders,
                            ts=ts,
                            symbol=symbol,
                            side=deferred_side,
                            requested_qty=float("nan"),
                            filled_qty=0.0,
                            reference_price=open_price,
                            reason="missing_open",
                            target_weight=float(active_weights[symbol]),
                        )
                    continue
                if current > wanted + _EPS:
                    qty = _quantize_down(current - wanted, rules_by_symbol[symbol])
                    if qty <= _EPS:
                        continue
                    reference_price = _price_at(frames[symbol], ts, "open")
                    capped_qty, volume_available = _volume_cap_qty(
                        frames[symbol], ts, rules_by_symbol[symbol], qty
                    )
                    if not volume_available or capped_qty <= _EPS:
                        unresolved = True
                        diagnostics["deferred_order_events"] += 1
                        _record_order(
                            orders,
                            ts=ts,
                            symbol=symbol,
                            side="sell",
                            requested_qty=qty,
                            filled_qty=0.0,
                            reference_price=reference_price,
                            reason="participation_unavailable",
                            target_weight=float(active_weights[symbol]),
                        )
                        continue
                    fill_qty = _quantize_down(capped_qty, rules_by_symbol[symbol])
                    if fill_qty <= _EPS:
                        unresolved = True
                        continue
                    trade = _execute_fill(
                        ts=ts,
                        symbol=symbol,
                        side="sell",
                        qty=fill_qty,
                        reference_price=reference_price,
                        costs=costs,
                        target_weight=float(active_weights[symbol]),
                    )
                    cash += fill_qty * trade["price"] - trade["commission"]
                    positions[symbol] = current - fill_qty
                    trades.append(trade)
                    _record_order(
                        orders,
                        ts=ts,
                        symbol=symbol,
                        side="sell",
                        requested_qty=qty,
                        filled_qty=fill_qty,
                        reference_price=reference_price,
                        reason="filled" if fill_qty + _EPS >= qty else "participation_partial",
                        target_weight=float(active_weights[symbol]),
                    )
                    if fill_qty + max(_EPS, rules_by_symbol[symbol].effective_lot_size or _EPS) < qty:
                        unresolved = True

            buy_candidates: list[dict] = []
            for symbol in symbols:
                wanted = desired[symbol]
                if wanted is None:
                    continue
                current = float(positions[symbol])
                if wanted <= current + _EPS:
                    continue
                reference_price = _price_at(frames[symbol], ts, "open")
                rules = rules_by_symbol[symbol]
                raw_delta = wanted - current
                raw_delta = _quantize_down(raw_delta, rules)
                if raw_delta <= _EPS:
                    continue
                capped_delta, volume_available = _volume_cap_qty(frames[symbol], ts, rules, raw_delta)
                if not volume_available or capped_delta <= _EPS:
                    unresolved = True
                    diagnostics["deferred_order_events"] += 1
                    _record_order(
                        orders,
                        ts=ts,
                        symbol=symbol,
                        side="buy",
                        requested_qty=raw_delta,
                        filled_qty=0.0,
                        reference_price=reference_price,
                        reason="participation_unavailable",
                        target_weight=float(active_weights[symbol]),
                    )
                    continue
                capped_delta = _quantize_down(capped_delta, rules)
                if capped_delta <= _EPS:
                    unresolved = True
                    continue
                if _below_min_order(raw_delta, reference_price, rules, min_trade_notional):
                    _record_order(
                        orders,
                        ts=ts,
                        symbol=symbol,
                        side="buy",
                        requested_qty=raw_delta,
                        filled_qty=0.0,
                        reference_price=reference_price,
                        reason="below_min_order",
                        target_weight=float(active_weights[symbol]),
                    )
                    continue
                if capped_delta + max(_EPS, rules.effective_lot_size or _EPS) < raw_delta:
                    unresolved = True
                buy_candidates.append(
                    {
                        "symbol": symbol,
                        "qty": capped_delta,
                        "requested_qty": raw_delta,
                        "reference_price": reference_price,
                        "target_weight": float(active_weights[symbol]),
                    }
                )

            if buy_candidates:
                unit_cash = 0.0
                for candidate in buy_candidates:
                    symbol = candidate["symbol"]
                    reference_price = candidate["reference_price"]
                    commission_rate = costs.commission_bps_for(symbol) / 10_000.0
                    slip_rate = costs.slippage_bps / 10_000.0
                    unit_cash += candidate["qty"] * reference_price * (1.0 + slip_rate) * (1.0 + commission_rate)
                scale = min(1.0, cash / unit_cash) if unit_cash > 0.0 else 0.0
                if scale < 1.0 - _EPS:
                    unresolved = True

                for candidate in buy_candidates:
                    symbol = candidate["symbol"]
                    rules = rules_by_symbol[symbol]
                    reference_price = candidate["reference_price"]
                    desired_qty = _quantize_down(candidate["qty"] * scale, rules)
                    if desired_qty <= _EPS:
                        unresolved = True
                        diagnostics["deferred_order_events"] += 1
                        continue
                    if _below_min_order(desired_qty, reference_price, rules, min_trade_notional):
                        unresolved = True
                        diagnostics["deferred_order_events"] += 1
                        _record_order(
                            orders,
                            ts=ts,
                            symbol=symbol,
                            side="buy",
                            requested_qty=candidate["requested_qty"],
                            filled_qty=0.0,
                            reference_price=reference_price,
                            reason="cash_or_min_order_limit",
                            target_weight=candidate["target_weight"],
                        )
                        continue

                    fill_price = costs.execution_price("buy", reference_price)
                    commission = costs.commission(symbol, desired_qty * fill_price)
                    cash_out = desired_qty * fill_price + commission
                    if cash_out > cash + _EPS:
                        affordable = cash / ((fill_price) * (1.0 + costs.commission_bps_for(symbol) / 10_000.0))
                        desired_qty = _quantize_down(affordable, rules)
                        if desired_qty <= _EPS:
                            unresolved = True
                            diagnostics["deferred_order_events"] += 1
                            continue
                        fill_price = costs.execution_price("buy", reference_price)
                        commission = costs.commission(symbol, desired_qty * fill_price)
                        cash_out = desired_qty * fill_price + commission
                    if cash_out > cash + 1e-9:
                        raise RuntimeError("cash-aware buy sizing failed to keep cash non-negative.")
                    trade = _execute_fill(
                        ts=ts,
                        symbol=symbol,
                        side="buy",
                        qty=desired_qty,
                        reference_price=reference_price,
                        costs=costs,
                        target_weight=candidate["target_weight"],
                    )
                    cash -= desired_qty * trade["price"] + trade["commission"]
                    if cash < 0.0 and cash > -1e-7:
                        cash = 0.0
                    positions[symbol] += desired_qty
                    trades.append(trade)
                    _record_order(
                        orders,
                        ts=ts,
                        symbol=symbol,
                        side="buy",
                        requested_qty=candidate["requested_qty"],
                        filled_qty=desired_qty,
                        reference_price=reference_price,
                        reason="filled" if desired_qty + max(_EPS, rules.effective_lot_size or _EPS) >= candidate["requested_qty"] else "partial",
                        target_weight=candidate["target_weight"],
                    )
                    if desired_qty + max(_EPS, rules.effective_lot_size or _EPS) < candidate["requested_qty"]:
                        unresolved = True

            for symbol in symbols:
                wanted = desired[symbol]
                current = float(positions[symbol])
                if wanted is None:
                    continue
                tolerance = max(_EPS, (rules_by_symbol[symbol].effective_lot_size or 0.0) * 0.5)
                if abs(current - wanted) > tolerance:
                    unresolved = True
            pending = unresolved

        gross_exposure = 0.0
        net_exposure = 0.0
        stale_symbols: list[str] = []
        for symbol in symbols:
            close = _price_at(frames[symbol], ts, "close")
            if np.isfinite(close) and close > 0.0:
                last_closes[symbol] = close
            qty = float(positions[symbol])
            if abs(qty) <= _EPS:
                continue
            mark = last_closes.get(symbol)
            if not np.isfinite(close) or close <= 0.0:
                stale_symbols.append(symbol)
            if mark is None or not np.isfinite(mark) or mark <= 0.0:
                raise RuntimeError(f"No prior close available to mark position {symbol}.")
            gross_exposure += abs(qty * mark)
            net_exposure += qty * mark

        if stale_symbols:
            diagnostics["stale_mark_rows"] += 1
            diagnostics["stale_mark_symbols"] = sorted(
                set(diagnostics["stale_mark_symbols"]).union(stale_symbols)
            )

        equity = cash + net_exposure
        if cash < -1e-7:
            raise RuntimeError(f"Replay produced negative cash: {cash!r}.")
        if equity < -1e-7:
            raise RuntimeError(f"Replay produced negative equity: {equity!r}.")
        if gross_exposure > equity + 1e-6:
            raise RuntimeError("Replay produced leveraged gross exposure above equity.")
        equity_rows.append(
            {
                "timestamp": ts,
                "equity": round(equity, 10),
                "cash": round(max(cash, 0.0), 10),
                "gross_exposure": round(gross_exposure, 10),
                "net_exposure": round(net_exposure, 10),
                "stale_mark_symbols": ",".join(stale_symbols),
            }
        )

    diagnostics["unexecuted_target_events"] = int(
        sum(1 for event_ts in target_frame.index if event_ts >= index[-1])
    )
    diagnostics["pending_order_events"] = int(
        sum(1 for row in orders if row["reason"] != "filled")
    )

    equity_curve = pd.DataFrame(equity_rows, columns=EQUITY_COLUMNS)
    blotter = pd.DataFrame(trades, columns=TRADE_COLUMNS)
    order_frame = pd.DataFrame(orders, columns=ORDER_COLUMNS)
    metrics = portfolio_metrics(
        equity_curve["equity"],
        periods_per_year=periods_per_year,
        initial_equity=initial_cash,
    )
    metrics["periods_per_year"] = float(periods_per_year)
    metrics["total_commission"] = round(
        float(blotter["commission"].sum()) if not blotter.empty else 0.0, 10
    )
    metrics["total_slippage"] = round(
        float(blotter["slippage"].sum()) if not blotter.empty else 0.0, 10
    )
    metrics["total_costs"] = round(metrics["total_commission"] + metrics["total_slippage"], 10)
    metrics["total_trades"] = int(len(blotter))
    metrics["final_cash"] = round(float(equity_curve.iloc[-1]["cash"]) if not equity_curve.empty else initial_cash, 10)
    metrics["max_gross_exposure"] = float(max_gross_exposure)
    metrics["stale_mark_rows"] = int(diagnostics["stale_mark_rows"])
    metrics["off_grid_target_events"] = int(diagnostics["off_grid_target_events"])
    metrics["unexecuted_target_events"] = int(diagnostics["unexecuted_target_events"])
    metrics["pending_order_events"] = int(diagnostics["pending_order_events"])
    metrics["deferred_order_events"] = int(diagnostics["deferred_order_events"])

    return ReplayResult(
        trades=blotter,
        equity_curve=equity_curve,
        metrics=metrics,
        orders=order_frame,
        diagnostics=diagnostics,
    )


def constant_weight_targets(
    index: pd.DatetimeIndex,
    symbols: list[str],
    weight: float,
) -> pd.DataFrame:
    """Single explicit target event at the first timestamp.

    The event executes on the next available open, so the schedule is a genuine
    buy-and-hold decision rather than an every-bar rebalance instruction.
    """
    if not 0.0 <= weight <= 1.0:
        raise ValueError(f"weight must be within [0, 1], got {weight!r}.")
    if len(symbols) == 0:
        raise ValueError("symbols must contain at least one symbol.")
    parsed = pd.to_datetime(index, utc=True)
    if len(parsed) == 0:
        raise ValueError("index must contain at least one timestamp.")
    return pd.DataFrame(
        {symbol: float(weight) for symbol in symbols},
        index=pd.DatetimeIndex([parsed[0]]),
    )


def buy_and_hold_comparator(
    bars_by_symbol: Mapping[str, pd.DataFrame],
    *,
    initial_cash: float = 100_000.0,
    allocation: Mapping[str, float] | None = None,
    cost_model: CostModel | None = None,
    periods_per_year: float = 252.0,
    min_trade_notional: float = 0.0,
    max_gross_exposure: float = 1.0,
    symbol_rules: Mapping[str, SymbolRules] | None = None,
) -> ReplayResult:
    """Buy once at the first available open and hold without rebalancing."""
    index, frames = _align_frames(bars_by_symbol)
    symbols = sorted(frames)
    if allocation is None:
        weight = min(1.0, max_gross_exposure) / len(symbols)
        weights = {symbol: weight for symbol in symbols}
    else:
        unknown = set(allocation) - set(symbols)
        if unknown:
            raise ValueError(f"allocation contains unknown symbols: {sorted(unknown)}.")
        weights = {symbol: float(allocation.get(symbol, 0.0)) for symbol in symbols}
        if any((not np.isfinite(value)) or value < 0.0 or value > 1.0 for value in weights.values()):
            raise ValueError("allocation weights must be finite and within [0, 1].")
        if sum(weights.values()) > max_gross_exposure + _EPS:
            scale = max_gross_exposure / sum(weights.values())
            weights = {symbol: value * scale for symbol, value in weights.items()}

    decision_ts = index[0] - pd.Timedelta(nanoseconds=1)
    targets = pd.DataFrame([weights], index=pd.DatetimeIndex([decision_ts]))
    return replay_portfolio(
        frames,
        targets,
        initial_cash=initial_cash,
        cost_model=cost_model,
        periods_per_year=periods_per_year,
        min_trade_notional=min_trade_notional,
        max_gross_exposure=max_gross_exposure,
        symbol_rules=symbol_rules,
    )


def cash_baseline(
    index: pd.DatetimeIndex,
    *,
    initial_cash: float = 100_000.0,
    periods_per_year: float = 252.0,
) -> ReplayResult:
    """All-cash comparator with one marked row per supplied timestamp."""
    _validate_positive_finite("initial_cash", initial_cash)
    _validate_positive_finite("periods_per_year", periods_per_year)
    parsed = pd.to_datetime(index, utc=True)
    if parsed.isna().any():
        raise ValueError("index contains invalid timestamps.")
    equity_curve = pd.DataFrame(
        {
            "timestamp": parsed,
            "equity": float(initial_cash),
            "cash": float(initial_cash),
            "gross_exposure": 0.0,
            "net_exposure": 0.0,
            "stale_mark_symbols": "",
        },
        columns=EQUITY_COLUMNS,
    )
    metrics = portfolio_metrics(
        equity_curve["equity"],
        periods_per_year=periods_per_year,
        initial_equity=initial_cash,
    )
    metrics["periods_per_year"] = float(periods_per_year)
    metrics["total_cost"] = 0.0
    metrics["total_costs"] = 0.0
    metrics["total_trades"] = 0
    return ReplayResult(
        trades=pd.DataFrame(columns=TRADE_COLUMNS),
        equity_curve=equity_curve,
        metrics=metrics,
        orders=pd.DataFrame(columns=ORDER_COLUMNS),
        diagnostics={},
    )
