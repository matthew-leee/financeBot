"""SPEC-W3-04: vintage-safe derived macro features from raw FRED series.

Every test is offline and uses an in-memory ``PointInTimeFeatureStore``.  The
suite pins the exact formulas/units, ``available_at`` gating (I1), revision
append plus retroactive immutability (I2/I3), missing-input absence with
``*_missing`` indicators (I4), and the refusal to forward-fill across vintages.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from config import FRED_SERIES
from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.intel.features import (
    DERIVED_MACRO_FIELDS,
    FRED_FEATURES_VERSION,
    MACRO_ENTITY_ID,
    derive_macro_features,
    materialize_macro_features,
    query_macro_features_asof,
)

UTC = timezone.utc
START = datetime(2026, 1, 1, tzinfo=UTC)
AS_OF = datetime(2026, 1, 22, 12, 0, tzinfo=UTC)
AS_OF_AFTER_REVISION = datetime(2026, 2, 2, 12, 0, tzinfo=UTC)
CPI_PRIOR_EVENT = datetime(2025, 1, 1, tzinfo=UTC)
CPI_LATEST_EVENT = datetime(2026, 1, 1, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _rec(
    entity: str,
    field: str,
    value: float,
    event_time: datetime,
    *,
    available_at: datetime | None = None,
    revision_id: str | None = None,
    source: str = "fred",
) -> PointInTimeRecord:
    available = available_at or event_time + timedelta(days=1)
    revision = revision_id or f"{entity}:{field}:{event_time.isoformat()}:{value}"
    return PointInTimeRecord(
        event_time=event_time,
        available_at=available,
        source=source,
        entity_id=entity,
        field=field,
        value=value,
        revision_id=revision,
    )


def _daily(
    *,
    series_id: str,
    entity: str,
    field: str,
    values: list[float],
    start: datetime = START,
) -> list[PointInTimeRecord]:
    out: list[PointInTimeRecord] = []
    for offset, value in enumerate(values):
        event_time = start + timedelta(days=offset)
        out.append(
            _rec(
                entity,
                field,
                value,
                event_time,
                available_at=event_time + timedelta(days=1),
                revision_id=f"{series_id}:{event_time.date().isoformat()}:{value}",
            )
        )
    return out


def _full_records() -> list[PointInTimeRecord]:
    """21 daily observations + monthly CPI/FEDFUNDS with hand-picked values.

    * DGS10 = 4.25, DGS2 = 3.75  -> slope 0.50 percent (not 50 bps)
    * DFII10 20th prior = 1.50, latest = 2.00 -> +50 bps exactly once
    * HY OAS 20th prior = 4.00, latest = 5.00 -> +100 bps exactly once
    * CPI prior year = 300, latest = 330 -> +10 percent YoY
    * FEDFUNDS = 4.33 percent
    """
    records: list[PointInTimeRecord] = []
    records += _daily(
        series_id="DGS10", entity="US10Y", field="yield", values=[4.25] * 21
    )
    records += _daily(
        series_id="DGS2", entity="US2Y", field="yield", values=[3.75] * 21
    )
    records += _daily(
        series_id="DFII10",
        entity="US10Y_REAL",
        field="real_yield",
        values=[1.50] * 20 + [2.00],
    )
    records += _daily(
        series_id="BAMLH0A0HYM2",
        entity="HY_OAS",
        field="spread_pct",
        values=[4.00] * 20 + [5.00],
    )
    records.append(
        _rec(
            "FEDFUNDS",
            "rate",
            4.33,
            datetime(2026, 1, 1, tzinfo=UTC),
            available_at=datetime(2026, 1, 15, tzinfo=UTC),
            revision_id="FEDFUNDS:2026-01-01:4.33",
        )
    )
    records.append(
        _rec(
            "CPI",
            "index",
            300.0,
            CPI_PRIOR_EVENT,
            available_at=CPI_PRIOR_EVENT + timedelta(days=21),
            revision_id="CPIAUCSL:2025-01-01:300",
        )
    )
    records.append(
        _rec(
            "CPI",
            "index",
            330.0,
            CPI_LATEST_EVENT,
            available_at=CPI_LATEST_EVENT + timedelta(days=21),
            revision_id="CPIAUCSL:2026-01-01:330",
        )
    )
    return records


def _store(tmp_path, records: list[PointInTimeRecord]) -> PointInTimeFeatureStore:
    store = PointInTimeFeatureStore(storage_path=str(tmp_path))
    store.upsert_records(records)
    return store


def _by_field(records: tuple[PointInTimeRecord, ...]) -> dict[str, PointInTimeRecord]:
    return {record.field: record for record in records}


# ---------------------------------------------------------------------------
# Constants / config alignment
# ---------------------------------------------------------------------------


def test_constants_and_config_mapping() -> None:
    assert FRED_FEATURES_VERSION == "1.0.0"
    assert DERIVED_MACRO_FIELDS == (
        "macro:slope_2s10s_pct",
        "macro:real_yield_10y_pct",
        "macro:real_yield_change_20d_bps",
        "macro:hy_oas_pct",
        "macro:hy_oas_change_20d_bps",
        "macro:cpi_yoy_pct",
        "macro:fed_funds_pct",
    )
    # The implementation reads the six raw series through config's mapping.
    assert FRED_SERIES["DGS10"][:2] == ("US10Y", "yield")
    assert FRED_SERIES["DGS2"][:2] == ("US2Y", "yield")
    assert FRED_SERIES["DFII10"][:2] == ("US10Y_REAL", "real_yield")
    assert FRED_SERIES["BAMLH0A0HYM2"][:2] == ("HY_OAS", "spread_pct")
    assert FRED_SERIES["CPIAUCSL"][:2] == ("CPI", "index")
    assert FRED_SERIES["FEDFUNDS"][:2] == ("FEDFUNDS", "rate")


# ---------------------------------------------------------------------------
# Exact formulas + units (I5)
# ---------------------------------------------------------------------------


def test_all_seven_formulas_and_units(tmp_path) -> None:
    store = _store(tmp_path, _full_records())
    derived = derive_macro_features(store, as_of=AS_OF)
    fields = _by_field(derived)

    assert tuple(fields) == DERIVED_MACRO_FIELDS

    # Percent levels: the raw FRED percent is copied, never multiplied by 100.
    assert fields["macro:slope_2s10s_pct"].value == pytest.approx(0.50)
    assert fields["macro:real_yield_10y_pct"].value == pytest.approx(2.00)
    assert fields["macro:hy_oas_pct"].value == pytest.approx(5.00)
    assert fields["macro:fed_funds_pct"].value == pytest.approx(4.33)

    # Basis-point changes: (t - t-20) * 100 applied exactly once.
    assert fields["macro:real_yield_change_20d_bps"].value == pytest.approx(50.0)
    assert fields["macro:hy_oas_change_20d_bps"].value == pytest.approx(100.0)

    # CPI YoY is a percent, not a fraction and not basis points.
    assert fields["macro:cpi_yoy_pct"].value == pytest.approx(10.0)
    assert fields["macro:cpi_yoy_pct"].value > 1.0

    for record in derived:
        assert record.source == "intel"
        assert record.entity_id == MACRO_ENTITY_ID == "MACRO"
        assert record.revision_id.startswith(f"intel:{FRED_FEATURES_VERSION}:")


def test_query_reports_present_values_and_zero_missing_indicators(tmp_path) -> None:
    store = _store(tmp_path, _full_records())
    features = query_macro_features_asof(store, as_of=AS_OF)

    for field in DERIVED_MACRO_FIELDS:
        assert field in features
        assert features[f"{field}_missing"] == 0.0
    assert features["macro:hy_oas_change_20d_bps"] == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# I1: available_at gating
# ---------------------------------------------------------------------------


def test_derived_available_at_is_max_of_contributing_inputs(tmp_path) -> None:
    store = _store(tmp_path, _full_records())
    fields = _by_field(derive_macro_features(store, as_of=AS_OF))

    latest_daily = START + timedelta(days=20)
    latest_daily_available = latest_daily + timedelta(days=1)
    cpi_latest_available = CPI_LATEST_EVENT + timedelta(days=21)

    assert fields["macro:slope_2s10s_pct"].event_time == latest_daily
    assert fields["macro:slope_2s10s_pct"].available_at == latest_daily_available

    # Delta contributes the latest observation, not the old t-20 stamp.
    assert (
        fields["macro:real_yield_change_20d_bps"].available_at
        == latest_daily_available
    )
    assert (
        fields["macro:hy_oas_change_20d_bps"].available_at == latest_daily_available
    )

    # CPI's slowest input is the freshly released current month.
    assert fields["macro:cpi_yoy_pct"].available_at == cpi_latest_available
    for record in fields.values():
        assert record.available_at >= record.event_time


def test_query_before_slowest_input_is_absent_then_present(tmp_path) -> None:
    event_time = datetime(2026, 3, 1, tzinfo=UTC)
    store = _store(
        tmp_path,
        [
            _rec(
                "US10Y",
                "yield",
                4.00,
                event_time,
                available_at=event_time + timedelta(days=1),
                revision_id="dgs10",
            ),
            _rec(
                "US2Y",
                "yield",
                3.00,
                event_time,
                available_at=event_time + timedelta(days=10),
                revision_id="dgs2",
            ),
        ],
    )

    early = query_macro_features_asof(store, as_of=event_time + timedelta(days=5))
    assert "macro:slope_2s10s_pct" not in early
    assert early["macro:slope_2s10s_pct_missing"] == 1.0

    late_as_of = event_time + timedelta(days=10)
    late = query_macro_features_asof(store, as_of=late_as_of)
    assert late["macro:slope_2s10s_pct"] == pytest.approx(1.00)
    assert late["macro:slope_2s10s_pct_missing"] == 0.0

    derived = _by_field(derive_macro_features(store, as_of=late_as_of))
    assert derived["macro:slope_2s10s_pct"].available_at == late_as_of


# ---------------------------------------------------------------------------
# I2 / I3: revision append + retroactive immutability
# ---------------------------------------------------------------------------


def test_revision_appends_and_never_rewrites_history(tmp_path) -> None:
    store = _store(tmp_path, _full_records())
    materialize_macro_features(store, as_of=AS_OF)

    original_level = _by_field(derive_macro_features(store, as_of=AS_OF))[
        "macro:real_yield_10y_pct"
    ]
    original_change = _by_field(derive_macro_features(store, as_of=AS_OF))[
        "macro:real_yield_change_20d_bps"
    ]
    before_count = store.record_count

    # A later vintage corrects BOTH the latest observation (2.00 -> 2.50) and
    # the 20th-prior observation (1.50 -> 1.00). Availability is after AS_OF.
    latest_event = START + timedelta(days=20)
    revised_latest = _rec(
        "US10Y_REAL",
        "real_yield",
        2.50,
        latest_event,
        available_at=datetime(2026, 2, 1, tzinfo=UTC),
        revision_id="DFII10:revision:latest",
    )
    revised_prior = _rec(
        "US10Y_REAL",
        "real_yield",
        1.00,
        START,
        available_at=datetime(2026, 2, 1, tzinfo=UTC),
        revision_id="DFII10:revision:prior",
    )
    store.upsert_records([revised_latest, revised_prior])
    materialize_macro_features(store, as_of=AS_OF_AFTER_REVISION)

    stored_levels = [
        rec
        for rec in store._by_key.values()
        if rec.field == "macro:real_yield_10y_pct"
    ]
    stored_changes = [
        rec
        for rec in store._by_key.values()
        if rec.field == "macro:real_yield_change_20d_bps"
    ]
    assert len(stored_levels) == 2
    assert len(stored_changes) == 2
    assert len({rec.revision_id for rec in stored_levels}) == 2
    assert len({rec.revision_id for rec in stored_changes}) == 2
    assert store.record_count == before_count + 2 + 2

    # The pre-revision derived rows are still byte-for-byte what they were.
    assert original_level.revision_id in {rec.revision_id for rec in stored_levels}
    assert original_change.revision_id in {rec.revision_id for rec in stored_changes}
    assert original_level.value == pytest.approx(2.00)
    assert original_change.value == pytest.approx(50.0)

    # Historical queries stay pinned to the pre-revision vintage ...
    historical = query_macro_features_asof(store, as_of=AS_OF)
    assert historical["macro:real_yield_10y_pct"] == pytest.approx(2.00)
    assert historical["macro:real_yield_change_20d_bps"] == pytest.approx(50.0)

    # ... while the later as-of sees the correction.
    current = query_macro_features_asof(store, as_of=AS_OF_AFTER_REVISION)
    assert current["macro:real_yield_10y_pct"] == pytest.approx(2.50)
    assert current["macro:real_yield_change_20d_bps"] == pytest.approx(150.0)


def test_materialize_is_idempotent(tmp_path) -> None:
    raw = _full_records()
    store = _store(tmp_path, raw)
    first = materialize_macro_features(store, as_of=AS_OF)
    second = materialize_macro_features(store, as_of=AS_OF)

    assert first == second
    assert store.record_count == len(raw) + len(first)


# ---------------------------------------------------------------------------
# I4: missing inputs -> absence + *_missing indicator, never zero
# ---------------------------------------------------------------------------


def test_missing_dgs2_omits_slope_and_sets_indicator(tmp_path) -> None:
    records = [rec for rec in _full_records() if rec.entity_id != "US2Y"]
    store = _store(tmp_path, records)
    features = query_macro_features_asof(store, as_of=AS_OF)

    assert "macro:slope_2s10s_pct" not in features
    assert features["macro:slope_2s10s_pct_missing"] == 1.0
    # Independent fields remain available.
    assert features["macro:real_yield_10y_pct_missing"] == 0.0


def test_fewer_than_21_distinct_dates_omits_20d_changes(tmp_path) -> None:
    records: list[PointInTimeRecord] = []
    records += _daily(
        series_id="DFII10",
        entity="US10Y_REAL",
        field="real_yield",
        values=[1.50] * 19 + [2.00],
    )
    records += _daily(
        series_id="BAMLH0A0HYM2",
        entity="HY_OAS",
        field="spread_pct",
        values=[4.00] * 19 + [5.00],
    )
    store = _store(tmp_path, records)
    features = query_macro_features_asof(store, as_of=AS_OF)

    assert "macro:real_yield_change_20d_bps" not in features
    assert features["macro:real_yield_change_20d_bps_missing"] == 1.0
    assert "macro:hy_oas_change_20d_bps" not in features
    assert features["macro:hy_oas_change_20d_bps_missing"] == 1.0
    # Levels still exist.
    assert features["macro:real_yield_10y_pct"] == pytest.approx(2.00)
    assert features["macro:hy_oas_pct"] == pytest.approx(5.00)


def test_duplicate_same_day_vintages_do_not_count_as_distinct_observations(
    tmp_path,
) -> None:
    # 20 distinct dates; one date carries a second vintage.  A 20-observation
    # delta must stay absent: same-day revisions are NOT separate observations.
    records = _daily(
        series_id="DFII10",
        entity="US10Y_REAL",
        field="real_yield",
        values=[1.50] * 19 + [2.00],
    )
    duplicate_event = records[5].event_time
    records.append(
        _rec(
            "US10Y_REAL",
            "real_yield",
            1.55,
            duplicate_event,
            available_at=duplicate_event + timedelta(days=2),
            revision_id="DFII10:same-day-revision",
        )
    )
    store = _store(tmp_path, records)
    features = query_macro_features_asof(store, as_of=AS_OF)

    assert "macro:real_yield_change_20d_bps" not in features
    assert features["macro:real_yield_change_20d_bps_missing"] == 1.0


def test_missing_cpi_prior_year_month_omits_yoy(tmp_path) -> None:
    records = [
        _rec(
            "CPI",
            "index",
            300.0,
            datetime(2025, 2, 1, tzinfo=UTC),
            available_at=datetime(2025, 2, 22, tzinfo=UTC),
            revision_id="CPIAUCSL:2025-02",
        ),
        _rec(
            "CPI",
            "index",
            330.0,
            CPI_LATEST_EVENT,
            available_at=CPI_LATEST_EVENT + timedelta(days=21),
            revision_id="CPIAUCSL:2026-01",
        ),
    ]
    store = _store(tmp_path, records)
    features = query_macro_features_asof(store, as_of=AS_OF)

    assert "macro:cpi_yoy_pct" not in features
    assert features["macro:cpi_yoy_pct_missing"] == 1.0


@pytest.mark.parametrize("denominator", [0.0, -10.0])
def test_non_positive_cpi_denominator_is_omitted(tmp_path, denominator) -> None:
    records = [
        _rec(
            "CPI",
            "index",
            denominator,
            CPI_PRIOR_EVENT,
            available_at=CPI_PRIOR_EVENT + timedelta(days=21),
            revision_id="CPIAUCSL:2025-01",
        ),
        _rec(
            "CPI",
            "index",
            330.0,
            CPI_LATEST_EVENT,
            available_at=CPI_LATEST_EVENT + timedelta(days=21),
            revision_id="CPIAUCSL:2026-01",
        ),
    ]
    store = _store(tmp_path, records)
    features = query_macro_features_asof(store, as_of=AS_OF)

    assert "macro:cpi_yoy_pct" not in features
    assert features["macro:cpi_yoy_pct_missing"] == 1.0


def test_slope_uses_latest_common_observation_date(tmp_path) -> None:
    day1 = START + timedelta(days=1)
    day2 = START + timedelta(days=2)
    records = [
        _rec(
            "US10Y",
            "yield",
            4.25,
            day1,
            available_at=day1 + timedelta(days=1),
            revision_id="DGS10:day1",
        ),
        # A newer 10y observation with no matching 2y observation must NOT be
        # paired with the stale day-1 2y value (that would forward-fill a leg).
        _rec(
            "US10Y",
            "yield",
            5.00,
            day2,
            available_at=day2 + timedelta(days=1),
            revision_id="DGS10:day2",
        ),
        _rec(
            "US2Y",
            "yield",
            3.75,
            day1,
            available_at=day1 + timedelta(days=1),
            revision_id="DGS2:day1",
        ),
    ]
    store = _store(tmp_path, records)
    fields = _by_field(derive_macro_features(store, as_of=AS_OF))

    slope = fields["macro:slope_2s10s_pct"]
    assert slope.value == pytest.approx(0.50)  # day-1 4.25 - 3.75, not 5.00 - 3.75
    assert slope.event_time == day1


def test_slope_absent_without_common_observation_date(tmp_path) -> None:
    records = [
        _rec(
            "US10Y",
            "yield",
            4.25,
            START + timedelta(days=30),
            available_at=START + timedelta(days=31),
            revision_id="DGS10:day30",
        ),
        _rec(
            "US2Y",
            "yield",
            3.75,
            START,
            available_at=START + timedelta(days=1),
            revision_id="DGS2:day0",
        ),
    ]
    store = _store(tmp_path, records)
    as_of = datetime(2026, 2, 5, 12, 0, tzinfo=UTC)
    features = query_macro_features_asof(store, as_of=as_of)

    assert "macro:slope_2s10s_pct" not in features
    assert features["macro:slope_2s10s_pct_missing"] == 1.0


def test_non_finite_latest_date_fails_closed(tmp_path) -> None:
    records = _full_records()
    records.append(
        _rec(
            "US10Y",
            "yield",
            float("nan"),
            START + timedelta(days=21),
            available_at=START + timedelta(days=22),
            revision_id="DGS10:nan",
        )
    )
    store = _store(tmp_path, records)
    after_nan = datetime(2026, 1, 25, 12, 0, tzinfo=UTC)
    features = query_macro_features_asof(store, as_of=after_nan)

    # No fallback to the previous DGS10 date: the slope is absent.
    assert "macro:slope_2s10s_pct" not in features
    assert features["macro:slope_2s10s_pct_missing"] == 1.0


def test_non_finite_latest_vintage_on_same_date_fails_closed(tmp_path) -> None:
    records = _full_records()
    latest_event = START + timedelta(days=20)
    records.append(
        _rec(
            "US10Y_REAL",
            "real_yield",
            float("nan"),
            latest_event,
            # Later than the original day-20 vintage, so this NaN is the
            # latest vintage for that date and invalidates the date.
            available_at=latest_event + timedelta(days=2),
            revision_id="DFII10:nan-revision",
        )
    )
    store = _store(tmp_path, records)
    later = datetime(2026, 1, 25, 12, 0, tzinfo=UTC)
    features = query_macro_features_asof(store, as_of=later)

    # No fallback to the older pre-NaN vintage on the same date.
    assert "macro:real_yield_10y_pct" not in features
    assert features["macro:real_yield_10y_pct_missing"] == 1.0
    assert "macro:real_yield_change_20d_bps" not in features
    assert features["macro:real_yield_change_20d_bps_missing"] == 1.0


@pytest.mark.parametrize("bad_value", [True, False, "4.5"])
def test_bool_and_string_values_are_rejected(tmp_path, bad_value) -> None:
    records = _full_records()
    latest_event = START + timedelta(days=20)
    records.append(
        _rec(
            "US10Y_REAL",
            "real_yield",
            bad_value,
            latest_event,
            available_at=latest_event + timedelta(days=2),
            revision_id=f"DFII10:bad:{bad_value!r}",
        )
    )
    store = _store(tmp_path, records)
    later = datetime(2026, 1, 25, 12, 0, tzinfo=UTC)
    features = query_macro_features_asof(store, as_of=later)

    assert "macro:real_yield_10y_pct" not in features
    assert features["macro:real_yield_10y_pct_missing"] == 1.0


# ---------------------------------------------------------------------------
# No cross-vintage forward-fill + naive as_of rejection
# ---------------------------------------------------------------------------


def test_no_cross_vintage_forward_fill_of_a_missing_observation(tmp_path) -> None:
    # DFII10 has a hole: 20 observations on dates 0..19 plus the latest on date
    # 21.  There are still 21 distinct dates (0..19,21), so the 20th prior is
    # date 0 -- the gap is never filled with a fabricated observation, and the
    # delta uses the 20th prior STORED observation, not calendar-day arithmetic.
    values = [1.50] * 20 + [2.00]
    records: list[PointInTimeRecord] = []
    for offset, value in enumerate(values):
        event_time = START + timedelta(days=offset + (1 if offset == 20 else 0))
        records.append(
            _rec(
                "US10Y_REAL",
                "real_yield",
                value,
                event_time,
                available_at=event_time + timedelta(days=1),
                revision_id=f"DFII10:{event_time.date().isoformat()}:{value}",
            )
        )
    store = _store(tmp_path, records)
    after_gap = datetime(2026, 1, 25, 12, 0, tzinfo=UTC)
    fields = _by_field(derive_macro_features(store, as_of=after_gap))

    assert fields["macro:real_yield_change_20d_bps"].value == pytest.approx(50.0)
    assert (
        fields["macro:real_yield_change_20d_bps"].event_time
        == START + timedelta(days=21)
    )


@pytest.mark.parametrize(
    "function",
    [derive_macro_features, materialize_macro_features, query_macro_features_asof],
)
def test_naive_as_of_is_rejected(tmp_path, function) -> None:
    store = _store(tmp_path, _full_records())
    with pytest.raises(ValueError):
        function(store, as_of=datetime(2026, 1, 22, 12, 0))
    with pytest.raises(TypeError):
        function(store, as_of="2026-01-22T12:00:00+00:00")  # type: ignore[arg-type]
