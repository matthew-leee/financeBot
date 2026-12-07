"""Cross-venue capital router (SPEC-W7-06, FBOT-07).

Pure, deterministic equity-tier splitter with exp(2*g_hat) tilt,
14-day fillable-depth capacity clipping, Dual-Horizon regime throttle,
hard venue caps and -30% single-sleeve drawdown auto-demotion.

Fail closed: non-finite / bool / non-positive equity, non-finite /
bool regime throttle or tilt, and corrupt drawdown/capacity maps all
raise ``ValueError``. Equity below ``$1,000`` is below the minimum
capital for the offensive engine and raises ``ValueError`` (reserve-only
parking below $1,000 is an operator choice, not a router promise).

Sleeve keys
-----------
``polymarket``, ``kalshi``, ``hl_carry``, ``hl_tsmom``, ``alpaca``,
``reserve`` (cash reserve / SGOV buffer when enabled).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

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

SLEEVE_VENUE: dict[str, str] = {
    SLEEVE_POLYMARKET: "PM",
    SLEEVE_KALSHI: "PM",
    SLEEVE_HL_CARRY: "HL",
    SLEEVE_HL_TSMOM: "HL",
    SLEEVE_ALPACA: "Alpaca",
}

VENUE_CAPS: dict[str, float] = {"PM": 0.60, "HL": 0.45, "Alpaca": 0.50}

_TOL = 1e-9


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _require_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return number


def _require_equity(value: Any) -> float:
    number = _require_finite(value, "equity_usd")
    if number <= 0:
        raise ValueError(f"equity_usd must be positive, got {number!r}")
    if number < MIN_EQUITY_USD:
        raise ValueError(
            f"equity_usd {number:.2f} is below minimum capital ${MIN_EQUITY_USD:.0f}; "
            "router fails closed below minimum capital"
        )
    return number


def tilt_factor(g_hat: float) -> float:
    """Return ``clip(exp(2.0 * g_hat), 0.5, 1.5)`` with fail-closed inputs."""
    number = _require_finite(g_hat, "g_hat_28d")
    tilted = math.exp(2.0 * number)
    return min(1.5, max(0.5, tilted))


def _tier_for(equity: float) -> str:
    if equity < 2500.0:
        return "tier_1"
    if equity < 5000.0:
        return "tier_2"
    if equity < 15000.0:
        return "tier_3"
    return "tier_4"


def tier_base_weights(
    equity_usd: Any, *, alpaca_graduated: bool = False
) -> dict[str, float]:
    """Return raw base weights per equity tier (before tilt/throttle/caps).

    Ungraduated Alpaca weights are redistributed to passing live
    sleeves (proportional to their base) respecting venue caps; any
    excess above caps flows to reserve.
    """
    equity = _require_equity(equity_usd)
    if not isinstance(alpaca_graduated, bool):
        raise ValueError("alpaca_graduated must be a bool")
    tier = _tier_for(equity)
    if tier == "tier_1":
        # 55% PM (30/25), 40% HL (20/20), 5% reserve, 0% live Alpaca.
        weights: dict[str, float] = {
            SLEEVE_POLYMARKET: 0.30,
            SLEEVE_KALSHI: 0.25,
            SLEEVE_HL_CARRY: 0.20,
            SLEEVE_HL_TSMOM: 0.20,
            SLEEVE_ALPACA: 0.0,
            SLEEVE_RESERVE: 0.05,
        }
    elif tier == "tier_2":
        # 45% PM, 35% HL, 20% Alpaca.
        weights = {
            SLEEVE_POLYMARKET: 0.45 * 0.30 / 0.55,
            SLEEVE_KALSHI: 0.45 * 0.25 / 0.55,
            SLEEVE_HL_CARRY: 0.175,
            SLEEVE_HL_TSMOM: 0.175,
            SLEEVE_ALPACA: 0.20,
            SLEEVE_RESERVE: 0.0,
        }
    elif tier == "tier_3":
        # 35% PM, 35% HL, 30% Alpaca.
        weights = {
            SLEEVE_POLYMARKET: 0.35 * 0.30 / 0.55,
            SLEEVE_KALSHI: 0.35 * 0.25 / 0.55,
            SLEEVE_HL_CARRY: 0.175,
            SLEEVE_HL_TSMOM: 0.175,
            SLEEVE_ALPACA: 0.30,
            SLEEVE_RESERVE: 0.0,
        }
    else:
        # 25% PM, 35% HL, 40% Alpaca.
        weights = {
            SLEEVE_POLYMARKET: 0.25 * 0.30 / 0.55,
            SLEEVE_KALSHI: 0.25 * 0.25 / 0.55,
            SLEEVE_HL_CARRY: 0.175,
            SLEEVE_HL_TSMOM: 0.175,
            SLEEVE_ALPACA: 0.40,
            SLEEVE_RESERVE: 0.0,
        }
    if not alpaca_graduated and weights[SLEEVE_ALPACA] > 0.0:
        excess = weights.pop(SLEEVE_ALPACA)
        weights[SLEEVE_ALPACA] = 0.0
        weights = _redistribute(excess, weights)
    return weights


def _redistribute(
    amount: float,
    weights: dict[str, float],
    *,
    excluded: frozenset[str] = frozenset(),
    capacity_caps: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Redistribute ``amount`` to live sleeves proportionally, caps-aware.

    Any amount that cannot fit under the hard venue caps (and, when
    ``capacity_caps`` maps sleeve -> cap weight, under per-sleeve
    fillable-depth capacity caps) flows to reserve. ``excluded`` sleeves
    (demoted / already capacity-capped) never receive redistributed
    weight. The single post-loop reserve add covers the whole unplaced
    remainder: in-loop early exits must NOT add to ``reserve_add``
    themselves or the remainder would be double-counted.
    """
    if amount <= _TOL:
        return weights
    remaining = float(amount)
    reserve_add = 0.0
    for _ in range(10):
        if remaining <= _TOL:
            break
        # Only sleeves whose venue (and capacity, when given) still has
        # headroom can receive weight; capping the eligible set prevents
        # capped sleeves from wasting proportional shares and stalling
        # convergence.
        live = [
            s
            for s in LIVE_SLEEVES
            if s not in excluded
            and _sleeve_headroom(s, weights, capacity_caps) > _TOL
        ]
        if not live:
            break
        base_sum = sum(weights.get(s, 0.0) for s in live)
        if base_sum <= _TOL:
            break
        props = {s: weights.get(s, 0.0) / base_sum for s in live}
        placed = 0.0
        new_weights = dict(weights)
        for sleeve in live:
            share = remaining * props.get(sleeve, 0.0)
            if share <= 0.0:
                continue
            headroom = _sleeve_headroom(sleeve, new_weights, capacity_caps)
            add = min(share, max(0.0, headroom))
            if add > 0.0:
                new_weights[sleeve] = new_weights.get(sleeve, 0.0) + add
                placed += add
        if placed <= _TOL:
            break
        weights = new_weights
        remaining -= placed
    if remaining > _TOL:
        reserve_add = remaining
    if reserve_add > 0.0:
        weights[SLEEVE_RESERVE] = weights.get(SLEEVE_RESERVE, 0.0) + reserve_add
    return weights


def _venue_headroom(sleeve: str, weights: Mapping[str, float]) -> float:
    venue = SLEEVE_VENUE.get(sleeve, "")
    cap = VENUE_CAPS.get(venue, 1.0)
    current = sum(weights.get(s, 0.0) for s in LIVE_SLEEVES if SLEEVE_VENUE.get(s) == venue)
    return cap - current


def _sleeve_headroom(
    sleeve: str,
    weights: Mapping[str, float],
    capacity_caps: Mapping[str, float] | None,
) -> float:
    """Headroom for one sleeve: venue cap and (optional) capacity cap."""
    headroom = _venue_headroom(sleeve, weights)
    if capacity_caps is not None and sleeve in capacity_caps:
        capacity_headroom = float(capacity_caps[sleeve]) - float(
            weights.get(sleeve, 0.0)
        )
        headroom = min(headroom, capacity_headroom)
    return headroom


def _validate_sleeve_map(
    value: Mapping[str, Any] | None, name: str
) -> dict[str, float]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be a mapping of sleeve -> number, got {type(value).__name__}")
    out: dict[str, float] = {}
    for key, item in value.items():
        if key not in LIVE_SLEEVES:
            raise ValueError(f"{name} contains unknown sleeve {key!r}")
        out[str(key)] = _require_finite(item, f"{name}[{key!r}]")
    return out


def _enforce_venue_caps(
    weights: dict[str, float],
    *,
    capacity_caps: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Clip each venue to its hard cap; excess flows to headroom then reserve.

    ``capacity_caps`` (sleeve -> cap weight) threads through to
    :func:`_redistribute` so venue-cap excess never pushes a
    capacity-capped sleeve back above its fillable-depth cap.
    """
    for _ in range(10):
        changed = False
        for venue, cap in VENUE_CAPS.items():
            sleeves = [s for s in LIVE_SLEEVES if SLEEVE_VENUE[s] == venue]
            total = sum(weights.get(s, 0.0) for s in sleeves)
            if total > cap + _TOL:
                excess = total - cap
                if total <= _TOL:
                    for s in sleeves:
                        weights[s] = 0.0
                else:
                    scale = cap / total
                    for s in sleeves:
                        weights[s] = weights.get(s, 0.0) * scale
                # Route the clipped excess to remaining venues with
                # headroom (respecting caps and capacity caps), else reserve.
                weights = _redistribute(
                    excess,
                    weights,
                    excluded=frozenset(sleeves),
                    capacity_caps=capacity_caps,
                )
                changed = True
        if not changed:
            break
    return weights


def _capacity_cap_weights(
    capacities: Mapping[str, float], equity: float
) -> dict[str, float]:
    """Convert USD capacity caps to fractional cap weights at ``equity``."""
    return {
        sleeve: max(0.0, float(capacities[sleeve]) / equity)
        for sleeve in capacities
    }


def _apply_capacity_clip(
    weights: dict[str, float], capacities: dict[str, float], equity: float
) -> dict[str, float]:
    """Clip sleeves to 14d fillable-depth caps until stable.

    Redistribution from both capacity clipping and venue-cap enforcement
    is capacity-aware (via ``capacity_caps``), so a capacity-capped
    sleeve can never be pushed back above its own cap by a later
    redistribution step, and venue caps are re-checked each pass.
    """
    cap_w = _capacity_cap_weights(capacities, equity)
    capped: set[str] = set()
    for _ in range(10):
        changed = False
        for sleeve, clip in cap_w.items():
            current = weights.get(sleeve, 0.0)
            if current > clip + _TOL:
                excess = current - clip
                weights[sleeve] = clip
                capped.add(sleeve)
                weights = _redistribute(
                    excess,
                    weights,
                    excluded=frozenset(capped),
                    capacity_caps=cap_w,
                )
                changed = True
        weights = _enforce_venue_caps(weights, capacity_caps=cap_w)
        if not changed:
            break
    return weights


def _verify_router_invariants(
    weights: Mapping[str, float],
    capacities: Mapping[str, float],
    equity: float,
) -> None:
    """Fail-closed post-condition: finite, non-negative, capped, unit-sum."""
    for sleeve, value in weights.items():
        if isinstance(value, bool) or not math.isfinite(float(value)):
            raise ValueError(
                f"router invariant violated: weight[{sleeve!r}] is not finite: {value!r}"
            )
        if float(value) < -_TOL:
            raise ValueError(
                f"router invariant violated: weight[{sleeve!r}] is negative: {value!r}"
            )
    if not validate_weights(weights):
        raise ValueError(
            f"router invariant violated: weights do not sum to 1.0: {dict(weights)!r}"
        )
    totals = venue_totals(weights)
    for venue, cap in VENUE_CAPS.items():
        if totals[venue] > cap + _TOL:
            raise ValueError(
                f"router invariant violated: venue {venue!r} total "
                f"{totals[venue]!r} exceeds cap {cap!r}"
            )
    for sleeve, capacity_usd in capacities.items():
        allocated = float(weights.get(sleeve, 0.0)) * equity
        if allocated > float(capacity_usd) + 1e-6:
            raise ValueError(
                f"router invariant violated: sleeve {sleeve!r} allocation "
                f"{allocated!r} exceeds fillable-depth capacity {capacity_usd!r}"
            )


@dataclass(frozen=True)
class CapitalAllocation:
    """Deterministic router output; never mutates inputs."""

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
        object.__setattr__(
            self, "allocations_usd", MappingProxyType(dict(self.allocations_usd))
        )
        object.__setattr__(
            self, "demoted_sleeves", tuple(self.demoted_sleeves)
        )


def venue_totals(weights: Mapping[str, float]) -> dict[str, float]:
    """Return ``{"PM": ..., "HL": ..., "Alpaca": ...}`` venue sums."""
    totals = {"PM": 0.0, "HL": 0.0, "Alpaca": 0.0}
    for sleeve in LIVE_SLEEVES:
        totals[SLEEVE_VENUE[sleeve]] += float(weights.get(sleeve, 0.0))
    return totals


def validate_weights(weights: Mapping[str, float]) -> bool:
    if sum(float(weights.get(s, 0.0)) for s in LIVE_SLEEVES) + float(
        weights.get(SLEEVE_RESERVE, 0.0)
    ) < 0.0:
        return False
    for value in weights.values():
        if isinstance(value, bool) or not math.isfinite(float(value)):
            return False
        if float(value) < -_TOL:
            return False
    total = sum(float(v) for v in weights.values())
    return abs(total - 1.0) <= 1e-9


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
    """Route ``equity_usd`` across venues (pure, fail-closed).

    ``g_hat_28d`` maps sleeve -> 28-day expected log-growth tilt.
    ``drawdowns`` (alias ``drawdown_pct``) maps sleeve -> drawdown
    (e.g. ``-0.35``); ``<= -0.30`` demotes to shadow-only.
    ``capacities`` (aliases ``fillable_depth_14d_usd`` / ``capacity_usd``)
    maps sleeve -> 14-day median fillable depth in USD.
    """
    equity = _require_equity(equity_usd)
    if not isinstance(alpaca_graduated, bool):
        raise ValueError("alpaca_graduated must be a bool")
    throttle = _require_finite(regime_throttle, "regime_throttle")
    throttle = min(1.2, max(0.7, throttle))

    tilts = _validate_sleeve_map(g_hat_28d, "g_hat_28d")
    drawdown_map = _validate_sleeve_map(
        drawdowns if drawdowns is not None else drawdown_pct, "drawdowns"
    )
    # Capacities may be supplied under any of the three names.
    merged_capacities: dict[str, float] = {}
    for alias, name in (
        (capacities, "capacities"),
        (fillable_depth_14d_usd, "fillable_depth_14d_usd"),
        (capacity_usd, "capacity_usd"),
    ):
        if alias is not None:
            parsed = _validate_sleeve_map(alias, name)
            for sleeve, value in parsed.items():
                if value < 0.0:
                    raise ValueError(f"{name}[{sleeve!r}] must be >= 0")
                merged_capacities[sleeve] = value

    tier = _tier_for(equity)
    weights = tier_base_weights(equity, alpaca_graduated=alpaca_graduated)

    # Single-sleeve drawdown auto-demotion (<= -30%).
    demoted = tuple(
        sorted(s for s, dd in drawdown_map.items() if dd <= -0.30)
    )
    if demoted:
        demoted_weight = sum(weights.get(s, 0.0) for s in demoted)
        for sleeve in demoted:
            weights[sleeve] = 0.0
        weights = _redistribute(demoted_weight, weights, excluded=frozenset(demoted))

    # Dynamic exp(2*g_hat) tilt, preserving reserve share.
    reserve_base = weights.get(SLEEVE_RESERVE, 0.0)
    active_live = [s for s in LIVE_SLEEVES if weights.get(s, 0.0) > _TOL]
    if active_live:
        tilted = {
            s: weights.get(s, 0.0) * tilt_factor(tilts.get(s, 0.0))
            for s in active_live
        }
        tilted_total = sum(tilted.values())
        live_target = 1.0 - reserve_base
        if tilted_total > _TOL:
            scale = live_target / tilted_total
            for sleeve in active_live:
                weights[sleeve] = tilted[sleeve] * scale
        # Inactive live sleeves stay at 0; reserve stays at reserve_base.
        weights[SLEEVE_RESERVE] = reserve_base

    # Dual-Horizon global regime throttle: scale live sleeves, residual to reserve.
    live_total = sum(weights.get(s, 0.0) for s in LIVE_SLEEVES)
    if live_total > _TOL:
        for sleeve in LIVE_SLEEVES:
            weights[sleeve] = weights.get(sleeve, 0.0) * throttle
        weights[SLEEVE_RESERVE] = 1.0 - sum(
            weights.get(s, 0.0) for s in LIVE_SLEEVES
        )
        if weights[SLEEVE_RESERVE] < 0.0:
            # Clamp total equity to 1.0: scale live back so reserve is 0.
            total_live = sum(weights.get(s, 0.0) for s in LIVE_SLEEVES)
            if total_live > _TOL:
                for sleeve in LIVE_SLEEVES:
                    weights[sleeve] = weights.get(sleeve, 0.0) / total_live
            weights[SLEEVE_RESERVE] = 0.0

    # Capacity clipping by 14d fillable depth (loops until stable and
    # re-checks venue caps with capacity-aware redistribution).
    cap_caps: dict[str, float] = {}
    if merged_capacities:
        weights = _apply_capacity_clip(weights, merged_capacities, equity)
        cap_caps = _capacity_cap_weights(merged_capacities, equity)

    # Hard venue caps always last (capacity-aware so venue excess never
    # pushes a capacity-capped sleeve back above its cap).
    weights = _enforce_venue_caps(weights, capacity_caps=cap_caps)

    # Exact unit-sum hygiene: residual to reserve (never negative).
    for sleeve in list(weights):
        if weights[sleeve] < 0.0 and weights[sleeve] > -_TOL:
            weights[sleeve] = 0.0
    live_sum = sum(weights.get(s, 0.0) for s in LIVE_SLEEVES)
    weights[SLEEVE_RESERVE] = max(0.0, 1.0 - live_sum)
    # Gentle re-normalise if floating drift breaks the 1e-9 invariant.
    total = sum(weights.get(s, 0.0) for s in LIVE_SLEEVES) + weights[SLEEVE_RESERVE]
    if abs(total - 1.0) > _TOL:
        if weights[SLEEVE_RESERVE] > 0.0:
            weights[SLEEVE_RESERVE] += 1.0 - total
        else:
            # Scale live down proportionally (should not happen after caps).
            scale = (1.0 - weights[SLEEVE_RESERVE]) / total if total > _TOL else 0.0
            for sleeve in LIVE_SLEEVES:
                weights[sleeve] *= scale

    allocations = {s: float(weights.get(s, 0.0)) * equity for s in weights}
    # Post-condition invariant: any violation is a router bug; fail closed
    # rather than returning negative / over-cap / mis-summed weights.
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
