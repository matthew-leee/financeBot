"""Polymarket paper gym with blind estimates and depth-walked costs.

Paper-only venue track (SPEC-W6-01).  No live write path exists in
this module: URLs are validated against a read-only allow-list, blind
probability estimates are persisted (hash-chained, fsynced) before any
odds are considered, fills are priced by walking visible depth, and
tradability requires a conservative edge plus fractional binary Kelly
subject to market, cluster and depth caps.  Scoring is delegated to
:mod:`src.venues.scoring`.
"""

from __future__ import annotations

import hashlib
import json
import math
import numbers
import os
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlparse

from src.intel.models import canonical_json, ensure_utc
from src.intel.recorder import BookSnapshot, InsufficientDepth

from .scoring import (
    SCORE_VERSION,
    ContractScore,
    PolymarketScoringLedger,
    score_contract,
)

POLYMARKET_PAPER_VERSION = "1.0.0"
POLYMARKET_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {"clob.polymarket.com", "gamma-api.polymarket.com"}
)
POLYMARKET_ALLOWED_READ_PATHS: frozenset[str] = frozenset(
    {"/book", "/markets", "/prices-history", "/fee-rate", "/tick-size"}
)
POLYMARKET_FORBIDDEN_SEGMENTS: frozenset[str] = frozenset(
    {"order", "orders", "cancel", "trade", "post-order", "sign"}
)

#: Configurable venue fee profile (SPEC-W7-02).  Read from the
#: ``FINANCEBOT_POLYMARKET_VENUE_PROFILE`` environment variable; the
#: global profile is the default.  Unknown profiles fail closed.
POLYMARKET_VENUE_PROFILE_ENV = "FINANCEBOT_POLYMARKET_VENUE_PROFILE"
POLYMARKET_VENUE_PROFILES: frozenset[str] = frozenset(
    {"polymarket_global", "polymarket_us"}
)
POLYMARKET_DEFAULT_VENUE_PROFILE = "polymarket_global"

#: Polymarket Global taker quadratic rates by market category
#: (``C * rate * p * (1 - p)``; maker is always 0).
POLYMARKET_GLOBAL_CATEGORY_RATES: dict[str, float] = {
    "geopolitics": 0.0,
    "economics": 0.01,
    "culture": 0.01,
    "weather": 0.01,
    "politics": 0.01,
    "crypto": 0.01,
    "finance": 0.05,
    "sports": 0.05,
    "elections": 0.05,
    "tech": 0.05,
    "crypto_short": 0.05,
    "short_duration_crypto": 0.05,
    "short-duration-crypto": 0.05,
}

#: Polymarket US taker quadratic coefficient (``C * 0.0695 * p * (1-p)``).
POLYMARKET_US_TAKER_RATE = 0.0695

_GENESIS_PREV_HASH = "0" * 64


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


def _coerce_text_tuple(value: Any, field: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)):
        raise ValueError(f"{field} must be an iterable of strings")
    try:
        items = tuple(value)
    except TypeError as exc:
        raise ValueError(f"{field} must be an iterable of strings") from exc
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field} must contain only non-empty strings")
    return items


@dataclass(frozen=True)
class MarketMeta:
    market_id: str
    question: str
    resolution_rules: str
    close_time: datetime
    cluster_id: str
    yes_token_id: str
    no_token_id: str | None = None
    category: str = "other"
    ambiguous_rules: bool = False

    def __post_init__(self) -> None:
        for name in ("market_id", "question", "resolution_rules", "cluster_id", "yes_token_id", "category"):
            _non_empty_text(getattr(self, name), name)
        if self.no_token_id is not None:
            _non_empty_text(self.no_token_id, "no_token_id")
        if not isinstance(self.ambiguous_rules, bool):
            raise ValueError("ambiguous_rules must be a bool")
        object.__setattr__(self, "close_time", ensure_utc(self.close_time, "close_time"))


@dataclass(frozen=True)
class BlindEstimate:
    estimate_id: str
    market_id: str
    decided_at: datetime
    probability: float
    lower_bound: float
    rationale: str
    evidence_event_ids: tuple[str, ...]
    model_or_rule: str
    prompt_hash: str | None
    odds_seen: bool = False

    def __post_init__(self) -> None:
        _non_empty_text(self.estimate_id, "estimate_id")
        _non_empty_text(self.market_id, "market_id")
        if self.odds_seen is not False:
            raise ValueError("odds_seen must be False at write time")
        object.__setattr__(self, "decided_at", ensure_utc(self.decided_at, "decided_at"))
        prob = _finite_number(self.probability, "probability")
        lower = _finite_number(self.lower_bound, "lower_bound")
        if not 0.0 <= prob <= 1.0:
            raise ValueError("probability must be in [0, 1]")
        if not 0.0 <= lower <= 1.0:
            raise ValueError("lower_bound must be in [0, 1]")
        if lower > prob:
            raise ValueError("lower_bound must not exceed probability")
        object.__setattr__(self, "probability", prob)
        object.__setattr__(self, "lower_bound", lower)
        _non_empty_text(self.rationale, "rationale")
        _non_empty_text(self.model_or_rule, "model_or_rule")
        object.__setattr__(
            self, "evidence_event_ids", _coerce_text_tuple(self.evidence_event_ids, "evidence_event_ids")
        )
        if self.prompt_hash is not None:
            _non_empty_text(self.prompt_hash, "prompt_hash")


@dataclass(frozen=True)
class ExecutionCost:
    side: Literal["YES", "NO"]
    requested_notional_usd: float
    filled_notional_usd: float
    contracts: float
    vwap: float
    worst_price: float
    levels_consumed: int
    venue_fee_usd: float
    execution_buffer_usd: float
    intel_cost_usd: float
    all_in_cost_per_contract: float
    depth_capped: bool

    def __post_init__(self) -> None:
        if self.side not in ("YES", "NO"):
            raise ValueError("side must be 'YES' or 'NO'")
        for name in (
            "requested_notional_usd",
            "filled_notional_usd",
            "contracts",
            "vwap",
            "worst_price",
            "venue_fee_usd",
            "execution_buffer_usd",
            "intel_cost_usd",
            "all_in_cost_per_contract",
        ):
            object.__setattr__(self, name, _finite_number(getattr(self, name), name))
        if isinstance(self.levels_consumed, bool) or not isinstance(self.levels_consumed, int) or self.levels_consumed < 0:
            raise ValueError("levels_consumed must be a non-negative integer")
        if not isinstance(self.depth_capped, bool):
            raise ValueError("depth_capped must be a bool")
        if self.requested_notional_usd < 0.0 or self.filled_notional_usd < 0.0 or self.contracts <= 0.0:
            raise ValueError("notionals and contracts must be positive")
        if not 0.0 < self.vwap < 1.0 or not 0.0 < self.worst_price < 1.0:
            raise ValueError("vwap and worst_price must be in (0, 1)")
        if self.venue_fee_usd < 0.0 or self.execution_buffer_usd < 0.0 or self.intel_cost_usd < 0.0:
            raise ValueError("fees must be non-negative")
        if self.all_in_cost_per_contract <= 0.0:
            raise ValueError("all_in_cost_per_contract must be positive")


@dataclass(frozen=True)
class PositionCaps:
    max_market_pct: float = 0.05
    max_cluster_pct: float = 0.15
    max_depth_pct: float = 0.20
    min_position_pct: float = 0.002
    min_contracts: float = 1.0

    def __post_init__(self) -> None:
        for name in (
            "max_market_pct",
            "max_cluster_pct",
            "max_depth_pct",
            "min_position_pct",
            "min_contracts",
        ):
            value = _finite_number(getattr(self, name), name)
            object.__setattr__(self, name, value)
        if not 0.0 <= self.max_market_pct <= 1.0:
            raise ValueError("max_market_pct must be in [0, 1]")
        if not 0.0 <= self.max_cluster_pct <= 1.0:
            raise ValueError("max_cluster_pct must be in [0, 1]")
        if not 0.0 < self.max_depth_pct <= 1.0:
            raise ValueError("max_depth_pct must be in (0, 1]")
        if self.min_position_pct < 0.0 or self.min_contracts < 0.0:
            raise ValueError("min caps must be non-negative")


def resolve_venue_profile(profile: str | None = None) -> str:
    """Resolve and validate the venue fee profile (fail closed)."""

    if profile is None:
        profile = os.environ.get(
            POLYMARKET_VENUE_PROFILE_ENV, POLYMARKET_DEFAULT_VENUE_PROFILE
        )
    if not isinstance(profile, str) or profile.strip() != profile:
        raise ValueError("venue profile must be a non-empty string")
    normalized = profile.strip().lower()
    if normalized not in POLYMARKET_VENUE_PROFILES:
        raise ValueError(f"unknown venue profile {profile!r}")
    return normalized


def _normalize_category(category: Any) -> str:
    if not isinstance(category, str) or not category.strip():
        raise ValueError("category must be a non-empty string")
    return category.strip().lower().replace(" ", "_")


def polymarket_taker_rate_for_category(
    category: str, profile: str | None = None
) -> float:
    """Return the Global/US quadratic taker rate for ``category``.

    Global rates come from :data:`POLYMARKET_GLOBAL_CATEGORY_RATES`;
    the US profile always uses :data:`POLYMARKET_US_TAKER_RATE`.
    Unknown profiles or categories fail closed.
    """

    resolved = resolve_venue_profile(profile)
    if resolved == "polymarket_us":
        # Category is still validated as a non-empty string so callers
        # cannot smuggle an empty/unknown category through the US path.
        _normalize_category(category)
        return float(POLYMARKET_US_TAKER_RATE)
    normalized = _normalize_category(category)
    if normalized not in POLYMARKET_GLOBAL_CATEGORY_RATES:
        raise ValueError(f"unknown Global fee category {category!r}")
    return float(POLYMARKET_GLOBAL_CATEGORY_RATES[normalized])


# Backwards-friendly alias.
polymarket_fee_rate_for_category = polymarket_taker_rate_for_category


def resolve_pm_category_taker_rate(
    category: str, profile: str | None = None, *, fallback_rate: float = 0.02
) -> float:
    """Runner-facing taker rate that never raises on unmapped Gamma tags.

    Delegates to :func:`polymarket_taker_rate_for_category` and applies a
    conservative non-zero ``fallback_rate`` for unmapped tags such as
    ``"other"``.  :func:`polymarket_taker_rate_for_category` itself stays
    fail-closed (``ValueError`` on unknown categories).
    """

    fallback = _finite_number(fallback_rate, "fallback_rate")
    if fallback < 0.0:
        raise ValueError("fallback_rate must be non-negative")
    try:
        return polymarket_taker_rate_for_category(category, profile)
    except ValueError:
        return float(fallback)


def _gamma_price(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _gamma_resolved_at(payload: Mapping[str, Any]) -> datetime | None:
    for key in (
        "resolvedAt",
        "resolved_at",
        "resolutionTime",
        "resolution_time",
        "endDate",
        "end_date",
        "closeTime",
        "close_time",
    ):
        raw = payload.get(key)
        if isinstance(raw, datetime):
            try:
                return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(
                    tzinfo=timezone.utc
                )
            except (OverflowError, ValueError):
                return None
        if isinstance(raw, str) and raw.strip():
            text = raw.strip().replace("Z", "+00:00")
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
    return None


def parse_gamma_market_resolution(
    payload: Any,
) -> tuple[int, datetime | None] | None:
    """Parse one Gamma market payload into ``(outcome, resolved_at)``.

    Returns ``1`` (YES won) or ``0`` (NO won) only when ``closed is True``
    and ``outcomePrices`` decisively resolve (YES ``>= 0.99`` with NO
    ``<= 0.01``, or the mirror).  Voided/cancelled (``["0", "0"]``),
    active, split, or malformed payloads fail closed to ``None``.
    """

    if not isinstance(payload, Mapping):
        return None
    if payload.get("closed") is not True:
        return None
    raw_prices = payload.get("outcomePrices", payload.get("outcome_prices"))
    prices: list[float] = []
    if isinstance(raw_prices, (list, tuple)):
        for item in raw_prices:
            number = _gamma_price(item)
            if number is None:
                return None
            prices.append(number)
    elif isinstance(raw_prices, str) and raw_prices.strip():
        try:
            decoded = json.loads(raw_prices)
        except (TypeError, ValueError):
            return None
        if not isinstance(decoded, (list, tuple)):
            return None
        for item in decoded:
            number = _gamma_price(item)
            if number is None:
                return None
            prices.append(number)
    else:
        return None
    if len(prices) < 2:
        return None
    yes_px, no_px = prices[0], prices[1]
    if yes_px >= 0.99 and no_px <= 0.01:
        outcome = 1
    elif yes_px <= 0.01 and no_px >= 0.99:
        outcome = 0
    else:
        return None
    return (outcome, _gamma_resolved_at(payload))


def poll_resolved_polymarket_positions(
    open_market_ids: Sequence[str],
    *,
    transport: Callable[[str, float], Any],
    timeout: float = 15.0,
) -> dict[str, tuple[int, datetime | None]]:
    """Poll Gamma for the resolution of each open market id.

    Every URL is validated through :func:`validate_polymarket_url` and
    failures are isolated per market: one bad payload or transport error
    skips that market without aborting the rest.  Only decisively resolved
    markets appear in the returned mapping.
    """

    if not callable(transport):
        raise ValueError("transport must be callable")
    timeout_value = _finite_number(timeout, "timeout")
    if timeout_value <= 0.0:
        raise ValueError("timeout must be greater than zero")
    resolved: dict[str, tuple[int, datetime | None]] = {}
    if isinstance(open_market_ids, (str, bytes)) or open_market_ids is None:
        raise ValueError("open_market_ids must be a sequence of strings")
    for market_id in open_market_ids:
        if not isinstance(market_id, str) or not market_id.strip():
            continue
        url = f"https://gamma-api.polymarket.com/markets/{quote(market_id.strip(), safe='')}"
        try:
            validate_polymarket_url(url)
            payload = transport(url, timeout_value)
            parsed = parse_gamma_market_resolution(payload)
        except Exception:  # noqa: BLE001 - per-market isolation
            continue
        if parsed is not None:
            resolved[market_id.strip()] = parsed
    return resolved


@dataclass(frozen=True)
class VenueFeeProfile:
    """Resolved venue fee profile: maker 0% on both venues."""

    name: str
    maker_rate: float = 0.0
    taker_rate: float | None = None
    category: str | None = None

    def __post_init__(self) -> None:
        resolved = resolve_venue_profile(self.name)
        object.__setattr__(self, "name", resolved)
        maker = _finite_number(self.maker_rate, "maker_rate")
        if maker != 0.0:
            raise ValueError("maker rate must be 0% on both venue profiles")
        object.__setattr__(self, "maker_rate", maker)
        if self.category is not None:
            rate = polymarket_taker_rate_for_category(self.category, resolved)
            object.__setattr__(self, "taker_rate", rate)
        elif self.taker_rate is not None:
            rate = _finite_number(self.taker_rate, "taker_rate")
            if rate < 0.0:
                raise ValueError("taker_rate must be non-negative")
            object.__setattr__(self, "taker_rate", rate)


def get_venue_fee_profile(
    category: str | None = None, profile: str | None = None
) -> VenueFeeProfile:
    """Build the resolved :class:`VenueFeeProfile` (fail closed)."""

    resolved = resolve_venue_profile(profile)
    if category is None:
        if resolved == "polymarket_us":
            return VenueFeeProfile(name=resolved, taker_rate=POLYMARKET_US_TAKER_RATE)
        raise ValueError("category is required for polymarket_global")
    return VenueFeeProfile(name=resolved, category=category)


def compute_venue_taker_fee_usd(
    *,
    contracts: float,
    price: float,
    category: str,
    profile: str | None = None,
    fee_bps: float = 0.0,
) -> float:
    """Quadratic taker fee under the resolved venue profile."""

    rate = polymarket_taker_rate_for_category(category, profile)
    return compute_polymarket_taker_fee_usd(
        contracts=contracts, price=price, fee_rate=rate, fee_bps=fee_bps
    )


def compute_polymarket_maker_fee_usd(
    *, contracts: float, price: float
) -> float:
    """Maker fee is 0% under both Global and US profiles."""

    n_contracts = _finite_number(contracts, "contracts")
    px = _finite_number(price, "price")
    if n_contracts < 0.0:
        raise ValueError("contracts must be non-negative")
    if not 0.0 <= px <= 1.0:
        raise ValueError("price must be between 0.0 and 1.0 inclusive")
    return 0.0


#: Offensive structural/lag caps (SPEC-W7-02).  Wave 6 defaults on
#: :class:`PositionCaps` itself are unchanged for existing callers.
OFFENSIVE_POSITION_CAPS = PositionCaps(
    max_market_pct=0.10, max_cluster_pct=0.25, max_depth_pct=0.25
)
OFFENSIVE_ARB_CAPS = PositionCaps(
    max_market_pct=0.10, max_cluster_pct=0.25, max_depth_pct=0.25
)
OFFENSIVE_FORECAST_CAPS = PositionCaps(
    max_market_pct=0.04, max_cluster_pct=0.15, max_depth_pct=0.25
)
OFFENSIVE_CLUSTER_CAPS = PositionCaps(
    max_market_pct=0.10, max_cluster_pct=0.15, max_depth_pct=0.25
)
# Alias matching the spec wording.
OFFENSIVE_STRUCTURAL_CAPS = OFFENSIVE_POSITION_CAPS


def offensive_position_caps(kind: str = "structural") -> PositionCaps:
    """Factory for offensive caps; unknown kinds fail closed."""

    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("kind must be a non-empty string")
    key = kind.strip().lower()
    mapping = {
        "structural": OFFENSIVE_POSITION_CAPS,
        "lag": OFFENSIVE_POSITION_CAPS,
        "arb": OFFENSIVE_ARB_CAPS,
        "forecast": OFFENSIVE_FORECAST_CAPS,
        "cluster": OFFENSIVE_CLUSTER_CAPS,
    }
    if key not in mapping:
        raise ValueError(f"unknown offensive caps kind {kind!r}")
    return mapping[key]


@dataclass(frozen=True)
class MakerFillResult:
    filled: bool
    fill_price: float | None
    side: str
    order_price: float
    reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.filled, bool):
            raise ValueError("filled must be a bool")
        if self.side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        price = _finite_number(self.order_price, "order_price")
        if not 0.0 < price < 1.0:
            raise ValueError("order_price must be in (0, 1)")
        object.__setattr__(self, "order_price", price)
        if self.filled:
            if self.fill_price is None:
                raise ValueError("filled result requires fill_price")
            fp = _finite_number(self.fill_price, "fill_price")
            if not 0.0 < fp < 1.0:
                raise ValueError("fill_price must be in (0, 1)")
            object.__setattr__(self, "fill_price", fp)
        elif self.fill_price is not None:
            raise ValueError("unfilled result must not carry fill_price")
        _non_empty_text(self.reason, "reason")


def simulate_maker_fill(
    order_price: float,
    next_book: BookSnapshot | None = None,
    *,
    side: Literal["buy", "sell"] = "buy",
    trade_print: float | None = None,
    next_ask: float | None = None,
    next_bid: float | None = None,
) -> MakerFillResult:
    """Simulate a maker fill under strict trade-through only.

    A buy maker order fills only when the subsequent best ask is
    ``<= order_price`` or an observed trade print is ``< order_price``.
    A sell fills symmetrically (best bid ``>= order_price`` or a print
    ``> order_price``).  Mid-price crossing alone never fills.
    """

    price = _finite_number(order_price, "order_price")
    if not 0.0 < price < 1.0:
        raise ValueError("order_price must be in (0, 1)")
    if side not in ("buy", "sell"):
        raise ValueError("side must be 'buy' or 'sell'")
    ask: float | None = next_ask
    bid: float | None = next_bid
    if next_book is not None:
        if not isinstance(next_book, BookSnapshot):
            raise ValueError("next_book must be a BookSnapshot")
        if next_book.asks:
            ask = min(float(p) for p, _ in next_book.asks)
        if next_book.bids:
            bid = max(float(p) for p, _ in next_book.bids)
    if ask is not None:
        ask = _finite_number(ask, "next_ask")
    if bid is not None:
        bid = _finite_number(bid, "next_bid")
    printed: float | None = None
    if trade_print is not None:
        printed = _finite_number(trade_print, "trade_print")
        if not 0.0 < printed < 1.0:
            raise ValueError("trade_print must be in (0, 1)")
    if side == "buy":
        if ask is not None and ask <= price:
            return MakerFillResult(
                filled=True, fill_price=price, side=side,
                order_price=price, reason="trade_through: ask <= order_price",
            )
        if printed is not None and printed < price:
            return MakerFillResult(
                filled=True, fill_price=price, side=side,
                order_price=price, reason="trade_through: print < order_price",
            )
        return MakerFillResult(
            filled=False, fill_price=None, side=side,
            order_price=price, reason="no trade-through; mid-price never fills",
        )
    if bid is not None and bid >= price:
        return MakerFillResult(
            filled=True, fill_price=price, side=side,
            order_price=price, reason="trade_through: bid >= order_price",
        )
    if printed is not None and printed > price:
        return MakerFillResult(
            filled=True, fill_price=price, side=side,
            order_price=price, reason="trade_through: print > order_price",
        )
    return MakerFillResult(
        filled=False, fill_price=None, side=side,
        order_price=price, reason="no trade-through; mid-price never fills",
    )


@dataclass(frozen=True)
class TradeAuthorization:
    authorized: bool
    edge_per_contract: float
    kelly_full: float
    kelly_fractional: float
    size_usd: float
    contracts: float
    cluster_exposure_pct: float
    binding_cap: str | None
    reasons: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.authorized, bool):
            raise ValueError("authorized must be a bool")
        for name in (
            "edge_per_contract",
            "kelly_full",
            "kelly_fractional",
            "size_usd",
            "contracts",
            "cluster_exposure_pct",
        ):
            object.__setattr__(self, name, _finite_number(getattr(self, name), name))
        if self.size_usd < 0.0 or self.contracts < 0.0:
            raise ValueError("size_usd and contracts must be non-negative")
        if self.binding_cap is not None and not isinstance(self.binding_cap, str):
            raise ValueError("binding_cap must be a string or None")
        if isinstance(self.reasons, (str, bytes)):
            raise ValueError("reasons must be a tuple of strings")
        object.__setattr__(self, "reasons", _coerce_text_tuple(self.reasons, "reasons") if len(self.reasons) else ())


@dataclass(frozen=True)
class PaperPosition:
    position_id: str
    market_id: str
    side: Literal["YES", "NO"]
    contracts: float
    notional_usd: float
    entry_vwap: float
    market_prob_at_entry: float
    fee_paid_usd: float
    buffer_usd: float
    intel_cost_usd: float
    opened_at: datetime
    cluster_id: str
    blind_estimate_id: str

    def __post_init__(self) -> None:
        _non_empty_text(self.position_id, "position_id")
        _non_empty_text(self.market_id, "market_id")
        _non_empty_text(self.cluster_id, "cluster_id")
        _non_empty_text(self.blind_estimate_id, "blind_estimate_id")
        if self.side not in ("YES", "NO"):
            raise ValueError("side must be 'YES' or 'NO'")
        for name in (
            "contracts",
            "notional_usd",
            "entry_vwap",
            "market_prob_at_entry",
            "fee_paid_usd",
            "buffer_usd",
            "intel_cost_usd",
        ):
            object.__setattr__(self, name, _finite_number(getattr(self, name), name))
        if self.contracts <= 0.0 or self.notional_usd <= 0.0:
            raise ValueError("contracts and notional must be positive")
        if not 0.0 < self.entry_vwap < 1.0:
            raise ValueError("entry_vwap must be in (0, 1)")
        if not 0.0 <= self.market_prob_at_entry <= 1.0:
            raise ValueError("market_prob_at_entry must be in [0, 1]")
        if self.fee_paid_usd < 0.0 or self.buffer_usd < 0.0 or self.intel_cost_usd < 0.0:
            raise ValueError("fees must be non-negative")
        object.__setattr__(self, "opened_at", ensure_utc(self.opened_at, "opened_at"))


@dataclass(frozen=True)
class Settlement:
    market_id: str
    outcome: int | None
    resolved_at: datetime
    position_ids: tuple[str, ...] = ()
    score_version: str = SCORE_VERSION

    def __post_init__(self) -> None:
        _non_empty_text(self.market_id, "market_id")
        if self.outcome is not None:
            if isinstance(self.outcome, bool) or self.outcome not in (0, 1):
                raise ValueError("outcome must be None, 0 or 1")
            object.__setattr__(self, "outcome", int(self.outcome))
        object.__setattr__(self, "resolved_at", ensure_utc(self.resolved_at, "resolved_at"))
        object.__setattr__(self, "position_ids", _coerce_text_tuple(self.position_ids, "position_ids") if len(self.position_ids) else ())
        if not isinstance(self.score_version, str) or not self.score_version.strip():
            raise ValueError("score_version must be a non-empty string")


def validate_polymarket_url(url: str) -> str:
    if not isinstance(url, str) or not url:
        raise ValueError("url must be a non-empty string")
    if url != url.strip() or any(ch.isspace() for ch in url):
        raise ValueError("url must not contain whitespace")
    if "\\" in url:
        raise ValueError("url must not contain backslashes")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("url must not contain control characters")
    try:
        parsed = urlparse(url)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError as exc:
        raise ValueError(f"invalid url {url!r}: {exc}") from exc
    if parsed.scheme.lower() != "https":
        raise ValueError("url must use https")
    if hostname is None or hostname.lower() not in POLYMARKET_ALLOWED_HOSTS:
        raise ValueError("url host is not in the read-only allow-list")
    if parsed.username is not None or parsed.password is not None or port is not None:
        raise ValueError("url must not carry credentials or a port")
    if parsed.fragment:
        raise ValueError("url must not carry a fragment")
    path = parsed.path or ""
    if not path.startswith("/"):
        raise ValueError("url path must be absolute")
    lowered = path.lower()
    if ".." in path or "%2e" in lowered or "//" in path:
        raise ValueError("url path contains traversal sequences")
    segments = [seg for seg in path.split("/") if seg != ""]
    lowered_segments = [seg.lower() for seg in segments]
    for segment in lowered_segments:
        if segment in POLYMARKET_FORBIDDEN_SEGMENTS:
            raise ValueError("url path is a forbidden write endpoint")
    allowed = False
    for root in POLYMARKET_ALLOWED_READ_PATHS:
        if path == root:
            allowed = True
            break
        if path.startswith(root + "/"):
            remainder = path[len(root) + 1 :]
            if remainder and "/" not in remainder:
                allowed = True
                break
            if remainder == "":
                allowed = True
                break
    if not allowed:
        raise ValueError("url path is not in the read-only allow-list")
    return url


def compute_polymarket_taker_fee_usd(
    *,
    contracts: float,
    price: float,
    fee_rate: float = 0.0,
    fee_bps: float = 0.0,
) -> float:
    n_contracts = _finite_number(contracts, "contracts")
    px = _finite_number(price, "price")
    rate = _finite_number(fee_rate, "fee_rate")
    bps = _finite_number(fee_bps, "fee_bps")
    if n_contracts < 0.0:
        raise ValueError("contracts must be non-negative")
    if not 0.0 <= px <= 1.0:
        raise ValueError("price must be between 0.0 and 1.0 inclusive")
    if rate < 0.0 or bps < 0.0:
        raise ValueError("fee_rate and fee_bps must be non-negative")
    quadratic = rate * n_contracts * px * (1.0 - px)
    linear = (bps / 1e4) * (n_contracts * px)
    total = quadratic + linear
    if not math.isfinite(total) or total < 0.0:
        raise ValueError("fee must be finite and non-negative")
    return float(total)


def depth_walked_cost(
    snapshot: BookSnapshot,
    *,
    side: Literal["YES", "NO"],
    notional_usd: float,
    fee_bps: float = 0.0,
    taker_fee_rate: float = 0.0,
    buffer_bps: float = 25.0,
    intel_cost_usd: float = 0.0,
    max_depth_pct: float = 0.20,
    min_contracts: float = 1.0,
    venue_profile: str | None = None,
    category: str | None = None,
) -> ExecutionCost:
    if not isinstance(snapshot, BookSnapshot):
        raise ValueError("snapshot must be a BookSnapshot")
    if side not in ("YES", "NO"):
        raise ValueError("side must be 'YES' or 'NO'")
    if venue_profile is not None or category is not None:
        if category is None:
            raise ValueError("category is required with venue_profile")
        # Venue profile rate replaces the generic taker_fee_rate (fail
        # closed on unknown profile/category inside the resolver).
        taker_fee_rate = polymarket_taker_rate_for_category(
            category, venue_profile
        )
    if isinstance(notional_usd, bool) or not isinstance(notional_usd, numbers.Real):
        raise InsufficientDepth("notional_usd must be a finite number")
    requested = float(notional_usd)
    if not math.isfinite(requested) or requested <= 0.0:
        raise InsufficientDepth("notional_usd must be finite and greater than zero")

    fee_bps_v = _finite_number(fee_bps, "fee_bps")
    taker_rate_v = _finite_number(taker_fee_rate, "taker_fee_rate")
    buffer_bps_v = _finite_number(buffer_bps, "buffer_bps")
    intel_v = _finite_number(intel_cost_usd, "intel_cost_usd")
    max_depth_v = _finite_number(max_depth_pct, "max_depth_pct")
    min_contracts_v = _finite_number(min_contracts, "min_contracts")
    if fee_bps_v < 0.0 or taker_rate_v < 0.0 or buffer_bps_v < 0.0 or intel_v < 0.0:
        raise ValueError("fee_bps, taker_fee_rate, buffer_bps and intel_cost_usd must be non-negative")
    if not 0.0 < max_depth_v <= 1.0:
        raise ValueError("max_depth_pct must be in (0, 1]")
    if min_contracts_v < 0.0:
        raise ValueError("min_contracts must be non-negative")

    if side == "YES":
        raw = list(snapshot.asks)
        levels = [(float(p), float(s)) for (p, s) in raw if 0.0 < float(p) < 1.0 and float(s) > 0.0 and math.isfinite(float(p)) and math.isfinite(float(s))]
        levels.sort(key=lambda item: item[0])
    else:
        raw = list(snapshot.bids)
        levels = [
            (1.0 - float(p), float(s))
            for (p, s) in raw
            if 0.0 < float(p) < 1.0 and float(s) > 0.0 and math.isfinite(float(p)) and math.isfinite(float(s))
        ]
        levels.sort(key=lambda item: item[0])

    visible = math.fsum(p * s for p, s in levels)
    if not math.isfinite(visible) or visible <= 0.0:
        raise InsufficientDepth(f"visible depth is empty for {snapshot.market_id}")

    cap = max_depth_v * visible
    filled = min(requested, cap)
    depth_capped = requested > cap

    remaining = filled
    contracts = 0.0
    levels_consumed = 0
    worst: float | None = None
    for price, size in levels:
        if remaining <= 0.0:
            break
        level_notional = price * size
        take = min(level_notional, remaining)
        contracts += take / price
        remaining -= take
        worst = price
        levels_consumed += 1

    if remaining > 1e-9:
        raise InsufficientDepth(
            f"requested {requested!r} notional exceeds visible depth {visible!r}"
        )
    if worst is None or contracts <= 0.0:
        raise InsufficientDepth("no fillable depth")
    if contracts < min_contracts_v:
        raise InsufficientDepth(f"fillable contracts {contracts!r} below minimum {min_contracts_v!r}")

    filled_actual = filled - remaining if remaining > 0.0 else filled
    vwap = filled_actual / contracts
    if not 0.0 < vwap < 1.0:
        raise InsufficientDepth("computed vwap is outside (0, 1)")
    venue_fee = compute_polymarket_taker_fee_usd(
        contracts=contracts, price=vwap, fee_rate=taker_rate_v, fee_bps=fee_bps_v
    )
    buffer = (buffer_bps_v / 1e4) * filled_actual
    all_in = vwap + (venue_fee + buffer) / contracts
    return ExecutionCost(
        side=side,
        requested_notional_usd=requested,
        filled_notional_usd=filled_actual,
        contracts=contracts,
        vwap=vwap,
        worst_price=worst,
        levels_consumed=levels_consumed,
        venue_fee_usd=venue_fee,
        execution_buffer_usd=buffer,
        intel_cost_usd=intel_v,
        all_in_cost_per_contract=all_in,
        depth_capped=depth_capped,
    )


def _check_number(value: Any, field: str, out: list[str]) -> float | None:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        out.append(f"{field} missing or not a number")
        return None
    number = float(value)
    if not math.isfinite(number):
        out.append(f"{field} must be finite")
        return None
    return number


def authorize_trade(
    *,
    p_lower: float,
    payoff: float = 1.0,
    cost_per_contract: float,
    required_margin: float = 0.0,
    intel_cost_usd: float,
    contracts: float,
    equity_usd: float,
    kelly_fraction: float = 0.25,
    caps: PositionCaps = PositionCaps(),
    existing_cluster_exposure_pct: float = 0.0,
    existing_market_exposure_pct: float = 0.0,
) -> TradeAuthorization:
    problems: list[str] = []
    raw = {
        "p_lower": p_lower,
        "payoff": payoff,
        "cost_per_contract": cost_per_contract,
        "required_margin": required_margin,
        "intel_cost_usd": intel_cost_usd,
        "contracts": contracts,
        "equity_usd": equity_usd,
        "kelly_fraction": kelly_fraction,
        "existing_cluster_exposure_pct": existing_cluster_exposure_pct,
        "existing_market_exposure_pct": existing_market_exposure_pct,
    }
    values: dict[str, float] = {}
    for field, item in raw.items():
        parsed = _check_number(item, field, problems)
        if parsed is not None:
            values[field] = parsed
    caps_ok = isinstance(caps, PositionCaps)
    if not caps_ok:
        problems.append("caps must be a PositionCaps")

    existing_cluster = values.get("existing_cluster_exposure_pct", 0.0)
    if problems:
        return TradeAuthorization(
            authorized=False,
            edge_per_contract=0.0,
            kelly_full=0.0,
            kelly_fractional=0.0,
            size_usd=0.0,
            contracts=0.0,
            cluster_exposure_pct=float(existing_cluster) if math.isfinite(float(existing_cluster)) else 0.0,
            binding_cap=None,
            reasons=tuple(problems),
        )

    p = values["p_lower"]
    pay = values["payoff"]
    cost = values["cost_per_contract"]
    margin = values["required_margin"]
    intel = values["intel_cost_usd"]
    n_contracts = values["contracts"]
    equity = values["equity_usd"]
    kelly_frac = values["kelly_fraction"]
    existing_market = values["existing_market_exposure_pct"]
    existing_cluster = values["existing_cluster_exposure_pct"]

    fail: list[str] = []
    if not 0.0 <= p <= 1.0:
        fail.append("p_lower must be in [0, 1]")
    if pay <= 0.0:
        fail.append("payoff must be positive")
    if cost <= 0.0:
        fail.append("cost_per_contract must be positive")
    if margin < 0.0:
        fail.append("required_margin must be non-negative")
    if intel < 0.0:
        fail.append("intel_cost_usd must be non-negative")
    if n_contracts <= 0.0:
        fail.append("contracts must be positive")
    if equity <= 0.0:
        fail.append("equity_usd must be positive")
    if kelly_frac < 0.0:
        fail.append("kelly_fraction must be non-negative")
    if existing_market < 0.0 or existing_cluster < 0.0:
        fail.append("existing exposures must be non-negative")
    if not caps_ok:
        fail.append("caps must be a PositionCaps")

    if fail:
        return TradeAuthorization(
            authorized=False,
            edge_per_contract=0.0,
            kelly_full=0.0,
            kelly_fractional=0.0,
            size_usd=0.0,
            contracts=0.0,
            cluster_exposure_pct=existing_cluster,
            binding_cap=None,
            reasons=tuple(fail),
        )
    assert caps_ok

    if cost >= pay:
        return TradeAuthorization(
            authorized=False,
            edge_per_contract=float(p * pay - cost - margin - intel / n_contracts),
            kelly_full=0.0,
            kelly_fractional=0.0,
            size_usd=0.0,
            contracts=0.0,
            cluster_exposure_pct=existing_cluster,
            binding_cap=None,
            reasons=("cost_per_contract must be below payoff",),
        )

    edge = p * pay - cost - margin - (intel / n_contracts)
    denom = pay - cost
    kelly_full = (p - cost) / denom if denom != 0.0 else 0.0
    kelly_fractional = kelly_frac * kelly_full

    if edge <= 0.0:
        return TradeAuthorization(
            authorized=False,
            edge_per_contract=edge,
            kelly_full=kelly_full,
            kelly_fractional=kelly_fractional,
            size_usd=0.0,
            contracts=0.0,
            cluster_exposure_pct=existing_cluster,
            binding_cap=None,
            reasons=("conservative edge is non-positive",),
        )
    if kelly_fractional <= 0.0:
        return TradeAuthorization(
            authorized=False,
            edge_per_contract=edge,
            kelly_full=kelly_full,
            kelly_fractional=kelly_fractional,
            size_usd=0.0,
            contracts=0.0,
            cluster_exposure_pct=existing_cluster,
            binding_cap=None,
            reasons=("fractional kelly is non-positive",),
        )

    size_kelly = kelly_fractional * equity
    remaining_market = max(0.0, caps.max_market_pct - existing_market)
    size_market = remaining_market * equity
    remaining_cluster = max(0.0, caps.max_cluster_pct - existing_cluster)
    size_cluster = remaining_cluster * equity
    size_depth = n_contracts * cost
    candidates = (
        ("kelly", size_kelly),
        ("market_cap", size_market),
        ("cluster_cap", size_cluster),
        ("depth_cap", size_depth),
    )
    binding_cap, size_usd = min(candidates, key=lambda item: item[1])

    if size_usd <= 0.0 or not math.isfinite(size_usd):
        return TradeAuthorization(
            authorized=False,
            edge_per_contract=edge,
            kelly_full=kelly_full,
            kelly_fractional=kelly_fractional,
            size_usd=0.0,
            contracts=0.0,
            cluster_exposure_pct=existing_cluster,
            binding_cap=binding_cap,
            reasons=("caps leave no room",),
        )

    position_pct = size_usd / equity
    if position_pct < caps.min_position_pct:
        return TradeAuthorization(
            authorized=False,
            edge_per_contract=edge,
            kelly_full=kelly_full,
            kelly_fractional=kelly_fractional,
            size_usd=0.0,
            contracts=0.0,
            cluster_exposure_pct=existing_cluster,
            binding_cap=binding_cap,
            reasons=("position below dust minimum",),
        )

    raw_contracts = size_usd / cost
    candidate_raw = min(raw_contracts, n_contracts)
    candidate = math.floor(candidate_raw * 1e6) / 1e6
    guard = 0
    while candidate > 0.0 and candidate * cost > size_usd and guard < 10000:
        candidate = math.floor((candidate - 1e-6) * 1e6) / 1e6
        guard += 1
    if candidate * cost > size_usd:
        candidate = 0.0
    if candidate < caps.min_contracts:
        return TradeAuthorization(
            authorized=False,
            edge_per_contract=edge,
            kelly_full=kelly_full,
            kelly_fractional=kelly_fractional,
            size_usd=0.0,
            contracts=0.0,
            cluster_exposure_pct=existing_cluster,
            binding_cap=binding_cap,
            reasons=("contracts below minimum",),
        )

    final_edge = p * pay - cost - margin - (intel / candidate)
    if final_edge <= 0.0:
        return TradeAuthorization(
            authorized=False,
            edge_per_contract=final_edge,
            kelly_full=kelly_full,
            kelly_fractional=kelly_fractional,
            size_usd=0.0,
            contracts=0.0,
            cluster_exposure_pct=existing_cluster,
            binding_cap=binding_cap,
            reasons=("conservative edge non-positive after sizing caps",),
        )
    final_size_usd = candidate * cost
    resulting_cluster = existing_cluster + final_size_usd / equity
    return TradeAuthorization(
        authorized=True,
        edge_per_contract=final_edge,
        kelly_full=kelly_full,
        kelly_fractional=kelly_fractional,
        size_usd=final_size_usd,
        contracts=candidate,
        cluster_exposure_pct=resulting_cluster,
        binding_cap=binding_cap,
        reasons=(f"binding_cap={binding_cap}",),
    )


def _entry_hash(payload: dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "entry_hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _market_to_dict(market: MarketMeta) -> dict[str, Any]:
    return {
        "market_id": market.market_id,
        "question": market.question,
        "resolution_rules": market.resolution_rules,
        "close_time": market.close_time.isoformat(),
        "cluster_id": market.cluster_id,
        "yes_token_id": market.yes_token_id,
        "no_token_id": market.no_token_id,
        "category": market.category,
        "ambiguous_rules": market.ambiguous_rules,
    }


def _estimate_to_dict(est: BlindEstimate) -> dict[str, Any]:
    return {
        "estimate_id": est.estimate_id,
        "market_id": est.market_id,
        "decided_at": est.decided_at.isoformat(),
        "probability": est.probability,
        "lower_bound": est.lower_bound,
        "rationale": est.rationale,
        "evidence_event_ids": list(est.evidence_event_ids),
        "model_or_rule": est.model_or_rule,
        "prompt_hash": est.prompt_hash,
        "odds_seen": est.odds_seen,
    }


def _parse_dt(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    parsed = datetime.fromisoformat(value)
    return ensure_utc(parsed, "timestamp")


def _market_from_dict(data: dict[str, Any]) -> MarketMeta:
    return MarketMeta(
        market_id=data["market_id"],
        question=data["question"],
        resolution_rules=data["resolution_rules"],
        close_time=_parse_dt(data["close_time"]),
        cluster_id=data["cluster_id"],
        yes_token_id=data["yes_token_id"],
        no_token_id=data.get("no_token_id"),
        category=data.get("category", "other"),
        ambiguous_rules=data.get("ambiguous_rules", False),
    )


def _estimate_from_dict(data: dict[str, Any]) -> BlindEstimate:
    return BlindEstimate(
        estimate_id=data["estimate_id"],
        market_id=data["market_id"],
        decided_at=_parse_dt(data["decided_at"]),
        probability=data["probability"],
        lower_bound=data["lower_bound"],
        rationale=data["rationale"],
        evidence_event_ids=tuple(data["evidence_event_ids"]),
        model_or_rule=data["model_or_rule"],
        prompt_hash=data.get("prompt_hash"),
        odds_seen=data.get("odds_seen", False),
    )


class PolymarketPaperEngine:
    def __init__(
        self,
        blind_log_path: str | Path | None = None,
        scoring_db_path: str | Path | None = None,
        *,
        blind_path: str | Path | None = None,
        scoring_path: str | Path | None = None,
        scoring_ledger: PolymarketScoringLedger | None = None,
        positions_db_path: str | Path | None = None,
        positions_path: str | Path | None = None,
        **_extra: Any,
    ) -> None:
        # Accept the canonical kw names, positional paths, or short aliases
        # so offline callers converge on one construction shape.
        if blind_log_path is None and blind_path is not None:
            blind_log_path = blind_path
        if blind_log_path is None and "path" in _extra:
            blind_log_path = _extra.pop("path")
        if scoring_db_path is None and scoring_path is not None:
            scoring_db_path = scoring_path
        if scoring_db_path is None and "db_path" in _extra:
            scoring_db_path = _extra.pop("db_path")
        if positions_db_path is None and positions_path is not None:
            positions_db_path = positions_path
        if positions_db_path is None and "positions_db" in _extra:
            positions_db_path = _extra.pop("positions_db")
        if blind_log_path is None:
            raise TypeError("blind_log_path is required")
        if _extra:
            raise TypeError(f"unexpected keyword arguments: {sorted(_extra)}")
        try:
            location = Path(blind_log_path)
        except TypeError as exc:
            raise TypeError("blind_log_path must be a path") from exc
        if not location.name:
            raise ValueError("blind_log_path must name a file")
        if location.exists() and not location.is_file():
            raise ValueError("blind_log_path is not a file")
        location.parent.mkdir(parents=True, exist_ok=True)
        self._blind_log_path = location
        if scoring_ledger is not None:
            if not isinstance(scoring_ledger, PolymarketScoringLedger):
                raise ValueError("scoring_ledger must be a PolymarketScoringLedger")
            self._scoring_ledger = scoring_ledger
            self._own_ledger = False
        elif scoring_db_path is not None:
            self._scoring_ledger = PolymarketScoringLedger(scoring_db_path)
            self._own_ledger = True
        else:
            default_db = location.parent / (location.name + ".scores.db")
            # Keep tests inside the given temp tree when the caller only
            # supplies the blind log: derive the db next to it.
            self._scoring_ledger = PolymarketScoringLedger(default_db)
            self._own_ledger = True
        self._lock = threading.RLock()
        self._tail_hash = _GENESIS_PREV_HASH
        self._markets: dict[str, MarketMeta] = {}
        self._blind: dict[str, list[BlindEstimate]] = {}
        self._positions: dict[str, PaperPosition] = {}
        self._position_estimates: dict[str, BlindEstimate] = {}
        self._settlements: list[Settlement] = []
        # Durable _positions store next to the scoring ledger.
        if positions_db_path is not None:
            self._positions_db_path = Path(positions_db_path)
            if not self._positions_db_path.name:
                raise ValueError("positions_db_path must name a file")
        else:
            ledger_path = self._scoring_ledger.db_path
            if ledger_path.name.endswith(".db"):
                self._positions_db_path = ledger_path.with_name(
                    ledger_path.stem + ".positions.db"
                )
            else:
                self._positions_db_path = ledger_path.with_name(
                    ledger_path.name + ".positions.db"
                )
        self._positions_db_path.parent.mkdir(parents=True, exist_ok=True)
        self._positions_conn: sqlite3.Connection | None = None
        self._positions_closed = False
        self._init_positions_db()
        self._load_locked()

    # -- introspection -------------------------------------------------
    @property
    def blind_log_path(self) -> Path:
        return self._blind_log_path

    @property
    def scoring_ledger(self) -> PolymarketScoringLedger:
        return self._scoring_ledger

    @property
    def positions_db_path(self) -> Path:
        return self._positions_db_path

    # -- durable _positions persistence ---------------------------------
    def _init_positions_db(self) -> None:
        conn = sqlite3.connect(
            str(self._positions_db_path),
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS _positions ("
                "position_id TEXT PRIMARY KEY, "
                "market_id TEXT NOT NULL, "
                "side TEXT NOT NULL, "
                "contracts REAL NOT NULL, "
                "notional_usd REAL NOT NULL, "
                "entry_vwap REAL NOT NULL, "
                "market_prob_at_entry REAL NOT NULL, "
                "fee_paid_usd REAL NOT NULL, "
                "buffer_usd REAL NOT NULL, "
                "intel_cost_usd REAL NOT NULL, "
                "opened_at TEXT NOT NULL, "
                "cluster_id TEXT NOT NULL, "
                "blind_estimate_id TEXT NOT NULL"
                ")"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS _position_estimates ("
                "position_id TEXT PRIMARY KEY, "
                "estimate_json TEXT NOT NULL"
                ")"
            )
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise
        self._positions_conn = conn

    def _persist_position_locked(
        self, position: PaperPosition, estimate: BlindEstimate
    ) -> None:
        conn = self._positions_conn
        if conn is None or self._positions_closed:
            raise ValueError("positions store is closed")
        estimate_json = canonical_json(_estimate_to_dict(estimate))
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT position_id FROM _positions WHERE position_id = ?",
                (position.position_id,),
            ).fetchone()
            if existing is not None:
                conn.execute("ROLLBACK")
                raise ValueError("duplicate position_id in positions store")
            conn.execute(
                "INSERT INTO _positions (position_id, market_id, side, "
                "contracts, notional_usd, entry_vwap, market_prob_at_entry, "
                "fee_paid_usd, buffer_usd, intel_cost_usd, opened_at, "
                "cluster_id, blind_estimate_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    position.position_id,
                    position.market_id,
                    position.side,
                    float(position.contracts),
                    float(position.notional_usd),
                    float(position.entry_vwap),
                    float(position.market_prob_at_entry),
                    float(position.fee_paid_usd),
                    float(position.buffer_usd),
                    float(position.intel_cost_usd),
                    position.opened_at.isoformat(),
                    position.cluster_id,
                    position.blind_estimate_id,
                ),
            )
            conn.execute(
                "INSERT INTO _position_estimates (position_id, estimate_json) "
                "VALUES (?, ?)",
                (position.position_id, estimate_json),
            )
            conn.execute("COMMIT")
        except ValueError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def _delete_position_locked(self, position_id: str) -> None:
        conn = self._positions_conn
        if conn is None or self._positions_closed:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "DELETE FROM _position_estimates WHERE position_id = ?",
                (position_id,),
            )
            conn.execute(
                "DELETE FROM _positions WHERE position_id = ?", (position_id,)
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def _load_positions_locked(self) -> None:
        conn = self._positions_conn
        if conn is None or self._positions_closed:
            return
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT position_id, market_id, side, contracts, notional_usd, "
            "entry_vwap, market_prob_at_entry, fee_paid_usd, buffer_usd, "
            "intel_cost_usd, opened_at, cluster_id, blind_estimate_id "
            "FROM _positions ORDER BY opened_at, position_id"
        ).fetchall()
        estimates: dict[str, BlindEstimate] = {}
        erows = conn.execute(
            "SELECT position_id, estimate_json FROM _position_estimates"
        ).fetchall()
        for erow in erows:
            try:
                payload = json.loads(erow["estimate_json"])
                estimates[erow["position_id"]] = _estimate_from_dict(payload)
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ValueError("stored position estimate is corrupt") from exc
        positions: dict[str, PaperPosition] = {}
        for row in rows:
            try:
                opened = datetime.fromisoformat(row["opened_at"])
                position = PaperPosition(
                    position_id=row["position_id"],
                    market_id=row["market_id"],
                    side=row["side"],
                    contracts=float(row["contracts"]),
                    notional_usd=float(row["notional_usd"]),
                    entry_vwap=float(row["entry_vwap"]),
                    market_prob_at_entry=float(row["market_prob_at_entry"]),
                    fee_paid_usd=float(row["fee_paid_usd"]),
                    buffer_usd=float(row["buffer_usd"]),
                    intel_cost_usd=float(row["intel_cost_usd"]),
                    opened_at=opened,
                    cluster_id=row["cluster_id"],
                    blind_estimate_id=row["blind_estimate_id"],
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("stored position is corrupt") from exc
            if position.position_id not in estimates:
                raise ValueError("stored position missing linked estimate")
            if estimates[position.position_id].estimate_id != position.blind_estimate_id:
                raise ValueError("stored position estimate id mismatch")
            positions[position.position_id] = position
        self._positions = positions
        self._position_estimates = {
            pid: estimates[pid] for pid in positions
        }

    @property
    def open_positions(self) -> tuple[PaperPosition, ...]:
        with self._lock:
            return tuple(sorted(self._positions.values(), key=lambda p: p.position_id))

    @property
    def settlements(self) -> tuple[Settlement, ...]:
        with self._lock:
            return tuple(self._settlements)

    @property
    def markets(self) -> dict[str, MarketMeta]:
        with self._lock:
            return dict(self._markets)

    def blind_estimates_for(self, market_id: str) -> tuple[BlindEstimate, ...]:
        with self._lock:
            return tuple(self._blind.get(market_id, ()))

    # -- blind log persistence ----------------------------------------
    def _scan_and_verify(self) -> dict[str, Any]:
        markets: dict[str, MarketMeta] = {}
        blind: dict[str, list[BlindEstimate]] = {}
        tail = _GENESIS_PREV_HASH
        path = self._blind_log_path
        if not path.exists():
            return {"tail": tail, "markets": markets, "blind": blind}
        data = path.read_bytes()
        if not data:
            return {"tail": tail, "markets": markets, "blind": blind}
        if not data.endswith(b"\n"):
            raise ValueError("blind log does not end with a newline")
        lines = data[:-1].split(b"\n")
        expected_prev = _GENESIS_PREV_HASH
        for index, raw in enumerate(lines, start=1):
            if not raw.strip():
                raise ValueError(f"blind log line {index}: empty line")
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"blind log line {index}: not valid UTF-8") from exc
            try:
                entry = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"blind log line {index}: invalid JSON: {exc}") from exc
            if not isinstance(entry, dict):
                raise ValueError(f"blind log line {index}: JSON value is not an object")
            digest = entry.get("entry_hash")
            prev = entry.get("prev_hash")
            if not isinstance(digest, str) or len(digest) != 64:
                raise ValueError(f"blind log line {index}: bad entry_hash")
            if not isinstance(prev, str) or len(prev) != 64:
                raise ValueError(f"blind log line {index}: bad prev_hash")
            recomputed = _entry_hash(entry)
            if recomputed != digest:
                raise ValueError(f"blind log line {index}: entry_hash mismatch")
            if prev != expected_prev:
                raise ValueError(f"blind log line {index}: broken hash chain")
            if entry.get("entry_type") != "blind_estimate":
                raise ValueError(f"blind log line {index}: unexpected entry_type")
            try:
                market = _market_from_dict(entry["market"])
                estimate = _estimate_from_dict(entry["estimate"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"blind log line {index}: invalid payload: {exc}") from exc
            if estimate.market_id != market.market_id:
                raise ValueError(f"blind log line {index}: market mismatch")
            if estimate.odds_seen is not False:
                raise ValueError(f"blind log line {index}: odds_seen must be False")
            if market.market_id in markets and markets[market.market_id] != market:
                raise ValueError(f"blind log line {index}: mutated market metadata")
            markets[market.market_id] = market
            blind.setdefault(estimate.market_id, []).append(estimate)
            expected_prev = digest
        return {"tail": expected_prev, "markets": markets, "blind": blind}

    def _load_locked(self) -> None:
        state = self._scan_and_verify()
        self._tail_hash = state["tail"]
        self._markets = dict(state["markets"])
        self._blind = {k: list(v) for k, v in state["blind"].items()}
        # Reload durable open positions so a restart never wipes them.
        # _positions_conn is set before the first _load_locked call.
        if getattr(self, "_positions_conn", None) is not None:
            self._load_positions_locked()

    def verify_blind_log(self) -> bool:
        with self._lock:
            self._scan_and_verify()
            return True

    def reload(self) -> None:
        with self._lock:
            self._load_locked()

    # -- blind estimation ----------------------------------------------
    def estimate_blind(
        self,
        market: MarketMeta,
        *,
        probability: float,
        lower_bound: float,
        rationale: str,
        evidence_event_ids: Sequence[str],
        model_or_rule: str,
        prompt_hash: str | None = None,
        decided_at: datetime | None = None,
    ) -> BlindEstimate:
        if not isinstance(market, MarketMeta):
            raise ValueError("market must be a MarketMeta")
        if market.ambiguous_rules is True:
            raise ValueError("ambiguous resolution rules are refused")
        if not isinstance(market.resolution_rules, str) or not market.resolution_rules.strip():
            raise ValueError("resolution_rules must be non-empty")
        if decided_at is None:
            decided = datetime.now(timezone.utc)
        else:
            decided = ensure_utc(decided_at, "decided_at")
        evidence = _coerce_text_tuple(evidence_event_ids, "evidence_event_ids")

        with self._lock:
            # Re-verify the on-disk chain before appending (fail closed on
            # tampering that happened after init).
            self._load_locked()
            if market.market_id in self._markets and self._markets[market.market_id] != market:
                raise ValueError("mutated market metadata for existing market_id")

            # BlindEstimate ctor validates probability ordering and ranges.
            # Build estimate_id deterministically from content + tail.
            material = canonical_json(
                {
                    "market_id": market.market_id,
                    "decided_at": decided.isoformat(),
                    "probability": probability,
                    "lower_bound": lower_bound,
                    "evidence": list(evidence),
                    "model": model_or_rule,
                    "prev": self._tail_hash,
                    "count": sum(len(v) for v in self._blind.values()),
                }
            )
            estimate_id = hashlib.sha256(material.encode("utf-8")).hexdigest()
            estimate = BlindEstimate(
                estimate_id=estimate_id,
                market_id=market.market_id,
                decided_at=decided,
                probability=probability,
                lower_bound=lower_bound,
                rationale=rationale,
                evidence_event_ids=evidence,
                model_or_rule=model_or_rule,
                prompt_hash=prompt_hash,
                odds_seen=False,
            )

            payload = {
                "entry_type": "blind_estimate",
                "market": _market_to_dict(market),
                "estimate": _estimate_to_dict(estimate),
                "prev_hash": self._tail_hash,
            }
            digest = _entry_hash(payload)
            entry = dict(payload)
            entry["entry_hash"] = digest
            line = canonical_json(entry).encode("utf-8") + b"\n"
            with open(self._blind_log_path, "ab") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            self._tail_hash = digest
            self._markets[market.market_id] = market
            self._blind.setdefault(market.market_id, []).append(estimate)
            return estimate

    # -- booking --------------------------------------------------------
    def on_book(
        self,
        snapshot: BookSnapshot,
        *,
        now: datetime,
        equity_usd: float,
        requested_notional_usd: float,
        intel_cost_usd: float,
        fee_bps: float = 0.0,
        taker_fee_rate: float = 0.0,
        buffer_bps: float = 25.0,
        kelly_fraction: float = 0.25,
        caps: PositionCaps = PositionCaps(),
        venue_profile: str | None = None,
        kappa: float | None = None,
    ) -> list[PaperPosition]:
        if not isinstance(snapshot, BookSnapshot):
            raise ValueError("snapshot must be a BookSnapshot")
        now_utc = ensure_utc(now, "now")
        # In-process callers are trusted for types, but money inputs still
        # fail closed to no-trade rather than a fabricated fill.
        for name, value in (
            ("equity_usd", equity_usd),
            ("requested_notional_usd", requested_notional_usd),
            ("intel_cost_usd", intel_cost_usd),
        ):
            if isinstance(value, bool) or not isinstance(value, numbers.Real) or not math.isfinite(float(value)):
                return []
        equity = float(equity_usd)
        requested = float(requested_notional_usd)
        intel = float(intel_cost_usd)
        if equity <= 0.0 or requested <= 0.0 or intel < 0.0:
            return []
        if kappa is not None:
            if isinstance(kappa, bool) or not isinstance(kappa, numbers.Real):
                return []
            kappa_value = float(kappa)
            if not math.isfinite(kappa_value) or not 0.0 <= kappa_value <= 1.0:
                return []
        else:
            kappa_value = None
        if not isinstance(caps, PositionCaps):
            return []

        with self._lock:
            estimates = self._blind.get(snapshot.market_id, [])
            eligible = [
                e
                for e in estimates
                if e.odds_seen is False and e.decided_at < snapshot.received_at
            ]
            if not eligible:
                return []
            estimate = max(eligible, key=lambda e: e.decided_at)
            market = self._markets.get(snapshot.market_id)
            if market is None:
                return []
            if now_utc < snapshot.received_at:
                return []
            if not snapshot.asks:
                return []
            best_ask = min(p for p, _ in snapshot.asks)
            effective_prob = estimate.probability
            effective_lower = estimate.lower_bound
            if kappa_value is not None:
                half_width = estimate.probability - estimate.lower_bound
                if snapshot.bids:
                    best_bid_ref = max(p for p, _ in snapshot.bids)
                    p_mkt = (best_ask + best_bid_ref) / 2.0
                else:
                    p_mkt = best_ask
                p_mkt = min(1.0, max(0.0, p_mkt))
                effective_prob = min(
                    1.0, max(0.0, p_mkt + kappa_value * (estimate.probability - p_mkt))
                )
                effective_lower = min(
                    effective_prob, max(0.0, effective_prob - half_width)
                )
            if effective_lower > best_ask:
                side: Literal["YES", "NO"] = "YES"
                p_lower = effective_lower
                side_market_prob = best_ask
            else:
                side = "NO"
                if not snapshot.bids:
                    return []
                best_bid = max(p for p, _ in snapshot.bids)
                half_width = effective_prob - effective_lower
                yes_upper = min(1.0, effective_prob + half_width)
                p_lower = max(0.0, 1.0 - yes_upper)
                side_market_prob = 1.0 - best_bid
                if not 0.0 <= side_market_prob <= 1.0:
                    return []

            # Never allow mixed YES + NO open positions on one market.
            for _open in self._positions.values():
                if _open.market_id == snapshot.market_id and _open.side != side:
                    return []

            cluster_id = market.cluster_id
            market_exposure = (
                math.fsum(p.notional_usd for p in self._positions.values() if p.market_id == snapshot.market_id)
                / equity
            )
            cluster_exposure = (
                math.fsum(p.notional_usd for p in self._positions.values() if p.cluster_id == cluster_id)
                / equity
            )

            try:
                cost_kwargs: dict[str, Any] = {
                    "side": side,
                    "notional_usd": requested,
                    "fee_bps": fee_bps,
                    "taker_fee_rate": taker_fee_rate,
                    "buffer_bps": buffer_bps,
                    "intel_cost_usd": intel,
                    "max_depth_pct": caps.max_depth_pct,
                    "min_contracts": caps.min_contracts,
                }
                if venue_profile is not None:
                    cost_kwargs["venue_profile"] = venue_profile
                    cost_kwargs["category"] = market.category
                cost = depth_walked_cost(snapshot, **cost_kwargs)  # type: ignore[arg-type]
            except (InsufficientDepth, ValueError):
                return []

            auth = authorize_trade(
                p_lower=p_lower,
                payoff=1.0,
                cost_per_contract=cost.all_in_cost_per_contract,
                required_margin=0.0,
                intel_cost_usd=intel,
                contracts=cost.contracts,
                equity_usd=equity,
                kelly_fraction=kelly_fraction,
                caps=caps,
                existing_cluster_exposure_pct=cluster_exposure,
                existing_market_exposure_pct=market_exposure,
            )
            if not auth.authorized:
                return []

            ratio = (auth.contracts / cost.contracts) if cost.contracts > 0.0 else 0.0
            fee_paid = cost.venue_fee_usd * ratio
            buffer_paid = cost.execution_buffer_usd * ratio
            notional = auth.contracts * cost.vwap
            count = len(self._positions) + len(self._settlements)
            material = canonical_json(
                {
                    "market_id": snapshot.market_id,
                    "side": side,
                    "received_at": snapshot.received_at.isoformat(),
                    "now": now_utc.isoformat(),
                    "contracts": auth.contracts,
                    "estimate": estimate.estimate_id,
                    "count": count,
                }
            )
            position_id = hashlib.sha256(material.encode("utf-8")).hexdigest()
            if position_id in self._positions:
                return []
            position = PaperPosition(
                position_id=position_id,
                market_id=snapshot.market_id,
                side=side,
                contracts=auth.contracts,
                notional_usd=notional,
                entry_vwap=cost.vwap,
                market_prob_at_entry=side_market_prob,
                fee_paid_usd=fee_paid,
                buffer_usd=buffer_paid,
                intel_cost_usd=intel,
                opened_at=now_utc,
                cluster_id=cluster_id,
                blind_estimate_id=estimate.estimate_id,
            )
            self._persist_position_locked(position, estimate)
            self._positions[position_id] = position
            self._position_estimates[position_id] = estimate
            return [position]

    # -- resolution -----------------------------------------------------
    def on_resolution(
        self, market_id: str, outcome: int | None, *, resolved_at: datetime
    ) -> list[ContractScore]:
        if not isinstance(market_id, str) or not market_id.strip():
            raise ValueError("market_id must be a non-empty string")
        if outcome is not None:
            if isinstance(outcome, bool) or outcome not in (0, 1):
                raise ValueError("outcome must be None, 0 or 1")
        resolved = ensure_utc(resolved_at, "resolved_at")
        if outcome is None:
            return []
        y = int(outcome)
        with self._lock:
            open_here = [
                p for p in self._positions.values() if p.market_id == market_id
            ]
            if not open_here:
                return []
            if len({p.side for p in open_here}) != 1:
                raise ValueError("mixed-side positions on same market cannot be merged")
            # Aggregate all fills for this market into ONE score: the ledger
            # PK is (market_id, score_version), so one ContractScore per
            # resolved market_id is mandatory even with multiple fills.
            open_here.sort(key=lambda p: (p.opened_at, p.position_id))
            settled_ids = [p.position_id for p in open_here]
            earliest = open_here[0]
            estimate = self._position_estimates.get(earliest.position_id)
            if estimate is None:
                # Fall back to the latest blind for the market.
                candidates = self._blind.get(market_id, [])
                if not candidates:
                    raise ValueError("blind estimate missing for open position")
                estimate = max(candidates, key=lambda e: e.decided_at)
            model_prob = estimate.probability
            if earliest.side == "YES":
                market_prob = earliest.market_prob_at_entry
            else:
                market_prob = 1.0 - earliest.market_prob_at_entry
            if len(open_here) == 1:
                total_contracts = earliest.contracts
                weighted_vwap = earliest.entry_vwap
                total_fees = earliest.fee_paid_usd + earliest.buffer_usd
                total_intel = earliest.intel_cost_usd
            else:
                total_contracts = math.fsum(p.contracts for p in open_here)
                if total_contracts <= 0.0:
                    raise ValueError("open positions have non-positive contracts")
                weighted_vwap = (
                    math.fsum(p.contracts * p.entry_vwap for p in open_here)
                    / total_contracts
                )
                total_fees = math.fsum(
                    p.fee_paid_usd + p.buffer_usd for p in open_here
                )
                total_intel = math.fsum(p.intel_cost_usd for p in open_here)
            score = score_contract(
                market_id=market_id,
                model_prob=model_prob,
                market_prob_at_entry=market_prob,
                outcome=y,
                contracts=total_contracts,
                entry_vwap=weighted_vwap,
                fees=total_fees,
                intel_cost=total_intel,
                resolved_at=resolved,
                side=earliest.side,
                score_version=SCORE_VERSION,
            )
            self._scoring_ledger.insert(score)
            scores = [score]
            for position in open_here:
                self._delete_position_locked(position.position_id)
                del self._positions[position.position_id]
                self._position_estimates.pop(position.position_id, None)
            self._settlements.append(
                Settlement(
                    market_id=market_id,
                    outcome=y,
                    resolved_at=resolved,
                    position_ids=tuple(settled_ids),
                    score_version=SCORE_VERSION,
                )
            )
            return scores

    def close(self) -> None:
        with self._lock:
            if not self._positions_closed:
                self._positions_closed = True
                conn = getattr(self, "_positions_conn", None)
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    self._positions_conn = None
            if self._own_ledger:
                self._scoring_ledger.close()

    def __enter__(self) -> "PolymarketPaperEngine":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()


__all__ = [
    "OFFENSIVE_ARB_CAPS",
    "OFFENSIVE_CLUSTER_CAPS",
    "OFFENSIVE_FORECAST_CAPS",
    "OFFENSIVE_POSITION_CAPS",
    "OFFENSIVE_STRUCTURAL_CAPS",
    "POLYMARKET_ALLOWED_HOSTS",
    "POLYMARKET_ALLOWED_READ_PATHS",
    "POLYMARKET_DEFAULT_VENUE_PROFILE",
    "POLYMARKET_FORBIDDEN_SEGMENTS",
    "POLYMARKET_GLOBAL_CATEGORY_RATES",
    "POLYMARKET_PAPER_VERSION",
    "POLYMARKET_US_TAKER_RATE",
    "POLYMARKET_VENUE_PROFILE_ENV",
    "POLYMARKET_VENUE_PROFILES",
    "BlindEstimate",
    "ExecutionCost",
    "MakerFillResult",
    "MarketMeta",
    "PaperPosition",
    "PolymarketPaperEngine",
    "PositionCaps",
    "Settlement",
    "TradeAuthorization",
    "VenueFeeProfile",
    "authorize_trade",
    "compute_polymarket_maker_fee_usd",
    "compute_polymarket_taker_fee_usd",
    "compute_venue_taker_fee_usd",
    "depth_walked_cost",
    "get_venue_fee_profile",
    "offensive_position_caps",
    "parse_gamma_market_resolution",
    "poll_resolved_polymarket_positions",
    "polymarket_fee_rate_for_category",
    "polymarket_taker_rate_for_category",
    "resolve_pm_category_taker_rate",
    "resolve_venue_profile",
    "simulate_maker_fill",
    "validate_polymarket_url",
]
