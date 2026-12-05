"""Vintage-safe derived macro features from raw FRED series (SPEC-W3-04).

Derives the seven ``macro:*`` fields from the raw FRED observations stored in
:class:`src.data.PointInTimeFeatureStore` (via ``config.FRED_SERIES``) and
writes them with ``source="intel"``/``entity_id="MACRO"``.

Only observations with ``available_at <= as_of`` are eligible; the latest
vintage per observation date wins (highest ``available_at``, deterministic
``revision_id`` tie-break).  ``20d`` changes use the 20th prior stored
observation (absent with fewer than 21 distinct dates); CPI YoY requires the
stored ``(year - 1, month)`` observation.  Derived ``available_at`` is the max
of contributing inputs (I1), and the ``revision_id`` hashes every contributing
vintage so revisions append rather than rewrite history (I2/I3).  Missing
inputs make a field absent, never zero (I4); the two ``*_change_20d_bps``
fields multiply by 100 exactly once (I5).
"""

from __future__ import annotations

import hashlib
import json
import math
import numbers
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone

import config

from src.data import PointInTimeFeatureStore, PointInTimeRecord

__all__ = [
    "DERIVED_MACRO_FIELDS",
    "FRED_FEATURES_VERSION",
    "MACRO_ENTITY_ID",
    "derive_macro_features",
    "materialize_macro_features",
    "query_macro_features_asof",
]

FRED_FEATURES_VERSION = "1.0.0"
DERIVED_MACRO_FIELDS = (
    "macro:slope_2s10s_pct",
    "macro:real_yield_10y_pct",
    "macro:real_yield_change_20d_bps",
    "macro:hy_oas_pct",
    "macro:hy_oas_change_20d_bps",
    "macro:cpi_yoy_pct",
    "macro:fed_funds_pct",
)
MACRO_ENTITY_ID = "MACRO"
DERIVED_SOURCE = "intel"

_DELTA_LOOKBACK = 20
_REQUIRED_SERIES = (
    "DGS10",
    "DGS2",
    "DFII10",
    "BAMLH0A0HYM2",
    "CPIAUCSL",
    "FEDFUNDS",
)


@dataclass(frozen=True)
class _Observation:
    """One eligible observation date after the latest-vintage resolution."""

    event_time: datetime
    available_at: datetime
    revision_id: str
    value: float


def _require_aware_as_of(value: object) -> datetime:
    """Return ``value`` as UTC, rejecting naive or non-datetime ``as_of``."""
    if not isinstance(value, datetime):
        raise TypeError(f"as_of must be a datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware; naive datetimes are rejected")
    return value.astimezone(timezone.utc)


def _utc(value: datetime) -> datetime:
    """Normalize a stored input stamp to aware UTC (naive input assumed UTC)."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _finite(value: object) -> float | None:
    """Return a finite real number or ``None``.

    ``bool`` and non-numeric objects (including numeric strings) are rejected
    rather than coerced, so a malformed raw value can never become a feature.
    """
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _iter_records(store: PointInTimeFeatureStore) -> tuple[PointInTimeRecord, ...]:
    """Snapshot the store's records (no public iterator exists; read-only)."""
    records = getattr(store, "_by_key", None)
    if not isinstance(records, Mapping):
        raise TypeError("store must be a PointInTimeFeatureStore with PIT records")
    return tuple(records.values())


def _series_specs() -> dict[str, tuple[str, str]]:
    """Current ``series id -> (entity_id, field)`` map from ``config``."""
    specs: dict[str, tuple[str, str]] = {}
    fred_series = getattr(config, "FRED_SERIES", {})
    for series_id in _REQUIRED_SERIES:
        spec = fred_series.get(series_id)
        if not spec:
            continue
        specs[series_id] = (str(spec[0]), str(spec[1]))
    return specs


def _observations(
    records: Sequence[PointInTimeRecord],
    *,
    entity: str,
    field: str,
    as_of: datetime,
) -> tuple[_Observation, ...]:
    """Eligible observations for one series, latest vintage per UTC date.

    Requires ``available_at <= as_of`` and ``available_at >= event_time``.
    One observation is selected per UTC calendar date: the latest vintage by
    ``(available_at, revision_id, event_time)``.  Value validation happens
    *after* vintage selection, so an invalid latest vintage invalidates its
    date instead of falling back to an older vintage for that same date.  If
    the most recent eligible date is invalid, the whole series is treated as
    unavailable (no silent fallback to the previous date).
    """
    per_date: dict[date, list[PointInTimeRecord]] = {}
    for rec in records:
        if str(getattr(rec, "entity_id", "")) != entity:
            continue
        if str(getattr(rec, "field", "")) != field:
            continue
        event_raw = getattr(rec, "event_time", None)
        available_raw = getattr(rec, "available_at", None)
        if not isinstance(event_raw, datetime) or not isinstance(
            available_raw, datetime
        ):
            continue
        event_time = _utc(event_raw)
        available_at = _utc(available_raw)
        if available_at > as_of or available_at < event_time:
            continue
        normalized = PointInTimeRecord(
            event_time=event_time,
            available_at=available_at,
            source=str(getattr(rec, "source", "") or ""),
            entity_id=entity,
            field=field,
            value=getattr(rec, "value", None),
            revision_id=str(getattr(rec, "revision_id", "") or ""),
        )
        per_date.setdefault(event_time.date(), []).append(normalized)

    if not per_date:
        return ()
    latest_date = max(per_date)

    selected: list[_Observation] = []
    for bucket in sorted(per_date):
        vintage = max(
            per_date[bucket],
            key=lambda rec: (
                getattr(rec, "available_at"),
                getattr(rec, "revision_id"),
                getattr(rec, "event_time"),
            ),
        )
        value = _finite(getattr(vintage, "value", None))
        if value is None:
            if bucket == latest_date:
                # Latest observation date is unusable: fail closed, never
                # fall back to an older date for the current level/delta.
                return ()
            continue
        selected.append(
            _Observation(
                event_time=vintage.event_time,
                available_at=vintage.available_at,
                revision_id=vintage.revision_id,
                value=value,
            )
        )
    return tuple(selected)


def _derived_revision_id(
    *,
    field: str,
    event_time: datetime,
    inputs: Sequence[_Observation],
) -> str:
    """Deterministic id over field, event_time, contributing vintages (I2/I3)."""
    payload = {
        "version": FRED_FEATURES_VERSION,
        "field": field,
        "event_time": event_time.isoformat(),
        "inputs": sorted(
            ([obs.revision_id, obs.value] for obs in inputs),
            key=lambda pair: (pair[0], pair[1]),
        ),
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return f"intel:{FRED_FEATURES_VERSION}:{digest}"


def _derived_record(
    *,
    field: str,
    inputs: Sequence[_Observation],
    value: float,
) -> PointInTimeRecord | None:
    """Build one derived record, or ``None`` when the value is not finite."""
    number = _finite(value)
    if number is None:
        return None
    event_time = max(obs.event_time for obs in inputs)
    available_at = max(obs.available_at for obs in inputs)
    return PointInTimeRecord(
        event_time=event_time,
        available_at=available_at,
        source=DERIVED_SOURCE,
        entity_id=MACRO_ENTITY_ID,
        field=field,
        value=number,
        revision_id=_derived_revision_id(
            field=field, event_time=event_time, inputs=inputs
        ),
    )


def _level(field: str, observations: Sequence[_Observation]) -> PointInTimeRecord | None:
    """Latest raw value copied into a derived level field."""
    if not observations:
        return None
    latest = observations[-1]
    return _derived_record(field=field, inputs=(latest,), value=latest.value)


def _change_20d(field: str, observations: Sequence[_Observation]) -> PointInTimeRecord | None:
    """20th-prior stored observation delta, already converted to basis points."""
    if len(observations) < _DELTA_LOOKBACK + 1:
        return None
    latest = observations[-1]
    prior = observations[-1 - _DELTA_LOOKBACK]
    return _derived_record(
        field=field,
        inputs=(latest, prior),
        value=(latest.value - prior.value) * 100.0,
    )


def _slope_2s10s(
    dgs10: Sequence[_Observation], dgs2: Sequence[_Observation]
) -> PointInTimeRecord | None:
    """2s10s slope on the latest observation date common to both legs."""
    if not dgs10 or not dgs2:
        return None
    by_date_10 = {obs.event_time.date(): obs for obs in dgs10}
    by_date_2 = {obs.event_time.date(): obs for obs in dgs2}
    common = sorted(set(by_date_10) & set(by_date_2))
    if not common:
        return None
    day = common[-1]
    ten_year = by_date_10[day]
    two_year = by_date_2[day]
    return _derived_record(
        field="macro:slope_2s10s_pct",
        inputs=(ten_year, two_year),
        value=ten_year.value - two_year.value,
    )


def _cpi_yoy(observations: Sequence[_Observation]) -> PointInTimeRecord | None:
    """Year-over-year CPI from the stored ``(year - 1, month)`` observation."""
    if not observations:
        return None
    latest = observations[-1]
    target = (latest.event_time.year - 1, latest.event_time.month)
    candidates = [
        obs
        for obs in observations
        if (obs.event_time.year, obs.event_time.month) == target
    ]
    if not candidates:
        return None
    prior = max(
        candidates,
        key=lambda obs: (obs.event_time, obs.available_at, obs.revision_id),
    )
    if prior.value <= 0.0:
        # Zero/negative index level cannot be a denominator; fail closed.
        return None
    return _derived_record(
        field="macro:cpi_yoy_pct",
        inputs=(latest, prior),
        value=(latest.value / prior.value - 1.0) * 100.0,
    )


def derive_macro_features(
    store: PointInTimeFeatureStore, *, as_of: datetime
) -> tuple[PointInTimeRecord, ...]:
    """Pure read+compute of the present ``macro:*`` features at ``as_of``."""
    as_of_utc = _require_aware_as_of(as_of)
    records = _iter_records(store)
    specs = _series_specs()

    observations: dict[str, tuple[_Observation, ...]] = {}
    for series_id, (entity, field) in specs.items():
        observations[series_id] = _observations(
            records, entity=entity, field=field, as_of=as_of_utc
        )

    computed: dict[str, PointInTimeRecord] = {}

    def add(record: PointInTimeRecord | None) -> None:
        if record is not None:
            computed[record.field] = record

    dgs10 = observations.get("DGS10", ())
    dgs2 = observations.get("DGS2", ())
    add(_slope_2s10s(dgs10, dgs2))

    add(_level("macro:real_yield_10y_pct", observations.get("DFII10", ())))
    add(_change_20d("macro:real_yield_change_20d_bps", observations.get("DFII10", ())))
    add(_level("macro:hy_oas_pct", observations.get("BAMLH0A0HYM2", ())))
    add(
        _change_20d(
            "macro:hy_oas_change_20d_bps", observations.get("BAMLH0A0HYM2", ())
        )
    )
    add(_cpi_yoy(observations.get("CPIAUCSL", ())))
    add(_level("macro:fed_funds_pct", observations.get("FEDFUNDS", ())))

    return tuple(
        computed[field] for field in DERIVED_MACRO_FIELDS if field in computed
    )


def materialize_macro_features(
    store: PointInTimeFeatureStore, *, as_of: datetime
) -> tuple[PointInTimeRecord, ...]:
    """Derive and upsert features append-only (dedupe key includes revision id)."""
    records = derive_macro_features(store, as_of=as_of)
    if records:
        store.upsert_records(records)
    return records


def query_macro_features_asof(
    store: PointInTimeFeatureStore, *, as_of: datetime
) -> dict[str, float]:
    """Return present derived values plus ``<field>_missing`` indicators (I4).

    All :data:`DERIVED_MACRO_FIELDS` indicators are always present (0.0/1.0);
    an absent field never appears with a fabricated zero.
    """
    values = {
        rec.field: float(rec.value)
        for rec in derive_macro_features(store, as_of=as_of)
    }
    result: dict[str, float] = {}
    for field in DERIVED_MACRO_FIELDS:
        if field in values:
            result[field] = values[field]
            result[f"{field}_missing"] = 0.0
        else:
            result[f"{field}_missing"] = 1.0
    return result
