"""Offensive Hyperliquid paper engine (SPEC-W7-03, FBOT-09/FBOT-12/RD-10).

The module is deliberately paper-pure.  It performs no network I/O, imports no
signing library, and can only account for simulated spot, perpetual, funding,
fee and collateral flows.  Sleeve 2A captures native spot+perp carry, sleeve 2B
runs carry-aligned time-series momentum, and sleeve 2C records shadow-only
alt-carry stress episodes that can never become live-eligible in Wave 7.
"""

from __future__ import annotations

import json
import math
import numbers
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.venues.hyperliquid_paper import (
    HYPERLIQUID_BASELINE_INTEREST_APR,
    HYPERLIQUID_NATIVE_SPOT_BASES,
    HYPERLIQUID_PERP_MAKER_FEE_BPS,
    HYPERLIQUID_PERP_TAKER_FEE_BPS,
    HYPERLIQUID_SPOT_MAKER_FEE_BPS,
    HYPERLIQUID_SPOT_TAKER_FEE_BPS,
    HyperliquidPayloadError,
    SpotPerpUniverseEntry,
    canonical_perp_base_for_spot,
    select_spot_perp_universe,
)

HL_OFFENSIVE_ENGINE_VERSION = "1.0.0"
HL_OFFENSIVE_SCHEMA_VERSION = "1.0.0"

SLEEVE_2A = "2A"
SLEEVE_2B = "2B"
SLEEVE_2C = "2C"
HL_SLEEVES: tuple[str, ...] = (SLEEVE_2A, SLEEVE_2B, SLEEVE_2C)

LIVE_WEIGHT_2A = 0.50
LIVE_WEIGHT_2B = 0.50
LIVE_WEIGHT_2C = 0.0

SLEEVE_2A_MIN_LEVERAGE = 2.0
SLEEVE_2A_MAX_LEVERAGE = 2.5
SLEEVE_2A_MIN_LIQ_BUFFER_PCT = 0.25
SLEEVE_2A_REBALANCE_TRIGGER_PCT = 0.15
SLEEVE_2A_REBALANCE_TARGET_PCT = 0.25
SLEEVE_2A_ENTRY_FUNDING_APR = 0.14
SLEEVE_2A_MIN_NET_CARRY_PCT = 0.0015
SLEEVE_2A_EXIT_FUNDING_APR = 0.05
SLEEVE_2A_EXIT_EMA_HOURS = 24
SLEEVE_2A_EXIT_NEGATIVE_FUNDING_HOURS = 6

SLEEVE_2B_BASE_UNIVERSE: tuple[str, ...] = HYPERLIQUID_NATIVE_SPOT_BASES
SLEEVE_2B_MAX_CONCURRENT = 3
SLEEVE_2B_MAX_RISK_PCT = 0.02
SLEEVE_2B_STOP_ATR_MULTIPLE = 3.0
SLEEVE_2B_MAX_PAYING_FUNDING_APR = 0.30
SLEEVE_2B_MAX_NOTIONAL_MULTIPLIER = 2.0
SLEEVE_2B_VOL_TARGET = 0.40
SLEEVE_2B_MAX_LEVERAGE = 2.0
SLEEVE_2B_EXPANDED_MAX_COUNT = 8
SLEEVE_2B_EXPANDED_MIN_OI_USD = 25_000_000.0

SLEEVE_2C_MAX_LEVERAGE = 1.25
SLEEVE_2C_LIVE_WEIGHT = 0.0
SLEEVE_2C_MIN_EPISODES = 30
SLEEVE_2C_MAX_WORST_STOP_MULTIPLE = 1.5
SLEEVE_2C_MAX_DRAWDOWN_PCT = 0.12

_BPS_PER_UNIT = 1e4
_HOURS_PER_YEAR = 24.0 * 365.0
_DAYS_PER_YEAR = 365.0
_TOLERANCE = 1e-9

def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number

def _positive(value: Any, name: str) -> float:
    number = _finite(value, name)
    if number <= 0.0:
        raise ValueError(f"{name} must be greater than zero")
    return number

def _nonnegative(value: Any, name: str) -> float:
    number = _finite(value, name)
    if number < 0.0:
        raise ValueError(f"{name} must be non-negative")
    return number

def _market_number(value: Any, name: str) -> float:
    """Coerce a venue JSON number (numeric string or real) fail-closed."""

    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number

def _maybe_finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, numbers.Real):
        return None
    number = float(value)
    return number if math.isfinite(number) else None

def _iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        if not value.strip():
            raise ValueError("timestamp string must be non-empty")
        return value
    if not isinstance(value, datetime):
        raise ValueError("timestamp must be a datetime or ISO string")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat()

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)

def _json_text(meta: Mapping[str, Any] | None) -> str:
    if meta is None:
        return "{}"
    if not isinstance(meta, Mapping):
        raise TypeError("meta must be a mapping or None")
    try:
        return json.dumps(
            dict(meta),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("meta must be JSON serialisable") from exc

def _short_liquidation_price(
    entry_price: float, leverage: float, maintenance_margin_rate: float
) -> float:
    return entry_price * (1.0 + 1.0 / leverage) / (1.0 + maintenance_margin_rate)

def _short_liquidation_price_for_margin(
    entry_price: float, notional_usd: float, margin_usd: float, maintenance_margin_rate: float
) -> float:
    """Exact isolated short liquidation price given current posted perp margin."""
    qty = notional_usd / entry_price
    return (margin_usd + qty * entry_price) / (qty * (1.0 + maintenance_margin_rate))

@dataclass(frozen=True)
class CarryEntryPlan:
    coin: str
    spot_pair: str
    spot_price: float
    perp_price: float
    notional_usd: float
    spot_qty: float
    perp_qty: float
    leverage: float
    margin_mode: str
    maintenance_margin_rate: float
    margin_required_usd: float
    liquidation_price: float
    liquidation_buffer_pct: float
    funding_ema_72h_apr: float
    spot_maker_fee_bps: float
    perp_maker_fee_bps: float
    expected_7d_funding_usd: float
    round_trip_fee_bps: float
    round_trip_spread_bps: float
    expected_7d_carry_usd: float
    expected_7d_carry_pct: float
    baseline_interest_apr: float
    excess_over_baseline_apr: float
    baseline_interest_7d_usd: float
    excess_carry_7d_usd: float
    authorized: bool
    reasons: tuple[str, ...]

    @property
    def liquidation_buffer_bps(self) -> float:
        return self.liquidation_buffer_pct * _BPS_PER_UNIT

    @property
    def round_trip_cost_bps(self) -> float:
        return self.round_trip_fee_bps + self.round_trip_spread_bps

@dataclass(frozen=True)
class CarryCollateralCheck:
    current_buffer_pct: float
    rebalance_required: bool
    top_up_usd: float
    new_margin_usd: float
    target_buffer_pct: float
    available_cash_usd: float
    can_fund: bool
    action: str
    reasons: tuple[str, ...]

    @property
    def current_buffer_bps(self) -> float:
        return self.current_buffer_pct * _BPS_PER_UNIT

@dataclass(frozen=True)
class CarrySimulationResult:
    coin: str
    entered: bool
    entry_hour: int | None
    exit_hour: int | None
    entry_spot_price: float
    exit_spot_price: float
    entry_perp_price: float
    exit_perp_price: float
    spot_qty: float
    perp_qty: float
    funding_usd: float
    baseline_interest_usd: float
    excess_over_baseline_usd: float
    fees_usd: float
    gross_pnl_usd: float
    net_pnl_usd: float
    final_equity_usd: float
    liquidated: bool
    liquidation_price: float | None
    exit_reason: str
    hours_held: int
    max_drawdown_pct: float

def plan_carry_entry(
    *,
    coin: str,
    spot_pair: str,
    spot_price: float,
    perp_price: float,
    funding_ema_72h_apr: float,
    notional_usd: float,
    sleeve_capital_usd: float,
    leverage: float = 2.0,
    margin_mode: str = "isolated",
    maintenance_margin_rate: float = 0.05,
    spread_bps: float = 2.0,
    spot_maker_fee_bps: float = HYPERLIQUID_SPOT_MAKER_FEE_BPS,
    perp_maker_fee_bps: float = HYPERLIQUID_PERP_MAKER_FEE_BPS,
    min_funding_apr: float = SLEEVE_2A_ENTRY_FUNDING_APR,
    min_net_carry_pct: float = SLEEVE_2A_MIN_NET_CARRY_PCT,
    allowed_coins: Sequence[str] | None = None,
) -> CarryEntryPlan:
    """Plan a long-spot / short-perp isolated carry position.

    Both legs carry the same notional and delta cancels exactly.  The entry
    gate requires the trailing 72h funding EMA at or above 14% APR and a
    positive seven-day carry after the full round-trip maker fee and spread
    schedule.  Cross margin, out-of-bounds leverage, a sub-25% liquidation
    buffer or insufficient sleeve capital all fail closed.
    """

    if not isinstance(coin, str) or not coin.strip():
        raise ValueError("coin must be a non-empty string")
    if not isinstance(spot_pair, str) or not spot_pair.strip():
        raise ValueError("spot_pair must be a non-empty string")
    base = coin.strip().upper()
    pair = spot_pair.strip().upper()
    if allowed_coins is None:
        allowed = HYPERLIQUID_NATIVE_SPOT_BASES
    elif isinstance(allowed_coins, (str, bytes)) or not isinstance(
        allowed_coins, Sequence
    ):
        raise TypeError("allowed_coins must be a sequence of coin strings or None")
    else:
        normalized: list[str] = []
        for entry in allowed_coins:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError("allowed_coins must contain non-empty strings")
            normalized.append(entry.strip().upper())
        allowed = tuple(normalized)
    spot = _positive(spot_price, "spot_price")
    perp = _positive(perp_price, "perp_price")
    funding_72h = _finite(funding_ema_72h_apr, "funding_ema_72h_apr")
    notional = _positive(notional_usd, "notional_usd")
    capital = _positive(sleeve_capital_usd, "sleeve_capital_usd")
    lev = _positive(leverage, "leverage")
    maintenance = _nonnegative(
        maintenance_margin_rate, "maintenance_margin_rate"
    )
    if maintenance >= 1.0:
        raise ValueError("maintenance_margin_rate must be below 1.0")
    spread = _nonnegative(spread_bps, "spread_bps")
    spot_fee = _nonnegative(spot_maker_fee_bps, "spot_maker_fee_bps")
    perp_fee = _nonnegative(perp_maker_fee_bps, "perp_maker_fee_bps")
    funding_hurdle = _finite(min_funding_apr, "min_funding_apr")
    carry_hurdle = _nonnegative(min_net_carry_pct, "min_net_carry_pct")
    if not isinstance(margin_mode, str):
        raise ValueError("margin_mode must be a string")

    pair_parts = pair.split("/")
    if len(pair_parts) == 2:
        try:
            pair_canonical = canonical_perp_base_for_spot(pair_parts[0])
        except ValueError:
            pair_canonical = ""
    else:
        pair_canonical = ""
    pair_matches = (
        len(pair_parts) == 2
        and pair_canonical == base
        and bool(pair_parts[1].strip())
    )
    spot_qty = notional / spot
    perp_qty = -spot_qty
    margin_required = notional + notional / lev
    liquidation = _short_liquidation_price(perp, lev, maintenance)
    buffer_pct = (liquidation - perp) / perp
    round_trip_fee_bps = 2.0 * (spot_fee + perp_fee)
    round_trip_spread_bps = 2.0 * spread
    expected_funding = notional * funding_72h * 7.0 / _DAYS_PER_YEAR
    expected_carry = expected_funding - (
        notional
        * (round_trip_fee_bps + round_trip_spread_bps)
        / _BPS_PER_UNIT
    )
    expected_carry_pct = expected_carry / notional
    baseline_7d = (
        notional * HYPERLIQUID_BASELINE_INTEREST_APR * 7.0 / _DAYS_PER_YEAR
    )

    reasons: list[str] = []
    if base not in allowed:
        reasons.append("coin_outside_carry_universe")
    if not pair_matches:
        reasons.append("spot_pair_mismatch")
    if not (
        SLEEVE_2A_MIN_LEVERAGE - _TOLERANCE
        <= lev
        <= SLEEVE_2A_MAX_LEVERAGE + _TOLERANCE
    ):
        reasons.append("leverage_out_of_bounds")
    if margin_mode.strip().lower() != "isolated":
        reasons.append("cross_margin_forbidden")
    if buffer_pct + _TOLERANCE < SLEEVE_2A_MIN_LIQ_BUFFER_PCT:
        reasons.append("liquidation_buffer_below_min")
    if funding_72h + _TOLERANCE < funding_hurdle:
        reasons.append("funding_below_entry_hurdle")
    if expected_carry_pct <= carry_hurdle + _TOLERANCE:
        reasons.append("net_carry_below_hurdle")
    if margin_required > capital + _TOLERANCE * max(1.0, capital):
        reasons.append("capital_exceeds_sleeve")

    return CarryEntryPlan(
        coin=base,
        spot_pair=pair,
        spot_price=spot,
        perp_price=perp,
        notional_usd=notional,
        spot_qty=spot_qty,
        perp_qty=perp_qty,
        leverage=lev,
        margin_mode=margin_mode.strip().lower(),
        maintenance_margin_rate=maintenance,
        margin_required_usd=margin_required,
        liquidation_price=liquidation,
        liquidation_buffer_pct=buffer_pct,
        funding_ema_72h_apr=funding_72h,
        spot_maker_fee_bps=spot_fee,
        perp_maker_fee_bps=perp_fee,
        expected_7d_funding_usd=expected_funding,
        round_trip_fee_bps=round_trip_fee_bps,
        round_trip_spread_bps=round_trip_spread_bps,
        expected_7d_carry_usd=expected_carry,
        expected_7d_carry_pct=expected_carry_pct,
        baseline_interest_apr=HYPERLIQUID_BASELINE_INTEREST_APR,
        excess_over_baseline_apr=(
            funding_72h - HYPERLIQUID_BASELINE_INTEREST_APR
        ),
        baseline_interest_7d_usd=baseline_7d,
        excess_carry_7d_usd=expected_carry - baseline_7d,
        authorized=not reasons,
        reasons=tuple(reasons),
    )

def check_carry_collateral(
    plan: CarryEntryPlan,
    *,
    mark_price: float,
    current_margin_usd: float,
    available_cash_usd: float,
    trigger_pct: float = SLEEVE_2A_REBALANCE_TRIGGER_PCT,
    target_pct: float = SLEEVE_2A_REBALANCE_TARGET_PCT,
) -> CarryCollateralCheck:
    """Check the isolated short-perp buffer and size a 15%-trigger top-up.

    A buffer at or below 15% requests additional isolated margin sized to
    restore a 25% buffer.  If the sleeve cannot fund the top-up, or the mark
    has already reached the liquidation price, the action fails closed to
    ``close`` instead of assuming collateral that is not present.
    """

    if not isinstance(plan, CarryEntryPlan):
        raise TypeError("plan must be a CarryEntryPlan")
    mark = _positive(mark_price, "mark_price")
    margin = _positive(current_margin_usd, "current_margin_usd")
    cash = _nonnegative(available_cash_usd, "available_cash_usd")
    trigger = _positive(trigger_pct, "trigger_pct")
    target = _positive(target_pct, "target_pct")
    if not 0.0 < trigger < target < 1.0:
        raise ValueError("collateral thresholds must satisfy 0 < trigger < target < 1")

    effective_liq = _short_liquidation_price_for_margin(
        plan.perp_price, plan.notional_usd, margin, plan.maintenance_margin_rate
    )
    buffer_pct = (effective_liq - mark) / mark
    if mark >= effective_liq:
        return CarryCollateralCheck(
            current_buffer_pct=buffer_pct,
            rebalance_required=False,
            top_up_usd=0.0,
            new_margin_usd=margin,
            target_buffer_pct=target,
            available_cash_usd=cash,
            can_fund=False,
            action="close",
            reasons=("liquidation_price_reached",),
        )
    if buffer_pct > trigger + _TOLERANCE:
        return CarryCollateralCheck(
            current_buffer_pct=buffer_pct,
            rebalance_required=False,
            top_up_usd=0.0,
            new_margin_usd=margin,
            target_buffer_pct=target,
            available_cash_usd=cash,
            can_fund=True,
            action="none",
            reasons=(),
        )

    target_liquidation = mark * (1.0 + target)
    perp_qty_abs = abs(plan.perp_qty)
    required_margin = perp_qty_abs * (
        target_liquidation * (1.0 + plan.maintenance_margin_rate) - plan.perp_price
    )
    top_up = max(0.0, required_margin - margin)
    if top_up <= cash + _TOLERANCE:
        return CarryCollateralCheck(
            current_buffer_pct=buffer_pct,
            rebalance_required=True,
            top_up_usd=top_up,
            new_margin_usd=margin + top_up,
            target_buffer_pct=target,
            available_cash_usd=cash,
            can_fund=True,
            action="top_up",
            reasons=("liquidation_buffer_at_or_below_trigger",),
        )
    return CarryCollateralCheck(
        current_buffer_pct=buffer_pct,
        rebalance_required=True,
        top_up_usd=top_up,
        new_margin_usd=margin,
        target_buffer_pct=target,
        available_cash_usd=cash,
        can_fund=False,
        action="close",
        reasons=("insufficient_collateral",),
    )

def _parse_carry_tick(
    tick: Mapping[str, Any], index: int
) -> tuple[float, float, float, float | None, float]:
    if not isinstance(tick, Mapping):
        raise TypeError(f"hourly tick {index} must be a mapping")
    spot = _positive(
        tick.get("spot_price", tick.get("spot")),
        f"ticks[{index}].spot_price",
    )
    mark = _positive(
        tick.get("mark_price", tick.get("mark")),
        f"ticks[{index}].mark_price",
    )
    funding = _finite(
        tick.get("funding_hourly", tick.get("funding")),
        f"ticks[{index}].funding_hourly",
    )
    ema_value = tick.get(
        "funding_ema_24h_apr",
        tick.get("funding_ema_24h", tick.get("ema_24h_apr")),
    )
    ema_24h = None if ema_value is None else _finite(
        ema_value, f"ticks[{index}].funding_ema_24h_apr"
    )
    hours = _positive(
        tick.get("hours_per_bar", tick.get("hours", 1.0)),
        f"ticks[{index}].hours_per_bar",
    )
    return spot, mark, funding, ema_24h, hours

def simulate_spot_perp_carry(
    plan: CarryEntryPlan,
    *,
    hourly_ticks: Sequence[Mapping[str, Any]],
    equity_usd: float,
) -> CarrySimulationResult:
    """Replay a 2A carry plan with hourly funding and exit hysteresis.

    Exits when the 24h funding EMA stays below 5% APR for 24 consecutive hours
    or after six consecutive negative funding hours.  A short-perp liquidation
    closes both legs at the planned isolated liquidation price.
    """

    if not isinstance(plan, CarryEntryPlan):
        raise TypeError("plan must be a CarryEntryPlan")
    if not plan.authorized:
        raise ValueError("carry plan is not authorized")
    equity = _positive(equity_usd, "equity_usd")
    parsed = [
        _parse_carry_tick(tick, index)
        for index, tick in enumerate(hourly_ticks)
    ]

    entry_fee = (
        plan.notional_usd
        * (plan.spot_maker_fee_bps + plan.perp_maker_fee_bps)
        / _BPS_PER_UNIT
    )
    funding_payments: list[float] = []
    baseline_payments: list[float] = []
    low_ema_hours = 0.0
    negative_hours = 0.0
    exit_index: int | None = None
    exit_reason = "end_of_replay"
    exit_spot = plan.spot_price
    exit_perp = plan.perp_price
    liquidated = False

    for index, (spot, mark, funding, ema_24h, hours) in enumerate(parsed):
        funding_payments.append(
            -plan.perp_qty * mark * funding * hours
        )
        baseline_payments.append(
            plan.notional_usd
            * HYPERLIQUID_BASELINE_INTEREST_APR
            * hours
            / _HOURS_PER_YEAR
        )
        if mark >= plan.liquidation_price:
            liquidated = True
            exit_index = index
            exit_reason = "liquidation"
            exit_spot = spot
            exit_perp = max(plan.liquidation_price, mark)
            break
        if ema_24h is not None and ema_24h < SLEEVE_2A_EXIT_FUNDING_APR:
            low_ema_hours += hours
        else:
            low_ema_hours = 0.0
        if funding < 0.0:
            negative_hours += hours
        else:
            negative_hours = 0.0
        if low_ema_hours >= SLEEVE_2A_EXIT_EMA_HOURS:
            exit_index = index
            exit_reason = "funding_ema_below_5pct_24h"
            exit_spot = spot
            exit_perp = mark
            break
        if negative_hours >= SLEEVE_2A_EXIT_NEGATIVE_FUNDING_HOURS:
            exit_index = index
            exit_reason = "six_consecutive_negative_funding_hours"
            exit_spot = spot
            exit_perp = mark
            break
        exit_spot = spot
        exit_perp = mark

    if parsed and exit_index is None:
        exit_index = len(parsed) - 1

    spot_pnl = plan.spot_qty * (exit_spot - plan.spot_price)
    perp_pnl = plan.perp_qty * (exit_perp - plan.perp_price)
    gross_pnl = spot_pnl + perp_pnl
    funding_usd = math.fsum(funding_payments)
    baseline_usd = math.fsum(baseline_payments)
    if liquidated:
        exit_fee = (
            plan.spot_qty * exit_spot * HYPERLIQUID_SPOT_TAKER_FEE_BPS
            + abs(plan.perp_qty)
            * exit_perp
            * HYPERLIQUID_PERP_TAKER_FEE_BPS
        ) / _BPS_PER_UNIT
    else:
        exit_fee = (
            plan.spot_qty * exit_spot * plan.spot_maker_fee_bps
            + abs(plan.perp_qty)
            * exit_perp
            * plan.perp_maker_fee_bps
        ) / _BPS_PER_UNIT
    total_fees = entry_fee + exit_fee
    net_pnl = gross_pnl + funding_usd - total_fees

    peak = equity
    max_drawdown = 0.0
    active_slice = parsed[: exit_index + 1] if exit_index is not None else []
    for index, (spot, mark, _funding, _ema, _hours) in enumerate(active_slice):
        mark_equity = (
            equity
            + plan.spot_qty * (spot - plan.spot_price)
            + plan.perp_qty * (mark - plan.perp_price)
            + math.fsum(funding_payments[: index + 1])
            - entry_fee
        )
        peak = max(peak, mark_equity)
        if peak > 0.0:
            max_drawdown = max(max_drawdown, (peak - mark_equity) / peak)

    return CarrySimulationResult(
        coin=plan.coin,
        entered=True,
        entry_hour=0 if parsed else None,
        exit_hour=exit_index,
        entry_spot_price=plan.spot_price,
        exit_spot_price=exit_spot,
        entry_perp_price=plan.perp_price,
        exit_perp_price=exit_perp,
        spot_qty=plan.spot_qty,
        perp_qty=plan.perp_qty,
        funding_usd=funding_usd,
        baseline_interest_usd=baseline_usd,
        excess_over_baseline_usd=funding_usd - baseline_usd,
        fees_usd=total_fees,
        gross_pnl_usd=gross_pnl,
        net_pnl_usd=net_pnl,
        final_equity_usd=equity + net_pnl,
        liquidated=liquidated,
        liquidation_price=plan.liquidation_price if liquidated else None,
        exit_reason=exit_reason,
        hours_held=0 if exit_index is None else exit_index + 1,
        max_drawdown_pct=max_drawdown,
    )

@dataclass(frozen=True)
class TsmomUniverseEntry:
    coin: str
    mark_price: float
    open_interest_usd: float
    base_universe: bool
    replay_sharpe: float | None

@dataclass(frozen=True)
class TsmomSignal:
    direction: int
    raw_score: float | None
    sigma_ann: float | None
    notional_multiplier: float
    valid: bool
    reasons: tuple[str, ...]

@dataclass(frozen=True)
class CrowdingDecision:
    allowed: bool
    size_multiplier: float
    paying_funding_apr: float
    reasons: tuple[str, ...]

@dataclass(frozen=True)
class TsmomEntryPlan:
    coin: str
    direction: int
    sleeve_capital_usd: float
    reference_price: float
    entry_limit_price: float
    sigma_ann: float | None
    raw_score: float | None
    vol_multiplier: float
    crowding_multiplier: float
    notional_multiplier: float
    notional_usd: float
    leverage: float
    margin_mode: str
    margin_required_usd: float
    spread_bps: float
    atr_bps: float
    stop_distance_pct: float
    stop_price: float
    risk_usd: float
    risk_pct: float
    risk_capped: bool
    maker_fee_bps: float
    taker_stop_fee_bps: float
    entry_fill_mode: str
    exit_fill_mode: str
    authorized: bool
    reasons: tuple[str, ...]

def select_tsmom_universe(
    contexts: Mapping[str, Mapping[str, Any]],
    replay_sharpe_by_coin: Mapping[str, float] | None = None,
    *,
    expanded_min_oi_usd: float = SLEEVE_2B_EXPANDED_MIN_OI_USD,
    max_total: int = SLEEVE_2B_EXPANDED_MAX_COUNT,
) -> tuple[TsmomUniverseEntry, ...]:
    """Select the base 2B majors plus replay-gated top-OI expansions.

    BTC/ETH/SOL/HYPE are always the base universe when their context is valid.
    Additional perps are considered only from the top eight by open interest,
    with at least $25M OI, and only when their supplied replay Sharpe strictly
    exceeds both zero and the best base-universe replay Sharpe.
    """

    if not isinstance(contexts, Mapping):
        raise TypeError("contexts must be a mapping of coin to asset context")
    if replay_sharpe_by_coin is not None and not isinstance(
        replay_sharpe_by_coin, Mapping
    ):
        raise TypeError("replay_sharpe_by_coin must be a mapping or None")
    min_oi = _nonnegative(expanded_min_oi_usd, "expanded_min_oi_usd")
    if isinstance(max_total, bool) or not isinstance(max_total, int) or max_total <= 0:
        raise ValueError("max_total must be a positive integer")
    replay: dict[str, float | None] = {}
    if replay_sharpe_by_coin is not None:
        for key, value in replay_sharpe_by_coin.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("replay Sharpe keys must be non-empty strings")
            replay[key.strip().upper()] = _maybe_finite(value)

    valid: dict[str, tuple[float, float]] = {}
    for key, context in contexts.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("context keys must be non-empty strings")
        if not isinstance(context, Mapping):
            raise HyperliquidPayloadError("asset context must be an object")
        coin = key.strip().upper()
        try:
            mark = _market_number(
                context.get("markPx"), f"contexts[{coin}].markPx"
            )
            oi_coin = _market_number(
                context.get("openInterest"),
                f"contexts[{coin}].openInterest",
            )
        except ValueError:
            continue
        if mark <= 0.0 or oi_coin < 0.0:
            continue
        valid[coin] = (mark, oi_coin * mark)

    base_entries: list[TsmomUniverseEntry] = []
    for coin in SLEEVE_2B_BASE_UNIVERSE:
        if coin not in valid:
            continue
        mark, oi_usd = valid[coin]
        base_entries.append(
            TsmomUniverseEntry(
                coin=coin,
                mark_price=mark,
                open_interest_usd=oi_usd,
                base_universe=True,
                replay_sharpe=replay.get(coin),
            )
        )
    base_sharpes = [
        entry.replay_sharpe
        for entry in base_entries
        if entry.replay_sharpe is not None
    ]
    baseline_sharpe = max(base_sharpes) if base_sharpes else 0.0

    ranked = sorted(
        valid.items(), key=lambda item: (-item[1][1], item[0])
    )
    top_by_oi = [coin for coin, _values in ranked[:SLEEVE_2B_EXPANDED_MAX_COUNT]]
    expanded: list[TsmomUniverseEntry] = []
    for coin in top_by_oi:
        if coin in SLEEVE_2B_BASE_UNIVERSE:
            continue
        if len(base_entries) + len(expanded) >= max_total:
            break
        mark, oi_usd = valid[coin]
        sharpe = replay.get(coin)
        if oi_usd + _TOLERANCE < min_oi:
            continue
        if sharpe is None or sharpe <= 0.0:
            continue
        if sharpe <= baseline_sharpe + _TOLERANCE:
            continue
        expanded.append(
            TsmomUniverseEntry(
                coin=coin,
                mark_price=mark,
                open_interest_usd=oi_usd,
                base_universe=False,
                replay_sharpe=sharpe,
            )
        )
    return tuple(base_entries + expanded)

def tsmom_signal(
    r_20: float | None, r_60: float | None, sigma_ann: float | None
) -> TsmomSignal:
    """Return ``sign(0.5*r_20 + 0.5*r_60)`` with vol-targeted notional."""

    reasons: list[str] = []
    r20 = _maybe_finite(r_20)
    r60 = _maybe_finite(r_60)
    sigma = _maybe_finite(sigma_ann)
    if r20 is None:
        reasons.append("missing_r_20")
    if r60 is None:
        reasons.append("missing_r_60")
    if sigma is None or sigma <= 0.0:
        reasons.append("sigma_non_positive")
    if reasons:
        return TsmomSignal(
            direction=0,
            raw_score=None,
            sigma_ann=sigma,
            notional_multiplier=0.0,
            valid=False,
            reasons=tuple(reasons),
        )
    raw_score = 0.5 * r20 + 0.5 * r60
    if not math.isfinite(raw_score):
        return TsmomSignal(
            direction=0,
            raw_score=None,
            sigma_ann=sigma,
            notional_multiplier=0.0,
            valid=False,
            reasons=("raw_score_non_finite",),
        )
    direction = 1 if raw_score > 0.0 else (-1 if raw_score < 0.0 else 0)
    multiplier = min(
        SLEEVE_2B_MAX_NOTIONAL_MULTIPLIER, SLEEVE_2B_VOL_TARGET / sigma
    )
    return TsmomSignal(
        direction=direction,
        raw_score=raw_score,
        sigma_ann=sigma,
        notional_multiplier=multiplier,
        valid=True,
        reasons=() if direction != 0 else ("flat_signal",),
    )

def evaluate_crowding(
    direction: int,
    funding_apr: float,
    *,
    gpr_shock_z: float | None = None,
    oi_zscore_14d: float | None = None,
    crypto_crowding_regime: str | None = None,
) -> CrowdingDecision:
    """Apply funding, GPR, OI-z and System 1 anti-crowding vetoes.

    A long paying more than 30% APR funding (or a short paying more than 30%
    APR on the negative side) is skipped.  GPR shock z >= 2, OI z >= 3 and a
    directional System 1 squeeze veto block the entry; intermediate shock
    levels halve the entry notional.
    """

    if isinstance(direction, bool) or direction not in (-1, 0, 1):
        raise ValueError("direction must be -1, 0 or 1")
    funding = _finite(funding_apr, "funding_apr")
    paying = direction * funding
    vetoes: list[str] = []
    notes: list[str] = []
    multiplier = 1.0

    if direction == 0:
        return CrowdingDecision(
            allowed=False,
            size_multiplier=0.0,
            paying_funding_apr=0.0,
            reasons=("flat_direction",),
        )
    if paying > SLEEVE_2B_MAX_PAYING_FUNDING_APR:
        vetoes.append("paying_funding_above_30pct_apr")

    if gpr_shock_z is not None:
        gpr = _maybe_finite(gpr_shock_z)
        if gpr is None:
            vetoes.append("invalid_gpr_shock")
        elif gpr >= 2.0:
            vetoes.append("gpr_shock_veto")
        elif gpr >= 1.0:
            multiplier *= 0.5
            notes.append("gpr_shock_modulation")

    if oi_zscore_14d is not None:
        oi_score = _maybe_finite(oi_zscore_14d)
        if oi_score is None:
            vetoes.append("invalid_oi_zscore")
        elif oi_score >= 3.0:
            vetoes.append("oi_zscore_crowding_veto")
        elif oi_score >= 2.0:
            multiplier *= 0.5
            notes.append("oi_zscore_crowding_modulation")

    if crypto_crowding_regime is not None:
        regime_value = crypto_crowding_regime
        if isinstance(regime_value, Mapping):
            regime_value = regime_value.get("decision")
        if not isinstance(regime_value, str):
            regime_value = getattr(regime_value, "decision", None)
        if not isinstance(regime_value, str):
            vetoes.append("invalid_system1_regime")
        else:
            regime = regime_value.strip().lower()
            if regime in ("", "abstain"):
                pass
            elif regime == "squeeze_up":
                if direction < 0:
                    vetoes.append("system1_squeeze_up_veto_short")
                else:
                    multiplier *= 0.5
                    notes.append("system1_squeeze_up_modulation")
            elif regime == "squeeze_down":
                if direction > 0:
                    vetoes.append("system1_squeeze_down_veto_long")
                else:
                    multiplier *= 0.5
                    notes.append("system1_squeeze_down_modulation")
            else:
                vetoes.append("system1_regime_unknown")

    multiplier = max(0.0, min(1.0, multiplier))
    allowed = not vetoes and multiplier > 0.0
    return CrowdingDecision(
        allowed=allowed,
        size_multiplier=multiplier if allowed else 0.0,
        paying_funding_apr=paying,
        reasons=tuple(vetoes + notes),
    )

def build_tsmom_context_from_candles(
    candles: Any,
    *,
    spread_bps: float = 2.0,
    oi_zscore_14d: float | None = None,
    gpr_shock_z: float | None = None,
) -> dict[str, Any] | None:
    """Build a 2B TSMOM context from daily candles (pure, fail closed).

    Requires at least 61 daily candles.  Returns ``None`` on insufficient
    or invalid data instead of fabricating momentum/volatility figures.
    Accepts Hyperliquid ``candleSnapshot`` records (``c``/``h``/``l``) or
    ``{"close", "high", "low"}`` mappings with string or numeric values.
    """

    if candles is None or isinstance(candles, (str, bytes)):
        return None
    try:
        items = list(candles)  # type: ignore[arg-type]
    except TypeError:
        return None
    if len(items) < 61:
        return None
    try:
        spread = _nonnegative(spread_bps, "spread_bps")
    except ValueError:
        return None
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    try:
        for item in items:
            if not isinstance(item, Mapping):
                return None
            close_value = item.get(
                "close", item.get("c", item.get("closePrice", item.get("close_price")))
            )
            high_value = item.get("high", item.get("h"))
            low_value = item.get("low", item.get("l"))
            close = _market_number(close_value, "close")
            high = _market_number(high_value, "high")
            low = _market_number(low_value, "low")
            if close <= 0.0 or high <= 0.0 or low <= 0.0:
                return None
            if high < low:
                return None
            highs.append(high)
            lows.append(low)
            closes.append(close)
    except ValueError:
        return None
    if len(closes) < 61:
        return None
    last_close = closes[-1]
    if last_close <= 0.0:
        return None
    r_20 = last_close / closes[-21] - 1.0
    r_60 = last_close / closes[-61] - 1.0
    log_returns: list[float] = []
    for index in range(1, len(closes)):
        previous = closes[index - 1]
        current = closes[index]
        if previous <= 0.0 or current <= 0.0:
            return None
        log_returns.append(math.log(current / previous))
    if not log_returns:
        return None
    window = log_returns[-60:]
    mean_return = math.fsum(window) / float(len(window))
    variance = math.fsum((value - mean_return) ** 2 for value in window) / float(
        len(window)
    )
    if variance < 0.0 or not math.isfinite(variance):
        return None
    sigma_ann = math.sqrt(variance) * math.sqrt(365.0)
    true_ranges: list[float] = []
    for index in range(1, len(closes)):
        previous_close = closes[index - 1]
        high_low = highs[index] - lows[index]
        gap_up = abs(highs[index] - previous_close)
        gap_down = abs(lows[index] - previous_close)
        true_ranges.append(max(high_low, gap_up, gap_down))
    if not true_ranges:
        return None
    atr_window = true_ranges[-14:]
    atr_value = math.fsum(atr_window) / float(len(atr_window))
    atr_bps = atr_value / last_close * _BPS_PER_UNIT
    if not all(math.isfinite(value) for value in (r_20, r_60, sigma_ann, atr_bps)):
        return None
    bars = [
        {"high": highs[index], "low": lows[index], "close": closes[index]}
        for index in range(len(closes))
    ]
    return {
        "spread_bps": float(spread),
        "atr_bps": float(atr_bps),
        "r_20": float(r_20),
        "r_60": float(r_60),
        "sigma_ann": float(sigma_ann),
        "oi_zscore_14d": oi_zscore_14d,
        "gpr_shock_z": gpr_shock_z,
        "bars": bars,
    }

def plan_tsmom_entry(
    *,
    coin: str,
    sleeve_capital_usd: float,
    reference_price: float,
    spread_bps: float,
    atr_bps: float,
    r_20: float | None,
    r_60: float | None,
    sigma_ann: float | None,
    funding_apr: float,
    gpr_shock_z: float | None = None,
    oi_zscore_14d: float | None = None,
    crypto_crowding_regime: str | None = None,
    open_positions: int = 0,
    allowed_coins: Sequence[str] | None = None,
    margin_mode: str = "isolated",
    maker_fee_bps: float = HYPERLIQUID_PERP_MAKER_FEE_BPS,
    taker_fee_bps: float = HYPERLIQUID_PERP_TAKER_FEE_BPS,
) -> TsmomEntryPlan:
    """Plan a vol-targeted, charge-aware TSMOM entry with a hard ATR stop."""

    if not isinstance(coin, str) or not coin.strip():
        raise ValueError("coin must be a non-empty string")
    symbol = coin.strip().upper()
    if allowed_coins is None:
        allowed = SLEEVE_2B_BASE_UNIVERSE
    elif isinstance(allowed_coins, (str, bytes)) or not isinstance(
        allowed_coins, Sequence
    ):
        raise TypeError("allowed_coins must be a sequence of coin strings or None")
    else:
        normalized: list[str] = []
        for entry in allowed_coins:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError("allowed_coins must contain non-empty strings")
            normalized.append(entry.strip().upper())
        allowed = tuple(normalized)
    capital = _positive(sleeve_capital_usd, "sleeve_capital_usd")
    reference = _positive(reference_price, "reference_price")
    spread = _nonnegative(spread_bps, "spread_bps")
    atr = _nonnegative(atr_bps, "atr_bps")
    funding = _finite(funding_apr, "funding_apr")
    maker_fee = _nonnegative(maker_fee_bps, "maker_fee_bps")
    taker_fee = _nonnegative(taker_fee_bps, "taker_fee_bps")
    if not isinstance(margin_mode, str):
        raise ValueError("margin_mode must be a string")
    if (
        isinstance(open_positions, bool)
        or not isinstance(open_positions, int)
        or open_positions < 0
    ):
        raise ValueError("open_positions must be a non-negative integer")

    signal = tsmom_signal(r_20, r_60, sigma_ann)
    reasons: list[str] = list(signal.reasons)
    direction = signal.direction
    if symbol not in allowed:
        reasons.append("coin_outside_tsmom_universe")
    if open_positions >= SLEEVE_2B_MAX_CONCURRENT:
        reasons.append("max_concurrent_positions")
    if margin_mode.strip().lower() != "isolated":
        reasons.append("cross_margin_forbidden")
    if atr <= 0.0:
        reasons.append("atr_non_positive")
    crowding = (
        evaluate_crowding(
            direction,
            funding,
            gpr_shock_z=gpr_shock_z,
            oi_zscore_14d=oi_zscore_14d,
            crypto_crowding_regime=crypto_crowding_regime,
        )
        if direction != 0
        else CrowdingDecision(
            allowed=False,
            size_multiplier=0.0,
            paying_funding_apr=0.0,
            reasons=(),
        )
    )
    if direction != 0 and not crowding.allowed:
        reasons.extend(crowding.reasons)

    stop_distance_pct = SLEEVE_2B_STOP_ATR_MULTIPLE * atr / _BPS_PER_UNIT
    if stop_distance_pct >= 1.0:
        reasons.append("stop_distance_above_price")
    base_notional = signal.notional_multiplier * capital
    notional = base_notional * crowding.size_multiplier
    risk_capped = False
    if stop_distance_pct > 0.0:
        max_risk_usd = SLEEVE_2B_MAX_RISK_PCT * capital
        risk = notional * stop_distance_pct
        if risk > max_risk_usd + _TOLERANCE:
            notional = max_risk_usd / stop_distance_pct
            risk_capped = True
    notional = max(
        0.0,
        min(notional, SLEEVE_2B_MAX_NOTIONAL_MULTIPLIER * capital),
    )
    leverage = max(1.0, notional / capital) if notional > 0.0 else 1.0
    if leverage > SLEEVE_2B_MAX_LEVERAGE + _TOLERANCE:
        reasons.append("leverage_above_max")
    margin_required = notional / leverage if leverage > 0.0 else 0.0
    if direction > 0:
        entry_limit = reference * (1.0 - spread / 2.0 / _BPS_PER_UNIT)
        stop_price = entry_limit * (1.0 - stop_distance_pct)
    elif direction < 0:
        entry_limit = reference * (1.0 + spread / 2.0 / _BPS_PER_UNIT)
        stop_price = entry_limit * (1.0 + stop_distance_pct)
    else:
        entry_limit = reference
        stop_price = reference
    risk_usd = notional * stop_distance_pct
    risk_pct = risk_usd / capital

    return TsmomEntryPlan(
        coin=symbol,
        direction=direction,
        sleeve_capital_usd=capital,
        reference_price=reference,
        entry_limit_price=entry_limit,
        sigma_ann=signal.sigma_ann,
        raw_score=signal.raw_score,
        vol_multiplier=signal.notional_multiplier,
        crowding_multiplier=(
            crowding.size_multiplier if direction != 0 else 0.0
        ),
        notional_multiplier=(
            notional / capital if capital > 0.0 else 0.0
        ),
        notional_usd=notional,
        leverage=leverage,
        margin_mode=margin_mode.strip().lower(),
        margin_required_usd=margin_required,
        spread_bps=spread,
        atr_bps=atr,
        stop_distance_pct=stop_distance_pct,
        stop_price=stop_price,
        risk_usd=risk_usd,
        risk_pct=risk_pct,
        risk_capped=risk_capped,
        maker_fee_bps=maker_fee,
        taker_stop_fee_bps=taker_fee,
        entry_fill_mode="trade_through_maker",
        exit_fill_mode="taker",
        authorized=not reasons,
        reasons=tuple(reasons),
    )

def _best_price(levels: Any, *, highest: bool) -> float | None:
    if not isinstance(levels, Sequence) or isinstance(levels, (str, bytes)):
        return None
    prices: list[float] = []
    for level in levels:
        if isinstance(level, Mapping):
            value = level.get("px", level.get("price"))
        elif isinstance(level, (tuple, list)) and level:
            value = level[0]
        else:
            continue
        number = _maybe_finite(value)
        if number is not None and number > 0.0:
            prices.append(number)
    if not prices:
        return None
    return max(prices) if highest else min(prices)

def maker_limit_fill(
    *,
    side: str,
    limit_price: float,
    next_bar: Mapping[str, Any] | None = None,
    next_book: Mapping[str, Any] | None = None,
) -> bool:
    """Return True only when a subsequent book/trade strictly crosses a limit.

    A mid-price print or a mere touch never fills.  Buy limits fill when an
    observed trade prints below the limit or the best ask is at or below it;
    sell limits mirror that rule.  This models ``trade_through`` maker fills.
    """

    if side not in ("LONG", "SHORT"):
        raise ValueError("side must be 'LONG' or 'SHORT'")
    limit = _positive(limit_price, "limit_price")
    if next_bar is not None:
        if not isinstance(next_bar, Mapping):
            raise TypeError("next_bar must be a mapping or None")
        low = _positive(next_bar.get("low"), "next_bar.low")
        high = _positive(next_bar.get("high"), "next_bar.high")
        if high < low:
            raise ValueError("next_bar.high must be at or above next_bar.low")
        return low < limit if side == "LONG" else high > limit
    if next_book is not None:
        if not isinstance(next_book, Mapping):
            raise TypeError("next_book must be a mapping or None")
        trade_value = next_book.get(
            "trade_price", next_book.get("last_trade_price")
        )
        trade_price = _maybe_finite(trade_value)
        if side == "LONG":
            best_ask = _best_price(next_book.get("asks"), highest=False)
            return bool(
                (trade_price is not None and trade_price < limit)
                or (best_ask is not None and best_ask < limit)
            )
        best_bid = _best_price(next_book.get("bids"), highest=True)
        return bool(
            (trade_price is not None and trade_price > limit)
            or (best_bid is not None and best_bid > limit)
        )
    return False

def stop_exit_cost_bps(
    *,
    spread_bps: float,
    atr_bps: float,
    taker_fee_bps: float = HYPERLIQUID_PERP_TAKER_FEE_BPS,
    atr_slippage_multiple: float = 1.0,
) -> float:
    """Full taker stop cost: taker fee + full spread + ATR slippage."""

    spread = _nonnegative(spread_bps, "spread_bps")
    atr = _nonnegative(atr_bps, "atr_bps")
    fee = _nonnegative(taker_fee_bps, "taker_fee_bps")
    multiple = _positive(atr_slippage_multiple, "atr_slippage_multiple")
    return fee + spread + multiple * atr

@dataclass(frozen=True)
class TsmomSimulationResult:
    coin: str
    side: str
    entered: bool
    entry_index: int | None
    exit_index: int | None
    entry_price: float | None
    exit_price: float | None
    quantity: float
    funding_usd: float
    entry_fee_usd: float
    exit_fee_usd: float
    slippage_usd: float
    fees_usd: float
    gross_pnl_usd: float
    net_pnl_usd: float
    final_equity_usd: float
    stop_price: float
    stop_triggered: bool
    entry_fill_mode: str
    exit_fill_mode: str
    exit_cost_bps: float
    exit_reason: str
    bars_held: int

def _parse_tsmom_bar(
    bar: Mapping[str, Any], index: int
) -> tuple[float, float, float, float, float]:
    if not isinstance(bar, Mapping):
        raise TypeError(f"bar {index} must be a mapping")
    high = _positive(bar.get("high"), f"bars[{index}].high")
    low = _positive(bar.get("low"), f"bars[{index}].low")
    close = _positive(bar.get("close"), f"bars[{index}].close")
    if high < low:
        raise ValueError(f"bars[{index}] high must be at or above low")
    funding = _finite(
        bar.get("funding_hourly", 0.0), f"bars[{index}].funding_hourly"
    )
    hours = _positive(
        bar.get("hours_per_bar", 24.0), f"bars[{index}].hours_per_bar"
    )
    return high, low, close, funding, hours

def simulate_tsmom(
    plan: TsmomEntryPlan,
    *,
    bars: Sequence[Mapping[str, Any]],
    equity_usd: float,
) -> TsmomSimulationResult:
    """Replay a 2B TSMOM plan with strict maker entries and taker stops.

    Entries are passive ``trade_through`` maker limits.  Every ``3.0 * ATR_14``
    hard stop is charged the full taker schedule: 4.5 bps fee plus the full
    quoted spread plus one ATR of slippage.  A stop can never be maker-costed.
    """

    if not isinstance(plan, TsmomEntryPlan):
        raise TypeError("plan must be a TsmomEntryPlan")
    if not plan.authorized:
        raise ValueError("TSMOM plan is not authorized")
    equity = _positive(equity_usd, "equity_usd")
    parsed = [_parse_tsmom_bar(bar, index) for index, bar in enumerate(bars)]
    if not parsed:
        return TsmomSimulationResult(
            coin=plan.coin,
            side="LONG" if plan.direction > 0 else "SHORT",
            entered=False,
            entry_index=None,
            exit_index=None,
            entry_price=None,
            exit_price=None,
            quantity=0.0,
            funding_usd=0.0,
            entry_fee_usd=0.0,
            exit_fee_usd=0.0,
            slippage_usd=0.0,
            fees_usd=0.0,
            gross_pnl_usd=0.0,
            net_pnl_usd=0.0,
            final_equity_usd=equity,
            stop_price=plan.stop_price,
            stop_triggered=False,
            entry_fill_mode=plan.entry_fill_mode,
            exit_fill_mode=plan.exit_fill_mode,
            exit_cost_bps=0.0,
            exit_reason="no_bars",
            bars_held=0,
        )
    side = "LONG" if plan.direction > 0 else "SHORT"
    entry_index: int | None = None
    for index, (high, low, _close, _funding, _hours) in enumerate(parsed):
        if maker_limit_fill(
            side=side,
            limit_price=plan.entry_limit_price,
            next_bar={"high": high, "low": low},
        ):
            entry_index = index
            break
    if entry_index is None:
        return TsmomSimulationResult(
            coin=plan.coin,
            side=side,
            entered=False,
            entry_index=None,
            exit_index=None,
            entry_price=None,
            exit_price=None,
            quantity=0.0,
            funding_usd=0.0,
            entry_fee_usd=0.0,
            exit_fee_usd=0.0,
            slippage_usd=0.0,
            fees_usd=0.0,
            gross_pnl_usd=0.0,
            net_pnl_usd=0.0,
            final_equity_usd=equity,
            stop_price=plan.stop_price,
            stop_triggered=False,
            entry_fill_mode=plan.entry_fill_mode,
            exit_fill_mode=plan.exit_fill_mode,
            exit_cost_bps=0.0,
            exit_reason="no_fill",
            bars_held=0,
        )

    direction = 1.0 if side == "LONG" else -1.0
    entry_price = plan.entry_limit_price
    quantity = plan.notional_usd / entry_price
    entry_fee = quantity * entry_price * plan.maker_fee_bps / _BPS_PER_UNIT
    funding_payments: list[float] = []
    exit_index = len(parsed) - 1
    exit_price = parsed[-1][2]
    stop_triggered = False

    for index in range(entry_index, len(parsed)):
        high, low, close, funding, hours = parsed[index]
        if index > entry_index:
            funding_payments.append(
                -direction * quantity * close * funding * hours
            )
        if side == "LONG":
            stop_hit = low <= plan.stop_price
        else:
            stop_hit = high >= plan.stop_price
        if stop_hit:
            stop_triggered = True
            exit_index = index
            exit_price = plan.stop_price
            break
        exit_price = close

    if stop_triggered:
        exit_fee_bps = plan.taker_stop_fee_bps
        exit_fill_mode = "taker"
        slippage_bps = plan.spread_bps + plan.atr_bps
        slippage = quantity * exit_price * slippage_bps / _BPS_PER_UNIT
        exit_cost_bps = stop_exit_cost_bps(
            spread_bps=plan.spread_bps,
            atr_bps=plan.atr_bps,
            taker_fee_bps=plan.taker_stop_fee_bps,
        )
        exit_reason = "three_atr_hard_stop"
    else:
        exit_fee_bps = plan.maker_fee_bps
        exit_fill_mode = "maker"
        slippage = 0.0
        exit_cost_bps = plan.maker_fee_bps
        exit_reason = "end_of_replay"

    exit_fee = quantity * exit_price * exit_fee_bps / _BPS_PER_UNIT
    funding_usd = math.fsum(funding_payments)
    gross_pnl = direction * quantity * (exit_price - entry_price)
    total_fees = entry_fee + exit_fee + slippage
    net_pnl = gross_pnl + funding_usd - total_fees

    return TsmomSimulationResult(
        coin=plan.coin,
        side=side,
        entered=True,
        entry_index=entry_index,
        exit_index=exit_index,
        entry_price=entry_price,
        exit_price=exit_price,
        quantity=quantity,
        funding_usd=funding_usd,
        entry_fee_usd=entry_fee,
        exit_fee_usd=exit_fee,
        slippage_usd=slippage,
        fees_usd=total_fees,
        gross_pnl_usd=gross_pnl,
        net_pnl_usd=net_pnl,
        final_equity_usd=equity + net_pnl,
        stop_price=plan.stop_price,
        stop_triggered=stop_triggered,
        entry_fill_mode=plan.entry_fill_mode,
        exit_fill_mode=exit_fill_mode,
        exit_cost_bps=exit_cost_bps,
        exit_reason=exit_reason,
        bars_held=exit_index - entry_index,
    )

@dataclass(frozen=True)
class ShadowAltCarryConfig:
    sleeve: str = SLEEVE_2C
    max_leverage: float = SLEEVE_2C_MAX_LEVERAGE
    margin_mode: str = "isolated"
    live_eligible: bool = False
    live_weight: float = SLEEVE_2C_LIVE_WEIGHT

    def __post_init__(self) -> None:
        if self.sleeve != SLEEVE_2C:
            raise ValueError("shadow alt carry must use sleeve 2C")
        if self.live_eligible is not False:
            raise ValueError("sleeve 2C is shadow-only and cannot be live-eligible")
        if self.live_weight != 0.0:
            raise ValueError("sleeve 2C live weight must be exactly 0.0")
        if self.margin_mode.strip().lower() != "isolated":
            raise ValueError("sleeve 2C requires isolated margin")
        leverage = _positive(self.max_leverage, "max_leverage")
        if leverage > SLEEVE_2C_MAX_LEVERAGE + _TOLERANCE:
            raise ValueError("sleeve 2C leverage is capped at 1.25x")

@dataclass(frozen=True)
class ShadowCarryPositionPlan:
    coin: str
    direction: int
    notional_usd: float
    leverage: float
    margin_mode: str
    margin_required_usd: float
    live_eligible: bool
    live_weight: float
    authorized: bool
    reasons: tuple[str, ...]

def plan_shadow_alt_carry(
    *,
    coin: str,
    notional_usd: float,
    leverage: float,
    direction: int = -1,
    margin_mode: str = "isolated",
) -> ShadowCarryPositionPlan:
    """Plan a shadow-only alt carry position capped at 1.25x isolated.

    The result can never be live-eligible: both ``live_eligible`` and
    ``live_weight`` are hard-coded to the Wave 7 shadow lock regardless of the
    caller's intent.
    """

    if not isinstance(coin, str) or not coin.strip():
        raise ValueError("coin must be a non-empty string")
    notional = _positive(notional_usd, "notional_usd")
    lev = _positive(leverage, "leverage")
    if isinstance(direction, bool) or direction not in (-1, 1):
        raise ValueError("direction must be -1 or 1")
    reasons: list[str] = []
    if lev > SLEEVE_2C_MAX_LEVERAGE + _TOLERANCE:
        reasons.append("leverage_above_1_25x")
    if not isinstance(margin_mode, str) or margin_mode.strip().lower() != "isolated":
        reasons.append("cross_margin_forbidden")
    return ShadowCarryPositionPlan(
        coin=coin.strip().upper(),
        direction=direction,
        notional_usd=notional,
        leverage=lev,
        margin_mode=(
            margin_mode.strip().lower()
            if isinstance(margin_mode, str)
            else ""
        ),
        margin_required_usd=notional / lev,
        live_eligible=False,
        live_weight=SLEEVE_2C_LIVE_WEIGHT,
        authorized=not reasons,
        reasons=tuple(reasons),
    )

@dataclass(frozen=True)
class ShadowCarryEpisode:
    episode_id: str
    coin: str
    worst_stop_multiple: float
    max_drawdown_pct: float
    net_pnl_usd: float
    squeeze_label: str = "alt_short_squeeze"
    ci_low_usd: float | None = None
    entry_ts: datetime | str | None = None
    exit_ts: datetime | str | None = None

    def __post_init__(self) -> None:
        for field_name in ("episode_id", "coin", "squeeze_label"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")
        if _finite(self.worst_stop_multiple, "worst_stop_multiple") < 0.0:
            raise ValueError("worst_stop_multiple must be non-negative")
        if _finite(self.max_drawdown_pct, "max_drawdown_pct") < 0.0:
            raise ValueError("max_drawdown_pct must be non-negative")
        _finite(self.net_pnl_usd, "net_pnl_usd")
        if self.ci_low_usd is not None:
            _finite(self.ci_low_usd, "ci_low_usd")
        _iso(self.entry_ts)
        _iso(self.exit_ts)

@dataclass(frozen=True)
class ShadowGraduationCheck:
    episode_count: int
    worst_stop_multiple: float
    max_drawdown_pct: float
    ci_low_usd: float | None
    criteria_met: bool
    eligible_for_live_proposal: bool
    live_eligible: bool
    live_weight: float
    wave7_locked: bool
    reasons: tuple[str, ...]

def _coerce_shadow_episode(value: Any) -> ShadowCarryEpisode:
    if isinstance(value, ShadowCarryEpisode):
        return value
    if isinstance(value, Mapping):
        return ShadowCarryEpisode(
            episode_id=value.get("episode_id"),
            coin=value.get("coin"),
            worst_stop_multiple=value.get("worst_stop_multiple"),
            max_drawdown_pct=value.get("max_drawdown_pct"),
            net_pnl_usd=value.get("net_pnl_usd"),
            squeeze_label=value.get("squeeze_label", "alt_short_squeeze"),
            ci_low_usd=value.get("ci_low_usd"),
            entry_ts=value.get("entry_ts"),
            exit_ts=value.get("exit_ts"),
        )
    raise TypeError("episode must be a ShadowCarryEpisode or mapping")

def shadow_graduation_check(
    episodes: Sequence[ShadowCarryEpisode | Mapping[str, Any]],
    *,
    ci_low_usd: float | None = None,
) -> ShadowGraduationCheck:
    """Enforce the >=30-episode 2C shadow gate while locking live weight to 0.

    Even a fully passing shadow record can only become eligible for a future
    live proposal; Wave 7 keeps sleeve 2C at exactly 0.0 live weight.
    """

    if isinstance(episodes, (str, bytes)) or not isinstance(episodes, Sequence):
        raise TypeError("episodes must be a sequence")
    parsed = [_coerce_shadow_episode(episode) for episode in episodes]
    count = len(parsed)
    worst_stop = max(
        (episode.worst_stop_multiple for episode in parsed), default=0.0
    )
    max_dd = max(
        (episode.max_drawdown_pct for episode in parsed), default=0.0
    )
    if ci_low_usd is None and parsed:
        returns = [episode.net_pnl_usd for episode in parsed]
        mean = math.fsum(returns) / float(len(returns))
        variance = (
            math.fsum((value - mean) ** 2 for value in returns)
            / float(len(returns))
        )
        std = math.sqrt(variance) if variance > 0.0 else 0.0
        ci_low = mean - 1.645 * std / math.sqrt(float(len(returns)))
    elif ci_low_usd is not None:
        ci_low = _finite(ci_low_usd, "ci_low_usd")
    else:
        ci_low = None

    reasons: list[str] = []
    if count < SLEEVE_2C_MIN_EPISODES:
        reasons.append("episode_count_below_30")
    if worst_stop >= SLEEVE_2C_MAX_WORST_STOP_MULTIPLE:
        reasons.append("worst_episode_at_or_above_1_5x_stop")
    if max_dd >= SLEEVE_2C_MAX_DRAWDOWN_PCT:
        reasons.append("max_drawdown_at_or_above_12pct")
    if ci_low is None or ci_low <= 0.0:
        reasons.append("ci_low_not_positive")
    criteria_met = not reasons
    return ShadowGraduationCheck(
        episode_count=count,
        worst_stop_multiple=worst_stop,
        max_drawdown_pct=max_dd,
        ci_low_usd=ci_low,
        criteria_met=criteria_met,
        eligible_for_live_proposal=criteria_met,
        live_eligible=False,
        live_weight=SLEEVE_2C_LIVE_WEIGHT,
        wave7_locked=True,
        reasons=tuple(reasons),
    )

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hl_offensive_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hl_sleeve_state (
    sleeve TEXT PRIMARY KEY CHECK (sleeve IN ('2A', '2B', '2C')),
    live_eligible INTEGER NOT NULL CHECK (live_eligible IN (0, 1)),
    live_weight REAL NOT NULL CHECK (live_weight >= 0.0 AND live_weight <= 1.0),
    capital_usd REAL NOT NULL CHECK (capital_usd >= 0.0),
    realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    fees_usd REAL NOT NULL DEFAULT 0.0,
    funding_usd REAL NOT NULL DEFAULT 0.0,
    max_drawdown_pct REAL NOT NULL DEFAULT 0.0,
    round_trips INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hl_positions (
    position_id TEXT PRIMARY KEY,
    sleeve TEXT NOT NULL CHECK (sleeve IN ('2A', '2B', '2C')),
    coin TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED')),
    live_eligible INTEGER NOT NULL CHECK (live_eligible IN (0, 1)),
    entry_ts TEXT NOT NULL,
    exit_ts TEXT,
    entry_price REAL NOT NULL,
    exit_price REAL,
    quantity REAL NOT NULL,
    notional_usd REAL NOT NULL,
    leverage REAL NOT NULL,
    margin_mode TEXT NOT NULL,
    entry_fee_bps REAL NOT NULL,
    exit_fee_bps REAL,
    fee_usd REAL NOT NULL DEFAULT 0.0,
    funding_usd REAL NOT NULL DEFAULT 0.0,
    gross_pnl_usd REAL NOT NULL DEFAULT 0.0,
    net_pnl_usd REAL NOT NULL DEFAULT 0.0,
    exit_reason TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS hl_equity_curve (
    sleeve TEXT NOT NULL CHECK (sleeve IN ('2A', '2B', '2C')),
    ts TEXT NOT NULL,
    equity_usd REAL NOT NULL,
    realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    drawdown_pct REAL NOT NULL DEFAULT 0.0,
    PRIMARY KEY (sleeve, ts)
);
CREATE TABLE IF NOT EXISTS hl_sleeve_telemetry (
    ts TEXT NOT NULL,
    sleeve TEXT NOT NULL CHECK (sleeve IN ('2A', '2B', '2C')),
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (ts, sleeve, metric)
);
CREATE TABLE IF NOT EXISTS hl_shadow_episodes (
    episode_id TEXT PRIMARY KEY,
    coin TEXT NOT NULL,
    entry_ts TEXT,
    exit_ts TEXT,
    worst_stop_multiple REAL NOT NULL,
    max_drawdown_pct REAL NOT NULL,
    net_pnl_usd REAL NOT NULL,
    ci_low_usd REAL,
    squeeze_label TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);
"""

class HlOffensiveStateStore:
    """SQLite-backed paper state readable by the Batch-2 tournament tool."""

    def __init__(self, path: str | Path) -> None:
        if isinstance(path, Path):
            location = str(path)
            self.path: Path | None = path
        elif isinstance(path, str) and path.strip():
            location = path
            self.path = None if path == ":memory:" else Path(path)
        else:
            raise ValueError("state path must be a non-empty string or Path")
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            location, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self.initialize()

    def initialize(self) -> None:
        with self._conn:
            self._conn.executescript(_SCHEMA)
            self._conn.execute(
                "INSERT INTO hl_offensive_meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("schema_version", HL_OFFENSIVE_SCHEMA_VERSION),
            )
            self._conn.execute(
                "INSERT INTO hl_offensive_meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("engine_version", HL_OFFENSIVE_ENGINE_VERSION),
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "HlOffensiveStateStore":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def schema_version(self) -> str:
        row = self._conn.execute(
            "SELECT value FROM hl_offensive_meta WHERE key = 'schema_version'"
        ).fetchone()
        if row is None:
            raise RuntimeError("hl_offensive_meta is missing schema_version")
        return str(row["value"])

    def record_sleeve_state(
        self,
        *,
        sleeve: str,
        capital_usd: float,
        live_eligible: bool,
        live_weight: float,
        realized_pnl_usd: float = 0.0,
        unrealized_pnl_usd: float = 0.0,
        fees_usd: float = 0.0,
        funding_usd: float = 0.0,
        max_drawdown_pct: float = 0.0,
        round_trips: int = 0,
        updated_at: datetime | str | None = None,
    ) -> None:
        if sleeve not in HL_SLEEVES:
            raise ValueError(f"sleeve must be one of {HL_SLEEVES!r}")
        if not isinstance(live_eligible, bool):
            raise ValueError("live_eligible must be a boolean")
        weight = _nonnegative(live_weight, "live_weight")
        if weight > 1.0:
            raise ValueError("live_weight must be at most 1.0")
        if sleeve == SLEEVE_2A and weight != LIVE_WEIGHT_2A:
            raise ValueError("sleeve 2A live weight is fixed at 0.50")
        if sleeve == SLEEVE_2B and weight != LIVE_WEIGHT_2B:
            raise ValueError("sleeve 2B live weight is fixed at 0.50")
        if sleeve == SLEEVE_2C and (live_eligible or weight != 0.0):
            raise ValueError("sleeve 2C is permanently shadow-only")
        if isinstance(round_trips, bool) or not isinstance(round_trips, int) or round_trips < 0:
            raise ValueError("round_trips must be a non-negative integer")
        stamp = _iso(updated_at) or _utc_now().isoformat()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO hl_sleeve_state(
                    sleeve, live_eligible, live_weight, capital_usd,
                    realized_pnl_usd, unrealized_pnl_usd, fees_usd,
                    funding_usd, max_drawdown_pct, round_trips, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sleeve) DO UPDATE SET
                    live_eligible = excluded.live_eligible,
                    live_weight = excluded.live_weight,
                    capital_usd = excluded.capital_usd,
                    realized_pnl_usd = excluded.realized_pnl_usd,
                    unrealized_pnl_usd = excluded.unrealized_pnl_usd,
                    fees_usd = excluded.fees_usd,
                    funding_usd = excluded.funding_usd,
                    max_drawdown_pct = excluded.max_drawdown_pct,
                    round_trips = excluded.round_trips,
                    updated_at = excluded.updated_at
                """,
                (
                    sleeve,
                    int(live_eligible),
                    weight,
                    _nonnegative(capital_usd, "capital_usd"),
                    _finite(realized_pnl_usd, "realized_pnl_usd"),
                    _finite(unrealized_pnl_usd, "unrealized_pnl_usd"),
                    _nonnegative(fees_usd, "fees_usd"),
                    _finite(funding_usd, "funding_usd"),
                    _nonnegative(max_drawdown_pct, "max_drawdown_pct"),
                    round_trips,
                    stamp,
                ),
            )

    def upsert_sleeve_state(
        self,
        *,
        sleeve: str,
        capital_usd: float,
        realized_pnl_usd: float = 0.0,
        unrealized_pnl_usd: float = 0.0,
        fees_usd: float = 0.0,
        funding_usd: float = 0.0,
        max_drawdown_pct: float = 0.0,
        round_trips: int = 0,
    ) -> None:
        live_weight = {SLEEVE_2A: LIVE_WEIGHT_2A, SLEEVE_2B: LIVE_WEIGHT_2B, SLEEVE_2C: LIVE_WEIGHT_2C}[sleeve]
        self.record_sleeve_state(
            sleeve=sleeve,
            capital_usd=capital_usd,
            live_eligible=(sleeve != SLEEVE_2C),
            live_weight=live_weight,
            realized_pnl_usd=realized_pnl_usd,
            unrealized_pnl_usd=unrealized_pnl_usd,
            fees_usd=fees_usd,
            funding_usd=funding_usd,
            max_drawdown_pct=max_drawdown_pct,
            round_trips=round_trips,
        )

    def load_sleeve_states(self) -> dict[str, dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT sleeve, live_eligible, live_weight, capital_usd, realized_pnl_usd, "
            "unrealized_pnl_usd, fees_usd, funding_usd, max_drawdown_pct, round_trips, updated_at "
            "FROM hl_sleeve_state"
        ).fetchall()
        return {
            str(r[0]): {
                "sleeve": str(r[0]),
                "live_eligible": bool(r[1]),
                "live_weight": float(r[2]),
                "capital_usd": float(r[3]),
                "realized_pnl_usd": float(r[4]),
                "unrealized_pnl_usd": float(r[5]),
                "fees_usd": float(r[6]),
                "funding_usd": float(r[7]),
                "max_drawdown_pct": float(r[8]),
                "round_trips": int(r[9]),
                "updated_at": str(r[10]),
            }
            for r in rows
        }

    def record_position(
        self,
        *,
        position_id: str,
        sleeve: str,
        coin: str,
        side: str,
        status: str,
        live_eligible: bool,
        entry_ts: datetime | str,
        entry_price: float,
        quantity: float,
        notional_usd: float,
        leverage: float,
        margin_mode: str,
        entry_fee_bps: float,
        exit_ts: datetime | str | None = None,
        exit_price: float | None = None,
        exit_fee_bps: float | None = None,
        fee_usd: float = 0.0,
        funding_usd: float = 0.0,
        gross_pnl_usd: float = 0.0,
        net_pnl_usd: float = 0.0,
        exit_reason: str | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        if not isinstance(position_id, str) or not position_id.strip():
            raise ValueError("position_id must be a non-empty string")
        if sleeve not in HL_SLEEVES:
            raise ValueError(f"sleeve must be one of {HL_SLEEVES!r}")
        if side not in ("LONG", "SHORT"):
            raise ValueError("side must be 'LONG' or 'SHORT'")
        if status not in ("OPEN", "CLOSED"):
            raise ValueError("status must be 'OPEN' or 'CLOSED'")
        if not isinstance(live_eligible, bool):
            raise ValueError("live_eligible must be a boolean")
        if not isinstance(margin_mode, str) or not margin_mode.strip():
            raise ValueError("margin_mode must be a non-empty string")
        lev = _positive(leverage, "leverage")
        mode = margin_mode.strip().lower()
        if sleeve in (SLEEVE_2A, SLEEVE_2B) and mode != "isolated":
            raise ValueError(f"sleeve {sleeve} requires isolated margin")
        if sleeve == SLEEVE_2A and not (
            SLEEVE_2A_MIN_LEVERAGE - _TOLERANCE
            <= lev
            <= SLEEVE_2A_MAX_LEVERAGE + _TOLERANCE
        ):
            raise ValueError("sleeve 2A leverage must be between 2.0x and 2.5x")
        if sleeve == SLEEVE_2B and lev > SLEEVE_2B_MAX_LEVERAGE + _TOLERANCE:
            raise ValueError("sleeve 2B leverage must be at most 2.0x")
        if sleeve == SLEEVE_2C:
            if live_eligible:
                raise ValueError("sleeve 2C positions are never live-eligible")
            if mode != "isolated" or lev > SLEEVE_2C_MAX_LEVERAGE + _TOLERANCE:
                raise ValueError("sleeve 2C is capped at 1.25x isolated")
        entry_stamp = _iso(entry_ts)
        if entry_stamp is None:
            raise ValueError("entry_ts is required")
        exit_stamp = _iso(exit_ts)
        exit_value = None if exit_price is None else _positive(exit_price, "exit_price")
        exit_fee_value = (
            None if exit_fee_bps is None else _nonnegative(exit_fee_bps, "exit_fee_bps")
        )
        if status == "CLOSED" and (
            exit_stamp is None or exit_value is None
        ):
            raise ValueError("closed positions require exit_ts and exit_price")
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO hl_positions(
                    position_id, sleeve, coin, side, status, live_eligible,
                    entry_ts, exit_ts, entry_price, exit_price, quantity,
                    notional_usd, leverage, margin_mode, entry_fee_bps,
                    exit_fee_bps, fee_usd, funding_usd, gross_pnl_usd,
                    net_pnl_usd, exit_reason, meta_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(position_id) DO UPDATE SET
                    status = excluded.status,
                    exit_ts = excluded.exit_ts,
                    exit_price = excluded.exit_price,
                    exit_fee_bps = excluded.exit_fee_bps,
                    fee_usd = excluded.fee_usd,
                    funding_usd = excluded.funding_usd,
                    gross_pnl_usd = excluded.gross_pnl_usd,
                    net_pnl_usd = excluded.net_pnl_usd,
                    exit_reason = excluded.exit_reason,
                    meta_json = excluded.meta_json
                """,
                (
                    position_id,
                    sleeve,
                    coin.strip().upper(),
                    side,
                    status,
                    int(live_eligible),
                    entry_stamp,
                    exit_stamp,
                    _positive(entry_price, "entry_price"),
                    exit_value,
                    _positive(quantity, "quantity"),
                    _positive(notional_usd, "notional_usd"),
                    lev,
                    mode,
                    _nonnegative(entry_fee_bps, "entry_fee_bps"),
                    exit_fee_value,
                    _nonnegative(fee_usd, "fee_usd"),
                    _finite(funding_usd, "funding_usd"),
                    _finite(gross_pnl_usd, "gross_pnl_usd"),
                    _finite(net_pnl_usd, "net_pnl_usd"),
                    exit_reason,
                    _json_text(meta),
                ),
            )

    def record_equity_point(
        self,
        *,
        sleeve: str,
        equity_usd: float,
        ts: datetime | str | None = None,
        realized_pnl_usd: float = 0.0,
        unrealized_pnl_usd: float = 0.0,
        drawdown_pct: float = 0.0,
    ) -> None:
        if sleeve not in HL_SLEEVES:
            raise ValueError(f"sleeve must be one of {HL_SLEEVES!r}")
        stamp = _iso(ts) or _utc_now().isoformat()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO hl_equity_curve(
                    sleeve, ts, equity_usd, realized_pnl_usd,
                    unrealized_pnl_usd, drawdown_pct
                ) VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(sleeve, ts) DO UPDATE SET
                    equity_usd = excluded.equity_usd,
                    realized_pnl_usd = excluded.realized_pnl_usd,
                    unrealized_pnl_usd = excluded.unrealized_pnl_usd,
                    drawdown_pct = excluded.drawdown_pct
                """,
                (
                    sleeve,
                    stamp,
                    _nonnegative(equity_usd, "equity_usd"),
                    _finite(realized_pnl_usd, "realized_pnl_usd"),
                    _finite(unrealized_pnl_usd, "unrealized_pnl_usd"),
                    _nonnegative(drawdown_pct, "drawdown_pct"),
                ),
            )

    def record_telemetry(
        self,
        *,
        sleeve: str,
        metric: str,
        value: float,
        ts: datetime | str | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        if sleeve not in HL_SLEEVES:
            raise ValueError(f"sleeve must be one of {HL_SLEEVES!r}")
        if not isinstance(metric, str) or not metric.strip():
            raise ValueError("metric must be a non-empty string")
        stamp = _iso(ts) or _utc_now().isoformat()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO hl_sleeve_telemetry(ts, sleeve, metric, value, meta_json)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(ts, sleeve, metric) DO UPDATE SET
                    value = excluded.value,
                    meta_json = excluded.meta_json
                """,
                (
                    stamp,
                    sleeve,
                    metric.strip(),
                    _finite(value, "value"),
                    _json_text(meta),
                ),
            )

    def record_shadow_episode(
        self, episode: ShadowCarryEpisode | Mapping[str, Any]
    ) -> None:
        episode = _coerce_shadow_episode(episode)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO hl_shadow_episodes(
                    episode_id, coin, entry_ts, exit_ts, worst_stop_multiple,
                    max_drawdown_pct, net_pnl_usd, ci_low_usd, squeeze_label,
                    meta_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(episode_id) DO UPDATE SET
                    coin = excluded.coin,
                    entry_ts = excluded.entry_ts,
                    exit_ts = excluded.exit_ts,
                    worst_stop_multiple = excluded.worst_stop_multiple,
                    max_drawdown_pct = excluded.max_drawdown_pct,
                    net_pnl_usd = excluded.net_pnl_usd,
                    ci_low_usd = excluded.ci_low_usd,
                    squeeze_label = excluded.squeeze_label,
                    meta_json = excluded.meta_json
                """,
                (
                    episode.episode_id,
                    episode.coin.strip().upper(),
                    _iso(episode.entry_ts),
                    _iso(episode.exit_ts),
                    episode.worst_stop_multiple,
                    episode.max_drawdown_pct,
                    episode.net_pnl_usd,
                    episode.ci_low_usd,
                    episode.squeeze_label,
                    "{}",
                ),
            )

    def load_sleeve_summary(self) -> dict[str, dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM hl_sleeve_state ORDER BY sleeve"
        ).fetchall()
        return {str(row["sleeve"]): dict(row) for row in rows}

    def load_positions(
        self, *, sleeve: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if sleeve is not None:
            if sleeve not in HL_SLEEVES:
                raise ValueError(f"sleeve must be one of {HL_SLEEVES!r}")
            clauses.append("sleeve = ?")
            values.append(sleeve)
        if status is not None:
            if status not in ("OPEN", "CLOSED"):
                raise ValueError("status must be 'OPEN' or 'CLOSED'")
            clauses.append("status = ?")
            values.append(status)
        query = "SELECT * FROM hl_positions"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY entry_ts, position_id"
        rows = self._conn.execute(query, tuple(values)).fetchall()
        return [dict(row) for row in rows]

    def load_equity_curve(
        self, *, sleeve: str | None = None
    ) -> list[dict[str, Any]]:
        if sleeve is not None:
            if sleeve not in HL_SLEEVES:
                raise ValueError(f"sleeve must be one of {HL_SLEEVES!r}")
            rows = self._conn.execute(
                "SELECT * FROM hl_equity_curve WHERE sleeve = ? ORDER BY ts",
                (sleeve,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM hl_equity_curve ORDER BY ts, sleeve"
            ).fetchall()
        return [dict(row) for row in rows]

    def load_telemetry(
        self, *, sleeve: str | None = None
    ) -> list[dict[str, Any]]:
        if sleeve is not None:
            if sleeve not in HL_SLEEVES:
                raise ValueError(f"sleeve must be one of {HL_SLEEVES!r}")
            rows = self._conn.execute(
                "SELECT * FROM hl_sleeve_telemetry WHERE sleeve = ? ORDER BY ts, metric",
                (sleeve,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM hl_sleeve_telemetry ORDER BY ts, sleeve, metric"
            ).fetchall()
        return [dict(row) for row in rows]

    def load_shadow_episodes(self) -> list[ShadowCarryEpisode]:
        rows = self._conn.execute(
            "SELECT * FROM hl_shadow_episodes ORDER BY episode_id"
        ).fetchall()
        return [
            ShadowCarryEpisode(
                episode_id=str(row["episode_id"]),
                coin=str(row["coin"]),
                worst_stop_multiple=float(row["worst_stop_multiple"]),
                max_drawdown_pct=float(row["max_drawdown_pct"]),
                net_pnl_usd=float(row["net_pnl_usd"]),
                squeeze_label=str(row["squeeze_label"]),
                ci_low_usd=(
                    None
                    if row["ci_low_usd"] is None
                    else float(row["ci_low_usd"])
                ),
                entry_ts=row["entry_ts"],
                exit_ts=row["exit_ts"],
            )
            for row in rows
        ]

    def tournament_snapshot(self) -> dict[str, Any]:
        sleeves = self.load_sleeve_summary()
        positions = self.load_positions()
        equity = self.load_equity_curve()
        telemetry = self.load_telemetry()
        episodes = self.load_shadow_episodes()
        closed = [row for row in positions if row["status"] == "CLOSED"]
        open_rows = [row for row in positions if row["status"] == "OPEN"]
        return {
            "schema_version": self.schema_version(),
            "engine_version": HL_OFFENSIVE_ENGINE_VERSION,
            "sleeves": sleeves,
            "positions": positions,
            "equity_curve": equity,
            "telemetry": telemetry,
            "shadow_episodes": [
                {
                    "episode_id": episode.episode_id,
                    "coin": episode.coin,
                    "worst_stop_multiple": episode.worst_stop_multiple,
                    "max_drawdown_pct": episode.max_drawdown_pct,
                    "net_pnl_usd": episode.net_pnl_usd,
                    "ci_low_usd": episode.ci_low_usd,
                    "squeeze_label": episode.squeeze_label,
                }
                for episode in episodes
            ],
            "totals": {
                "realized_pnl_usd": math.fsum(
                    float(row["net_pnl_usd"]) for row in closed
                ),
                "fees_usd": math.fsum(float(row["fee_usd"]) for row in closed),
                "funding_usd": math.fsum(
                    float(row["funding_usd"]) for row in closed
                ),
                "open_positions": len(open_rows),
                "closed_positions": len(closed),
            },
            "live_weights": {
                SLEEVE_2A: LIVE_WEIGHT_2A,
                SLEEVE_2B: LIVE_WEIGHT_2B,
                SLEEVE_2C: LIVE_WEIGHT_2C,
            },
        }

class HlOffensivePaperEngine:
    """Paper orchestration for the 50/50 2A/2B sleeves and zero-weight 2C."""

    def __init__(
        self,
        *,
        state_path: str | Path,
        hl_capital_usd: float,
        clock: Any | None = None,
    ) -> None:
        self.hl_capital_usd = _nonnegative(hl_capital_usd, "hl_capital_usd")
        self.sleeve_2a_capital_usd = LIVE_WEIGHT_2A * self.hl_capital_usd
        self.sleeve_2b_capital_usd = LIVE_WEIGHT_2B * self.hl_capital_usd
        self.shadow_config = ShadowAltCarryConfig()
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable or None")
        self._clock = clock or _utc_now
        self.store = HlOffensiveStateStore(state_path)
        self._seed_sleeves()

    def _seed_sleeves(self) -> None:
        """Seed sleeve rows without wiping existing persisted PnL/fees/funding/round_trips on restart."""
        stamp = self._clock()
        existing = self.store.load_sleeve_states()
        for sleeve, cap, eligible, weight in (
            (SLEEVE_2A, self.sleeve_2a_capital_usd, True, LIVE_WEIGHT_2A),
            (SLEEVE_2B, self.sleeve_2b_capital_usd, True, LIVE_WEIGHT_2B),
            (SLEEVE_2C, 0.0, False, LIVE_WEIGHT_2C),
        ):
            prev = existing.get(sleeve)
            self.store.record_sleeve_state(
                sleeve=sleeve,
                capital_usd=cap,
                live_eligible=eligible,
                live_weight=weight,
                realized_pnl_usd=prev["realized_pnl_usd"] if prev else 0.0,
                unrealized_pnl_usd=prev["unrealized_pnl_usd"] if prev else 0.0,
                fees_usd=prev["fees_usd"] if prev else 0.0,
                funding_usd=prev["funding_usd"] if prev else 0.0,
                max_drawdown_pct=prev["max_drawdown_pct"] if prev else 0.0,
                round_trips=prev["round_trips"] if prev else 0,
                updated_at=stamp,
            )

    def allocation(self) -> dict[str, float]:
        return {
            SLEEVE_2A: LIVE_WEIGHT_2A,
            SLEEVE_2B: LIVE_WEIGHT_2B,
            SLEEVE_2C: LIVE_WEIGHT_2C,
        }

    def select_carry_universe(
        self,
        contexts: Mapping[str, Mapping[str, Any]],
        spot_assets: Any,
        *,
        min_oi_usd: float = 5_000_000.0,
    ) -> tuple[SpotPerpUniverseEntry, ...]:
        return select_spot_perp_universe(
            contexts, spot_assets, min_oi_usd=min_oi_usd
        )

    def plan_carry_entry(self, **kwargs: Any) -> CarryEntryPlan:
        kwargs["sleeve_capital_usd"] = self.sleeve_2a_capital_usd
        return plan_carry_entry(**kwargs)

    def plan_tsmom_entry(self, **kwargs: Any) -> TsmomEntryPlan:
        kwargs["sleeve_capital_usd"] = self.sleeve_2b_capital_usd
        kwargs["open_positions"] = len(
            self.store.load_positions(sleeve=SLEEVE_2B, status="OPEN")
        )
        return plan_tsmom_entry(**kwargs)

    def check_carry_collateral(
        self, plan: CarryEntryPlan, **kwargs: Any
    ) -> CarryCollateralCheck:
        return check_carry_collateral(plan, **kwargs)

    def auto_rebalance_carry_collateral(
        self, plan: CarryEntryPlan, **kwargs: Any
    ) -> CarryCollateralCheck:
        check = check_carry_collateral(plan, **kwargs)
        self.store.record_telemetry(
            sleeve=SLEEVE_2A,
            metric="carry_collateral_top_up_usd",
            value=check.top_up_usd,
            meta={
                "action": check.action,
                "buffer_pct": check.current_buffer_pct,
                "new_margin_usd": check.new_margin_usd,
            },
        )
        return check

    def record_carry_result(
        self,
        *,
        position_id: str,
        plan: CarryEntryPlan,
        result: CarrySimulationResult,
        entry_ts: datetime | str,
        exit_ts: datetime | str,
    ) -> None:
        if not isinstance(plan, CarryEntryPlan):
            raise TypeError("plan must be a CarryEntryPlan")
        if not isinstance(result, CarrySimulationResult):
            raise TypeError("result must be a CarrySimulationResult")
        self.store.record_position(
            position_id=position_id,
            sleeve=SLEEVE_2A,
            coin=plan.coin,
            side="LONG",
            status="CLOSED",
            live_eligible=True,
            entry_ts=entry_ts,
            exit_ts=exit_ts,
            entry_price=plan.spot_price,
            exit_price=result.exit_spot_price,
            quantity=plan.spot_qty,
            notional_usd=plan.notional_usd,
            leverage=plan.leverage,
            margin_mode=plan.margin_mode,
            entry_fee_bps=(
                plan.spot_maker_fee_bps + plan.perp_maker_fee_bps
            ),
            exit_fee_bps=(
                HYPERLIQUID_SPOT_TAKER_FEE_BPS
                + HYPERLIQUID_PERP_TAKER_FEE_BPS
                if result.liquidated
                else plan.spot_maker_fee_bps + plan.perp_maker_fee_bps
            ),
            fee_usd=result.fees_usd,
            funding_usd=result.funding_usd,
            gross_pnl_usd=result.gross_pnl_usd,
            net_pnl_usd=result.net_pnl_usd,
            exit_reason=result.exit_reason,
            meta={
                "perp_qty": plan.perp_qty,
                "baseline_interest_usd": result.baseline_interest_usd,
                "excess_over_baseline_usd": result.excess_over_baseline_usd,
                "max_drawdown_pct": result.max_drawdown_pct,
            },
        )

    def record_tsmom_result(
        self,
        *,
        position_id: str,
        plan: TsmomEntryPlan,
        result: TsmomSimulationResult,
        entry_ts: datetime | str,
        exit_ts: datetime | str,
    ) -> None:
        if not isinstance(plan, TsmomEntryPlan):
            raise TypeError("plan must be a TsmomEntryPlan")
        if not isinstance(result, TsmomSimulationResult):
            raise TypeError("result must be a TsmomSimulationResult")
        self.store.record_position(
            position_id=position_id,
            sleeve=SLEEVE_2B,
            coin=plan.coin,
            side=result.side,
            status="CLOSED",
            live_eligible=True,
            entry_ts=entry_ts,
            exit_ts=exit_ts,
            entry_price=result.entry_price,
            exit_price=result.exit_price,
            quantity=result.quantity,
            notional_usd=plan.notional_usd,
            leverage=plan.leverage,
            margin_mode=plan.margin_mode,
            entry_fee_bps=plan.maker_fee_bps,
            exit_fee_bps=(
                plan.taker_stop_fee_bps
                if result.stop_triggered
                else plan.maker_fee_bps
            ),
            fee_usd=result.fees_usd,
            funding_usd=result.funding_usd,
            gross_pnl_usd=result.gross_pnl_usd,
            net_pnl_usd=result.net_pnl_usd,
            exit_reason=result.exit_reason,
            meta={
                "stop_price": result.stop_price,
                "stop_triggered": result.stop_triggered,
                "slippage_usd": result.slippage_usd,
                "exit_cost_bps": result.exit_cost_bps,
            },
        )

    def record_shadow_episode(self, episode: ShadowCarryEpisode | Mapping[str, Any]) -> None:
        self.store.record_shadow_episode(episode)

    def shadow_graduation(
        self, *, ci_low_usd: float | None = None
    ) -> ShadowGraduationCheck:
        return shadow_graduation_check(
            self.store.load_shadow_episodes(), ci_low_usd=ci_low_usd
        )

    def snapshot(self) -> dict[str, Any]:
        return self.store.tournament_snapshot()

    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> "HlOffensivePaperEngine":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

__all__ = [
    "CarryCollateralCheck",
    "CarryEntryPlan",
    "CarrySimulationResult",
    "CrowdingDecision",
    "HL_OFFENSIVE_ENGINE_VERSION",
    "HL_OFFENSIVE_SCHEMA_VERSION",
    "HL_SLEEVES",
    "HlOffensivePaperEngine",
    "HlOffensiveStateStore",
    "LIVE_WEIGHT_2A",
    "LIVE_WEIGHT_2B",
    "LIVE_WEIGHT_2C",
    "SLEEVE_2A",
    "SLEEVE_2A_ENTRY_FUNDING_APR",
    "SLEEVE_2A_EXIT_EMA_HOURS",
    "SLEEVE_2A_EXIT_FUNDING_APR",
    "SLEEVE_2A_EXIT_NEGATIVE_FUNDING_HOURS",
    "SLEEVE_2A_MAX_LEVERAGE",
    "SLEEVE_2A_MIN_LEVERAGE",
    "SLEEVE_2A_MIN_LIQ_BUFFER_PCT",
    "SLEEVE_2A_MIN_NET_CARRY_PCT",
    "SLEEVE_2A_REBALANCE_TARGET_PCT",
    "SLEEVE_2A_REBALANCE_TRIGGER_PCT",
    "SLEEVE_2B",
    "SLEEVE_2B_BASE_UNIVERSE",
    "SLEEVE_2B_MAX_CONCURRENT",
    "SLEEVE_2B_MAX_PAYING_FUNDING_APR",
    "SLEEVE_2B_MAX_RISK_PCT",
    "SLEEVE_2B_STOP_ATR_MULTIPLE",
    "SLEEVE_2C",
    "SLEEVE_2C_LIVE_WEIGHT",
    "SLEEVE_2C_MAX_LEVERAGE",
    "SLEEVE_2C_MAX_DRAWDOWN_PCT",
    "SLEEVE_2C_MAX_WORST_STOP_MULTIPLE",
    "SLEEVE_2C_MIN_EPISODES",
    "ShadowAltCarryConfig",
    "ShadowCarryEpisode",
    "ShadowCarryPositionPlan",
    "ShadowGraduationCheck",
    "TsmomEntryPlan",
    "TsmomSignal",
    "TsmomSimulationResult",
    "TsmomUniverseEntry",
    "check_carry_collateral",
    "build_tsmom_context_from_candles",
    "evaluate_crowding",
    "maker_limit_fill",
    "plan_carry_entry",
    "plan_shadow_alt_carry",
    "plan_tsmom_entry",
    "select_spot_perp_universe",
    "select_tsmom_universe",
    "shadow_graduation_check",
    "simulate_spot_perp_carry",
    "simulate_tsmom",
    "stop_exit_cost_bps",
    "tsmom_signal",
]
