"""Cross-venue capital router (SPEC-W7-06, FBOT-07).

Rebuilt with formal invariants:
  1. Overflow-safe tilt_factor: clamps exponent BEFORE math.exp (never OverflowError).
  2. Symmetric proportional venue-headroom redistribution: same-venue sibling sleeves
     share remaining venue headroom simultaneously (eliminates greedy tuple-order bias).
  3. Strict input validation: rejects NaN/Inf/bool, equity < $1000, positive drawdowns,
     and unknown sleeves; scale-invariant post-condition verification.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from src.primitives import require_finite, safe_exp_clamped

__all__ = [
    "MIN_EQUITY_USD",
    "SLEEVE_POLYMARKET",
    "SLEEVE_KALSHI",
    "SLEEVE_HL_CARRY",
    "SLEEVE_HL_TSMOM",
    "SLEEVE_ALPACA",
    "SLEEVE_RESERVE",
    "LIVE_SLEEVES",
    "SLEEVE_VENUE",
    "VENUE_CAPS",
    "CapitalAllocation",
    "allocate_capital",
    "tier_base_weights",
    "tilt_factor",
    "venue_totals",
    "validate_weights",
]

MIN_EQUITY_USD = 1000.0
SLEEVE_POLYMARKET = "polymarket"
SLEEVE_KALSHI = "kalshi"
SLEEVE_HL_CARRY = "hl_carry"
SLEEVE_HL_TSMOM = "hl_tsmom"
SLEEVE_ALPACA = "alpaca"
SLEEVE_RESERVE = "reserve"

LIVE_SLEEVES: tuple[str, ...] = (
    SLEEVE_POLYMARKET,
    SLEEVE_KALSHI,
    SLEEVE_HL_CARRY,
    SLEEVE_HL_TSMOM,
    SLEEVE_ALPACA,
)
ALL_SLEEVES: frozenset[str] = frozenset(LIVE_SLEEVES) | {SLEEVE_RESERVE}
SLEEVE_VENUE: dict[str, str] = {
    SLEEVE_POLYMARKET: "PM",
    SLEEVE_KALSHI: "PM",
    SLEEVE_HL_CARRY: "HL",
    SLEEVE_HL_TSMOM: "HL",
    SLEEVE_ALPACA: "Alpaca",
}
VENUE_CAPS: dict[str, float] = {"PM": 0.60, "HL": 0.45, "Alpaca": 0.50}
_TOL = 1e-9


def _require_equity(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"equity_usd must be a finite number, got {value!r}")
    number = require_finite(value, "equity_usd")
    if number <= 0.0:
        raise ValueError(f"equity_usd must be positive, got {number!r}")
    if number < MIN_EQUITY_USD:
        raise ValueError(f"equity_usd {number:.2f} is below minimum capital ${MIN_EQUITY_USD:.0f}")
    return number


def tilt_factor(g_hat: float) -> float:
    """Return clip(exp(2.0 * g_hat), 0.5, 1.5) without ever overflowing."""
    number = require_finite(g_hat, "g_hat_28d")
    return safe_exp_clamped(2.0 * number, low=0.5, high=1.5)


def _tier_for(equity: float) -> str:
    if equity < 2500.0:
        return "tier_1"
    if equity < 5000.0:
        return "tier_2"
    if equity < 15000.0:
        return "tier_3"
    return "tier_4"


def _venue_headroom(venue: str, weights: Mapping[str, float]) -> float:
    cap = VENUE_CAPS.get(venue, 1.0)
    current = sum(weights.get(s, 0.0) for s in LIVE_SLEEVES if SLEEVE_VENUE[s] == venue)
    return max(0.0, cap - current)


def _sleeve_cap_headroom(
    sleeve: str, weights: Mapping[str, float], capacity_caps: Mapping[str, float] | None
) -> float:
    if capacity_caps is None or sleeve not in capacity_caps:
        return 1.0
    return max(0.0, float(capacity_caps[sleeve]) - float(weights.get(sleeve, 0.0)))


def _redistribute(
    amount: float,
    weights: dict[str, float],
    *,
    excluded: frozenset[str] = frozenset(),
    capacity_caps: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Symmetric, caps-aware proportional redistribution; overflow flows to reserve.

    Simultaneously scales proposed additions per venue whenever a venue's combined
    additions exceed its remaining headroom — eliminating greedy tuple-order bias!
    """
    if amount <= _TOL:
        return weights
    remaining = float(amount)
    for _ in range(16):
        if remaining <= _TOL:
            break
        eligible = [
            s
            for s in LIVE_SLEEVES
            if s not in excluded
            and weights.get(s, 0.0) > _TOL
            and _venue_headroom(SLEEVE_VENUE[s], weights) > _TOL
            and _sleeve_cap_headroom(s, weights, capacity_caps) > _TOL
        ]
        if not eligible:
            break
        base_sum = sum(weights[s] for s in eligible)
        if base_sum <= _TOL:
            break
        # Step 1: propose proportional shares bounded by each sleeve's own capacity cap.
        proposed: dict[str, float] = {}
        for s in eligible:
            share = remaining * (weights[s] / base_sum)
            proposed[s] = min(share, _sleeve_cap_headroom(s, weights, capacity_caps))
        # Step 2: scale down SIMULTANEOUSLY per venue so sibling sleeves share headroom fairly.
        for venue in VENUE_CAPS:
            v_sleeves = [s for s in eligible if SLEEVE_VENUE[s] == venue]
            if not v_sleeves:
                continue
            v_proposed = sum(proposed[s] for s in v_sleeves)
            v_room = _venue_headroom(venue, weights)
            if v_proposed > v_room + _TOL and v_proposed > _TOL:
                scale = v_room / v_proposed
                for s in v_sleeves:
                    proposed[s] *= scale
        placed = sum(proposed.values())
        if placed <= _TOL:
            break
        for s, add in proposed.items():
            weights[s] = weights.get(s, 0.0) + add
        remaining -= placed
    if remaining > _TOL:
        weights[SLEEVE_RESERVE] = weights.get(SLEEVE_RESERVE, 0.0) + remaining
    return weights


def tier_base_weights(equity_usd: Any, *, alpaca_graduated: bool = False) -> dict[str, float]:
    """Return base weights per equity tier (redistributing ungraduated Alpaca symmetrically)."""
    equity = _require_equity(equity_usd)
    if not isinstance(alpaca_graduated, bool):
        raise ValueError("alpaca_graduated must be a bool")
    tier = _tier_for(equity)
    if tier == "tier_1":
        weights = {
            SLEEVE_POLYMARKET: 0.30,
            SLEEVE_KALSHI: 0.25,
            SLEEVE_HL_CARRY: 0.20,
            SLEEVE_HL_TSMOM: 0.20,
            SLEEVE_ALPACA: 0.0,
            SLEEVE_RESERVE: 0.05,
        }
    elif tier == "tier_2":
        weights = {
            SLEEVE_POLYMARKET: 0.45 * 0.30 / 0.55,
            SLEEVE_KALSHI: 0.45 * 0.25 / 0.55,
            SLEEVE_HL_CARRY: 0.175,
            SLEEVE_HL_TSMOM: 0.175,
            SLEEVE_ALPACA: 0.20,
            SLEEVE_RESERVE: 0.0,
        }
    elif tier == "tier_3":
        weights = {
            SLEEVE_POLYMARKET: 0.35 * 0.30 / 0.55,
            SLEEVE_KALSHI: 0.35 * 0.25 / 0.55,
            SLEEVE_HL_CARRY: 0.175,
            SLEEVE_HL_TSMOM: 0.175,
            SLEEVE_ALPACA: 0.30,
            SLEEVE_RESERVE: 0.0,
        }
    else:
        weights = {
            SLEEVE_POLYMARKET: 0.25 * 0.30 / 0.55,
            SLEEVE_KALSHI: 0.25 * 0.25 / 0.55,
            SLEEVE_HL_CARRY: 0.175,
            SLEEVE_HL_TSMOM: 0.175,
            SLEEVE_ALPACA: 0.40,
            SLEEVE_RESERVE: 0.0,
        }
    if not alpaca_graduated and weights[SLEEVE_ALPACA] > 0.0:
        excess = weights[SLEEVE_ALPACA]
        weights[SLEEVE_ALPACA] = 0.0
        weights = _redistribute(excess, weights)
    return weights


def _validate_sleeve_map(value: Mapping[str, Any] | None, name: str) -> dict[str, float]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be a mapping, got {type(value).__name__}")
    out: dict[str, float] = {}
    for key, item in value.items():
        if key not in LIVE_SLEEVES:
            raise ValueError(f"{name} contains unknown sleeve {key!r}")
        out[str(key)] = require_finite(item, f"{name}[{key!r}]")
    return out


def _enforce_venue_caps(
    weights: dict[str, float],
    *,
    excluded: frozenset[str] = frozenset(),
    capacity_caps: Mapping[str, float] | None = None,
) -> dict[str, float]:
    for _ in range(12):
        changed = False
        for venue, cap in VENUE_CAPS.items():
            sleeves = [s for s in LIVE_SLEEVES if SLEEVE_VENUE[s] == venue]
            total = sum(weights.get(s, 0.0) for s in sleeves)
            if total > cap + _TOL:
                excess = total - cap
                scale = cap / total if total > _TOL else 0.0
                for s in sleeves:
                    weights[s] = weights.get(s, 0.0) * scale
                weights = _redistribute(
                    excess,
                    weights,
                    excluded=excluded | frozenset(sleeves),
                    capacity_caps=capacity_caps,
                )
                changed = True
        if not changed:
            break
    return weights


def _apply_capacity_clip(
    weights: dict[str, float],
    capacities: dict[str, float],
    equity: float,
    *,
    demoted: frozenset[str] = frozenset(),
) -> dict[str, float]:
    cap_w = {s: max(0.0, float(capacities[s]) / equity) for s in capacities}
    capped: set[str] = set(demoted)
    for _ in range(12):
        changed = False
        for sleeve, clip in cap_w.items():
            current = weights.get(sleeve, 0.0)
            if current > clip:
                excess = current - clip
                weights[sleeve] = clip
                capped.add(sleeve)
                weights = _redistribute(
                    excess, weights, excluded=frozenset(capped), capacity_caps=cap_w
                )
                changed = True
        weights = _enforce_venue_caps(weights, excluded=frozenset(capped), capacity_caps=cap_w)
        if not changed:
            break
    return weights


def venue_totals(weights: Mapping[str, float]) -> dict[str, float]:
    totals = {"PM": 0.0, "HL": 0.0, "Alpaca": 0.0}
    for sleeve in LIVE_SLEEVES:
        totals[SLEEVE_VENUE[sleeve]] += float(weights.get(sleeve, 0.0))
    return totals


def validate_weights(weights: Mapping[str, float]) -> bool:
    if not isinstance(weights, Mapping):
        return False
    for key, value in weights.items():
        if key not in ALL_SLEEVES:
            return False
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        fval = float(value)
        if not math.isfinite(fval) or fval < 0.0:
            return False
    total = sum(float(v) for v in weights.values())
    return abs(total - 1.0) <= _TOL


def _verify_router_invariants(
    weights: Mapping[str, float], capacities: Mapping[str, float], equity: float
) -> None:
    if not validate_weights(weights):
        raise ValueError(f"router invariant violated: invalid weights {dict(weights)!r}")
    totals = venue_totals(weights)
    for venue, cap in VENUE_CAPS.items():
        if totals[venue] > cap + _TOL:
            raise ValueError(f"router invariant violated: venue {venue!r} total {totals[venue]!r} > {cap!r}")
    # Scale-invariant tolerance so huge equities (e.g. $1B) never falsely fail float rounding.
    cap_tol = max(1e-6, 1e-9 * equity)
    for sleeve, capacity_usd in capacities.items():
        allocated = float(weights.get(sleeve, 0.0)) * equity
        if allocated > float(capacity_usd) + cap_tol:
            raise ValueError(
                f"router invariant violated: sleeve {sleeve!r} allocation {allocated!r} > {capacity_usd!r}"
            )


@dataclass(frozen=True)
class CapitalAllocation:
    equity_usd: float
    tier: str
    weights: Mapping[str, float] = field(default_factory=dict)
    allocations_usd: Mapping[str, float] = field(default_factory=dict)
    demoted_sleeves: tuple[str, ...] = ()
    alpaca_paper_active: bool = True
    alpaca_live_active: bool = False
    sgov_idle_cash_enabled: bool = False
    regime_throttle: float = 1.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "weights", MappingProxyType(dict(self.weights)))
        object.__setattr__(self, "allocations_usd", MappingProxyType(dict(self.allocations_usd)))
        object.__setattr__(self, "demoted_sleeves", tuple(self.demoted_sleeves))


def allocate_capital(
    equity_usd: Any,
    *,
    g_hat_28d: Mapping[str, Any] | None = None,
    drawdowns: Mapping[str, Any] | None = None,
    drawdown_pct: Mapping[str, Any] | None = None,
    capacities: Mapping[str, Any] | None = None,
    fillable_depth_14d_usd: Mapping[str, Any] | None = None,
    capacity_usd: Mapping[str, Any] | None = None,
    regime_throttle: Any = 1.0,
    alpaca_graduated: bool = False,
) -> CapitalAllocation:
    """Route equity_usd across venues (pure, symmetric, overflow-safe, fail-closed)."""
    equity = _require_equity(equity_usd)
    if not isinstance(alpaca_graduated, bool):
        raise ValueError("alpaca_graduated must be a bool")
    throttle = min(1.2, max(0.7, require_finite(regime_throttle, "regime_throttle")))

    tilts = _validate_sleeve_map(g_hat_28d, "g_hat_28d")
    raw_dd = drawdowns if (drawdowns is not None and len(drawdowns) > 0) else drawdown_pct
    drawdown_map = _validate_sleeve_map(raw_dd, "drawdowns")
    for s, dd in drawdown_map.items():
        if dd > 0.0:
            raise ValueError(f"drawdowns[{s!r}] must be <= 0.0, got {dd!r}")

    merged_capacities: dict[str, float] = {}
    for alias, name in (
        (capacities, "capacities"),
        (fillable_depth_14d_usd, "fillable_depth_14d_usd"),
        (capacity_usd, "capacity_usd"),
    ):
        if alias is not None:
            for sleeve, value in _validate_sleeve_map(alias, name).items():
                if value < 0.0:
                    raise ValueError(f"{name}[{sleeve!r}] must be >= 0")
                merged_capacities[sleeve] = value

    tier = _tier_for(equity)
    weights = tier_base_weights(equity, alpaca_graduated=alpaca_graduated)

    # Single-sleeve drawdown auto-demotion (<= -30%)
    demoted = tuple(sorted(s for s, dd in drawdown_map.items() if dd <= -0.30))
    demoted_set = frozenset(demoted)
    if demoted:
        demoted_weight = sum(weights.get(s, 0.0) for s in demoted)
        for sleeve in demoted:
            weights[sleeve] = 0.0
        weights = _redistribute(demoted_weight, weights, excluded=demoted_set)

    # Dynamic exp(2*g_hat) tilt preserving reserve share
    reserve_base = weights.get(SLEEVE_RESERVE, 0.0)
    active_live = [s for s in LIVE_SLEEVES if weights.get(s, 0.0) > _TOL]
    if active_live:
        tilted = {s: weights[s] * tilt_factor(tilts.get(s, 0.0)) for s in active_live}
        tilted_total = sum(tilted.values())
        live_target = max(0.0, 1.0 - reserve_base)
        if tilted_total > _TOL:
            scale = live_target / tilted_total
            for sleeve in active_live:
                weights[sleeve] = tilted[sleeve] * scale
        weights[SLEEVE_RESERVE] = reserve_base

    # Dual-Horizon global regime throttle
    live_total = sum(weights.get(s, 0.0) for s in LIVE_SLEEVES)
    if live_total > _TOL:
        for sleeve in LIVE_SLEEVES:
            weights[sleeve] = weights.get(sleeve, 0.0) * throttle
        new_live = sum(weights.get(s, 0.0) for s in LIVE_SLEEVES)
        if new_live > 1.0:
            for sleeve in LIVE_SLEEVES:
                weights[sleeve] /= new_live
            weights[SLEEVE_RESERVE] = 0.0
        else:
            weights[SLEEVE_RESERVE] = 1.0 - new_live

    # Capacity clipping & hard venue caps (always preserving demoted exclusion)
    cap_caps: dict[str, float] = {}
    if merged_capacities:
        weights = _apply_capacity_clip(weights, merged_capacities, equity, demoted=demoted_set)
        cap_caps = {s: max(0.0, float(merged_capacities[s]) / equity) for s in merged_capacities}
    weights = _enforce_venue_caps(weights, excluded=demoted_set, capacity_caps=cap_caps)

    # Exact unit-sum non-negative hygiene
    for s in list(weights):
        if weights[s] < 0.0:
            weights[s] = 0.0
    live_sum = sum(weights.get(s, 0.0) for s in LIVE_SLEEVES)
    if live_sum > 1.0:
        for s in LIVE_SLEEVES:
            weights[s] /= live_sum
        weights[SLEEVE_RESERVE] = 0.0
    else:
        weights[SLEEVE_RESERVE] = 1.0 - live_sum

    allocations = {s: float(weights.get(s, 0.0)) * equity for s in weights}
    _verify_router_invariants(weights, merged_capacities, equity)
    return CapitalAllocation(
        equity_usd=equity,
        tier=tier,
        weights=dict(weights),
        allocations_usd=allocations,
        demoted_sleeves=demoted,
        alpaca_paper_active=True,
        alpaca_live_active=bool(alpaca_graduated and weights.get(SLEEVE_ALPACA, 0.0) > _TOL),
        sgov_idle_cash_enabled=bool(equity >= 25000.0),
        regime_throttle=throttle,
    )
