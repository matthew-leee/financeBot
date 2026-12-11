"""All-in net-edge hurdle and single shared cost formula (SPEC-W2-04/W2-07).

Rebuilt with total finiteness & fail-closed invariants:
  - Uses shared canonical_symbol / is_crypto_asset from src.primitives.
  - Non-finite urgency stays passive (never silently flips to marketable_limit!).
  - Non-finite or zero direction fails closed (never silently defaults to +1.0 long!).
  - reduce_only exits always bypass the entry hurdle and use market orders.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal, Mapping

import numpy as np
import pandas as pd

import config
from src.primitives import (
    canonical_symbol,
    finite_or_none,
    is_crypto_asset,
    quantize_equity_limit_price,
    require_nonnegative,
)

BPS_PER_UNIT = 1e4
_ROUND_DIGITS = 6
ATR_LOOKBACK_BARS: int = 14
OrderStyle = Literal["limit", "market"]


def _round_bps(value: float) -> float:
    if value is None or not math.isfinite(value):
        return float("nan")
    return round(float(value), _ROUND_DIGITS)


def _round_price(value: float) -> float:
    return round(float(value), 10)


def _normalized_symbol(symbol: object) -> str:
    return canonical_symbol(symbol)


def _is_crypto_symbol(symbol: object) -> bool:
    return is_crypto_asset(symbol)


def all_in_round_trip_cost_bps(
    *,
    spread_bps: float,
    commission_bps_per_side: float,
    slippage_bps_per_side: float,
    safety_margin_bps: float = 0.0,
    venue_fee_bps_per_side: float = 0.0,
) -> float:
    """Single all-in round-trip cost formula in bps of notional."""
    spread = require_nonnegative(spread_bps, "spread_bps")
    commission = require_nonnegative(commission_bps_per_side, "commission_bps_per_side")
    slippage = require_nonnegative(slippage_bps_per_side, "slippage_bps_per_side")
    safety = require_nonnegative(safety_margin_bps, "safety_margin_bps")
    venue = require_nonnegative(venue_fee_bps_per_side, "venue_fee_bps_per_side")
    return _round_bps(spread + 2.0 * commission + 2.0 * slippage + 2.0 * venue + safety)


def slippage_per_side_bps(
    atr_bps: float | None,
    *,
    min_bps: float = config.SLIPPAGE_MIN_BPS,
    k_atr: float = config.SLIPPAGE_ATR_COEFF,
) -> float:
    """One-way slippage: max(min_bps, k_atr * atr_bps), never zero."""
    floor = require_nonnegative(min_bps, "min_bps")
    coeff = require_nonnegative(k_atr, "k_atr")
    atr = finite_or_none(atr_bps)
    atr = 0.0 if atr is None or atr < 0.0 else atr
    return _round_bps(max(floor, coeff * atr))


slippage_bps_one_way = slippage_per_side_bps


def cap_quantity_by_participation(
    quantity: float,
    bar_volume: float | None,
    max_participation_pct: float = config.MAX_PARTICIPATION_PCT,
) -> float:
    qty = require_nonnegative(quantity, "quantity")
    pct = require_nonnegative(max_participation_pct, "max_participation_pct")
    volume = finite_or_none(bar_volume)
    if volume is None:
        return float(qty)
    if volume < 0.0:
        raise ValueError(f"bar_volume must be >= 0, got {volume!r}")
    if volume == 0.0:
        return 0.0
    return float(min(qty, volume * pct))


def true_range_bps_series(frame: pd.DataFrame) -> pd.Series | None:
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return None
    if "atr_bps" in frame.columns:
        atr = pd.to_numeric(frame["atr_bps"], errors="coerce").astype(float)
        return atr.where(np.isfinite(atr) & (atr >= 0.0))
    if not {"high", "low", "close"} <= set(frame.columns):
        return None
    high = pd.to_numeric(frame["high"], errors="coerce").astype(float)
    low = pd.to_numeric(frame["low"], errors="coerce").astype(float)
    close = pd.to_numeric(frame["close"], errors="coerce").astype(float)
    prev_close = close.shift(1)
    ranges = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    bps = ranges / close.where(close > 0.0) * BPS_PER_UNIT
    valid = np.isfinite(high) & np.isfinite(low) & (high >= low) & np.isfinite(close) & (close > 0.0)
    return bps.where(valid & np.isfinite(bps))


def causal_atr_series(frame: pd.DataFrame, lookback: int = ATR_LOOKBACK_BARS) -> pd.Series:
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.Series(dtype=float)
    ranges = true_range_bps_series(frame)
    if ranges is None:
        return pd.Series(np.nan, index=frame.index, dtype=float)
    rolling = ranges.rolling(max(2, int(lookback)), min_periods=2).mean().astype(float)
    return rolling.where(np.isfinite(ranges))


def causal_atr_bps(
    frame: pd.DataFrame,
    as_of: object | None = None,
    lookback: int = ATR_LOOKBACK_BARS,
) -> float | None:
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
    if isinstance(value, pd.Series):
        value = value.iloc[-1] if not value.empty else float("nan")
    return finite_or_none(value)


@dataclass(frozen=True)
class SymbolCostModel:
    commission_bps: float = config.EQUITY_COMMISSION_BPS
    slippage_min_bps: float = config.SLIPPAGE_MIN_BPS
    k_atr: float = config.SLIPPAGE_ATR_COEFF
    safety_margin_bps: float = config.TRADE_SAFETY_MARGIN_BPS
    venue_fee_bps: float = config.DEFAULT_VENUE_FEE_BPS
    ai_cost_per_decision_usd: float = config.AI_COST_PER_DECISION_USD
    per_symbol_commission_bps: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        require_nonnegative(self.commission_bps, "commission_bps")
        require_nonnegative(self.slippage_min_bps, "slippage_min_bps")
        require_nonnegative(self.k_atr, "k_atr")
        require_nonnegative(self.safety_margin_bps, "safety_margin_bps")
        require_nonnegative(self.venue_fee_bps, "venue_fee_bps")
        require_nonnegative(self.ai_cost_per_decision_usd, "ai_cost_per_decision_usd")
        per_symbol = {
            str(sym): require_nonnegative(val, f"per_symbol_commission_bps[{sym!r}]")
            for sym, val in dict(self.per_symbol_commission_bps).items()
        }
        object.__setattr__(self, "per_symbol_commission_bps", per_symbol)

    def commission_bps_for(self, symbol: str) -> float:
        override = self.per_symbol_commission_bps.get(str(symbol))
        if override is None:
            wanted = _normalized_symbol(symbol)
            for candidate, value in self.per_symbol_commission_bps.items():
                if _normalized_symbol(candidate) == wanted:
                    override = value
                    break
        if override is not None:
            return float(override)
        if float(self.commission_bps) == float(config.EQUITY_COMMISSION_BPS) and _is_crypto_symbol(symbol):
            return float(config.CRYPTO_COMMISSION_BPS)
        return float(self.commission_bps)

    def slippage_bps_one_way(self, atr_bps: float | None) -> float:
        return slippage_per_side_bps(atr_bps, min_bps=self.slippage_min_bps, k_atr=self.k_atr)

    def all_in_round_trip_bps(
        self, *, spread_bps: float, atr_bps: float | None = None, symbol: str = ""
    ) -> float:
        return all_in_round_trip_cost_bps(
            spread_bps=spread_bps,
            commission_bps_per_side=self.commission_bps_for(symbol),
            slippage_bps_per_side=self.slippage_bps_one_way(atr_bps),
            safety_margin_bps=self.safety_margin_bps,
            venue_fee_bps_per_side=self.venue_fee_bps,
        )

    def cost_inputs(self) -> dict:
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


@dataclass(frozen=True)
class EdgeBreakdown:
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
    symbol: str = ""
    bid: float | None = None
    ask: float | None = None
    atr_bps: float | None = None
    quote_age_seconds: float | None = None
    venue_fee_bps_round_trip: float = 0.0
    urgency: float = 0.0
    direction: float = 1.0
    reference_price: float = float("nan")
    min_edge_bps_per_day: float = float(config.MIN_TRADE_EDGE_BPS)
    max_spread_bps: float = float(config.MAX_SPREAD_BPS)
    max_quote_age_seconds: float = float(config.MAX_DATA_STALENESS_SECONDS)
    passive_offset_bps: float = float(config.PASSIVE_OFFSET_BPS)
    urgency_marketable_threshold: float = float(config.URGENCY_MARKETABLE_THRESHOLD)
    marketable_max_spread_bps: float = float(config.MARKETABLE_MAX_SPREAD_BPS)

    @property
    def mid_price(self) -> float | None:
        bid = finite_or_none(self.bid)
        ask = finite_or_none(self.ask)
        if bid is None or ask is None or bid <= 0.0 or ask <= 0.0 or ask < bid:
            return None
        return (bid + ask) / 2.0

    @property
    def spread_bps(self) -> float:
        return _round_bps(2.0 * self.half_spread_bps) if math.isfinite(self.half_spread_bps) else float("nan")

    def as_dict(self) -> dict:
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

    def to_dict(self) -> dict:
        return self.as_dict()


@dataclass(frozen=True)
class LimitShape:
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
    model = costs if costs is not None else DEFAULT_SYMBOL_COST_MODEL
    if not isinstance(model, SymbolCostModel):
        raise TypeError("costs must be a SymbolCostModel instance.")
    reference = finite_or_none(reference_price)
    if reference is not None and reference <= 0.0:
        reference = None
    bid_val = finite_or_none(bid)
    ask_val = finite_or_none(ask)
    usable_quote = bool(bid_val is not None and ask_val is not None and bid_val > 0.0 and ask_val >= bid_val)

    if usable_quote:
        assert bid_val is not None and ask_val is not None
        mid = (bid_val + ask_val) / 2.0
        spread_bps = (ask_val - bid_val) / mid * BPS_PER_UNIT
        half_spread_bps = _round_bps(spread_bps / 2.0)
        all_in_cost = model.all_in_round_trip_bps(spread_bps=spread_bps, atr_bps=atr_bps, symbol=symbol)
    else:
        mid = reference
        spread_bps = float("nan")
        half_spread_bps = float("nan")
        all_in_cost = float("nan")

    urg = finite_or_none(urgency)
    passive_buy = marketable_buy = passive_sell = marketable_sell = None
    limit_buy = limit_sell = None
    # INV-14: Non-finite urgency ALWAYS defaults passive (never silently flips to marketable!).
    passive = True
    if usable_quote and mid is not None and mid > 0.0:
        assert bid_val is not None and ask_val is not None
        offset = float(config.PASSIVE_OFFSET_BPS) / BPS_PER_UNIT
        passive_buy = mid * (1.0 - offset)
        marketable_buy = min(ask_val, mid * (1.0 + offset))
        passive_sell = mid * (1.0 + offset)
        marketable_sell = max(bid_val, mid * (1.0 - offset))
        passive = (
            urg is None
            or urg < float(config.URGENCY_MARKETABLE_THRESHOLD)
            or spread_bps > float(config.MARKETABLE_MAX_SPREAD_BPS)
        )
        passive_buy = quantize_equity_limit_price(passive_buy, "buy", symbol=symbol)
        marketable_buy = quantize_equity_limit_price(marketable_buy, "buy", symbol=symbol)
        passive_sell = quantize_equity_limit_price(passive_sell, "sell", symbol=symbol)
        marketable_sell = quantize_equity_limit_price(marketable_sell, "sell", symbol=symbol)
        limit_buy = passive_buy if passive else marketable_buy
        limit_sell = passive_sell if passive else marketable_sell

    return LimitShape(
        bid=bid_val,
        ask=ask_val,
        reference_price=reference,
        mid=mid,
        spread_bps=spread_bps,
        half_spread_bps=half_spread_bps,
        passive_limit_price_buy=passive_buy,
        marketable_limit_price_buy=marketable_buy,
        passive_limit_price_sell=passive_sell,
        marketable_limit_price_sell=marketable_sell,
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
    """Evaluate all-in net-edge hurdle; fail closed on any non-finite/missing market input."""
    model = costs if costs is not None else DEFAULT_SYMBOL_COST_MODEL
    if not isinstance(model, SymbolCostModel):
        raise TypeError("costs must be a SymbolCostModel instance.")
    min_edge_per_day = float(config.MIN_TRADE_EDGE_BPS)
    reasons: list[str] = []

    # INV-14: Non-finite or zero direction fails closed (never silently defaults to +1.0!).
    dir_num = finite_or_none(direction)
    if dir_num is None or dir_num == 0.0:
        reasons.append("invalid_direction")
        direction_value = float("nan")
    else:
        direction_value = -1.0 if dir_num < 0.0 else 1.0

    urg_num = finite_or_none(urgency)
    if urg_num is None:
        reasons.append("invalid_urgency")

    horizon = (
        int(horizon_days)
        if isinstance(horizon_days, int) and not isinstance(horizon_days, bool) and horizon_days >= 1
        else None
    )
    if horizon is None:
        reasons.append("invalid_horizon")
        horizon_value = 0
    else:
        horizon_value = horizon

    expected = finite_or_none(expected_return)
    if expected is None or not math.isfinite(direction_value):
        if expected is None:
            reasons.append("invalid_expected_return")
        expected_return_bps = float("nan")
    else:
        expected_return_bps = _round_bps(direction_value * expected * BPS_PER_UNIT)

    reference = finite_or_none(reference_price)
    if reference is None or reference <= 0.0:
        reasons.append("invalid_reference_price")
        reference = None

    bid_val = finite_or_none(bid)
    ask_val = finite_or_none(ask)
    quote_present = bid_val is not None and ask_val is not None and bid_val > 0.0 and ask_val > 0.0
    quote_crossed = bool(quote_present and ask_val < bid_val)  # type: ignore[operator]
    if not quote_present:
        reasons.append("missing_quote")
    elif quote_crossed:
        reasons.append("crossed_quote")

    age = finite_or_none(quote_age_seconds)
    stale = age is None or age < 0.0 or age > float(config.MAX_DATA_STALENESS_SECONDS)
    if quote_present and not quote_crossed and stale:
        reasons.append("stale_quote")

    usable_quote = quote_present and not quote_crossed
    shape = shape_limit_prices_and_costs(
        bid=bid_val,
        ask=ask_val,
        reference_price=reference,
        atr_bps=atr_bps,
        symbol=symbol,
        costs=model,
        urgency=urg_num if urg_num is not None else float("nan"),
    )
    all_in_cost = shape.all_in_cost_bps
    net_edge = (
        _round_bps(expected_return_bps - all_in_cost)
        if math.isfinite(expected_return_bps) and math.isfinite(all_in_cost)
        else float("nan")
    )
    style_reason = "no_quote_limit" if not usable_quote else ("passive_limit" if shape.passive else "marketable_limit")

    reconstructible = dict(
        symbol=str(symbol),
        bid=shape.bid,
        ask=shape.ask,
        atr_bps=finite_or_none(atr_bps),
        quote_age_seconds=age,
        venue_fee_bps_round_trip=shape.venue_fee_bps_round_trip,
        urgency=urg_num if urg_num is not None else float("nan"),
        direction=direction_value,
        reference_price=float(reference) if reference is not None else float("nan"),
        min_edge_bps_per_day=min_edge_per_day,
        max_spread_bps=float(config.MAX_SPREAD_BPS),
        max_quote_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS),
        passive_offset_bps=float(config.PASSIVE_OFFSET_BPS),
        urgency_marketable_threshold=float(config.URGENCY_MARKETABLE_THRESHOLD),
        marketable_max_spread_bps=float(config.MARKETABLE_MAX_SPREAD_BPS),
    )

    if reduce_only:
        diag = [
            "reduce_only",
            *(r for r in reasons if r in {"missing_quote", "crossed_quote", "stale_quote", "invalid_reference_price"}),
        ]
        return EdgeBreakdown(
            expected_return_bps=expected_return_bps,
            horizon_days=horizon_value,
            half_spread_bps=shape.half_spread_bps,
            commission_bps_round_trip=shape.commission_bps_round_trip,
            slippage_bps_round_trip=shape.slippage_bps_round_trip,
            safety_margin_bps=shape.safety_margin_bps,
            all_in_cost_bps=all_in_cost,
            net_edge_bps=net_edge,
            allowed=True,
            limit_price_buy=shape.limit_price_buy,
            limit_price_sell=shape.limit_price_sell,
            order_style="market",
            reasons=tuple(diag),
            **reconstructible,
        )

    if horizon is not None and math.isfinite(expected_return_bps):
        carry_or_min = max(min_edge_per_day, float(config.OPPORTUNITY_CARRY_BPS_DAY) * horizon)
        minimum_edge = (float(all_in_cost) + carry_or_min) if math.isfinite(all_in_cost) else carry_or_min
        if expected_return_bps < minimum_edge:
            reasons.append("below_min_edge")
        if math.isfinite(net_edge) and not net_edge > 0.0:
            reasons.append("net_edge_not_positive")
    if usable_quote and shape.spread_bps > float(config.MAX_SPREAD_BPS) + 1e-9:
        reasons.append("spread_above_max")

    allowed = not reasons
    return EdgeBreakdown(
        expected_return_bps=expected_return_bps,
        horizon_days=horizon_value,
        half_spread_bps=shape.half_spread_bps,
        commission_bps_round_trip=shape.commission_bps_round_trip,
        slippage_bps_round_trip=shape.slippage_bps_round_trip,
        safety_margin_bps=shape.safety_margin_bps,
        all_in_cost_bps=all_in_cost,
        net_edge_bps=net_edge,
        allowed=allowed,
        limit_price_buy=shape.limit_price_buy,
        limit_price_sell=shape.limit_price_sell,
        order_style="limit",
        reasons=tuple(reasons) if reasons else (style_reason,),
        **reconstructible,
    )
