"""Velocity and resolution-lag engine (SPEC-W7-02).

Paper-only evaluation for the lag sniper (E3), calibrated blind-Kelly
directional (E4) and maker-reward shadow quoting (E5), plus taker
shadow-fill realism with a delayed t+2s worse-price comparison.
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from src.intel.models import ensure_utc
from src.intel.recorder import BookSnapshot, InsufficientDepth

from .polymarket_paper import (
    BlindEstimate,
    MarketMeta,
    PolymarketPaperEngine,
    PositionCaps,
    authorize_trade,
    depth_walked_cost,
    offensive_position_caps,
    simulate_maker_fill,
)

PM_VELOCITY_ENGINE_VERSION = "1.0.0"
TIER1_EVENT_TYPES: frozenset[str] = frozenset({"sec_8k", "fred", "gdelt", "gpr"})
DEFAULT_Q_DISPUTE = 0.015
DEFAULT_KAPPA = 0.30
MAX_HORIZON_DAYS = 21.0


def _finite_number(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{field_name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be finite")
    return number


def _non_empty_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def shrink_probability(
    p_mkt: float, p_model: float, kappa: float = DEFAULT_KAPPA
) -> float:
    """``p_mkt + kappa * (p_model - p_mkt)`` clipped to [0, 1]."""

    pm = _finite_number(p_mkt, "p_mkt")
    pmod = _finite_number(p_model, "p_model")
    k = _finite_number(kappa, "kappa")
    if not 0.0 <= pm <= 1.0 or not 0.0 <= pmod <= 1.0:
        raise ValueError("probabilities must be in [0, 1]")
    if not 0.0 <= k <= 1.0:
        raise ValueError("kappa must be in [0, 1]")
    shrunk = pm + k * (pmod - pm)
    return min(1.0, max(0.0, shrunk))


def learn_kappa_from_resolved(
    resolved: Sequence[Any],
    *,
    initial_kappa: float = DEFAULT_KAPPA,
) -> float:
    """Brier-optimal kappa clipped to [0, 1]; no signal keeps initial."""

    k0 = _finite_number(initial_kappa, "initial_kappa")
    if not 0.0 <= k0 <= 1.0:
        raise ValueError("initial_kappa must be in [0, 1]")
    if resolved is None or isinstance(resolved, (str, bytes)):
        raise ValueError("resolved must be a sequence")
    items = list(resolved)
    if not items:
        return k0
    numerator = 0.0
    denominator = 0.0
    for item in items:
        if isinstance(item, dict):
            p_mkt = item.get(
                "p_mkt",
                item.get("market_prob", item.get("market_prob_at_entry")),
            )
            p_model = item.get("p_model", item.get("model_prob"))
            outcome = item.get("outcome", item.get("y"))
        else:
            p_mkt = getattr(
                item,
                "p_mkt",
                getattr(
                    item,
                    "market_prob",
                    getattr(item, "market_prob_at_entry", None),
                ),
            )
            p_model = getattr(item, "p_model", getattr(item, "model_prob", None))
            outcome = getattr(item, "outcome", getattr(item, "y", None))
        if p_mkt is None or p_model is None or outcome is None:
            raise ValueError("resolved item missing p_mkt/p_model/outcome")
        pm = _finite_number(p_mkt, "p_mkt")
        pmod = _finite_number(p_model, "p_model")
        y = _finite_number(outcome, "outcome")
        if not 0.0 <= pm <= 1.0 or not 0.0 <= pmod <= 1.0 or y not in (0.0, 1.0):
            raise ValueError("resolved probabilities/outcome out of range")
        delta = pmod - pm
        numerator += (y - pm) * delta
        denominator += delta * delta
    if denominator <= 0.0:
        return k0
    learned = numerator / denominator
    return min(1.0, max(0.0, learned))


def fractional_kelly(p: float, cost: float, lam: float) -> tuple[float, float]:
    prob = _finite_number(p, "p")
    c = _finite_number(cost, "cost")
    lam_v = _finite_number(lam, "lam")
    if not 0.0 <= prob <= 1.0:
        raise ValueError("p must be in [0, 1]")
    if not 0.0 < c < 1.0:
        raise ValueError("cost must be in (0, 1)")
    if lam_v < 0.0:
        raise ValueError("lam must be non-negative")
    denom = 1.0 - c
    full = (prob - c) / denom if denom != 0.0 else 0.0
    return full, lam_v * full


@dataclass(frozen=True)
class LagPitEvent:
    event_type: str
    event_id: str
    pit_timestamp: datetime | None
    market_id: str | None = None
    mapped_rule: str | None = None
    available_at: datetime | None = None
    event_time: datetime | None = None

    def __post_init__(self) -> None:
        _non_empty_text(self.event_type, "event_type")
        _non_empty_text(self.event_id, "event_id")
        if self.pit_timestamp is not None:
            object.__setattr__(
                self, "pit_timestamp", ensure_utc(self.pit_timestamp, "pit_timestamp")
            )
        if self.market_id is not None:
            _non_empty_text(self.market_id, "market_id")
        if self.mapped_rule is not None:
            _non_empty_text(self.mapped_rule, "mapped_rule")
        if self.available_at is not None:
            object.__setattr__(
                self, "available_at", ensure_utc(self.available_at, "available_at")
            )
        if self.event_time is not None:
            object.__setattr__(
                self, "event_time", ensure_utc(self.event_time, "event_time")
            )


@dataclass(frozen=True)
class VelocityDecision:
    authorized: bool
    engine: str
    p_l: float
    c_all_in: float
    kelly_full: float
    kelly_fractional: float
    size_usd: float
    contracts: float
    binding_cap: str | None
    reasons: tuple[str, ...]
    live_eligible: bool = True
    execution_mode: str = "taker"
    maker_first: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.authorized, bool):
            raise ValueError("authorized must be a bool")
        _non_empty_text(self.engine, "engine")
        for name in (
            "p_l", "c_all_in", "kelly_full", "kelly_fractional",
            "size_usd", "contracts",
        ):
            object.__setattr__(self, name, _finite_number(getattr(self, name), name))
        if self.size_usd < 0.0 or self.contracts < 0.0:
            raise ValueError("size_usd and contracts must be non-negative")
        if self.binding_cap is not None and not isinstance(self.binding_cap, str):
            raise ValueError("binding_cap must be a string or None")
        if isinstance(self.reasons, (str, bytes)):
            raise ValueError("reasons must be a tuple of strings")
        object.__setattr__(
            self, "reasons", tuple(str(r) for r in self.reasons)
        )
        if not isinstance(self.live_eligible, bool):
            raise ValueError("live_eligible must be a bool")
        if not isinstance(self.maker_first, bool):
            raise ValueError("maker_first must be a bool")
        _non_empty_text(self.execution_mode, "execution_mode")


def _unauthorized(
    engine: str,
    reasons: Sequence[str],
    *,
    p_l: float = 0.0,
    c_all_in: float = 0.0,
    execution_mode: str = "taker",
    maker_first: bool = False,
) -> VelocityDecision:
    return VelocityDecision(
        authorized=False,
        engine=engine,
        p_l=float(p_l),
        c_all_in=float(c_all_in),
        kelly_full=0.0,
        kelly_fractional=0.0,
        size_usd=0.0,
        contracts=0.0,
        binding_cap=None,
        reasons=tuple(reasons),
        live_eligible=True,
        execution_mode=execution_mode,
        maker_first=maker_first,
    )


def _size_with_kelly(
    *,
    engine: str = "velocity",
    p_l: float,
    c_all_in: float,
    equity_usd: float,
    lam: float,
    caps: PositionCaps,
    contracts_depth: float,
    intel_cost_usd: float,
    existing_cluster_pct: float,
    existing_market_pct: float,
) -> VelocityDecision:
    auth = authorize_trade(
        p_lower=p_l,
        payoff=1.0,
        cost_per_contract=c_all_in,
        required_margin=0.0,
        intel_cost_usd=intel_cost_usd,
        contracts=contracts_depth,
        equity_usd=equity_usd,
        kelly_fraction=lam,
        caps=caps,
        existing_cluster_exposure_pct=existing_cluster_pct,
        existing_market_exposure_pct=existing_market_pct,
    )
    return VelocityDecision(
        authorized=auth.authorized,
        engine=engine,
        p_l=p_l,
        c_all_in=c_all_in,
        kelly_full=auth.kelly_full,
        kelly_fractional=auth.kelly_fractional,
        size_usd=auth.size_usd,
        contracts=auth.contracts,
        binding_cap=auth.binding_cap,
        reasons=auth.reasons,
        live_eligible=True,
    )


@dataclass(frozen=True)
class MakerQuoteShadow:
    filled: bool
    quote_price: float
    side: str
    contracts: float
    simulated_pnl: float
    adverse_drift: float
    live_eligible: bool = False
    reason: str = "shadow only"

    def __post_init__(self) -> None:
        if not isinstance(self.filled, bool):
            raise ValueError("filled must be a bool")
        if self.side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        object.__setattr__(self, "quote_price", _finite_number(self.quote_price, "quote_price"))
        if not 0.0 < self.quote_price < 1.0:
            raise ValueError("quote_price must be in (0, 1)")
        object.__setattr__(self, "contracts", _finite_number(self.contracts, "contracts"))
        if self.contracts <= 0.0:
            raise ValueError("contracts must be positive")
        object.__setattr__(self, "simulated_pnl", _finite_number(self.simulated_pnl, "simulated_pnl"))
        object.__setattr__(self, "adverse_drift", _finite_number(self.adverse_drift, "adverse_drift"))
        if self.live_eligible is not False:
            raise ValueError("maker shadow must be 0% live-eligible")
        _non_empty_text(self.reason, "reason")


@dataclass(frozen=True)
class TakerShadowFill:
    side: str
    vwap_decision: float
    vwap_delayed: float | None
    vwap_used: float
    contracts: float
    filled_notional_usd: float
    delayed_available: bool

    def __post_init__(self) -> None:
        if self.side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        object.__setattr__(self, "vwap_decision", _finite_number(self.vwap_decision, "vwap_decision"))
        if self.vwap_delayed is not None:
            object.__setattr__(self, "vwap_delayed", _finite_number(self.vwap_delayed, "vwap_delayed"))
        object.__setattr__(self, "vwap_used", _finite_number(self.vwap_used, "vwap_used"))
        object.__setattr__(self, "contracts", _finite_number(self.contracts, "contracts"))
        object.__setattr__(self, "filled_notional_usd", _finite_number(self.filled_notional_usd, "filled_notional_usd"))
        if not isinstance(self.delayed_available, bool):
            raise ValueError("delayed_available must be a bool")
        if self.contracts <= 0.0 or self.filled_notional_usd <= 0.0:
            raise ValueError("contracts and filled notional must be positive")


def _walk_vwap(levels: Sequence[tuple[float, float]], notional: float) -> tuple[float, float, int]:
    remaining = float(notional)
    contracts = 0.0
    worst: float | None = None
    consumed = 0
    for price, size in levels:
        if remaining <= 0.0:
            break
        level_notional = price * size
        take = min(level_notional, remaining)
        contracts += take / price
        remaining -= take
        worst = price
        consumed += 1
    if remaining > 1e-9 or worst is None or contracts <= 0.0:
        raise InsufficientDepth("insufficient visible depth for taker walk")
    vwap = float(notional) / contracts
    return vwap, contracts, consumed


def simulate_taker_shadow_fill(
    decision_book: BookSnapshot,
    delayed_book: BookSnapshot | None = None,
    *,
    side: str = "buy",
    notional_usd: float,
) -> TakerShadowFill:
    """Walk the decision book, then take the worse t+2s price if present."""

    if not isinstance(decision_book, BookSnapshot):
        raise ValueError("decision_book must be a BookSnapshot")
    if delayed_book is not None and not isinstance(delayed_book, BookSnapshot):
        raise ValueError("delayed_book must be a BookSnapshot or None")
    if side not in ("buy", "sell"):
        raise ValueError("side must be 'buy' or 'sell'")
    notional = _finite_number(notional_usd, "notional_usd")
    if notional <= 0.0:
        raise ValueError("notional_usd must be positive")

    def _levels(book: BookSnapshot) -> list[tuple[float, float]]:
        if side == "buy":
            raw = [(float(p), float(s)) for p, s in book.asks if 0.0 < float(p) < 1.0 and float(s) > 0.0]
            raw.sort(key=lambda x: x[0])
        else:
            raw = [(float(p), float(s)) for p, s in book.bids if 0.0 < float(p) < 1.0 and float(s) > 0.0]
            raw.sort(key=lambda x: x[0], reverse=True)
        return raw

    decision_levels = _levels(decision_book)
    if not decision_levels:
        raise InsufficientDepth("decision book has no walkable depth")
    vwap_decision, contracts_decision, _ = _walk_vwap(decision_levels, notional)
    delayed_available = False
    vwap_delayed: float | None = None
    vwap_used = vwap_decision
    contracts_used = contracts_decision
    if delayed_book is not None:
        # A provided delayed book with insufficient depth fails closed:
        # never silently fall back to the decision-time price.
        delayed_levels = _levels(delayed_book)
        if not delayed_levels:
            raise InsufficientDepth("delayed book has no walkable depth")
        vwap_delayed, contracts_delayed, _ = _walk_vwap(delayed_levels, notional)
        delayed_available = True
        if side == "buy":
            if vwap_delayed > vwap_used:
                vwap_used = vwap_delayed
                contracts_used = contracts_delayed
        else:
            if vwap_delayed < vwap_used:
                vwap_used = vwap_delayed
                contracts_used = contracts_delayed
    return TakerShadowFill(
        side=side,
        vwap_decision=vwap_decision,
        vwap_delayed=vwap_delayed,
        vwap_used=vwap_used,
        contracts=contracts_used,
        filled_notional_usd=notional,
        delayed_available=delayed_available,
    )


# Alias.
taker_shadow_fill = simulate_taker_shadow_fill


class PmVelocityEngine:
    """Stateful velocity engine (kappa learning + shadow logs)."""

    def __init__(
        self,
        *,
        kappa: float = DEFAULT_KAPPA,
        q_dispute: float = DEFAULT_Q_DISPUTE,
    ) -> None:
        k = _finite_number(kappa, "kappa")
        if not 0.0 <= k <= 1.0:
            raise ValueError("kappa must be in [0, 1]")
        q = _finite_number(q_dispute, "q_dispute")
        if not 0.0 <= q < 1.0:
            raise ValueError("q_dispute must be in [0, 1)")
        self.kappa = k
        self.q_dispute = q
        self._resolved: list[dict[str, float]] = []
        self.maker_shadow_log: list[MakerQuoteShadow] = []

    def update_kappa_from_resolved(self, resolved: Sequence[Any]) -> float:
        learned = learn_kappa_from_resolved(list(resolved), initial_kappa=self.kappa)
        self.kappa = learned
        for item in resolved:
            if isinstance(item, dict):
                self._resolved.append(
                    {
                        "p_mkt": float(item.get("p_mkt", item.get("market_prob", 0.0))),
                        "p_model": float(item.get("p_model", item.get("model_prob", 0.0))),
                        "outcome": float(item.get("outcome", item.get("y", 0.0))),
                    }
                )
        return self.kappa

    def evaluate_lag_sniper(
        self,
        *,
        event_type: str | None = None,
        pit_timestamp: datetime | None = None,
        pit_event: LagPitEvent | Any | None = None,
        market: MarketMeta | None = None,
        c_all_in: float,
        equity_usd: float,
        t_days: float,
        system1_signal: str | None = None,
        q_dispute: float | None = None,
        existing_cluster_pct: float = 0.0,
        existing_market_pct: float = 0.0,
        contracts_depth: float | None = None,
        now: datetime | None = None,
        market_id: str | None = None,
        mapped_rule: str | None = None,
        available_at: datetime | None = None,
        event_time: datetime | None = None,
    ) -> VelocityDecision:
        # Unpack a LagPitEvent / mapping when supplied.
        resolved_market_id = market_id
        resolved_mapped_rule = mapped_rule
        resolved_available_at = available_at
        resolved_event_time = event_time
        if pit_event is not None:
            if isinstance(pit_event, LagPitEvent):
                event_type = pit_event.event_type
                pit_timestamp = pit_event.pit_timestamp
                resolved_market_id = resolved_market_id or pit_event.market_id
                resolved_mapped_rule = resolved_mapped_rule or pit_event.mapped_rule
                resolved_available_at = resolved_available_at or pit_event.available_at
                resolved_event_time = resolved_event_time or pit_event.event_time
            elif isinstance(pit_event, dict):
                event_type = event_type or pit_event.get("event_type")
                pit_timestamp = pit_timestamp or pit_event.get(
                    "pit_timestamp", pit_event.get("available_at", pit_event.get("event_time"))
                )
                resolved_market_id = resolved_market_id or pit_event.get("market_id")
                resolved_mapped_rule = resolved_mapped_rule or pit_event.get("mapped_rule")
                resolved_available_at = resolved_available_at or pit_event.get("available_at")
                resolved_event_time = resolved_event_time or pit_event.get("event_time")
            else:
                # Duck-typed event object.
                event_type = event_type or getattr(pit_event, "event_type", None)
                pit_timestamp = pit_timestamp or getattr(
                    pit_event,
                    "pit_timestamp",
                    getattr(pit_event, "available_at", getattr(pit_event, "event_time", None)),
                )
                resolved_market_id = resolved_market_id or getattr(pit_event, "market_id", None)
                resolved_mapped_rule = resolved_mapped_rule or getattr(pit_event, "mapped_rule", None)
                resolved_available_at = resolved_available_at or getattr(pit_event, "available_at", None)
                resolved_event_time = resolved_event_time or getattr(pit_event, "event_time", None)
        q = self.q_dispute if q_dispute is None else _finite_number(q_dispute, "q_dispute")
        p_l = 1.0 - q
        try:
            c = _finite_number(c_all_in, "c_all_in")
            equity = _finite_number(equity_usd, "equity_usd")
            t = _finite_number(t_days, "t_days")
            cluster_pct = _finite_number(existing_cluster_pct, "existing_cluster_pct")
            market_pct = _finite_number(existing_market_pct, "existing_market_pct")
        except ValueError as exc:
            return _unauthorized("lag_sniper", [str(exc)], p_l=p_l)
        if not isinstance(event_type, str) or event_type.strip().lower() not in TIER1_EVENT_TYPES:
            return _unauthorized("lag_sniper", ["event_type is not Tier-1"], p_l=p_l, c_all_in=c)
        if pit_timestamp is None:
            return _unauthorized("lag_sniper", ["missing PIT timestamp"], p_l=p_l, c_all_in=c)
        try:
            pit = ensure_utc(pit_timestamp, "pit_timestamp")
        except Exception:
            return _unauthorized("lag_sniper", ["invalid PIT timestamp"], p_l=p_l, c_all_in=c)
        if now is None:
            return _unauthorized("lag_sniper", ["now is required for PIT check"], p_l=p_l, c_all_in=c)
        try:
            now_utc = ensure_utc(now, "now")
        except Exception:
            return _unauthorized("lag_sniper", ["invalid now"], p_l=p_l, c_all_in=c)
        if pit > now_utc:
            return _unauthorized("lag_sniper", ["PIT timestamp is in the future"], p_l=p_l, c_all_in=c)
        for label, stamp in (("available_at", resolved_available_at), ("event_time", resolved_event_time)):
            if stamp is not None:
                try:
                    stamp_utc = ensure_utc(stamp, label)
                except Exception:
                    return _unauthorized("lag_sniper", [f"invalid {label}"], p_l=p_l, c_all_in=c)
                if stamp_utc > now_utc:
                    return _unauthorized("lag_sniper", [f"{label} is in the future"], p_l=p_l, c_all_in=c)
        if market is None:
            return _unauthorized("lag_sniper", ["unmapped market rule"], p_l=p_l, c_all_in=c)
        if not isinstance(market, MarketMeta):
            return _unauthorized("lag_sniper", ["market must be a MarketMeta"], p_l=p_l, c_all_in=c)
        if market.ambiguous_rules or not market.resolution_rules.strip():
            return _unauthorized("lag_sniper", ["unmapped or ambiguous market rule"], p_l=p_l, c_all_in=c)
        if not isinstance(resolved_market_id, str) or not resolved_market_id.strip():
            return _unauthorized("lag_sniper", ["event market_id is required"], p_l=p_l, c_all_in=c)
        if resolved_market_id != market.market_id:
            return _unauthorized("lag_sniper", ["event market_id does not match market"], p_l=p_l, c_all_in=c)
        if not isinstance(resolved_mapped_rule, str) or not resolved_mapped_rule.strip():
            return _unauthorized("lag_sniper", ["event mapped_rule is required"], p_l=p_l, c_all_in=c)
        if system1_signal is None:
            return _unauthorized("lag_sniper", ["missing pm_resolution_signal"], p_l=p_l, c_all_in=c)
        if not isinstance(system1_signal, str) or system1_signal.strip().lower() not in {
            "resolves_yes",
            "resolves_no",
        }:
            return _unauthorized("lag_sniper", ["pm_resolution_signal is not decisive"], p_l=p_l, c_all_in=c)
        if not 0.0 < c < 1.0:
            return _unauthorized("lag_sniper", ["c_all_in must be in (0, 1)"], p_l=p_l, c_all_in=c)
        if equity <= 0.0:
            return _unauthorized("lag_sniper", ["equity must be positive"], p_l=p_l, c_all_in=c)
        if t <= 0.0 or t > MAX_HORIZON_DAYS:
            return _unauthorized("lag_sniper", ["horizon exceeds 21 days"], p_l=p_l, c_all_in=c)
        if c > p_l - 0.01:
            return _unauthorized("lag_sniper", ["c_all_in above p_L - 0.01"], p_l=p_l, c_all_in=c)
        if contracts_depth is None or isinstance(contracts_depth, bool):
            return _unauthorized("lag_sniper", ["contracts_depth is required; never fabricate depth"], p_l=p_l, c_all_in=c)
        try:
            depth_total = _finite_number(contracts_depth, "contracts_depth")
        except ValueError as exc:
            return _unauthorized("lag_sniper", [str(exc)], p_l=p_l, c_all_in=c)
        if depth_total <= 0.0:
            return _unauthorized("lag_sniper", ["contracts_depth must be positive"], p_l=p_l, c_all_in=c)
        caps = offensive_position_caps("lag")
        depth = depth_total * caps.max_depth_pct
        sized = _size_with_kelly(
            engine="lag_sniper",
            p_l=p_l, c_all_in=c, equity_usd=equity, lam=0.50, caps=caps,
            contracts_depth=float(depth), intel_cost_usd=0.0,
            existing_cluster_pct=cluster_pct, existing_market_pct=market_pct,
        )
        return VelocityDecision(
            authorized=sized.authorized,
            engine="lag_sniper",
            p_l=sized.p_l,
            c_all_in=sized.c_all_in,
            kelly_full=sized.kelly_full,
            kelly_fractional=sized.kelly_fractional,
            size_usd=sized.size_usd,
            contracts=sized.contracts,
            binding_cap=sized.binding_cap,
            reasons=sized.reasons,
            live_eligible=True,
            execution_mode="taker",
            maker_first=False,
        )

    def evaluate_blind_kelly(
        self,
        *,
        estimate: BlindEstimate,
        market: MarketMeta | None = None,
        p_mkt: float,
        c_all_in: float,
        equity_usd: float,
        t_days: float,
        contracts: float,
        intel_cost_usd: float = 0.0,
        kappa: float | None = None,
        spread: float | None = None,
        now: datetime | None = None,
        quote_time: datetime | None = None,
        existing_cluster_pct: float = 0.0,
        existing_market_pct: float = 0.0,
        paper_engine: PolymarketPaperEngine | Any | None = None,
        engine: PolymarketPaperEngine | Any | None = None,
        poly_engine: PolymarketPaperEngine | Any | None = None,
    ) -> VelocityDecision:
        k = self.kappa if kappa is None else _finite_number(kappa, "kappa")
        try:
            pm = _finite_number(p_mkt, "p_mkt")
            c = _finite_number(c_all_in, "c_all_in")
            equity = _finite_number(equity_usd, "equity_usd")
            t = _finite_number(t_days, "t_days")
            n = _finite_number(contracts, "contracts")
            intel = _finite_number(intel_cost_usd, "intel_cost_usd")
        except ValueError as exc:
            return _unauthorized("blind_kelly", [str(exc)])
        if not isinstance(estimate, BlindEstimate):
            return _unauthorized("blind_kelly", ["estimate must be a BlindEstimate"], c_all_in=c)
        if estimate.odds_seen is not False:
            return _unauthorized("blind_kelly", ["blind estimate saw odds"], c_all_in=c)
        # Blind-before-odds: decided strictly before the quote fetch.
        # ``quote_time`` is required; ``now`` never substitutes for it.
        if quote_time is None:
            return _unauthorized(
                "blind_kelly", ["quote_time is required for blind-before-odds check"], c_all_in=c
            )
        try:
            quote_utc = ensure_utc(quote_time, "quote_time")
        except Exception:
            return _unauthorized("blind_kelly", ["invalid quote_time"], c_all_in=c)
        if not estimate.decided_at < quote_utc:
            return _unauthorized(
                "blind_kelly", ["blind estimate was not written before odds"], c_all_in=c
            )
        # The estimate must exist in the verified hash-chained log.
        resolved_engine = paper_engine or engine or poly_engine
        if resolved_engine is None:
            return _unauthorized(
                "blind_kelly", ["verified blind log engine is required"], c_all_in=c
            )
        try:
            verified = resolved_engine.verify_blind_log()
        except Exception:
            return _unauthorized("blind_kelly", ["blind log verification failed"], c_all_in=c)
        if verified is not True:
            return _unauthorized("blind_kelly", ["blind log verification failed"], c_all_in=c)
        try:
            logged = resolved_engine.blind_estimates_for(estimate.market_id)
        except Exception:
            return _unauthorized("blind_kelly", ["blind estimate is not logged"], c_all_in=c)
        if not any(item == estimate for item in logged):
            return _unauthorized(
                "blind_kelly", ["blind estimate is not in verified log"], c_all_in=c
            )
        if market is not None and market.market_id != estimate.market_id:
            return _unauthorized("blind_kelly", ["estimate/market mismatch"], c_all_in=c)
        if not 0.0 <= pm <= 1.0:
            return _unauthorized("blind_kelly", ["p_mkt must be in [0, 1]"], c_all_in=c)
        p_l = shrink_probability(pm, estimate.probability, k)
        if not 0.0 < c < 1.0:
            return _unauthorized("blind_kelly", ["c_all_in must be in (0, 1)"], p_l=p_l, c_all_in=c)
        if equity <= 0.0 or n <= 0.0 or intel < 0.0:
            return _unauthorized("blind_kelly", ["equity/contracts/intel invalid"], p_l=p_l, c_all_in=c)
        if t <= 0.0 or t > MAX_HORIZON_DAYS:
            return _unauthorized("blind_kelly", ["horizon exceeds 21 days"], p_l=p_l, c_all_in=c)
        intel_per_contract = intel / n if n > 0 else 0.0
        if p_l - c - intel_per_contract < 0.035:
            return _unauthorized(
                "blind_kelly", ["shrunk edge below 0.035 after intel"], p_l=p_l, c_all_in=c
            )
        spread_v = 0.0 if spread is None else _finite_number(spread, "spread")
        maker_first = spread_v > 0.03
        execution_mode = "maker_limit" if maker_first else "taker"
        caps = offensive_position_caps("forecast")
        effective_depth = n * caps.max_depth_pct
        sized = _size_with_kelly(
            engine="blind_kelly",
            p_l=p_l, c_all_in=c, equity_usd=equity, lam=0.25, caps=caps,
            contracts_depth=effective_depth, intel_cost_usd=intel,
            existing_cluster_pct=_finite_number(existing_cluster_pct, "existing_cluster_pct"),
            existing_market_pct=_finite_number(existing_market_pct, "existing_market_pct"),
        )
        return VelocityDecision(
            authorized=sized.authorized,
            engine="blind_kelly",
            p_l=sized.p_l,
            c_all_in=sized.c_all_in,
            kelly_full=sized.kelly_full,
            kelly_fractional=sized.kelly_fractional,
            size_usd=sized.size_usd,
            contracts=sized.contracts,
            binding_cap=sized.binding_cap,
            reasons=sized.reasons,
            live_eligible=True,
            execution_mode=execution_mode,
            maker_first=maker_first,
        )

    def evaluate_maker_quote(
        self,
        *,
        quote_price: float,
        next_book: BookSnapshot,
        side: Literal["buy", "sell"] = "buy",
        contracts: float,
        mid_at_quote: float | None = None,
        mid_after: float | None = None,
        trade_print: float | None = None,
    ) -> MakerQuoteShadow:
        if side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        n = _finite_number(contracts, "contracts")
        if n <= 0.0:
            raise ValueError("contracts must be positive")
        fill = simulate_maker_fill(
            quote_price, next_book, side=side, trade_print=trade_print
        )
        mid_q = quote_price if mid_at_quote is None else _finite_number(mid_at_quote, "mid_at_quote")
        mid_a = mid_q if mid_after is None else _finite_number(mid_after, "mid_after")
        if fill.filled:
            if side == "buy":
                simulated_pnl = n * (mid_a - quote_price)
                drift = mid_q - mid_a
            else:
                simulated_pnl = n * (quote_price - mid_a)
                drift = mid_a - mid_q
        else:
            simulated_pnl = 0.0
            drift = mid_q - mid_a if side == "buy" else mid_a - mid_q
        shadow = MakerQuoteShadow(
            filled=fill.filled,
            quote_price=fill.order_price,
            side=side,
            contracts=n,
            simulated_pnl=simulated_pnl,
            adverse_drift=drift,
            live_eligible=False,
            reason="shadow only; 0% live-eligible until measured positive",
        )
        self.maker_shadow_log.append(shadow)
        return shadow

    def taker_shadow_fill(
        self,
        decision_book: BookSnapshot,
        delayed_book: BookSnapshot | None = None,
        *,
        side: str = "buy",
        notional_usd: float,
    ) -> TakerShadowFill:
        return simulate_taker_shadow_fill(
            decision_book, delayed_book, side=side, notional_usd=notional_usd
        )


# Standalone convenience wrappers.
def evaluate_lag_sniper(engine: PmVelocityEngine | None = None, **kwargs: Any) -> VelocityDecision:
    return (engine or PmVelocityEngine()).evaluate_lag_sniper(**kwargs)


def evaluate_blind_kelly(engine: PmVelocityEngine | None = None, **kwargs: Any) -> VelocityDecision:
    return (engine or PmVelocityEngine()).evaluate_blind_kelly(**kwargs)


def evaluate_maker_quote_shadow(engine: PmVelocityEngine | None = None, **kwargs: Any) -> MakerQuoteShadow:
    return (engine or PmVelocityEngine()).evaluate_maker_quote(**kwargs)


def verify_blind_before_odds(estimate: BlindEstimate, quote_time: datetime) -> bool:
    """True only when the blind estimate predates the quote instant."""

    if not isinstance(estimate, BlindEstimate):
        raise ValueError("estimate must be a BlindEstimate")
    if estimate.odds_seen is not False:
        return False
    return estimate.decided_at < ensure_utc(quote_time, "quote_time")


__all__ = [
    "DEFAULT_KAPPA",
    "DEFAULT_Q_DISPUTE",
    "MAX_HORIZON_DAYS",
    "PM_VELOCITY_ENGINE_VERSION",
    "TIER1_EVENT_TYPES",
    "BlindEstimate",
    "LagPitEvent",
    "MakerQuoteShadow",
    "MarketMeta",
    "PmVelocityEngine",
    "TakerShadowFill",
    "VelocityDecision",
    "evaluate_blind_kelly",
    "evaluate_lag_sniper",
    "evaluate_maker_quote_shadow",
    "fractional_kelly",
    "learn_kappa_from_resolved",
    "shrink_probability",
    "simulate_taker_shadow_fill",
    "taker_shadow_fill",
    "verify_blind_before_odds",
]
