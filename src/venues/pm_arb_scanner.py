"""Deterministic structural arbitrage scanner (SPEC-W7-02).

Offline, paper-only evaluation of three deterministic opportunities:
NegRisk partition arb, cross-venue parity arb with strict rule
equivalence, and logical monotonicity / term-structure arb.  Every
gate is a closed-form check; any missing input fails closed.
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

PM_ARB_SCANNER_VERSION = "1.0.0"
MIN_EDGE = 0.006
MIN_ANNUALIZED = 0.25
MAX_T_DAYS = 30.0
DEFAULT_DELTA_LEG = 0.01
DEFAULT_MISMATCH_Q = 0.01


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    return number


def _non_empty_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _probability(value: Any, field: str) -> float:
    number = _finite_number(value, field)
    if not 0.0 < number < 1.0:
        raise ValueError(f"{field} must be in (0, 1)")
    return number


def _annualized(edge_ratio: float, t_days: float) -> float:
    return edge_ratio * 365.0 / max(float(t_days), 1.0)


@dataclass(frozen=True)
class PartitionLeg:
    market_id: str
    vwap_ask: float
    fee_per_contract: float = 0.0
    is_other: bool = False
    book: Any | None = None

    def __post_init__(self) -> None:
        _non_empty_text(self.market_id, "market_id")
        object.__setattr__(self, "vwap_ask", _probability(self.vwap_ask, "vwap_ask"))
        fee = _finite_number(self.fee_per_contract, "fee_per_contract")
        if fee < 0.0:
            raise ValueError("fee_per_contract must be non-negative")
        object.__setattr__(self, "fee_per_contract", fee)
        if not isinstance(self.is_other, bool):
            raise ValueError("is_other must be a bool")


_GAMMA_OTHER_TITLES: frozenset[str] = frozenset(
    {
        "other",
        "other / none",
        "other/none",
        "none of the above",
        "any other",
        "other outcome",
    }
)


def _gamma_title_is_other(title: Any) -> bool:
    if not isinstance(title, str):
        return False
    normalized = title.strip().lower()
    if not normalized:
        return False
    if normalized in _GAMMA_OTHER_TITLES:
        return True
    if normalized.startswith("other "):
        return True
    if normalized.endswith("(other)"):
        return True
    return False


def _mapping_gamma_is_other(raw: Mapping[str, Any], market_id: str = "") -> bool:
    for key in ("negRiskOther", "neg_risk_other"):
        if raw.get(key) is True:
            return True
    for key in ("groupItemTitle", "group_item_title"):
        if key in raw and _gamma_title_is_other(raw.get(key)):
            return True
    if isinstance(market_id, str) and market_id.strip().lower() == "other":
        return True
    return False


def _coerce_leg(item: Any) -> PartitionLeg:
    if isinstance(item, PartitionLeg):
        return item
    if isinstance(item, Mapping):
        market_id = item.get("market_id", item.get("outcome_id", item.get("id")))
        vwap = item.get("vwap_ask", item.get("vwap", item.get("ask")))
        fee = item.get("fee_per_contract", item.get("fee", 0.0))
        is_other = item.get("is_other", False)
        if market_id is None or vwap is None:
            raise ValueError("partition leg missing market_id/vwap_ask")
        other = _mapping_gamma_is_other(
            item, market_id if isinstance(market_id, str) else ""
        )
        return PartitionLeg(
            market_id=str(market_id),
            vwap_ask=float(vwap),  # validated by ctor for type via _finite in ctor path below
            fee_per_contract=float(fee),
            is_other=bool(is_other or other),
        )
    raise ValueError("partition leg must be a PartitionLeg or mapping")


@dataclass(frozen=True)
class NegRiskArbOpportunity:
    legs: tuple[PartitionLeg, ...]
    payoff: float
    total_cost: float
    edge_ratio: float
    annualized_velocity: float
    t_days: float
    contracts: float

    def __post_init__(self) -> None:
        if not isinstance(self.legs, tuple) or not self.legs:
            raise ValueError("legs must be a non-empty tuple")
        for name in ("payoff", "total_cost", "edge_ratio", "annualized_velocity", "t_days", "contracts"):
            object.__setattr__(self, name, _finite_number(getattr(self, name), name))
        if self.payoff <= 0.0 or self.total_cost <= 0.0:
            raise ValueError("payoff and total_cost must be positive")
        if self.contracts <= 0.0 or self.t_days <= 0.0:
            raise ValueError("contracts and t_days must be positive")


@dataclass(frozen=True)
class RuleEquivalenceReceipt:
    market_a_id: str
    market_b_id: str
    source_a: str
    source_b: str
    deadline_a: str
    deadline_b: str
    threshold_a: str
    threshold_b: str
    auditor_match: bool
    resolution_equivalence: str
    ambiguous: bool = False
    market_question: str = ""
    source_match: bool | None = None
    deadline_match: bool | None = None
    threshold_match: bool | None = None
    rationale: str = ""

    def __post_init__(self) -> None:
        for name in (
            "market_a_id", "market_b_id", "source_a", "source_b",
            "deadline_a", "deadline_b", "threshold_a", "threshold_b",
        ):
            _non_empty_text(getattr(self, name), name)
        if not isinstance(self.auditor_match, bool):
            raise ValueError("auditor_match must be a bool")
        if not isinstance(self.ambiguous, bool):
            raise ValueError("ambiguous must be a bool")
        _non_empty_text(self.resolution_equivalence, "resolution_equivalence")
        if not isinstance(self.market_question, str):
            raise ValueError("market_question must be a string")
        if not isinstance(self.rationale, str):
            raise ValueError("rationale must be a string")
        for name in ("source_match", "deadline_match", "threshold_match"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, bool):
                raise ValueError(f"{name} must be a bool or None")

    @classmethod
    def from_auditor_output(
        cls,
        auditor_output: Any,
        market_a_id: str | None = None,
        market_b_id: str | None = None,
        source_a: str | None = None,
        source_b: str | None = None,
        deadline_a: str | None = None,
        deadline_b: str | None = None,
        threshold_a: str | None = None,
        threshold_b: str | None = None,
        *,
        ambiguous: bool = False,
    ) -> "RuleEquivalenceReceipt":
        """Build a scanner receipt from an auditor verdict, fail closed.

        ``auditor_match=True`` and ``resolution_equivalence="same"`` only
        when ``equivalent is True`` and all three element matches are
        ``True``.  Accepts a ``src.llm.prompts.RuleEquivalenceReceipt``
        (duck-typed) or a validated ``pm_rule_auditor`` JSON mapping.
        """

        if isinstance(auditor_output, RuleEquivalenceReceipt):
            return auditor_output

        def _field(name: str, default: Any = None) -> Any:
            if isinstance(auditor_output, Mapping):
                return auditor_output.get(name, default)
            return getattr(auditor_output, name, default)

        equivalent = _field("equivalent")
        source_match = _field("source_match")
        deadline_match = _field("deadline_match")
        threshold_match = _field("threshold_match")
        market_question = _field("market_question", "") or ""
        rationale = _field("rationale", "") or ""
        if not isinstance(market_question, str):
            market_question = str(market_question)
        if not isinstance(rationale, str):
            rationale = str(rationale)
        if market_a_id is None or market_b_id is None:
            raise ValueError(
                "market_a_id and market_b_id are required to build a receipt"
            )
        fallback_rule = market_question or "unspecified"
        auditor_match = bool(
            equivalent is True
            and source_match is True
            and deadline_match is True
            and threshold_match is True
        )
        return cls(
            market_a_id=str(market_a_id),
            market_b_id=str(market_b_id),
            source_a=str(source_a) if source_a is not None else fallback_rule,
            source_b=str(source_b) if source_b is not None else fallback_rule,
            deadline_a=str(deadline_a) if deadline_a is not None else fallback_rule,
            deadline_b=str(deadline_b) if deadline_b is not None else fallback_rule,
            threshold_a=str(threshold_a) if threshold_a is not None else fallback_rule,
            threshold_b=str(threshold_b) if threshold_b is not None else fallback_rule,
            auditor_match=auditor_match,
            resolution_equivalence="same" if auditor_match else "different",
            ambiguous=bool(ambiguous),
            market_question=market_question,
            source_match=source_match if isinstance(source_match, bool) else None,
            deadline_match=deadline_match if isinstance(deadline_match, bool) else None,
            threshold_match=threshold_match if isinstance(threshold_match, bool) else None,
            rationale=rationale,
        )

    def is_valid_equivalence(self) -> bool:
        """True on explicit auditor agreement, or legacy prose equality.

        When all three auditor flags are present (``bool``), they alone
        decide: real Polymarket/Kalshi prose never matches verbatim, so
        byte-identical strings must NOT be required.  Legacy receipts
        without auditor flags keep the strict prose-equality gate, and
        any explicit ``False`` flag hard-rejects in both modes.
        """

        if self.ambiguous:
            return False
        if not self.auditor_match:
            return False
        for flag in (self.source_match, self.deadline_match, self.threshold_match):
            if flag is False:
                return False
        if self.resolution_equivalence.strip().lower() != "same":
            return False
        if all(
            isinstance(flag, bool)
            for flag in (self.source_match, self.deadline_match, self.threshold_match)
        ):
            return (
                self.source_match is True
                and self.deadline_match is True
                and self.threshold_match is True
            )
        if self.source_a.strip().lower() != self.source_b.strip().lower():
            return False
        if self.deadline_a.strip().lower() != self.deadline_b.strip().lower():
            return False
        if self.threshold_a.strip().lower() != self.threshold_b.strip().lower():
            return False
        return True

    # Alias for callers using a shorter name.
    def is_equivalent(self) -> bool:
        return self.is_valid_equivalence()


@dataclass(frozen=True)
class CrossVenueArbOpportunity:
    vwap_a: float
    vwap_b: float
    fee_a_per_contract: float
    fee_b_per_contract: float
    delta_leg: float
    total_cost: float
    edge: float
    annualized_velocity: float
    t_days: float
    contracts: float
    mismatch_q: float
    gate_value: float
    receipt: RuleEquivalenceReceipt

    def __post_init__(self) -> None:
        for name in (
            "vwap_a", "vwap_b", "fee_a_per_contract", "fee_b_per_contract",
            "delta_leg", "total_cost", "edge", "annualized_velocity",
            "t_days", "contracts", "mismatch_q", "gate_value",
        ):
            object.__setattr__(self, name, _finite_number(getattr(self, name), name))
        if not isinstance(self.receipt, RuleEquivalenceReceipt):
            raise ValueError("receipt must be a RuleEquivalenceReceipt")
        if self.contracts <= 0.0 or self.t_days <= 0.0:
            raise ValueError("contracts and t_days must be positive")


@dataclass(frozen=True)
class Leg2UnwindSimulation:
    contracts_total: float
    contracts_filled_leg2: float
    contracts_unwound: float
    leg2_cost_per_contract: float
    unwind_price: float
    unwind_proceeds: float
    unwind_loss: float
    net_pnl_if_unwound: float
    leg1_cost_per_contract: float = 0.0
    total_fees_usd: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "contracts_total", "contracts_filled_leg2", "contracts_unwound",
            "leg2_cost_per_contract", "unwind_price", "unwind_proceeds",
            "unwind_loss", "net_pnl_if_unwound",
            "leg1_cost_per_contract", "total_fees_usd",
        ):
            object.__setattr__(self, name, _finite_number(getattr(self, name), name))
        if self.contracts_total < 0.0 or self.contracts_filled_leg2 < 0.0:
            raise ValueError("contracts must be non-negative")
        if self.contracts_unwound < 0.0:
            raise ValueError("contracts_unwound must be non-negative")


def simulate_leg2_partial_unwind(
    *,
    contracts_total: float,
    leg2_filled_contracts: float,
    leg2_cost_per_contract: float,
    unwind_bid: float,
    leg1_cost_per_contract: float,
    tick_size: float = 0.01,
    total_fees_usd: float = 0.0,
) -> Leg2UnwindSimulation:
    """Unwind the unfilled leg-2 remainder at leg-1 bid minus one tick."""

    total = _finite_number(contracts_total, "contracts_total")
    filled = _finite_number(leg2_filled_contracts, "leg2_filled_contracts")
    cost = _finite_number(leg2_cost_per_contract, "leg2_cost_per_contract")
    bid = _finite_number(unwind_bid, "unwind_bid")
    tick = _finite_number(tick_size, "tick_size")
    leg1 = _finite_number(leg1_cost_per_contract, "leg1_cost_per_contract")
    fees = _finite_number(total_fees_usd, "total_fees_usd")
    if total <= 0.0:
        raise ValueError("contracts_total must be positive")
    if not 0.0 <= filled <= total:
        raise ValueError("leg2_filled_contracts must be within [0, total]")
    if cost <= 0.0:
        raise ValueError("leg2_cost_per_contract must be positive")
    if not 0.0 < bid < 1.0:
        raise ValueError("unwind_bid must be in (0, 1)")
    if tick <= 0.0:
        raise ValueError("tick_size must be positive")
    if leg1 < 0.0 or leg1 >= 1.0:
        raise ValueError("leg1_cost_per_contract must be in [0, 1)")
    if fees < 0.0:
        raise ValueError("total_fees_usd must be non-negative")
    unwind_price = max(0.0, bid - tick)
    if unwind_price >= 1.0:
        raise ValueError("unwind price (bid - tick) must be in [0, 1)")
    unwound = total - filled
    proceeds = unwound * unwind_price
    # Loss is the shortfall vs the leg-1 cost basis of the unwound
    # remainder (positive means a loss; negative means a gain).
    loss = unwound * (leg1 - unwind_price)
    # Net PnL: filled leg-2 contracts settle at 1.0, the unwound remainder
    # is sold at unwind_price.  Cost basis is leg-1 on all ``total``
    # contracts plus leg-2 on the ``filled`` contracts only.
    net = (
        filled * 1.0
        + proceeds
        - total * leg1
        - filled * cost
        - fees
    )
    return Leg2UnwindSimulation(
        contracts_total=total,
        contracts_filled_leg2=filled,
        contracts_unwound=unwound,
        leg2_cost_per_contract=cost,
        unwind_price=unwind_price,
        unwind_proceeds=proceeds,
        unwind_loss=loss,
        net_pnl_if_unwound=net,
        leg1_cost_per_contract=leg1,
        total_fees_usd=fees,
    )


# Alias.
unwind_leg2 = simulate_leg2_partial_unwind


def scan_negrisk_partition(
    legs: Sequence[Any],
    *,
    payoff: float = 1.0,
    t_days: float,
    exhaustive: bool | None = None,
    contracts: float = 1.0,
    min_edge: float = MIN_EDGE,
    min_annualized: float = MIN_ANNUALIZED,
    max_t_days: float = MAX_T_DAYS,
    require_other: bool = True,
) -> NegRiskArbOpportunity | None:
    """E1: exhaustive NegRisk partition arb.  Returns None if no arb.

    Raises ValueError for malformed/non-exhaustive partitions and
    missing/empty books; returns None when gates are simply not met.
    """

    if isinstance(legs, (str, bytes)) or legs is None:
        raise ValueError("legs must be a non-empty sequence")
    try:
        raw_legs = list(legs)
    except TypeError as exc:
        raise ValueError("legs must be a non-empty sequence") from exc
    if not raw_legs:
        raise ValueError("partition is empty; missing/empty books rejected")
    parsed = tuple(_coerce_leg(item) for item in raw_legs)
    ids = [leg.market_id for leg in parsed]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate market_id in partition")
    for leg in parsed:
        if leg.book is not None:
            asks = getattr(leg.book, "asks", None)
            if not asks:
                raise ValueError(f"missing/empty book for {leg.market_id!r}")
    if exhaustive is None:
        # Infer exhaustiveness from the presence of an Other leg.
        exhaustive = any(leg.is_other for leg in parsed)
    if not exhaustive:
        raise ValueError("partition is not exhaustive")
    has_other = any(leg.is_other for leg in parsed)
    if require_other:
        if not has_other:
            raise ValueError("exhaustive partition must include an Other leg")
    else:
        # require_other=False is allowed only for a verified complete
        # non-augmented closed Gamma partition: exhaustive and >= 2 legs.
        if not exhaustive or len(parsed) < 2:
            raise ValueError(
                "require_other=False requires exhaustive=True and at least two legs"
            )
    if len(parsed) < 2:
        raise ValueError("partition must have at least two legs including Other")
    q = _finite_number(payoff, "payoff")
    if q <= 0.0:
        raise ValueError("payoff must be positive")
    t = _finite_number(t_days, "t_days")
    if t <= 0.0:
        raise ValueError("t_days must be positive")
    n = _finite_number(contracts, "contracts")
    if n <= 0.0:
        raise ValueError("contracts must be positive")
    edge_min = _finite_number(min_edge, "min_edge")
    ann_min = _finite_number(min_annualized, "min_annualized")
    t_max = _finite_number(max_t_days, "max_t_days")
    if t > t_max:
        return None
    total_cost = math.fsum(leg.vwap_ask + leg.fee_per_contract for leg in parsed)
    if total_cost <= 0.0 or not math.isfinite(total_cost):
        raise ValueError("partition total cost must be finite and positive")
    edge_ratio = (q - total_cost) / total_cost
    annualized = _annualized(edge_ratio, t)
    if edge_ratio < edge_min:
        return None
    if annualized < ann_min:
        return None
    return NegRiskArbOpportunity(
        legs=parsed,
        payoff=q,
        total_cost=total_cost,
        edge_ratio=edge_ratio,
        annualized_velocity=annualized,
        t_days=t,
        contracts=n,
    )


def evaluate_cross_venue_parity(
    *,
    vwap_a: float,
    fee_a: float,
    vwap_b: float,
    fee_b: float,
    contracts: float,
    t_days: float,
    receipt: RuleEquivalenceReceipt | None,
    market_a_id: str | None = None,
    market_b_id: str | None = None,
    polymarket_market_id: str | None = None,
    kalshi_market_id: str | None = None,
    delta_leg: float = DEFAULT_DELTA_LEG,
    mismatch_q: float = DEFAULT_MISMATCH_Q,
) -> CrossVenueArbOpportunity | None:
    """E2 core numeric gate.  Hard-rejects on any receipt problem."""

    if receipt is None or not receipt.is_valid_equivalence():
        return None
    resolved_a = market_a_id or polymarket_market_id
    resolved_b = market_b_id or kalshi_market_id
    if not resolved_a or not resolved_b:
        return None
    if resolved_a != receipt.market_a_id or resolved_b != receipt.market_b_id:
        return None
    va = _probability(vwap_a, "vwap_a")
    vb = _probability(vwap_b, "vwap_b")
    fa = _finite_number(fee_a, "fee_a")
    fb = _finite_number(fee_b, "fee_b")
    if fa < 0.0 or fb < 0.0:
        raise ValueError("fees must be non-negative")
    n = _finite_number(contracts, "contracts")
    if n <= 0.0:
        raise ValueError("contracts must be positive")
    t = _finite_number(t_days, "t_days")
    if t <= 0.0:
        raise ValueError("t_days must be positive")
    delta = _finite_number(delta_leg, "delta_leg")
    if delta < 0.0:
        raise ValueError("delta_leg must be non-negative")
    q = _finite_number(mismatch_q, "mismatch_q")
    if not 0.0 <= q < 1.0:
        raise ValueError("mismatch_q must be in [0, 1)")
    if t > MAX_T_DAYS:
        return None
    fee_a_pc = fa / n
    fee_b_pc = fb / n
    total_cost = va + fee_a_pc + vb + fee_b_pc + delta
    edge = 1.0 - total_cost
    gate = (1.0 - q) * edge - q * total_cost
    if gate <= 0.005:
        return None
    if edge <= 0.0:
        return None
    annualized = _annualized(edge / total_cost if total_cost > 0 else 0.0, t)
    if annualized < MIN_ANNUALIZED:
        return None
    return CrossVenueArbOpportunity(
        vwap_a=va,
        vwap_b=vb,
        fee_a_per_contract=fee_a_pc,
        fee_b_per_contract=fee_b_pc,
        delta_leg=delta,
        total_cost=total_cost,
        edge=edge,
        annualized_velocity=annualized,
        t_days=t,
        contracts=n,
        mismatch_q=q,
        gate_value=gate,
        receipt=receipt,
    )


# Alias matching scanner naming.
scan_cross_venue_parity = evaluate_cross_venue_parity


@dataclass(frozen=True)
class DominatingPair:
    subset_id: str
    superset_id: str
    subset_outcomes: frozenset[str]
    superset_outcomes: frozenset[str]
    ask_superset: float
    ask_not_subset: float
    fees_per_contract: float = 0.0
    delta_leg: float = DEFAULT_DELTA_LEG

    def __post_init__(self) -> None:
        _non_empty_text(self.subset_id, "subset_id")
        _non_empty_text(self.superset_id, "superset_id")
        if not isinstance(self.subset_outcomes, (frozenset, set, tuple, list)):
            raise ValueError("subset_outcomes must be a collection")
        if not isinstance(self.superset_outcomes, (frozenset, set, tuple, list)):
            raise ValueError("superset_outcomes must be a collection")
        subset = frozenset(str(x) for x in self.subset_outcomes)
        superset = frozenset(str(x) for x in self.superset_outcomes)
        if not subset or not superset:
            raise ValueError("outcome sets must be non-empty")
        object.__setattr__(self, "subset_outcomes", subset)
        object.__setattr__(self, "superset_outcomes", superset)
        object.__setattr__(self, "ask_superset", _probability(self.ask_superset, "ask_superset"))
        object.__setattr__(self, "ask_not_subset", _probability(self.ask_not_subset, "ask_not_subset"))
        fees = _finite_number(self.fees_per_contract, "fees_per_contract")
        if fees < 0.0:
            raise ValueError("fees_per_contract must be non-negative")
        object.__setattr__(self, "fees_per_contract", fees)
        delta = _finite_number(self.delta_leg, "delta_leg")
        if delta < 0.0:
            raise ValueError("delta_leg must be non-negative")
        object.__setattr__(self, "delta_leg", delta)


@dataclass(frozen=True)
class MonotonicityOpportunity:
    pair: DominatingPair
    total_cost: float
    margin: float

    def __post_init__(self) -> None:
        if not isinstance(self.pair, DominatingPair):
            raise ValueError("pair must be a DominatingPair")
        object.__setattr__(self, "total_cost", _finite_number(self.total_cost, "total_cost"))
        object.__setattr__(self, "margin", _finite_number(self.margin, "margin"))


def evaluate_monotonicity(pair: DominatingPair) -> MonotonicityOpportunity | None:
    """Return an opportunity only for a valid dominating pair."""

    if not isinstance(pair, DominatingPair):
        raise ValueError("pair must be a DominatingPair")
    if not pair.subset_outcomes.issubset(pair.superset_outcomes):
        return None
    if pair.subset_outcomes == pair.superset_outcomes:
        return None
    total = pair.ask_superset + pair.ask_not_subset + pair.fees_per_contract + pair.delta_leg
    if total < 1.00 - MIN_EDGE:
        return MonotonicityOpportunity(pair=pair, total_cost=total, margin=(1.00 - total))
    return None


def scan_monotonicity_arb(
    pairs: Iterable[DominatingPair],
) -> tuple[MonotonicityOpportunity, ...]:
    if pairs is None or isinstance(pairs, (str, bytes)):
        raise ValueError("pairs must be an iterable of DominatingPair")
    results: list[MonotonicityOpportunity] = []
    for pair in pairs:
        if not isinstance(pair, DominatingPair):
            raise ValueError("pairs must contain only DominatingPair")
        opp = evaluate_monotonicity(pair)
        if opp is not None:
            results.append(opp)
    return tuple(results)


# Aliases.
scan_logical_monotonicity = scan_monotonicity_arb
evaluate_logical_monotonicity = evaluate_monotonicity

__all__ = [
    "DEFAULT_DELTA_LEG",
    "DEFAULT_MISMATCH_Q",
    "MAX_T_DAYS",
    "MIN_ANNUALIZED",
    "MIN_EDGE",
    "PM_ARB_SCANNER_VERSION",
    "CrossVenueArbOpportunity",
    "DominatingPair",
    "Leg2UnwindSimulation",
    "MonotonicityOpportunity",
    "NegRiskArbOpportunity",
    "PartitionLeg",
    "RuleEquivalenceReceipt",
    "evaluate_cross_venue_parity",
    "evaluate_logical_monotonicity",
    "evaluate_monotonicity",
    "scan_cross_venue_parity",
    "scan_logical_monotonicity",
    "scan_monotonicity_arb",
    "scan_negrisk_partition",
    "simulate_leg2_partial_unwind",
    "unwind_leg2",
]
