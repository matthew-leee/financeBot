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
import warnings
from dataclasses import dataclass, field
from datetime import datetime
from typing import Mapping

import numpy as np
import pandas as pd

import config
from src.analytics import sharpe_from_returns
from src.edge import (
    SymbolCostModel,
    all_in_round_trip_cost_bps,
    causal_atr_bps as _shared_causal_atr_bps,
    causal_atr_series,
    slippage_per_side_bps,
    true_range_bps_series,
)
from src.rate_guard import rate_guard_thresholds_dict

TRADE_COLUMNS: list[str] = [
    # ``decision_time`` is the timestamp the target became knowable; ``timestamp``
    # is the execution bar. Invariant I1 of SPEC-W2-06 requires
    # ``timestamp > decision_time`` strictly, enforced by ``assert_causal_fills``.
    "decision_time",
    "timestamp",
    "symbol",
    "side",
    "qty",
    "price",
    "reference_price",
    "notional",
    "commission",
    "spread",
    "slippage",
    "venue_fee",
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


def _timezone_key(value: object) -> tuple[bool, str | None]:
    """Return ``(is_aware, tz_name)`` for one timestamp-like index element.

    Unparseable values degrade to ``(False, None)`` so that the normal
    ``errors="coerce"`` pass reports them as invalid timestamps.
    """
    if isinstance(value, pd.Timestamp):
        zone = value.tz
        return (zone is not None, str(zone) if zone is not None else None)
    if isinstance(value, datetime):
        info = value.tzinfo
        aware = info is not None and value.utcoffset() is not None
        return (aware, str(info) if aware else None)
    if isinstance(value, str):
        try:
            parsed = pd.Timestamp(value)
        except (ValueError, TypeError):
            return (False, None)
        zone = parsed.tz
        return (zone is not None, str(zone) if zone is not None else None)
    return (False, None)


def _parse_utc_index(index: object, *, context: str) -> pd.DatetimeIndex:
    """Parse a timestamp index to UTC, rejecting a MIXED-timezone index.

    A naive index is normalized once (interpreted as UTC) and a single
    consistent tz-aware index is converted once. But a partially-aware index,
    or one that mixes distinct zones/offsets, has no single honest reading:
    coercing it with ``utc=True`` would silently shift some rows by hours and
    corrupt decision/fill ordering. SPEC-W2-06 requires that case to raise
    instead of guessing.
    """
    if not isinstance(index, pd.DatetimeIndex):
        signatures = {_timezone_key(value) for value in index}
        aware_zones = {zone for is_aware, zone in signatures if is_aware}
        has_naive = any(not is_aware for is_aware, _zone in signatures)
        if (has_naive and aware_zones) or len(aware_zones) > 1:
            zones = ", ".join(sorted(str(zone) for zone in aware_zones))
            naive = ", naive" if has_naive else ""
            raise ValueError(
                f"{context} mix timezones ({zones}{naive}); normalize every "
                "timestamp to a single timezone (preferably UTC) before "
                "replaying."
            )
    return pd.to_datetime(index, utc=True, errors="coerce")


@dataclass(frozen=True)
class CostModel:
    """Complete additive cost model for research replay (SPEC-W2-07).

    Units (read this before picking numbers):

    * ``spread_bps`` -- the FULL quoted bid-to-ask spread. It is charged ONCE per
      round trip: ``execution_price`` moves the buy fill up by half of it and the
      sell fill down by half of it.
    * ``commission_bps`` / ``slippage_bps`` / ``venue_fee_bps`` -- PER SIDE.
    * ``ai_cost_per_decision_usd`` -- a fixed dollar amount per DECISION, never
      per fill (one target row == one decision).
    * ``borrow_bps_per_day`` -- per-day borrow cost on the notional of a short
      position; only charged when the caller declares ``holding_days``.
    * ``safety_margin_bps`` -- the live hurdle's decision buffer, recorded only so
      live and replay can be compared exactly; it defaults to 0 for research.

    Costs are NEVER zero by default (invariant I4 of SPEC-W2-06): the defaults
    carry a real spread and a real slippage floor from ``config``. A genuinely
    zero-cost model must be built with :meth:`CostModel.zero_costs`, which
    requires the explicit ``allow_zero_costs`` opt-in and marks the resulting
    report ``evidence_valid = False`` (invariant I1 of SPEC-W2-07).

    The round-trip formula itself lives in :func:`src.edge.all_in_round_trip_cost_bps`
    and the ATR-scaled per-side slippage lives in
    :func:`src.edge.slippage_per_side_bps`, so the live net-edge hurdle and this
    replay can never disagree (I6 of SPEC-W2-04). ``slippage_bps`` is the FLOOR
    of that shared model; ``k_atr`` is its volatility coefficient, so a replay
    fill on a volatile bar pays the same slippage the live hurdle would charge.
    """

    spread_bps: float = config.DEFAULT_SPREAD_BPS
    commission_bps: float = config.EQUITY_COMMISSION_BPS
    slippage_bps: float = config.SLIPPAGE_MIN_BPS
    venue_fee_bps: float = config.DEFAULT_VENUE_FEE_BPS
    ai_cost_per_decision_usd: float = config.AI_COST_PER_DECISION_USD
    borrow_bps_per_day: float = 0.0
    per_symbol_commission_bps: Mapping[str, float] = field(default_factory=dict)
    allow_zero_costs: bool = False
    safety_margin_bps: float = 0.0
    #: ATR coefficient of the shared slippage model (SPEC-W2-04 I6).
    k_atr: float = float(getattr(config, "SLIPPAGE_ATR_COEFF", 0.10))

    def __post_init__(self) -> None:
        _validate_nonnegative_finite("spread_bps", self.spread_bps)
        _validate_nonnegative_finite("commission_bps", self.commission_bps)
        _validate_nonnegative_finite("slippage_bps", self.slippage_bps)
        _validate_nonnegative_finite("k_atr", self.k_atr)
        _validate_nonnegative_finite("venue_fee_bps", self.venue_fee_bps)
        _validate_nonnegative_finite(
            "ai_cost_per_decision_usd", self.ai_cost_per_decision_usd
        )
        _validate_nonnegative_finite("borrow_bps_per_day", self.borrow_bps_per_day)
        _validate_nonnegative_finite("safety_margin_bps", self.safety_margin_bps)
        if self.slippage_bps >= 10_000.0 or self.spread_bps >= 20_000.0:
            raise ValueError(
                "spread_bps/slippage_bps must be small enough to keep a positive "
                "fill price (slippage < 10000, spread < 20000)."
            )
        per_symbol = {
            str(symbol): float(value)
            for symbol, value in self.per_symbol_commission_bps.items()
        }
        for symbol, value in per_symbol.items():
            _validate_nonnegative_finite(
                f"per_symbol_commission_bps[{symbol!r}]", value
            )
        object.__setattr__(self, "per_symbol_commission_bps", per_symbol)
        if self.is_zero_cost and not self.allow_zero_costs:
            raise ValueError(
                "CostModel is all-zero: a research run may not silently assume free "
                "trading. Set explicit costs, or opt in with allow_zero_costs=True "
                "(CostModel.zero_costs()) and the resulting report is marked "
                "evidence_valid=False."
            )

    # -- construction -------------------------------------------------------

    @classmethod
    def zero_costs(cls, **overrides: object) -> "CostModel":
        """Explicit zero-cost model for tests/unit fixtures (NOT evidence).

        Any run using this model must be labelled ``evidence_valid=False``. It is
        a separate constructor precisely so a zero-cost model cannot appear by
        accident (SPEC-W2-06 I4 / SPEC-W2-07 I1).
        """
        defaults: dict = {
            "spread_bps": 0.0,
            "commission_bps": 0.0,
            "slippage_bps": 0.0,
            # A zero-cost fixture must be free at ANY volatility: leaving the
            # ATR coefficient in place would charge slippage on a volatile bar
            # and make ``is_zero_cost`` a lie.
            "k_atr": 0.0,
            "venue_fee_bps": 0.0,
            "ai_cost_per_decision_usd": 0.0,
            "borrow_bps_per_day": 0.0,
        }
        defaults.update(overrides)
        defaults["allow_zero_costs"] = True
        return cls(**defaults)

    # -- properties ---------------------------------------------------------

    @property
    def is_zero_cost(self) -> bool:
        """True when this model charges nothing at all (invalid evidence).

        A per-symbol commission override counts: a model that is free for SPY
        but charges crypto fees is NOT zero-cost.
        """
        return not any(
            (
                self.spread_bps,
                self.commission_bps,
                self.slippage_bps,
                self.venue_fee_bps,
                self.ai_cost_per_decision_usd,
                self.borrow_bps_per_day,
                self.safety_margin_bps,
                *self.per_symbol_commission_bps.values(),
            )
        )

    @property
    def evidence_valid(self) -> bool:
        """A zero-cost run cannot support a profitability claim."""
        return not self.is_zero_cost

    @property
    def round_trip_bps(self) -> float:
        """Base round-trip bps: full spread + 2x (commission, slippage, venue)."""
        return all_in_round_trip_cost_bps(
            spread_bps=self.spread_bps,
            commission_bps_per_side=self.commission_bps,
            slippage_bps_per_side=self.slippage_bps,
            safety_margin_bps=self.safety_margin_bps,
            venue_fee_bps_per_side=self.venue_fee_bps,
        )

    # -- helpers ------------------------------------------------------------

    def commission_bps_for(self, symbol: str) -> float:
        """Commission in bps for ``symbol`` -- the LIVE lookup, not a copy.

        SPEC-W2-04 I6: this delegates to the :class:`src.edge.SymbolCostModel`
        projection, so a research run pays exactly what the live hurdle charges
        and the two lookups can never drift. Concretely it inherits the two
        rules the live model has and a bare dict lookup did not:

        * ``BTC/USD`` and ``btc-usd`` are the SAME instrument, so a symbol
          override registered under either spelling applies; and
        * a crypto pair nobody listed explicitly still pays
          ``config.CRYPTO_COMMISSION_BPS`` rather than the (zero) equity
          default -- a crypto round trip must never look commission-free just
          because the replay's cost model was left at its defaults.
        """
        return float(self.to_symbol_cost_model().commission_bps_for(symbol))

    def slippage_bps_for(
        self,
        symbol: str,
        notional: float | None = None,
        *,
        atr_bps: float | None = None,
    ) -> float:
        """Per-side slippage in bps for ``symbol`` at ``notional``/``atr_bps``.

        Delegates to :func:`src.edge.slippage_per_side_bps` -- the SAME
        ATR-scaled function the live hurdle uses (SPEC-W2-04 I6):
        ``max(slippage_bps, k_atr * atr_bps)``. ``slippage_bps`` is the floor, so
        a missing/negative ATR still pays it rather than claiming a free fill.
        No market-impact curve is claimed; the notional is validated so a
        NaN/negative size cannot silently zero the cost.
        """
        if notional is not None:
            _validate_nonnegative_finite("notional", float(notional))
        return slippage_per_side_bps(
            atr_bps, min_bps=float(self.slippage_bps), k_atr=float(self.k_atr)
        )

    def round_trip_cost_bps(self, symbol: str = "", *, atr_bps: float | None = None) -> float:
        """All-in round-trip bps for ``symbol`` (the live hurdle's formula)."""
        return all_in_round_trip_cost_bps(
            spread_bps=self.spread_bps,
            commission_bps_per_side=self.commission_bps_for(symbol),
            slippage_bps_per_side=self.slippage_bps_for(symbol, atr_bps=atr_bps),
            safety_margin_bps=self.safety_margin_bps,
            venue_fee_bps_per_side=self.venue_fee_bps,
        )

    def to_symbol_cost_model(self) -> SymbolCostModel:
        """Project this model onto the live :class:`src.edge.SymbolCostModel`.

        SPEC-W2-04 I6: a research run that wants to evaluate the LIVE hurdle must
        reuse these very inputs (including ``k_atr``), never a second,
        independently configured model.
        """
        return SymbolCostModel(
            commission_bps=float(self.commission_bps),
            slippage_min_bps=float(self.slippage_bps),
            k_atr=float(self.k_atr),
            safety_margin_bps=float(self.safety_margin_bps),
            venue_fee_bps=float(self.venue_fee_bps),
            ai_cost_per_decision_usd=float(self.ai_cost_per_decision_usd),
            per_symbol_commission_bps=dict(self.per_symbol_commission_bps),
        )

    def execution_price(
        self,
        side: str,
        reference_price: float,
        *,
        symbol: str = "",
        atr_bps: float | None = None,
    ) -> float:
        """Apply HALF the quoted spread plus slippage to a reference price.

        ``reference_price`` is the bar's mid. A buy pays the half-spread and the
        slippage; a sell receives the half-spread less the slippage. ``atr_bps``
        feeds the shared ATR-scaled slippage function, so a volatile bar is
        never filled as if it were calm.
        """
        if not np.isfinite(reference_price) or reference_price <= 0.0:
            raise ValueError(f"reference_price must be positive, got {reference_price!r}.")
        one_way = (
            self.spread_bps / 2.0 + self.slippage_bps_for(symbol, atr_bps=atr_bps)
        ) / 10_000.0
        if side == "buy":
            return float(reference_price) * (1.0 + one_way)
        if side == "sell":
            return float(reference_price) * (1.0 - one_way)
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}.")

    def commission(self, symbol: str, notional: float) -> float:
        """Commission charged on the absolute fill notional."""
        return abs(float(notional)) * (self.commission_bps_for(symbol) / 10_000.0)

    def venue_fee(self, notional: float) -> float:
        """Venue/regulatory fee charged on the absolute fill notional."""
        return abs(float(notional)) * (self.venue_fee_bps / 10_000.0)

    def borrow_cost_usd(self, notional: float, holding_days: float) -> float:
        """Borrow cost for holding ``notional`` of a short for ``holding_days``."""
        days = _validate_nonnegative_finite("holding_days", holding_days)
        return abs(float(notional)) * (self.borrow_bps_per_day / 10_000.0) * days

    def total_cost_usd(
        self,
        symbol: str,
        notional: float,
        *,
        include_ai_decision: bool = False,
        holding_days: float = 0.0,
    ) -> float:
        """Complete dollar cost of trading ``notional`` of ``symbol``.

        Additive contract (SPEC-W2-07):

            spread_bps * notional/1e4
          + commission_bps(symbol) * notional/1e4
          + slippage_bps(symbol, notional) * notional/1e4   (the ATR-scaled
            slippage is applied at FILL time; this $ contract uses the floor)
          + venue_fee_bps * notional/1e4
          + ai_cost_per_decision_usd            (only when requested)
          + borrow_bps_per_day * notional/1e4 * holding_days

        ``spread_bps`` here is the round-trip spread (both sides); commission,
        slippage and venue fee are charged once each for this leg, exactly as the
        replay actually pays them. USD only (documented limitation: no FX).
        """
        # A negative notional is a caller bug (a short is a SIDE, not a negative
        # size), so it is rejected rather than silently turned into a cost.
        amount = _validate_nonnegative_finite("notional", float(notional))
        days = _validate_nonnegative_finite("holding_days", holding_days)
        per_notional = (
            self.spread_bps
            + self.commission_bps_for(symbol)
            + self.slippage_bps_for(symbol, amount)
            + self.venue_fee_bps
            + self.safety_margin_bps
        )
        cost = per_notional * amount / 10_000.0
        if include_ai_decision:
            cost += float(self.ai_cost_per_decision_usd)
        if days:
            cost += self.borrow_bps_per_day * amount / 10_000.0 * days
        return float(cost)

    def total_cost_bps(
        self,
        symbol: str,
        notional: float,
        *,
        include_ai_decision: bool = False,
        holding_days: float = 0.0,
    ) -> float:
        """``total_cost_usd`` expressed in bps of ``notional``.

        A zero notional has no meaningful bps ratio: the result is ``inf`` when
        any dollar cost remains (the fixed AI decision cost), else ``0.0``. That
        is the documented "division explained" case from SPEC-W2-07 -- a free
        trade is only ever reported when it really is free.
        """
        amount = _validate_nonnegative_finite("notional", float(notional))
        cost = self.total_cost_usd(
            symbol,
            amount,
            include_ai_decision=include_ai_decision,
            holding_days=holding_days,
        )
        if amount == 0.0:
            return 0.0 if cost == 0.0 else float("inf")
        return float(cost / amount * 10_000.0)

    def cost_inputs(self) -> dict:
        """JSON-serialisable record of every input this model charged.

        Every report records this so a reader can recompute the fee schedule
        instead of trusting a prose claim (SPEC-W2-06 I4 / SPEC-W2-07 I3).
        """
        return {
            "spread_bps": float(self.spread_bps),
            "commission_bps": float(self.commission_bps),
            "slippage_bps": float(self.slippage_bps),
            "k_atr": float(self.k_atr),
            "venue_fee_bps": float(self.venue_fee_bps),
            "ai_cost_per_decision_usd": float(self.ai_cost_per_decision_usd),
            "borrow_bps_per_day": float(self.borrow_bps_per_day),
            "safety_margin_bps": float(self.safety_margin_bps),
            "per_symbol_commission_bps": dict(self.per_symbol_commission_bps),
            "allow_zero_costs": bool(self.allow_zero_costs),
            "round_trip_bps": self.round_trip_bps,
            "is_zero_cost": self.is_zero_cost,
            "evidence_valid": self.evidence_valid,
            "currency": "USD",
        }

    def cost(self, notional: float) -> float:
        """DEPRECATED -- use :meth:`total_cost_usd` instead.

        The old helper charged commission only, silently ignoring spread,
        slippage, venue fees and AI spend. It is kept working for backward
        compatibility but emits a ``DeprecationWarning`` so no new code adopts it.
        """
        warnings.warn(
            "CostModel.cost() is deprecated and only charges commission; use "
            "CostModel.total_cost_usd(symbol, notional) or total_cost_bps().",
            DeprecationWarning,
            stacklevel=2,
        )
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


# SPEC-W2-06 I5 compatibility shim: the retired backtest entry points expose
# ``BacktestResult``; the only accepted evidence type is this canonical replay
# result, so both names must resolve to the SAME class (never a divergent copy).
BacktestResult = ReplayResult


def _validate_nonnegative_finite(name: str, value: float) -> float:
    """Reject NaN/inf/negative cost or size inputs; return the float when valid."""
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{name} must be a finite non-negative number, got {value!r}."
        ) from exc
    if isinstance(value, bool) or not np.isfinite(number) or number < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}.")
    return float(number)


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
        parsed_index = _parse_utc_index(
            frame.index, context=f"Bars for {raw_symbol}"
        )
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

    parsed_index = _parse_utc_index(targets.index, context="targets")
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


ATR_LOOKBACK_BARS: int = 14


def _true_range_series(frame: pd.DataFrame) -> pd.Series | None:
    """Per-bar TRUE RANGE in bps of the bar's close, or None when undefined.

    SPEC-W2-04 I6: this is ``src.edge.true_range_bps_series`` -- the LIVE
    hurdle's definition -- so a replay fill and a live fill can never disagree
    about the volatility they pay for. True range is only defined by real range
    evidence: an ``atr_bps`` column (already in bps) or all of
    ``high``/``low``/``close`` (max of ``high-low``, ``|high-prev_close|``,
    ``|low-prev_close|``, each normalised by THAT bar's close). A close-only
    frame has NO honest range, so it returns ``None``.
    """
    return true_range_bps_series(frame)


def _causal_atr_series(
    frame: pd.DataFrame,
    lookback: int = ATR_LOOKBACK_BARS,
) -> pd.Series:
    """Precomputed rolling CAUSAL ATR(bps), aligned to ``frame.index``.

    The value at bar ``t`` averages the true ranges of the ``lookback`` bars at
    or BEFORE ``t`` only, so the execution bar's own range can never leak into
    the cost of filling it. Bars with fewer than two known ranges report ``NaN``
    (one observation is not a statistic), and a frame without range evidence
    reports ``NaN`` throughout: both make the caller fall back to the slippage
    FLOOR, never to a free fill.

    A bar with NO range evidence of its own (a NaN/non-positive close, a missing
    high OR low, a crossed high < low) also reports ``NaN`` -- never the rolling
    mean of the older bars in the window. ``rolling.mean`` happily averages
    around a NaN, which is how a corrupt decision bar inherited yesterday's ATR
    while :func:`src.edge.causal_atr_bps` reported ``None`` for the same stamp.

    SPEC-W2-04 I6: this is ``src.edge.causal_atr_series`` -- the LIVE hurdle's
    one implementation -- so a live fill and a replay fill can never disagree
    about the volatility they pay for. Computed once per symbol by
    :func:`replay_portfolio` so the per-event lookup is a cheap index lookup
    instead of a DataFrame slice + conversion per bar.
    """
    return causal_atr_series(frame, lookback=lookback)


def _asof_value(series: pd.Series, as_of: pd.Timestamp) -> float | None:
    """``series`` AT the most recent bar at or before ``as_of`` (None if unknown).

    The value is read at that exact bar, never "the last FINITE value":
    ``Series.asof`` skips NaN, so a bar whose true range is missing/corrupt (a
    NaN high/low/close) would silently inherit an OLDER bar's rolling ATR while
    :func:`src.edge.causal_atr_bps` returns ``None`` for the same stamp. The
    replay and the live hurdle must agree on volatility (SPEC-W2-04 I6), so a
    non-finite value at the decision bar is reported as unknown.
    """
    if not isinstance(series, pd.Series) or series.empty:
        return None
    try:
        label = series.index.asof(as_of)
    except (TypeError, ValueError, KeyError):
        return None
    if label is None or (isinstance(label, float) and not np.isfinite(label)):
        return None
    try:
        value = series.loc[label]
    except (TypeError, ValueError, KeyError):
        return None
    if isinstance(value, pd.Series):  # duplicated index -> take the last row
        value = value.iloc[-1] if not value.empty else float("nan")
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) else None


def _causal_atr_bps(
    frame: pd.DataFrame,
    as_of: pd.Timestamp,
    lookback: int = ATR_LOOKBACK_BARS,
) -> float | None:
    """Causal ATR in bps known at ``as_of``, or ``None`` when undefined.

    SPEC-W2-04 I6: delegates to :func:`src.edge.causal_atr_bps` -- the SAME
    function the live path (:mod:`src.execution`) and the feature store call.
    A single implementation means a live hurdle and a research replay price the
    same volatility identically. A close-only frame, or a decision stamp with
    fewer than two known bars, has no honest ATR: ``None`` makes the cost model
    charge its slippage FLOOR.
    """
    return _shared_causal_atr_bps(frame, as_of, lookback=lookback)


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
    decision_time: pd.Timestamp,
    ts: pd.Timestamp,
    symbol: str,
    side: str,
    qty: float,
    reference_price: float,
    costs: CostModel,
    target_weight: float,
    atr_bps: float | None = None,
) -> dict:
    """Price one fill and attribute every cost component separately.

    ``fill_price`` already carries half the quoted spread plus slippage, so the
    cash movement is honest on its own. The ``spread`` / ``slippage`` columns
    split that price impact back out (for attribution), and ``venue_fee`` is
    charged on top of the price like commission is. ``atr_bps`` (the causal ATR
    known at the decision) feeds the shared ATR-scaled slippage model, so the
    attributed ``slippage`` column matches the price impact actually paid.
    """
    fill_price = costs.execution_price(
        side, reference_price, symbol=symbol, atr_bps=atr_bps
    )
    notional = qty * fill_price
    commission = costs.commission(symbol, notional)
    spread_cost = abs(qty) * reference_price * (costs.spread_bps / 2.0) / 10_000.0
    slippage = (
        abs(qty)
        * reference_price
        * (costs.slippage_bps_for(symbol, atr_bps=atr_bps) / 10_000.0)
    )
    venue_fee = costs.venue_fee(notional)
    total_cost = commission + spread_cost + slippage + venue_fee
    return {
        "decision_time": decision_time,
        "timestamp": ts,
        "symbol": symbol,
        "side": side,
        "qty": round(qty, 10),
        "price": round(fill_price, 10),
        "reference_price": round(reference_price, 10),
        "notional": round(notional, 10),
        "commission": round(commission, 10),
        "spread": round(spread_cost, 10),
        "slippage": round(slippage, 10),
        "venue_fee": round(venue_fee, 10),
        "total_cost": round(total_cost, 10),
        "cost": round(total_cost, 10),
        "target_weight": round(target_weight, 8),
    }


def assert_causal_fills(trades: pd.DataFrame) -> None:
    """Enforce SPEC-W2-06 I1: every ``fill_time > decision_time`` STRICTLY.

    Raises :class:`RuntimeError` naming the first offending row. This is the
    single guard that makes a same-bar fill impossible to publish: the replay
    calls it on its own blotter before returning, and tests call it on crafted
    frames to prove the check bites.
    """
    if trades is None or len(trades) == 0:
        return
    missing = {"decision_time", "timestamp"} - set(trades.columns)
    if missing:
        raise ValueError(f"trades are missing causality columns: {sorted(missing)}.")
    decision_times = pd.to_datetime(trades["decision_time"], utc=True, errors="coerce")
    fill_times = pd.to_datetime(trades["timestamp"], utc=True, errors="coerce")
    if decision_times.isna().any() or fill_times.isna().any():
        raise ValueError("trades contain an unparseable decision_time/timestamp.")
    # ``to_datetime`` may return a Series; compare positionally so a weird index
    # cannot hide a violation.
    decisions = list(decision_times)
    fills = list(fill_times)
    for position, (decision, fill) in enumerate(zip(decisions, fills)):
        if not fill > decision:
            raise RuntimeError(
                "non-causal fill: fill_time "
                f"{fill.isoformat()} <= decision_time {decision.isoformat()} "
                f"(row {position}, symbol={trades.iloc[position]['symbol']!r}). "
                "A decision may only be executed at a STRICTLY later bar "
                "(SPEC-W2-06 I1)."
            )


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
    """Replay a sparse target-weight schedule over local bars (CAUSAL, costed).

    A target row at ``t`` is executable only at an open strictly after ``t``
    (SPEC-W2-06 I1): the blotter carries both ``decision_time`` and
    ``timestamp`` and :func:`assert_causal_fills` refuses to return a same-bar
    fill. When a symbol has no bar at that open, the order stays pending and can
    retry at the next available open. Cash clamps and participation caps also
    remain pending. A buy that is below the configured minimum order is recorded
    and skipped until a new target event. Marks use the current close when
    available and the last prior close otherwise; stale marks are named in the
    equity curve.

    Every fill pays the full :class:`CostModel` (half-spread + slippage in the
    price, commission and venue fee on the notional) and every target event pays
    the fixed AI cost once. ``diagnostics``/``metrics`` carry the exact cost
    inputs plus ``evidence_valid`` (False for an explicit zero-cost model).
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
        "ai_decisions": 0,
        "ai_spend_usd": 0.0,
        # SPEC-W2-06 I4 / SPEC-W2-07 I1: a zero-cost model is not evidence.
        "evidence_valid": bool(costs.evidence_valid),
        "cost_inputs": costs.cost_inputs(),
        # SPEC-W2-03 I5: record the macro thresholds that were in force.
        "rate_guard_thresholds": rate_guard_thresholds_dict(),
    }

    pending = False
    active_event_ts: pd.Timestamp | None = None
    active_weights = pd.Series(0.0, index=symbols, dtype=float)
    # Causal ATR per symbol, snapshotted at the ACTIVE decision stamp. Pricing a
    # fill with the execution bar's own volatility would be look-ahead; pricing
    # it with none at all under-charges volatile fills (SPEC-W2-04 I6).
    #
    # Precomputed ONCE per symbol, before the bar loop: the old per-event slice
    # + ``to_numeric`` of the whole history made the loop O(bars^2) and only
    # looked causal. A close-only frame yields an all-NaN series, so its fills
    # pay the slippage floor instead of a fabricated close-to-close "range".
    atr_series_by_symbol: dict[str, pd.Series] = {
        symbol: _causal_atr_series(frames[symbol]) for symbol in symbols
    }
    active_atr_bps: dict[str, float | None] = {}
    ai_spend_usd = 0.0

    for ts in index:
        event_position = target_frame.index.searchsorted(ts, side="left") - 1
        event_ts = target_frame.index[event_position] if event_position >= 0 else None

        if event_ts != active_event_ts:
            active_event_ts = event_ts
            if event_ts is None:
                active_weights = pd.Series(0.0, index=symbols, dtype=float)
                active_atr_bps = {}
            else:
                active_weights = _scaled_event_weights(target_frame.loc[event_ts], max_gross_exposure)
                active_atr_bps = {
                    symbol: _asof_value(atr_series_by_symbol[symbol], event_ts)
                    for symbol in symbols
                }
                # SPEC-W2-07 I2: AI spend is charged PER DECISION (one target
                # event), never per fill, and it leaves the account like any
                # other cost so the equity curve nets it out.
                decision_cost = float(costs.ai_cost_per_decision_usd)
                if decision_cost > 0.0:
                    cash -= decision_cost
                    ai_spend_usd += decision_cost
                    diagnostics["ai_decisions"] += 1
                    if cash < -1e-7:
                        raise RuntimeError(
                            "AI decision cost exhausted the replay cash; refusing to "
                            "mark an account that cannot pay for its own decisions."
                        )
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
                        decision_time=active_event_ts,
                        ts=ts,
                        symbol=symbol,
                        side="sell",
                        qty=fill_qty,
                        reference_price=reference_price,
                        costs=costs,
                        target_weight=float(active_weights[symbol]),
                        atr_bps=active_atr_bps.get(symbol),
                    )
                    cash += (
                        fill_qty * trade["price"]
                        - trade["commission"]
                        - trade["venue_fee"]
                    )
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
                        "atr_bps": active_atr_bps.get(symbol),
                    }
                )

            if buy_candidates:
                unit_cash = 0.0
                for candidate in buy_candidates:
                    symbol = candidate["symbol"]
                    reference_price = candidate["reference_price"]
                    # Half-spread + slippage move the fill price; commission and
                    # venue fees are both charged on the FILL notional, so the
                    # per-share budget must use the fill price for all three.
                    fill_price = costs.execution_price(
                        "buy", reference_price, symbol=symbol, atr_bps=candidate["atr_bps"]
                    )
                    per_share = fill_price * (
                        1.0
                        + costs.commission_bps_for(symbol) / 10_000.0
                        + costs.venue_fee_bps / 10_000.0
                    )
                    unit_cash += candidate["qty"] * per_share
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

                    fill_price = costs.execution_price(
                        "buy", reference_price, symbol=symbol, atr_bps=candidate["atr_bps"]
                    )
                    commission = costs.commission(symbol, desired_qty * fill_price)
                    venue_fee = costs.venue_fee(desired_qty * fill_price)
                    cash_out = desired_qty * fill_price + commission + venue_fee
                    if cash_out > cash + _EPS:
                        per_share = fill_price * (
                            1.0
                            + costs.commission_bps_for(symbol) / 10_000.0
                            + costs.venue_fee_bps / 10_000.0
                        )
                        # Haircut by one part in 1e12 so float round-off cannot
                        # push the recomputed cash_out a hair above cash.
                        affordable = (
                            (cash / per_share) * (1.0 - 1e-12) if per_share > 0.0 else 0.0
                        )
                        desired_qty = _quantize_down(affordable, rules)
                        if desired_qty <= _EPS:
                            unresolved = True
                            diagnostics["deferred_order_events"] += 1
                            continue
                        fill_price = costs.execution_price(
                            "buy", reference_price, symbol=symbol, atr_bps=candidate["atr_bps"]
                        )
                        commission = costs.commission(symbol, desired_qty * fill_price)
                        venue_fee = costs.venue_fee(desired_qty * fill_price)
                        cash_out = desired_qty * fill_price + commission + venue_fee
                    if cash_out > cash + 1e-9:
                        raise RuntimeError("cash-aware buy sizing failed to keep cash non-negative.")
                    trade = _execute_fill(
                        decision_time=active_event_ts,
                        ts=ts,
                        symbol=symbol,
                        side="buy",
                        qty=desired_qty,
                        reference_price=reference_price,
                        costs=costs,
                        target_weight=candidate["target_weight"],
                        atr_bps=candidate["atr_bps"],
                    )
                    cash -= (
                        desired_qty * trade["price"]
                        + trade["commission"]
                        + trade["venue_fee"]
                    )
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
    # SPEC-W2-06 I1: refuse to publish a blotter containing a same-bar fill.
    assert_causal_fills(blotter)
    diagnostics["ai_spend_usd"] = round(float(ai_spend_usd), 10)
    metrics = portfolio_metrics(
        equity_curve["equity"],
        periods_per_year=periods_per_year,
        initial_equity=initial_cash,
    )
    metrics["periods_per_year"] = float(periods_per_year)
    metrics["total_commission"] = round(
        float(blotter["commission"].sum()) if not blotter.empty else 0.0, 10
    )
    metrics["total_spread"] = round(
        float(blotter["spread"].sum()) if not blotter.empty else 0.0, 10
    )
    metrics["total_slippage"] = round(
        float(blotter["slippage"].sum()) if not blotter.empty else 0.0, 10
    )
    metrics["total_venue_fees"] = round(
        float(blotter["venue_fee"].sum()) if not blotter.empty else 0.0, 10
    )
    metrics["ai_spend_usd"] = round(float(ai_spend_usd), 10)
    metrics["total_costs"] = round(
        metrics["total_commission"]
        + metrics["total_spread"]
        + metrics["total_slippage"]
        + metrics["total_venue_fees"]
        + metrics["ai_spend_usd"],
        10,
    )
    metrics["evidence_valid"] = bool(costs.evidence_valid)
    metrics["round_trip_cost_bps"] = float(costs.round_trip_bps)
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
    parsed = _parse_utc_index(index, context="index")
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
    """Buy once at the first available open AFTER the first bar; then hold.

    SPEC-W2-06 I1: the buy-and-hold decision is stamped at ``index[0]`` (its
    actual, knowable timestamp) and therefore fills at ``index[1]``'s open. A
    comparator that filled at ``index[0]`` would need the ``-1 ns`` backdating
    trick this module now refuses everywhere.
    """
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

    # SPEC-W2-06 I1: the decision is stamped at the FIRST bar itself, never
    # backdated. ``replay_portfolio`` only activates an event at a bar strictly
    # later than its stamp, so this buys at ``index[1]``'s open -- timestamp
    # laundering (``index[0] - 1ns``) is not required and is forbidden.
    decision_ts = index[0]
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
    parsed = _parse_utc_index(index, context="index")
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
    metrics["total_commission"] = 0.0
    metrics["total_spread"] = 0.0
    metrics["total_slippage"] = 0.0
    metrics["total_venue_fees"] = 0.0
    metrics["ai_spend_usd"] = 0.0
    metrics["total_trades"] = 0
    return ReplayResult(
        trades=pd.DataFrame(columns=TRADE_COLUMNS),
        equity_curve=equity_curve,
        metrics=metrics,
        orders=pd.DataFrame(columns=ORDER_COLUMNS),
        diagnostics={},
    )
