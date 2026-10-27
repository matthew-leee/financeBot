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

``src/replay.py::CostModel.round_trip_cost_bps`` imports the same function, so
the live hurdle and the research replay can never drift apart (I6).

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

import config

BPS_PER_UNIT = 1e4
"""One basis point expressed as a fraction (1 bps == 1e-4)."""

_ROUND_DIGITS = 6
"""All bps outputs are rounded to this many decimals (micro-basis-points)."""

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


def slippage_bps_one_way(
    atr_bps: float | None,
    *,
    min_bps: float = config.SLIPPAGE_MIN_BPS,
    k_atr: float = config.SLIPPAGE_ATR_COEFF,
) -> float:
    """One-way slippage: ``max(min_bps, k_atr * atr_bps)``, never zero.

    ``atr_bps`` is the bar's true range in bps. A missing/negative ATR falls back
    to the floor instead of to zero: we do not know the volatility, so we cannot
    claim the fill is free.
    """
    floor = _nonnegative("min_bps", min_bps)
    coefficient = _nonnegative("k_atr", k_atr)
    atr = _finite_or_none(atr_bps)
    atr = 0.0 if atr is None or atr < 0.0 else atr
    return _round_bps(max(floor, coefficient * atr))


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
    """
    qty = _nonnegative("quantity", quantity)
    pct = _nonnegative("max_participation_pct", max_participation_pct)
    volume = _finite_or_none(bar_volume)
    if volume is None:
        return float(qty)
    if volume <= 0.0:
        return 0.0
    return float(min(qty, volume * pct))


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
        """Per-side commission in bps, per-symbol override first."""
        return float(self.per_symbol_commission_bps.get(str(symbol), self.commission_bps))

    def slippage_bps_one_way(self, atr_bps: float | None) -> float:
        """Per-side slippage for this venue/volatility."""
        return slippage_bps_one_way(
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
        }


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
    quote_age_seconds: float | None = 0.0,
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
        Age of the quote. ``None`` means unknown age, which is treated as stale
        (never as freshly 0s old).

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
    stale = age is None or age > float(config.MAX_DATA_STALENESS_SECONDS)
    if quote_present and not quote_crossed and stale:
        reasons.append("stale_quote")

    usable_quote = quote_present and not quote_crossed
    if usable_quote:
        mid = (float(bid_value) + float(ask_value)) / 2.0
        spread_bps = (float(ask_value) - float(bid_value)) / mid * BPS_PER_UNIT
    else:
        mid = reference
        spread_bps = 0.0

    half_spread_bps = _round_bps(spread_bps / 2.0) if usable_quote else 0.0
    commission_rt = _round_bps(2.0 * model.commission_bps_for(symbol))
    slippage_one_way = model.slippage_bps_one_way(atr_bps)
    slippage_rt = _round_bps(2.0 * slippage_one_way)
    safety_margin = _round_bps(model.safety_margin_bps)
    all_in_cost = (
        model.all_in_round_trip_bps(
            spread_bps=spread_bps, atr_bps=atr_bps, symbol=symbol
        )
        if usable_quote
        else _round_bps(
            all_in_round_trip_cost_bps(
                spread_bps=0.0,
                commission_bps_per_side=model.commission_bps_for(symbol),
                slippage_bps_per_side=slippage_one_way,
                safety_margin_bps=model.safety_margin_bps,
                venue_fee_bps_per_side=model.venue_fee_bps,
            )
        )
    )
    net_edge = (
        _round_bps(expected_return_bps - all_in_cost)
        if math.isfinite(expected_return_bps)
        else float("nan")
    )

    # -- limit prices: passive vs marketable, never outside the book -------
    limit_buy: float | None = None
    limit_sell: float | None = None
    if mid is not None and mid > 0.0 and usable_quote:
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
        style_reason = "passive_limit" if passive else "marketable_limit"
    else:
        style_reason = "no_quote_limit"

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
        )

    # -- entry verdict ------------------------------------------------------
    if horizon is not None and math.isfinite(expected_return_bps):
        minimum_edge = float(config.MIN_TRADE_EDGE_BPS) * horizon
        if expected_return_bps < minimum_edge:
            reasons.append("below_min_edge")
        if not net_edge > 0.0:
            # Strictly positive: exactly break-even is not worth the risk.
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
    )


def _round_price(value: float) -> float:
    """Round a limit price to a stable, tick-friendly number of decimals."""
    return round(float(value), 10)
