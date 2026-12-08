"""Alpaca concentrated catalyst engine (SPEC-W7-04, FBOT-03/04/13).

Deterministic, offline, fail-closed scanners for the three high-conviction
catalyst families used by the offensive Alpaca sleeve:

* **S1** -- Form 4 insider purchase clusters (>= 2 officers/directors, open
  market ``P`` only, non-10b5-1, >= $100k aggregate, no distress 8-K, price
  trend confirmation above SMA(20)).
* **S2** -- Post-earnings announcement drift (8-K Item 2.02 within 24h,
  abnormal gap >= +4%, RVOL >= 2.0x, System 1 ``catalyst_direction`` bullish
  with p >= 0.65, opening stabilization, fractional ``day`` limit entry at
  ask + 5 bps).
* **S3** -- Material asymmetric 8-K (Items 1.01/2.01/5.02, signed DeepSeek
  ``DigestBrief`` relevance >= 0.75 / direction +1, System 1
  ``catalyst_authenticity == authentic``).

Every function enforces point-in-time discipline: timestamps must be
timezone-aware and ``available_at <= decision_time``.  Future, naive or
unparseable timestamps are excluded -- never coerced to UTC and never priced.
The module performs no network I/O and imports no broker/LLM client.
"""

from __future__ import annotations

import math
import re
import numbers
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

__all__ = [
    "CATALYST_MAX_SPREAD_BPS",
    "CATALYST_MARKET_CAP_MAX_USD",
    "CATALYST_MARKET_CAP_MIN_USD",
    "CATALYST_MIN_ADV_USD",
    "CATALYST_MIN_PRICE",
    "CATALYST_PREFERRED_ADV_USD",
    "HARD_BANNED_CATALYST_SYMBOLS",
    "INVERSE_ETF_BAN",
    "CatalystCandidate",
    "CatalystDataError",
    "CatalystEntryOrder",
    "CatalystExitDecision",
    "CatalystScanner",
    "CatalystUniverseFilter",
    "CatalystUniverseResult",
    "build_pead_entry_order",
    "evaluate_catalyst_exit",
    "passes_catalyst_universe",
    "scan_form4_cluster",
    "scan_material_8k_catalyst",
    "scan_pead_catalyst",
]

CATALYST_MARKET_CAP_MIN_USD = 300_000_000.0
CATALYST_MARKET_CAP_MAX_USD = 5_000_000_000_000.0
CATALYST_MIN_PRICE = 5.0
CATALYST_MIN_ADV_USD = 2_000_000.0
CATALYST_PREFERRED_ADV_USD = 5_000_000.0
CATALYST_MAX_SPREAD_BPS = 25.0

HARD_BANNED_CATALYST_SYMBOLS: frozenset[str] = frozenset(
    {"TLT", "IEF", "LQD", "HYG"}
)

# Explicit inverse/short ETF ban list from SPEC-W7-04.  Name/asset-class
# markers below catch additional inverse products while this set pins the
# names the spec calls out.
INVERSE_ETF_BAN: frozenset[str] = frozenset(
    {
        "PSQ",
        "SH",
        "DOG",
        "RWM",
        "SETH",
        "BITI",
        "SARK",
        "SQQQ",
        "SPXU",
        "SDOW",
        "QID",
        "SDS",
        "TZA",
        "SOXS",
        "UVXY",
        "VXX",
        "SPXS",
    }
)

_INVERSE_NAME_RE = re.compile(
    r"(?:\binverse\b|\bultra\s*short\b|\bshort\s+(?:s&p|qqq|dow|russell|"
    r"nasdaq|bitcoin|ether)\b|\bbear\b|-1x\b)",
    re.IGNORECASE,
)
_OFFICER_DIRECTOR_RE = re.compile(
    r"\b(?:officer|director|ceo|cfo|coo|cto|president|chair(?:man|woman)?|"
    r"chief|evp|svp|vp|board|executive)\b",
    re.IGNORECASE,
)
_DISTRESS_8K_ITEMS: frozenset[str] = frozenset({"1.03", "3.01", "4.02"})
_PEAD_ITEM = "2.02"
_MATERIAL_8K_ITEMS: frozenset[str] = frozenset({"1.01", "2.01", "5.02"})

_UNSET = object()
_EPS = 1e-12


class CatalystDataError(ValueError):
    """Raised when catalyst evidence is missing, malformed or not PIT-safe."""


def _get(obj: object, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _finite_number(
    value: object,
    name: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> float:
    """Strict finite-real coercion; bools, strings and NaN/inf are rejected."""
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise CatalystDataError(f"{name} must be a finite number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise CatalystDataError(f"{name} must be finite, got {value!r}")
    if positive and number <= 0.0:
        raise CatalystDataError(f"{name} must be > 0, got {value!r}")
    if nonnegative and number < 0.0:
        raise CatalystDataError(f"{name} must be >= 0, got {value!r}")
    return number


def _optional_finite(value: object) -> float | None:
    """Return a finite float or ``None`` (never raises for bad optionals)."""
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _utc(value: object, name: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise CatalystDataError(f"{name} must be a timezone-aware timestamp")
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise CatalystDataError(
                f"{name} is not parseable as ISO-8601: {value!r}"
            ) from exc
    else:
        raise CatalystDataError(
            f"{name} must be a timezone-aware datetime or ISO-8601 string, "
            f"got {type(value).__name__}"
        )
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CatalystDataError(f"{name} must be timezone-aware (naive rejected)")
    return parsed.astimezone(timezone.utc)


def _as_date(value: object, name: str) -> date:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise CatalystDataError(f"{name} datetime must be timezone-aware")
        return value.astimezone(timezone.utc).date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise CatalystDataError(f"{name} must be a date")
        try:
            if "T" in text or " " in text:
                parsed = datetime.fromisoformat(
                    text[:-1] + "+00:00" if text.endswith("Z") else text
                )
                if parsed.tzinfo is None or parsed.utcoffset() is None:
                    raise CatalystDataError(f"{name} datetime must be timezone-aware")
                return parsed.astimezone(timezone.utc).date()
            return date.fromisoformat(text[:10])
        except ValueError as exc:
            raise CatalystDataError(f"{name} is not a valid ISO date: {value!r}") from exc
    raise CatalystDataError(f"{name} must be a date or ISO date string, got {value!r}")


def _shift_business_days(day: date, count: int) -> date:
    remaining = int(count)
    cursor = day
    while remaining > 0:
        cursor -= timedelta(days=1)
        if cursor.weekday() < 5:
            remaining -= 1
    return cursor


def _window_start(
    decision_time: datetime,
    lookback_trading_days: int,
    trading_sessions: Sequence[date] | None = None,
) -> date:
    decision_date = decision_time.date()
    if trading_sessions is None:
        return _shift_business_days(decision_date, lookback_trading_days)
    normalized_sessions: set[date] = set()
    for session in trading_sessions:
        if isinstance(session, datetime):
            if session.tzinfo is None or session.utcoffset() is None:
                raise CatalystDataError(
                    "trading_sessions datetimes must be timezone-aware"
                )
            session = session.astimezone(timezone.utc).date()
        if isinstance(session, date) and session <= decision_date:
            normalized_sessions.add(session)
    sessions = sorted(normalized_sessions)
    if not sessions:
        raise CatalystDataError("trading_sessions contains no sessions <= decision_time")
    return sessions[-lookback_trading_days] if len(sessions) >= lookback_trading_days else sessions[0]


def _records(value: object) -> tuple[object, ...]:
    """Normalize a single mapping/object or an iterable of records."""
    if value is None:
        return ()
    if isinstance(value, Mapping):
        return (value,)
    if isinstance(value, (str, bytes)):
        raise CatalystDataError("record collections must contain mappings/objects")
    try:
        return tuple(value)  # type: ignore[arg-type]
    except TypeError as exc:
        raise CatalystDataError("record collections must be iterable") from exc


def _items(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(
            str(item).strip()
            for item in value
            if item is not None and str(item).strip()
        )
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    if isinstance(value, bool):
        return ()
    return (str(value).strip(),) if str(value).strip() else ()


def _filing_items(filing: object) -> tuple[str, ...]:
    for name in (
        "items",
        "item",
        "8k_items",
        "material_items",
        "material_8k_items",
        "eight_k_items",
        "item_codes",
    ):
        value = _get(filing, name, default=_UNSET)
        if value is not _UNSET and value is not None:
            return _items(value)
    return ()


def _filing_available(filing: object) -> datetime:
    for name in (
        "available_at",
        "acceptance_datetime",
        "acceptanceDateTime",
        "accepted_at",
        "filed_at",
    ):
        value = _get(filing, name, default=_UNSET)
        if value is not _UNSET and value is not None:
            return _utc(value, f"8-K {name}")
    raise CatalystDataError(
        "8-K filing is missing a timezone-aware available_at/acceptanceDateTime"
    )


def _verdict_parts(verdict: object) -> tuple[str | None, str, float | None]:
    """Return ``(rubric_id, decision, probability)`` from a structured verdict."""
    if verdict is None:
        raise CatalystDataError("System 1 verdict is required")
    rubric_id = _get(verdict, "rubric_id", default=None)
    if rubric_id is not None and not isinstance(rubric_id, str):
        raise CatalystDataError("System 1 rubric_id must be a string")
    decision = _get(verdict, "decision", default=None)
    if not isinstance(decision, str) or not decision.strip():
        raise CatalystDataError("System 1 verdict is missing a decision")
    decision = decision.strip()

    probability: float | None = None
    for name in ("p_best", "probability", "p", "confidence"):
        value = _get(verdict, name, default=_UNSET)
        if value is not _UNSET and value is not None:
            probability = _finite_number(value, f"System 1 {name}")
            break
    if probability is None:
        probabilities = _get(
            verdict, "probabilities", "choice_probabilities", default=None
        )
        if isinstance(probabilities, Mapping):
            value = probabilities.get(decision)
            if value is not None:
                probability = _finite_number(
                    value, f"System 1 probability[{decision!r}]"
                )
    if probability is not None and not 0.0 <= probability <= 1.0:
        raise CatalystDataError(
            f"System 1 probability must be within [0, 1], got {probability!r}"
        )
    return rubric_id, decision, probability


def _require_verdict(
    verdict: object,
    *,
    rubric_id: str,
    decision: str,
    min_probability: float | None = None,
) -> float | None:
    actual_rubric, actual_decision, probability = _verdict_parts(verdict)
    if actual_rubric is not None and actual_rubric != rubric_id:
        raise CatalystDataError(
            f"System 1 rubric must be {rubric_id!r}, got {actual_rubric!r}"
        )
    if actual_decision != decision:
        raise CatalystDataError(
            f"System 1 {rubric_id} decision must be {decision!r}, "
            f"got {actual_decision!r}"
        )
    if min_probability is not None:
        if probability is None:
            raise CatalystDataError(
                f"System 1 {rubric_id} verdict is missing a probability"
            )
        if probability < min_probability:
            raise CatalystDataError(
                f"System 1 {rubric_id} probability {probability!r} "
                f"< {min_probability!r}"
            )
    return probability


# ---------------------------------------------------------------------------
# Universe filter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CatalystUniverseResult:
    """Deterministic universe-screen outcome (reasons are audit evidence)."""

    symbol: str | None
    passed: bool
    preferred_adv_met: bool
    reasons: tuple[str, ...] = ()
    market_cap_usd: float | None = None
    price: float | None = None
    adv_usd: float | None = None
    quoted_spread_bps: float | None = None


@dataclass(frozen=True)
class CatalystUniverseFilter:
    """Small/mid-cap liquid-equity universe screen for catalyst trading."""

    min_market_cap_usd: float = CATALYST_MARKET_CAP_MIN_USD
    max_market_cap_usd: float | None = CATALYST_MARKET_CAP_MAX_USD
    min_price: float = CATALYST_MIN_PRICE
    min_adv_usd: float = CATALYST_MIN_ADV_USD
    preferred_adv_usd: float = CATALYST_PREFERRED_ADV_USD
    max_spread_bps: float = CATALYST_MAX_SPREAD_BPS
    banned_symbols: frozenset[str] = HARD_BANNED_CATALYST_SYMBOLS
    inverse_symbols: frozenset[str] = INVERSE_ETF_BAN

    def __post_init__(self) -> None:
        for name in (
            "min_market_cap_usd",
            "min_price",
            "min_adv_usd",
            "preferred_adv_usd",
            "max_spread_bps",
        ):
            value = _finite_number(getattr(self, name), name, nonnegative=True)
            if name in ("min_price", "min_market_cap_usd") and value <= 0.0:
                raise CatalystDataError(f"{name} must be > 0")
        if self.max_market_cap_usd is not None:
            upper = _finite_number(self.max_market_cap_usd, "max_market_cap_usd", nonnegative=True)
            if upper <= 0.0:
                raise CatalystDataError("max_market_cap_usd must be > 0")
            if self.min_market_cap_usd > upper:
                raise CatalystDataError("min_market_cap_usd must be <= max_market_cap_usd")
        if self.min_adv_usd > self.preferred_adv_usd:
            raise CatalystDataError("min_adv_usd must be <= preferred_adv_usd")
        for name in ("banned_symbols", "inverse_symbols"):
            value = getattr(self, name)
            if isinstance(value, (str, bytes)):
                raise CatalystDataError(f"{name} must be an iterable of tickers")
            try:
                normalized = frozenset(
                    str(ticker).strip().upper()
                    for ticker in value
                    if str(ticker).strip()
                )
            except TypeError as exc:
                raise CatalystDataError(
                    f"{name} must be an iterable of ticker strings"
                ) from exc
            object.__setattr__(self, name, normalized)

    def evaluate(
        self,
        snapshot: object | None = None,
        *,
        symbol: object = _UNSET,
        market_cap_usd: object = _UNSET,
        price: object = _UNSET,
        adv_usd: object = _UNSET,
        quoted_spread_bps: object = _UNSET,
        asset_class: object = _UNSET,
        name: object = _UNSET,
        is_inverse_etf: object = _UNSET,
    ) -> CatalystUniverseResult:
        reasons: list[str] = []

        def _read(
            keyword: object,
            field_name: str,
            aliases: tuple[str, ...] = (),
        ) -> object:
            if keyword is not _UNSET:
                return keyword
            if snapshot is not None:
                for alias in (field_name, *aliases):
                    value = _get(snapshot, alias, default=_UNSET)
                    if value is not _UNSET:
                        return value
            return _UNSET

        raw_symbol = _read(symbol, "symbol", ("ticker", "sym"))
        if not isinstance(raw_symbol, str) or not raw_symbol.strip():
            return CatalystUniverseResult(
                symbol=None,
                passed=False,
                preferred_adv_met=False,
                reasons=("invalid_symbol",),
            )
        ticker = raw_symbol.strip().upper()

        def _screen_number(keyword: object, field_name: str, aliases: tuple[str, ...]) -> float | None:
            raw = _read(keyword, field_name, aliases)
            if raw is _UNSET or raw is None:
                reasons.append(f"missing_{field_name}")
                return None
            try:
                return _finite_number(raw, field_name)
            except CatalystDataError:
                reasons.append(f"invalid_{field_name}")
                return None

        market_cap = _screen_number(
            market_cap_usd, "market_cap_usd", ("market_cap", "mcap_usd")
        )
        price_value = _screen_number(price, "price", ("last_price", "close"))
        adv = _screen_number(adv_usd, "adv_usd", ("adv", "avg_dollar_volume_usd"))
        spread = _screen_number(
            quoted_spread_bps, "quoted_spread_bps", ("spread_bps",)
        )
        preferred = bool(adv is not None and adv >= self.preferred_adv_usd)

        if ticker in self.banned_symbols:
            reasons.append("hard_banned_symbol")
        if ticker in self.inverse_symbols:
            reasons.append("inverse_etf_banned")
        inverse_flag = _read(is_inverse_etf, "is_inverse_etf", ("inverse_etf",))
        if inverse_flag is not _UNSET and inverse_flag is not None:
            if not isinstance(inverse_flag, bool):
                reasons.append("invalid_is_inverse_etf")
            elif inverse_flag:
                reasons.append("inverse_etf_banned")
        raw_class = _read(asset_class, "asset_class", ("asset_type",))
        class_text = (
            raw_class.strip().casefold()
            if isinstance(raw_class, str) and raw_class.strip()
            else None
        )
        if raw_class is not _UNSET and raw_class is not None and class_text is None:
            reasons.append("invalid_asset_class")
        if class_text is not None and (
            "inverse" in class_text or "short" in class_text
        ):
            reasons.append("inverse_etf_banned")
        raw_name = _read(name, "name", ("company_name", "asset_name"))
        name_text = raw_name.strip() if isinstance(raw_name, str) else ""
        name_lower = name_text.casefold()
        if (
            name_text
            and _INVERSE_NAME_RE.search(name_text)
            and (
                class_text in {"etf", "fund"}
                or ticker in self.inverse_symbols
                or "etf" in name_lower
                or "fund" in name_lower
            )
        ):
            reasons.append("inverse_etf_name_marker")

        if market_cap is not None:
            above_min = market_cap >= self.min_market_cap_usd
            below_max = self.max_market_cap_usd is None or market_cap <= self.max_market_cap_usd
            if not (above_min and below_max):
                reasons.append("market_cap_out_of_band")
        if price_value is not None and price_value < self.min_price:
            reasons.append("price_below_floor")
        if adv is not None and adv < self.min_adv_usd:
            reasons.append("adv_below_floor")
        if spread is not None and (
            spread < 0.0 or spread > self.max_spread_bps
        ):
            reasons.append("spread_above_ceiling")

        return CatalystUniverseResult(
            symbol=ticker,
            passed=not reasons,
            preferred_adv_met=preferred,
            reasons=tuple(reasons),
            market_cap_usd=market_cap,
            price=price_value,
            adv_usd=adv,
            quoted_spread_bps=spread,
        )

    def passes(
        self,
        snapshot: object | None = None,
        *,
        symbol: object = _UNSET,
        market_cap_usd: object = _UNSET,
        price: object = _UNSET,
        adv_usd: object = _UNSET,
        quoted_spread_bps: object = _UNSET,
        asset_class: object = _UNSET,
        name: object = _UNSET,
        is_inverse_etf: object = _UNSET,
    ) -> bool:
        return self.evaluate(
            snapshot,
            symbol=symbol,
            market_cap_usd=market_cap_usd,
            price=price,
            adv_usd=adv_usd,
            quoted_spread_bps=quoted_spread_bps,
            asset_class=asset_class,
            name=name,
            is_inverse_etf=is_inverse_etf,
        ).passed

    def __call__(self, snapshot: object | None = None, **kwargs: object) -> bool:
        return self.passes(snapshot, **kwargs)


def passes_catalyst_universe(
    snapshot: object | None = None,
    *,
    symbol: object = _UNSET,
    market_cap_usd: object = _UNSET,
    price: object = _UNSET,
    adv_usd: object = _UNSET,
    quoted_spread_bps: object = _UNSET,
    asset_class: object = _UNSET,
    name: object = _UNSET,
    is_inverse_etf: object = _UNSET,
) -> bool:
    """Boolean convenience wrapper around :class:`CatalystUniverseFilter`."""
    return CatalystUniverseFilter().passes(
        snapshot,
        symbol=symbol,
        market_cap_usd=market_cap_usd,
        price=price,
        adv_usd=adv_usd,
        quoted_spread_bps=quoted_spread_bps,
        asset_class=asset_class,
        name=name,
        is_inverse_etf=is_inverse_etf,
    )


# ---------------------------------------------------------------------------
# Candidate / order / exit models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CatalystCandidate:
    """One PIT-safe catalyst entry candidate."""

    symbol: str
    catalyst_type: Literal["form4_cluster", "pead", "material_8k"]
    decision_time: datetime
    available_at: datetime
    hold_days_min: int
    hold_days_max: int
    trailing_stop_atr_mult: float
    score: float
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise CatalystDataError("candidate symbol must be a non-empty string")
        if self.catalyst_type not in ("form4_cluster", "pead", "material_8k"):
            raise CatalystDataError(
                f"unsupported catalyst_type {self.catalyst_type!r}"
            )
        decision = _utc(self.decision_time, "decision_time")
        available = _utc(self.available_at, "available_at")
        if available > decision:
            raise CatalystDataError(
                "candidate available_at must be <= decision_time (PIT violation)"
            )
        for name in ("hold_days_min", "hold_days_max"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise CatalystDataError(f"{name} must be a positive int")
        if self.hold_days_min > self.hold_days_max:
            raise CatalystDataError("hold_days_min must be <= hold_days_max")
        _finite_number(
            self.trailing_stop_atr_mult, "trailing_stop_atr_mult", positive=True
        )
        _finite_number(self.score, "score")
        if not isinstance(self.metadata, Mapping):
            raise CatalystDataError("candidate metadata must be a mapping")
        object.__setattr__(self, "symbol", self.symbol.strip().upper())
        object.__setattr__(self, "decision_time", decision)
        object.__setattr__(self, "available_at", available)
        object.__setattr__(self, "metadata", dict(self.metadata))

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "catalyst_type": self.catalyst_type,
            "decision_time": self.decision_time.isoformat(),
            "available_at": self.available_at.isoformat(),
            "hold_days_min": self.hold_days_min,
            "hold_days_max": self.hold_days_max,
            "trailing_stop_atr_mult": self.trailing_stop_atr_mult,
            "score": self.score,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CatalystEntryOrder:
    """Marketable limit entry intent (fractional/whole shares, day TIF)."""

    symbol: str
    qty: float
    limit_price: float
    side: Literal["buy"] = "buy"
    order_type: Literal["limit"] = "limit"
    time_in_force: Literal["day"] = "day"
    reduce_only: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise CatalystDataError("order symbol must be a non-empty string")
        _finite_number(self.qty, "qty", positive=True)
        _finite_number(self.limit_price, "limit_price", positive=True)
        if self.order_type != "limit" or self.time_in_force != "day":
            raise CatalystDataError("catalyst entries must be day limit orders")
        if self.reduce_only is not False:
            raise CatalystDataError("catalyst entry orders must not be reduce_only")
        object.__setattr__(self, "symbol", self.symbol.strip().upper())

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "qty": float(self.qty),
            "side": self.side,
            "order_type": self.order_type,
            "time_in_force": self.time_in_force,
            "limit_price": float(self.limit_price),
            "reduce_only": False,
        }


@dataclass(frozen=True)
class CatalystExitDecision:
    """Position-level exit verdict; exits are always ``reduce_only=True``."""

    symbol: str | None
    should_exit: bool
    reduce_only: bool
    reasons: tuple[str, ...] = ()

    @property
    def exit_reason(self) -> str | None:
        return self.reasons[0] if self.reasons else None

    @property
    def is_exit(self) -> bool:
        return self.should_exit


#: Backwards-friendly alias used by callers that prefer the shorter name.
CatalystExit = CatalystExitDecision


# ---------------------------------------------------------------------------
# S1 -- Form 4 insider cluster
# ---------------------------------------------------------------------------


def _purchase_officer_or_director(record: object) -> bool:
    flag = _get(record, "is_officer_or_director", default=_UNSET)
    if flag is True:
        return True
    if flag is not _UNSET and flag is not None and not isinstance(flag, bool):
        return False
    role = _get(
        record,
        "role",
        "relationship",
        "officer_title",
        "insider_role",
        "title",
        default=None,
    )
    if isinstance(role, str) and _OFFICER_DIRECTOR_RE.search(role):
        return True
    officer = _get(record, "is_officer", default=_UNSET)
    director = _get(record, "is_director", default=_UNSET)
    return officer is True or director is True


def _purchase_is_non_10b5_1(record: object) -> bool:
    values: list[bool] = []
    for name in ("is_10b5_1", "is_10b5_1_plan", "is_rule_10b5_1"):
        value = _get(record, name, default=_UNSET)
        if value is _UNSET or value is None:
            continue
        if not isinstance(value, bool):
            return False
        values.append(value)
    return bool(values) and all(value is False for value in values)


def _purchase_insider_key(record: object) -> str | None:
    cik = _get(record, "insider_cik", "reporting_owner_cik", default=None)
    if isinstance(cik, (int, str)) and not isinstance(cik, bool):
        text = str(cik).strip()
        if text and text.isdigit():
            return f"cik:{text.zfill(10)}"
    name = _get(
        record,
        "insider_name",
        "reporting_owner",
        "owner_name",
        "name",
        default=None,
    )
    if isinstance(name, str) and name.strip():
        return f"name:{name.strip().casefold()}"
    return None


def _purchase_notional(record: object) -> float | None:
    for name in (
        "aggregate_usd",
        "total_usd",
        "notional_usd",
        "transaction_value_usd",
        "value_usd",
    ):
        value = _get(record, name, default=_UNSET)
        if value is _UNSET or value is None:
            continue
        number = _optional_finite(value)
        return number if number is not None and number > 0.0 else None
    shares = _optional_finite(
        _get(record, "shares", "quantity", "securities_transacted", default=None)
    )
    price = _optional_finite(
        _get(
            record,
            "price_per_share",
            "price",
            "transaction_price",
            default=None,
        )
    )
    if shares is None or price is None or shares <= 0.0 or price <= 0.0:
        return None
    return shares * price


def _purchase_date(record: object) -> date:
    for name in ("transaction_date", "transactionDate", "trade_date"):
        value = _get(record, name, default=_UNSET)
        if value is not _UNSET and value is not None:
            return _as_date(value, f"Form 4 {name}")
    raise CatalystDataError("Form 4 purchase is missing transaction_date")


def _purchase_available(record: object) -> datetime:
    for name in (
        "available_at",
        "acceptance_time",
        "acceptance_datetime",
        "acceptanceDateTime",
        "accepted_at",
        "filed_at",
    ):
        value = _get(record, name, default=_UNSET)
        if value is not _UNSET and value is not None:
            return _utc(value, f"Form 4 {name}")
    raise CatalystDataError("Form 4 purchase is missing a timezone-aware available_at")


def _is_open_market_purchase(record: object) -> bool:
    code = _get(record, "transaction_code", "transactionCode", "code", default=None)
    if not isinstance(code, str) or code.strip() != "P":
        return False
    if _get(record, "is_derivative", "derivative", default=False) is True:
        return False
    return True


def _distress_filing_seen(
    filings: Iterable[object],
    *,
    decision_time: datetime,
    window_start: date,
) -> bool:
    for filing in _records(filings):
        try:
            available = _filing_available(filing)
        except CatalystDataError:
            continue
        if available > decision_time or available.date() < window_start:
            continue
        if set(_filing_items(filing)) & _DISTRESS_8K_ITEMS:
            return True
    return False


def scan_form4_cluster(
    *,
    symbol: str,
    decision_time: datetime,
    purchases: Iterable[object],
    filings: Iterable[object] = (),
    close: object,
    sma_20: object,
    market_cap_usd: object,
    lookback_trading_days: int = 14,
    min_insiders: int = 2,
    min_total_buy_usd: float = 100_000.0,
    trading_sessions: Sequence[date] | None = None,
) -> CatalystCandidate | None:
    """S1 Form 4 insider-cluster scanner (fail-closed; ``None`` = no signal)."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise CatalystDataError("symbol must be a non-empty string")
    decision = _utc(decision_time, "decision_time")
    if isinstance(lookback_trading_days, bool) or not isinstance(
        lookback_trading_days, int
    ):
        raise CatalystDataError("lookback_trading_days must be an int")
    if not 10 <= lookback_trading_days <= 14:
        raise CatalystDataError(
            "lookback_trading_days must be within the 10-14 trading-day "
            f"cluster window, got {lookback_trading_days}"
        )
    if isinstance(min_insiders, bool) or not isinstance(min_insiders, int):
        raise CatalystDataError("min_insiders must be an int")
    if min_insiders < 2:
        raise CatalystDataError("min_insiders must be >= 2")
    floor_usd = _finite_number(min_total_buy_usd, "min_total_buy_usd", positive=True)
    trend_close = _finite_number(close, "close", positive=True)
    trend_sma = _finite_number(sma_20, "sma_20", positive=True)
    market_cap = _finite_number(market_cap_usd, "market_cap_usd", positive=True)
    if trend_close <= trend_sma:
        return None

    start = _window_start(decision, lookback_trading_days, trading_sessions)
    if _distress_filing_seen(
        filings, decision_time=decision, window_start=start
    ):
        return None

    insiders: set[str] = set()
    total_usd = 0.0
    latest_available: datetime | None = None
    for record in _records(purchases):
        try:
            if not _is_open_market_purchase(record):
                continue
            if not _purchase_officer_or_director(record):
                continue
            if not _purchase_is_non_10b5_1(record):
                continue
            key = _purchase_insider_key(record)
            if key is None:
                continue
            transaction_day = _purchase_date(record)
            available = _purchase_available(record)
            if available > decision:
                continue
            if transaction_day < start or transaction_day > decision.date():
                continue
            notional = _purchase_notional(record)
            if notional is None:
                continue
        except CatalystDataError:
            continue
        insiders.add(key)
        total_usd += notional
        if latest_available is None or available > latest_available:
            latest_available = available

    if not math.isfinite(total_usd):
        return None
    if len(insiders) < min_insiders or total_usd < floor_usd:
        return None
    if latest_available is None:
        return None
    ratio = total_usd / market_cap
    if not math.isfinite(ratio):
        return None
    return CatalystCandidate(
        symbol=symbol,
        catalyst_type="form4_cluster",
        decision_time=decision,
        available_at=latest_available,
        hold_days_min=20,
        hold_days_max=60,
        trailing_stop_atr_mult=2.5,
        score=ratio,
        metadata={
            "catalyst_type": "form4_cluster",
            "insider_cluster_usd_pct_mcap": ratio,
            "total_buy_usd": total_usd,
            "distinct_insiders": len(insiders),
            "market_cap_usd": market_cap,
            "window_start": start.isoformat(),
            "lookback_trading_days": lookback_trading_days,
            "close": trend_close,
            "sma_20": trend_sma,
        },
    )


# ---------------------------------------------------------------------------
# S2 -- PEAD
# ---------------------------------------------------------------------------


def _gap_pct(source: object) -> float:
    for name in (
        "gap_pct",
        "abnormal_gap",
        "gap_return",
        "overnight_gap",
        "earnings_gap",
    ):
        value = _get(source, name, default=_UNSET)
        if value is not _UNSET and value is not None:
            return _finite_number(value, name)
    open_price = _optional_finite(
        _get(source, "open_price", "open", default=None)
    )
    previous_close = _optional_finite(
        _get(source, "previous_close", "prev_close", default=None)
    )
    if (
        open_price is not None
        and previous_close is not None
        and open_price > 0.0
        and previous_close > 0.0
    ):
        return (open_price - previous_close) / previous_close
    raise CatalystDataError("PEAD input is missing a finite gap_pct")


def _gap_z(source: object, gap: float) -> float | None:
    for name in ("pead_gap_z", "gap_z", "abnormal_gap_z"):
        value = _get(source, name, default=_UNSET)
        if value is not _UNSET and value is not None:
            return _finite_number(value, name)
    history = _get(source, "gap_history", "prior_gaps", default=None)
    if isinstance(history, (list, tuple)) and len(history) >= 2:
        values = [
            value
            for value in (_optional_finite(entry) for entry in history)
            if value is not None
        ]
        if len(values) >= 2:
            mean = sum(values) / len(values)
            variance = sum((value - mean) ** 2 for value in values) / (
                len(values) - 1
            )
            if variance > 0.0 and math.isfinite(variance):
                z_score = (gap - mean) / math.sqrt(variance)
                if math.isfinite(z_score):
                    return z_score
    sigma = _optional_finite(
        _get(source, "gap_sigma", "gap_std", "gap_volatility", default=None)
    )
    if sigma is not None and sigma > 0.0:
        z_score = gap / sigma
        return z_score if math.isfinite(z_score) else None
    return None


def scan_pead_catalyst(
    *,
    symbol: str,
    decision_time: datetime,
    filing: object,
    s1_verdict: object,
    opening_stabilized: object,
    gap_pct: object = _UNSET,
    rvol: object = _UNSET,
) -> CatalystCandidate | None:
    """S2 PEAD scanner; requires Item 2.02 <= 24h old and a bullish S1 vote."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise CatalystDataError("symbol must be a non-empty string")
    decision = _utc(decision_time, "decision_time")
    try:
        available = _filing_available(filing)
    except CatalystDataError:
        return None
    if available > decision:
        return None
    age = decision - available
    if age < timedelta(0) or age > timedelta(hours=24):
        return None
    if _PEAD_ITEM not in set(_filing_items(filing)):
        return None
    if set(_filing_items(filing)) & _DISTRESS_8K_ITEMS:
        return None
    if opening_stabilized is not True:
        return None
    source = filing
    try:
        gap = (
            _finite_number(gap_pct, "gap_pct")
            if gap_pct is not _UNSET
            else _gap_pct(source)
        )
        rvol_value = (
            _finite_number(rvol, "rvol")
            if rvol is not _UNSET
            else _finite_number(
                _get(source, "rvol", "relative_volume", "volume_ratio", default=None),
                "rvol",
            )
        )
    except CatalystDataError:
        return None
    if gap < 0.04 or rvol_value < 2.0:
        return None
    try:
        probability = _require_verdict(
            s1_verdict,
            rubric_id="catalyst_direction",
            decision="bullish_catalyst",
            min_probability=0.65,
        )
    except CatalystDataError:
        return None
    z = _gap_z(source, gap)
    score = z if z is not None else gap / 0.04
    return CatalystCandidate(
        symbol=symbol,
        catalyst_type="pead",
        decision_time=decision,
        available_at=available,
        hold_days_min=20,
        hold_days_max=60,
        trailing_stop_atr_mult=2.0,
        score=float(score),
        metadata={
            "catalyst_type": "pead",
            "pead_gap_z": z,
            "gap_pct": gap,
            "rvol": rvol_value,
            "s1_probability": probability,
            "opening_stabilized": True,
            "filing_items": list(_filing_items(filing)),
        },
    )


def build_pead_entry_order(
    symbol: str | None = None,
    qty: object = None,
    *,
    ask: object = None,
    price: object = None,
    opening_stabilized: object = False,
    reduce_only: object = False,
    limit_slippage_bps: object = 5.0,
) -> CatalystEntryOrder:
    """Build the fractional/whole-share ``day`` limit entry at ask + 5 bps."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise CatalystDataError("symbol must be a non-empty string")
    if opening_stabilized is not True:
        raise CatalystDataError(
            "opening stabilization must be confirmed before a PEAD entry"
        )
    if reduce_only is not False:
        raise CatalystDataError("PEAD entry orders may not be reduce_only")
    quantity = _finite_number(qty, "qty", positive=True)
    ask_value = ask if ask is not None else price
    if ask_value is None:
        raise CatalystDataError("ask price is required")
    ask_price = _finite_number(ask_value, "ask", positive=True)
    slippage = _finite_number(
        limit_slippage_bps, "limit_slippage_bps", nonnegative=True
    )
    limit_price = ask_price * (1.0 + slippage / 10_000.0)
    if not math.isfinite(limit_price) or limit_price <= 0.0:
        raise CatalystDataError("computed limit_price is not a positive finite number")
    return CatalystEntryOrder(
        symbol=symbol,
        qty=quantity,
        limit_price=limit_price,
        side="buy",
        order_type="limit",
        time_in_force="day",
        reduce_only=False,
    )


# ---------------------------------------------------------------------------
# S3 -- material 8-K
# ---------------------------------------------------------------------------


def _digest_score(digest: object) -> float:
    relevance = _finite_number(
        _get(digest, "relevance", default=None), "digest relevance"
    )
    direction_raw = _get(digest, "direction", default=None)
    if isinstance(direction_raw, bool) or direction_raw not in (-1, 0, 1):
        raise CatalystDataError("digest direction must be one of -1/0/+1")
    if relevance < 0.75:
        raise CatalystDataError("digest relevance is below 0.75")
    if int(direction_raw) != 1:
        raise CatalystDataError("digest direction must be +1")
    return relevance * float(direction_raw)


def _digest_matches_filing(digest: object, filing: object) -> bool:
    digest_event = _get(digest, "event_id", default=None)
    filing_event = _get(filing, "event_id", "eventId", default=None)
    if digest_event and filing_event and str(digest_event) != str(filing_event):
        return False
    digest_accession = _get(digest, "accession", "accession_number", default=None)
    filing_accession = _get(
        filing, "accession", "accession_number", "accessionNumber", default=None
    )
    if (
        digest_accession
        and filing_accession
        and str(digest_accession) != str(filing_accession)
    ):
        return False
    return True


def scan_material_8k_catalyst(
    *,
    symbol: str,
    decision_time: datetime,
    filing: object,
    digest: object,
    s1_verdict: object,
) -> CatalystCandidate | None:
    """S3 material asymmetric 8-K scanner (DeepSeek digest + S1 authenticity)."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise CatalystDataError("symbol must be a non-empty string")
    decision = _utc(decision_time, "decision_time")
    try:
        available = _filing_available(filing)
    except CatalystDataError:
        return None
    if available > decision:
        return None
    items = set(_filing_items(filing))
    if not items & _MATERIAL_8K_ITEMS:
        return None
    if items & _DISTRESS_8K_ITEMS:
        return None
    if not _digest_matches_filing(digest, filing):
        return None
    try:
        score = _digest_score(digest)
    except CatalystDataError:
        return None
    try:
        _require_verdict(
            s1_verdict,
            rubric_id="catalyst_authenticity",
            decision="authentic",
        )
    except CatalystDataError:
        return None
    return CatalystCandidate(
        symbol=symbol,
        catalyst_type="material_8k",
        decision_time=decision,
        available_at=available,
        hold_days_min=10,
        hold_days_max=20,
        trailing_stop_atr_mult=2.5,
        score=score,
        metadata={
            "catalyst_type": "material_8k",
            "digest_signed_score": score,
            "digest_relevance": _finite_number(
                _get(digest, "relevance", default=None), "digest relevance"
            ),
            "digest_direction": 1,
            "filing_items": sorted(items),
        },
    )


# ---------------------------------------------------------------------------
# Unified scanner
# ---------------------------------------------------------------------------


def _payloads(value: object) -> tuple[object, ...]:
    return _records(value)


class CatalystScanner:
    """Deterministic three-family catalyst scanner over PIT universe snapshots."""

    def __init__(self, universe_filter: CatalystUniverseFilter | None = None) -> None:
        self.universe_filter = (
            CatalystUniverseFilter()
            if universe_filter is None
            else universe_filter
        )
        if not isinstance(self.universe_filter, CatalystUniverseFilter):
            raise CatalystDataError(
                "universe_filter must be a CatalystUniverseFilter instance"
            )

    def scan(
        self,
        *,
        decision_time: datetime,
        form4_payloads: object = (),
        pead_payloads: object = (),
        material_8k_payloads: object = (),
        universe: Mapping[str, object] | None = None,
        universe_snapshots: Mapping[str, object] | None = None,
    ) -> tuple[CatalystCandidate, ...]:
        """Scan all families; returns candidates sorted by descending score.

        Each payload is a mapping/object carrying the universe fields
        (``market_cap_usd``, ``price``, ``adv_usd``, ``quoted_spread_bps``,
        ``asset_class``, ``name``) plus that family's evidence.  A payload that
        fails the universe screen contributes nothing -- the spec's ban list
        and liquidity floors are never bypassed by a scanner caller.
        """
        decision = _utc(decision_time, "decision_time")
        snapshots = universe if universe is not None else universe_snapshots
        if snapshots is not None and not isinstance(snapshots, Mapping):
            raise CatalystDataError("universe must be a symbol -> snapshot mapping")

        candidates: list[CatalystCandidate] = []
        for payload in _payloads(form4_payloads):
            candidate = self._scan_form4_payload(payload, decision, snapshots)
            if candidate is not None:
                candidates.append(candidate)
        for payload in _payloads(pead_payloads):
            candidate = self._scan_pead_payload(payload, decision, snapshots)
            if candidate is not None:
                candidates.append(candidate)
        for payload in _payloads(material_8k_payloads):
            candidate = self._scan_material_8k_payload(payload, decision, snapshots)
            if candidate is not None:
                candidates.append(candidate)

        candidates.sort(
            key=lambda candidate: (
                -candidate.score,
                candidate.symbol,
                candidate.catalyst_type,
            )
        )
        deduped: dict[tuple[str, str], CatalystCandidate] = {}
        for candidate in candidates:
            deduped.setdefault(
                (candidate.symbol, candidate.catalyst_type), candidate
            )
        return tuple(deduped.values())

    # -- internal dispatchers ------------------------------------------------

    def _universe_snapshot(
        self, payload: object, snapshots: Mapping[str, object] | None
    ) -> object | None:
        symbol = _get(payload, "symbol", "ticker", default=None)
        if snapshots is not None:
            if not isinstance(symbol, str):
                return None
            return snapshots.get(symbol.strip().upper()) or snapshots.get(symbol)
        return payload

    def _passes_universe(
        self, payload: object, snapshots: Mapping[str, object] | None
    ) -> tuple[str, object] | None:
        snapshot = self._universe_snapshot(payload, snapshots)
        raw_symbol = _get(payload, "symbol", "ticker", default=None)
        if not isinstance(raw_symbol, str) or not raw_symbol.strip():
            return None
        symbol = raw_symbol.strip().upper()
        if snapshot is None:
            return None
        screen = self.universe_filter.evaluate(snapshot, symbol=symbol)
        if not screen.passed:
            return None
        return symbol, snapshot

    def _scan_form4_payload(
        self,
        payload: object,
        decision: datetime,
        snapshots: Mapping[str, object] | None,
    ) -> CatalystCandidate | None:
        authorized = self._passes_universe(payload, snapshots)
        if authorized is None:
            return None
        symbol, snapshot = authorized
        try:
            return scan_form4_cluster(
                symbol=symbol,
                decision_time=decision,
                purchases=_get(payload, "purchases", "form4_purchases", default=()),
                filings=_get(
                    payload, "filings", "eight_k_filings", "distress_filings", default=()
                ),
                close=_get(payload, "close", "price", default=_get(snapshot, "price", "close")),
                sma_20=_get(payload, "sma_20", "sma20", default=None),
                market_cap_usd=_get(
                    payload,
                    "market_cap_usd",
                    "market_cap",
                    default=_get(snapshot, "market_cap_usd", "market_cap"),
                ),
                lookback_trading_days=_get(
                    payload, "lookback_trading_days", default=14
                ),
                min_insiders=_get(payload, "min_insiders", default=2),
                min_total_buy_usd=_get(
                    payload, "min_total_buy_usd", default=100_000.0
                ),
                trading_sessions=_get(payload, "trading_sessions", default=None),
            )
        except CatalystDataError:
            return None

    def _scan_pead_payload(
        self,
        payload: object,
        decision: datetime,
        snapshots: Mapping[str, object] | None,
    ) -> CatalystCandidate | None:
        authorized = self._passes_universe(payload, snapshots)
        if authorized is None:
            return None
        symbol, _snapshot = authorized
        filing = _get(payload, "filing", "eight_k", "event", default=None)
        if filing is None:
            return None
        gap = _get(payload, "gap_pct", "abnormal_gap", "gap", default=_UNSET)
        rvol = _get(payload, "rvol", "relative_volume", default=_UNSET)
        try:
            return scan_pead_catalyst(
                symbol=symbol,
                decision_time=decision,
                filing=filing,
                s1_verdict=_get(
                    payload, "s1_verdict", "catalyst_direction", "verdict", default=None
                ),
                opening_stabilized=_get(
                    payload,
                    "opening_stabilized",
                    "opening_stabilization_met",
                    "stabilized",
                    default=False,
                ),
                gap_pct=gap,
                rvol=rvol,
            )
        except CatalystDataError:
            return None

    def _scan_material_8k_payload(
        self,
        payload: object,
        decision: datetime,
        snapshots: Mapping[str, object] | None,
    ) -> CatalystCandidate | None:
        authorized = self._passes_universe(payload, snapshots)
        if authorized is None:
            return None
        symbol, _snapshot = authorized
        filing = _get(payload, "filing", "eight_k", "event", default=None)
        if filing is None:
            return None
        try:
            return scan_material_8k_catalyst(
                symbol=symbol,
                decision_time=decision,
                filing=filing,
                digest=_get(payload, "digest", "digest_brief", default=None),
                s1_verdict=_get(
                    payload,
                    "s1_verdict",
                    "catalyst_authenticity",
                    "verdict",
                    default=None,
                ),
            )
        except CatalystDataError:
            return None


# ---------------------------------------------------------------------------
# Exit evaluator
# ---------------------------------------------------------------------------


def evaluate_catalyst_exit(
    *,
    entry_price: object,
    current_price: object,
    peak_price: object,
    atr_14: object,
    days_held: object,
    hold_days_max: object,
    trailing_stop_atr_mult: object,
    thesis_integrity: object = None,
    symbol: str | None = None,
) -> CatalystExitDecision:
    """Evaluate the four catalyst exits; ``reduce_only=True`` whenever triggered."""
    entry = _finite_number(entry_price, "entry_price", positive=True)
    current = _finite_number(current_price, "current_price", positive=True)
    peak = _finite_number(peak_price, "peak_price", positive=True)
    atr = _finite_number(atr_14, "atr_14", positive=True)
    held = _finite_number(days_held, "days_held", nonnegative=True)
    hold_max = _finite_number(hold_days_max, "hold_days_max", positive=True)
    trailing_mult = _finite_number(
        trailing_stop_atr_mult, "trailing_stop_atr_mult", positive=True
    )

    reasons: list[str] = []
    trailing_level = peak - trailing_mult * atr
    if current <= trailing_level + _EPS:
        reasons.append("trailing_atr_stop")
    hard_stop_return = (current - entry) / entry
    if hard_stop_return <= -0.12 + _EPS:
        reasons.append("hard_stop_-12pct")
    if held >= hold_max - _EPS:
        reasons.append("time_stop")
    if thesis_integrity is not None:
        try:
            _rubric, decision, probability = _verdict_parts(thesis_integrity)
        except CatalystDataError:
            raise
        if decision == "broken" and probability is not None and probability >= 0.70:
            reasons.append("thesis_integrity_broken")

    should_exit = bool(reasons)
    return CatalystExitDecision(
        symbol=symbol.strip().upper() if isinstance(symbol, str) and symbol.strip() else None,
        should_exit=should_exit,
        reduce_only=should_exit,
        reasons=tuple(reasons),
    )
