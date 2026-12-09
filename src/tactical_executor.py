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
     ``TRADE_SAFETY_MARGIN_BPS``. Only the venue's REAL ``bid``/``ask`` is a
     quote: a missing/crossed/stale book, or a row carrying only
     ``spread_bps``, is REFUSED (never priced at a synthesized spread), and the
     exact ``EdgeBreakdown`` is printed and stored per decision -- including
     for an entry refused before the hurdle (I5),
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
never gated by 1-5: de-risking is always worth the trip. That includes the
REDUCTION LEG of a side flip whose entry leg was refused (the old position is
taken to flat rather than left open). Both edge numbers are
printed on every evaluation of the hurdle so the entry test is auditable (I6),
and the price/age used for an order is recorded in telemetry (I4). A price whose
age is UNKNOWN is treated as stale (never as freshly 0s old); a quote whose
``quote_age_seconds`` is unknown is stale too, and is never laundered by a fresh
price age. A forced liquidation overrides a stale intraday price with the
position's own mark or average entry price so the risk-ordered exit still
reaches the broker.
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
from pathlib import Path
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
    """Static compatibility floor for the all-in entry hurdle, in bps.

    SPEC-W7-01 item 7: the fixed edge floor is charged ONCE PER ROUND TRIP.
    Holding capital for ``days`` instead adds the opportunity carry of not
    redeploying it (``OPPORTUNITY_CARRY_BPS_DAY`` ~ 3.8%/yr), floored by the
    one-off minimum::

        ESTIMATED_ROUND_TRIP_COST_BPS
          + max(MIN_TRADE_EDGE_BPS, OPPORTUNITY_CARRY_BPS_DAY * days)

    The executor takes the STRICTER of this static deployment floor and the
    live all-in cost (``all_in_rt_cost_bps + the same carry/min term``), so a
    deliberately higher configured cost can never be under-cut by a tight book.
    """
    days = int(horizon_days)
    carry_or_min = max(
        float(config.MIN_TRADE_EDGE_BPS),
        float(config.OPPORTUNITY_CARRY_BPS_DAY) * days,
    )
    return float(config.ESTIMATED_ROUND_TRIP_COST_BPS) + carry_or_min


def _edge_carry_or_min_bps(horizon_days: int) -> float:
    """The once-per-trade floor plus the per-day opportunity carry."""
    days = int(horizon_days)
    return max(
        float(config.MIN_TRADE_EDGE_BPS),
        float(config.OPPORTUNITY_CARRY_BPS_DAY) * days,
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


def _feature_raw(features: object, name: str):
    """Raw feature value (uncoerced), or None when absent/unreadable.

    Needed to tell "the row never stated an age" from "the row stated an age
    that is unusable" (``NaN``/text): only the latter is unprovable evidence.
    """
    try:
        return features.get(name, None)  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        return None


def _feature_float_unless_missing(features: object, name: str) -> float | None:
    """Read a feature that is UNKNOWN when its ``<name>_missing`` flag is set.

    The store writes ``<field>_missing = 1.0`` and fills the VALUE with ``0.0``
    when a field is absent. For a participation cap a filled ``0.0`` would mean
    "this bar traded nothing", which would cap every order to zero, so the
    indicator has to be honoured: unknown liquidity means NO cap (the historical
    behaviour), never a phantom empty market.
    """
    if (_feature_float(features, f"{name}_missing") or 0.0) >= 0.5:
        return None
    return _feature_float(features, name)


def quote_for_edge(
    features: object, last_price: float | None  # noqa: ARG001 - API symmetry
) -> tuple[float | None, float | None, str]:
    """Resolve ``(bid, ask, source)`` for the net-edge hurdle.

    ONLY the venue's own recorded book is acceptable:

    * either ``bid``/``ask`` absent, flagged missing, non-positive or
      non-finite -> ``(None, None, 'missing_quote')``;
    * ``ask < bid`` -> ``(bid, ask, 'crossed_quote')`` so
      :func:`evaluate_net_edge` refuses it *as crossed*, not as missing;
    * otherwise -> ``(bid, ask, 'quote')``.

    There is deliberately NO fallback of any kind. Neither ``spread_bps`` nor a
    fabricated bid/ask around ``last_price`` may stand in for a book: a lone
    ``spread_bps`` describes no executable prices, and synthesizing one (with
    ``MAX_SPREAD_BPS`` or with the reported spread) made an untradeable
    (halted/stale/no-quote) venue look executable, so a large expected return
    could clear the hurdle with no quote at all (SPEC-W2-04 I3). ``last_price``
    is therefore unused -- it is kept in the signature only because every caller
    resolves the thought-experiment "quote for this price" together.
    """
    bid_missing = (_feature_float(features, "bid_missing") or 0.0) >= 0.5
    ask_missing = (_feature_float(features, "ask_missing") or 0.0) >= 0.5
    if bid_missing or ask_missing:
        return None, None, "missing_quote"
    bid = _feature_float(features, "bid")
    ask = _feature_float(features, "ask")
    if bid is None or ask is None or bid <= 0.0 or ask <= 0.0:
        return None, None, "missing_quote"
    if ask < bid:
        return bid, ask, "crossed_quote"
    return bid, ask, "quote"


#: Feature columns that may STATE the book's own age (SPEC-W2-05: ALL of them
#: are evidence, so a flattering ``0.0`` cannot hide a stated 7,200s age).
_QUOTE_AGE_FEATURE_NAMES: tuple[str, ...] = ("quote_age_seconds", "age_seconds")

#: Feature columns that may carry the book's OWN timestamp (SPEC-W2-04 I3).
_QUOTE_TIMESTAMP_FEATURE_NAMES: tuple[str, ...] = (
    "quote_timestamp",
    "quote_as_of",
    "quote_ts",
    "timestamp",
    "as_of",
    "ts",
)


def _quote_timestamp_datetimes(features: object) -> tuple[list[datetime], bool]:
    """Parse every PRESENT quote timestamp on ``features`` (SPEC-W2-04 I3).

    Returns ``(stamps_utc, unprovable)``. A stated-but-malformed stamp
    (``"invalid"``, a naive datetime, a number) is unprovable evidence, not
    absent evidence: letting it fall back to a stated ``quote_age_seconds=0.0``
    laundered a bad stamp into the freshest book, so ``unprovable=True`` fails
    the whole age closed.
    """
    stamps: list[datetime] = []
    for name in _QUOTE_TIMESTAMP_FEATURE_NAMES:
        try:
            raw = features.get(name, None)  # type: ignore[union-attr]
        except (AttributeError, TypeError, ValueError):
            raw = None
        if raw is None:
            continue
        if isinstance(raw, pd.Timestamp):
            raw = raw.to_pydatetime()
        if isinstance(raw, datetime):
            parsed = raw
        elif isinstance(raw, str) and raw.strip():
            try:
                parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            except ValueError:
                return [], True
        else:
            return [], True
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return [], True
        stamps.append(parsed.astimezone(timezone.utc))
    return stamps, False


def _quote_timestamp_is_unprovable(features: object) -> bool:
    """True when a PRESENT quote timestamp cannot be proven aware/parseable (I3)."""
    return _quote_timestamp_datetimes(features)[1]


def _finite_float(value: object) -> float | None:
    """``value`` as a FINITE float, else ``None`` (Sub-task 0A-9 / I3).

    ``None``, ``bool``, a non-numeric string, ``NaN`` and both infinities are
    not ages: they must never be appended to an age list, where ``max()``
    silently ignores ``NaN`` (``max([0.0, float('nan')])`` is ``0.0``) and let a
    non-finite price age be laundered into the freshest possible book.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _effective_quote_age_seconds(
    features: object,
    price_age_seconds: float | None,
    *,
    now: datetime | None = None,
) -> float | None:
    """Age the QUOTE is charged at: the worst of price age and quote age (I3).

    ``quote_age_seconds`` is REQUIRED evidence, never assumed:

    * A present-but-unparseable/naive quote timestamp -> ``None`` BEFORE the age
      is read: a malformed stamp cannot be laundered by a ``0.0`` age.
    * Missing, NaN or flagged missing (``quote_age_seconds_missing >= 0.5``)
      -> ``None``. An unprovable age is stale, never fresh, so
      :func:`evaluate_net_edge` refuses the entry with ``stale_quote``.
    * There is deliberately NO fallback to ``price_age_seconds``: a fresh bar
      close says nothing about how old the book is, so inheriting the price age
      let a 30-day-old quote pass as if it were 0s old.
    * EVERY stated-age alias present (``quote_age_seconds`` /
      ``age_seconds``) is evidence, never just the first one found: a row that
      stated ``quote_age_seconds=0`` next to ``age_seconds=7200`` was charged
      0s and an hour-old book priced a fresh entry (SPEC-W2-05). A
      present-but-non-finite alias is unprovable -> ``None``.
    * Otherwise the effective age is the WORST of every stated age, the price
      age and every stamp age, so a fresh price cannot launder an older book. A
      NEGATIVE age on either side (future-dated stamp) is returned as-is so the
      staleness check fails closed, and an unknown PRICE age stays ``None``.
    * A PRESENT quote timestamp is independent evidence (SPEC-W2-04 I3, 0A-7):
      its own age is charged alongside the stated one, so an ancient stamp
      (``2000-01-01``) paired with a flattering ``quote_age_seconds=0.0`` is
      still rejected as ``stale_quote``. A future-dated stamp returns its own
      (negative) age -- never a clamped ``0.0`` -- and an unverifiable stamp
      (no decision clock, unparseable, naive) returns ``None``.
    """
    stamps, unprovable = _quote_timestamp_datetimes(features)
    if unprovable:
        return None
    if (_feature_float(features, "quote_age_seconds_missing") or 0.0) >= 0.5:
        return None

    # SPEC-W2-05: EVERY stated-age alias present is evidence. Reading only the
    # first one let ``{"quote_age_seconds": 0, "age_seconds": 7200}`` charge a
    # 2-hour-old book 0s of age. A present-but-non-finite alias is an
    # unprovable claim -> ``None`` (fails closed as ``stale_quote``).
    stated_ages: list[float] = []
    for name in _QUOTE_AGE_FEATURE_NAMES:
        raw = _feature_raw(features, name)
        if raw is None:
            continue
        value = _feature_float(features, name)
        if value is None:
            return None
        stated_ages.append(float(value))
    if not stated_ages:
        return None

    # SPEC-W2-04 I3 (0A-7): a stated timestamp must agree with the decision
    # clock. Without a clock it cannot be verified, so it is unprovable -- an
    # unstamped row keeps its previous behaviour (no timestamp means no check).
    ages: list[float] = list(stated_ages)
    if stamps:
        if now is None:
            return None
        clock = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        clock = clock.astimezone(timezone.utc)
        ages.extend((clock - stamp).total_seconds() for stamp in stamps)

    # SPEC-W2-04 I3 / Sub-task 0A-9: a STATED price age must be a real finite
    # number. ``float('nan')`` paired with a flattering ``quote_age_seconds=0.0``
    # was silently dropped by ``max()`` (which returns 0.0 for
    # ``max([0.0, nan])``), and ``"invalid"`` raised ``ValueError`` out of the
    # gate; either way a fresh-entry verdict was minted from an unprovable book.
    # A non-finite / unparseable age is UNPROVABLE, so the whole age is unknown
    # (``None`` -> ``stale_quote``), never silently ignored -- and an omitted
    # ``None`` age keeps its previous meaning (unknown, no extra leg).
    if price_age_seconds is not None:
        price_age = _finite_float(price_age_seconds)
        if price_age is None:
            return None
        ages.append(price_age)
        # The WORST leg drives the verdict: the most negative age if any leg is
        # future-dated, else the oldest one.
        return min(ages) if any(age < 0.0 for age in ages) else max(ages)

    if any(age < 0.0 for age in ages):
        # Future-dated: not provably fresh, so fail closed as ``stale_quote``.
        return min(ages)
    # An UNKNOWN price age is not evidence: the age stays unknown, never fresh.
    return None


def _finite_price(value: object) -> float | None:
    """Positive finite price, else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if math.isfinite(price) and price > 0.0 else None


def _position_field(position: object, name: str) -> object:
    """Read a field from a position that may be a dataclass OR a mapping."""
    if position is None:
        return None
    if isinstance(position, dict):
        return position.get(name)
    return getattr(position, name, None)


def _liquidation_reference_price(
    *, snapshot: object, symbol: str, latest_price: float | None
) -> tuple[float | None, str | None]:
    """Best positive finite price for a RISK-MANDATED exit (SPEC-W2-04 I4).

    A forced liquidation must leave the position even when the intraday price
    is stale or unknown, so it may fall back to evidence the portfolio already
    holds:

    1. the position's own mark (``|market_value| / |quantity|``),
    2. its ``avg_entry_price``,
    3. the stale-but-positive ``latest_price`` (better an old real price than no
       exit at all).

    Returns ``(price, source)``; ``(None, None)`` when nothing usable exists, in
    which case the caller still refuses the order. Non-positive or non-finite
    values are never used: a zero/NaN fallback would price the liquidation at
    nonsense and is rejected exactly like a missing price.
    """
    positions = getattr(snapshot, "positions", None)
    position = None
    if isinstance(positions, dict):
        position = positions.get(symbol)
    if position is not None:
        quantity = _finite_price(_abs_or_none(_position_field(position, "quantity")))
        market_value = _position_field(position, "market_value")
        try:
            value = abs(float(market_value)) if market_value is not None else None
        except (TypeError, ValueError):
            value = None
        if quantity is not None and value is not None and math.isfinite(value):
            mark = value / quantity
            if mark > 0.0 and math.isfinite(mark):
                return mark, "position_mark"
        avg_entry = _finite_price(_position_field(position, "avg_entry_price"))
        if avg_entry is not None:
            return avg_entry, "position_avg_entry_price"
    stale_price = _finite_price(latest_price)
    if stale_price is not None:
        return stale_price, "stale_intraday_price"
    return None, None


def _abs_or_none(value: object) -> float | None:
    """Absolute value of a finite float (signed positions included), else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return abs(number) if math.isfinite(number) else None


def _held_position_quantity(snapshot: object, symbol: str) -> float | None:
    """Signed quantity the snapshot says we hold for ``symbol``, or None.

    ``None`` means "the snapshot carries no per-position quantity" (a weight-only
    double), so the caller cannot cap against it. A real snapshot exposes
    ``positions[symbol].quantity``; a reduction must never ask for more shares
    than that, or a "sell to flat" would silently open a short (SPEC-W2-04 I2).
    """
    positions = getattr(snapshot, "positions", None)
    if not isinstance(positions, dict):
        return None
    position = positions.get(symbol)
    if position is None:
        return None
    raw = _position_field(position, "quantity")
    if raw is None:
        raw = _position_field(position, "qty")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        quantity = float(raw)
    except (TypeError, ValueError):
        return None
    return quantity if math.isfinite(quantity) else None


def _entry_limit_price(
    *,
    side: Literal["buy", "sell"],
    edge: EdgeBreakdown | None,
) -> float | None:
    """The quote-shaped limit price for an ENTRY, or ``None`` (I2).

    The ONLY legal source is the net-edge breakdown's shaped limit
    (``limit_price_buy`` for a buy, ``limit_price_sell`` for a sell). There is
    deliberately no fallback: neither a fabricated passive offset off
    ``latest_price`` (which made an unquoted entry look priceable) nor a
    caller-provided ``signal.limit_price`` may override the price the hurdle
    actually approved. ``None`` means the caller must refuse the entry.
    """
    if edge is None:
        return None
    shaped = edge.limit_price_buy if side == "buy" else edge.limit_price_sell
    return _finite_price(shaped)


def convert_weight_delta_to_order_intent(
    *,
    symbol: str,
    delta_weight: float,
    snapshot: object,
    latest_price: float,
    signal: TacticalSignal,
    edge: EdgeBreakdown | None = None,
    bar_volume: float | None = None,
    max_position_notional: float | None = None,
    size_multiplier: float = 1.0,
    effective_equity: float | None = None,
) -> OrderIntent | None:
    """Convert a desired weight change into a hard-capped order intent.

    Entries are always LIMIT orders priced by a PASSING ``edge`` breakdown for
    this symbol (SPEC-W2-04 I2): no breakdown, a rejected breakdown, a breakdown
    for another symbol, or one without a finite shaped limit => ``None`` (no
    order), never a fabricated limit off ``latest_price``. Reductions/exits are
    ``market`` because a de-risking order must not fail to fill.

    A REDUCTION can never cross zero (SPEC-W2-04 I2). When the delta is larger
    than the position (moving toward zero past flat) but no passing breakdown
    authorizes the reversal, the delta is clamped to ``-current_weight`` so the
    order closes the position and stops at flat -- it does not open the opposite
    side on a de-risk. With a passing breakdown the same delta is an
    exposure-INCREASING FLIP (``reduce_only=False``, ``limit``).

    Quantity is capped by the hard per-order notional guardrail
    (``MAX_POSITION_SIZE``) and -- for entries only, where bar volume is a real
    liquidity limit -- by ``MAX_PARTICIPATION_PCT`` of that volume. A reduction
    is never sized down by a zero/known-small volume: an exit that cannot be
    ``market`` is not an exit at all (I4). Entry quantity is sized against the
    WORST price the limit may pay, so ``quantity * limit_price`` can never exceed
    the cap.
    """
    from src.guardrails import clamp_position_size

    price = _finite_price(latest_price)
    if price is None:
        return None
    equity = float(getattr(snapshot, "equity", 0.0))
    if equity <= 0:
        return None

    current_weight = snapshot.weight(symbol)
    current_abs = abs(current_weight)
    delta_weight = float(delta_weight)
    edge_allowed = edge is not None and edge.allowed is True

    # I2: a reduction never crosses zero. Moving toward zero by more than the
    # whole position is a SIGN FLIP; without a passing hurdle it is clamped to
    # exactly flat (and the quantity capped at the held position below).
    moves_toward_zero = current_weight != 0.0 and delta_weight * current_weight < 0.0
    clamped_to_flat = (
        moves_toward_zero and abs(delta_weight) > current_abs and not edge_allowed
    )
    if clamped_to_flat:
        print(
            f"[executor] {symbol}: reduction crosses zero without a passing edge; "
            "clamping to flat instead of flipping the position "
            "(SPEC-W2-04 I2)"
        )
        delta_weight = -current_weight

    side: Literal["buy", "sell"] = "buy" if delta_weight > 0 else "sell"
    sign = 1.0 if delta_weight > 0 else -1.0
    # ``reduce_only`` is decided by the DIRECTION of the (possibly clamped)
    # delta relative to the held position: moving toward zero is a reduction,
    # moving away from it is an entry -- and a SIGN FLIP authorized by a passing
    # hurdle is an exposure-INCREASING entry (limit), never a "reduction" that
    # a risk machine would wave through ungated (SPEC-W2-04 I2).
    flips_sign = current_weight * (current_weight + delta_weight) < -1e-12
    if flips_sign and edge_allowed:
        reduce_only = False
    else:
        reduce_only = current_weight != 0.0 and delta_weight * current_weight < 0.0

    if reduce_only:
        order_style: OrderStyle = "market"
        limit_price: float | None = None
    else:
        # SPEC-W2-04 I2: an ENTRY needs a PASSING net-edge breakdown for THIS
        # symbol, and its limit price comes from that breakdown. Without one
        # there is no approved price, so the entry is refused outright.
        if edge is None or edge.allowed is not True:
            print(
                f"[executor] skip entry {symbol}: no passing net-edge breakdown "
                f"for this symbol; a limit entry needs one (SPEC-W2-04 I2)"
            )
            return None
        if edge.symbol and _symbol_key(edge.symbol) != _symbol_key(symbol):
            print(
                f"[executor] skip entry {symbol}: edge breakdown belongs to "
                f"{edge.symbol} (SPEC-W2-04 I2)"
            )
            return None
        order_style = "limit"
        limit_price = _entry_limit_price(side=side, edge=edge)
        if limit_price is None:
            print(
                f"[executor] skip entry {symbol}: edge breakdown carries no "
                f"finite limit price for side={side} (SPEC-W2-04 I2)"
            )
            return None

    # SPEC-W7-07b T1.2: entries size against the Option 2A effective equity
    # (virtual bankroll) when provided; exits ALWAYS use actual equity.
    if reduce_only:
        desired_notional = abs(delta_weight) * equity
    else:
        sizing_equity = equity
        if effective_equity is not None and not isinstance(effective_equity, bool):
            try:
                eff = float(effective_equity)
            except (TypeError, ValueError):
                eff = None
            if eff is not None and math.isfinite(eff) and eff > 0:
                sizing_equity = eff
        desired_notional = abs(delta_weight) * sizing_equity
    # The resolved risk-policy cap (offensive_micro: min(0.25*equity, $1250))
    # supersedes the raw legacy $5 default; ``None`` keeps the legacy config
    # value for direct/unit callers.
    position_cap = (
        float(config.MAX_POSITION_SIZE)
        if max_position_notional is None
        else max(0.0, float(max_position_notional))
    )
    if reduce_only:
        # SPEC-W7-01 item 3: an EXIT is NEVER clamped by the per-order notional
        # cap. A position larger than the cap (or than today's policy cap) must
        # still be closable in full; capping it would trap the remainder.
        quantity = clamp_position_size(
            desired_notional, price, max_notional=desired_notional
        )
        held_qty = _held_position_quantity(snapshot, symbol)
        if held_qty is not None:
            quantity = min(quantity, abs(held_qty))
    else:
        # I2: size against the worst price the limit may pay so BOTH
        # ``quantity * limit_price`` and ``quantity * price`` stay inside the
        # hard notional cap. A marketable BUY limit can sit above the reference
        # price, and a PASSIVE SHORT (sell) entry limit deliberately sits ABOVE
        # it; sizing a sell off the reference alone let a short's real order
        # notional exceed the cap.
        try:
            scale = float(size_multiplier)
        except (TypeError, ValueError):
            scale = 0.0
        # An unreadable ladder multiplier can only SHRINK/refuse an entry.
        if not math.isfinite(scale) or scale < 0.0:
            scale = 0.0
        scale = min(scale, 1.0)
        capped_notional = min(desired_notional * scale, position_cap)
        sizing_price = (
            max(price, float(limit_price)) if limit_price is not None else price
        )
        # ``max_notional`` must be the RESOLVED policy cap: omitting it would
        # silently re-apply the legacy $5 default and defeat the profile wiring.
        quantity = clamp_position_size(
            capped_notional, sizing_price, max_notional=position_cap
        )
        # MANDATORY: never demand more than the market's declared participation
        # cap (entries only -- see I4 above).
        quantity = cap_quantity_by_participation(quantity, bar_volume)
    if quantity <= 0:
        return None

    if reduce_only:
        notional_after = quantity * price
    else:
        notional_after = min(quantity * price, position_cap)
    target_weight_after = current_weight + sign * notional_after / equity
    if clamped_to_flat:
        # The INTENT of a clamped reversal is flat: report the de-risk target,
        # not a smaller step of it, so no caller mistakes the order for a
        # partial trim of a position the model asked to close.
        target_weight_after = 0.0
    # I2 invariant: a reduction NEVER crosses zero. Rounding/price drift may
    # leave a sliver of the wrong sign, which is clamped back to flat.
    elif reduce_only and current_weight * target_weight_after < -1e-12:
        target_weight_after = 0.0

    return OrderIntent(
        symbol=symbol,
        side=side,
        quantity=quantity,
        order_style=order_style,
        limit_price=limit_price,
        reduce_only=reduce_only,
        target_weight_after=target_weight_after,
        reason=f"{signal.reason} | delta_w={delta_weight:.4f}",
        # Post-only exactly when the breakdown posted the entry PASSIVELY -- the
        # order shape now comes from the breakdown alone (I2), so a signal limit
        # can neither create nor suppress that flag.
        post_only=(
            order_style == "limit"
            and edge is not None
            and "passive_limit" in edge.reasons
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
        system1_gate: object | None = None,
        live_market_data_refresh: bool = False,
        live_snapshot_path: str | None = None,
        store_persist_interval_seconds: float = 900.0,
        account_sync: object | None = None,
        account_sync_interval_seconds: float = 900.0,
        risk_policy: object | None = None,
        enable_universe_hot_reload: bool = False,
        sentiment_path: str | None = None,
        catalyst_scanner: object | None = None,
        catalyst_input_provider: object | None = None,
        universe_path: str | None = None,
        intel_db_path: str | Path | None = None,
        digest_briefs_path: str | Path | None = None,
        sec_market_caps_path: str | Path | None = None,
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
        # SPEC-W5-02: optional, default-off System 1 entry veto. ``None`` (and
        # ``config.SYSTEM1_ENABLED == False``) keeps the deterministic path
        # byte-identical; the gate can only block an entry, never price or size.
        self.system1_gate = system1_gate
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
        # SPEC-W7-06h: opt-in per-pass live market-data refresh (disabled by
        # default so offline unit tests and replay harnesses stay hermetic).
        self.live_market_data_refresh: bool = bool(live_market_data_refresh)
        self.live_snapshot_path: str | None = live_snapshot_path
        self.store_persist_interval_seconds: float = max(
            0.0, float(store_persist_interval_seconds)
        )
        self._last_store_persist_at: datetime | None = None
        # SPEC-W7-07b T1.2: cached cash-account probe (None = unknown).
        self._cached_is_cash_account: bool | None = None
        # SPEC-W7-07c T2.2: optional incremental account-ledger sync. ``None``
        # (default) keeps offline unit/replay tests hermetic; the live dual
        # engine injects a read-only ``AccountActivitySync`` in ``run_bot``.
        self.account_sync: object | None = account_sync
        try:
            self.account_sync_interval_seconds: float = max(
                0.0, float(account_sync_interval_seconds)
            )
        except (TypeError, ValueError):
            self.account_sync_interval_seconds = 900.0
        self._last_account_sync_at: datetime | None = None
        # SPEC-W7-07d T3.3: live universe hot-reload + sentiment veto +
        # live CatalystScanner wiring (all default-off for hermetic tests).
        self._risk_policy: object | None = risk_policy
        self.enable_universe_hot_reload: bool = bool(enable_universe_hot_reload)
        self.sentiment_path: str | None = sentiment_path
        self.catalyst_scanner: object | None = catalyst_scanner
        self.catalyst_input_provider: object | None = catalyst_input_provider
        self.universe_path: str | None = universe_path
        self._intel_db_path: str = (
            str(intel_db_path) if intel_db_path is not None else "models/intel_store.db"
        )
        self._digest_briefs_path: str = (
            str(digest_briefs_path)
            if digest_briefs_path is not None
            else "models/intel_digest_briefs.json"
        )
        self._sec_market_caps_path: str = (
            str(sec_market_caps_path)
            if sec_market_caps_path is not None
            else "models/sec_market_caps.json"
        )
        self._active_universe_stamp: tuple[int, int] | None = None
        self._active_catalyst_meta: dict[str, dict] = {}
        self._sentiment_cache: dict = {}
        self._sentiment_cache_mtime_ns: int | None = None
        # SPEC-W2-02 I2: the dual engine is a separate startup path from
        # ``src.execution.run()``, so it must state the crypto spot posture too.
        # ``log_crypto_execution_posture`` is once-per-process, so constructing
        # several executors (tests, research harnesses) cannot spam the log.
        config.log_crypto_execution_posture()

    def _should_apply_turnover_dampening(self) -> bool:
        """Cash-account-only turnover damping gate (SPEC-W7-07b T1.2)."""
        if not bool(getattr(config, "CASH_ACCOUNT_TURNOVER_DAMPING", True)):
            return False
        if bool(getattr(config, "FORCE_CASH_ACCOUNT_TURNOVER_DAMPING", False)) or bool(
            config._env_flag("FINANCEBOT_FORCE_CASH_ACCOUNT_DAMPING", False)
        ):
            return True
        if self._cached_is_cash_account is None:
            try:
                is_cash_fn = getattr(self.broker, "is_cash_account", None)
                if callable(is_cash_fn):
                    result = is_cash_fn()
                    if result is True or result is False:
                        self._cached_is_cash_account = bool(result)
            except Exception:  # noqa: BLE001 -- unknown account type: no damping.
                self._cached_is_cash_account = None
        return self._cached_is_cash_account is True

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
            self.run_once(now=None)
            time.sleep(self.loop_interval_seconds)

    def _maybe_sync_account_ledger(self, *, now: datetime) -> bool:
        """Incrementally sync the scoped ledger when due (SPEC-W7-07c T2.2).

        Returns ``True`` only when a sync actually ran successfully.
        ``False`` covers every other outcome -- no sync configured, not yet
        due, or a transient broker failure -- and never raises: the loop
        must not crash and a failed sync must never fabricate settled cash
        (the sweep then fails closed on the stale ledger). On any attempt
        ``_last_account_sync_at`` is stamped to ``now`` so repeated failures
        cannot hammer the broker endpoint every pass.
        """
        sync = getattr(self, "account_sync", None)
        if sync is None:
            return False
        try:
            interval = float(getattr(self, "account_sync_interval_seconds", 900.0))
        except (TypeError, ValueError):
            interval = 900.0
        now_utc = self._to_utc(now)
        last = getattr(self, "_last_account_sync_at", None)
        if last is not None:
            try:
                elapsed = (now_utc - self._to_utc(last)).total_seconds()
            except Exception:  # noqa: BLE001 -- a bad stamp means "due now"
                elapsed = interval
            if elapsed < max(0.0, interval):
                return False
        self._last_account_sync_at = now_utc
        try:
            sync_once = getattr(sync, "sync_once", None)
            if not callable(sync_once):
                print("[executor] WARNING: account_sync has no sync_once(); skipping ledger sync.")
                return False
            sync_once()
        except Exception as exc:  # noqa: BLE001 -- transient sync failure: hold, never crash
            print(
                f"[executor] WARNING: account ledger sync failed; settled cash "
                f"unchanged and the SGOV sweep will fail closed: {exc}"
            )
            return False
        return True

    def run_once(self, *, now: datetime | None = None) -> list[OrderIntent | SweepOrderIntent]:
        """One full execution pass. Returns the order intents that were submitted.

        Ordering is part of the contract (SPEC-W2-05): every strategy entry/
        exit is processed first, then the settled-cash ``SGOV`` treasury sweep
        runs exactly once with this pass's risk-increasing order notional
        reserved, so the sweep can never starve an entry submitted alongside it.
        A submitted sweep intent is appended to the returned list LAST.

        When ``now`` is ``None`` (the live ``run_forever`` path), the pass
        clock is stamped AFTER broker reconciliation and live market-data
        refresh finish so quotes stamped during the network round-trip are
        strictly ``<= now`` without altering or clamping broker timestamps.
        """
        pm = self.portfolio_manager
        pm.poll_and_apply_fills()
        reconciliation = pm.reconcile_with_broker()
        snapshot = pm.snapshot()

        if self.live_market_data_refresh:
            self._refresh_live_market_data(snapshot=snapshot, now=now)

        effective_now = (
            datetime.now(timezone.utc) if now is None else self._to_utc(now)
        )

        metrics = self.build_risk_metrics(snapshot, reconciliation, now=effective_now)
        risk_decision = self.risk_machine.evaluate(metrics)

        if risk_decision.kill_process:
            # SPEC-W1-14 I1: the trip must be DURABLE before the process exits,
            # otherwise a systemd restart loop re-arms live trading with no
            # memory of why it tripped. Recording happens before cancelling so
            # a broker hiccup cannot swallow the forensics.
            self._record_breaker_trip_before_exit(
                now=effective_now,
                metrics=metrics,
                reason=getattr(risk_decision, "reason", None),
            )
            self._cancel_all_open_orders()
            raise SystemExit(1)

        # SPEC-W7-07c T2.2: refresh settled broker truth into the scoped
        # ledger BEFORE entries and the SGOV sweep read it, so the sweep
        # sees real settled cash. Fully exception-isolated inside
        # ``_maybe_sync_account_ledger`` (no crash, no fabricated cash).
        self._maybe_sync_account_ledger(now=effective_now)

        # SPEC-W7-07d T3.3: hot-reload the universe ONCE, AFTER the
        # kill-process check and BEFORE the single allocation refresh, so a
        # killed process never mutates state. When the universe grew and live
        # refresh is on, refresh market data again so newly added symbols get
        # fresh quotes on this very pass. ``refresh_allocation_if_due`` runs
        # exactly ONCE below.
        _reloaded = self._maybe_hot_reload_universe(
            equity=getattr(snapshot, "equity", None)
        )
        if _reloaded and self.live_market_data_refresh:
            self._refresh_live_market_data(snapshot=snapshot, now=effective_now)
        allocation = self.refresh_allocation_if_due(now=effective_now)
        allocation = self._evaluate_live_catalysts(
            allocation, snapshot=snapshot, now=effective_now
        )
        symbols = self.build_processing_universe(allocation)

        # SPEC-W2-05 I1/I4: unfilled BUY commitments from EARLIER passes still
        # commit cash. Capture them BEFORE this pass submits (this pass's own
        # entries are measured from ``submitted`` below, so counting the
        # portfolio manager's map afterwards would double-count them). The
        # treasury symbol is excluded because the sweep adapter reserves its own
        # unfilled sweep buys.
        prior_pending_notional = self._pending_buy_notional_from_earlier_passes()

        submitted: list[OrderIntent] = []
        for symbol in sorted(symbols):
            try:
                intent = self.process_symbol(
                    symbol=symbol,
                    allocation=allocation,
                    risk_decision=risk_decision,
                    now=effective_now,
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
        # ``_sweep_idle_cash`` ALSO re-reads the portfolio manager's unfilled-buy
        # map at this point, so a buy that failed AMBIGUOUSLY during the loop
        # (``process_symbol`` returned ``None``, so it is in ``submitted``
        # nowhere) is still reserved (SPEC-W2-05 I1).
        sweep_intent = self._sweep_idle_cash(
            now=effective_now,
            snapshot=snapshot,
            entries=submitted,
            prior_pending_notional=prior_pending_notional,
        )
        if sweep_intent is not None:
            submitted.append(sweep_intent)

        self._emit_pass_telemetry(
            snapshot=snapshot,
            metrics=metrics,
            risk_decision=risk_decision,
            submitted=submitted,
            now=effective_now,
        )
        return submitted

    def _live_refresh_symbols(self, snapshot: object) -> list[str]:
        """Union of active allocation, held positions, core/hedge, and sweep."""
        ordered: list[str] = []
        seen: set[str] = set()

        def _add(raw: object) -> None:
            if not isinstance(raw, str):
                return
            sym = raw.strip()
            if sym and sym not in seen:
                seen.add(sym)
                ordered.append(sym)

        if self._allocation is not None:
            syms_fn = getattr(self._allocation, "symbols", None)
            if callable(syms_fn):
                for sym in syms_fn():
                    _add(sym)
            else:
                rows = getattr(self._allocation, "rows", None) or {}
                if isinstance(rows, dict):
                    for sym in rows:
                        _add(sym)
        positions = getattr(snapshot, "positions", None) or {}
        if isinstance(positions, dict):
            for sym in positions:
                _add(sym)
        fifo_fn = getattr(self.portfolio_manager, "internal_fifo_symbols", None)
        if callable(fifo_fn):
            try:
                for sym in fifo_fn():
                    _add(sym)
            except Exception:  # noqa: BLE001
                pass
        for sym in getattr(config, "CORE_UNIVERSE", ()) or ():
            _add(sym)
        _strat_cfg = getattr(self.strategist, "config", None)
        for sym in getattr(_strat_cfg, "core_universe", ()) or ():
            _add(sym)
        for sym in getattr(config, "HEDGE_UNIVERSE", ()) or ():
            _add(sym)
        if bool(getattr(config, "SWEEP_ENABLED", False)):
            _add(getattr(config, "SWEEP_SYMBOL", "SGOV"))
        return ordered

    def _refresh_live_market_data(
        self, *, snapshot: object, now: datetime | None
    ) -> int:
        """Fetch live broker snapshots and upsert verified PIT intraday records.

        SPEC-W7-06h: keeps the in-memory ``feature_store`` fresh with real
        intraday bars/trades and two-sided ``bid``/``ask`` quotes, atomically
        persists ``models/live_market_snapshot.json`` for the dashboard,
        periodically persists ``records.jsonl`` across restarts, and logs a
        ``[loop] <SYM>: price=...`` heartbeat ONLY when a genuinely fresh live
        price was observed from the broker (never fabricated).
        """
        from src.data import PointInTimeRecord, persist_live_market_snapshot

        symbols = self._live_refresh_symbols(snapshot)
        if not symbols:
            return 0

        raw_snapshots: dict[str, dict] = {}
        get_snapshots = getattr(self.broker, "get_market_snapshots", None)
        if callable(get_snapshots):
            try:
                fetched = get_snapshots(symbols)
                if isinstance(fetched, dict):
                    raw_snapshots = fetched
            except Exception as exc:  # noqa: BLE001 -- fail closed, never crash loop
                print(f"[executor] live market refresh failed: {exc}")
                return 0
        else:
            get_quote = getattr(self.broker, "get_quote", None)
            if callable(get_quote):
                for sym in symbols:
                    try:
                        q = get_quote(sym)
                    except Exception:  # noqa: BLE001
                        q = None
                    if isinstance(q, dict):
                        raw_snapshots[sym] = {"quote": q}

        if not raw_snapshots:
            return 0

        now_utc = (
            datetime.now(timezone.utc) if now is None else self._to_utc(now)
        )

        max_age_sec = float(getattr(config, "MAX_DATA_STALENESS_SECONDS", 900.0))
        records: list[PointInTimeRecord] = []
        summary_symbols: dict[str, dict[str, object]] = {}
        fresh_heartbeats: list[tuple[bool, float, str, float, str]] = []

        for sym, payload in raw_snapshots.items():
            if not isinstance(payload, dict):
                continue
            sym_summary: dict[str, object] = {}
            freshest_ts: datetime | None = None

            # 1) Verified two-sided quote (bid, ask, aware timestamp <= now).
            quote = payload.get("quote")
            if isinstance(quote, dict):
                bid = self._finite_float(quote.get("bid"))
                ask = self._finite_float(quote.get("ask"))
                q_ts = self._coerce_timestamp(quote.get("timestamp"))
                if (
                    bid is not None
                    and ask is not None
                    and bid > 0.0
                    and ask > 0.0
                    and ask >= bid
                    and q_ts is not None
                    and q_ts <= now_utc
                ):
                    rev = f"{sym}:{q_ts.isoformat()}"
                    records.append(
                        PointInTimeRecord(
                            event_time=q_ts,
                            available_at=q_ts,
                            source="alpaca",
                            entity_id=sym,
                            field="bid",
                            value=bid,
                            revision_id=rev,
                            retrieved_at=now_utc,
                        )
                    )
                    records.append(
                        PointInTimeRecord(
                            event_time=q_ts,
                            available_at=q_ts,
                            source="alpaca",
                            entity_id=sym,
                            field="ask",
                            value=ask,
                            revision_id=rev,
                            retrieved_at=now_utc,
                        )
                    )
                    sym_summary["bid"] = bid
                    sym_summary["ask"] = ask
                    sym_summary["quote_timestamp"] = q_ts.isoformat()
                    freshest_ts = q_ts

            # 2) Verified intraday bar / trade price (never fabricated from quote).
            chosen_price: float | None = None
            chosen_ts: datetime | None = None
            chosen_source: str | None = None

            mbar = payload.get("minute_bar")
            if isinstance(mbar, dict):
                bar_close = self._finite_float(mbar.get("close"))
                bar_ts = self._coerce_timestamp(mbar.get("timestamp"))
                if bar_close is not None and bar_close > 0.0 and bar_ts is not None and bar_ts <= now_utc:
                    rev = f"{sym}:{bar_ts.isoformat()}"
                    records.append(
                        PointInTimeRecord(
                            event_time=bar_ts,
                            available_at=bar_ts,
                            source="alpaca",
                            entity_id=sym,
                            field="close",
                            value=bar_close,
                            revision_id=rev,
                            retrieved_at=now_utc,
                        )
                    )
                    for opt_field in ("high", "low"):
                        val = self._finite_float(mbar.get(opt_field))
                        if val is not None and val > 0.0:
                            records.append(
                                PointInTimeRecord(
                                    event_time=bar_ts,
                                    available_at=bar_ts,
                                    source="alpaca",
                                    entity_id=sym,
                                    field=opt_field,
                                    value=val,
                                    revision_id=rev,
                                    retrieved_at=now_utc,
                                )
                            )
                    vol = self._finite_float(mbar.get("volume"))
                    if vol is not None and vol >= 0.0:
                        records.append(
                            PointInTimeRecord(
                                event_time=bar_ts,
                                available_at=bar_ts,
                                source="alpaca",
                                entity_id=sym,
                                field="volume",
                                value=vol,
                                revision_id=rev,
                                retrieved_at=now_utc,
                            )
                        )
                    chosen_price = bar_close
                    chosen_ts = bar_ts
                    chosen_source = "minute_bar"

            ltrade = payload.get("latest_trade")
            if isinstance(ltrade, dict):
                t_price = self._finite_float(ltrade.get("price"))
                t_ts = self._coerce_timestamp(ltrade.get("timestamp"))
                if t_price is not None and t_price > 0.0 and t_ts is not None and t_ts <= now_utc:
                    if chosen_ts is None or t_ts > chosen_ts:
                        rev = f"{sym}:{t_ts.isoformat()}"
                        records.append(
                            PointInTimeRecord(
                                event_time=t_ts,
                                available_at=t_ts,
                                source="alpaca",
                                entity_id=sym,
                                field="close",
                                value=t_price,
                                revision_id=rev,
                                retrieved_at=now_utc,
                            )
                        )
                        chosen_price = t_price
                        chosen_ts = t_ts
                        chosen_source = "latest_trade"

            if chosen_price is not None and chosen_ts is not None:
                sym_summary["price"] = chosen_price
                sym_summary["price_timestamp"] = chosen_ts.isoformat()
                sym_summary["price_source"] = chosen_source
                if freshest_ts is None or chosen_ts > freshest_ts:
                    freshest_ts = chosen_ts
                price_age = max(0.0, (now_utc - chosen_ts).total_seconds())
                if price_age <= max_age_sec:
                    is_equity = "/" not in sym
                    fresh_heartbeats.append(
                        (not is_equity, price_age, sym, chosen_price, chosen_source or "intraday")
                    )

            if sym_summary and freshest_ts is not None:
                age = max(0.0, (now_utc - freshest_ts).total_seconds())
                sym_summary["age_seconds"] = round(age, 2)
                summary_symbols[sym] = sym_summary

        accepted = 0
        if records:
            upsert = getattr(self.feature_store, "upsert_records", None)
            if callable(upsert):
                try:
                    accepted = int(upsert(records))
                except Exception as exc:  # noqa: BLE001
                    print(f"[executor] feature store upsert failed: {exc}")

        if summary_symbols:
            ages = [float(v["age_seconds"]) for v in summary_symbols.values()]
            fresh_count = sum(1 for a in ages if a <= max_age_sec)
            persist_live_market_snapshot(
                {
                    "updated_at": now_utc.isoformat(),
                    "market_open": self._equity_market_open(now_utc),
                    "symbol_count": len(summary_symbols),
                    "fresh_count": fresh_count,
                    "freshest_age_seconds": round(min(ages), 2),
                    "stalest_age_seconds": round(max(ages), 2),
                    "symbols": summary_symbols,
                },
                path=self.live_snapshot_path,
            )

        if fresh_heartbeats:
            fresh_heartbeats.sort(key=lambda item: (item[0], item[1], item[2]))
            _, hb_age, hb_sym, hb_price, hb_src = fresh_heartbeats[0]
            print(
                f"[loop] {hb_sym}: price={hb_price:.4f} "
                f"source={hb_src} age_seconds={hb_age:.0f}"
            )

        if accepted > 0:
            should_persist = (
                self._last_store_persist_at is None
                or (now_utc - self._last_store_persist_at).total_seconds()
                >= self.store_persist_interval_seconds
            )
            save_fn = getattr(self.feature_store, "save_to_disk", None)
            if should_persist and callable(save_fn):
                try:
                    save_fn()
                    self._last_store_persist_at = now_utc
                except Exception as exc:  # noqa: BLE001
                    print(f"[executor] feature store persist failed: {exc}")

        return accepted

    def _emit_pass_telemetry(
        self,
        *,
        snapshot: object,
        metrics: object,
        risk_decision: object,
        submitted: list[OrderIntent | SweepOrderIntent],
        now: datetime,
    ) -> None:
        """Emit one truthful ``[telemetry]`` pass-summary line (SPEC-W7-06h).

        When ``metrics.broker_available`` is True, includes the canonical
        watchdog broker-truth tokens (``equity=``, ``positions=``,
        ``submitted=``, ``api_error_rate=``). When the broker is degraded or
        unavailable, deliberately omits ALL broker-truth tokens so
        ``ops/watchdog.py`` still fails closed with ``stale_broker_truth``.
        """
        raw_state = getattr(risk_decision, "state", None)
        if raw_state is None:
            raw_state = getattr(self.risk_machine, "state", "unknown")
        state_str = getattr(raw_state, "value", str(raw_state))
        staleness = getattr(metrics, "data_staleness_seconds", "unknown")
        broker_ok = bool(getattr(metrics, "broker_available", False))
        if not broker_ok:
            print(
                f"[telemetry] engine=dual broker_degraded=true "
                f"risk_state={state_str} data_staleness_seconds={staleness}"
            )
            return

        equity = float(getattr(metrics, "equity", 0.0))
        positions = getattr(snapshot, "positions", None) or {}
        pos_count = len(positions) if isinstance(positions, dict) else 0
        api_err = float(getattr(metrics, "api_error_rate", 1.0))
        market_open = self._equity_market_open(self._to_utc(now))
        print(
            f"[telemetry] engine=dual equity={equity:.2f} "
            f"positions={pos_count} submitted={len(submitted)} "
            f"risk_state={state_str} api_error_rate={api_err:.2f} "
            f"data_staleness_seconds={staleness} "
            f"market_open={str(market_open).lower()}"
        )

    def _pending_buy_notional_from_earlier_passes(self) -> float | None:
        """Cash committed by UNFILLED strategy buys in the durable buy map.

        Deduplicated by ``PortfolioManager.pending_buy_notional_total`` (the map
        mirrors every commitment under its client AND broker order id) and with
        the treasury symbol excluded, because the sweep adapter already reserves
        its own unfilled ``SGOV`` buys. ``None`` means the commitment map could
        not be read: the reserve is then unknown and the sweep must hold.

        ``run_once`` reads this BEFORE the symbol loop (earlier passes) and
        ``_sweep_idle_cash`` reads it AGAIN after the loop, so a buy that failed
        ambiguously during the loop -- and therefore never reached ``entries`` --
        is still reserved (SPEC-W2-05 I1).
        """
        helper = getattr(self.portfolio_manager, "pending_buy_notional_total", None)
        if not callable(helper):
            return 0.0  # a portfolio-manager double with no durable buy map
        try:
            total = helper(exclude_symbols=(config.SWEEP_SYMBOL,))
        except Exception as exc:  # noqa: BLE001 -- unknown reserve fails closed
            print(f"[executor] pending buy notional unavailable: {exc}")
            return None
        return self._finite_float(total)

    def _sweep_idle_cash(
        self,
        *,
        now: datetime,
        snapshot: object,
        entries: list[OrderIntent],
        prior_pending_notional: float | None = 0.0,
    ) -> SweepOrderIntent | None:
        """Plan + submit the ``SGOV`` sweep after the entry pass (SPEC-W2-05).

        ``open_order_notional`` is the sum of ``quantity * limit_price`` for every
        BUY submitted in this pass. A buy whose notional cannot be quantified
        makes the reserve UNKNOWN (``None``) instead of guessing: the planner
        then holds, because under-reserving could spend cash a pending entry
        still needs. Buys are reserved regardless of ``reduce_only`` -- covering
        a short consumes cash exactly like opening a long.

        Commitments from EARLIER passes are not visible in ``entries``; they are
        added from ``prior_pending_notional`` (the portfolio manager's durable
        unfilled-buy map, deduplicated and captured before this pass submitted)
        so an open buy from a previous pass reserves its cash here too -- the
        ``PortfolioManager.submit_order_intent`` settled-cash gate remains a
        second line of defence.

        SPEC-W2-05 I1: the durable buy map is ALSO re-read here, after the
        symbol loop. A strategy buy whose venue call timed out is recorded as
        pending but returns ``None`` from ``process_symbol``, so it appears in
        ``entries`` nowhere; only the part of the map that neither ``entries``
        nor ``prior_pending_notional`` already accounts for is added ($800, not
        $0, when a previous $400 buy and an ambiguous $400 buy coexist).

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

        # ``None`` = a reserve that could not be proven; the planner holds.
        reserve: float | None = prior_pending_notional
        entries_notional = 0.0
        for intent in entries:
            if reserve is None:
                break  # already unquantifiable; the planner will hold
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
            entries_notional += quantity * limit_price

        if reserve is not None:
            # SPEC-W2-05 I1: re-read the portfolio manager's durable unfilled-buy
            # map NOW, after the symbol loop. A strategy buy that failed
            # AMBIGUOUSLY (a venue timeout leaves it possibly LIVE) returns
            # ``None`` from ``process_symbol``, so it is in ``entries`` nowhere
            # and was not in the pre-pass figure either -- yet it commits cash.
            # Only the part of the map that ``entries`` and the pre-pass figure
            # do not already account for is added, so nothing is counted twice.
            current_pending = self._pending_buy_notional_from_earlier_passes()
            if current_pending is None:
                # Unknown commitment: the planner must hold.
                reserve = None
            else:
                unattributed = max(0.0, current_pending - entries_notional)
                if unattributed > reserve:
                    print(
                        "[executor] reserving "
                        f"${unattributed - reserve:.2f} of ambiguous pending "
                        "buys for the sweep (SPEC-W2-05 I1)."
                    )
                reserve = max(reserve, unattributed)
        if reserve is not None:
            reserve += entries_notional

        # Order ids whose cash the reserve above ALREADY counts: the portfolio
        # manager's durable pending-buy map plus this pass's submitted entries.
        # The adapter deduplicates only against these ids, so a DIFFERENT venue
        # buy's notional is ADDED to the caller's reserve instead of replacing
        # it (``max`` under-reserved two disjoint $400 buys as $400, not $800).
        # Read AFTER the symbol loop on purpose: an ambiguous buy's ids are in
        # the map even though it never reached ``entries`` (SPEC-W2-05 I1).
        reserved_buy_order_ids: set[str] = set()
        tracked_buys = getattr(self.portfolio_manager, "_pending_buy_notional", None)
        if isinstance(tracked_buys, dict):
            reserved_buy_order_ids.update(str(key) for key in tracked_buys)
        for intent in entries:
            for attribute in ("client_order_id", "broker_order_id"):
                value = getattr(intent, attribute, None)
                if value is not None and str(value).strip():
                    reserved_buy_order_ids.add(str(value).strip())

        execution = execute_sweep_after_entries(
            broker=self.broker,
            now=now,
            submit=self.portfolio_manager.submit_order_intent,
            equity=getattr(snapshot, "equity", None),
            positions=getattr(snapshot, "positions", None),
            open_order_notional=reserve,
            reserved_buy_order_ids=reserved_buy_order_ids,
            # SPEC-W7-01 item 4: a real session verdict from the broker clock +
            # XNYS calendar. ``None`` here made the planner guess session hours;
            # the sweep planner also re-checks the calendar internally.
            market_open=self._equity_market_open(now),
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
        # SPEC-W7-01 item 10 / reviewer B3: feed the durable rolling equity
        # history and publish the trailing 7-day loss. ``None`` (invalid
        # equity / corrupt history) is deliberate: the offensive ladder fails
        # closed to FREEZE_NEW_ENTRIES instead of assuming a calm week.
        trailing_7d = self._trailing_7d_loss_pct(equity, now)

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
            trailing_7d_loss_pct=trailing_7d,
        )

    def _trailing_7d_loss_pct(
        self, equity: float, now: datetime
    ) -> float | None:
        """Record this tick's equity and return the trailing 7-day loss.

        The risk machine owns the durable history (``risk_state.json``); the
        executor is only the writer. Any failure to record/read it returns
        ``None`` -- never ``0.0`` -- so an offensive ladder fails closed.
        """
        machine = self.risk_machine
        record = getattr(machine, "record_equity_snapshot", None)
        compute = getattr(machine, "compute_trailing_7d_loss_pct", None)
        if not callable(record) or not callable(compute):
            return None
        try:
            record(equity, now=now)
            value = compute(equity, now=now)
        except Exception as exc:  # noqa: BLE001 -- unknown metric, never 0.0
            print(
                f"[executor] WARNING: trailing 7d loss unavailable ({exc}); "
                "treating it as unknown."
            )
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not math.isfinite(float(value)):
            return None
        return float(value)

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

    #: Sources that are MACRO/alt-data, never an equity price feed.
    _NON_EQUITY_SOURCES = frozenset(
        {"fred", "bls", "sec", "edgar", "gdelt", "gpr", "intel", "treasury", "macro"}
    )

    def _asset_class_for_record(self, record: object) -> str:
        """Classify a PIT record as ``equity`` / ``crypto`` / ``other``.

        The split exists because one fresh crypto tick or FRED print used to
        mask a stale equity book: the old executor took ``max()`` across the
        whole store (SPEC-W7-01 item 4).
        """
        source = str(getattr(record, "source", "") or "").strip().lower()
        entity = str(getattr(record, "entity_id", "") or "")
        if source in self._NON_EQUITY_SOURCES:
            return "other"
        if "/" in entity:
            return "crypto"
        return "equity"

    def _latest_timestamps_by_class(self, now: datetime) -> dict[str, datetime]:
        """Newest eligible ``available_at`` per asset class (future data ignored)."""
        now_utc = self._to_utc(now)
        latest: dict[str, datetime] = {}
        records = getattr(self.feature_store, "_by_key", None)
        if isinstance(records, dict):
            for record in records.values():
                available_at = self._coerce_timestamp(
                    getattr(record, "available_at", None)
                )
                if available_at is None or available_at > now_utc:
                    continue
                klass = self._asset_class_for_record(record)
                if klass not in latest or available_at > latest[klass]:
                    latest[klass] = available_at
        news = getattr(self.feature_store, "_news", None)
        if isinstance(news, dict):
            for event in news.values():
                available_at = self._coerce_timestamp(
                    getattr(event, "available_at", None)
                )
                if available_at is None or available_at > now_utc:
                    continue
                if "equity" not in latest or available_at > latest["equity"]:
                    latest["equity"] = available_at
        return latest

    def _broker_equity_market_open(self, now: datetime) -> bool | None:
        """Broker clock verdict, or None when the broker cannot say."""
        fn = getattr(self.broker, "get_equity_market_open", None)
        if not callable(fn):
            return None
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001 -- clock failure -> calendar
            print(f"[executor] broker market clock failed ({exc}); using XNYS calendar.")
            return None
        return value if isinstance(value, bool) else None

    def _equity_market_open(self, now: datetime) -> bool:
        """Equity regular-session status from broker clock + XNYS calendar.

        SPEC-W7-01 item 4: callers must never pass ``market_open=None`` and let
        a downstream planner guess. The broker clock wins when it is readable;
        otherwise the dependency-free XNYS calendar (holidays + half-days) is
        authoritative. An unreadable calendar fails CLOSED to ``False`` (the
        caller then holds/anchors to the prior close).
        """
        clock = self._broker_equity_market_open(now)
        if clock is not None:
            return clock
        try:
            from src.treasury_sweep import is_equity_market_open

            return bool(is_equity_market_open(self._to_utc(now)))
        except Exception as exc:  # noqa: BLE001 -- fail closed, never guess
            print(f"[executor] XNYS calendar unavailable ({exc}); treating closed.")
            return False

    def _prior_regular_session_close(self, now: datetime) -> datetime | None:
        """The most recent XNYS regular-session close at/before ``now``."""
        try:
            from src.treasury_sweep import MARKET_TIMEZONE, market_session
        except Exception:  # noqa: BLE001
            return None
        now_utc = self._to_utc(now)
        instant = now_utc.astimezone(MARKET_TIMEZONE)
        for offset in range(0, 15):
            day = instant.date() - timedelta(days=offset)
            session = market_session(day)
            if session is None:
                continue
            close = datetime.combine(
                day, session[1], tzinfo=MARKET_TIMEZONE
            ).astimezone(timezone.utc)
            if close <= now_utc:
                return close
        return None

    def _data_staleness_seconds(self, snapshot, now: datetime) -> int:
        """Staleness of the market data that drives NEW EQUITY ENTRIES.

        SPEC-W7-01 item 4, corrected by reviewer B1: this metric is EQUITY-bar
        anchored and must never be inflated by slower-cycle evidence.

        * ONLY the equity class defines this metric. An allocation older than
          ``ALLOCATION_STALE_SECONDS`` has its own dedicated 26h gate; aging it
          here would freeze entries after 45 minutes (3x the data bound) even
          though every price the executor acts on is fresh.
        * FRED/macro/intel records are inputs to the slow research cycle. They
          are never actionable prices, so a lagging CPI print must not freeze
          live equity entries.
        * Crypto bar age is included ONLY when spot crypto execution is armed
          (otherwise those bars cannot produce an order at all). It is still
          combined with -- never substituted for -- the equity age, so a fresh
          crypto tick can never mask a stale equity book.
        * Outside the XNYS regular session, equity age is anchored to the prior
          session close, so an overnight/weekend/holiday gap is not "stale"
          merely because wall-clock time passed while the exchange was shut.
        * Missing/only-future equity data fails CLOSED.
        """
        now_utc = self._to_utc(now)
        latest = self._latest_timestamps_by_class(now)

        equity_bar_ts = latest.get("equity")
        if equity_bar_ts is None:
            # No equity bar at all is not "fresh"; it is stale. The allocation
            # timestamp is deliberately NOT a substitute (reviewer B1).
            return int(config.MAX_DATA_STALENESS_SECONDS) + 1

        if self._equity_market_open(now_utc):
            equity_reference = now_utc
        else:
            # Anchor to the prior close; if the calendar itself is unreadable,
            # fall back to wall clock (stale-ish, never falsely fresh).
            equity_reference = self._prior_regular_session_close(now_utc) or now_utc
        ages = [max(0.0, (equity_reference - equity_bar_ts).total_seconds())]

        if bool(getattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False)):
            crypto_ts = latest.get("crypto")
            if crypto_ts is not None:
                ages.append(max(0.0, (now_utc - crypto_ts).total_seconds()))

        return int(max(ages))

    def _latest_feature_store_timestamp(self, now: datetime) -> datetime | None:
        """Newest eligible timestamp across ALL classes (legacy telemetry hook)."""
        latest = self._latest_timestamps_by_class(now)
        return max(latest.values()) if latest else None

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

    def _maybe_hot_reload_universe(self, *, equity: float | None = None) -> bool:
        """Hot-reload ``active_universe.json`` when it changed (T3.3).

        Detects ``(mtime_ns, size)`` change, resolves the new universe,
        updates ``strategist.config.core_universe``, invalidates the cached
        allocation, and updates ``risk_machine.limits`` live via
        ``resolve_effective_slots`` + ``RiskLimits.from_policy``. Never
        mutates a frozen ``StrategistConfig``/``RiskPolicy`` in place:
        uses ``dataclasses.replace``. ``live_equity`` comes ONLY from real
        equity (``equity`` arg or ``broker.get_equity()``), never from
        ``VIRTUAL_EQUITY_USD``. Fail-conservative on corrupt/invalid file:
        the stamp is consumed so a broken file is not retried endlessly,
        the previous universe and limits stay untouched, and ``False``
        is returned.
        """
        if not self.enable_universe_hot_reload:
            return False
        try:
            import dataclasses
            import os

            injected_path = getattr(self, "universe_path", None)
            path = (
                str(injected_path).strip()
                if injected_path
                else os.environ.get("FINANCEBOT_UNIVERSE_FILE", "").strip()
                or str(getattr(config, "ACTIVE_UNIVERSE_PATH", "active_universe.json"))
            )
            if not path or not os.path.exists(path):
                return False
            st = os.stat(path)
            stamp = (int(st.st_mtime_ns), int(st.st_size))
            if (
                self._active_universe_stamp is not None
                and stamp == self._active_universe_stamp
            ):
                return False
            # Load through the validating file loader (the same loader
            # ``resolve_live_universe()`` delegates to when the file is
            # present) using the explicit path so an injected
            # ``universe_path`` is honored. Corrupt/invalid files raise
            # ``UniverseError`` here rather than silently falling back.
            from src.universe import UniverseError, load_active_universe

            try:
                symbols = list(load_active_universe(path))
            except UniverseError as exc:
                self._active_universe_stamp = stamp
                print(
                    f"[universe] WARNING: hot-reload rejected ({exc}); "
                    "keeping previous universe and limits."
                )
                return False
            if not symbols:
                self._active_universe_stamp = stamp
                print(
                    "[universe] WARNING: hot-reload rejected (empty universe); "
                    "keeping previous universe and limits."
                )
                return False
            new_symbols = tuple(symbols)
            strat_cfg = getattr(self.strategist, "config", None)
            if strat_cfg is not None:
                if dataclasses.is_dataclass(strat_cfg):
                    try:
                        self.strategist.config = dataclasses.replace(
                            strat_cfg, core_universe=new_symbols
                        )
                    except Exception:  # noqa: BLE001 -- keep previous config
                        pass
                else:
                    try:
                        strat_cfg.core_universe = new_symbols  # type: ignore[misc]
                    except Exception:  # noqa: BLE001
                        pass
            self._allocation = None
            new_slots = len(new_symbols)
            if self._risk_policy is not None:
                try:
                    from src.guardrails import RiskLimits, resolve_effective_slots

                    new_slots = resolve_effective_slots(
                        self._risk_policy, len(new_symbols)
                    )
                    if dataclasses.is_dataclass(self._risk_policy) and int(
                        getattr(self._risk_policy, "max_open_positions", -1)
                    ) != int(new_slots):
                        try:
                            self._risk_policy = dataclasses.replace(
                                self._risk_policy,
                                max_open_positions=int(new_slots),
                            )
                        except Exception:  # noqa: BLE001 -- keep previous policy
                            pass
                    live_equity: float | None = None
                    if equity is not None and not isinstance(equity, bool):
                        try:
                            _eq = float(equity)
                            if _eq > 0 and math.isfinite(_eq):
                                live_equity = _eq
                        except (TypeError, ValueError):
                            live_equity = None
                    if live_equity is None:
                        try:
                            _broker_eq = self.broker.get_equity()
                        except Exception:  # noqa: BLE001
                            _broker_eq = None
                        if _broker_eq is not None and not isinstance(_broker_eq, bool):
                            try:
                                _b = float(_broker_eq)
                                if _b > 0 and math.isfinite(_b):
                                    live_equity = _b
                            except (TypeError, ValueError):
                                live_equity = None
                    new_limits = RiskLimits.from_policy(
                        self._risk_policy,
                        equity=live_equity,
                        universe_size=len(new_symbols),
                    )
                    try:
                        self.risk_machine.limits = new_limits  # type: ignore[attr-defined]
                    except Exception:  # noqa: BLE001 -- keep existing limits
                        pass
                except Exception as exc:  # noqa: BLE001 -- keep existing limits
                    print(f"[universe] WARNING: could not rebuild risk limits after hot-reload: {exc}")
            print(
                f"[universe] REFRESHED -> {len(new_symbols)} targets "
                f"(slots={new_slots})"
            )
            self._active_universe_stamp = stamp
            return True
        except Exception:  # noqa: BLE001 -- fail-conservative, keep old universe
            return False

    def _evaluate_live_catalysts(
        self, allocation: AllocationMatrix, *, snapshot: object, now: datetime
    ) -> AllocationMatrix:
        """Live catalyst scan -> merge into the pass allocation (T3.3).

        Calls the REAL ``CatalystScanner.scan`` / 
        ``InterdayStrategist.allocate_offensive_catalysts`` signatures,
        returns the merged ``AllocationMatrix`` (or the input allocation
        unchanged when there is nothing to merge), and records catalyst
        metadata for allocated candidates. Never breaks the pass; never
        fabricates prices/timestamps. ``RiskLimits`` are never mutated.
        """
        if self.catalyst_scanner is None or allocation is None:
            return allocation
        try:
            if self.catalyst_input_provider is not None:
                provider = self.catalyst_input_provider
                try:
                    import inspect as _inspect

                    _params = _inspect.signature(provider).parameters
                    _accepts_now = "now" in _params or any(
                        p.kind == _inspect.Parameter.VAR_KEYWORD
                        for p in _params.values()
                    )
                    _accepts_snapshot = "snapshot" in _params or any(
                        p.kind == _inspect.Parameter.VAR_KEYWORD
                        for p in _params.values()
                    )
                    if _accepts_now or _accepts_snapshot:
                        _kwargs: dict[str, object] = {}
                        if _accepts_now and "now" in _params:
                            _kwargs["now"] = now
                        elif _accepts_now:
                            _kwargs["now"] = now
                        if _accepts_snapshot and "snapshot" in _params:
                            _kwargs["snapshot"] = snapshot
                        elif _accepts_snapshot:
                            _kwargs["snapshot"] = snapshot
                        inputs = provider(**_kwargs)  # type: ignore[operator]
                    else:
                        inputs = provider()  # type: ignore[operator]
                except (TypeError, ValueError):
                    try:
                        inputs = provider(now=now, snapshot=snapshot)  # type: ignore[operator]
                    except TypeError:
                        inputs = provider()  # type: ignore[operator]
            else:
                inputs = self._read_catalyst_inputs(now=now, snapshot=snapshot)
            if not isinstance(inputs, dict):
                return allocation
            scan_fn = getattr(self.catalyst_scanner, "scan", None)
            if not callable(scan_fn):
                return allocation
            candidates = scan_fn(
                decision_time=now,
                form4_payloads=inputs.get("form4_payloads", ()),
                pead_payloads=inputs.get("pead_payloads", ()),
                material_8k_payloads=inputs.get("material_8k_payloads", ()),
                universe_snapshots=inputs.get("universe_snapshots"),
            )
            candidates = tuple(candidates or ())
            if not candidates:
                return allocation
            # Real equity ONLY (snapshot equity or broker equity); never
            # fabricate from VIRTUAL_EQUITY_USD. Honor Option 2A effective
            # equity sizing.
            live_equity: float | None = None
            _eq_raw = getattr(snapshot, "equity", None)
            if _eq_raw is not None and not isinstance(_eq_raw, bool):
                try:
                    _eq = float(_eq_raw)
                    if _eq > 0 and math.isfinite(_eq):
                        live_equity = _eq
                except (TypeError, ValueError):
                    live_equity = None
            if live_equity is None:
                try:
                    _broker_eq = self.broker.get_equity()
                except Exception:  # noqa: BLE001
                    _broker_eq = None
                if _broker_eq is not None and not isinstance(_broker_eq, bool):
                    try:
                        _b = float(_broker_eq)
                        if _b > 0 and math.isfinite(_b):
                            live_equity = _b
                    except (TypeError, ValueError):
                        live_equity = None
            if live_equity is None or live_equity <= 0:
                return allocation
            try:
                from src.guardrails import resolve_effective_equity

                effective_equity = resolve_effective_equity(
                    self.risk_machine.limits, live_equity
                )
            except Exception:  # noqa: BLE001 -- fall back to real equity
                effective_equity = live_equity
            if effective_equity is None or effective_equity <= 0:
                return allocation
            # Expected returns: prefer allocation rows; fill candidates from
            # their scores (score = insider-cluster ratio) deterministically.
            expected_returns: dict[str, float] = {}
            for _sym, _row in (getattr(allocation, "rows", None) or {}).items():
                _er = getattr(_row, "expected_return", None)
                if _er is not None and not isinstance(_er, bool):
                    try:
                        _er_f = float(_er)
                        if math.isfinite(_er_f):
                            expected_returns[str(_sym).strip().upper()] = _er_f
                    except (TypeError, ValueError):
                        continue
            for _cand in candidates:
                _sym = str(getattr(_cand, "symbol", "") or "").strip().upper()
                if not _sym or _sym in expected_returns:
                    continue
                try:
                    _score = float(getattr(_cand, "score", 0.0) or 0.0)
                except (TypeError, ValueError):
                    _score = 0.0
                # Map the catalyst score to a positive horizon expected
                # return: ratio-like scores (insider dollars / mcap) are
                # small fractions; scale deterministically and floor so the
                # allocator's edge-aware sizing sees a positive signal.
                expected_returns[_sym] = max(0.01, min(0.50, _score))
            # Annualized covariance: provider-supplied override wins;
            # otherwise estimate from the feature store's return panel.
            covariance = inputs.get("covariance")
            if covariance is None or (hasattr(covariance, "empty") and covariance.empty):  # type: ignore[attr-defined]
                try:
                    _symbols: list[str] = []
                    for _cand in candidates:
                        _sym = str(getattr(_cand, "symbol", "") or "").strip().upper()
                        if _sym and _sym not in _symbols:
                            _symbols.append(_sym)
                    _panel = self.feature_store.return_panel(
                        universe=_symbols, as_of=now, lookback_days=400
                    )
                    _est = getattr(self.strategist, "estimate_covariance", None)
                    if callable(_est) and _panel is not None and not _panel.empty:
                        covariance = _est(
                            _panel,
                            halflife_days=int(
                                getattr(
                                    getattr(self.strategist, "config", None),
                                    "covariance_halflife_days",
                                    63,
                                )
                            ),
                            shrinkage=float(
                                getattr(
                                    getattr(self.strategist, "config", None),
                                    "covariance_shrinkage",
                                    0.1,
                                )
                            ),
                        )
                except Exception:  # noqa: BLE001 -- fall through to no-merge
                    covariance = None
            alloc_fn = getattr(
                self.strategist, "allocate_offensive_catalysts", None
            )
            if not callable(alloc_fn):
                return allocation
            cat_alloc = alloc_fn(
                equity=effective_equity,
                candidates=candidates,
                expected_returns=expected_returns,
                covariance=covariance,
                as_of=now,
            )
            weights = dict(getattr(cat_alloc, "catalyst_weights", None) or {})
            if not weights:
                return allocation
            # Merge non-zero catalyst weights into a FRESH AllocationMatrix.
            from src.strategist import TargetAllocation

            _limits = getattr(self.risk_machine, "limits", None)
            max_gross = float(getattr(_limits, "max_gross_exposure", 1.0) or 1.0)
            max_symbol_cap = float(
                getattr(_limits, "max_symbol_weight", 0.25) or 0.25
            )
            _by_symbol = {
                str(k).strip().upper(): v for k, v in weights.items()
            }
            merged_rows: dict[str, object] = dict(allocation.rows)
            # Map candidate by symbol for hold/metadata.
            _cand_by_sym: dict[str, object] = {}
            for _cand in candidates:
                _sym = str(getattr(_cand, "symbol", "") or "").strip().upper()
                if _sym and _sym not in _cand_by_sym:
                    _cand_by_sym[_sym] = _cand
            # Prior gross to keep the merged book within max_gross_exposure.
            prior_gross = sum(
                abs(float(getattr(_r, "target_weight", 0.0) or 0.0))
                for _r in merged_rows.values()
            )
            # Apply catalyst weights, trimming deterministically if the
            # merged gross would exceed max_gross_exposure.
            ordered_cats = sorted(_by_symbol.items())
            room = max(0.0, max_gross - prior_gross)
            cat_total = sum(abs(v) for _, v in ordered_cats)
            scale = 1.0
            if cat_total > room and cat_total > 0:
                scale = room / cat_total
            for _sym, _w in ordered_cats:
                if _w == 0.0:
                    continue
                scaled = _w * scale
                if scaled == 0.0:
                    continue
                cand = _cand_by_sym.get(_sym)
                hold_days_max = int(getattr(cand, "hold_days_max", 60) or 60)
                slot_er = expected_returns.get(_sym)
                merged_rows[_sym] = TargetAllocation(
                    symbol=_sym,
                    target_weight=float(scaled),
                    min_weight=0.0,
                    max_weight=min(max_symbol_cap, max(float(scaled), float(scaled) * 1.001 if scaled > 0 else float(scaled))),
                    direction_bias="long",
                    volatility_ceiling=float(
                        getattr(
                            merged_rows.get(_sym),
                            "volatility_ceiling",
                            float(getattr(_limits, "max_symbol_weight", 0.25) or 0.25),
                        )
                        or 0.25
                    ),
                    rebalance_priority=float(getattr(cand, "score", 0.0) or 0.0) if cand is not None else 0.0,
                    horizon_days=max(1, hold_days_max),
                    as_of=now,
                    expected_return=float(slot_er) if slot_er is not None else None,
                )
                # Record catalyst metadata (real entry price only).
                meta: dict[str, object] = {
                    "entry_time": now,
                    "peak_price": None,
                    "hold_days_max": hold_days_max,
                    "trailing_stop_atr_mult": float(
                        getattr(cand, "trailing_stop_atr_mult", 2.5) or 2.5
                    )
                    if cand is not None
                    else 2.5,
                }
                # Entry price: candidate metadata close / payload price /
                # universe snapshot price -- never fabricated.
                entry_price = None
                if cand is not None:
                    _meta = getattr(cand, "metadata", None) or {}
                    if isinstance(_meta, dict):
                        for _k in ("close", "price", "entry_price"):
                            _raw = _meta.get(_k)
                            if _raw is not None and not isinstance(_raw, bool):
                                try:
                                    _v = float(_raw)
                                    if _v > 0 and math.isfinite(_v):
                                        entry_price = _v
                                        break
                                except (TypeError, ValueError):
                                    continue
                if entry_price is None:
                    try:
                        _intraday = self.feature_store.build_intraday_snapshot(
                            symbols=[_sym],
                            as_of=now,
                            lookback_minutes=getattr(config, "INTRADAY_LOOKBACK_MINUTES", 120),
                        )
                        if _sym in _intraday.frame.index:
                            _lp = _intraday.frame.loc[_sym].get("last_price", None)
                            if _lp is not None and not isinstance(_lp, bool):
                                _v = float(_lp)
                                if _v > 0 and math.isfinite(_v):
                                    entry_price = _v
                    except Exception:  # noqa: BLE001 -- no price, no metadata
                        entry_price = None
                if entry_price is not None:
                    meta["entry_price"] = entry_price
                    meta["peak_price"] = entry_price
                # ATR from provider inputs or candidate metadata if present.
                _atr = inputs.get("atr_14")
                if isinstance(_atr, dict) and _sym in _atr:
                    _raw = _atr[_sym]
                    if _raw is not None and not isinstance(_raw, bool):
                        try:
                            _v = float(_raw)
                            if _v > 0 and math.isfinite(_v):
                                meta["atr_14"] = _v
                        except (TypeError, ValueError):
                            pass
                if cand is not None:
                    _cmeta = getattr(cand, "metadata", None) or {}
                    if isinstance(_cmeta, dict):
                        for _k in ("atr_14", "atr"):
                            if _k in _cmeta and meta.get("atr_14") is None:
                                _raw = _cmeta[_k]
                                if _raw is not None and not isinstance(_raw, bool):
                                    try:
                                        _v = float(_raw)
                                        if _v > 0 and math.isfinite(_v):
                                            meta["atr_14"] = _v
                                    except (TypeError, ValueError):
                                        pass
                        if "thesis_integrity" in _cmeta:
                            meta["thesis_integrity"] = _cmeta["thesis_integrity"]
                if inputs.get("thesis_integrity") is not None:
                    meta["thesis_integrity"] = inputs["thesis_integrity"]
                if _sym not in self._active_catalyst_meta:
                    self._active_catalyst_meta[_sym] = meta
                else:
                    existing = self._active_catalyst_meta[_sym]
                    # Preserve the exit ladder: never overwrite entry_time,
                    # entry_price, peak_price, hold_days_max, or
                    # trailing_stop_atr_mult on a recurring candidate.
                    _new_atr = meta.get("atr_14")
                    if _new_atr is not None and not isinstance(_new_atr, bool):
                        try:
                            _v = float(_new_atr)
                            if _v > 0 and math.isfinite(_v):
                                existing["atr_14"] = _v
                        except (TypeError, ValueError):
                            pass
                    if "thesis_integrity" in meta:
                        existing["thesis_integrity"] = meta["thesis_integrity"]
            from src.strategist import AllocationMatrix as _AM

            return _AM(
                as_of=allocation.as_of,
                rows=merged_rows,
                covariance_version=allocation.covariance_version,
                feature_snapshot_id=allocation.feature_snapshot_id,
                regime=allocation.regime,
                diagnostics=dict(allocation.diagnostics or {}),
            )
        except Exception as exc:  # noqa: BLE001 -- catalysts never break the pass
            print(f"[executor] WARNING: live catalyst evaluation failed: {type(exc).__name__}: {exc}")
            return allocation

    def _read_catalyst_inputs(self, *, now: datetime | None = None, snapshot: object = None) -> dict:
        """Read live PIT catalyst evidence strictly read-only (T3.3).

        Reads the intel store via a read-only SQLite connection
        (``?mode=ro``) over the real ``events`` schema and the digest
        briefs file (both the ``{"briefs": [...]}`` dict format written by
        ``ops/intel_collector.py`` and the legacy list format), then builds
        real Form 4 / PEAD / material 8-K scan payloads and real universe
        snapshots from observed data only. Missing or non-finite fields are
        omitted so ``CatalystUniverseFilter.evaluate()`` fails closed per
        symbol -- never fabricated prices/timestamps.
        """
        out: dict = {
            "form4_payloads": (),
            "pead_payloads": (),
            "material_8k_payloads": (),
            "universe_snapshots": None,
            "signals": [],
            "briefs": [],
        }
        try:
            import json
            import sqlite3
            from pathlib import Path as _Path

            def _finite(value: object, *, positive: bool = False, nonnegative: bool = False) -> float | None:
                if value is None or isinstance(value, bool) or isinstance(value, str):
                    return None
                try:
                    number = float(value)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    return None
                if not math.isfinite(number):
                    return None
                if positive and number <= 0.0:
                    return None
                if nonnegative and number < 0.0:
                    return None
                return number

            def _parse_dt(value: object) -> datetime | None:
                if isinstance(value, datetime):
                    if value.tzinfo is None or value.utcoffset() is None:
                        return None
                    return value.astimezone(timezone.utc)
                if isinstance(value, str):
                    text = value.strip()
                    if not text:
                        return None
                    if text.endswith("Z"):
                        text = text[:-1] + "+00:00"
                    try:
                        parsed = datetime.fromisoformat(text)
                    except ValueError:
                        return None
                    if parsed.tzinfo is None or parsed.utcoffset() is None:
                        return None
                    return parsed.astimezone(timezone.utc)
                return None

            def _parse_items(raw_dict: dict) -> tuple[str, ...]:
                for key in ("items", "item", "itemCodes", "item_codes", "8k_items", "eight_k_items"):
                    if key in raw_dict and raw_dict.get(key) is not None:
                        value = raw_dict.get(key)
                        if isinstance(value, (list, tuple, set, frozenset)):
                            return tuple(str(item).strip() for item in value if item is not None and str(item).strip())
                        if isinstance(value, str):
                            if "," in value:
                                return tuple(part.strip() for part in value.split(",") if part.strip())
                            return (value.strip(),) if value.strip() else ()
                        if isinstance(value, bool):
                            return ()
                        text = str(value).strip()
                        return (text,) if text else ()
                return ()

            def _ticker_from_entity(entity: str) -> str | None:
                text = str(entity or "").strip()
                if not text:
                    return None
                if ":" in text:
                    text = text.rsplit(":", 1)[-1].strip()
                return text.upper() if text else None

            effective_now: datetime | None = None
            if now is not None:
                if isinstance(now, datetime):
                    effective_now = self._to_utc(now)
                else:
                    effective_now = _parse_dt(now)

            # Digest briefs indexed by event_id.
            briefs_by_event_id: dict[str, object] = {}
            briefs_path = _Path(getattr(self, "_digest_briefs_path", "models/intel_digest_briefs.json") or "models/intel_digest_briefs.json")
            if briefs_path.exists() and briefs_path.stat().st_size > 0:
                try:
                    _briefs_raw = json.loads(briefs_path.read_text(encoding="utf-8"))
                    if isinstance(_briefs_raw, dict):
                        loaded = _briefs_raw.get("briefs") if isinstance(_briefs_raw.get("briefs"), list) else []
                    elif isinstance(_briefs_raw, list):
                        loaded = _briefs_raw
                    else:
                        loaded = []
                    out["briefs"] = list(loaded)[:20]
                    for _brief in loaded:
                        if isinstance(_brief, dict) and _brief.get("event_id"):
                            briefs_by_event_id[str(_brief["event_id"])] = _brief
                except Exception:  # noqa: BLE001
                    pass

            # Real SEC market caps written by ops/intel_collector.py (read-only).
            sec_market_caps: dict[str, dict] = {}
            _caps_path = _Path(getattr(self, "_sec_market_caps_path", "models/sec_market_caps.json") or "models/sec_market_caps.json")
            if _caps_path.exists() and _caps_path.stat().st_size > 0:
                try:
                    _caps_raw = json.loads(_caps_path.read_text(encoding="utf-8"))
                    if isinstance(_caps_raw, dict):
                        for _k, _v in _caps_raw.items():
                            if isinstance(_v, dict):
                                sec_market_caps[str(_k).strip().upper()] = _v
                except Exception:  # noqa: BLE001
                    sec_market_caps = {}

            rows_by_symbol: dict[str, list[dict]] = {}
            filings_by_symbol: dict[str, list[dict]] = {}

            db = _Path(getattr(self, "_intel_db_path", "models/intel_store.db") or "models/intel_store.db")
            fetched: list[tuple] = []
            if db.exists() and db.stat().st_size > 0:
                con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                try:
                    _event_columns: list[str] = []
                    try:
                        _event_columns = [
                            str(_col[1])
                            for _col in con.execute("PRAGMA table_info(events)").fetchall()
                        ]
                    except sqlite3.Error:
                        _event_columns = []
                    _has_url = "url" in _event_columns
                    _select_cols = (
                        "event_id, source, event_time, available_at, entity_ids, title, body, raw, url"
                        if _has_url
                        else "event_id, source, event_time, available_at, entity_ids, title, body, raw"
                    )
                    if effective_now is not None:
                        cur = con.execute(
                            f"SELECT {_select_cols} "
                            "FROM events WHERE available_at <= ? ORDER BY available_at DESC LIMIT 200",
                            (effective_now.isoformat(timespec="microseconds"),),
                        )
                    else:
                        cur = con.execute(
                            f"SELECT {_select_cols} "
                            "FROM events ORDER BY available_at DESC LIMIT 200"
                        )
                    fetched = list(cur.fetchall())
                except sqlite3.Error:
                    fetched = []
                finally:
                    con.close()
            for _fetched_row in fetched:
                event_id = _fetched_row[0]
                source = _fetched_row[1]
                event_time = _fetched_row[2]
                available_at = _fetched_row[3]
                entity_ids = _fetched_row[4]
                title = _fetched_row[5]
                body = _fetched_row[6]
                raw_text = _fetched_row[7]
                url_value = _fetched_row[8] if len(_fetched_row) > 8 else None
                avail_dt = _parse_dt(available_at)
                if effective_now is not None and (avail_dt is None or avail_dt > effective_now):
                    continue
                out["signals"].append(
                    {
                        "event_id": event_id,
                        "source": source,
                        "event_time": event_time,
                        "available_at": available_at,
                        "title": title,
                        "body": body,
                        "entity_ids": entity_ids,
                    }
                )
                if source not in ("sec_form4", "sec_8k"):
                    continue
                # Parse entity_ids JSON (["equity:US:SYM", ...] -> "SYM").
                parsed_entities: list[str] = []
                if isinstance(entity_ids, str):
                    try:
                        decoded = json.loads(entity_ids)
                        if isinstance(decoded, (list, tuple)):
                            parsed_entities = [str(item) for item in decoded]
                    except Exception:  # noqa: BLE001
                        parsed_entities = []
                elif isinstance(entity_ids, (list, tuple)):
                    parsed_entities = [str(item) for item in entity_ids]
                # Parse raw JSON dict.
                raw_dict: dict = {}
                if isinstance(raw_text, dict):
                    raw_dict = dict(raw_text)
                elif isinstance(raw_text, str) and raw_text.strip():
                    try:
                        decoded_raw = json.loads(raw_text)
                        if isinstance(decoded_raw, dict):
                            raw_dict = dict(decoded_raw)
                    except Exception:  # noqa: BLE001
                        raw_dict = {}
                symbols: list[str] = []
                for _entity in parsed_entities:
                    _sym = _ticker_from_entity(_entity)
                    if _sym and _sym not in symbols:
                        symbols.append(_sym)
                if not symbols:
                    for _key in ("symbol", "ticker", "entity_id"):
                        _fallback = raw_dict.get(_key)
                        if isinstance(_fallback, str) and _fallback.strip():
                            _sym = _ticker_from_entity(_fallback)
                            if _sym:
                                symbols = [_sym]
                            break
                if not symbols:
                    continue
                items = _parse_items(raw_dict) if source == "sec_8k" else ()
                filing_dict: dict | None = None
                if source == "sec_8k":
                    filing_dict = {"available_at": available_at, "items": list(items), "event_id": event_id}
                    for _extra in (
                        "accession",
                        "accession_number",
                        "accessionNumber",
                        "form",
                        "pead_gap_z",
                        "gap_z",
                        "gap_sigma",
                        "gap_std",
                        "gap_history",
                        "prior_gaps",
                        "gap_volatility",
                    ):
                        if _extra in raw_dict:
                            filing_dict[_extra] = raw_dict[_extra]
                for _sym in symbols:
                    rows_by_symbol.setdefault(_sym, []).append(
                        {
                            "event_id": event_id,
                            "source": source,
                            "available_at": available_at,
                            "available_dt": avail_dt,
                            "event_time": event_time,
                            "title": title,
                            "body": body,
                            "url": url_value,
                            "items": items,
                            "raw": raw_dict,
                            "filing": filing_dict,
                        }
                    )
                    if filing_dict is not None:
                        filings_by_symbol.setdefault(_sym, []).append(filing_dict)

            candidate_symbols = sorted(rows_by_symbol.keys())
            as_of_for_store = effective_now or datetime.now(timezone.utc)

            # Real intraday price / spread from the feature store.
            intraday_price: dict[str, float] = {}
            intraday_spread: dict[str, float] = {}
            if candidate_symbols:
                try:
                    _snap_obj = self.feature_store.build_intraday_snapshot(
                        symbols=candidate_symbols,
                        as_of=as_of_for_store,
                        lookback_minutes=int(getattr(config, "INTRADAY_LOOKBACK_MINUTES", 120) or 120),
                    )
                    _frame = getattr(_snap_obj, "frame", None)
                    if _frame is not None and hasattr(_frame, "index"):
                        for _sym in candidate_symbols:
                            if _sym not in _frame.index:
                                continue
                            _row = _frame.loc[_sym]
                            if hasattr(_row, "get"):
                                _lp = _finite(_row.get("last_price", None), positive=True)
                                if _lp is not None:
                                    intraday_price[_sym] = _lp
                                _sp = _finite(_row.get("spread_bps", None), nonnegative=True)
                                if _sp is not None:
                                    intraday_spread[_sym] = _sp
                except Exception:  # noqa: BLE001 -- no intraday data: fall back to raw/close_panel
                    pass

            # Real daily closes from the feature store (long or wide panel).
            closes_by_symbol: dict[str, list[float]] = {}
            if candidate_symbols:
                try:
                    _panel = self.feature_store.close_panel(universe=candidate_symbols, end=as_of_for_store, lookback_days=400)
                    if _panel is not None and hasattr(_panel, "empty") and not _panel.empty:
                        _cols_raw = getattr(_panel, "columns", [])
                        _columns = list(_cols_raw) if _cols_raw is not None else []
                        if "symbol" in _columns and "close" in _columns:
                            try:
                                _panel_sorted = _panel.sort_values(["symbol", "timestamp"]) if "timestamp" in _columns else _panel
                            except Exception:  # noqa: BLE001
                                _panel_sorted = _panel
                            for _sym in candidate_symbols:
                                _sub = _panel_sorted[_panel_sorted["symbol"] == _sym]
                                _vals: list[float] = []
                                for _v in _sub["close"].tolist():
                                    _f = _finite(_v, positive=True)
                                    if _f is not None:
                                        _vals.append(_f)
                                if _vals:
                                    closes_by_symbol[_sym] = _vals
                        else:
                            for _sym in candidate_symbols:
                                if _sym in _columns:
                                    _vals = []
                                    for _v in _panel[_sym].tolist():
                                        _f = _finite(_v, positive=True)
                                        if _f is not None:
                                            _vals.append(_f)
                                    if _vals:
                                        closes_by_symbol[_sym] = _vals
                except Exception:  # noqa: BLE001 -- no close panel: fall back to raw
                    pass

            # Real universe snapshots per candidate symbol (observed fields only).
            universe_snapshots: dict[str, dict] = {}
            for _sym in candidate_symbols:
                _rows = rows_by_symbol.get(_sym, [])
                _snaps: dict[str, object] = {"symbol": _sym}
                _closes = closes_by_symbol.get(_sym) or []
                _price_val: float | None = intraday_price.get(_sym)
                if _price_val is None and _closes:
                    _price_val = _closes[-1]
                if _price_val is None:
                    for _r in _rows:
                        for _k in ("price", "close"):
                            _v = _finite((_r.get("raw") or {}).get(_k), positive=True)
                            if _v is not None:
                                _price_val = _v
                                break
                        if _price_val is not None:
                            break
                if _price_val is not None:
                    _snaps["price"] = _price_val
                _sma_val: float | None = None
                if len(_closes) >= 20:
                    _sma_val = sum(_closes[-20:]) / 20.0
                if _sma_val is None:
                    for _r in _rows:
                        _v = _finite((_r.get("raw") or {}).get("sma_20"), positive=True)
                        if _v is not None:
                            _sma_val = _v
                            break
                if _sma_val is not None:
                    _snaps["sma_20"] = _sma_val
                _adv_val: float | None = None
                for _r in _rows:
                    for _k in ("adv_usd", "avg_dollar_volume_usd"):
                        _v = _finite((_r.get("raw") or {}).get(_k), positive=True)
                        if _v is not None:
                            _adv_val = _v
                            break
                    if _adv_val is not None:
                        break
                if _adv_val is None and len(_closes) >= 20:
                    try:
                        _series_fn = getattr(self.feature_store, "_series", None)
                        if callable(_series_fn):
                            _vol_series = _series_fn(
                                entity_id=_sym,
                                field="volume",
                                as_of=as_of_for_store,
                                lookback=timedelta(days=400),
                                resolution="daily",
                            )
                            _vols: list[float] = []
                            for _v in _vol_series.dropna().tolist():
                                _f = _finite(_v, nonnegative=True)
                                if _f is not None:
                                    _vols.append(_f)
                            if len(_vols) >= 20:
                                _dollar = [c * v for c, v in zip(_closes[-20:], _vols[-20:])]
                                if _dollar:
                                    _adv_val = sum(_dollar) / len(_dollar)
                    except Exception:  # noqa: BLE001 -- no volume series: omit adv (fail closed)
                        pass
                if _adv_val is not None:
                    _snaps["adv_usd"] = _adv_val
                _spread_val: float | None = intraday_spread.get(_sym)
                if _spread_val is None:
                    for _r in _rows:
                        for _k in ("quoted_spread_bps", "spread_bps"):
                            _v = _finite((_r.get("raw") or {}).get(_k), nonnegative=True)
                            if _v is not None:
                                _spread_val = _v
                                break
                        if _spread_val is not None:
                            break
                if _spread_val is not None:
                    _snaps["quoted_spread_bps"] = _spread_val
                _mcap_val: float | None = None
                _sec_entry = sec_market_caps.get(_sym) if isinstance(sec_market_caps, dict) else None
                _shares_out: float | None = None
                if isinstance(_sec_entry, dict):
                    _shares_out = _finite(_sec_entry.get("shares_outstanding"), positive=True)
                if _shares_out is not None and _price_val is not None and _price_val > 0:
                    _mcap_val = float(_shares_out * _price_val)
                else:
                    for _r in _rows:
                        for _k in ("market_cap_usd", "market_cap"):
                            _v = _finite((_r.get("raw") or {}).get(_k), positive=True)
                            if _v is not None:
                                _mcap_val = _v
                                break
                        if _mcap_val is not None:
                            break
                    if _mcap_val is None and isinstance(_sec_entry, dict):
                        _mcap_val = _finite(_sec_entry.get("market_cap_usd"), positive=True)
                if _mcap_val is not None:
                    _snaps["market_cap_usd"] = _mcap_val
                universe_snapshots[_sym] = _snaps

            # Real Form 4 payloads (only when purchases are non-empty).
            form4_payloads: list[dict] = []
            for _sym in candidate_symbols:
                _rows = rows_by_symbol.get(_sym, [])
                if not any(_r.get("source") == "sec_form4" for _r in _rows):
                    continue
                _purchases: list[dict] = []
                for _r in _rows:
                    if _r.get("source") != "sec_form4":
                        continue
                    _raw_purchases = (_r.get("raw") or {}).get("purchases")
                    if isinstance(_raw_purchases, (list, tuple)):
                        for _p in _raw_purchases:
                            if isinstance(_p, dict):
                                _purchases.append(dict(_p))
                if not _purchases:
                    continue
                _payload: dict[str, object] = {
                    "symbol": _sym,
                    "purchases": tuple(_purchases),
                    "filings": tuple(filings_by_symbol.get(_sym, [])),
                }
                _snap = universe_snapshots.get(_sym, {})
                if "price" in _snap:
                    _payload["close"] = _snap["price"]
                if "sma_20" in _snap:
                    _payload["sma_20"] = _snap["sma_20"]
                if "market_cap_usd" in _snap:
                    _payload["market_cap_usd"] = _snap["market_cap_usd"]
                form4_payloads.append(_payload)

            # Real PEAD payloads (Item 2.02).
            pead_payloads: list[dict] = []
            material_8k_payloads: list[dict] = []
            s1_active = (
                self.system1_gate is not None
                and bool(getattr(config, "SYSTEM1_ENABLED", False))
                and callable(getattr(self.system1_gate, "evaluate_catalyst", None))
            )

            def _verdict_field(_verdict: object, _field: str, _default: object = None) -> object:
                if isinstance(_verdict, dict):
                    return _verdict.get(_field, _default)
                return getattr(_verdict, _field, _default)

            for _sym in candidate_symbols:
                for _r in rows_by_symbol.get(_sym, []):
                    if _r.get("source") != "sec_8k" or _r.get("filing") is None:
                        continue
                    _items_set = set(_r.get("items") or ())
                    _raw_dict = _r.get("raw") or {}
                    if "2.02" in _items_set:
                        _pead: dict[str, object] = {"symbol": _sym, "filing": _r["filing"]}
                        for _k in ("gap_pct", "rvol", "opening_stabilized", "s1_verdict"):
                            if _k in _raw_dict:
                                _pead[_k] = _raw_dict[_k]
                        if _pead.get("s1_verdict") is None:
                            if s1_active:
                                _source_url_pead = (
                                    _r.get("url")
                                    or _raw_dict.get("url")
                                    or _raw_dict.get("source_url")
                                    or _raw_dict.get("filing_url")
                                    or _raw_dict.get("document_url")
                                )
                                _state_pead: dict[str, object] = {
                                    "symbol": _sym,
                                    "event_id": _r.get("event_id"),
                                    "available_at": _r.get("available_at"),
                                    "items": list(_r.get("items") or ()),
                                }
                                for _state_key, _state_val in (
                                    ("event_time", _r.get("event_time") or _raw_dict.get("event_time")),
                                    ("title", _r.get("title") or _raw_dict.get("title")),
                                    ("body", _r.get("body") or _raw_dict.get("body")),
                                    ("source_url", _source_url_pead),
                                    ("gap_pct", _pead.get("gap_pct")),
                                    ("rvol", _pead.get("rvol")),
                                    ("opening_stabilized", _pead.get("opening_stabilized")),
                                ):
                                    if _state_val is not None:
                                        _state_pead[_state_key] = _state_val
                                try:
                                    _verdict = self.system1_gate.evaluate_catalyst(  # type: ignore[attr-defined]
                                        rubric_id="catalyst_direction",
                                        state=_state_pead,
                                        event_id=_r.get("event_id"),
                                        now=as_of_for_store,
                                    )
                                except Exception as _exc:  # noqa: BLE001 -- fail closed, type only
                                    print(f"[executor] catalyst pead {_sym}: System 1 verdict failed: {type(_exc).__name__}")
                                    _verdict = None
                                if _verdict is not None:
                                    _pead["s1_verdict"] = _verdict
                                    print(
                                        f"[executor] catalyst pead {_sym}: system1 verdict "
                                        f"rubric=catalyst_direction decision={_verdict_field(_verdict, 'decision')} "
                                        f"p_best={float(_verdict_field(_verdict, 'p_best', 0.0) or 0.0):.3f} "
                                        f"reason={_verdict_field(_verdict, 'reason')}"
                                    )
                            else:
                                print(f"[executor] catalyst pead {_sym}: System 1 disabled or unavailable; failing closed")
                        pead_payloads.append(_pead)
                    if _items_set & {"1.01", "2.01", "5.02"}:
                        _digest = briefs_by_event_id.get(str(_r.get("event_id")))
                        if _digest is None:
                            _digest = _raw_dict.get("digest")
                        _material: dict[str, object] = {
                            "symbol": _sym,
                            "filing": _r["filing"],
                            "digest": _digest,
                            "s1_verdict": _raw_dict.get("s1_verdict"),
                        }
                        if _material.get("s1_verdict") is None:
                            _source_url = (
                                _r.get("url")
                                or _raw_dict.get("url")
                                or _raw_dict.get("source_url")
                                or _raw_dict.get("filing_url")
                                or _raw_dict.get("document_url")
                            )
                            _event_time = _r.get("event_time") or _r.get("available_at")
                            if s1_active:
                                _state_material: dict[str, object] = {
                                    "event_id": _r.get("event_id"),
                                    "source_url": _source_url,
                                    "event_time": _event_time,
                                    "available_at": _r.get("available_at"),
                                    "symbol": _sym,
                                    "items": list(_r.get("items") or ()),
                                    "title": _r.get("title") or _raw_dict.get("title"),
                                    "body": _r.get("body") or _raw_dict.get("body"),
                                    "digest": _digest,
                                }
                                try:
                                    _verdict = self.system1_gate.evaluate_catalyst(  # type: ignore[attr-defined]
                                        rubric_id="catalyst_authenticity",
                                        state=_state_material,
                                        event_id=_r.get("event_id"),
                                        now=as_of_for_store,
                                    )
                                except Exception as _exc:  # noqa: BLE001 -- fail closed, type only
                                    print(f"[executor] catalyst material_8k {_sym}: System 1 verdict failed: {type(_exc).__name__}")
                                    _verdict = None
                                if _verdict is not None:
                                    _material["s1_verdict"] = _verdict
                                    print(
                                        f"[executor] catalyst material_8k {_sym}: system1 verdict "
                                        f"rubric=catalyst_authenticity decision={_verdict_field(_verdict, 'decision')} "
                                        f"p_best={float(_verdict_field(_verdict, 'p_best', 0.0) or 0.0):.3f} "
                                        f"reason={_verdict_field(_verdict, 'reason')}"
                                    )
                            else:
                                print(f"[executor] catalyst material_8k {_sym}: System 1 disabled or unavailable; failing closed")
                        material_8k_payloads.append(_material)

            out["form4_payloads"] = tuple(form4_payloads)
            out["pead_payloads"] = tuple(pead_payloads)
            out["material_8k_payloads"] = tuple(material_8k_payloads)
            out["universe_snapshots"] = universe_snapshots or None
        except Exception as exc:  # noqa: BLE001
            print(f"[executor] WARNING: catalyst input read failed: {type(exc).__name__}: {exc}")
        return out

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
        _strat_cfg = getattr(self.strategist, "config", None)
        for sym in getattr(_strat_cfg, "core_universe", ()) or ():
            symbols.add(sym)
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
        (I4) -- except a RISK-MANDATED liquidation, which must reach the broker
        even when the intraday price is stale (it falls back to the position's
        mark/entry price).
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

        # SPEC-W2-04 I4: a FORCED LIQUIDATION is a full reduction to zero. It is
        # decided BEFORE the exposure-direction test, so it can never be
        # classified as an entry (which would run it through the entry gates and
        # could refuse to de-risk into a risk_decision that ordered the exit).
        force_liquidation = bool(getattr(risk_decision, "force_liquidation", False))
        if force_liquidation:
            print(
                f"[executor] {symbol}: force_liquidation -> target weight 0.0 "
                "(reduction, entry gates skipped, SPEC-W2-04 I4)"
            )
            target_weight = 0.0
            min_weight = 0.0
            max_weight = 0.0

        snapshot = self.portfolio_manager.snapshot()
        current_weight = snapshot.weight(symbol)
        # A risk-ordered exit must be able to leave the position even when the
        # intraday price is stale: de-risking is ALWAYS worth the trip (I4).
        flush_to_flat = force_liquidation and abs(current_weight) > _EPS

        desired_delta_weight = target_weight - current_weight
        # An ENTRY is any order that raises ABSOLUTE exposure: opening/adding to
        # a long, opening/adding to a SHORT, or flipping sides. Deriving this
        # from the signed delta alone let every short-side increase (a delta
        # < 0 that grows |exposure|) skip the horizon/edge gate entirely.
        increases_exposure = (
            abs(target_weight) > abs(current_weight) + _EPS
            or current_weight * target_weight < -_EPS
        )

        # SPEC-W7-07l: an unheld symbol whose target is also flat (0 -> 0) has no
        # action to evaluate; returning early avoids fake reduce_only breakdowns,
        # bogus "no passing net-edge breakdown" logs, and unnecessary per-symbol
        # snapshot lookups on unallocated universe members.
        if (
            abs(current_weight) <= _EPS
            and abs(target_weight) <= _EPS
            and not increases_exposure
            and not flush_to_flat
        ):
            return None

        # T3.3: held-catalyst exit ladder (trailing ATR / -12% / time / thesis).
        # Only for held symbols with active catalyst metadata; resolves the
        # real current price (never fabricated) and calls the REAL
        # ``evaluate_catalyst_exit`` signature. A triggered exit is an
        # unclamped ``reduce_only=True`` full exit: entry edge gates and the
        # daily sentiment veto are bypassed (``increases_exposure=False``).
        catalyst_exit_triggered = False
        if self.catalyst_scanner is not None and symbol in getattr(
            self, "_active_catalyst_meta", {}
        ):
            _held_qty = _held_position_quantity(snapshot, symbol)
            _held = abs(current_weight) > _EPS or (_held_qty is not None and _held_qty != 0.0)
            if _held:
                try:
                    _exit_fn = getattr(
                        self.strategist, "evaluate_catalyst_exit", None
                    )
                    if callable(_exit_fn):
                        _meta = self._active_catalyst_meta[symbol]
                        # Real current price from the intraday snapshot,
                        # falling back to the position mark (never fabricated).
                        _current_price = None
                        try:
                            _intra = self.feature_store.build_intraday_snapshot(
                                symbols=[symbol],
                                as_of=now,
                                lookback_minutes=config.INTRADAY_LOOKBACK_MINUTES,
                            )
                            if symbol in _intra.frame.index:
                                _lp = _intra.frame.loc[symbol].get("last_price", None)
                                if _lp is not None and not isinstance(_lp, bool):
                                    _v = float(_lp)
                                    if _v > 0 and math.isfinite(_v):
                                        _current_price = _v
                        except Exception:  # noqa: BLE001
                            _current_price = None
                        if _current_price is None:
                            _mark, _ = _liquidation_reference_price(
                                snapshot=snapshot,
                                symbol=symbol,
                                latest_price=None,
                            )
                            if _mark is not None:
                                _current_price = float(_mark)
                        _entry_price = _meta.get("entry_price")
                        _peak_price = _meta.get("peak_price")
                        _hold_max = _meta.get("hold_days_max")
                        _trail = _meta.get("trailing_stop_atr_mult")
                        _atr = _meta.get("atr_14")
                        _entry_f = (
                            float(_entry_price)
                            if isinstance(_entry_price, (int, float))
                            and not isinstance(_entry_price, bool)
                            and math.isfinite(float(_entry_price))
                            and float(_entry_price) > 0
                            else None
                        )
                        if _entry_f is not None and _current_price is not None:
                            _prior_peak = _peak_price
                            try:
                                _prior_peak_f = (
                                    float(_prior_peak)
                                    if isinstance(_prior_peak, (int, float))
                                    and not isinstance(_prior_peak, bool)
                                    and math.isfinite(float(_prior_peak))
                                    and float(_prior_peak) > 0
                                    else _entry_f
                                )
                            except (TypeError, ValueError):
                                _prior_peak_f = _entry_f
                            _peak_f = max(_prior_peak_f, float(_current_price))
                            _meta["peak_price"] = _peak_f
                            # Days held from the entry timestamp (or an
                            # explicit days_held if recorded in meta).
                            if _meta.get("days_held") is not None:
                                try:
                                    _days_held = max(
                                        0.0, float(_meta["days_held"])  # type: ignore[arg-type]
                                    )
                                except (TypeError, ValueError):
                                    _days_held = None
                                if _days_held is None or not math.isfinite(_days_held):
                                    _days_held = None
                            else:
                                _days_held = None
                            if _days_held is None:
                                _entry_time = _meta.get("entry_time")
                                if isinstance(_entry_time, datetime):
                                    _et = (
                                        _entry_time.replace(tzinfo=timezone.utc)
                                        if _entry_time.tzinfo is None
                                        else _entry_time.astimezone(timezone.utc)
                                    )
                                    _days_held = max(
                                        0.0,
                                        (self._to_utc(now) - _et).total_seconds()
                                        / 86400.0,
                                    )
                                else:
                                    _days_held = None
                            # ATR from meta, else the causal feature-store ATR
                            # (never fabricated when missing/non-positive).
                            _atr_f = (
                                float(_atr)
                                if isinstance(_atr, (int, float))
                                and not isinstance(_atr, bool)
                                and math.isfinite(float(_atr))
                                and float(_atr) > 0
                                else None
                            )
                            if _atr_f is None:
                                try:
                                    _intra2 = self.feature_store.build_intraday_snapshot(
                                        symbols=[symbol],
                                        as_of=now,
                                        lookback_minutes=config.INTRADAY_LOOKBACK_MINUTES,
                                    )
                                    if symbol in _intra2.frame.index:
                                        _feat = _intra2.frame.loc[symbol]
                                        for _k in ("atr_14", "atr", "atr_bps"):
                                            if _k in _feat:
                                                _v = _feat.get(_k)
                                                if _v is None or isinstance(_v, bool):
                                                    continue
                                                try:
                                                    _v = float(_v)
                                                except (TypeError, ValueError):
                                                    continue
                                                if math.isfinite(_v) and _v > 0:
                                                    # atr_bps is a fraction of
                                                    # price, not a price ATR.
                                                    if _k == "atr_bps":
                                                        _atr_f = _v * float(_current_price)
                                                    else:
                                                        _atr_f = _v
                                                    break
                                except Exception:  # noqa: BLE001
                                    pass
                            if _atr_f is None:
                                print(f"[executor] catalyst exit check skipped for {symbol}: missing real price/ATR telemetry")
                            _hold_f = (
                                float(_hold_max)
                                if isinstance(_hold_max, (int, float))
                                and not isinstance(_hold_max, bool)
                                and math.isfinite(float(_hold_max))
                                and float(_hold_max) > 0
                                else None
                            )
                            _trail_f = (
                                float(_trail)
                                if isinstance(_trail, (int, float))
                                and not isinstance(_trail, bool)
                                and math.isfinite(float(_trail))
                                and float(_trail) > 0
                                else None
                            )
                            if (
                                _atr_f is not None
                                and _days_held is not None
                                and _hold_f is not None
                                and _trail_f is not None
                            ):
                                exit_decision = _exit_fn(
                                    symbol=symbol,
                                    entry_price=_entry_f,
                                    current_price=float(_current_price),
                                    peak_price=_peak_f,
                                    atr_14=_atr_f,
                                    days_held=float(_days_held),
                                    hold_days_max=_hold_f,
                                    trailing_stop_atr_mult=_trail_f,
                                    thesis_integrity=_meta.get("thesis_integrity"),
                                )
                                _should = getattr(
                                    exit_decision, "should_exit", False
                                )
                                if isinstance(_should, bool) and _should:
                                    _reasons = getattr(
                                        exit_decision, "reasons", ()
                                    )
                                    print(
                                        f"[executor] catalyst exit {symbol}: "
                                        f"reasons={_reasons}"
                                    )
                                    target_weight = 0.0
                                    min_weight = 0.0
                                    max_weight = 0.0
                                    increases_exposure = False
                                    catalyst_exit_triggered = True
                                    desired_delta_weight = (
                                        target_weight - current_weight
                                    )
                                    flush_to_flat = abs(current_weight) > _EPS
                        else:
                            print(f"[executor] catalyst exit check skipped for {symbol}: missing real price/ATR telemetry")
                except Exception:  # noqa: BLE001 -- catalyst exit never blocks pass
                    pass

        # T3.3: daily sentiment veto (exposure-increasing entries only;
        # reduce_only exits are never blocked).
        if increases_exposure and self.sentiment_path:
            try:
                import os as _os

                from src.sentiment import is_trade_allowed, load_sentiment

                _mtime = None
                try:
                    _mtime = _os.stat(str(self.sentiment_path)).st_mtime_ns
                except OSError:
                    _mtime = None
                if _mtime != self._sentiment_cache_mtime_ns:
                    self._sentiment_cache = load_sentiment(str(self.sentiment_path))
                    self._sentiment_cache_mtime_ns = _mtime
                if not is_trade_allowed(self._sentiment_cache, symbol):
                    print(f"[executor] skip entry {symbol}: daily sentiment veto")
                    return None
            except Exception:  # noqa: BLE001 -- sentiment must not crash pass
                pass

        # SPEC-W7-01 item 3 / FBOT-03(b): the retired 1-hour Alpaca spot-crypto
        # churn stays OFF unless the operator explicitly re-arms it. The flag
        # gates NEW spot exposure only -- a reduce_only exit (closing a held
        # position) is always allowed, exactly like every other de-risk.
        if (
            increases_exposure
            and is_crypto_asset(symbol)
            and not bool(getattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False))
        ):
            print(
                f"[executor] skip entry {symbol}: crypto spot execution is "
                "DISABLED (FBOT-03b); reductions/exits remain allowed."
            )
            return None

        intraday = self.feature_store.build_intraday_snapshot(
            symbols=[symbol],
            as_of=now,
            lookback_minutes=config.INTRADAY_LOOKBACK_MINUTES,
        )
        if symbol not in intraday.frame.index:
            # SPEC-W2-04 I5: an entry refused BEFORE the hurdle is still an entry
            # decision, so it must publish the same ``EdgeBreakdown`` (built from
            # the evidence that exists: no book, no price) instead of a bare skip
            # line that cannot be recomputed later.
            if increases_exposure:
                empty_features = pd.Series(dtype=float)
                breakdown, quote_source = self._entry_edge_breakdown(
                    symbol=symbol,
                    target=target,
                    features=empty_features,
                    last_price=0.0,
                    price_age_seconds=None,
                    desired_delta_weight=desired_delta_weight,
                    urgency=0.0,
                    now=now,
                )
                self._refuse_entry_with_breakdown(
                    symbol=symbol,
                    quote_source=quote_source,
                    breakdown=breakdown,
                    reason="missing_intraday_snapshot",
                )
                print(
                    f"[executor] skip entry {symbol}: no intraday snapshot row "
                    "(missing_intraday_snapshot)"
                )
                return None
            # SPEC-W2-04 I4: a RISK-MANDATED liquidation must still reach the
            # broker when the store has no row at all. With empty features the
            # order price resolves to "unknown" and ``_liquidation_reference_price``
            # supplies the position's own mark/entry price, exactly as it does for
            # a stale intraday price. Returning None here left a position the risk
            # machine had just ordered flat.
            if not (force_liquidation and abs(current_weight) > _EPS):
                # I5: a reduction refused for a missing row is still an edge
                # decision -- record its (empty-evidence) breakdown.
                if not increases_exposure:
                    self._record_reduction_breakdown(
                        symbol=symbol,
                        target=target,
                        features=pd.Series(dtype=float),
                        last_price=0.0,
                        price_age_seconds=None,
                        desired_delta_weight=desired_delta_weight,
                        now=now,
                    )
                print(f"[executor] skip {symbol}: no intraday snapshot row")
                return None
            print(
                f"[executor] {symbol}: no intraday snapshot row; force_liquidation "
                "prices from the position mark (SPEC-W2-04 I4)"
            )
            features = pd.Series(dtype=float)
        else:
            features = intraday.frame.loc[symbol]

        latest_price, price_source, price_age = self._resolve_order_price(
            symbol=symbol,
            features=features,
            as_of=now,
            lineage=getattr(intraday, "lineage", None),
        )
        max_price_age = float(getattr(config, "MAX_DATA_STALENESS_SECONDS", 900))
        price_stale = (
            latest_price is None or price_age is None or price_age > max_price_age
        )
        # SPEC-W2-04 I4: a stale price may not block a RISK-MANDATED exit. When
        # the intraday price is unusable, fall back to the position's own
        # positive finite reference price (its mark or its average entry) so the
        # liquidation still reaches the broker instead of aborting on
        # ``stale_price``. The staleness is still reported honestly in telemetry
        # -- it is overridden for a liquidation, not hidden.
        liquidation_price_source: str | None = None
        if price_stale and flush_to_flat:
            fallback_price, fallback_source = _liquidation_reference_price(
                snapshot=snapshot, symbol=symbol, latest_price=latest_price
            )
            if fallback_price is not None:
                print(
                    f"[executor] {symbol}: stale_price overridden by "
                    f"{fallback_source} (= {fallback_price:.6g}) for "
                    "force_liquidation (SPEC-W2-04 I4)"
                )
                latest_price = fallback_price
                liquidation_price_source = fallback_source
                price_source = fallback_source
        self._last_price_telemetry[symbol] = {
            "as_of": self._to_utc(now).isoformat(),
            "price": latest_price,
            "price_source": price_source,
            "price_age_seconds": price_age,
            "max_price_age_seconds": max_price_age,
            "stale": price_stale,
            "liquidation_price_override": liquidation_price_source,
        }
        if price_stale and liquidation_price_source is None:
            age_text = "unknown" if price_age is None else f"{price_age:.0f}"
            # SPEC-W2-04 I5: a stale-price entry refusal is still an entry
            # decision. The breakdown is built from the same evidence the gate
            # would have used, stamped ``stale_price`` and logged in full.
            if increases_exposure:
                breakdown, quote_source = self._entry_edge_breakdown(
                    symbol=symbol,
                    target=target,
                    features=features,
                    last_price=float(latest_price) if latest_price is not None else 0.0,
                    price_age_seconds=price_age,
                    desired_delta_weight=desired_delta_weight,
                    # The same envelope test ``process_symbol`` applies below,
                    # minus the timing signal (which needs a valid price): out of
                    # envelope acts at full urgency regardless of timing edge.
                    urgency=(
                        1.0
                        if current_weight < min_weight or current_weight > max_weight
                        else 0.0
                    ),
                    now=now,
                )
                self._refuse_entry_with_breakdown(
                    symbol=symbol,
                    quote_source=quote_source,
                    breakdown=breakdown,
                    reason="stale_price",
                )
            else:
                # I5: a stale-price REDUCTION is refused early too, so publish
                # its (reduce_only, never-gated) breakdown for the audit trail.
                self._record_reduction_breakdown(
                    symbol=symbol,
                    target=target,
                    features=features,
                    last_price=(
                        float(latest_price) if latest_price is not None else 0.0
                    ),
                    price_age_seconds=price_age,
                    desired_delta_weight=desired_delta_weight,
                    now=now,
                )
            print(
                f"[executor] skip {symbol}: stale_price "
                f"(price_age_seconds={age_text}, "
                f"price_source={price_source}, max={max_price_age:.0f}s)"
            )
            return None
        price_age_text = "unknown" if price_age is None else f"{price_age:.0f}"
        print(
            f"[executor] price {symbol}: source={price_source} "
            f"price_age_seconds={price_age_text} last_price={latest_price:.6g}"
        )
        signal = compute_tactical_signal(symbol=symbol, intraday_features=features)

        # Computed AFTER the side-flip clamp below, so a clamped-to-zero target
        # is "out of envelope" and therefore acts at full urgency.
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
            edge_hurdle_multiplier=float(
                getattr(risk_decision, "edge_hurdle_multiplier", 1.0)
            ),
        ):
            # SPEC-W2-04 I4: a side flip (long -> short or short -> long) whose
            # ENTRY leg was refused must still DE-RISK. Returning ``None`` here
            # left the old position open -- a gate on a new short silently held
            # a long it had just refused to keep adding to. The reduction leg
            # is re-pointed at flat (target 0.0) and executed ungated, exactly
            # like any other reduction.
            if current_weight * target_weight < -_EPS:
                print(
                    f"[executor] {symbol}: side flip refused by entry gates -> "
                    "reducing to 0.0 instead of holding the old position "
                    "(reduce-only market, SPEC-W2-04 I4)"
                )
                target_weight = 0.0
                min_weight = 0.0
                max_weight = 0.0
                desired_delta_weight = target_weight - current_weight
                increases_exposure = False
                flush_to_flat = abs(current_weight) > _EPS
                # A de-risk is out of the (now zero) envelope: full urgency.
                urgency = 1.0
            else:
                return None

        # SPEC-W5-02: opt-in, default-OFF System 1 veto. It runs strictly AFTER
        # every deterministic entry gate has passed and only for exposure
        # INCREASES. It may only block; it never supplies price, size, side,
        # order style, or an exit, and ``SYSTEM1_ENABLED`` defaults to False so
        # the deterministic path is byte-identical when the flag is off.
        if (
            increases_exposure
            and self.system1_gate is not None
            and bool(getattr(config, "SYSTEM1_ENABLED", False))
        ):
            try:
                system1_verdict = self.system1_gate.evaluate_entry(
                    symbol=symbol,
                    target=target,
                    allocation=allocation,
                    breakdown=self._last_edge_breakdown.get(symbol),
                    now=now,
                    current_weight=current_weight,
                    desired_delta_weight=desired_delta_weight,
                )
            except Exception as exc:  # never crash the trading loop
                # Log the exception TYPE only: an exception message is not a
                # trusted boundary and must never carry a secret into logs.
                print(
                    f"[executor] {symbol}: system1 gate error "
                    f"({type(exc).__name__}); proceeding deterministically"
                )
                system1_verdict = None
            if (
                system1_verdict is not None
                and getattr(system1_verdict, "action", None) == "block_entry"
            ):
                rubric_id = getattr(system1_verdict, "rubric_id", "unknown")
                decision = getattr(system1_verdict, "decision", "veto")
                self._refuse_downstream_entry(
                    symbol=symbol,
                    reason=f"system1_veto:{rubric_id}:{decision}",
                )
                print(
                    f"[executor] skip entry {symbol}: system1_veto "
                    f"{rubric_id} decision={decision} "
                    f"p_best={getattr(system1_verdict, 'p_best', None)} "
                    "(deterministic price/size/exits unchanged)"
                )
                if current_weight * target_weight < -_EPS:
                    # A vetoed SIDE FLIP must still de-risk to flat, exactly
                    # like a refused entry gate (SPEC-W2-04 I4 / SPEC-W5-02).
                    target_weight = 0.0
                    min_weight = 0.0
                    max_weight = 0.0
                    desired_delta_weight = target_weight - current_weight
                    increases_exposure = False
                    flush_to_flat = abs(current_weight) > _EPS
                    urgency = 1.0
                else:
                    return None

        # SPEC-W2-04 I5: a reduction/exit is never gated (I4), but it is still
        # an edge decision and must publish its ``EdgeBreakdown`` -- including a
        # side flip that the entry gates just re-pointed at flat. Logged BEFORE
        # the risk rules so every de-risk leaving this method has a record.
        if not increases_exposure:
            self._record_reduction_breakdown(
                symbol=symbol,
                target=target,
                features=features,
                last_price=float(latest_price) if latest_price is not None else 0.0,
                price_age_seconds=price_age,
                desired_delta_weight=desired_delta_weight,
                urgency=urgency,
                now=now,
            )

        allowed_delta = self.apply_risk_state_rules(
            desired_delta_weight=desired_delta_weight,
            current_weight=current_weight,
            target_weight=target_weight,
            risk_decision=risk_decision,
        )
        if flush_to_flat:
            # A forced liquidation / refused side flip is not a discretionary
            # trim: timing confidence may not scale it down, or the position
            # would survive the very decision that ordered it flat.
            allowed_delta = target_weight - current_weight
        else:
            allowed_delta *= urgency * signal.confidence

        # SPEC-W2-04 I5: the entry gates already said "allowed", so a refusal
        # from here on must OVERWRITE that verdict -- otherwise the stored/logged
        # breakdown claims an entry that never became an order. Risk rules (or an
        # urgency/confidence of zero) zeroing the increase is exactly such a
        # refusal.
        if increases_exposure and abs(allowed_delta) <= _EPS:
            self._refuse_downstream_entry(
                symbol=symbol, reason="risk_state_blocked"
            )
            print(
                f"[executor] skip entry {symbol}: risk state blocked the "
                "increase (allowed_delta=0.0)"
            )
            return None

        # Cash-account turnover dampener: scale and cooldown exposure
        # INCREASES only. The test is the EXPOSURE direction, never the sign of
        # the delta: covering a short (``current_weight < 0``, ``allowed_delta
        # > 0``) is a REDUCTION and must never enter the dampener, or a forced
        # exit could be blocked by a cooldown created by an earlier increase.
        if increases_exposure:
            damped, blocked = apply_turnover_dampening(
                allowed_delta,
                last_increase_at=self._last_increase_ts.get(symbol),
                now=now,
                enabled=self._should_apply_turnover_dampening(),
            )
            if blocked:
                # I5: a cooldown is a refusal, not a silent skip.
                self._refuse_downstream_entry(
                    symbol=symbol, reason="turnover_cooldown"
                )
                print(
                    f"[executor] skip entry {symbol}: turnover cooldown "
                    f"(last_increase_at={self._last_increase_ts.get(symbol)})"
                )
                return None
            allowed_delta = damped

        # A dust position (<``MINIMUM_TRADE_WEIGHT``) still has to be closable:
        # the minimum-size floor exists to stop churn on ENTRIES, never to trap
        # a risk-ordered liquidation or a close-to-flat behind a weight nobody
        # is allowed to trade.
        closing_to_flat = not increases_exposure and abs(current_weight) > _EPS and abs(target_weight) <= _EPS
        if (
            abs(allowed_delta) < config.MINIMUM_TRADE_WEIGHT
            and not force_liquidation
            and not closing_to_flat
        ):
            if increases_exposure:
                # I5: a dust-sized increase is refused, and says so.
                self._refuse_downstream_entry(
                    symbol=symbol, reason="below_minimum_trade_weight"
                )
                print(
                    f"[executor] skip entry {symbol}: below minimum trade "
                    f"weight (allowed_delta={allowed_delta:.6g} < "
                    f"{config.MINIMUM_TRADE_WEIGHT:.6g})"
                )
            return None

        position_cap = None
        limits = getattr(self.risk_machine, "limits", None)
        position_cap_fn = getattr(limits, "position_cap", None)
        if callable(position_cap_fn):
            try:
                position_cap = float(position_cap_fn(getattr(snapshot, "equity", None)))
            except (TypeError, ValueError):
                position_cap = None
        # SPEC-W7-07b T1.2: Option 2A effective equity for entries.
        eff_equity: float | None = None
        if limits is not None:
            try:
                from src.guardrails import resolve_effective_equity

                eff_equity = resolve_effective_equity(
                    limits, getattr(snapshot, "equity", None)
                )
            except Exception:  # noqa: BLE001 -- sizing falls back to real equity.
                eff_equity = None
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
            bar_volume=_feature_float_unless_missing(features, "bar_volume"),
            max_position_notional=position_cap,
            # SPEC-W7-01 offensive ladder: half-Kelly / directional-cut only
            # ever SHRINK an entry; exits ignore it and close in full.
            size_multiplier=float(
                getattr(risk_decision, "kelly_multiplier", 1.0)
            )
            * float(getattr(risk_decision, "directional_cap_multiplier", 1.0)),
            effective_equity=eff_equity,
        )
        if intent is None:
            if increases_exposure:
                # I5: the intent conversion refused (sizing/rules), so the
                # stored verdict must carry that reason.
                self._refuse_downstream_entry(
                    symbol=symbol, reason="intent_conversion_refused"
                )
            return None

        # SPEC-W2-04 I2: EVERY entry is a limit order with a finite price. This
        # is the last line of defence -- if the shape is ever wrong we refuse the
        # order instead of letting the broker fall back to a market order.
        if increases_exposure:
            limit_price = _finite_price(intent.limit_price)
            if intent.order_style != "limit" or limit_price is None:
                self._refuse_downstream_entry(
                    symbol=symbol, reason="non_limit_order_shape"
                )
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
            if increases_exposure:
                self._refuse_downstream_entry(
                    symbol=symbol, reason="risk_machine_rejected"
                )
            return None

        order_id = self.portfolio_manager.submit_order_intent(intent)
        if not order_id:
            # SPEC-W2-04 I4 (0A-7): the portfolio manager REFUSED the intent
            # (settled-cash gate, reduce-only guard, broker rejection), so no
            # order exists at the venue. Stamping the re-trade cooldown here
            # would penalise the next legitimate attempt -- including the forced
            # short cover that this refusal must never silently drop.
            if increases_exposure:
                # I5: record the refusal on the breakdown too, so the audit
                # trail does not end on an ``allowed=True`` verdict.
                self._refuse_downstream_entry(
                    symbol=symbol, reason="portfolio_manager_rejected"
                )
            print(
                f"[executor] {symbol}: order intent not accepted by the "
                "portfolio manager; no cooldown stamped."
            )
            return None
        # The re-trade cooldown is stamped by EXPOSURE-INCREASING orders only;
        # a reduction must not extend it (that would slow the next de-risk).
        if increases_exposure:
            self._last_increase_ts[symbol] = now
        if catalyst_exit_triggered:
            self._active_catalyst_meta.pop(symbol, None)
        return intent

    # -- entry gates (SPEC-W1-08 horizon/as_of/edge, SPEC-W1-10 telemetry) ---

    def _entry_edge_breakdown(
        self,
        *,
        symbol: str,
        target: object,
        features: object,
        last_price: float,
        price_age_seconds: float | None,
        desired_delta_weight: float,
        urgency: float,
        reduce_only: bool = False,
        now: datetime | None = None,
    ) -> tuple[EdgeBreakdown, str]:
        """Evaluate the all-in hurdle, store it per symbol, return it (I5).

        The SINGLE place an entry breakdown is computed, so an early refusal
        cannot bypass the quote/age/cost evaluation just because it stops before
        the hurdle: every entry decision ends up with a stored, logged
        ``EdgeBreakdown`` built from exactly the same inputs.

        ``now`` is the decision clock: a quote row that carries its own timestamp
        is aged against it (SPEC-W2-04 I3, 0A-7), so an ancient stamp cannot be
        laundered by a ``0.0`` stated age. ``now=None`` leaves such a stamp
        unprovable (fails closed).

        Returns ``(breakdown, quote_source)``; ``quote_source`` names where the
        book came from (``quote``/``crossed_quote``/``missing_quote``).
        """
        raw_expected = (
            getattr(target, "expected_return", None) if target is not None else None
        )
        horizon = getattr(target, "horizon_days", None) if target is not None else None
        # A short increase is profitable when the price FALLS, so its edge is
        # the negated expected return; a long increase uses it as-is.
        direction = -1.0 if desired_delta_weight < 0 else 1.0
        bid, ask, quote_source = quote_for_edge(features, last_price)
        effective_quote_age = _effective_quote_age_seconds(
            features, price_age_seconds, now=now
        )
        telemetry = self._last_price_telemetry.setdefault(symbol, {})
        telemetry["quote_age_seconds"] = effective_quote_age
        telemetry["quote_source"] = quote_source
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
            quote_age_seconds=effective_quote_age,
            direction=direction,
            # I5: a REDUCTION is never gated, but it is still an edge decision
            # and must publish an audit record. ``reduce_only=True`` makes the
            # verdict an ungated market-order shape instead of a hurdle pass.
            reduce_only=reduce_only,
        )
        self._last_edge_breakdown[symbol] = breakdown
        return breakdown, quote_source

    def _record_reduction_breakdown(
        self,
        *,
        symbol: str,
        target: object,
        features: object,
        last_price: float,
        price_age_seconds: float | None,
        desired_delta_weight: float,
        urgency: float = 0.0,
        now: datetime | None = None,
    ) -> EdgeBreakdown:
        """Store and log the ``EdgeBreakdown`` of a REDUCTION/exit (I5).

        A de-risk is never gated by the hurdle (I4), but it is still an edge
        decision: without a record a post-mortem cannot tell whether the exit
        was priced off a real book, a stale one or an empty frame. The verdict
        is evaluated with ``reduce_only=True`` (ungated, market order shape) and
        logged with the same ``breakdown_json=`` payload every entry uses.
        """
        breakdown, quote_source = self._entry_edge_breakdown(
            symbol=symbol,
            target=target,
            features=features,
            last_price=last_price,
            price_age_seconds=price_age_seconds,
            desired_delta_weight=desired_delta_weight,
            urgency=urgency,
            reduce_only=True,
            now=now,
        )
        self._log_edge_breakdown(symbol, quote_source, breakdown)
        return breakdown

    def _refuse_downstream_entry(
        self, *, symbol: str, reason: str
    ) -> EdgeBreakdown | None:
        """Stamp a POST-GATE entry refusal onto the stored breakdown (I5).

        ``process_symbol`` can still refuse an entry after ``_entry_gates_pass``
        returned True: risk rules zeroing the delta, a turnover cooldown, the
        minimum trade weight, intent conversion, the order-shape check, the risk
        machine, or the portfolio manager. Leaving those as a bare ``return None``
        made ``self._last_edge_breakdown[symbol]`` and the last logged
        ``breakdown_json=`` claim ``allowed=True`` for an order that never existed,
        so the real refusal reason was unrecoverable from telemetry.

        Returns the stored refused breakdown (``None`` when no entry decision was
        ever evaluated for ``symbol``).
        """
        breakdown = self._last_edge_breakdown.get(symbol)
        if breakdown is None:
            return None
        telemetry = self._last_price_telemetry.get(symbol) or {}
        return self._refuse_entry_with_breakdown(
            symbol=symbol,
            quote_source=str(telemetry.get("quote_source") or "missing_quote"),
            breakdown=breakdown,
            reason=reason,
        )

    def _refuse_entry_with_breakdown(
        self,
        *,
        symbol: str,
        quote_source: str,
        breakdown: EdgeBreakdown,
        reason: str,
    ) -> EdgeBreakdown:
        """Stamp an early refusal onto the breakdown, store and log it (I5).

        The refusal reason is appended (never used to replace the market
        diagnostics -- both are needed to explain the decision) and the verdict
        is forced to ``allowed=False``. The returned breakdown is the one stored
        in ``self._last_edge_breakdown[symbol]``.
        """
        reasons = tuple(breakdown.reasons)
        if reason and reason not in reasons:
            reasons = (*reasons, reason)
        refused = replace(breakdown, allowed=False, reasons=reasons)
        self._last_edge_breakdown[symbol] = refused
        self._log_edge_breakdown(symbol, quote_source, refused)
        return refused

    def _log_edge_breakdown(
        self, symbol: str, quote_source: str, breakdown: EdgeBreakdown
    ) -> None:
        """Print the auditable edge line plus its full-precision JSON (I5)."""
        reasons_text = ",".join(breakdown.reasons)
        # I5: the human line plus the FULL-precision JSON payload, so every input
        # (venue fee, quote age, bid/ask, ATR) is auditable and the decision can
        # be recomputed exactly from the log alone.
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
            f"reasons={reasons_text} "
            f"breakdown_json={json.dumps(breakdown.to_dict(), sort_keys=True)}"
        )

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
        price_age_seconds: float | None = None,
        urgency: float = 0.0,
        edge_hurdle_multiplier: float = 1.0,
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

        The quote comes from :func:`quote_for_edge` and ONLY from explicit
        ``bid``/``ask``. A venue that reports no usable book -- including one
        that reports a lone ``spread_bps`` -- has an UNKNOWN quote, and the
        entry is refused (``missing_quote``) rather than priced off a
        synthesized spread. Its age comes from ``quote_age_seconds`` alone; a
        fresh bar close can never stand in for a missing quote age.

        ``price_age_seconds`` defaults to ``None`` (UNKNOWN age) on purpose: an
        omitted age must fail closed with ``stale_quote``, never be assumed to
        be a fresh 0s (SPEC-W2-04 I3). Callers that know the age pass it.
        """
        if features is None:
            features = {}
        if last_price is None:
            last_price = 0.0
        # I5: EVERY entry decision -- including one refused before the hurdle is
        # reached -- must publish a full ``EdgeBreakdown``, because a bare
        # ``skip`` line leaves the decision unrecomputable. It is therefore built
        # ONCE here (stored per symbol, not logged yet) and each early refusal
        # below only stamps its own reason onto that verdict.
        #
        # SPEC-W2-04 I3 / Sub-task 0A-9: the PRICE age is validated here as well
        # as inside ``_effective_quote_age_seconds``. A non-finite or
        # unparseable age (``NaN``/``+inf``/``-inf``/``"invalid"``) cannot prove
        # freshness, so it is downgraded to UNKNOWN (``None``) -- which the
        # hurdle refuses as ``stale_quote`` -- instead of being handed to
        # ``max()``, where a ``NaN`` lost to a flattering ``quote_age_seconds``
        # of ``0.0`` and the entry was allowed. A NEGATIVE age is a genuine
        # future-dated stamp and is passed through so ``stale_quote`` names it.
        valid_price_age = self._finite_float(price_age_seconds)
        if valid_price_age is None or valid_price_age < 0.0 or (
            valid_price_age > float(config.MAX_DATA_STALENESS_SECONDS)
        ):
            # ``None`` when the age is unprovable or merely too old; a negative
            # (future-dated) leg is preserved so the breakdown reports it.
            price_age_for_edge = (
                valid_price_age
                if valid_price_age is not None and valid_price_age < 0.0
                else None
            )
        else:
            price_age_for_edge = valid_price_age
        breakdown, quote_source = self._entry_edge_breakdown(
            symbol=symbol,
            target=target,
            features=features,
            last_price=last_price,
            price_age_seconds=price_age_for_edge,
            desired_delta_weight=desired_delta_weight,
            urgency=urgency,
            now=now,
        )
        # SPEC-W2-03 / FBOT-03(c): a row the strategist's rate guard blocked is
        # still refused FIRST -- a stale or hostile macro state can never be
        # re-entered from an old allocation (I1/I2).
        guard_reason = (
            getattr(target, "guard_reason", None) if target is not None else None
        )
        if guard_reason:
            self._refuse_entry_with_breakdown(
                symbol=symbol,
                quote_source=quote_source,
                breakdown=breakdown,
                reason=str(guard_reason),
            )
            print(f"[executor] skip entry {symbol}: {guard_reason}")
            return False

        # Entry-time re-check: the allocation may predate a macro shock. For a
        # guarded instrument, re-evaluate the PIT rate state at the order clock.
        rate_guard_reason = self._rate_guard_entry_block_reason(
            symbol=symbol, now=now
        )
        if rate_guard_reason is not None:
            self._refuse_entry_with_breakdown(
                symbol=symbol,
                quote_source=quote_source,
                breakdown=breakdown,
                reason=str(rate_guard_reason),
            )
            print(f"[executor] skip entry {symbol}: {rate_guard_reason}")
            return False

        horizon = getattr(target, "horizon_days", None) if target is not None else None
        if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
            self._refuse_entry_with_breakdown(
                symbol=symbol,
                quote_source=quote_source,
                breakdown=breakdown,
                reason="invalid_horizon",
            )
            print(f"[executor] skip entry {symbol}: missing/invalid horizon_days")
            return False

        now_utc = self._to_utc(now)
        alloc_as_of = self._coerce_timestamp(
            getattr(target, "as_of", None) if target is not None else None
        ) or self._coerce_timestamp(getattr(allocation, "as_of", None))
        if alloc_as_of is None:
            self._refuse_entry_with_breakdown(
                symbol=symbol,
                quote_source=quote_source,
                breakdown=breakdown,
                reason="missing_allocation_as_of",
            )
            print(f"[executor] skip entry {symbol}: missing allocation as_of")
            return False
        alloc_age = (now_utc - alloc_as_of).total_seconds()
        if alloc_age > float(config.ALLOCATION_STALE_SECONDS):
            self._refuse_entry_with_breakdown(
                symbol=symbol,
                quote_source=quote_source,
                breakdown=breakdown,
                reason="stale_allocation_as_of",
            )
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

        # Unknown risk telemetry can never look healthy (SPEC-W1-10 I5).
        # SPEC-W2-04 I5 (0A-7): these three refusals happen BEFORE the verdict is
        # logged, so they must stamp their own reason onto the breakdown and log
        # ``allowed=False`` -- otherwise the log would show an ``allowed=True``
        # entry that never became an order, and ``_last_edge_breakdown[symbol]``
        # would contradict the decision.
        if self._last_open_order_count < 0:
            self._refuse_entry_with_breakdown(
                symbol=symbol,
                quote_source=quote_source,
                breakdown=breakdown,
                reason="open_order_count_unknown",
            )
            print(
                f"[executor] skip entry {symbol}: open order count unknown "
                "(limit_reached)"
            )
            return False
        if self._last_rolling_pnl_missing:
            self._refuse_entry_with_breakdown(
                symbol=symbol,
                quote_source=quote_source,
                breakdown=breakdown,
                reason="rolling_pnl_missing",
            )
            print(f"[executor] skip entry {symbol}: rolling 24h PnL unknown")
            return False
        if not self._last_rolling_window_complete:
            self._refuse_entry_with_breakdown(
                symbol=symbol,
                quote_source=quote_source,
                breakdown=breakdown,
                reason="rolling_window_incomplete",
            )
            print(f"[executor] skip entry {symbol}: rolling 24h window incomplete")
            return False

        # SPEC-W2-04: the breakdown built above is the hurdle verdict for this
        # decision; log it in full (I5) before deciding.
        self._log_edge_breakdown(symbol, quote_source, breakdown)

        # SPEC-W7-01 item 7: cost + ONCE-per-trade floor/carry. The static
        # ESTIMATED_ROUND_TRIP_COST_BPS term remains the deployment floor, so a
        # tight book cannot under-cut a deliberately higher configured cost.
        carry_or_min = _edge_carry_or_min_bps(horizon)
        hurdle_multiplier = max(1.0, float(edge_hurdle_multiplier))
        required_edge_bps = (
            max(
                _edge_hurdle_bps(horizon),
                float(breakdown.all_in_cost_bps) + carry_or_min,
            )
            * hurdle_multiplier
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
