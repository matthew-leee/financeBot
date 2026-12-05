"""SPEC-W3-05: Caldara-Iacoviello GPR connector, shock detector, PIT events.

Every test is offline: transport is an injected ``http_get``/``sleeper`` pair,
payloads are hand-built CSV/TSV bytes. ``clock`` availability in
``parse_gpr_csv`` never calls ``datetime.now``; ``fetch_gpr`` requires an
explicit caller-supplied ``source_url`` and ``retrieved_at`` (never fabricated
as ``available_at`` or via ``datetime.now``). Hand-computed fixtures use small
windows (ddof=1) so z-scores can be verified exactly.
"""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import config
from src.intel import IntelStore
from src.intel.connectors import gpr as gpr_module
from src.intel.connectors.gpr import (
    GPR_CONNECTOR_VERSION,
    GPR_SERIES,
    PENDING_FILTER_VERSION,
    UPSTREAM_GPR_XLS_URL,
    GprObservation,
    fetch_gpr,
    gpr_shock,
    gpr_shock_signals,
    ingest_gpr_events,
    parse_gpr_csv,
)
from src.intel.models import IntelEvent
from src.intel.ontology import ONTOLOGY_VERSION

UTC = timezone.utc
SOURCE_URL = UPSTREAM_GPR_XLS_URL
RETRIEVED_AT = datetime(2026, 1, 20, 12, 0, tzinfo=UTC)
HEADER = "DAY,GPRD,GPRT,GPRA\n"
ROW1 = "20260101,100,80,20\n"
ROW2 = "2026-01-02,110,85,25\n"
ROW3 = "1/3/2026,120,90,30\n"
START = datetime(2026, 1, 1, tzinfo=UTC)
END = datetime(2026, 1, 31, tzinfo=UTC)


def _payload(*rows: bytes, header: str = HEADER) -> bytes:
    return (header + "".join(r.decode() for r in rows)).encode()


def _series(values, *, start=datetime(2026, 1, 1, tzinfo=UTC)):
    index = pd.date_range(start, periods=len(values), freq="D", tz=UTC)
    return pd.Series([float(v) for v in values], index=index, dtype=float)


def _gprd_obs(obs):
    return [o for o in obs if o.series == "GPRD"]


# --- Constants and parser formats -----------------------------------------


def test_constants_match_contract():
    assert GPR_CONNECTOR_VERSION == "1.0.0"
    assert PENDING_FILTER_VERSION == "4g-pending"
    assert GPR_SERIES == {"GPRD": "daily", "GPRT": "threats", "GPRA": "acts"}
    assert UPSTREAM_GPR_XLS_URL == "https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.xls"
    assert not hasattr(gpr_module, "DEFAULT_GPR_URL")


def test_parse_supports_all_date_formats_and_series():
    raw = (HEADER + ROW1 + ROW2 + ROW3).encode()
    obs, errors = parse_gpr_csv(raw, source_url=SOURCE_URL)
    assert errors == ()
    assert len(obs) == 9  # 3 rows x 3 series
    gprd = _gprd_obs(obs)
    assert [o.value for o in gprd] == [100.0, 110.0, 120.0]
    assert [o.event_time for o in gprd] == [
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 2, tzinfo=UTC),
        datetime(2026, 1, 3, tzinfo=UTC),
    ]
    assert all(o.event_time.tzinfo is UTC for o in obs)
    assert all(o.source_url == SOURCE_URL for o in obs)


def test_parse_supports_tsv_and_lowercase_header():
    raw = b"day\tgprd\tgprt\tgpra\n20260101\t100\t80\t20\n2026-01-02\t110\t85\t25\n"
    obs, errors = parse_gpr_csv(raw, source_url=SOURCE_URL)
    assert errors == ()
    assert len(obs) == 6
    assert [o.value for o in _gprd_obs(obs)] == [100.0, 110.0]


def test_parse_header_missing_column_fails_closed():
    obs, errors = parse_gpr_csv(b"DAY,GPRD,GPRT\n20260101,100,80\n", source_url=SOURCE_URL)
    assert obs == ()
    assert errors and "header" in errors[0].lower()


def test_parse_rejects_nan_inf_negative_and_malformed_without_raising():
    raw = (
        HEADER + ROW1
        + "20260102,NaN,85,25\n20260103,inf,90,30\n"
        + "20260104,-5,95,35\n20260105,abc,100,40\n"
        + "20260106,,105,45\n20260107,130,110,50\n"
    ).encode()
    obs, errors = parse_gpr_csv(raw, source_url=SOURCE_URL)
    assert errors  # every bad cell landed in errors
    # the clean first row and the clean last row survive
    gprd = _gprd_obs(obs)
    assert [o.value for o in gprd] == [100.0, 130.0]
    # malformed rows never raise and valid sibling series still parse
    dates = {o.event_time for o in obs}
    assert datetime(2026, 1, 2, tzinfo=UTC) in dates  # GPRT/GPRA of bad-GPRD row
    joined = " ".join(errors)
    assert "NaN" in joined or "nan" in joined.lower() or "invalid" in joined


def test_parse_skips_too_few_columns_and_bad_dates():
    raw = (HEADER + "20260101,100\nnot-a-date,100,80,20\n" + ROW2).encode()
    obs, errors = parse_gpr_csv(raw, source_url=SOURCE_URL)
    assert len(errors) >= 2
    assert {o.value for o in obs} >= {110.0}


def test_parse_start_end_filter_is_inclusive():
    raw = (HEADER + ROW1 + ROW2 + ROW3).encode()
    obs, _ = parse_gpr_csv(
        raw, start=datetime(2026, 1, 2, tzinfo=UTC), end=datetime(2026, 1, 2, tzinfo=UTC), source_url=SOURCE_URL
    )
    assert len(_gprd_obs(obs)) == 1
    assert _gprd_obs(obs)[0].event_time == datetime(2026, 1, 2, tzinfo=UTC)


# --- I1: available_at ----------------------------------------------------


def test_available_at_is_event_time_plus_one_day_when_unspecified():
    obs, _ = parse_gpr_csv((HEADER + ROW1).encode(), source_url=SOURCE_URL)
    for o in obs:
        assert o.available_at == o.event_time + timedelta(days=1)
        assert o.available_at != o.event_time
        assert o.available_at > o.event_time


def test_available_at_is_exact_published_at_when_supplied():
    published = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
    obs, errors = parse_gpr_csv((HEADER + ROW1 + ROW2).encode(), published_at=published, source_url=SOURCE_URL)
    assert errors == ()
    assert all(o.available_at == published for o in obs)


def test_available_at_falls_back_when_published_precedes_event_time():
    published = datetime(2025, 12, 30, tzinfo=UTC)
    obs, errors = parse_gpr_csv((HEADER + ROW1).encode(), published_at=published, source_url=SOURCE_URL)
    assert errors
    for o in obs:
        assert o.available_at == o.event_time + timedelta(days=1)
        assert o.available_at >= o.event_time


# --- I4: revision versioning ----------------------------------------------


def test_revision_id_is_deterministic_and_vintage_sensitive():
    raw = (HEADER + ROW1).encode()
    obs_a, _ = parse_gpr_csv(raw, file_vintage="vintage-1", source_url=SOURCE_URL)
    obs_b, _ = parse_gpr_csv(raw, file_vintage="vintage-1", source_url=SOURCE_URL)
    obs_c, _ = parse_gpr_csv(raw, file_vintage="vintage-2", source_url=SOURCE_URL)
    assert obs_a[0].revision_id == obs_b[0].revision_id
    assert obs_a[0].revision_id != obs_c[0].revision_id
    # hash is over series|date|vintage|value
    expected = hashlib.sha256(
        f"GPRD|{datetime(2026,1,1,tzinfo=UTC).isoformat()}|vintage-1|{100.0!r}".encode()
    ).hexdigest()
    gprd_a = _gprd_obs(obs_a)[0]
    assert gprd_a.revision_id == expected
    # distinct observations get distinct revisions
    assert len({o.revision_id for o in obs_a}) == len(obs_a)


def test_revision_id_uses_file_hash_when_vintage_omitted():
    raw1 = (HEADER + ROW1).encode()
    raw2 = (HEADER + ROW1 + ROW2).encode()
    a1, _ = parse_gpr_csv(raw1, source_url=SOURCE_URL)
    a1_again, _ = parse_gpr_csv(raw1, source_url=SOURCE_URL)
    a2, _ = parse_gpr_csv(raw2, source_url=SOURCE_URL)
    assert _gprd_obs(a1)[0].revision_id == _gprd_obs(a1_again)[0].revision_id
    assert _gprd_obs(a1)[0].revision_id != _gprd_obs(a2)[0].revision_id
    # None vintage hashes the raw bytes
    vintage = hashlib.sha256(raw1).hexdigest()[:12]
    expected = hashlib.sha256(
        f"GPRD|{datetime(2026,1,1,tzinfo=UTC).isoformat()}|{vintage}|{100.0!r}".encode()
    ).hexdigest()
    assert _gprd_obs(a1)[0].revision_id == expected


# --- gpr_shock: hand-computed z-score (ddof=1) ----------------------------


def test_hand_computed_z_score_exact():
    # priors [10, 20, 30]: mean 20, sd(ddof=1) = sqrt((100+0+100)/2) = 10
    # current 40 -> z = (40 - 20) / 10 = 2.0 exactly.
    frame = gpr_shock(_series([10, 20, 30, 40]), window=3)
    last = frame.iloc[-1]
    assert last["status"] == "ok"
    assert last["z_score"] == pytest.approx(2.0, abs=1e-12)
    assert bool(last["shock"]) is True
    # just below threshold -> no shock
    frame2 = gpr_shock(_series([10, 20, 30, 39.99]), window=3)
    assert bool(frame2.iloc[-1]["shock"]) is False
    assert frame2.iloc[-1]["z_score"] == pytest.approx(1.999, abs=1e-9)


def test_current_value_excluded_from_own_baseline_shift1():
    # shift(1) semantics: the baseline for day t is t-3..t-1 only.
    # Priors [10,20,30] mean/sd = 20/10 regardless of current value.
    z_low = gpr_shock(_series([10, 20, 30, 40]), window=3).iloc[-1]["z_score"]
    z_high = gpr_shock(_series([10, 20, 30, 1000]), window=3).iloc[-1]["z_score"]
    assert z_low == pytest.approx(2.0)
    assert z_high == pytest.approx(98.0)  # (1000-20)/10
    # If the current value were in its own baseline, z_high could not be the
    # clean linear extrapolation above; an inclusive baseline would be huge.
    inclusive = pd.Series([10.0, 20.0, 30.0, 1000.0])
    incl_z = (1000.0 - inclusive.mean()) / inclusive.std(ddof=1)
    assert z_high != pytest.approx(incl_z)
    # early rows (fewer than window priors) are insufficient, never ok
    frame = gpr_shock(_series([10, 20, 30, 40]), window=3)
    assert all(frame.iloc[i]["status"] == "insufficient_history" for i in range(3))


def test_zero_variance_baseline_is_insufficient_never_inf():
    frame = gpr_shock(_series([5, 5, 5, 100]), window=3)
    last = frame.iloc[-1]
    assert last["status"] == "insufficient_history"
    assert math.isnan(float(last["z_score"]))
    assert bool(last["shock"]) is False
    assert not math.isinf(float(last["z_score"]))


def test_insufficient_history_for_short_series():
    frame = gpr_shock(_series([1, 2]), window=252)
    assert all(frame["status"] == "insufficient_history")
    assert all(math.isnan(float(z)) for z in frame["z_score"])
    assert not any(frame["shock"])


# --- Escalation and acts_ratio ---------------------------------------------


def test_escalation_boundary_0249_false_vs_025_true_prior20_only():
    # 20 priors of 100 -> prior max 100; current 124.9 -> +24.9% (False),
    # current 125.0 -> +25.0% (True, >= boundary).
    low = gpr_shock(
        _series([100.0] * 20 + [124.9]),
        window=252,
        escalation_window=20,
        escalation_threshold=0.25,
    )
    high = gpr_shock(
        _series([100.0] * 20 + [125.0]),
        window=252,
        escalation_window=20,
        escalation_threshold=0.25,
    )
    assert bool(low.iloc[-1]["escalation"]) is False
    assert bool(high.iloc[-1]["escalation"]) is True
    # current excluded: a current value equal to the prior max is not escalation
    assert bool(
        gpr_shock(_series([100.0] * 20 + [100.0]), escalation_window=20).iloc[-1]["escalation"]
    ) is False


def test_escalation_requires_full_prior_window():
    frame = gpr_shock(_series([100.0] * 5 + [200.0]), escalation_window=20)
    assert all(frame["escalation"] == False)  # noqa: E712 - pandas bool series


def test_acts_ratio_exact_and_zero_gprd_is_nan():
    series = _series([200.0, 0.0, 100.0])
    acts = _series([50.0, 10.0, 25.0])
    frame = gpr_shock(series, window=3, gpra=acts)
    assert frame.iloc[0]["acts_ratio"] == pytest.approx(0.25)
    assert math.isnan(float(frame.iloc[1]["acts_ratio"]))  # no ZeroDivisionError
    assert frame.iloc[2]["acts_ratio"] == pytest.approx(0.25)
    # without gpra the column exists but is entirely NaN
    frame_no = gpr_shock(series, window=3)
    assert all(math.isnan(float(v)) for v in frame_no["acts_ratio"])


def test_shock_signals_dataclass_maps_nan_to_none():
    signs = gpr_shock_signals(_series([10, 20, 30, 40]), window=3)
    assert len(signs) == 4
    assert signs[-1].z_score == pytest.approx(2.0)
    assert signs[-1].shock is True
    assert signs[-1].status == "ok"
    assert signs[0].z_score is None  # insufficient -> None, not NaN/inf
    assert signs[0].status == "insufficient_history"
    assert signs[0].event_time == datetime(2026, 1, 1, tzinfo=UTC)
    assert signs[0].available_at == signs[0].event_time + timedelta(days=1)


def test_shock_rejects_bad_windows():
    with pytest.raises(ValueError):
        gpr_shock(_series([1, 2, 3]), window=1)
    with pytest.raises((TypeError, ValueError)):
        gpr_shock([1, 2, 3], window=3)  # type: ignore[arg-type]


# --- fetch_gpr: transport, events, store round-trip ------------------------


def _fetchable(payload: bytes):
    return lambda url: payload  # noqa: ARG005 - injected transport


def test_fetch_builds_macro_intel_events_with_versions():
    published = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    result = fetch_gpr(
        start=START, end=END, http_get=_fetchable((HEADER + ROW1 + ROW2).encode()),
        published_at=published, source_url=SOURCE_URL, retrieved_at=RETRIEVED_AT,
    )
    assert result.errors == ()
    assert len(result.observations) == 6
    assert len(result.events) == 6
    for event in result.events:
        assert isinstance(event, IntelEvent)
        assert event.source == "gpr"
        assert event.source_version == GPR_CONNECTOR_VERSION
        assert event.entity_ids == ()
        assert event.raw["macro"] is True
        assert event.filter_version == PENDING_FILTER_VERSION
        assert event.ontology_version == ONTOLOGY_VERSION
        assert event.available_at == published
        assert event.url == SOURCE_URL
        assert event.available_at >= event.event_time


def test_fetch_transport_error_degrades_into_errors():
    def boom(url):  # noqa: ARG001
        raise RuntimeError("network down")

    result = fetch_gpr(start=START, end=END, http_get=boom, source_url=SOURCE_URL, retrieved_at=RETRIEVED_AT)
    assert result.observations == ()
    assert result.events == ()
    assert result.errors and "network down" in result.errors[0]


def test_fetch_parse_errors_are_recorded_not_raised():
    bad = (HEADER + "not-a-date,1,2,3\n" + ROW1).encode()
    result = fetch_gpr(start=START, end=END, http_get=_fetchable(bad), source_url=SOURCE_URL, retrieved_at=RETRIEVED_AT)
    assert result.errors
    assert any(o.series == "GPRD" for o in result.observations)
    assert len(result.events) == len(result.observations)


def test_fetch_sleeper_called_with_delay():
    calls = []
    payload = (HEADER + ROW1).encode()
    result = fetch_gpr(
        start=START, end=END,
        http_get=lambda url: payload,  # noqa: ARG005
        sleeper=calls.append, delay=0.25, source_url=SOURCE_URL, retrieved_at=RETRIEVED_AT,
    )
    assert calls == [0.25]
    assert len(result.observations) == 3


def test_fetch_respects_start_end_and_custom_url():
    payload = (HEADER + ROW1 + ROW2 + ROW3).encode()
    result = fetch_gpr(
        start=datetime(2026, 1, 2, tzinfo=UTC),
        end=datetime(2026, 1, 2, tzinfo=UTC),
        http_get=lambda url: payload,  # noqa: ARG005
        source_url="https://example.invalid/gpr.csv", retrieved_at=RETRIEVED_AT,
    )
    assert len(result.observations) == 3
    assert all(o.source_url == "https://example.invalid/gpr.csv" for o in result.observations)


def test_fetch_events_round_trip_through_intel_store(tmp_path):
    published = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    result = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + ROW1 + ROW2).encode()),
        published_at=published, source_url=SOURCE_URL, retrieved_at=RETRIEVED_AT,
    )
    store = IntelStore(tmp_path / "gpr.db")
    inserted = store.append(result.events)
    assert inserted == len(result.events)
    counts = store.counts()
    assert counts["events"] == len(result.events)
    # idempotent re-append inserts nothing new
    assert store.append(result.events) == 0
    # PIT gate: nothing visible before available_at, everything after
    as_of_before = published - timedelta(seconds=1)
    assert store.events_as_of(as_of_before, sources={"gpr"}) == ()
    visible = store.events_as_of(published, sources={"gpr"})
    assert len(visible) == len(result.events)
    # series readout flows through raw[series] numeric fields
    ser = store.series_as_of("GPRD", "GPRD", published)
    assert list(ser.values) == [100.0, 110.0]


def test_fetch_stores_conservative_availability_through_store(tmp_path):
    result = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + ROW1).encode()), source_url=SOURCE_URL, retrieved_at=RETRIEVED_AT,
    )
    assert all(
        o.available_at == o.event_time + timedelta(days=1)
        for o in result.observations
    )
    store = IntelStore(tmp_path / "gpr2.db")
    store.append(result.events)
    assert store.events_as_of(datetime(2026, 1, 1, tzinfo=UTC), sources={"gpr"}) == ()
    assert len(store.events_as_of(datetime(2026, 1, 2, tzinfo=UTC), sources={"gpr"})) == len(
        result.events
    )


def test_default_252_window_needs_full_history():
    # fewer than 252 priors -> insufficient even for a huge current value
    frame = gpr_shock(_series([100.0] * 100 + [5000.0]), window=252)
    assert frame.iloc[-1]["status"] == "insufficient_history"
    assert math.isnan(float(frame.iloc[-1]["z_score"]))


def test_observation_is_frozen_and_module_exports():
    obs = parse_gpr_csv((HEADER + ROW1).encode(), source_url=SOURCE_URL)[0][0]
    assert isinstance(obs, GprObservation)
    with pytest.raises(Exception):
        obs.value = 1.0  # type: ignore[misc] - frozen dataclass
    assert "fetch_gpr" in gpr_module.__all__
    assert gpr_module.UPSTREAM_GPR_XLS_URL == SOURCE_URL
    assert "ingest_gpr_events" in gpr_module.__all__


# --- Reviewer regressions (FAIL findings 2-6) ------------------------------


def test_available_at_eq_event_time_records_error_and_falls_back():
    # I1: published_at == event_time must record an error and fall back to +1d
    published = datetime(2026, 1, 1, tzinfo=UTC)
    obs, errors = parse_gpr_csv((HEADER + ROW1).encode(), published_at=published, source_url=SOURCE_URL)
    assert errors
    assert "<=" in " ".join(errors)
    for o in obs:
        assert o.event_time == datetime(2026, 1, 1, tzinfo=UTC)
        assert o.available_at == o.event_time + timedelta(days=1)
        assert o.available_at != o.event_time


def test_duplicate_date_in_one_csv_fails_closed():
    raw = (HEADER + ROW1 + "20260101,101,81,21\n" + ROW2).encode()
    obs, errors = parse_gpr_csv(raw, source_url=SOURCE_URL)
    assert any("duplicate date" in e for e in errors)
    # first occurrence wins; no duplicate (series, event_time) emitted
    keys = [(o.series, o.event_time) for o in obs]
    assert len(keys) == len(set(keys))
    assert [o.value for o in _gprd_obs(obs)] == [100.0, 110.0]


def test_revised_value_appends_cleanly_to_intel_store(tmp_path):
    retrieved = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    first = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + ROW1).encode()),
        published_at=retrieved, retrieved_at=retrieved, source_url=SOURCE_URL,
    )
    second_identical = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + ROW1).encode()),
        published_at=retrieved, retrieved_at=retrieved, source_url=SOURCE_URL,
    )
    revised = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + "20260101,999,81,21\n").encode()),
        published_at=retrieved, retrieved_at=retrieved, source_url=SOURCE_URL,
    )
    store = IntelStore(tmp_path / "gpr_rev.db")
    assert store.append(first.events) == len(first.events)
    # identical re-fetch stays 100% idempotent
    assert store.append(second_identical.events) == 0
    # revised value for same date appends cleanly as second vintage, no conflict
    assert store.append(revised.events) == len(revised.events)
    assert store.counts()["events"] == len(first.events) + len(revised.events)


def test_fetch_sleeper_defaults_to_config_api_call_delay():
    calls = []
    payload = (HEADER + ROW1).encode()
    result = fetch_gpr(
        start=START, end=END,
        http_get=lambda url: payload,  # noqa: ARG005
        sleeper=calls.append, source_url=SOURCE_URL, retrieved_at=RETRIEVED_AT,
    )
    assert calls == [float(config.API_CALL_DELAY_SECONDS)]
    assert len(result.observations) == 3


def test_real_column_names_threat_act_are_accepted():
    raw = b"DAY,GPRD,GPRD_THREAT,GPRD_ACT\n20260101,100,80,20\n"
    obs, errors = parse_gpr_csv(raw, source_url=SOURCE_URL)
    assert errors == ()
    by_series = {o.series: o.value for o in obs}
    assert by_series == {"GPRD": 100.0, "GPRT": 80.0, "GPRA": 20.0}


def test_duplicate_header_columns_rejected():
    raw = b"DAY,GPRD,GPRD,GPRT,GPRA\n20260101,100,100,80,20\n"
    obs, errors = parse_gpr_csv(raw, source_url=SOURCE_URL)
    assert obs == ()
    assert any("duplicate" in e.lower() for e in errors)
    # alias collision: GPRT + GPRD_THREAT both map to GPRT
    raw2 = b"DAY,GPRD,GPRT,GPRD_THREAT,GPRA\n20260101,100,80,80,20\n"
    obs2, errors2 = parse_gpr_csv(raw2, source_url=SOURCE_URL)
    assert obs2 == ()
    assert any("duplicate" in e.lower() for e in errors2)


def test_strict_numeric_rejects_underscore_plus_and_non_ascii():
    raw = (
        HEADER + ROW1
        + "20260102,1_0,85,25\n20260103,+5,90,30\n"
        + "20260104,١٢٣,95,35\n20260105,10.5,100,40\n"
    ).encode()
    obs, errors = parse_gpr_csv(raw, source_url=SOURCE_URL)
    assert errors
    gprd_vals = [o.value for o in _gprd_obs(obs)]
    assert gprd_vals == [100.0, 10.5]
    joined = " ".join(errors)
    assert "malformed" in joined


def test_extra_columns_and_header_only_are_rejected():
    extra = (HEADER + "20260101,100,80,20,EXTRA\n" + ROW2).encode()
    obs, errors = parse_gpr_csv(extra, source_url=SOURCE_URL)
    assert any("column count" in e for e in errors)
    # only the clean row survives
    assert [o.value for o in _gprd_obs(obs)] == [110.0]
    # header-only CSV
    obs2, errors2 = parse_gpr_csv(HEADER.encode(), source_url=SOURCE_URL)
    assert obs2 == ()
    assert any("no data rows" in e for e in errors2)


def test_binary_payload_requires_csv_conversion():
    # e.g. raw .xls bytes that are not valid UTF-8
    obs, errors = parse_gpr_csv(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1\x00\x00", source_url=SOURCE_URL)
    assert obs == ()
    assert any("binary .xls payload requires xlrd or pre-converted CSV" in e for e in errors)


def test_retrieved_at_explicit_and_never_fabricated():
    explicit = datetime(2026, 1, 15, 8, 30, tzinfo=UTC)
    result = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + ROW1).encode()),
        published_at=datetime(2026, 1, 10, tzinfo=UTC),
        retrieved_at=explicit, source_url=SOURCE_URL,
    )
    assert result.errors == ()
    assert all(e.retrieved_at == explicit for e in result.events)
    # never fabricates retrieved_at from available_at
    assert all(e.retrieved_at != e.available_at for e in result.events)
    assert all(e.retrieved_at.tzinfo is UTC for e in result.events)


# --- Defect 1: explicit retrieved_at + idempotent ingest -------------------


def test_omitting_retrieved_at_fails_loudly():
    # Required keyword: missing -> TypeError (no silent datetime.now fallback)
    with pytest.raises(TypeError):
        fetch_gpr(  # type: ignore[call-arg]
            start=START, end=END,
            http_get=_fetchable((HEADER + ROW1).encode()),
            source_url=SOURCE_URL,
        )
    with pytest.raises(TypeError):
        fetch_gpr(start=START, end=END, source_url=SOURCE_URL)  # type: ignore[call-arg]


def test_omitting_source_url_fails_loudly():
    with pytest.raises(TypeError):
        fetch_gpr(  # type: ignore[call-arg]
            start=START, end=END,
            http_get=_fetchable((HEADER + ROW1).encode()),
            retrieved_at=RETRIEVED_AT,
        )


def test_identical_refetch_same_retrieved_at_inserts_zero_via_store_append(tmp_path):
    published = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    first = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + ROW1 + ROW2).encode()),
        published_at=published, source_url=SOURCE_URL, retrieved_at=retrieved_at_stamp(),
    )
    second = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + ROW1 + ROW2).encode()),
        published_at=published, source_url=SOURCE_URL, retrieved_at=retrieved_at_stamp(),
    )
    store = IntelStore(tmp_path / "gpr_idem.db")
    assert store.append(first.events) == len(first.events)
    assert store.append(second.events) == 0


def retrieved_at_stamp():
    return datetime(2026, 1, 20, 12, 0, tzinfo=UTC)


def test_later_retrieved_at_inserts_zero_via_ingest_helper(tmp_path):
    published = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    ra1 = datetime(2026, 1, 11, 0, 0, tzinfo=UTC)
    ra2 = datetime(2026, 1, 12, 0, 0, tzinfo=UTC)
    first = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + ROW1).encode()),
        published_at=published, source_url=SOURCE_URL, retrieved_at=ra1,
    )
    # same bytes, later retrieved_at -> different retrieved_at, same event_id/triple
    second = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + ROW1).encode()),
        published_at=published, source_url=SOURCE_URL, retrieved_at=ra2,
    )
    assert first.events[0].event_id == second.events[0].event_id
    assert first.events[0].retrieved_at != second.events[0].retrieved_at
    store = IntelStore(tmp_path / "gpr_ingest.db")
    assert ingest_gpr_events(store, first.events) == len(first.events)
    # helper skips even though retrieved_at is newer (unlike raw store.append)
    assert ingest_gpr_events(store, second.events) == 0
    assert store.counts()["events"] == len(first.events)


def test_revised_value_appends_cleanly_via_ingest_helper(tmp_path):
    published = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    ra = datetime(2026, 1, 11, 0, 0, tzinfo=UTC)
    first = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + ROW1).encode()),
        published_at=published, source_url=SOURCE_URL, retrieved_at=ra,
    )
    revised = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable((HEADER + "20260101,999,81,21\n").encode()),
        published_at=published, source_url=SOURCE_URL, retrieved_at=ra,
    )
    store = IntelStore(tmp_path / "gpr_revised_ingest.db")
    assert ingest_gpr_events(store, first.events) == len(first.events)
    assert ingest_gpr_events(store, revised.events) == len(revised.events)
    assert store.counts()["events"] == len(first.events) + len(revised.events)
    # re-ingesting the original still inserts 0
    assert ingest_gpr_events(store, first.events) == 0


# --- Defect 2: real .xls upstream, binary detection ------------------------


def test_upstream_url_is_real_xls_not_dead_csv():
    assert UPSTREAM_GPR_XLS_URL.endswith("data_gpr_daily_recent.xls")
    # the old fabricated .csv endpoint must be gone
    assert not UPSTREAM_GPR_XLS_URL.endswith(".csv")
    assert not hasattr(gpr_module, "DEFAULT_GPR_URL")


def test_binary_xls_requires_xlrd_or_csv():
    obs, errors = parse_gpr_csv(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1\x00\x00", source_url=SOURCE_URL)
    assert obs == ()
    assert any("binary .xls payload requires xlrd or pre-converted CSV" in e for e in errors)
    # fetch path also degrades into errors, never raises
    result = fetch_gpr(
        start=START, end=END,
        http_get=_fetchable(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1\x00\x00"),
        source_url=SOURCE_URL, retrieved_at=RETRIEVED_AT,
    )
    assert result.observations == ()
    assert result.events == ()
    assert any("binary .xls payload requires xlrd or pre-converted CSV" in e for e in result.errors)


