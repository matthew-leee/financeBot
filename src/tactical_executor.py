"""
Tactical Executor -- continuous intraday execution inside strategist envelopes.

The executor is the *fast* brain. It consumes the daily AllocationMatrix emitted
by the strategist and nudges real positions toward each symbol''s target weight,
timing entries/exits with intraday microstructure features. It is deliberately
subordinate to the strategist and the risk machine:

  * It may trade only inside the strategist''s per-symbol envelopes.
  * It re-applies the hard MAX_POSITION_SIZE cap on every order -- model logic
    can never widen the per-order notional guardrail.
  * Its processing universe always includes core, hedge, allocation, broker, and
    internal FIFO symbols, so orphaned hedges are always seen and exited.

Live model-role contract (SPEC-W1-07):
  * ``expected_return`` is the ONLY role that must come from a model artifact
    (``REQUIRED_LIVE_MODEL_ROLES``). The registry is verified in ``__init__``,
    so a direct (non-``run_bot``) construction cannot skip the contract (I7).
  * A registry is MANDATORY and must expose a callable ``verify()``. There is no
    "research path" that silently starts unverified: a missing registry (or one
    without ``verify``) raises ``ModelArtifactError`` at construction, and the
    mid-run re-check ``_model_artifacts_valid()`` reports ``False`` -- never
    ``True`` -- for exactly the same condition (fail closed).
  * ``regime`` is DETERMINISTIC -- see ``DETERMINISTIC_ROLE_CONTRACT``: it comes
    from ``src/strategist.py::_classify_regime(features)`` computed off the
    feature snapshot, needs no artifact, and is therefore never silently
    required (or silently ignored) by the executor.

Entry gates (SPEC-W1-08 + SPEC-W1-10 + SPEC-W2-03). An entry -- ANY order that
raises absolute exposure, which includes opening/adding to a LONG **and**
opening/adding to a SHORT (plus every side flip) -- is refused unless ALL of
these hold:

  1. the target is not rate-guard blocked (``guard_reason`` empty) AND, for a
     symbol in ``config.RATE_GUARD_SYMBOLS``, a fresh PIT re-evaluation at
     ``now`` does not block it (a stale matrix can never re-enter duration or
     credit; missing macro data fails closed),
  2. ``horizon_days`` is a real ``int`` >= 1 (never guess a horizon),
  3. the allocation ``as_of`` is within ``config.ALLOCATION_STALE_SECONDS``,
  4. the DIRECTIONAL ``expected_edge_bps`` -- ``expected_return * 1e4`` for a
     long increase, negated for a short increase (a short profits when the
     price falls) -- is finite and clears
     ``max(MIN_TRADE_EDGE_BPS * horizon_days, ESTIMATED_ROUND_TRIP_COST_BPS)``
     AND the ALL-IN net-edge hurdle of ``src/edge.py`` (SPEC-W2-04): the
     directional edge must exceed the per-symbol round-trip cost built from the
     live quote (spread), commission, volatility-scaled slippage, venue fee and
     ``TRADE_SAFETY_MARGIN_BPS``. A missing quote is priced at the WORST
     acceptable spread (``MAX_SPREAD_BPS``), never at zero, and the exact
     ``EdgeBreakdown`` is printed and stored per decision (I5),
  5. the open-order count AND the rolling 24h PnL are both KNOWN (unknown
     telemetry can never look healthy -- ``-1`` / ``None`` fail closed),
  6. the order price is at most ``MAX_DATA_STALENESS_SECONDS`` old, and its
     source (``intraday_close`` vs ``daily_close``) is reported.

Order shape (SPEC-W2-04 I2): every ENTRY intent is a LIMIT order with a finite
``limit_price`` shaped inside the live quote (passive when urgency is below
``URGENCY_MARKETABLE_THRESHOLD`` or the spread is wider than
``MARKETABLE_MAX_SPREAD_BPS``, otherwise a marketable limit that never crosses
the far touch). Only reductions/exits may be ``market`` orders, because a
de-risking order must never fail to fill because the book moved.

Pure REDUCTIONS toward zero (covering a short, trimming a long, a full exit) are
never gated by 1-5: de-risking is always worth the trip. Both edge numbers are
printed on every evaluation of the hurdle so the entry test is auditable (I6),
and the price/age used for an order is recorded in telemetry (I4). A price whose
age is UNKNOWN is treated as stale (never as freshly 0s old), and a missing
quote spread falls back to the bar range instead of pretending a zero spread.
An equity-curve sample cap never truncates the chain of samples around the 24h
anchor, and a breaker trip is persisted before the process exits (SPEC-W1-14).

Treasury sweep (SPEC-W2-05): ``run_once`` runs the settled-cash ``SGOV`` sweep
EXACTLY ONCE, after every strategy symbol, with the notional of this pass's BUY
orders reserved (``src/treasury_sweep.py::execute_sweep_after_entries``). The
sweep is treasury rotation, never alpha: it uses settled cash only, a whole-share
LIMIT order, the buffer/position-cap envelope, and it holds (no order) when
settled cash or the live quote is unavailable. A held treasury position is
excluded from the strategy processing universe so the strategy never sells it
back on the next pass.
"""

from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Literal

import pandas as pd

import config
from src.edge import (
    EdgeBreakdown,
    SymbolCostModel,
    cap_quantity_by_participation,
    evaluate_net_edge,
)
from src.execution import is_crypto_asset
from src.guardrails import RiskState
from src.model_io import ModelArtifactError
from src.rate_guard import (
    evaluate_rate_guard,
    guard_reason_for_symbol,
    is_rate_guard_symbol,
)
from src.strategist import AllocationMatrix
from src.treasury_sweep import SweepOrderIntent, SweepPlan, execute_sweep_after_entries

TacticalAction = Literal["buy", "sell", "hold"]
OrderStyle = Literal["market", "limit", "notional"]

_EPS = 1e-12

# The only role that MUST be backed by a live model artifact (SPEC-W1-07 D3).
REQUIRED_LIVE_MODEL_ROLES: tuple[str, ...] = ("expected_return",)
# Backward-compatible private alias (older call sites / tests import this name).
_REQUIRED_LIVE_MODEL_ROLES = REQUIRED_LIVE_MODEL_ROLES

# Roles that are explicitly DETERMINISTIC: no artifact exists, none is required,
# and none is silently ignored. Keep byte-identical to
# ``src/strategist.py::DETERMINISTIC_ROLE_CONTRACT`` (single source of truth) and
# to ``src/startup_contract.py`` so operators can audit the live contract.
DETERMINISTIC_ROLE_CONTRACT: dict[str, str] = {
    "regime": "deterministic: src/strategist.py _classify_regime(features); no artifact",
}


def _symbol_key(symbol: object) -> str:
    """Normalized comparison key for a symbol (case/slash insensitive)."""
    return str(symbol or "").strip().upper().replace("/", "")


def _treasury_symbol_key() -> str | None:
    """The treasury (``SGOV``) sweep symbol while the sweep is enabled.

    A held treasury position is managed by the sweep planner, never by the
    strategy: leaving it in the processing universe would make the very next
    pass submit a target-weight sell toward zero and churn the T-bill position
    the sweep just bought. When the sweep is disabled the symbol is left to
    normal strategy handling so an operator can still unwind it.
    """
    if not bool(getattr(config, "SWEEP_ENABLED", False)):
        return None
    key = _symbol_key(getattr(config, "SWEEP_SYMBOL", None))
    return key or None


@dataclass(frozen=True)
class TacticalSignal:
    """Intraday execution timing signal."""

    symbol: str
    action: TacticalAction
    urgency: float
    confidence: float
    limit_price: float | None
    reason: str


@dataclass(frozen=True)
class OrderIntent:
    """Pre-broker order request (positive quantity; risk-checked upstream)."""

    symbol: str
    side: Literal["buy", "sell"]
    quantity: float
    order_style: OrderStyle
    limit_price: float | None
    reduce_only: bool
    target_weight_after: float
    reason: str
    # True when the limit must REST inside the book (never cross). The broker
    # maps it to a native post-only flag where the venue has one and otherwise
    # relies on the passive limit price (src/broker.py).
    post_only: bool = False
    # Decision-time audit trail (SPEC-W2-04 / SPEC-W2-06): when the order was
    # decided and the quote it was decided against. The portfolio manager
    # records both on the fill so slippage truth and causal ordering survive.
    decision_time: datetime | None = None
    reference_price: float | None = None


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(min(x, 50.0), -50.0)))


def _edge_hurdle_bps(horizon_days: int) -> float:
    """Horizon-compatible entry hurdle, in basis points.

    The FULL round-trip cost is paid once regardless of how long the position is
    held, so it can never be amortized below ``ESTIMATED_ROUND_TRIP_COST_BPS``.
    The hard edge floor, however, is a PER-DAY requirement, so a multi-day
    horizon must clear ``MIN_TRADE_EDGE_BPS * horizon_days``. This makes a
    5-day expected return comparable to a one-trade cost hurdle instead of
    comparing them as if both were the same horizon (SPEC-W1-08 P0-A).
    """
    days = int(horizon_days)
    return max(
        float(config.MIN_TRADE_EDGE_BPS) * days,
        float(config.ESTIMATED_ROUND_TRIP_COST_BPS),
    )


def _expected_edge_bps(expected_return: float, horizon_days: int) -> float:
    """Expected return (already over ``horizon_days``) expressed in bps.

    The horizon scales the REQUIRED hurdle, not the expected return: the model
    emits a return *over* the declared horizon, so the edge is simply that
    return in basis points. A non-numeric return raises -- callers fail closed.
    """
    float(horizon_days)  # explicit: the horizon must be present and numeric
    return float(expected_return) * 10000.0


def _parse_curve_timestamp(value: object) -> datetime | None:
    """Best-effort ISO-8601 parse for an equity-curve/risk-state timestamp."""
    if isinstance(value, datetime):
        return value
    if value is None:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _thin_evenly(values: list, limit: int) -> list:
    """Evenly spaced subset of ``values`` of size <= ``limit`` (ends preserved).

    Deterministic down-sampling used by the equity-curve sample cap: both ends
    of the input survive so a thinned interior still spans the whole period it
    covers. Returns ``[]`` for a non-positive limit and the input itself when it
    already fits.
    """
    if limit <= 0:
        return []
    if len(values) <= limit:
        return list(values)
    if limit == 1:
        return [values[-1]]
    step = (len(values) - 1) / (limit - 1)
    picked: list[int] = []
    for position in range(limit):
        idx = int(round(position * step))
        if not picked or idx != picked[-1]:
            picked.append(idx)
    return [values[idx] for idx in picked]


def compute_tactical_signal(
    *,
    symbol: str,
    intraday_features: pd.Series,
) -> TacticalSignal:
    """Convert intraday microstructure features into execution timing."""

    def _feat(name: str, default: float) -> float:
        try:
            val = float(intraday_features.get(name, default))
        except (TypeError, ValueError):
            return default
        return default if pd.isna(val) else val

    vwap_distance = _feat("vwap_distance", 0.0)
    order_flow = _feat("order_flow_imbalance", 0.0)
    volume_pct = _feat("volume_percentile", 0.5)

    # A missing quote must never masquerade as a zero spread: the store fills
    # NaN features with 0.0 and flags them via ``<field>_missing``, so trusting
    # the raw value would score an untradeable quote as the CHEAPEST possible
    # execution. Fall back to the bar range (a conservative upper bound on the
    # round-trip cost) and, when even that is unreported, apply the maximum
    # spread penalty instead of a zero one (SPEC-W1-08).
    spread_missing = _feat("spread_bps_missing", 0.0) >= 0.5
    spread_bps = _feat("spread_bps", float("nan"))
    if spread_missing or not math.isfinite(spread_bps) or spread_bps < 0.0:
        range_missing = _feat("bar_range_bps_missing", 0.0) >= 0.5
        spread_bps = _feat("bar_range_bps", float("nan"))
        if range_missing or not math.isfinite(spread_bps) or spread_bps < 0.0:
            spread_bps = float("nan")

    if math.isfinite(spread_bps) and spread_bps > config.MAX_SPREAD_BPS:
        return TacticalSignal(
            symbol=symbol,
            action="hold",
            urgency=0.0,
            confidence=1.0,
            limit_price=None,
            reason="spread too wide",
        )

    # Unknown effective spread => maximum penalty (1.0), never a free pass.
    spread_z = (
        spread_bps / max(config.MAX_SPREAD_BPS, _EPS)
        if math.isfinite(spread_bps)
        else 1.0
    )
    buy_score = (
        -0.25 * vwap_distance
        + 0.20 * order_flow
        + 0.15 * volume_pct
        - 0.10 * spread_z
    )
    sell_score = (
        0.25 * vwap_distance
        - 0.20 * order_flow
        + 0.15 * volume_pct
        - 0.10 * spread_z
    )
    threshold = 0.05

    if buy_score > threshold and buy_score >= sell_score:
        return TacticalSignal(
            symbol=symbol,
            action="buy",
            urgency=_sigmoid(buy_score),
            confidence=min(1.0, 0.5 + abs(buy_score)),
            limit_price=None,
            reason="favorable buy microstructure",
        )
    if sell_score > threshold:
        return TacticalSignal(
            symbol=symbol,
            action="sell",
            urgency=_sigmoid(sell_score),
            confidence=min(1.0, 0.5 + abs(sell_score)),
            limit_price=None,
            reason="favorable sell microstructure",
        )
    return TacticalSignal(
        symbol=symbol,
        action="hold",
        urgency=0.0,
        confidence=1.0,
        limit_price=None,
        reason="no timing edge",
    )


def _feature_float(features: object, name: str) -> float | None:
    """Read a finite float from a feature row/Series (NaN/None/text -> None)."""
    try:
        raw = features.get(name, None)  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        return None
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def quote_for_edge(
    features: object, last_price: float | None
) -> tuple[float | None, float | None, str]:
    """Resolve ``(bid, ask, source)`` for the net-edge hurdle.

    Order of preference:

    1. explicit ``bid``/``ask`` columns from the venue (both must be positive
       and uncrossed) -> ``source='quote'``;
    2. ``last_price`` + the REPORTED ``spread_bps`` -> ``source='spread_bps'``;
    3. otherwise the quote is UNKNOWN -> ``(None, None, 'missing_quote')``.

    There is deliberately NO "worst acceptable spread" fallback: inventing a
    bid/ask around ``last_price`` with ``MAX_SPREAD_BPS`` made an untradeable
    (halted/stale/no-quote) venue look like an executable book, so a large
    expected return could pass the hurdle with no quote at all (SPEC-W2-04 I3).
    Unknown quotes now propagate as missing and :func:`evaluate_net_edge` fails
    closed with ``missing_quote``.

    Returns ``(None, None, source)`` when the quote is unusable.
    """
    bid = _feature_float(features, "bid")
    ask = _feature_float(features, "ask")
    if (
        bid is not None
        and ask is not None
        and bid > 0.0
        and ask > 0.0
        and ask >= bid
    ):
        return bid, ask, "quote"

    spread_missing = (_feature_float(features, "spread_bps_missing") or 0.0) >= 0.5
    spread_bps = _feature_float(features, "spread_bps")
    if spread_missing or spread_bps is None or spread_bps < 0.0:
        return None, None, "missing_quote"

    price = _finite_price(last_price)
    if price is None:
        return None, None, "missing_quote"
    half = spread_bps / 2.0 / 10_000.0
    return price * (1.0 - half), price * (1.0 + half), "spread_bps"


def _finite_price(value: object) -> float | None:
    """Positive finite price, else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if math.isfinite(price) and price > 0.0 else None


def _entry_limit_price(
    *,
    side: Literal["buy", "sell"],
    signal: TacticalSignal,
    edge: EdgeBreakdown | None,
    latest_price: float,
) -> float:
    """Finite limit price for an ENTRY (I2: never a market order).

    Preference: an explicit signal limit (e.g. a passive crypto quote) -> the
    net-edge breakdown's quote-shaped limit -> a passive offset off the last
    price. The last fallback can only fire when the book is unknown, and the
    entry gate will already have refused such a decision.
    """
    signal_limit = _finite_price(signal.limit_price)
    if signal_limit is not None:
        return signal_limit
    if edge is not None:
        shaped = edge.limit_price_buy if side == "buy" else edge.limit_price_sell
        shaped = _finite_price(shaped)
        if shaped is not None:
            return shaped
    offset = float(config.PASSIVE_OFFSET_BPS) / 10_000.0
    return float(latest_price) * (1.0 - offset if side == "buy" else 1.0 + offset)


def convert_weight_delta_to_order_intent(
    *,
    symbol: str,
    delta_weight: float,
    snapshot: object,
    latest_price: float,
    signal: TacticalSignal,
    edge: EdgeBreakdown | None = None,
    bar_volume: float | None = None,
) -> OrderIntent | None:
    """Convert a desired weight change into a hard-capped order intent.

    Entries are always LIMIT orders with a finite ``limit_price``
    (SPEC-W2-04 I2); reductions/exits are ``market`` because a de-risking order
    must not fail to fill. Quantity is capped twice: by the hard per-order
    notional guardrail (``MAX_POSITION_SIZE``) and -- when the bar volume is
    known -- by ``MAX_PARTICIPATION_PCT`` of that volume, so a model can never
    ask for more size than the market can absorb.
    """
    from src.guardrails import clamp_position_size

    price = _finite_price(latest_price)
    if price is None:
        return None
    equity = float(getattr(snapshot, "equity", 0.0))
    if equity <= 0:
        return None

    desired_notional = abs(delta_weight) * equity
    # MANDATORY: re-apply the hard per-order notional cap. Strategist weights are
    # model logic and may never override MAX_POSITION_SIZE.
    capped_notional = min(desired_notional, config.MAX_POSITION_SIZE)
    quantity = clamp_position_size(capped_notional, price)
    # MANDATORY: never demand more than the market's declared participation cap.
    quantity = cap_quantity_by_participation(quantity, bar_volume)
    if quantity <= 0:
        return None

    side: Literal["buy", "sell"] = "buy" if delta_weight > 0 else "sell"
    current_weight = snapshot.weight(symbol)
    sign = 1.0 if delta_weight > 0 else -1.0
    target_weight_after = current_weight + sign * min(quantity * price, config.MAX_POSITION_SIZE) / equity
    reduce_only = abs(target_weight_after) < abs(current_weight)

    if reduce_only:
        order_style: OrderStyle = "market"
        limit_price: float | None = None
    else:
        order_style = "limit"
        limit_price = _entry_limit_price(
            side=side, signal=signal, edge=edge, latest_price=price
        )

    return OrderIntent(
        symbol=symbol,
        side=side,
        quantity=quantity,
        order_style=order_style,
        limit_price=limit_price,
        reduce_only=reduce_only,
        target_weight_after=target_weight_after,
        reason=f"{signal.reason} | delta_w={delta_weight:.4f}",
        post_only=(
            order_style == "limit"
            and signal.limit_price is None
            and edge is not None
            and bool(edge.reasons)
            and edge.reasons[0] == "passive_limit"
        ),
    )


def apply_turnover_dampening(
    delta_weight: float,
    *,
    last_increase_at: datetime | None,
    now: datetime,
    enabled: bool = True,
    factor: float | None = None,
    cooldown_seconds: float | None = None,
) -> tuple[float, bool]:
    """
    Cash-account churn control for exposure-INCREASING deltas.

    Returns (damped_delta, blocked):
        * delta <= 0 (reductions/exits) pass through untouched, always.
        * increases are scaled to `factor` of the desired delta...
        * ...and blocked entirely while inside the per-symbol re-trade
          cooldown measured from the last submitted increase.

    Deterministic pure function; the executor owns the timestamp bookkeeping.
    """
    factor = config.TURNOVER_DAMPING_FACTOR if factor is None else factor
    cooldown = (
        config.SYMBOL_RETRADE_COOLDOWN_SECONDS
        if cooldown_seconds is None
        else cooldown_seconds
    )
    if not enabled or delta_weight <= _EPS:
        return delta_weight, False

    if last_increase_at is not None:
        last_utc = last_increase_at if last_increase_at.tzinfo else last_increase_at.replace(
            tzinfo=timezone.utc
        )
        now_utc = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        elapsed = (now_utc - last_utc).total_seconds()
        if elapsed < max(float(cooldown), 0.0):
            return 0.0, True

    return delta_weight * max(min(float(factor), 1.0), 0.0), False


class TacticalExecutor:
    """Continuous intraday executor bound to strategist + risk envelopes."""

    def __init__(
        self,
        *,
        strategist: object,
        portfolio_manager: object,
        feature_store: object,
        risk_machine: object,
        broker: object,
        loop_interval_seconds: float = config.LOOP_INTERVAL_SECONDS,
        allocation_refresh_interval: timedelta | None = None,
        model_registry: object | None = None,
        equity_curve_path: str | None = None,
        cost_model: SymbolCostModel | None = None,
    ) -> None:
        self.strategist = strategist
        # SECURITY/SAFETY: verify the live model-role contract FIRST -- before
        # any broker/risk/telemetry state is wired and long before capital
        # becomes reachable (SPEC-W1-07 I7). Raises ``ModelArtifactError`` when
        # no registry with a callable ``verify()`` is available; there is no
        # permissive "research" construction path that starts unverified.
        self._verify_live_model_roles(
            injected_registry=model_registry, strategist=strategist
        )
        self.portfolio_manager = portfolio_manager
        self.feature_store = feature_store
        self.risk_machine = risk_machine
        self.broker = broker
        self.loop_interval_seconds = loop_interval_seconds
        self.allocation_refresh_interval = allocation_refresh_interval or timedelta(
            seconds=config.ALLOCATION_STALE_SECONDS
        )
        self.equity_curve_path = (
            equity_curve_path
            if equity_curve_path is not None
            else getattr(config, "EQUITY_CURVE_PATH", "models/equity_curve.jsonl")
        )
        self._allocation: AllocationMatrix | None = None
        # symbol -> UTC timestamp of the last submitted exposure-increasing
        # order; drives the cash-account re-trade cooldown.
        self._last_increase_ts: dict[str, datetime] = {}
        # symbol -> last resolved order price telemetry (source + freshness).
        self._last_price_telemetry: dict[str, dict[str, object]] = {}
        # Fail closed on UNKNOWN risk telemetry until ``build_risk_metrics`` has
        # run at least once: an unknown open-order count is ``-1`` (= the
        # ``limit_reached`` sentinel) and the rolling 24h PnL starts unknown.
        # ``run_once`` always assembles metrics before processing, so the live
        # loop is fully informed; a replay harness must prime telemetry the same
        # way before it can open exposure (documented in ``process_symbol``).
        self._last_open_order_count: int = -1
        self._last_rolling_pnl_missing: bool = True
        self._last_rolling_window_complete: bool = False
        # SPEC-W2-04: the per-symbol cost model behind the all-in net-edge
        # hurdle. Defaults come from config (single source of truth), with the
        # crypto venue fee applied per instrument. An injected model lets a
        # research harness price a different venue without touching the gate.
        self._cost_model = cost_model or SymbolCostModel(
            commission_bps=config.EQUITY_COMMISSION_BPS,
            slippage_min_bps=config.SLIPPAGE_MIN_BPS,
            k_atr=config.SLIPPAGE_ATR_COEFF,
            safety_margin_bps=config.TRADE_SAFETY_MARGIN_BPS,
            venue_fee_bps=config.DEFAULT_VENUE_FEE_BPS,
            ai_cost_per_decision_usd=config.AI_COST_PER_DECISION_USD,
            per_symbol_commission_bps={
                symbol: config.CRYPTO_COMMISSION_BPS
                for symbol in config.CRYPTO_SYMBOLS
            },
        )
        if not isinstance(self._cost_model, SymbolCostModel):
            raise TypeError("cost_model must be a SymbolCostModel instance.")
        # symbol -> the last EdgeBreakdown evaluated for that symbol (I5: the
        # hurdle is auditable, not just a printed line).
        self._last_edge_breakdown: dict[str, EdgeBreakdown] = {}
        # SPEC-W2-05: the last post-entry-pass SGOV sweep plan (hold reasons
        # included), so operations/tests can audit the treasury decision.
        self._last_sweep_plan: SweepPlan | None = None
        # Latched True once any broker risk telemetry read failed/degraded.
        self.degraded: bool = False
        # Rolling-window telemetry: the anchor actually used by the last
        # ``rolling_pnl_status`` call (None when the window is unknown).
        self.last_rolling_anchor_ts: datetime | None = None
        # SPEC-W2-02 I2: the dual engine is a separate startup path from
        # ``src.execution.run()``, so it must state the crypto spot posture too.
        # ``log_crypto_execution_posture`` is once-per-process, so constructing
        # several executors (tests, research harnesses) cannot spam the log.
        config.log_crypto_execution_posture()

    # -- live model-role contract (SPEC-W1-07 D3) ---------------------------

    @property
    def model_registry(self) -> object | None:
        """The verified model registry (public alias of ``_model_registry``)."""
        return self._model_registry

    @model_registry.setter
    def model_registry(self, value: object | None) -> None:
        self._model_registry = value

    @property
    def cost_model(self) -> SymbolCostModel:
        """The per-symbol cost model behind the all-in net-edge hurdle."""
        return self._cost_model

    def last_edge_breakdown(self, symbol: str) -> EdgeBreakdown | None:
        """The last ``EdgeBreakdown`` evaluated for ``symbol`` (SPEC-W2-04 I5).

        Exposed so telemetry/reporting can recompute a decision's hurdle exactly
        instead of re-deriving it from prose; ``None`` means no entry decision has
        been evaluated for that symbol yet.
        """
        return self._last_edge_breakdown.get(str(symbol))

    @property
    def last_sweep_plan(self) -> SweepPlan | None:
        """The last post-entry-pass ``SGOV`` sweep plan (SPEC-W2-05).

        ``None`` means no sweep was evaluated yet (or the executor skipped it
        because risk telemetry was degraded). A ``hold`` plan carries the exact
        machine-readable reason no treasury order was placed.
        """
        return self._last_sweep_plan

    def _verify_live_model_roles(
        self,
        *,
        injected_registry: object | None = None,
        strategist: object | None = None,
    ) -> None:
        """Resolve and verify the required live MODEL roles at construction.

        An explicitly injected registry wins; otherwise the strategist's (the
        live ``run_bot`` path injects nothing and relies on this lookup).
        ``regime`` is deterministic (``DETERMINISTIC_ROLE_CONTRACT``) and is
        deliberately NOT part of the artifact contract.

        Fails CLOSED: no registry at all, or one without a callable ``verify()``,
        raises :class:`src.model_io.ModelArtifactError` instead of silently
        skipping the contract, so a direct ``TacticalExecutor(...)`` can never
        start a half-blind live loop. A registry that reports a missing/invalid
        artifact raises the same error (propagated unchanged).
        """
        registry = injected_registry or getattr(
            strategist if strategist is not None else self.strategist,
            "model_registry",
            None,
        )
        if registry is None or not callable(getattr(registry, "verify", None)):
            message = (
                "TacticalExecutor requires a model_registry with a callable "
                "verify() verifying REQUIRED_LIVE_MODEL_ROLES."
            )
            print(f"[executor] ABORT -- {message}")
            raise ModelArtifactError(message)
        # A missing/invalid artifact raises ModelArtifactError here (propagated).
        registry.verify(REQUIRED_LIVE_MODEL_ROLES)
        self._model_registry = registry
        print(
            "[executor] live model roles verified: "
            f"{list(REQUIRED_LIVE_MODEL_ROLES)}; "
            f"deterministic roles: {sorted(DETERMINISTIC_ROLE_CONTRACT)}"
        )

    # -- main loop -----------------------------------------------------------

    def run_forever(self) -> None:
        """Run the continuous execution loop until a kill decision is issued."""
        while True:
            now = datetime.now(timezone.utc)
            self.run_once(now=now)
            time.sleep(self.loop_interval_seconds)

    def run_once(self, *, now: datetime) -> list[OrderIntent | SweepOrderIntent]:
        """One full execution pass. Returns the order intents that were submitted.

        Ordering is part of the contract (SPEC-W2-05): every strategy entry/
        exit is processed first, then the settled-cash ``SGOV`` treasury sweep
        runs exactly once with this pass's risk-increasing order notional
        reserved, so the sweep can never starve an entry submitted alongside it.
        A submitted sweep intent is appended to the returned list LAST.
        """
        pm = self.portfolio_manager
        pm.poll_and_apply_fills()
        reconciliation = pm.reconcile_with_broker()
        snapshot = pm.snapshot()

        metrics = self.build_risk_metrics(snapshot, reconciliation, now=now)
        risk_decision = self.risk_machine.evaluate(metrics)

        if risk_decision.kill_process:
            # SPEC-W1-14 I1: the trip must be DURABLE before the process exits,
            # otherwise a systemd restart loop re-arms live trading with no
            # memory of why it tripped. Recording happens before cancelling so
            # a broker hiccup cannot swallow the forensics.
            self._record_breaker_trip_before_exit(
                now=now,
                metrics=metrics,
                reason=getattr(risk_decision, "reason", None),
            )
            self._cancel_all_open_orders()
            raise SystemExit(1)

        allocation = self.refresh_allocation_if_due(now=now)
        symbols = self.build_processing_universe(allocation)

        submitted: list[OrderIntent] = []
        for symbol in sorted(symbols):
            try:
                intent = self.process_symbol(
                    symbol=symbol,
                    allocation=allocation,
                    risk_decision=risk_decision,
                    now=now,
                )
                if intent is not None:
                    submitted.append(intent)
            except Exception as exc:  # noqa: BLE001 -- one symbol must not kill loop
                print(f"[executor] error processing {symbol}: {exc}")
                continue

        # SPEC-W2-05: treasury rotation runs AFTER the entry pass. The sweep is
        # handed the notional of every buy submitted in this pass, so cash an
        # entry still needs is reserved (and the portfolio manager's settled-cash
        # gate is a second line of defence for commitments from earlier passes).
        sweep_intent = self._sweep_idle_cash(now=now, snapshot=snapshot, entries=submitted)
        if sweep_intent is not None:
            submitted.append(sweep_intent)
        return submitted

    def _sweep_idle_cash(
        self,
        *,
        now: datetime,
        snapshot: object,
        entries: list[OrderIntent],
    ) -> SweepOrderIntent | None:
        """Plan + submit the ``SGOV`` sweep after the entry pass (SPEC-W2-05).

        ``open_order_notional`` is the sum of ``quantity * limit_price`` for every
        BUY submitted in this pass. A buy whose notional cannot be quantified
        makes the reserve UNKNOWN (``None``) instead of guessing: the planner
        then holds, because under-reserving could spend cash a pending entry
        still needs. Buys are reserved regardless of ``reduce_only`` -- covering
        a short consumes cash exactly like opening a long.

        Commitments from EARLIER passes are not visible in ``entries``; they are
        enforced by ``PortfolioManager.submit_order_intent`` (the settled-cash
        gate subtracts its durable ``pending_buy_notional`` map before every
        BUY), so a duplicate sweep buy is refused even if this plan proposes one.

        Missing settled cash (``PortfolioManager``/broker doubles without
        ``get_withdrawable_cash``) or a missing ``SGOV`` quote is a no-op: the
        shared adapter returns a ``hold`` plan, so no existing unit-test double
        changes behavior.
        """
        # Per-pass telemetry: the property never reports a stale plan from an
        # earlier pass after a skipped/degraded evaluation.
        self._last_sweep_plan = None
        if self.degraded:
            # A degraded broker/risk telemetry pass opens no new treasury exposure.
            print("[executor] sweep skipped: risk telemetry degraded")
            return None

        reserve: float | None = 0.0
        for intent in entries:
            if str(getattr(intent, "side", "")).strip().lower() != "buy":
                continue
            quantity = self._finite_float(getattr(intent, "quantity", None))
            limit_price = self._finite_float(getattr(intent, "limit_price", None))
            if (
                quantity is None
                or quantity <= 0.0
                or limit_price is None
                or limit_price <= 0.0
            ):
                # An unquantifiable cash commitment must not be swept around.
                reserve = None
                break
            reserve += quantity * limit_price

        execution = execute_sweep_after_entries(
            broker=self.broker,
            now=now,
            submit=self.portfolio_manager.submit_order_intent,
            equity=getattr(snapshot, "equity", None),
            positions=getattr(snapshot, "positions", None),
            open_order_notional=reserve,
            # The dual engine does not fetch a broker clock per pass; the planner
            # evaluates the XNYS session from ``now`` and fails closed outside it.
            market_open=None,
        )
        self._last_sweep_plan = execution.plan
        if execution.submitted and execution.intent is not None:
            return execution.intent
        return None

    def build_risk_metrics(self, snapshot, reconciliation, *, now: datetime):
        """Assemble live RiskMetrics from portfolio + dependency telemetry.

        Also refreshes the executor's entry-gate telemetry (open-order count,
        rolling 24h PnL + window completeness) so ``process_symbol`` always
        acts on the SAME numbers the risk machine just evaluated.
        """
        from src.guardrails import RiskMetrics

        majors = sum(1 for d in reconciliation if getattr(d, "severity", "none") == "major")
        equity = float(getattr(snapshot, "equity", 0.0))
        hwm = self._high_watermark_equity(equity)
        drawdown = (equity / hwm - 1.0) if hwm > _EPS else 0.0
        largest = 0.0
        weights = getattr(snapshot, "internal_weights", {}) or {}
        if weights:
            largest = max(abs(w) for w in weights.values())

        rolling_pnl, window_complete = self.rolling_pnl_status(snapshot, now)
        open_orders = self._open_order_count()
        api_error_rate = self._api_error_rate()
        staleness = self._data_staleness_seconds(snapshot, now)

        self._last_open_order_count = open_orders
        self._last_rolling_pnl_missing = rolling_pnl is None
        self._last_rolling_window_complete = window_complete
        pnl_text = "unknown" if rolling_pnl is None else f"{rolling_pnl:.2f}"
        print(
            f"[risk] rolling_24h_pnl={pnl_text} "
            f"window_incomplete={str(not window_complete).lower()} "
            f"open_order_count={open_orders} "
            f"api_error_rate={api_error_rate:.2f} "
            f"data_staleness_seconds={staleness}"
        )

        return RiskMetrics(
            as_of=now,
            equity=equity,
            high_watermark_equity=hwm,
            rolling_24h_pnl=rolling_pnl,
            drawdown=drawdown,
            gross_exposure=float(getattr(snapshot, "gross_exposure", 0.0)),
            net_exposure=float(getattr(snapshot, "net_exposure", 0.0)),
            largest_symbol_weight=largest,
            data_staleness_seconds=staleness,
            major_reconciliation_breaks=majors,
            open_order_count=open_orders,
            api_error_rate=api_error_rate,
            model_artifacts_valid=self._model_artifacts_valid(),
            broker_available=self._broker_available(snapshot),
            positions_open=bool(getattr(snapshot, "positions", {})),
            rolling_window_complete=window_complete,
        )

    def _high_watermark_equity(self, equity: float) -> float:
        existing = getattr(self.risk_machine, "high_watermark_equity", None)
        try:
            existing_hwm = float(existing) if existing is not None else 0.0
        except (TypeError, ValueError):
            existing_hwm = 0.0
        return max(existing_hwm, equity, 0.0)

    # -- true 24h rolling PnL (SPEC-W1-10 P0-C) -----------------------------

    def _rolling_pnl(self, snapshot, now: datetime | None = None) -> float | None:
        """Equity change over the trailing 24h window, or ``None`` if unknown.

        ``None`` is a real answer ("no equity history yet") and must never be
        flattened to ``0.0`` -- an unknown PnL has to deny new entries.
        """
        pnl, _window_complete = self.rolling_pnl_status(
            snapshot, now if now is not None else datetime.now(timezone.utc)
        )
        return pnl

    def rolling_pnl_status(
        self, snapshot, now: datetime
    ) -> tuple[float | None, bool]:
        """Return ``(rolling_24h_pnl, window_complete)`` for ``now``.

        Anchor rules (SPEC-W1-10, never silently shortens the window):
          * the persisted ``risk_machine.equity_anchor`` is parsed FIRST and
            merged into the candidate pool (and therefore re-seeded into
            ``equity_curve.jsonl``) -- it is the durable copy of the 24h
            boundary, so a deleted/corrupt curve cannot lose it;
          * the GREATEST equity sample with ``ts <= now - 24h`` when one exists
            -> ``window_complete=True`` (I2/I3: nearest-earlier, not the oldest
            retained sample);
          * otherwise the OLDEST sample strictly before ``now`` -> a partial
            window, ``window_complete=False``;
          * otherwise ``None`` (unknown -> deny new entries).

        Whatever anchor this tick selected is then MIRRORED into
        ``risk_machine.equity_anchor`` as ``{ts, equity, window_complete}`` so
        ``RiskStateMachine.evaluate`` persists it to the risk state: deleting or
        corrupting ``equity_curve.jsonl`` can no longer erase the 24h window.
        With no anchor at all, the first equity sample (seeded at ``now``) is
        published with ``window_complete=False`` -- an honest partial window,
        never an invented 24h-ago anchor.

        The current equity sample is then appended to
        ``self.equity_curve_path`` (JSONL) and older samples are pruned to 25h --
        except the sample that anchors the window, which is always kept so
        pruning can never lengthen or void a live window (I3).

        Single-writer assumption: the executor is the only writer of this file
        (one process per account); writes are temp-file + ``os.replace`` so a
        ``kill -9`` or a concurrent reader never sees a partial line.
        """
        now_utc = self._to_utc(now)
        window_hours = int(getattr(config, "ROLLING_PNL_WINDOW_HOURS", 24))
        cutoff = now_utc - timedelta(hours=window_hours)
        current_equity = self._finite_float(getattr(snapshot, "equity", 0.0))

        curve = self._equity_curve_samples()

        # SPEC-W1-10: recover the persisted anchor BEFORE selecting one and
        # merge it into the candidate pool. Consulting it only as a last resort
        # made recovery last exactly one tick: the recovering tick wrote a curve
        # containing nothing but the current sample, so the NEXT tick saw one
        # "strictly earlier" sample (today's) and silently dropped back to a
        # partial window -- losing the recovered 24h anchor and overwriting it
        # in the risk state. Merging keeps ``ts <= cutoff`` true until a newer
        # curve sample crosses the cutoff, and re-seeds the recovered anchor
        # into ``equity_curve.jsonl`` so it survives this process too.
        fallback = self._parse_risk_machine_anchor(
            getattr(self.risk_machine, "equity_anchor", None),
            now_utc=now_utc,
            cutoff=cutoff,
        )
        fallback_complete = False
        if fallback is not None and fallback[0] <= now_utc:
            fallback_ts, fallback_equity, fallback_complete = fallback
            # The curve is the primary, local store: on an exact-timestamp
            # collision its value wins over the persisted copy.
            if all(fallback_ts != ts for ts, _equity in curve):
                curve = sorted(
                    [*curve, (fallback_ts, float(fallback_equity))],
                    key=lambda sample: sample[0],
                )

        prior = [(ts, equity) for ts, equity in curve if ts <= now_utc]

        anchor: tuple[datetime, float] | None = None
        window_complete = False
        at_or_before_cutoff = [sample for sample in prior if sample[0] <= cutoff]
        if at_or_before_cutoff:
            anchor = max(at_or_before_cutoff, key=lambda sample: sample[0])
            window_complete = True
        else:
            strictly_earlier = [sample for sample in prior if sample[0] < now_utc]
            if strictly_earlier:
                anchor = min(strictly_earlier, key=lambda sample: sample[0])
                # A recovered anchor keeps its own completeness flag: a legacy
                # or compat-written anchor may declare a complete window while
                # sitting inside it (the merge above put it in this pool).
                if fallback is not None and anchor[0] == fallback[0]:
                    window_complete = fallback_complete

        rolling_pnl: float | None = None
        if anchor is not None and current_equity is not None:
            delta = float(current_equity) - float(anchor[1])
            if math.isfinite(delta):
                rolling_pnl = delta
        anchor_from_curve = anchor is not None and any(anchor is s for s in prior)
        anchor_ts = anchor[0] if anchor_from_curve else None
        self.last_rolling_anchor_ts = anchor[0] if anchor is not None else None
        # SPEC-W1-10: the anchor this tick used must survive in the risk state,
        # not only in ``equity_curve.jsonl`` (which an operator/tmp-clean can
        # delete).
        self._publish_equity_anchor(
            anchor=anchor,
            window_complete=window_complete,
            current_equity=current_equity,
            now_utc=now_utc,
        )

        updated = self._prune_equity_curve(
            curve,
            floor=now_utc - timedelta(hours=window_hours + 1),
            anchor_ts=anchor_ts,
            current_equity=current_equity,
            now_sample_ts=now_utc,
            cutoff=cutoff,
        )
        if updated != curve:
            self._persist_equity_curve(updated)
        return rolling_pnl, window_complete

    def _prune_equity_curve(
        self,
        curve: list[tuple[datetime, float]],
        *,
        floor: datetime,
        anchor_ts: datetime | None,
        current_equity: float | None,
        now_sample_ts: datetime,
        cutoff: datetime | None = None,
    ) -> list[tuple[datetime, float]]:
        """Append the current sample, drop samples > 25h old, then enforce the cap.

        The cap must never freeze the 24h anchor: naive ``[anchor] + tail``
        capping drops the samples right after ``cutoff``, so once ``cutoff``
        advances on the next tick no sample near the new cutoff exists and the
        anchor sticks at its old timestamp forever. Instead a contiguous chain
        around the cutoff (the transition window ``[cutoff - 1h, cutoff + 2h]``)
        is retained and only the interior is thinned evenly.
        """
        kept: list[tuple[datetime, float]] = []
        for ts, equity in curve:
            if ts >= floor:
                kept.append((ts, equity))
            elif anchor_ts is not None and ts == anchor_ts:
                # Pruning must never remove the anchor that defines the window.
                kept.append((ts, equity))

        if current_equity is not None and current_equity > 0:
            # Replace a sample already recorded at this exact instant (a retried
            # loop pass), otherwise append; keep the series sorted so a clock
            # skew (samples "in the future" relative to now) cannot reorder it.
            merged = [(ts, equity) for ts, equity in kept if ts != now_sample_ts]
            merged.append((now_sample_ts, float(current_equity)))
            merged.sort(key=lambda sample: sample[0])
            kept = merged

        max_samples = int(getattr(config, "EQUITY_CURVE_MAX_SAMPLES", 288) or 0)
        if max_samples > 0 and len(kept) > max_samples:
            window_hours = int(getattr(config, "ROLLING_PNL_WINDOW_HOURS", 24))
            kept = self._cap_equity_curve_samples(
                kept,
                max_samples=max_samples,
                anchor_ts=anchor_ts,
                cutoff=(
                    cutoff
                    if cutoff is not None
                    else now_sample_ts - timedelta(hours=window_hours)
                ),
                now_sample_ts=now_sample_ts,
            )
        return kept

    def _cap_equity_curve_samples(
        self,
        kept: list[tuple[datetime, float]],
        *,
        max_samples: int,
        anchor_ts: datetime | None,
        cutoff: datetime,
        now_sample_ts: datetime,
    ) -> list[tuple[datetime, float]]:
        """Thin ``kept`` down to ``max_samples`` while protecting the 24h chain.

        Priority (highest first): the freshest sample, the sample anchoring the
        window, the samples AFTER the cutoff (these are where the next tick's
        anchor will be looked up, so they are what lets the anchor advance), the
        samples just BEFORE the cutoff, then the interior thinned evenly.
        """
        if max_samples <= 0 or len(kept) <= max_samples:
            return kept

        protected: set[int] = set()
        anchor_idx = None
        if anchor_ts is not None:
            for idx, (ts, _equity) in enumerate(kept):
                if ts == anchor_ts:
                    anchor_idx = idx
        # Newest sample: the just-recorded one (kept[:-1] is the previous tail
        # under clock skew, so protect BOTH ends of the series).
        protected.add(len(kept) - 1)
        for idx, (ts, _equity) in enumerate(kept):
            if ts == now_sample_ts:
                protected.add(idx)
        if anchor_idx is not None:
            protected.add(anchor_idx)

        after_cutoff = [
            idx
            for idx, (ts, _equity) in enumerate(kept)
            if cutoff <= ts <= cutoff + timedelta(hours=2)
        ]
        before_cutoff = [
            idx
            for idx, (ts, _equity) in enumerate(kept)
            if cutoff - timedelta(hours=1) <= ts < cutoff
        ]

        chosen_after = _thin_evenly(after_cutoff, max_samples - len(protected))
        protected.update(chosen_after)
        chosen_before = _thin_evenly(before_cutoff, max_samples - len(protected))
        protected.update(chosen_before)

        interior = [idx for idx in range(len(kept)) if idx not in protected]
        chosen_interior = _thin_evenly(interior, max_samples - len(protected))
        protected.update(chosen_interior)

        chosen = sorted(protected)
        # Defensive: ``_thin_evenly`` never exceeds its budget, but the cap is a
        # hard safety limit. Trim the oldest end first, and never lose the anchor
        # that defines the window (even at an absurdly small cap).
        if len(chosen) > max_samples:
            selected = chosen[-max_samples:]
            if anchor_idx is not None and anchor_idx not in selected:
                selected = sorted({anchor_idx, *selected[1:]})
            chosen = selected
        return [kept[idx] for idx in chosen]

    def _equity_curve_samples(self) -> list[tuple[datetime, float]]:
        """Read valid ``{ts, equity}`` samples, ignoring (and logging) bad lines."""
        path = self.equity_curve_path
        if not path:
            return []
        samples: dict[datetime, float] = {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, start=1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        raw = json.loads(line)
                        if not isinstance(raw, dict):
                            raise ValueError("not a JSON object")
                        ts = self._coerce_timestamp(_parse_curve_timestamp(raw.get("ts")))
                        equity = float(raw.get("equity"))
                    except Exception as exc:  # noqa: BLE001 -- corrupt tail must not crash
                        print(
                            f"[executor] WARNING: ignoring corrupt equity-curve line "
                            f"{lineno} in {path}: {exc}"
                        )
                        continue
                    if ts is None or not math.isfinite(equity) or equity <= 0:
                        print(
                            f"[executor] WARNING: ignoring invalid equity-curve line "
                            f"{lineno} in {path}: {line[:120]!r}"
                        )
                        continue
                    # Same timestamp twice (e.g. a retried loop pass): last wins.
                    samples[ts] = equity
        except FileNotFoundError:
            return []
        except OSError as exc:
            print(
                f"[executor] WARNING: cannot read equity curve {path}: {exc}; "
                "rolling 24h PnL is unknown."
            )
            return []
        return sorted(samples.items())

    def _persist_equity_curve(self, samples: list[tuple[datetime, float]]) -> None:
        """Atomically rewrite the equity curve (temp file + fsync + replace)."""
        path = self.equity_curve_path
        if not path:
            return
        tmp_path: str | None = None
        try:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            tmp_path = f"{path}.tmp.{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                for ts, equity in samples:
                    fh.write(
                        json.dumps(
                            {
                                "ts": self._to_utc(ts).isoformat(),
                                "equity": float(equity),
                            }
                        )
                        + "\n"
                    )
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        except Exception as exc:  # noqa: BLE001 -- telemetry must not kill trading
            print(f"[executor] WARNING: failed to persist equity curve {path}: {exc}")
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _publish_equity_anchor(
        self,
        *,
        anchor: tuple[datetime, float] | None,
        window_complete: bool,
        current_equity: float | None,
        now_utc: datetime,
    ) -> None:
        """Mirror this tick's 24h anchor into ``risk_machine.equity_anchor``.

        ``RiskStateMachine.evaluate`` persists the block to
        ``models/risk_state.json``, so the rolling window has a second, durable
        home: if ``equity_curve.jsonl`` is deleted, truncated or corrupt, the
        next process recovers the SAME anchor (ts + equity + completeness) and
        therefore the same ``rolling_24h_pnl`` instead of silently reporting an
        unknown PnL (which would deny every entry forever) or ``0.0`` (which
        would hide a loss).
        """
        machine = self.risk_machine
        if machine is None:
            return
        try:
            if anchor is not None:
                machine.equity_anchor = {
                    "ts": self._to_utc(anchor[0]).isoformat(),
                    "equity": float(anchor[1]),
                    "window_complete": bool(window_complete),
                }
            elif current_equity is not None and float(current_equity) > 0:
                # First sample ever: seed the window at ``now`` with an
                # explicitly INCOMPLETE flag (never a fabricated 24h anchor).
                machine.equity_anchor = {
                    "ts": self._to_utc(now_utc).isoformat(),
                    "equity": float(current_equity),
                    "window_complete": False,
                }
        except Exception as exc:  # noqa: BLE001 -- telemetry must not kill trading
            print(
                f"[executor] WARNING: could not publish equity_anchor to the "
                f"risk machine: {exc}"
            )

    def _parse_risk_machine_anchor(
        self, anchor, *, now_utc: datetime, cutoff: datetime
    ) -> tuple[datetime, float, bool] | None:
        """Parse a persisted ``equity_anchor`` -> ``(ts, equity, complete)``.

        Two schemas are accepted because both exist on operators' disks:

          * canonical  ``{"ts": ..., "equity": ..., "window_complete": bool}``
            (written by this executor since SPEC-W1-10), and
          * legacy scalar-pair ``{"anchor_ts": ..., "anchor_equity": ...}``
            written by ``guardrails.record_equity_sample``.

        ``window_complete`` is the stored flag OR ``ts <= cutoff``: an anchor
        that already sits at/behind the 24h boundary describes a complete window
        no matter what a hand-edited/stale flag says.

        The anchor must be STRICTLY earlier than ``now`` -- the same rule the
        equity curve uses for a prior sample. A future, same-instant, non-finite
        or non-positive anchor is unusable and returns ``None`` (``rolling_pnl``
        stays ``None`` = unknown, which denies entries instead of fabricating a
        zero-length window).
        """
        if not isinstance(anchor, dict):
            return None
        raw_ts = anchor.get("ts")
        if raw_ts is None:
            raw_ts = anchor.get("anchor_ts")
        raw_equity = anchor.get("equity")
        if raw_equity is None:
            raw_equity = anchor.get("anchor_equity")
        ts = self._coerce_timestamp(_parse_curve_timestamp(raw_ts))
        equity = self._finite_float(raw_equity)
        if ts is None or equity is None or equity <= 0 or ts >= now_utc:
            return None
        stored_complete = bool(anchor.get("window_complete", False))
        window_complete = bool(stored_complete or ts <= cutoff)
        return ts, equity, window_complete

    def _data_staleness_seconds(self, snapshot, now: datetime) -> int:
        candidates: list[datetime] = []
        if self._allocation is not None:
            self._append_timestamp(candidates, getattr(self._allocation, "as_of", None))

        latest_data_at = self._latest_feature_store_timestamp(now)
        self._append_timestamp(candidates, latest_data_at)
        if not candidates:
            # Fail CLOSED: a missing timestamp is not "fresh", it is stale (I4).
            return int(config.MAX_DATA_STALENESS_SECONDS) + 1
        newest = max(candidates)
        return max(0, int((self._to_utc(now) - newest).total_seconds()))

    def _latest_feature_store_timestamp(self, now: datetime) -> datetime | None:
        for name in ("latest_available_at", "max_available_at", "last_updated_at"):
            attr = getattr(self.feature_store, name, None)
            try:
                value = attr() if callable(attr) else attr
            except Exception:  # noqa: BLE001 -- telemetry must not kill trading loop
                continue
            ts = self._coerce_timestamp(value)
            if ts is not None:
                return ts

        records = getattr(self.feature_store, "_by_key", None)
        if isinstance(records, dict):
            eligible: list[datetime] = []
            now_utc = self._to_utc(now)
            for record in records.values():
                available_at = self._coerce_timestamp(getattr(record, "available_at", None))
                if available_at is not None and available_at <= now_utc:
                    eligible.append(available_at)
            if eligible:
                return max(eligible)
        return None

    def _open_order_count(self) -> int:
        """Open-order count, or ``-1`` when the broker cannot say (I5).

        ``-1`` is the ``limit_reached`` sentinel: the risk machine denies new
        entries on it, and ``process_symbol`` re-checks it before sizing up. It
        is returned when the broker exposes NO open-order telemetry, when the
        read raises, or when the value is not a non-negative integer -- an
        unknown count must never masquerade as a healthy zero.
        """
        health = getattr(self.broker, "open_orders_ok", None)
        if health is False:
            print(
                "[executor] WARNING: broker reports degraded open-order "
                "telemetry; open order count unknown (limit_reached)."
            )
            self.degraded = True
            return -1

        for name in ("open_order_count", "get_open_order_count"):
            attr = getattr(self.broker, name, None)
            if attr is None:
                continue
            try:
                value = attr() if callable(attr) else attr
            except Exception as exc:  # noqa: BLE001 -- unknown telemetry, fail closed
                print(
                    f"[executor] WARNING: broker.{name}() failed ({exc}); "
                    "open order count unknown (limit_reached)."
                )
                self.degraded = True
                return -1
            count = self._non_negative_int(value)
            if count is None:
                print(
                    f"[executor] WARNING: broker.{name} returned an invalid "
                    f"open order count {value!r}; treating as unknown "
                    "(limit_reached)."
                )
                self.degraded = True
                return -1
            return count

        list_open_orders = getattr(self.broker, "list_open_orders", None)
        if callable(list_open_orders):
            try:
                orders = list(list_open_orders())
            except Exception as exc:  # noqa: BLE001 -- unknown telemetry
                print(
                    f"[executor] WARNING: broker.list_open_orders() failed "
                    f"({exc}); open order count unknown (limit_reached)."
                )
                self.degraded = True
                return -1
            return len(orders)

        print(
            "[executor] WARNING: broker exposes no open-order telemetry; "
            "open order count unknown (limit_reached)."
        )
        self.degraded = True
        return -1

    def _api_error_rate(self) -> float:
        """Fraction of failed API calls in [0, 1]; ``1.0`` when unknown (I5).

        A value outside ``[0, 1]`` (e.g. ``-2.0`` or ``7.5``) is CORRUPT
        telemetry, not a healthy number: it is treated exactly like an unknown
        rate and returns ``1.0``. Clamping a negative rate to ``0.0`` would let
        a broken counter masquerade as a perfect API.
        """
        value = self._read_broker_value(("api_error_rate", "get_api_error_rate"))
        source = "broker"
        if value is None:
            value = getattr(self.portfolio_manager, "api_error_rate", None)
            source = "portfolio_manager"
        rate = self._finite_float(value)
        if rate is None:
            print(
                f"[executor] WARNING: api error rate unknown ({source} exposes "
                f"no finite value, got {value!r}); treating as 1.0 (critical)."
            )
            self.degraded = True
            return 1.0
        if rate < 0.0 or rate > 1.0:
            print(
                f"[executor] WARNING: api error rate out of range "
                f"({source} reported {value!r}); treating as 1.0 (critical)."
            )
            self.degraded = True
            return 1.0
        return rate

    def _record_breaker_trip_before_exit(
        self, *, now: datetime, metrics, reason: str | None = None
    ) -> None:
        """Persist a circuit-breaker trip BEFORE the caller exits (SPEC-W1-14 I1).

        The recorded PnL is the rolling 24h PnL the risk machine just evaluated.
        When that PnL is UNKNOWN it is persisted as ``None`` (JSON ``null``),
        never fabricated as ``0.0``: a drawdown / model-artifact / broker-down
        kill that fires with no usable 24h PnL must not rewrite its own
        forensics into "the account was flat". ``reason`` (the risk decision's
        reason) is stored as ``trip_reason`` so the operator can see WHY the
        breaker fired even when the PnL could not be evaluated.

        A failure to record is logged loudly and never blocks the exit -- the
        process must stop either way, but the operator needs to know the
        quarantine was not persisted.
        """
        record_trip = getattr(self.risk_machine, "record_breaker_trip", None)
        if not callable(record_trip):
            print(
                "[risk] WARNING: risk machine has no record_breaker_trip(); "
                "the breaker trip will NOT be durable across the restart."
            )
            return

        rolling = self._finite_float(getattr(metrics, "rolling_24h_pnl", None))
        # Unknown PnL stays unknown: ``None`` is real forensic information.
        pnl = float(rolling) if rolling is not None else None
        limits = getattr(self.risk_machine, "limits", None)
        limit = getattr(limits, "daily_loss_limit", None)
        if limit is None:
            limit = getattr(config, "DAILY_LOSS_LIMIT", -10.0)
        try:
            breaker = record_trip(
                now=self._to_utc(now),
                pnl=pnl,
                limit=float(limit),
                trip_reason=reason,
            )
        except Exception as exc:  # noqa: BLE001 -- still exit; but say it loudly
            print(
                f"[risk] ERROR: failed to persist the breaker trip before exit: "
                f"{exc}"
            )
            return
        print(f"[risk] breaker trip recorded before exit: {breaker}")

    def _model_artifacts_valid(self) -> bool:
        """Mid-run re-verification of the same live model-role contract.

        Fails CLOSED: a cleared registry, or one without a callable ``verify()``,
        reports ``False`` -- the risk machine must never be told the artifacts
        are valid when nothing can prove it.
        """
        registry = self._model_registry
        if registry is None:
            registry = getattr(self.strategist, "model_registry", None)
        if registry is None or not callable(getattr(registry, "verify", None)):
            print(
                "[executor] WARNING: no model registry with a callable verify(); "
                "model artifacts treated as INVALID (fail closed)."
            )
            return False
        try:
            registry.verify(_REQUIRED_LIVE_MODEL_ROLES)
            return True
        except Exception as exc:  # noqa: BLE001 -- invalid artifacts are a risk input
            print(f"[executor] model registry invalid: {exc}")
            return False

    def _broker_available(self, snapshot) -> bool:
        value = self._read_broker_value(("broker_available", "is_available", "health_check"))
        if value is not None:
            return bool(value)
        value = getattr(self.portfolio_manager, "broker_available", None)
        if value is not None:
            return bool(value() if callable(value) else value)
        return float(getattr(snapshot, "equity", 0.0) or 0.0) > 0.0

    def _read_broker_value(self, names: tuple[str, ...]):
        for name in names:
            attr = getattr(self.broker, name, None)
            if attr is None:
                continue
            try:
                return attr() if callable(attr) else attr
            except Exception:  # noqa: BLE001 -- telemetry failure should degrade safely
                continue
        return None

    @staticmethod
    def _finite_float(value) -> float | None:
        """``value`` as a finite float, else ``None`` (never a silent 0.0)."""
        if value is None or isinstance(value, bool) or isinstance(value, str):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    @classmethod
    def _non_negative_int(cls, value) -> int | None:
        """``value`` as a non-negative integral int, else ``None`` (unknown)."""
        if isinstance(value, bool) or isinstance(value, str):
            return None
        number = cls._finite_float(value)
        if number is None or number < 0 or number != int(number):
            return None
        return int(number)

    def _append_timestamp(self, out: list[datetime], value) -> None:
        ts = self._coerce_timestamp(value)
        if ts is not None:
            out.append(ts)

    def _coerce_timestamp(self, value) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, pd.Timestamp):
            value = value.to_pydatetime()
        if isinstance(value, datetime):
            return self._to_utc(value)
        return None

    def _to_utc(self, ts: datetime) -> datetime:
        if ts.tzinfo is None:
            return ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(timezone.utc)

    def refresh_allocation_if_due(self, *, now: datetime) -> AllocationMatrix:
        """Refresh the daily allocation when missing or stale."""
        needs_refresh = self._allocation is None
        if not needs_refresh and self._allocation is not None:
            age = now - self._allocation.as_of
            if age >= self.allocation_refresh_interval:
                needs_refresh = True
        if needs_refresh:
            self._allocation = self.strategist.generate_allocation(as_of=now)
        return self._allocation

    def build_processing_universe(self, allocation: AllocationMatrix | None) -> set[str]:
        """Build the complete execution universe (prevents orphaned hedges).

        The treasury sweep symbol is excluded while ``config.SWEEP_ENABLED`` is
        true: a held ``SGOV`` position is owned by the sweep planner, and routing
        it through ``process_symbol`` (target weight ``None`` -> 0) would sell it
        on the next pass and churn the treasury position.
        """
        symbols: set[str] = set(config.CORE_UNIVERSE) | set(config.HEDGE_UNIVERSE)
        if allocation is not None:
            symbols |= allocation.symbols()
        symbols |= self.portfolio_manager.current_position_symbols()
        symbols |= self.portfolio_manager.internal_fifo_symbols()
        treasury = _treasury_symbol_key()
        if treasury is not None:
            symbols = {symbol for symbol in symbols if _symbol_key(symbol) != treasury}
        return symbols

    def process_symbol(
        self,
        *,
        symbol: str,
        allocation: AllocationMatrix | None,
        risk_decision: object,
        now: datetime,
    ) -> OrderIntent | None:
        """Process one symbol toward its allocation target inside risk rules.

        Entry gating order (see the module docstring): rate guard -> horizon ->
        allocation freshness -> all-in net-edge hurdle (quote + cost model) ->
        known risk telemetry -> price freshness. Every refusal prints an
        explicit ``[executor] skip ...`` reason; passing the edge hurdle always
        prints BOTH the directional edge and the required edge (I6) plus the
        full ``EdgeBreakdown`` (I5).

        The intraday snapshot is loaded FIRST because the net-edge hurdle needs
        the live quote. Reductions/exits skip the edge gate entirely
        (``increases_exposure`` is only true when the target raises ABSOLUTE
        exposure -- opening/adding to a long or a short, or flipping sides -- so
        covering a short or trimming a long is treated as the reduction it is).
        They still need a fresh price: an order is never priced off a stale close
        (I4).
        """
        target = allocation.get(symbol) if allocation is not None else None
        if target is None:
            target_weight = 0.0
            min_weight = 0.0
            max_weight = 0.0
        else:
            target_weight = target.target_weight
            min_weight = target.min_weight
            max_weight = target.max_weight

        snapshot = self.portfolio_manager.snapshot()
        current_weight = snapshot.weight(symbol)

        desired_delta_weight = target_weight - current_weight
        # An ENTRY is any order that raises ABSOLUTE exposure: opening/adding to
        # a long, opening/adding to a SHORT, or flipping sides. Deriving this
        # from the signed delta alone let every short-side increase (a delta
        # < 0 that grows |exposure|) skip the horizon/edge gate entirely.
        increases_exposure = (
            abs(target_weight) > abs(current_weight) + _EPS
            or current_weight * target_weight < -_EPS
        )

        intraday = self.feature_store.build_intraday_snapshot(
            symbols=[symbol],
            as_of=now,
            lookback_minutes=config.INTRADAY_LOOKBACK_MINUTES,
        )
        if symbol not in intraday.frame.index:
            print(f"[executor] skip {symbol}: no intraday snapshot row")
            return None
        features = intraday.frame.loc[symbol]

        latest_price, price_source, price_age = self._resolve_order_price(
            symbol=symbol,
            features=features,
            as_of=now,
            lineage=getattr(intraday, "lineage", None),
        )
        max_price_age = float(getattr(config, "MAX_DATA_STALENESS_SECONDS", 900))
        self._last_price_telemetry[symbol] = {
            "as_of": self._to_utc(now).isoformat(),
            "price": latest_price,
            "price_source": price_source,
            "price_age_seconds": price_age,
            "max_price_age_seconds": max_price_age,
            "stale": price_age is None or price_age > max_price_age,
        }
        if latest_price is None or price_age is None or price_age > max_price_age:
            age_text = "unknown" if price_age is None else f"{price_age:.0f}"
            print(
                f"[executor] skip {symbol}: stale_price "
                f"(price_age_seconds={age_text}, "
                f"price_source={price_source}, max={max_price_age:.0f}s)"
            )
            return None
        print(
            f"[executor] price {symbol}: source={price_source} "
            f"price_age_seconds={price_age:.0f} last_price={latest_price:.6g}"
        )
        signal = compute_tactical_signal(symbol=symbol, intraday_features=features)

        if current_weight < min_weight or current_weight > max_weight:
            urgency = 1.0  # out of envelope -> act regardless of timing edge
        else:
            urgency = signal.urgency

        if increases_exposure and not self._entry_gates_pass(
            symbol=symbol,
            target=target,
            allocation=allocation,
            now=now,
            desired_delta_weight=desired_delta_weight,
            features=features,
            last_price=latest_price,
            price_age_seconds=price_age,
            urgency=urgency,
        ):
            return None

        allowed_delta = self.apply_risk_state_rules(
            desired_delta_weight=desired_delta_weight,
            current_weight=current_weight,
            target_weight=target_weight,
            risk_decision=risk_decision,
        )
        allowed_delta *= urgency * signal.confidence

        # Cash-account turnover dampener: scale and cooldown exposure
        # INCREASES only. Reductions pass through so de-risking is never slow.
        if allowed_delta > _EPS:
            damped, blocked = apply_turnover_dampening(
                allowed_delta,
                last_increase_at=self._last_increase_ts.get(symbol),
                now=now,
                enabled=bool(getattr(config, "CASH_ACCOUNT_TURNOVER_DAMPING", True)),
            )
            if blocked:
                return None
            allowed_delta = damped

        if abs(allowed_delta) < config.MINIMUM_TRADE_WEIGHT:
            return None

        intent = convert_weight_delta_to_order_intent(
            symbol=symbol,
            delta_weight=allowed_delta,
            snapshot=snapshot,
            latest_price=latest_price,
            signal=signal,
            edge=self._last_edge_breakdown.get(symbol) if increases_exposure else None,
            # The intraday snapshot exposes the latest bar's volume (when the
            # venue reports it) so the participation cap is a real liquidity
            # constraint, not a notional-only guess.
            bar_volume=_feature_float(features, "bar_volume"),
        )
        if intent is None:
            return None

        # SPEC-W2-04 I2: EVERY entry is a limit order with a finite price. This
        # is the last line of defence -- if the shape is ever wrong we refuse the
        # order instead of letting the broker fall back to a market order.
        if increases_exposure:
            limit_price = _finite_price(intent.limit_price)
            if intent.order_style != "limit" or limit_price is None:
                print(
                    f"[executor] skip entry {symbol}: non-limit order shape "
                    f"(order_style={intent.order_style}, "
                    f"limit_price={intent.limit_price!r}); a market entry is "
                    "retired (SPEC-W2-04 I2)"
                )
                return None
            # SPEC-W2-02 / FBOT-03b: crypto entries are limits too (the retired
            # 1-hour spot loop paid the dominant part of its edge to market-order
            # churn), and they additionally passed the net-edge hurdle above.
            if is_crypto_asset(symbol) and intent.post_only is False:
                print(
                    f"[executor] crypto entry {symbol}: limit order at "
                    f"{limit_price:.6g} (market-order churn retired, FBOT-03b)"
                )

        # Attach the decision context so the portfolio manager can record
        # decision_time / reference_price on the eventual fill (SPEC-W2-04).
        intent = replace(
            intent,
            decision_time=self._to_utc(now),
            reference_price=float(latest_price),
        )

        if not self.risk_machine.is_order_allowed(
            state=getattr(risk_decision, "state", RiskState.NORMAL),
            current_weight=current_weight,
            target_weight_after=intent.target_weight_after,
            side=intent.side,
            reduce_only=intent.reduce_only,
        ):
            return None

        self.portfolio_manager.submit_order_intent(intent)
        if allowed_delta > _EPS:
            self._last_increase_ts[symbol] = now
        return intent

    # -- entry gates (SPEC-W1-08 horizon/as_of/edge, SPEC-W1-10 telemetry) ---

    def _entry_gates_pass(
        self,
        *,
        symbol: str,
        target: object,
        allocation: AllocationMatrix | None,
        now: datetime,
        desired_delta_weight: float = 0.0,
        features: object | None = None,
        last_price: float | None = None,
        price_age_seconds: float | None = 0.0,
        urgency: float = 0.0,
    ) -> bool:
        """Rate-guard + horizon + allocation-freshness + net-edge + telemetry.

        Returns False (and prints the exact refusal reason) for any missing,
        invalid or stale input: an entry must be justified, never assumed.
        Reductions toward zero never call this.

        The edge is DIRECTIONAL: a short increase (``desired_delta_weight < 0``)
        profits when the price falls, so its expected return is negated before
        being compared to the hurdle. Without that, a model that expects a loss
        could justify opening a short with a *negative* edge.

        The effective hurdle is the STRICTER of

        * ``max(MIN_TRADE_EDGE_BPS * horizon_days, ESTIMATED_ROUND_TRIP_COST_BPS)``
          (the SPEC-W1-08 contract, preserved), and
        * the all-in round-trip cost of ``src/edge.py`` for this symbol and this
          live quote (spread + commission + slippage + venue fee + safety margin).

        The quote comes from :func:`quote_for_edge`: explicit ``bid``/``ask``
        first, then ``last_price`` + a reported ``spread_bps``. When the venue
        reports no usable quote the book is UNKNOWN, and the entry is refused
        (``missing_quote``) rather than priced off a synthesized maximum spread.
        """
        if features is None:
            features = {}
        if last_price is None:
            last_price = 0.0
        # SPEC-W2-03 / FBOT-03(c): a row the strategist's rate guard blocked is
        # refused immediately -- before any horizon/edge/telemetry work -- so a
        # stale or hostile macro state can never be re-entered from an old
        # allocation (I1/I2).
        guard_reason = (
            getattr(target, "guard_reason", None) if target is not None else None
        )
        if guard_reason:
            print(f"[executor] skip entry {symbol}: {guard_reason}")
            return False

        # Entry-time re-check: the allocation may predate a macro shock. For a
        # guarded instrument, re-evaluate the PIT rate state at the order clock.
        rate_guard_reason = self._rate_guard_entry_block_reason(
            symbol=symbol, now=now
        )
        if rate_guard_reason is not None:
            print(f"[executor] skip entry {symbol}: {rate_guard_reason}")
            return False

        horizon = getattr(target, "horizon_days", None) if target is not None else None
        if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
            print(f"[executor] skip entry {symbol}: missing/invalid horizon_days")
            return False

        now_utc = self._to_utc(now)
        alloc_as_of = self._coerce_timestamp(
            getattr(target, "as_of", None) if target is not None else None
        ) or self._coerce_timestamp(getattr(allocation, "as_of", None))
        if alloc_as_of is None:
            print(f"[executor] skip entry {symbol}: missing allocation as_of")
            return False
        alloc_age = (now_utc - alloc_as_of).total_seconds()
        if alloc_age > float(config.ALLOCATION_STALE_SECONDS):
            print(
                f"[executor] skip entry {symbol}: stale allocation as_of "
                f"(age_seconds={alloc_age:.0f} > "
                f"{float(config.ALLOCATION_STALE_SECONDS):.0f})"
            )
            return False

        raw_expected = (
            getattr(target, "expected_return", None) if target is not None else None
        )
        # A short increase is profitable when the price FALLS, so its edge is
        # the negated expected return; a long increase uses it as-is.
        direction = -1.0 if desired_delta_weight < 0 else 1.0
        side_text = "short" if direction < 0 else "long"
        try:
            expected_edge_bps = direction * _expected_edge_bps(raw_expected, horizon)
        except (TypeError, ValueError):
            expected_edge_bps = float("nan")

        # SPEC-W2-04: rebuild the hurdle from the live quote and the per-symbol
        # cost model. The breakdown is stored keyed by symbol so the order
        # shaping and any later analysis can reuse the exact same numbers (I5).
        bid, ask, quote_source = quote_for_edge(features, last_price)
        breakdown = evaluate_net_edge(
            expected_return=raw_expected,
            horizon_days=horizon,
            reference_price=float(last_price),
            bid=bid,
            ask=ask,
            atr_bps=_feature_float(features, "atr_bps"),
            urgency=urgency,
            symbol=symbol,
            costs=self._cost_model,
            quote_age_seconds=price_age_seconds,
            direction=direction,
        )
        self._last_edge_breakdown[symbol] = breakdown
        self._last_price_telemetry.setdefault(symbol, {})["quote_source"] = quote_source

        required_edge_bps = max(
            _edge_hurdle_bps(horizon),
            float(breakdown.all_in_cost_bps),
        )
        reasons_text = ",".join(breakdown.reasons)
        print(
            f"[executor] edge breakdown {symbol}: quote_source={quote_source} "
            f"half_spread_bps={breakdown.half_spread_bps:.2f} "
            f"commission_rt_bps={breakdown.commission_bps_round_trip:.2f} "
            f"slippage_rt_bps={breakdown.slippage_bps_round_trip:.2f} "
            f"safety_margin_bps={breakdown.safety_margin_bps:.2f} "
            f"all_in_cost_bps={breakdown.all_in_cost_bps:.2f} "
            f"net_edge_bps={breakdown.net_edge_bps:.2f} "
            f"order_style={breakdown.order_style} "
            f"limit_price_buy={breakdown.limit_price_buy} "
            f"limit_price_sell={breakdown.limit_price_sell} "
            f"reasons={reasons_text}"
        )
        if (
            not breakdown.allowed
            or not math.isfinite(expected_edge_bps)
            or expected_edge_bps < required_edge_bps
        ):
            print(
                f"[executor] skip entry {symbol}: edge gate "
                f"expected_edge_bps={expected_edge_bps:.1f} "
                f"required_edge_bps={required_edge_bps:.1f} "
                f"horizon_days={horizon} direction={side_text}"
            )
            return False
        print(
            f"[executor] edge gate PASS {symbol}: "
            f"expected_edge_bps={expected_edge_bps:.1f} "
            f"required_edge_bps={required_edge_bps:.1f} "
            f"horizon_days={horizon} direction={side_text}"
        )

        # Unknown risk telemetry can never look healthy (SPEC-W1-10 I5).
        if self._last_open_order_count < 0:
            print(
                f"[executor] skip entry {symbol}: open order count unknown "
                "(limit_reached)"
            )
            return False
        if self._last_rolling_pnl_missing:
            print(f"[executor] skip entry {symbol}: rolling 24h PnL unknown")
            return False
        if not self._last_rolling_window_complete:
            print(f"[executor] skip entry {symbol}: rolling 24h window incomplete")
            return False
        return True

    def _rate_guard_entry_block_reason(
        self, *, symbol: str, now: datetime
    ) -> str | None:
        """Entry-time PIT rate-guard re-check for a guarded symbol.

        Returns the block reason (``rate_guard:stale`` or
        ``rate_guard:<regime>``) when the instrument must not be entered, else
        ``None``. Symbols outside ``config.RATE_GUARD_SYMBOLS`` and the disabled
        flag short-circuit without touching the store.

        Any evaluation failure fails CLOSED (stale): when the macro state is
        unknowable, duration/credit entries are the positions we must not add.
        """
        if not bool(getattr(config, "RATE_GUARD_ENABLED", False)):
            return None
        if not is_rate_guard_symbol(symbol):
            return None
        try:
            state = evaluate_rate_guard(self.feature_store, as_of=now, now=now)
        except Exception as exc:  # noqa: BLE001 -- fail closed, never crash
            print(
                f"[executor] rate guard evaluation failed for {symbol}: {exc}; "
                "failing closed to rate_guard:stale"
            )
            return "rate_guard:stale"
        return guard_reason_for_symbol(state, symbol)

    # -- order price resolution + freshness (SPEC-W1-08 I4) ------------------

    def _resolve_order_price(
        self, *, symbol: str, features, as_of: datetime, lineage=None
    ) -> tuple[float | None, str | None, float | None]:
        """Resolve ``(price, source, age_seconds)`` for an order.

        Preference order:
          1. the intraday snapshot's ``last_price``, whose age comes from
             ``price_age_seconds`` / ``last_price_available_at``, else from the
             freshest timestamped ``close`` record for the symbol. Its SOURCE is
             ``daily_close`` when the snapshot itself had to fall back to a
             daily close (``last_price_is_daily`` / ``lineage['price_sources']``)
             and ``intraday_close`` only when it was really priced off hourly
             bars -- a daily close mislabelled as intraday hides how stale the
             execution price is (SPEC-W1-08 I4);
          2. only when that price is NaN, the freshest daily ``close`` record in
             the point-in-time feature store (``daily_close``) -- accepted only
             if it is within ``MAX_DATA_STALENESS_SECONDS`` of ``as_of``.

        A price that is missing, non-finite, non-positive or too old returns a
        non-``None`` age so callers can emit the ``stale_price`` telemetry. A
        price with NO timestamped provenance at all reports ``age=None``
        (unknown) rather than an assumed ``0.0``: an unreported age must never
        look freshly current (I4). Every path -- including the daily-close
        provenance path -- is still subject to the caller's freshness gate.
        """
        now_utc = self._to_utc(as_of)

        intraday_price = self._finite_float(features.get("last_price", None))
        if intraday_price is not None and intraday_price > 0.0:
            source = (
                "daily_close"
                if self._last_price_is_daily(
                    symbol=symbol, features=features, lineage=lineage
                )
                else "intraday_close"
            )
            return (
                intraday_price,
                source,
                self._intraday_price_age(
                    symbol=symbol, features=features, now_utc=now_utc
                ),
            )

        daily = self._daily_close_price(symbol=symbol, now_utc=now_utc)
        if daily is None:
            return None, None, None
        available_at, price = daily
        age = max(0.0, (now_utc - available_at).total_seconds())
        # The age is reported even when too stale so telemetry names the real
        # source the executor rejected; the caller applies the freshness gate.
        return price, "daily_close", age

    def _last_price_is_daily(self, *, symbol: str, features, lineage=None) -> bool:
        """True when ``features['last_price']`` is a DAILY close, not a bar.

        ``PointInTimeFeatureStore.build_intraday_snapshot`` sets
        ``last_price_is_daily=1.0`` when it had to fall back to the daily
        resolution, and mirrors the same fact into
        ``lineage['price_sources'][symbol]``. Both signals are honoured (the
        lineage key is the audit trail, the feature is the fast path) so a price
        can never be reported as ``intraday_close`` when it is a daily close.
        """
        flag = self._finite_float(features.get("last_price_is_daily", None))
        if flag is not None:
            return flag >= 0.5
        if isinstance(lineage, dict):
            sources = lineage.get("price_sources")
            if isinstance(sources, dict):
                return sources.get(symbol) == "daily_close"
        return False

    def _intraday_price_age(
        self, *, symbol: str, features, now_utc: datetime
    ) -> float | None:
        """Age of the snapshot ``last_price``, or ``None`` when UNKNOWN.

        Freshness provenance must be explicit: ``price_age_seconds`` reported by
        the store, else the row's ``last_price_available_at``, else the freshest
        timestamped ``close`` record for the symbol (an intraday bar record is a
        ``close`` record too, so this is the same bar's own completion stamp).

        When a price is present but NO timestamped provenance exists anywhere,
        the age is ``None`` -- unknown -- so the caller refuses the order with
        ``stale_price`` instead of assuming ``0.0`` (which would make an
        un-dated price look the freshest possible).
        """
        reported = self._finite_float(features.get("price_age_seconds", None))
        if reported is not None:
            return max(0.0, reported)
        available_at = self._coerce_timestamp(
            features.get("last_price_available_at", None)
        )
        if available_at is not None:
            return max(0.0, (now_utc - available_at).total_seconds())
        provenance = self._daily_close_price(symbol=symbol, now_utc=now_utc)
        if provenance is not None:
            return max(0.0, (now_utc - provenance[0]).total_seconds())
        return None

    def _daily_close_price(
        self, *, symbol: str, now_utc: datetime
    ) -> tuple[datetime, float] | None:
        """Freshest known ``close`` record for ``symbol`` (with ``available_at``)."""
        best: tuple[datetime, float] | None = None
        records = getattr(self.feature_store, "_by_key", None)
        if isinstance(records, dict):
            for record in records.values():
                if getattr(record, "entity_id", None) != symbol:
                    continue
                if getattr(record, "field", None) != "close":
                    continue
                available_at = self._coerce_timestamp(
                    getattr(record, "available_at", None)
                )
                if available_at is None or available_at > now_utc:
                    continue
                value = self._finite_float(getattr(record, "value", None))
                if value is None or value <= 0:
                    continue
                if best is None or available_at > best[0]:
                    best = (available_at, value)
        return best

    def apply_risk_state_rules(
        self,
        *,
        desired_delta_weight: float,
        current_weight: float,
        target_weight: float,
        risk_decision: object,
    ) -> float:
        """Clamp the desired weight delta to what the risk state permits."""
        if getattr(risk_decision, "kill_process", False):
            return 0.0
        if getattr(risk_decision, "force_liquidation", False):
            # LIQUIDATE_ONLY: drive every position to flat.
            return -current_weight

        exposure_before = abs(current_weight)
        exposure_after = abs(current_weight + desired_delta_weight)
        increases = exposure_after > exposure_before + _EPS

        if increases and not getattr(risk_decision, "allow_increase_exposure", True):
            return 0.0
        if (
            not getattr(risk_decision, "allow_new_entries", True)
            and exposure_before <= _EPS
            and abs(desired_delta_weight) > _EPS
        ):
            return 0.0
        return desired_delta_weight

    def _cancel_all_open_orders(self) -> None:
        fn = getattr(self.broker, "cancel_all_open_orders", None)
        if callable(fn):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                print(f"[executor] cancel_all_open_orders failed: {exc}")
