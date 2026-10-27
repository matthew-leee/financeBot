"""Macro rate/credit guard for duration and credit ETFs (FBOT-03(c)).

The historical loss cluster that motivated Wave 2 was concentrated in bond ETFs
(``TLT``, ``IEF``, ``LQD``, ``HYG``). Unconditional duration exposure has no
demonstrated edge: a real-yield shock or a credit-spread blow-out can dominate
any short-horizon momentum signal. This module is the deterministic gate that
turns point-in-time FRED macro records into a single :class:`RateGuardState`
and then zeroes the target allocation of the instruments the regime is hostile
to.

Contract (SPEC-W2-03)
---------------------
* Inputs are ONLY vintage-safe point-in-time records whose ``available_at`` is
  at or before ``as_of``. When several revisions of the same observation are
  knowable, the LATEST knowable revision wins; a revision published after
  ``as_of`` is invisible (no look-ahead).
* Derived values are in basis points, converted exactly once:
  ``slope_2s10s_bps = (DGS10 - DGS2) * 100``,
  ``real_yield_change_20d_bps = (DFII10_t - DFII10_t-20obs) * 100``,
  ``hy_oas_bps = BAMLH0A0HYM2 * 100`` (FRED reports OAS in percent), and
  ``hy_oas_change_20d_bps = (OAS_t - OAS_t-20obs) * 100``.
* Regime classification is first-match-wins with INCLUSIVE thresholds:
  ``CREDIT_STRESS`` -> ``RISING_REAL_YIELD`` -> ``BEAR_STEEPENER`` ->
  ``BULL_FLATTENER`` -> ``NEUTRAL``.
* The guard FAILS CLOSED. A missing series, a latest observation/availability
  stamp older than ``config.RATE_GUARD_MAX_SERIES_AGE_HOURS``, insufficient
  history for the 20-observation change, or a decision timestamp that is itself
  older than ``config.MAX_DATA_STALENESS_SECONDS`` marks the state ``stale`` and
  blocks every symbol in ``config.RATE_GUARD_SYMBOLS``.

Store interface
---------------
``evaluate_rate_guard`` accepts a real :class:`src.data.PointInTimeFeatureStore`
(reading its ``_by_key`` record map), any object exposing ``records`` /
``all_records()`` / ``get_records()``, a mapping of records, or a plain
iterable of records. This keeps the gate usable by the strategist, the tactical
executor's entry re-check, replay harnesses and unit-test doubles without
coupling them to one concrete store class.

Threshold provenance
--------------------
``rate_guard_thresholds_dict()`` returns every config knob this gate reads, so a
replay/ablation report records the thresholds actually in force (SPEC-W2-03 I5,
consumed by SPEC-W2-07/08) and an ablation that varies one stays reproducible.

Record matching
---------------
A record matches a required series when its ``entity_id`` is the FRED series id
(``DGS10``, ``DGS2``, ``DFII10``, ``BAMLH0A0HYM2``) OR when its
``(entity_id, field)`` pair equals the corresponding ``config.FRED_SERIES``
entry (``("US10Y", "yield")``, ``("US2Y", "yield")``,
``("US10Y_REAL", "real_yield")``, ``("HY_OAS", "spread_pct")``). Tests and
callers may therefore use either naming convention interchangeably.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Iterable, Mapping, MutableMapping
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any

import config

__all__ = [
    "RateGuardState",
    "RateRegime",
    "apply_rate_guard",
    "evaluate_rate_guard",
    "guard_reason_for_symbol",
    "is_rate_guard_symbol",
    "rate_guard_thresholds_dict",
]


class RateRegime(str, Enum):
    """Deterministic macro rate/credit regime relevant to duration/credit."""

    NEUTRAL = "neutral"
    RISING_REAL_YIELD = "rising_real_yield"
    BEAR_STEEPENER = "bear_steepener"
    CREDIT_STRESS = "credit_stress"
    BULL_FLATTENER = "bull_flattener"


# FRED ids that are mandatory inputs to the guard.
_REQUIRED_SERIES: tuple[str, ...] = ("DGS10", "DGS2", "DFII10", "BAMLH0A0HYM2")

# Fallback (entity, field) pairs if config.FRED_SERIES ever loses an entry.
# The live match table is rebuilt from config on every evaluation so an
# operator/ablation can override the mapping without editing this module.
_DEFAULT_SERIES_SPECS: dict[str, tuple[str, str]] = {
    "DGS10": ("US10Y", "yield"),
    "DGS2": ("US2Y", "yield"),
    "DFII10": ("US10Y_REAL", "real_yield"),
    "BAMLH0A0HYM2": ("HY_OAS", "spread_pct"),
}

# Regimes that block each guarded instrument. Everything else (NEUTRAL and
# BULL_FLATTENER) leaves duration/credit targets untouched; staleness is
# handled separately and blocks ALL guarded symbols (fail closed).
_BLOCKED_BY_REGIME: dict[RateRegime, frozenset[str]] = {
    RateRegime.NEUTRAL: frozenset(),
    RateRegime.RISING_REAL_YIELD: frozenset({"TLT", "IEF", "LQD"}),
    RateRegime.BEAR_STEEPENER: frozenset({"TLT", "IEF"}),
    RateRegime.CREDIT_STRESS: frozenset({"TLT", "IEF", "LQD", "HYG"}),
    RateRegime.BULL_FLATTENER: frozenset(),
}

# Config knobs that can change a rate-guard DECISION, with the fallbacks used
# when config has lost one. The classification thresholds are the I5 contract;
# the two windows are included because they change the INPUTS of a
# classification (a lookback/age ablation is a strategy variant, so a report
# that omits them cannot be reproduced). Deliberately NOT included: bot-wide
# constants such as ``MAX_DATA_STALENESS_SECONDS`` (not a rate-guard threshold;
# already recorded in ``decision_stale`` reasons) and the variant identity
# ``RATE_GUARD_ENABLED`` / ``RATE_GUARD_SYMBOLS`` (an ablation report records
# those as the variant definition, not as a threshold).
_THRESHOLD_DEFAULTS: dict[str, float] = {
    "RATE_GUARD_HY_OAS_CHANGE_BPS": 50.0,
    "RATE_GUARD_HY_OAS_LEVEL_BPS": 600.0,
    "RATE_GUARD_REAL_YIELD_CHANGE_BPS": 25.0,
    "RATE_GUARD_STEEPENER_SLOPE_BPS": 25.0,
    "RATE_GUARD_STEEPENER_REAL_YIELD_CHANGE_BPS": 10.0,
    "RATE_GUARD_FLATTENER_SLOPE_BPS": -25.0,
    "RATE_GUARD_FLATTENER_REAL_YIELD_CHANGE_BPS": -10.0,
    "RATE_GUARD_LOOKBACK_TRADING_DAYS": 20.0,
    "RATE_GUARD_MAX_SERIES_AGE_HOURS": 72.0,
}

_STALE_GUARD_REASON = "rate_guard:stale"


def _to_utc(ts: datetime) -> datetime:
    """Normalize any datetime to timezone-aware UTC (naive assumed UTC)."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _coerce_datetime(value: Any) -> datetime | None:
    """Best-effort datetime coercion for store doubles and persisted records."""
    if isinstance(value, datetime):
        return _to_utc(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return _to_utc(datetime.fromisoformat(text))
        except ValueError:
            return None
    return None


def _finite_float(value: Any) -> float | None:
    """Return a finite float or None (NaN/inf/missing must never classify)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _bps(value: float) -> float:
    """Round a basis-point value just enough to remove binary-float noise.

    Thresholds are documented as inclusive (``+25 bps`` must block). Comparing
    raw ``(1.75 - 1.5) * 100`` values can otherwise produce 24.999999999...
    bounds that appear exclusive. Nine decimals preserves any realistic FRED
    precision while making exact boundary tests deterministic.
    """
    return round(float(value), 9)


def _config_threshold(name: str, default: float) -> float:
    """Read a threshold from config at CALL time (supports replay ablations)."""
    return float(getattr(config, name, default))


def rate_guard_thresholds_dict() -> dict[str, float]:
    """Config knobs the guard reads, for replay/ablation provenance (I5).

    Returns a FRESH JSON-serialisable dict mapping each config attribute name to
    the value the guard would use right now, so ``research_replay`` /
    ``research_ablation`` reports record exactly what produced a regime instead
    of restating documentation. Because it is read at CALL time, an ablation
    that monkeypatches a threshold shows up in the report, and because it is a
    copy, a caller cannot mutate what a later call returns.
    """
    return {
        name: _config_threshold(name, default)
        for name, default in _THRESHOLD_DEFAULTS.items()
    }


def _series_specs() -> dict[str, tuple[str, str]]:
    """Current FRED series-id -> (entity_id, field) match table."""
    specs = dict(_DEFAULT_SERIES_SPECS)
    fred_series = getattr(config, "FRED_SERIES", None)
    if isinstance(fred_series, Mapping):
        for series_id in _REQUIRED_SERIES:
            spec = fred_series.get(series_id)
            if isinstance(spec, (tuple, list)) and len(spec) >= 2:
                specs[series_id] = (str(spec[0]), str(spec[1]))
    return specs


def _collect_records(store: object) -> list[Any]:
    """Extract the record collection from a PIT store or a store double.

    The real store keeps ``_by_key``; tests and replay fixtures commonly expose
    ``records`` / ``all_records()``. A plain iterable (or a mapping of records)
    is accepted as the most direct form. Anything else yields no records, which
    the caller treats as stale (fail closed), never as neutral.
    """
    if store is None:
        return []
    if isinstance(store, Mapping):
        return list(store.values())
    by_key = getattr(store, "_by_key", None)
    if isinstance(by_key, Mapping):
        # An empty mapping may be a price-fallback stub with macro records held
        # elsewhere, so only short-circuit once it actually contains records.
        if by_key:
            return list(by_key.values())
    elif isinstance(by_key, Iterable) and not isinstance(by_key, (str, bytes)):
        by_key_values = list(by_key)
        if by_key_values:
            return by_key_values

    for name in ("records", "all_records", "get_records", "get_all_records"):
        attr = getattr(store, name, None)
        if callable(attr):
            try:
                value = attr()
            except TypeError:
                continue
            if isinstance(value, Mapping):
                return list(value.values())
            if isinstance(value, Iterable) and not isinstance(value, (str, bytes)):
                return list(value)
        elif isinstance(attr, Iterable) and not isinstance(attr, (str, bytes)):
            return list(attr)

    if isinstance(store, Iterable) and not isinstance(store, (str, bytes)):
        return list(store)
    # An empty ``_by_key`` is a real (empty) PIT store: no records -> stale.
    return []


def _daily_rank_key(
    event_time: datetime,
    candidate: tuple[int, datetime, str, float],
) -> tuple[datetime, datetime, str]:
    """Total order among observations that share one UTC calendar date.

    The latest ``(event_time, available_at, revision_id)`` wins. Ranking on the
    recorded stamps (never on the value) keeps the daily collapse independent of
    record insertion order, so replaying the same records in any order yields
    the same observations -- and therefore the same regime and blocked set.
    """
    _rank, available_at, revision_id, _value = candidate
    return (event_time, available_at, revision_id)


def _collapse_daily(
    by_event: Mapping[datetime, tuple[int, datetime, str, float]],
) -> list[tuple[datetime, datetime, float]]:
    """One observation per UTC date, ascending by the winning event time.

    A daily FRED series can still arrive as several timestamps inside one UTC
    date (intraday publish, corrected snapshot, mixed-timezone feed). Selecting
    the winner by dict iteration order would make the 20-observation change --
    and the fail-closed blocked set -- depend on insertion order, so the winner
    is chosen by :func:`_daily_rank_key` instead.
    """
    winner_by_date: dict[date, datetime] = {}
    for event_time, candidate in by_event.items():
        bucket = event_time.date()
        current = winner_by_date.get(bucket)
        if current is None or _daily_rank_key(
            event_time, candidate
        ) > _daily_rank_key(current, by_event[current]):
            winner_by_date[bucket] = event_time

    observations: list[tuple[datetime, datetime, float]] = []
    for event_time in sorted(winner_by_date.values()):
        _rank, available_at, _revision, value = by_event[event_time]
        observations.append((event_time, available_at, value))
    return observations


def _series_observations(
    records: Iterable[Any],
    *,
    specs: Mapping[str, tuple[str, str]],
    as_of: datetime,
) -> dict[str, list[tuple[datetime, datetime, float]]]:
    """PIT observations for every required series in ONE record pass.

    For each event time only revisions with ``available_at <= as_of`` compete,
    and the latest knowable revision wins. Observations are then collapsed to
    one per UTC calendar date so ``RATE_GUARD_LOOKBACK_TRADING_DAYS`` means
    daily observations rather than arbitrary same-day vintages. Collecting all
    four series together keeps a live entry-time re-check to a single scan of a
    large PIT store instead of four full scans per guarded symbol.
    """
    required_by_entity = {series_id.upper(): series_id for series_id in _REQUIRED_SERIES}
    pair_lookup = {
        (entity.upper(), field.lower()): series_id
        for series_id, (entity, field) in specs.items()
    }
    by_series_event: dict[
        str, dict[datetime, tuple[int, datetime, str, float]]
    ] = {series_id: {} for series_id in _REQUIRED_SERIES}

    for record in records:
        event_time = _coerce_datetime(getattr(record, "event_time", None))
        available_at = _coerce_datetime(getattr(record, "available_at", None))
        if event_time is None or available_at is None:
            continue
        # No look-ahead on EITHER stamp. (A malformed record with a future
        # event_time but a past available_at must not leak into the state.)
        if available_at > as_of or event_time > as_of:
            continue
        value = _finite_float(getattr(record, "value", None))
        if value is None:
            continue

        entity = str(getattr(record, "entity_id", "") or "").strip()
        field = str(getattr(record, "field", "") or "").strip()
        matches: list[tuple[str, int]] = []
        exact = required_by_entity.get(entity.upper())
        if exact is not None:
            matches.append((exact, 0))
        paired = pair_lookup.get((entity.upper(), field.lower()))
        if paired is not None and all(series_id != paired for series_id, _ in matches):
            matches.append((paired, 1))
        if not matches:
            continue

        revision_id = str(getattr(record, "revision_id", "") or "")
        for series_id, rank in matches:
            candidate = (rank, available_at, revision_id, value)
            by_event = by_series_event[series_id]
            current = by_event.get(event_time)
            if current is None or _candidate_key(candidate) > _candidate_key(current):
                by_event[event_time] = candidate

    return {
        series_id: _collapse_daily(by_event)
        for series_id, by_event in by_series_event.items()
    }


def _candidate_key(candidate: tuple[int, datetime, str, float]) -> tuple:
    """Deterministic winner among same-observation revisions.

    The latest knowable availability stamp wins; the exact series-id entity
    (rank 0) then outranks a config ``(entity, field)`` alias, and the
    lexicographically greatest revision id is the final stable tie-break. The
    value is never used to choose a revision.
    """
    rank, available_at, revision_id, _value = candidate
    return (available_at, -rank, revision_id)


def _canonical_symbol(symbol: object) -> str:
    return str(symbol or "").strip().upper()


def _guard_symbols(symbols: Iterable[str] | str | None = None) -> tuple[str, ...]:
    """Canonical guarded-symbol tuple, read from config when not overridden."""
    if symbols is None:
        raw: Iterable[str] | str = getattr(config, "RATE_GUARD_SYMBOLS", ())
    else:
        raw = symbols
    if isinstance(raw, str):
        raw = (raw,)
    return tuple(_canonical_symbol(sym) for sym in raw if _canonical_symbol(sym))


def is_rate_guard_symbol(symbol: object, *, symbols: Iterable[str] | str | None = None) -> bool:
    """True when ``symbol`` belongs to the guarded duration/credit set."""
    return _canonical_symbol(symbol) in _guard_symbols(symbols)


def _regime_details(
    *,
    regime: RateRegime,
    slope_2s10s_bps: float | None,
    real_yield_change_20d_bps: float | None,
    hy_oas_bps: float | None,
    hy_oas_change_20d_bps: float | None,
) -> tuple[str, ...]:
    """Human/machine-readable trigger details for a classified regime."""
    if regime is RateRegime.CREDIT_STRESS:
        details: list[str] = []
        change_limit = _config_threshold("RATE_GUARD_HY_OAS_CHANGE_BPS", 50.0)
        level_limit = _config_threshold("RATE_GUARD_HY_OAS_LEVEL_BPS", 600.0)
        if hy_oas_change_20d_bps is not None and hy_oas_change_20d_bps >= change_limit:
            details.append(
                f"hy_oas_change_20d_bps={hy_oas_change_20d_bps:.1f}"
                f">={change_limit:.1f}"
            )
        if hy_oas_bps is not None and hy_oas_bps >= level_limit:
            details.append(f"hy_oas_bps={hy_oas_bps:.1f}>={level_limit:.1f}")
        return tuple(details)
    if regime is RateRegime.RISING_REAL_YIELD:
        limit = _config_threshold("RATE_GUARD_REAL_YIELD_CHANGE_BPS", 25.0)
        return (
            f"real_yield_change_20d_bps={real_yield_change_20d_bps:.1f}"
            f">={limit:.1f}",
        )
    if regime is RateRegime.BEAR_STEEPENER:
        slope_limit = _config_threshold("RATE_GUARD_STEEPENER_SLOPE_BPS", 25.0)
        real_limit = _config_threshold(
            "RATE_GUARD_STEEPENER_REAL_YIELD_CHANGE_BPS", 10.0
        )
        return (
            f"slope_2s10s_bps={slope_2s10s_bps:.1f}>={slope_limit:.1f}",
            f"real_yield_change_20d_bps={real_yield_change_20d_bps:.1f}"
            f">={real_limit:.1f}",
        )
    if regime is RateRegime.BULL_FLATTENER:
        slope_limit = _config_threshold("RATE_GUARD_FLATTENER_SLOPE_BPS", -25.0)
        real_limit = _config_threshold(
            "RATE_GUARD_FLATTENER_REAL_YIELD_CHANGE_BPS", -10.0
        )
        return (
            f"slope_2s10s_bps={slope_2s10s_bps:.1f}<={slope_limit:.1f}",
            f"real_yield_change_20d_bps={real_yield_change_20d_bps:.1f}"
            f"<={real_limit:.1f}",
        )
    return ()


def _classify_regime(
    *,
    slope_2s10s_bps: float | None,
    real_yield_change_20d_bps: float | None,
    hy_oas_bps: float | None,
    hy_oas_change_20d_bps: float | None,
) -> RateRegime:
    """First-match-wins rate regime with inclusive thresholds (SPEC-W2-03)."""
    credit_change = _config_threshold("RATE_GUARD_HY_OAS_CHANGE_BPS", 50.0)
    credit_level = _config_threshold("RATE_GUARD_HY_OAS_LEVEL_BPS", 600.0)
    if (
        hy_oas_change_20d_bps is not None
        and hy_oas_change_20d_bps >= credit_change
    ) or (hy_oas_bps is not None and hy_oas_bps >= credit_level):
        return RateRegime.CREDIT_STRESS

    rising_limit = _config_threshold("RATE_GUARD_REAL_YIELD_CHANGE_BPS", 25.0)
    if (
        real_yield_change_20d_bps is not None
        and real_yield_change_20d_bps >= rising_limit
    ):
        return RateRegime.RISING_REAL_YIELD

    steep_slope = _config_threshold("RATE_GUARD_STEEPENER_SLOPE_BPS", 25.0)
    steep_real = _config_threshold(
        "RATE_GUARD_STEEPENER_REAL_YIELD_CHANGE_BPS", 10.0
    )
    if (
        slope_2s10s_bps is not None
        and real_yield_change_20d_bps is not None
        and slope_2s10s_bps >= steep_slope
        and real_yield_change_20d_bps >= steep_real
    ):
        return RateRegime.BEAR_STEEPENER

    flat_slope = _config_threshold("RATE_GUARD_FLATTENER_SLOPE_BPS", -25.0)
    flat_real = _config_threshold(
        "RATE_GUARD_FLATTENER_REAL_YIELD_CHANGE_BPS", -10.0
    )
    if (
        slope_2s10s_bps is not None
        and real_yield_change_20d_bps is not None
        and slope_2s10s_bps <= flat_slope
        and real_yield_change_20d_bps <= flat_real
    ):
        return RateRegime.BULL_FLATTENER
    return RateRegime.NEUTRAL


@dataclass(frozen=True)
class RateGuardState:
    """Point-in-time macro rate/credit state consumed by the guard.

    ``stale`` is the fail-closed flag: when True every symbol in
    ``config.RATE_GUARD_SYMBOLS`` is blocked regardless of ``regime``. Derived
    basis-point fields are ``None`` when the underlying series/history is
    missing; callers must never treat ``None`` as zero.
    """

    regime: RateRegime
    dgs10: float | None
    dgs2: float | None
    dfii10: float | None
    hy_oas_bps: float | None
    slope_2s10s_bps: float | None
    real_yield_change_20d_bps: float | None
    as_of: datetime
    stale: bool
    reasons: tuple[str, ...]
    hy_oas_change_20d_bps: float | None = None

    def guard_reason(
        self,
        symbol: object,
        *,
        symbols: Iterable[str] | str | None = None,
    ) -> str | None:
        """Return the block reason for ``symbol`` or None when it may trade."""
        return guard_reason_for_symbol(self, symbol, symbols=symbols)

    def is_blocked(
        self,
        symbol: object,
        *,
        symbols: Iterable[str] | str | None = None,
    ) -> bool:
        """True when this state forbids a new entry in ``symbol``."""
        return self.guard_reason(symbol, symbols=symbols) is not None

    @property
    def blocked_symbols(self) -> tuple[str, ...]:
        """Guarded symbols this state currently blocks (ordered by config)."""
        return tuple(
            symbol
            for symbol in _guard_symbols()
            if guard_reason_for_symbol(self, symbol) is not None
        )


def evaluate_rate_guard(
    store: object,
    *,
    as_of: datetime,
    now: datetime | None = None,
) -> RateGuardState:
    """Evaluate the macro rate/credit regime using only PIT records at ``as_of``.

    Parameters
    ----------
    store:
        A :class:`src.data.PointInTimeFeatureStore` or any object exposing its
        records (see the module docstring).
    as_of:
        Decision timestamp. Records with ``available_at > as_of`` are invisible.
    now:
        Wall-clock execution timestamp used for the decision-staleness check
        (``now - as_of > config.MAX_DATA_STALENESS_SECONDS``). When omitted it
        defaults to ``as_of`` -- a historical/replay evaluation must not be
        labelled stale merely because the wall clock has moved on. Live callers
        (the strategist and executor) pass the same instant for both.

    Missing/stale/insufficient inputs mark the state stale, which blocks every
    guarded symbol. The regime is still populated when it is computable so the
    telemetry explains what was observed, but ``stale`` always takes precedence
    in :func:`apply_rate_guard`.
    """
    as_of_utc = _to_utc(as_of)
    now_utc = _to_utc(now) if now is not None else as_of_utc
    records = _collect_records(store)
    specs = _series_specs()

    reasons: list[str] = []
    stale = False

    # Decision-timestamp staleness: a strategy decision made long ago must not
    # be treated as a current macro view (fail closed).
    decision_age_seconds = (now_utc - as_of_utc).total_seconds()
    max_decision_age = _config_threshold("MAX_DATA_STALENESS_SECONDS", 900.0)
    if decision_age_seconds > max_decision_age:
        stale = True
        reasons.append(
            f"decision_stale:age_seconds={decision_age_seconds:.0f}"
            f">{max_decision_age:.0f}"
        )

    age_limit_hours = _config_threshold("RATE_GUARD_MAX_SERIES_AGE_HOURS", 72.0)
    observations = _series_observations(records, specs=specs, as_of=as_of_utc)
    latest_values: dict[str, float | None] = {}

    for series_id in _REQUIRED_SERIES:
        series_obs = observations.get(series_id, [])
        if not series_obs:
            latest_values[series_id] = None
            stale = True
            reasons.append(f"missing_series:{series_id}")
            continue

        latest_event, latest_available, latest_value = series_obs[-1]
        latest_values[series_id] = latest_value
        event_age_hours = (as_of_utc - latest_event).total_seconds() / 3600.0
        available_age_hours = (
            as_of_utc - latest_available
        ).total_seconds() / 3600.0
        series_age_hours = max(event_age_hours, available_age_hours)
        if series_age_hours > age_limit_hours:
            stale = True
            reasons.append(
                f"stale_series:{series_id}:age_hours={series_age_hours:.1f}"
                f">{age_limit_hours:.1f}"
            )

    lookback = int(
        getattr(
            config,
            "RATE_GUARD_LOOKBACK_TRADING_DAYS",
            20,
        )
    )
    required_observations = max(lookback, 0) + 1

    real_yield_change: float | None = None
    dfii10_obs = observations["DFII10"]
    if dfii10_obs:
        if len(dfii10_obs) >= required_observations:
            real_yield_change = _bps(
                (dfii10_obs[-1][2] - dfii10_obs[-required_observations][2])
                * 100.0
            )
        else:
            stale = True
            reasons.append(
                f"insufficient_history:DFII10:need={required_observations}"
                f":got={len(dfii10_obs)}"
            )

    hy_oas_change: float | None = None
    hy_oas_obs = observations["BAMLH0A0HYM2"]
    if hy_oas_obs:
        if len(hy_oas_obs) >= required_observations:
            hy_oas_change = _bps(
                (hy_oas_obs[-1][2] - hy_oas_obs[-required_observations][2])
                * 100.0
            )
        else:
            stale = True
            reasons.append(
                "insufficient_history:BAMLH0A0HYM2:"
                f"need={required_observations}:got={len(hy_oas_obs)}"
            )

    dgs10 = latest_values["DGS10"]
    dgs2 = latest_values["DGS2"]
    dfii10 = latest_values["DFII10"]
    hy_oas_percent = latest_values["BAMLH0A0HYM2"]

    slope_2s10s_bps: float | None = None
    if dgs10 is not None and dgs2 is not None:
        slope_2s10s_bps = _bps((dgs10 - dgs2) * 100.0)

    # FRED reports the OAS in PERCENT (4.50 -> 450 bps). Convert exactly once.
    hy_oas_bps: float | None = None
    if hy_oas_percent is not None:
        hy_oas_bps = _bps(hy_oas_percent * 100.0)

    regime = _classify_regime(
        slope_2s10s_bps=slope_2s10s_bps,
        real_yield_change_20d_bps=real_yield_change,
        hy_oas_bps=hy_oas_bps,
        hy_oas_change_20d_bps=hy_oas_change,
    )
    if regime is not RateRegime.NEUTRAL:
        reasons.append(f"regime:{regime.value}")
        reasons.extend(
            _regime_details(
                regime=regime,
                slope_2s10s_bps=slope_2s10s_bps,
                real_yield_change_20d_bps=real_yield_change,
                hy_oas_bps=hy_oas_bps,
                hy_oas_change_20d_bps=hy_oas_change,
            )
        )

    return RateGuardState(
        regime=regime,
        dgs10=dgs10,
        dgs2=dgs2,
        dfii10=dfii10,
        hy_oas_bps=hy_oas_bps,
        slope_2s10s_bps=slope_2s10s_bps,
        real_yield_change_20d_bps=real_yield_change,
        as_of=as_of,
        stale=stale,
        reasons=tuple(reasons),
        hy_oas_change_20d_bps=hy_oas_change,
    )


def guard_reason_for_symbol(
    state: RateGuardState,
    symbol: object,
    *,
    symbols: Iterable[str] | str | None = None,
) -> str | None:
    """Return the guard reason for ``symbol`` under ``state``, else None.

    Staleness takes precedence over regime so a fail-closed state always
    reports the exact ``rate_guard:stale`` reason required by SPEC-W2-03 I2,
    even when the partial data happens to classify as a blocking regime.
    Symbols outside the guarded set are never blocked by this gate.
    """
    canonical = _canonical_symbol(symbol)
    guarded = _guard_symbols(symbols)
    if canonical not in guarded:
        return None
    if state.stale:
        return _STALE_GUARD_REASON
    if canonical in _BLOCKED_BY_REGIME.get(state.regime, frozenset()):
        return f"rate_guard:{state.regime.value}"
    return None


def _row_symbol(row: Any, fallback: object) -> str:
    """Resolve a row's symbol, tolerating dict rows and key-only mappings."""
    if isinstance(row, Mapping):
        value = row.get("symbol", fallback)
    else:
        value = getattr(row, "symbol", fallback)
    return _canonical_symbol(value)


def _blocked_row(row: Any, reason: str) -> Any:
    """Return a copy of ``row`` with positive exposure zeroed and the reason set.

    ``TargetAllocation`` is frozen, so the strategist's rows are replaced rather
    than mutated. Dict rows and mutable test doubles are handled too; an
    unsupported row type is returned unchanged (never silently half-updated).
    """
    updates = {
        "target_weight": 0.0,
        "min_weight": 0.0,
        "max_weight": 0.0,
        "direction_bias": "flat",
        "expected_return": None,
        "guard_reason": reason,
    }
    if is_dataclass(row) and not isinstance(row, type):
        present = {field.name for field in fields(row)}
        applicable = {key: value for key, value in updates.items() if key in present}
        try:
            return replace(row, **applicable)
        except TypeError:  # pragma: no cover -- unusual frozen dataclass shape
            return row
    if isinstance(row, MutableMapping):
        blocked = dict(row)
        blocked.update(updates)
        return blocked
    try:
        blocked = copy.copy(row)
        for key, value in updates.items():
            setattr(blocked, key, value)
        return blocked
    except Exception:  # noqa: BLE001 -- never fail the guard on a row shape
        return row


def apply_rate_guard(
    rows: Any,
    state: RateGuardState,
    *,
    symbols: Iterable[str] | str | None = None,
) -> Any:
    """Zero blocked duration/credit rows, preserving every unblocked symbol.

    Returns the (possibly replaced) collection so a caller can use either
    mutation or the return value. The strategist's ``dict[str, TargetAllocation]``
    is updated in place; tuple/list inputs are rebuilt.
    """
    if isinstance(rows, Mapping):
        # A dict[MutableMapping] is updated in place; an immutable mapping is
        # copied so the caller still receives the fully guarded result.
        if isinstance(rows, MutableMapping):
            target = rows
        else:
            target = dict(rows)
        for key in list(target.keys()):
            row = target[key]
            reason = guard_reason_for_symbol(
                state, _row_symbol(row, key), symbols=symbols
            )
            if reason is not None:
                target[key] = _blocked_row(row, reason)
        return target

    def _guarded_sequence(items: list[Any]) -> list[Any]:
        for index, row in enumerate(items):
            reason = guard_reason_for_symbol(
                state, _row_symbol(row, None), symbols=symbols
            )
            if reason is not None:
                items[index] = _blocked_row(row, reason)
        return items

    if isinstance(rows, tuple):
        return tuple(_guarded_sequence(list(rows)))

    if isinstance(rows, list):
        return _guarded_sequence(rows)

    return rows
