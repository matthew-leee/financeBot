"""All-in net-edge hurdle and the ONE shared cost formula (SPEC-W2-04/W2-07).

Why this module exists
----------------------
The retired entry test compared ``expected_return * 1e4`` against
``max(MIN_TRADE_EDGE_BPS, ESTIMATED_ROUND_TRIP_COST_BPS)`` -- a static 20 bps
guess that ignored the actual quoted spread, the venue's commission, the
volatility-dependent slippage and any venue fee. A signal could therefore clear
"the cost hurdle" while losing money on the round trip.

This module rebuilds the hurdle per decision from real inputs and returns an
:class:`EdgeBreakdown` that records every component, so a later analyst can
recompute the decision exactly (invariant I5). It also owns the single
implementation of the all-in cost formula:

    all_in_cost_bps = full_spread_bps
                    + 2 * commission_bps_per_side
                    + 2 * slippage_bps_per_side
                    + 2 * venue_fee_bps_per_side
                    + safety_margin_bps

``src/replay.py::CostModel`` imports BOTH shared pieces -- this round-trip
formula and :func:`slippage_per_side_bps` for the ATR-scaled volatility term --
so the live hurdle and the research replay can never drift apart (I6).

Units
-----
Everything is basis points of notional, rounded to 1e-6. ``spread_bps`` is the
FULL quoted spread (both sides); the formula charges it once for a round trip,
which is exactly ``2 * half_spread_bps``.

Failure posture
---------------
A missing, crossed or stale quote has no honest cost estimate, so
:func:`evaluate_net_edge` fails CLOSED (``allowed=False``) and names the reason.
Nothing here fabricates a zero spread, a zero commission or a zero slippage:
the slippage component always pays at least :data:`config.SLIPPAGE_MIN_BPS`
per side, even for a zero-ATR bar.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal, Mapping

import numpy as np
import pandas as pd

import config

BPS_PER_UNIT = 1e4
"""One basis point expressed as a fraction (1 bps == 1e-4)."""

_ROUND_DIGITS = 6
"""All bps outputs are rounded to this many decimals (micro-basis-points)."""

ATR_LOOKBACK_BARS: int = 14
"""Bars averaged into the causal ATR (one shared value for live and replay)."""

OrderStyle = Literal["limit", "market"]


def _round_bps(value: float) -> float:
    """Round a bps number to 1e-6, preserving NaN/None semantics for bad input."""
    if value is None or not math.isfinite(value):
        return float("nan")
    return round(float(value), _ROUND_DIGITS)


def _nonnegative(name: str, value: float) -> float:
    """Validate a cost/size input: finite, real (not bool) and >= 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}.")
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}.")
    return number


def _finite_or_none(value: object) -> float | None:
    """Best-effort finite float (NaN/None/text -> None)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _normalized_symbol(symbol: object) -> str:
    """Symbol key for cost-model lookup: trimmed, upper-cased, ``-`` -> ``/``.

    Cryptos are quoted both as ``BTC/USD`` and ``BTC-USD`` by different venues,
    so a per-symbol commission override must match either spelling of the same
    instrument (SPEC-W2-04 I6).
    """
    return str(symbol).strip().upper().replace("-", "/")


def _is_crypto_symbol(symbol: object) -> bool:
    """True when ``symbol`` is a crypto pair (slash form or ``config`` list)."""
    key = _normalized_symbol(symbol)
    if not key:
        return False
    if "/" in key:
        return True
    return key in {_normalized_symbol(entry) for entry in config.CRYPTO_SYMBOLS}


# ---------------------------------------------------------------------------
# Shared cost formula (imported by the live hurdle AND by replay's CostModel)
# ---------------------------------------------------------------------------


def all_in_round_trip_cost_bps(
    *,
    spread_bps: float,
    commission_bps_per_side: float,
    slippage_bps_per_side: float,
    safety_margin_bps: float = 0.0,
    venue_fee_bps_per_side: float = 0.0,
) -> float:
    """The single all-in round-trip cost formula, in bps of notional.

    ``spread_bps`` is the FULL quoted spread (bid-to-ask), paid once per round
    trip. Commission, slippage and venue fees are quoted PER SIDE and are
    therefore doubled. The safety margin is added once: it is a decision buffer,
    not a fee, so it does not double.

    Raises :class:`ValueError` for negative or non-finite inputs: a negative cost
    would make a losing trade look profitable, so it is rejected rather than
    silently clamped.
    """
    spread = _nonnegative("spread_bps", spread_bps)
    commission = _nonnegative("commission_bps_per_side", commission_bps_per_side)
    slippage = _nonnegative("slippage_bps_per_side", slippage_bps_per_side)
    safety = _nonnegative("safety_margin_bps", safety_margin_bps)
    venue = _nonnegative("venue_fee_bps_per_side", venue_fee_bps_per_side)
    return _round_bps(
        spread + 2.0 * commission + 2.0 * slippage + 2.0 * venue + safety
    )


def slippage_per_side_bps(
    atr_bps: float | None,
    *,
    min_bps: float = config.SLIPPAGE_MIN_BPS,
    k_atr: float = config.SLIPPAGE_ATR_COEFF,
) -> float:
    """One-way slippage: ``max(min_bps, k_atr * atr_bps)``, never zero.

    ``atr_bps`` is the bar's true range in bps. A missing/negative ATR falls back
    to the floor instead of to zero: we do not know the volatility, so we cannot
    claim the fill is free.

    This is the SINGLE ATR-scaled slippage implementation in the repository
    (SPEC-W2-04 I6): the live hurdle (:class:`SymbolCostModel`) and the research
    replay (``src.replay.CostModel``) both call it, so neither can drift.
    """
    floor = _nonnegative("min_bps", min_bps)
    coefficient = _nonnegative("k_atr", k_atr)
    atr = _finite_or_none(atr_bps)
    atr = 0.0 if atr is None or atr < 0.0 else atr
    return _round_bps(max(floor, coefficient * atr))


# Backwards-compatible alias: the older name is imported by existing callers and
# tests, and renaming it in place would silently fork the formula.
slippage_bps_one_way = slippage_per_side_bps


def cap_quantity_by_participation(
    quantity: float,
    bar_volume: float | None,
    max_participation_pct: float = config.MAX_PARTICIPATION_PCT,
) -> float:
    """Cap ``quantity`` at ``max_participation_pct`` of the bar's volume.

    * Unknown volume (``None``/NaN) cannot be capped against, so the quantity is
      returned unchanged -- callers that need a hard cap must supply volume.
    * A KNOWN zero volume absorbs nothing: the result is ``0.0`` (honest: no
      liquidity, no fill), never the full quantity.
    * A NEGATIVE volume is not a market state but corrupt data, so it raises
      ``ValueError`` instead of being silently coerced to 0.0 or to a free fill.
    """
    qty = _nonnegative("quantity", quantity)
    pct = _nonnegative("max_participation_pct", max_participation_pct)
    volume = _finite_or_none(bar_volume)
    if volume is None:
        return float(qty)
    if volume < 0.0:
        raise ValueError(f"bar_volume must be >= 0, got {volume!r}")
    if volume == 0.0:
        return 0.0
    return float(min(qty, volume * pct))


# ---------------------------------------------------------------------------
# Causal ATR -- the ONE volatility input shared by live, replay and the store
# ---------------------------------------------------------------------------


def true_range_bps_series(frame: pd.DataFrame) -> "pd.Series | None":
    """Per-bar TRUE RANGE in bps of that bar's OWN close, or None if undefined.

    True range is only defined by real range evidence: a published ``atr_bps``
    column (already in bps) or all of ``high``/``low``/``close``, where

        tr_i = max(high_i - low_i, |high_i - close_{i-1}|, |low_i - close_{i-1}|)

    normalised by THAT bar's close (a $1 range on a $100 bar is 100 bps). A
    close-only frame has no honest range, so it returns ``None`` -- deriving a
    "range" from close-to-close moves would double-count the very move the
    signal trades on and reprice every fill of a close-only fixture.
    """
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return None
    if "atr_bps" in frame.columns:
        atr = pd.to_numeric(frame["atr_bps"], errors="coerce").astype(float)
        # Negative/non-finite values are not a range: drop them so the window
        # mean cannot be biased by a corrupt row.
        return atr.where(np.isfinite(atr) & (atr >= 0.0))
    if not {"high", "low", "close"} <= set(frame.columns):
        return None
    high = pd.to_numeric(frame["high"], errors="coerce").astype(float)
    low = pd.to_numeric(frame["low"], errors="coerce").astype(float)
    close = pd.to_numeric(frame["close"], errors="coerce").astype(float)
    prev_close = close.shift(1)
    ranges = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    bps = ranges / close.where(close > 0.0) * BPS_PER_UNIT
    # A PARTIAL bar (a finite ``low`` with a NaN ``high``, a crossed high < low)
    # has no honest range of its own. ``max(axis=1, skipna=True)`` would happily
    # compute ``|low - prev_close|`` and report it as the bar's true range -- a
    # fabricated volatility that then prices a fill. Requiring BOTH legs (and a
    # usable close) makes such a bar NaN, so the causal ATR reports "unknown"
    # and the cost model pays its slippage FLOOR (SPEC-W2-04 I6).
    valid = (
        np.isfinite(high)
        & np.isfinite(low)
        & (high >= low)
        & np.isfinite(close)
        & (close > 0.0)
    )
    return bps.where(valid & np.isfinite(bps))


def causal_atr_series(
    frame: pd.DataFrame,
    lookback: int = ATR_LOOKBACK_BARS,
) -> "pd.Series":
    """Precomputed rolling CAUSAL ATR(bps), aligned to ``frame.index``.

    The value at bar ``t`` averages the true ranges of the ``lookback`` bars at
    or BEFORE ``t`` only, so the execution bar's own range can never leak into
    the cost of filling it. Bars with fewer than two known ranges report ``NaN``
    (one observation is not a statistic), and a frame with no range evidence
    reports ``NaN`` throughout: both make the caller fall back to the slippage
    FLOOR, never to a free fill.

    A bar with NO range evidence of its own (a NaN/non-positive close, a missing
    high OR low, a crossed high < low) also reports ``NaN`` -- never the rolling
    mean of the older bars in the window. ``rolling.mean`` happily averages
    around a NaN, which is how a corrupt decision bar inherited yesterday's ATR.

    This is the SINGLE implementation (SPEC-W2-04 I6): :func:`causal_atr_bps`,
    ``src.replay`` and the feature store all read it, so the live hurdle and the
    research replay cannot disagree about volatility.
    """
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.Series(dtype=float)
    ranges = true_range_bps_series(frame)
    if ranges is None:
        return pd.Series(np.nan, index=frame.index, dtype=float)
    window = max(2, int(lookback))
    rolling = ranges.rolling(window, min_periods=2).mean().astype(float)
    # The decision bar's own range must be known; otherwise this stamp is
    # UNKNOWN volatility (None), not the average of the older window.
    return rolling.where(np.isfinite(ranges))


def causal_atr_bps(
    frame: pd.DataFrame,
    as_of: object | None = None,
    lookback: int = ATR_LOOKBACK_BARS,
) -> float | None:
    """Causal ATR in bps known at ``as_of``, or ``None`` when undefined.

    The value at a decision stamp averages the true ranges of the ``lookback``
    bars at or BEFORE it, so the bar that prices the fill can never leak its own
    range into the cost of filling it. Fewer than two known ranges is not a
    statistic (``None``) and a frame without range evidence is ``None``: both
    make the cost model charge its slippage FLOOR, never a free fill.

    This is the SINGLE implementation (SPEC-W2-04 I6): ``src.execution``,
    ``src.replay`` and ``src.data.build_intraday_snapshot`` all call it, so the
    live hurdle and the research replay cannot disagree about volatility.
    """
    series = causal_atr_series(frame, lookback=lookback)
    if series.empty:
        return None
    if as_of is not None:
        try:
            stamp = pd.Timestamp(as_of)
            index = series.index
            if getattr(index, "tz", None) is not None and stamp.tzinfo is None:
                stamp = stamp.tz_localize(index.tz)
            at_or_before = index[index <= stamp]
        except (TypeError, ValueError, KeyError):
            return None
        if len(at_or_before) == 0:
            return None
        label = at_or_before[-1]
    else:
        label = series.index[-1]
    try:
        value = series.loc[label]
    except (TypeError, ValueError, KeyError):
        return None
    if isinstance(value, pd.Series):  # duplicated index -> take the last row
        value = value.iloc[-1] if not value.empty else float("nan")
    # A NaN at this stamp is UNKNOWN volatility, never an older bar's ATR.
    return _finite_or_none(value)


# ---------------------------------------------------------------------------
# Per-symbol cost model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SymbolCostModel:
    """Venue-dependent cost inputs for the LIVE hurdle.

    The spread is deliberately NOT a field: it always comes from the live quote
    (that is what invariant I3 is about). Everything a venue charges on top of
    the quote lives here. ``per_symbol_commission_bps`` overrides
    ``commission_bps`` per instrument (e.g. crypto vs equities).
    """

    commission_bps: float = config.EQUITY_COMMISSION_BPS
    slippage_min_bps: float = config.SLIPPAGE_MIN_BPS
    k_atr: float = config.SLIPPAGE_ATR_COEFF
    safety_margin_bps: float = config.TRADE_SAFETY_MARGIN_BPS
    venue_fee_bps: float = config.DEFAULT_VENUE_FEE_BPS
    ai_cost_per_decision_usd: float = config.AI_COST_PER_DECISION_USD
    per_symbol_commission_bps: Mapping[str, float] = field(default_factory=dict)
    # NOTE: there is deliberately NO per-symbol edge floor here (SPEC-W2-04 I1).
    # A ``min_edge_bps_per_day`` override let a caller price its own instrument
    # class against a weaker hurdle (the SGOV sweep claimed 1 bp/day), so a
    # cash rotation could clear a bar no equity entry would. The per-DAY floor
    # is now UNIVERSAL: ``config.MIN_TRADE_EDGE_BPS`` for every symbol, scaled
    # only by the declared horizon. A rotation that cannot clear it holds.

    def __post_init__(self) -> None:
        _nonnegative("commission_bps", self.commission_bps)
        _nonnegative("slippage_min_bps", self.slippage_min_bps)
        _nonnegative("k_atr", self.k_atr)
        _nonnegative("safety_margin_bps", self.safety_margin_bps)
        _nonnegative("venue_fee_bps", self.venue_fee_bps)
        _nonnegative("ai_cost_per_decision_usd", self.ai_cost_per_decision_usd)
        per_symbol = {
            str(symbol): _nonnegative(
                f"per_symbol_commission_bps[{symbol!r}]", value
            )
            for symbol, value in dict(self.per_symbol_commission_bps).items()
        }
        object.__setattr__(self, "per_symbol_commission_bps", per_symbol)

    def commission_bps_for(self, symbol: str) -> float:
        """Per-side commission in bps for ``symbol`` (SPEC-W2-04 I6).

        Order of precedence:

        1. an exact ``per_symbol_commission_bps`` entry;
        2. the same entry under a slash-normalized spelling (``BTC-USD`` ==
           ``BTC/USD``);
        3. ``config.CRYPTO_COMMISSION_BPS`` for a crypto pair when this model
           still carries the EQUITY default -- a live crypto entry must never be
           priced as commission-free merely because nobody listed the pair;
        4. ``commission_bps``.
        """
        override = self.per_symbol_commission_bps.get(str(symbol))
        if override is None:
            wanted = _normalized_symbol(symbol)
            for candidate, value in self.per_symbol_commission_bps.items():
                if _normalized_symbol(candidate) == wanted:
                    override = value
                    break
        if override is not None:
            return float(override)
        if (
            float(self.commission_bps) == float(config.EQUITY_COMMISSION_BPS)
            and _is_crypto_symbol(symbol)
        ):
            return float(config.CRYPTO_COMMISSION_BPS)
        return float(self.commission_bps)

    def slippage_bps_one_way(self, atr_bps: float | None) -> float:
        """Per-side slippage for this venue/volatility."""
        return slippage_per_side_bps(
            atr_bps, min_bps=self.slippage_min_bps, k_atr=self.k_atr
        )

    def all_in_round_trip_bps(
        self,
        *,
        spread_bps: float,
        atr_bps: float | None = None,
        symbol: str = "",
    ) -> float:
        """All-in round-trip cost for ``symbol`` given a quoted spread."""
        return all_in_round_trip_cost_bps(
            spread_bps=spread_bps,
            commission_bps_per_side=self.commission_bps_for(symbol),
            slippage_bps_per_side=self.slippage_bps_one_way(atr_bps),
            safety_margin_bps=self.safety_margin_bps,
            venue_fee_bps_per_side=self.venue_fee_bps,
        )

    def cost_inputs(self) -> dict:
        """JSON-serialisable record of this model's inputs (reports/ablation)."""
        return {
            "commission_bps": float(self.commission_bps),
            "per_symbol_commission_bps": dict(self.per_symbol_commission_bps),
            "slippage_min_bps": float(self.slippage_min_bps),
            "k_atr": float(self.k_atr),
            "safety_margin_bps": float(self.safety_margin_bps),
            "venue_fee_bps": float(self.venue_fee_bps),
            "ai_cost_per_decision_usd": float(self.ai_cost_per_decision_usd),
        }


DEFAULT_SYMBOL_COST_MODEL = SymbolCostModel()
"""Equity/default venue model. Crypto callers must override the commission."""


# ---------------------------------------------------------------------------
# Edge breakdown
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EdgeBreakdown:
    """Every component of one entry decision, in bps of notional.

    ``reasons`` lists the *diagnostic* names for the decision (blocking reasons
    for a rejected entry, ``"reduce_only"`` for an ungated exit, and the chosen
    limit style for an accepted entry). ``allowed`` is the authoritative verdict.
    """

    expected_return_bps: float
    horizon_days: int
    half_spread_bps: float
    commission_bps_round_trip: float
    slippage_bps_round_trip: float
    safety_margin_bps: float
    all_in_cost_bps: float
    net_edge_bps: float
    allowed: bool
    limit_price_buy: float | None
    limit_price_sell: float | None
    order_style: OrderStyle
    reasons: tuple[str, ...]
    # -- reconstructibility (I5): the inputs this verdict was computed from --
    symbol: str = ""
    bid: float | None = None
    ask: float | None = None
    atr_bps: float | None = None
    quote_age_seconds: float | None = None
    venue_fee_bps_round_trip: float = 0.0
    urgency: float = 0.0
    direction: float = 1.0
    reference_price: float = float("nan")
    # -- the THRESHOLDS this verdict was judged against (I5) ----------------
    # A breakdown that reported only the measured components forced an analyst
    # to guess which hurdle rejected it, and made a config change invisible in
    # the audit trail. The thresholds are part of the verdict.
    min_edge_bps_per_day: float = float(config.MIN_TRADE_EDGE_BPS)
    max_spread_bps: float = float(config.MAX_SPREAD_BPS)
    max_quote_age_seconds: float = float(config.MAX_DATA_STALENESS_SECONDS)
    passive_offset_bps: float = float(config.PASSIVE_OFFSET_BPS)
    urgency_marketable_threshold: float = float(config.URGENCY_MARKETABLE_THRESHOLD)
    marketable_max_spread_bps: float = float(config.MARKETABLE_MAX_SPREAD_BPS)

    @property
    def mid_price(self) -> float | None:
        """Quote mid the limits were shaped around, or None without a book."""
        bid = _finite_or_none(self.bid)
        ask = _finite_or_none(self.ask)
        if bid is None or ask is None or bid <= 0.0 or ask <= 0.0 or ask < bid:
            return None
        return (bid + ask) / 2.0

    @property
    def spread_bps(self) -> float:
        """Full quoted spread implied by ``half_spread_bps``."""
        if not math.isfinite(self.half_spread_bps):
            return float("nan")
        return _round_bps(2.0 * self.half_spread_bps)

    def as_dict(self) -> dict:
        """JSON-friendly view for telemetry / ablation reports."""
        return {
            "expected_return_bps": self.expected_return_bps,
            "horizon_days": self.horizon_days,
            "half_spread_bps": self.half_spread_bps,
            "commission_bps_round_trip": self.commission_bps_round_trip,
            "slippage_bps_round_trip": self.slippage_bps_round_trip,
            "safety_margin_bps": self.safety_margin_bps,
            "all_in_cost_bps": self.all_in_cost_bps,
            "net_edge_bps": self.net_edge_bps,
            "allowed": bool(self.allowed),
            "limit_price_buy": self.limit_price_buy,
            "limit_price_sell": self.limit_price_sell,
            "order_style": self.order_style,
            "reasons": list(self.reasons),
            "symbol": self.symbol,
            "bid": self.bid,
            "ask": self.ask,
            "atr_bps": self.atr_bps,
            "quote_age_seconds": self.quote_age_seconds,
            "venue_fee_bps_round_trip": self.venue_fee_bps_round_trip,
            "urgency": self.urgency,
            "direction": self.direction,
            "reference_price": self.reference_price,
            "min_edge_bps_per_day": self.min_edge_bps_per_day,
            "max_spread_bps": self.max_spread_bps,
            "max_quote_age_seconds": self.max_quote_age_seconds,
            "passive_offset_bps": self.passive_offset_bps,
            "urgency_marketable_threshold": self.urgency_marketable_threshold,
            "marketable_max_spread_bps": self.marketable_max_spread_bps,
        }

    #: ``to_dict`` is the name the executor's ``[executor] edge breakdown`` log
    #: line uses; both must stay the SAME payload so a log and a telemetry row
    #: can never disagree about the decision (I5).
    def to_dict(self) -> dict:
        """Alias of :meth:`as_dict` (full-precision, JSON-friendly)."""
        return self.as_dict()


@dataclass(frozen=True)
class LimitShape:
    """Quote-shaped limit prices + the full cost decomposition for one book.

    Produced by :func:`shape_limit_prices_and_costs` -- the SINGLE
    implementation of the passive/marketable limit arithmetic and of the all-in
    cost formula. :func:`evaluate_net_edge` calls it for its verdict, and
    callers that only need the order shape (the treasury sweep rotates cash
    without claiming any alpha) call it directly instead of pretending to be an
    entry with ``expected_return=0.0`` (SPEC-W2-04 I1).
    """

    bid: float | None
    ask: float | None
    reference_price: float | None
    mid: float | None
    spread_bps: float
    half_spread_bps: float
    passive_limit_price_buy: float | None
    marketable_limit_price_buy: float | None
    passive_limit_price_sell: float | None
    marketable_limit_price_sell: float | None
    limit_price_buy: float | None
    limit_price_sell: float | None
    commission_bps_round_trip: float
    slippage_bps_round_trip: float
    safety_margin_bps: float
    venue_fee_bps_round_trip: float
    all_in_cost_bps: float
    passive: bool
    usable_quote: bool


def shape_limit_prices_and_costs(
    *,
    bid: float | None,
    ask: float | None,
    reference_price: float | None = None,
    atr_bps: float | None = None,
    symbol: str = "",
    costs: SymbolCostModel | None = None,
    urgency: float = 0.0,
) -> LimitShape:
    """Shape the limit prices and the all-in cost for ONE quoted book.

    This is the arithmetic ``evaluate_net_edge`` uses for its verdict, exposed
    on its own so a cash-rotation decision can shape a passive buy limit and a
    marketable sell limit WITHOUT inventing an ``expected_return`` (SPEC-W2-04
    I1). It never fabricates a book: a missing or crossed quote yields
    ``usable_quote=False``, ``NaN`` half-spread / all-in cost and ``None`` limit
    prices, so the caller must fail closed (I5).

    ``limit_price_buy`` / ``limit_price_sell`` follow ``urgency`` (passive below
    :data:`config.URGENCY_MARKETABLE_THRESHOLD`, or whenever the spread is wider
    than :data:`config.MARKETABLE_MAX_SPREAD_BPS`); the passive and marketable
    variants are both reported for audit.
    """
    model = costs if costs is not None else DEFAULT_SYMBOL_COST_MODEL
    if not isinstance(model, SymbolCostModel):
        raise TypeError("costs must be a SymbolCostModel instance.")

    reference = _finite_or_none(reference_price)
    if reference is not None and reference <= 0.0:
        reference = None

    bid_value = _finite_or_none(bid)
    ask_value = _finite_or_none(ask)
    quote_present = (
        bid_value is not None
        and ask_value is not None
        and bid_value > 0.0
        and ask_value > 0.0
    )
    usable_quote = bool(quote_present and not (float(ask_value) < float(bid_value)))

    if usable_quote:
        mid = (float(bid_value) + float(ask_value)) / 2.0
        spread_bps = (float(ask_value) - float(bid_value)) / mid * BPS_PER_UNIT
        half_spread_bps = _round_bps(spread_bps / 2.0)
        all_in_cost = model.all_in_round_trip_bps(
            spread_bps=spread_bps, atr_bps=atr_bps, symbol=symbol
        )
    else:
        # I5: no book, no honest cost. NaN (never a fabricated zero spread),
        # so a caller that ignored ``usable_quote`` cannot read a cheap trade.
        mid = reference
        spread_bps = float("nan")
        half_spread_bps = float("nan")
        all_in_cost = float("nan")

    passive_buy: float | None = None
    marketable_buy: float | None = None
    passive_sell: float | None = None
    marketable_sell: float | None = None
    passive = True
    if usable_quote and mid is not None and mid > 0.0:
        offset = float(config.PASSIVE_OFFSET_BPS) / BPS_PER_UNIT
        passive_buy = mid * (1.0 - offset)
        marketable_buy = min(float(ask_value), mid * (1.0 + offset))
        passive_sell = mid * (1.0 + offset)
        marketable_sell = max(float(bid_value), mid * (1.0 - offset))
        passive = (
            float(urgency) < float(config.URGENCY_MARKETABLE_THRESHOLD)
            or spread_bps > float(config.MARKETABLE_MAX_SPREAD_BPS)
        )
        limit_buy = _round_price(passive_buy if passive else marketable_buy)
        limit_sell = _round_price(passive_sell if passive else marketable_sell)
    else:
        limit_buy = None
        limit_sell = None

    return LimitShape(
        bid=bid_value,
        ask=ask_value,
        reference_price=reference,
        mid=mid,
        spread_bps=spread_bps,
        half_spread_bps=half_spread_bps,
        passive_limit_price_buy=(
            None if passive_buy is None else _round_price(passive_buy)
        ),
        marketable_limit_price_buy=(
            None if marketable_buy is None else _round_price(marketable_buy)
        ),
        passive_limit_price_sell=(
            None if passive_sell is None else _round_price(passive_sell)
        ),
        marketable_limit_price_sell=(
            None if marketable_sell is None else _round_price(marketable_sell)
        ),
        limit_price_buy=limit_buy,
        limit_price_sell=limit_sell,
        commission_bps_round_trip=_round_bps(2.0 * model.commission_bps_for(symbol)),
        slippage_bps_round_trip=_round_bps(2.0 * model.slippage_bps_one_way(atr_bps)),
        safety_margin_bps=_round_bps(model.safety_margin_bps),
        venue_fee_bps_round_trip=_round_bps(2.0 * model.venue_fee_bps),
        all_in_cost_bps=all_in_cost,
        passive=passive,
        usable_quote=usable_quote,
    )


def evaluate_net_edge(
    *,
    expected_return: float | None,
    horizon_days: int | None,
    reference_price: float,
    bid: float | None,
    ask: float | None,
    atr_bps: float | None,
    urgency: float,
    symbol: str,
    costs: SymbolCostModel | None = None,
    quote_age_seconds: float | None = None,
    direction: float = 1.0,
    reduce_only: bool = False,
) -> EdgeBreakdown:
    """Evaluate the all-in net-edge hurdle for one decision (SPEC-W2-04).

    Parameters
    ----------
    expected_return:
        Model return over ``horizon_days`` (fraction, e.g. ``0.012`` == 120 bps).
    horizon_days:
        Declared holding horizon. Must be a real ``int`` >= 1 for an entry; a
        missing/zero/negative/fractional horizon never becomes a silent ``1``.
    reference_price:
        Decision-time price (the mid the limit prices are shaped around).
    bid / ask:
        Live quote. Missing/crossed/non-positive -> FAIL CLOSED.
    atr_bps:
        Bar's true range in bps, for the volatility-scaled slippage term.
    urgency:
        Timing urgency in ``[0, 1]``. Below
        :data:`config.URGENCY_MARKETABLE_THRESHOLD` the entry is posted
        passively; at/above it the limit is priced marketable (never through
        the far touch).
    direction:
        ``+1`` for a long increase, ``-1`` for a short increase. A short profits
        when the price falls, so its directional edge is the negated return.
    reduce_only:
        Exits/risk reductions are always allowed, never gated and always
        marketable (a de-risking order must not fail to fill because the book
        moved).
    quote_age_seconds:
        Age of the quote. The default is ``None`` -- an OMITTED age is unknown
        age, which is treated as stale (never as freshly 0s old). Callers that
        genuinely know the age must say ``0.0`` (SPEC-W2-04 I3, fail closed).

    Returns
    -------
    EdgeBreakdown
        Never raises for bad *market* input (returns ``allowed=False`` with a
        named reason). Invalid *cost-model* configuration still raises, because
        that is a programming error, not a market condition.
    """
    model = costs if costs is not None else DEFAULT_SYMBOL_COST_MODEL
    if not isinstance(model, SymbolCostModel):
        raise TypeError("costs must be a SymbolCostModel instance.")
    # SPEC-W2-04 I1: the per-day floor is UNIVERSAL -- ``MIN_TRADE_EDGE_BPS``
    # for every symbol and every caller, scaled ONLY by the declared horizon.
    # A per-symbol override (the retired ``min_edge_bps_per_day``) let a cash
    # rotation clear a hurdle no equity entry would (1 bp/day vs 10), so it is
    # gone. Read LIVE from config so a deployment change is visible immediately.
    min_edge_per_day = float(config.MIN_TRADE_EDGE_BPS)

    reasons: list[str] = []
    direction_value = -1.0 if float(direction) < 0.0 else 1.0

    horizon = (
        int(horizon_days)
        if isinstance(horizon_days, int)
        and not isinstance(horizon_days, bool)
        and horizon_days >= 1
        else None
    )
    if horizon is None:
        reasons.append("invalid_horizon")
        horizon_value = 0
    else:
        horizon_value = horizon

    expected = _finite_or_none(expected_return)
    if expected is None:
        reasons.append("invalid_expected_return")
        expected_return_bps = float("nan")
    else:
        expected_return_bps = _round_bps(direction_value * expected * BPS_PER_UNIT)

    reference = _finite_or_none(reference_price)
    if reference is None or reference <= 0.0:
        reasons.append("invalid_reference_price")
        reference = None

    # -- quote validation: a missing quote can never look free -------------
    bid_value = _finite_or_none(bid)
    ask_value = _finite_or_none(ask)
    quote_present = (
        bid_value is not None
        and ask_value is not None
        and bid_value > 0.0
        and ask_value > 0.0
    )
    quote_crossed = False
    if quote_present:
        quote_crossed = ask_value < bid_value
    else:
        reasons.append("missing_quote")
    if quote_crossed:
        reasons.append("crossed_quote")

    age = _finite_or_none(quote_age_seconds)
    # I3: a NEGATIVE age means the quote is stamped in the future (clock skew or
    # a forged timestamp). That is not a fresh quote; it is an unprovable one,
    # so it fails closed with ``stale_quote`` exactly like an omitted age.
    stale = age is None or age < 0.0 or age > float(config.MAX_DATA_STALENESS_SECONDS)
    if quote_present and not quote_crossed and stale:
        reasons.append("stale_quote")

    usable_quote = quote_present and not quote_crossed
    shape = shape_limit_prices_and_costs(
        bid=bid_value,
        ask=ask_value,
        reference_price=reference,
        atr_bps=atr_bps,
        symbol=symbol,
        costs=model,
        urgency=urgency,
    )
    mid = shape.mid
    spread_bps = shape.spread_bps
    half_spread_bps = shape.half_spread_bps
    commission_rt = shape.commission_bps_round_trip
    slippage_rt = shape.slippage_bps_round_trip
    safety_margin = shape.safety_margin_bps
    all_in_cost = shape.all_in_cost_bps
    net_edge = (
        _round_bps(expected_return_bps - all_in_cost)
        if math.isfinite(expected_return_bps) and math.isfinite(all_in_cost)
        else float("nan")
    )

    # -- limit prices: passive vs marketable, never outside the book -------
    limit_buy: float | None = shape.limit_price_buy
    limit_sell: float | None = shape.limit_price_sell
    if not usable_quote:
        style_reason = "no_quote_limit"
    else:
        style_reason = "passive_limit" if shape.passive else "marketable_limit"

    reconstructible = dict(
        symbol=str(symbol),
        bid=shape.bid,
        ask=shape.ask,
        atr_bps=_finite_or_none(atr_bps),
        quote_age_seconds=_finite_or_none(quote_age_seconds),
        venue_fee_bps_round_trip=shape.venue_fee_bps_round_trip,
        urgency=float(urgency),
        direction=direction_value,
        reference_price=(
            float(reference) if reference is not None else float("nan")
        ),
        # The thresholds THIS verdict was judged against (I5). Read live, so a
        # config change is visible in the very next breakdown rather than only
        # after a process restart. ``min_edge_bps_per_day`` is the UNIVERSAL
        # entry floor (I1) -- no instrument class may declare a weaker one.
        min_edge_bps_per_day=min_edge_per_day,
        max_spread_bps=float(config.MAX_SPREAD_BPS),
        max_quote_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS),
        passive_offset_bps=float(config.PASSIVE_OFFSET_BPS),
        urgency_marketable_threshold=float(config.URGENCY_MARKETABLE_THRESHOLD),
        marketable_max_spread_bps=float(config.MARKETABLE_MAX_SPREAD_BPS),
    )

    if reduce_only:
        # I4: de-risking is never blocked by the hurdle. The order may be a
        # market order (a reduction must not fail to fill on a moved book).
        # The quote diagnostics are kept for forensics -- they just do not veto.
        # A reduction has no horizon/return by definition, so those two do not
        # apply and are not reported.
        reasons = [
            "reduce_only",
            *(
                reason
                for reason in reasons
                if reason
                in {"missing_quote", "crossed_quote", "stale_quote", "invalid_reference_price"}
            ),
        ]
        return EdgeBreakdown(
            expected_return_bps=expected_return_bps,
            horizon_days=horizon_value,
            half_spread_bps=half_spread_bps,
            commission_bps_round_trip=commission_rt,
            slippage_bps_round_trip=slippage_rt,
            safety_margin_bps=safety_margin,
            all_in_cost_bps=all_in_cost,
            net_edge_bps=net_edge,
            allowed=True,
            limit_price_buy=limit_buy,
            limit_price_sell=limit_sell,
            order_style="market",
            reasons=tuple(reasons),
            **reconstructible,
        )

    # -- entry verdict ------------------------------------------------------
    if horizon is not None and math.isfinite(expected_return_bps):
        # SPEC-W7-01 item 7: the fixed edge floor is charged ONCE per round
        # trip; a longer hold instead pays the opportunity carry of capital
        # being unavailable for redeployment (~3.8%/yr == 1.5 bps/day), floored
        # by the one-off minimum. The all-in round-trip cost is likewise paid
        # once. This replaces the old ``MIN_TRADE_EDGE_BPS * horizon_days``
        # per-day charge (which demanded 100 bps for a 10-day hold).
        carry_or_min = max(
            float(min_edge_per_day),
            float(config.OPPORTUNITY_CARRY_BPS_DAY) * horizon,
        )
        minimum_edge = (
            float(all_in_cost) + carry_or_min
            if math.isfinite(float(all_in_cost))
            else carry_or_min
        )
        if expected_return_bps < minimum_edge:
            reasons.append("below_min_edge")
        if math.isfinite(net_edge) and not net_edge > 0.0:
            # Strictly positive: exactly break-even is not worth the risk. A
            # NaN net edge (missing/crossed book) is already named by the quote
            # failure and is not double-reported as a cost verdict.
            reasons.append("net_edge_not_positive")
    # ``+ 1e-9`` is a float-noise tolerance: a quote priced EXACTLY at the
    # maximum spread sits on the boundary and must be allowed, while a genuinely
    # wider book is refused.
    if usable_quote and spread_bps > float(config.MAX_SPREAD_BPS) + 1e-9:
        reasons.append("spread_above_max")

    # A stale quote is only fatal when it is otherwise usable; a missing quote is
    # already fatal and must not be double-reported.
    allowed = not reasons
    return EdgeBreakdown(
        expected_return_bps=expected_return_bps,
        horizon_days=horizon_value,
        half_spread_bps=half_spread_bps,
        commission_bps_round_trip=commission_rt,
        slippage_bps_round_trip=slippage_rt,
        safety_margin_bps=safety_margin,
        all_in_cost_bps=all_in_cost,
        net_edge_bps=net_edge,
        allowed=allowed,
        limit_price_buy=limit_buy,
        limit_price_sell=limit_sell,
        order_style="limit",
        reasons=tuple(reasons) if reasons else (style_reason,),
        **reconstructible,
    )


def _round_price(value: float) -> float:
    """Round a limit price to a stable, tick-friendly number of decimals."""
    return round(float(value), 10)
