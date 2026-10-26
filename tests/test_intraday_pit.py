"""SPEC-W1-08 (P0-A) + SPEC-W1-07 coverage: true intraday point-in-time bars.

The tactical executor used to size orders off a daily close (or nothing at all)
because the store only held one daily-close record per symbol. These tests pin
the replacement contract:

    event_time   = bar start
    available_at = bar start + bar duration   (knowable only at completion)

so an in-progress bar can never leak, and a fresh completed bar — not yesterday's
close — is what prices an order.

No network: `src.data.fetch_bars` is monkeypatched in every ingestion test.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import config
from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.macro import _daily_bar_records, _intraday_bar_records
from src.portfolio_manager import PortfolioSnapshot
from src.tactical_executor import (
    compute_tactical_signal,
    convert_weight_delta_to_order_intent,
)

UTC = timezone.utc
DAY_START = datetime(2026, 3, 10, tzinfo=UTC)


def _bars(
    *,
    start: datetime = DAY_START + timedelta(hours=17),
    closes: tuple[float, ...] = (200.0, 201.0, 202.5, 204.0),
    freq: str = "1h",
    tz: str | None = "UTC",
    vwap: bool = True,
    volume: tuple[float, ...] | None = None,
    with_nan_close: int | None = None,
) -> pd.DataFrame:
    index = pd.date_range(start, periods=len(closes), freq=freq, tz=tz)
    close = pd.Series(closes, index=index, dtype="float64")
    if with_nan_close is not None:
        close.iloc[with_nan_close] = np.nan
    volumes = volume or tuple(1000.0 + 100.0 * i for i in range(len(closes)))
    frame = pd.DataFrame(
        {
            "open": close - 0.5,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": pd.Series(volumes, index=index, dtype="float64"),
        },
        index=index,
    )
    if vwap:
        frame["vwap"] = close - 0.25
    return frame


@pytest.fixture
def patched_bars(monkeypatch):
    """Return a setter that installs a bars frame for every symbol fetch."""

    def _install(frame: pd.DataFrame):
        monkeypatch.setattr(
            "src.data.fetch_bars", lambda symbol, *a, **kw: frame.copy()
        )
        return frame

    return _install


def _ingest(store: PointInTimeFeatureStore, records) -> None:
    assert store.upsert_records(records) == len(records)


# ---------------------------------------------------------------------------
# Ingestion contract
# ---------------------------------------------------------------------------


def test_intraday_records_have_bar_completion_availability(patched_bars) -> None:
    frame = patched_bars(_bars())
    records, errors = _intraday_bar_records(
        symbols=["AAPL"],
        start=DAY_START,
        end=DAY_START + timedelta(days=1),
    )

    assert errors == []
    by_field: dict[str, list[PointInTimeRecord]] = {}
    for rec in records:
        by_field.setdefault(rec.field, []).append(rec)

    assert set(by_field) == {"close", "open", "high", "low", "volume", "vwap"}
    for field, recs in by_field.items():
        assert len(recs) == len(frame)
        for rec in recs:
            assert rec.source == "alpaca"
            assert rec.entity_id == "AAPL"
            # I2: event_time is the bar START, availability its COMPLETION.
            assert rec.available_at == rec.event_time + timedelta(hours=1)
            assert rec.revision_id == f"AAPL:{rec.event_time.isoformat()}"
    # I3: daily and intraday revision ids can never collide.
    assert not any(rec.revision_id.count(":") == 0 for rec in records)
    assert len({(r.field, r.revision_id) for r in records}) == len(records)


def test_intraday_bar_invisible_before_completion(patched_bars) -> None:
    patched_bars(_bars())
    records, _errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, [r for r in records if r.field == "close"])

    last_bar_start = DAY_START + timedelta(hours=20)
    completion = last_bar_start + timedelta(hours=1)

    mid_bar = store.query_asof(
        entity_ids=["AAPL"], fields=["close"], as_of=completion - timedelta(seconds=1)
    )
    assert mid_bar.loc["AAPL", "close"] == 202.5  # the 19:00 bar only

    complete = store.query_asof(
        entity_ids=["AAPL"], fields=["close"], as_of=completion
    )
    assert complete.loc["AAPL", "close"] == 204.0


def test_duplicate_bar_timestamps_collapse_to_one_record(patched_bars) -> None:
    frame = _bars()
    duplicated = pd.concat([frame, frame.iloc[[1]]]).sort_index(kind="mergesort")
    patched_bars(duplicated)

    records, errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )

    assert errors == []
    close_records = [r for r in records if r.field == "close"]
    assert len(close_records) == 4  # one per distinct (event_time, revision_id)
    # One record per (event_time, revision_id) BAR and one per (field, revision)
    keep: set[tuple[str, str]] = set()
    for rec in records:
        rec_key = (rec.field, rec.revision_id)
        assert rec_key not in keep  # a field is never emitted twice for a bar
        keep.add(rec_key)
    assert len({(r.event_time, r.revision_id) for r in records}) == 4


def test_nan_close_bar_is_skipped_and_counted(patched_bars) -> None:
    patched_bars(_bars(with_nan_close=2))

    records, errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )

    assert any("non-finite close" in message for message in errors)
    assert len([r for r in records if r.field == "close"]) == 3
    # The skipped bar contributes no field at all — never a NaN feature.
    skipped_start = DAY_START + timedelta(hours=19)
    assert not any(r.event_time == skipped_start for r in records)
    assert all(np.isfinite(float(r.value)) for r in records)


def test_naive_bar_index_is_normalized_to_utc(patched_bars) -> None:
    patched_bars(_bars(tz=None))
    records, errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )

    assert errors == []
    assert records[0].event_time.tzinfo is not None
    assert records[0].event_time.utcoffset() == timedelta(0)
    assert records[0].event_time == DAY_START + timedelta(hours=17)


def test_mixed_timezone_bar_index_is_an_error_not_a_silent_coercion(
    monkeypatch,
) -> None:
    index = pd.Index(
        [
            datetime(2026, 3, 10, 17, tzinfo=UTC),
            datetime(2026, 3, 10, 18, tzinfo=timezone(timedelta(hours=-5))),
        ]
    )
    mixed = pd.DataFrame(
        {"close": [200.0, 201.0], "open": [199.0, 200.0]}, index=index
    )
    monkeypatch.setattr("src.data.fetch_bars", lambda symbol, *a, **kw: mixed)

    records, errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )

    assert records == []
    assert any("mixed timezones" in message for message in errors)


def test_intraday_records_respect_the_requested_window(patched_bars) -> None:
    patched_bars(_bars())
    records, _errors = _intraday_bar_records(
        symbols=["AAPL"],
        start=DAY_START + timedelta(hours=18),
        end=DAY_START + timedelta(hours=19),
    )
    assert {r.event_time for r in records} == {
        DAY_START + timedelta(hours=18),
        DAY_START + timedelta(hours=19),
    }


def test_config_bar_duration_drives_available_at(patched_bars, monkeypatch) -> None:
    """``config.INTRADAY_BAR_DURATION`` — not a hardcoded 1h — sets availability.

    The bar duration is the only thing standing between an in-progress bar and a
    leaked close, so the ingestion default must come from config instead of a
    duplicated literal. A 30-minute series must therefore become knowable 30
    minutes after the bar start (and never 1h later / earlier).
    """
    monkeypatch.setattr(config, "INTRADAY_BAR_DURATION", "30min")
    patched_bars(_bars(freq="30min"))

    records, errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )

    assert errors == []
    assert records
    assert all(
        rec.available_at == rec.event_time + timedelta(minutes=30) for rec in records
    )


def test_config_max_lookback_bars_retains_most_recent_bars(
    patched_bars, monkeypatch
) -> None:
    """``config.MAX_INTRADAY_LOOKBACK_BARS`` caps ingestion to the newest bars."""
    closes = tuple(100.0 + i for i in range(10))
    patched_bars(_bars(closes=closes))
    monkeypatch.setattr(config, "MAX_INTRADAY_LOOKBACK_BARS", 3)

    records, errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )

    assert errors == []
    close_records = sorted(
        (r for r in records if r.field == "close"), key=lambda r: r.event_time
    )
    # Bars run DAY_START+17h..+24h (closes 100..107); only the NEWEST 3 survive.
    assert [r.value for r in close_records] == [105.0, 106.0, 107.0]
    assert [r.event_time for r in close_records] == [
        DAY_START + timedelta(hours=22),
        DAY_START + timedelta(hours=23),
        DAY_START + timedelta(hours=24),
    ]
    # Every field is retained for exactly those bars -- no partial bar.
    assert len(records) == 3 * 6  # close/open/high/low/volume/vwap


def test_intraday_snapshot_respects_config_bar_cap(patched_bars, monkeypatch) -> None:
    """Serving side caps the bar series to ``MAX_INTRADAY_LOOKBACK_BARS`` too.

    Ingestion and serving must agree on the window: with a 3-bar cap,
    ``ret_5m`` is computed from those 3 bars (fallback branch) rather than from
    the full history, so a generous lookback can never widen the features.
    """
    closes = (100.0, 101.0, 102.0, 103.0, 104.0, 105.0)
    patched_bars(_bars(closes=closes))
    monkeypatch.setattr(config, "MAX_INTRADAY_LOOKBACK_BARS", 3)

    records, _errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, records)

    # All six bars (17:00..22:00) are complete at 23:00.
    snapshot = store.build_intraday_snapshot(
        symbols=["AAPL"],
        as_of=DAY_START + timedelta(hours=23),
        lookback_minutes=600,
    )
    row = snapshot.frame.loc["AAPL"]

    assert row["last_price"] == pytest.approx(105.0)
    # 3 bars => the short-lookback fallback (close[-1]/close[0]-1) over the CAP.
    assert row["ret_5m"] == pytest.approx(105.0 / 103.0 - 1.0)


def test_daily_and_intraday_records_coexist(patched_bars, monkeypatch) -> None:
    frame = patched_bars(
        _bars(start=DAY_START + timedelta(hours=9), closes=(100.0, 110.0, 120.0))
    )
    monkeypatch.setattr("src.data.fetch_bars", lambda symbol, *a, **kw: frame.copy())

    daily, daily_errors = _daily_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )
    intraday, intraday_errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )
    assert daily_errors == [] and intraday_errors == []

    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, daily + intraday)

    assert len(daily) == 1
    assert store.record_count == 1 + len(intraday)
    # Distinct vintages for the same symbol: no overwrite.
    daily_revision = daily[0].revision_id
    intraday_revisions = {r.revision_id for r in intraday}
    assert daily_revision not in intraday_revisions

    # `_series` keeps the latest vintage per event_time and is time-ordered.
    as_of = DAY_START + timedelta(days=1)
    series = store._series(entity_id="AAPL", field="close", as_of=as_of)
    assert len(series) == 4  # 3 bar starts + 1 daily completion stamp
    assert series.index.is_monotonic_increasing
    assert float(series.iloc[-1]) == 120.0


# ---------------------------------------------------------------------------
# Serving contract
# ---------------------------------------------------------------------------


def test_intraday_snapshot_populates_last_price_over_120m(patched_bars) -> None:
    patched_bars(_bars())
    records, _errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, records)

    as_of = DAY_START + timedelta(hours=21)  # last bar completed
    snapshot = store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=as_of, lookback_minutes=240
    )
    features = snapshot.frame.loc["AAPL"]

    assert features["last_price"] == 204.0
    assert np.isfinite(features["ret_1m"])
    assert np.isfinite(features["ret_5m"])  # 4 bars -> falls back to close[0]
    assert features["ret_5m"] == pytest.approx(204.0 / 200.0 - 1.0)
    assert np.isfinite(features["realized_vol_30m"])
    assert np.isfinite(features["realized_vol_60m"])
    assert features["bar_range_bps"] == pytest.approx(
        (205.0 - 203.0) / 204.0 * 1e4
    )
    assert features["vwap_distance"] == pytest.approx(204.0 / 203.75 - 1.0)
    assert 0.0 <= features["volume_percentile"] <= 1.0
    # No quote provider -> the missing indicator is explicit, not a zero spread.
    assert features["spread_bps_missing"] == 1.0


def test_intraday_snapshot_never_uses_incomplete_bar(patched_bars) -> None:
    patched_bars(_bars())
    records, _errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, records)

    # Mid-bar on the 20:00 bar: its close (204.0) is NOT knowable yet.
    as_of = DAY_START + timedelta(hours=20, minutes=30)
    snapshot = store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=as_of, lookback_minutes=240
    )
    features = snapshot.frame.loc["AAPL"]

    assert features["last_price"] == 202.5  # the 19:00 bar, completed at 20:00
    assert features["last_price"] != 204.0
    assert features["price_age_seconds"] == pytest.approx(1800.0)


def test_intraday_snapshot_reports_age_and_survives_missing_quotes(
    patched_bars,
) -> None:
    patched_bars(_bars(vwap=False))
    records, _errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, records)

    as_of = DAY_START + timedelta(hours=21, minutes=5)
    features = store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=as_of, lookback_minutes=240
    ).frame.loc["AAPL"]

    assert features["last_price"] == 204.0
    assert features["price_age_seconds"] == pytest.approx(300.0)  # 21:05 - 21:00
    assert features["vwap_distance_missing"] == 1.0
    assert features["spread_bps_missing"] == 1.0
    assert features["order_flow_imbalance_missing"] == 1.0


def test_snapshot_without_bars_keeps_last_price_nan(monkeypatch) -> None:
    store = PointInTimeFeatureStore(":mem:")
    snapshot = store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=DAY_START, lookback_minutes=120
    )
    assert np.isnan(snapshot.frame.loc["AAPL", "last_price"])


def test_equity_friday_bar_is_not_fresh_on_sunday(patched_bars) -> None:
    """Adversarial: session gaps must not present a Friday bar as Sunday-fresh."""

    friday = datetime(2026, 3, 13, 20, tzinfo=UTC)  # a Friday
    assert friday.weekday() == 4
    patched_bars(_bars(start=friday, closes=(100.0,)))
    records, _errors = _intraday_bar_records(
        symbols=["AAPL"],
        start=friday,
        end=friday + timedelta(days=3),
    )
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, records)

    sunday = friday + timedelta(days=2)
    snapshot = store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=sunday, lookback_minutes=120
    )
    features = snapshot.frame.loc["AAPL"]

    assert np.isnan(features["last_price"])  # the lookback window excludes Friday

    report = store.coverage_report(
        ["AAPL"],
        as_of=sunday,
        max_staleness_seconds=config.MAX_DATA_STALENESS_SECONDS,
    )
    assert report["AAPL"]["has_price"] is True  # the value exists ...
    assert report["AAPL"]["is_fresh"] is False  # ... but it is not fresh


def test_order_priced_off_fresh_bar_not_yesterday_close(patched_bars) -> None:
    """The exec path: price comes from the freshest completed intraday bar.

    A stale daily close for the previous session exists in the same store with a
    very different price, so pricing off it would be immediately visible in the
    order quantity.
    """

    yesterday_close = 50.0
    fresh_closes = (200.0, 201.0, 202.0, 205.0)
    frame = patched_bars(_bars(closes=fresh_closes))

    store = PointInTimeFeatureStore(":mem:")
    store.upsert_records(
        [
            PointInTimeRecord(
                event_time=DAY_START - timedelta(hours=3),  # yesterday 21:00
                available_at=DAY_START - timedelta(hours=3),
                source="alpaca",
                entity_id="AAPL",
                field="close",
                value=yesterday_close,
                revision_id="daily",
            )
        ]
    )
    intraday, _errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )
    _ingest(store, intraday)

    as_of = DAY_START + timedelta(hours=21)
    # A 24h lookback keeps BOTH the daily close and today's bars eligible, so
    # the assertion really is about ordering, not about window exclusion.
    features = store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=as_of, lookback_minutes=24 * 60
    ).frame.loc["AAPL"]

    assert features["last_price"] == 205.0
    assert features["last_price"] != yesterday_close
    assert features["price_age_seconds"] == 0.0
    assert features["price_age_seconds"] <= config.MAX_DATA_STALENESS_SECONDS

    snapshot = PortfolioSnapshot(
        as_of=as_of,
        equity=100_000.0,
        cash=100_000.0,
        positions={},
        internal_weights={},
        gross_exposure=0.0,
        net_exposure=0.0,
        realized_pnl=0.0,
        unrealized_pnl=0.0,
    )
    signal = compute_tactical_signal(symbol="AAPL", intraday_features=features)
    intent = convert_weight_delta_to_order_intent(
        symbol="AAPL",
        delta_weight=0.10,
        snapshot=snapshot,
        latest_price=float(features["last_price"]),
        signal=signal,
    )

    assert intent is not None
    notional = min(0.10 * snapshot.equity, config.MAX_POSITION_SIZE)
    from src.guardrails import clamp_position_size

    assert intent.quantity == clamp_position_size(notional, 205.0)
    assert intent.quantity != clamp_position_size(notional, yesterday_close)
    assert len(frame) == 4


# ---------------------------------------------------------------------------
# SPEC-W1-07 coverage report
# ---------------------------------------------------------------------------


def _close_record(at: datetime, value: float, *, revision: str = "r") -> PointInTimeRecord:
    return PointInTimeRecord(
        event_time=at,
        available_at=at,
        source="alpaca",
        entity_id="AAPL",
        field="close",
        value=value,
        revision_id=revision,
    )


def test_coverage_report_reports_freshness_and_fields() -> None:
    store = PointInTimeFeatureStore(":mem:")
    store.upsert_records(
        [
            _close_record(DAY_START, 100.0),
            PointInTimeRecord(
                event_time=DAY_START,
                available_at=DAY_START,
                source="fred",
                entity_id="AAPL",
                field="yield",
                value=4.1,
                revision_id="fred-1",
            ),
        ]
    )

    as_of = DAY_START + timedelta(seconds=300)
    report = store.coverage_report(
        ["AAPL", "MSFT"],
        as_of=as_of,
        fields=("close", "yield"),
        max_staleness_seconds=900,
    )

    aapl = report["AAPL"]
    assert aapl["last_available_at"] == DAY_START
    assert aapl["age_seconds"] == pytest.approx(300.0)
    assert aapl["has_price"] is True
    assert set(aapl["fields_present"]) == {"close", "yield"}
    assert aapl["is_fresh"] is True

    msft = report["MSFT"]
    assert msft["last_available_at"] is None
    assert msft["age_seconds"] is None
    assert msft["has_price"] is False
    assert tuple(msft["fields_present"]) == ()
    assert msft["is_fresh"] is False


def test_coverage_report_stale_price_is_not_fresh() -> None:
    store = PointInTimeFeatureStore(":mem:")
    store.upsert_records([_close_record(DAY_START, 100.0)])

    report = store.coverage_report(
        ["AAPL"],
        as_of=DAY_START + timedelta(seconds=2 * 900),
        max_staleness_seconds=900,
    )

    assert report["AAPL"]["has_price"] is True
    assert report["AAPL"]["age_seconds"] == pytest.approx(1800.0)
    assert report["AAPL"]["is_fresh"] is False


def test_coverage_report_ignores_records_from_the_future() -> None:
    store = PointInTimeFeatureStore(":mem:")
    store.upsert_records([_close_record(DAY_START + timedelta(hours=1), 100.0)])

    report = store.coverage_report(["AAPL"], as_of=DAY_START, max_staleness_seconds=900)

    assert report["AAPL"]["has_price"] is False
    assert report["AAPL"]["last_available_at"] is None
    assert report["AAPL"]["is_fresh"] is False


def test_coverage_report_without_threshold_only_requires_data() -> None:
    store = PointInTimeFeatureStore(":mem:")
    store.upsert_records([_close_record(DAY_START, 100.0)])

    old = store.coverage_report(["AAPL"], as_of=DAY_START + timedelta(days=30))
    empty = store.coverage_report(["NOPE"], as_of=DAY_START + timedelta(days=30))

    assert old["AAPL"]["is_fresh"] is True
    assert empty["NOPE"]["is_fresh"] is False


# ---------------------------------------------------------------------------
# Build-pass integration (populate_feature_store)
# ---------------------------------------------------------------------------


class _FakeFred:
    """Offline FRED double: one record, no network."""

    source_name = "fred"

    def __init__(self) -> None:
        self.result = type("R", (), {"errors": []})()

    def fetch_series(self, *, series_ids, start, end):
        return [
            PointInTimeRecord(
                event_time=start,
                available_at=start,
                source="fred",
                entity_id="US10Y",
                field="yield",
                value=4.5,
                revision_id="fred-test",
            )
        ]


def test_populate_feature_store_bounds_intraday_window_and_fetches_once(
    monkeypatch, tmp_path
) -> None:
    """Daily + intraday records coexist, with ONE vendor fetch per symbol.

    The intraday ingest window is bounded (bars older than the tactical lookback
    can never be used), and the two record builders share one fetch so a build
    does not double the rate-limited HTTP traffic.
    """
    from src.macro import INTRADAY_INGEST_DAYS, populate_feature_store

    end = pd.Timestamp.now(tz="UTC").floor("h")
    periods = 24 * 30  # 30 days of hourly bars
    index = pd.date_range(end=end, periods=periods, freq="1h", tz="UTC")
    bars = pd.DataFrame(
        {
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": [100.0 + (i % 5) * 0.5 for i in range(periods)],
            "volume": [1000.0 + i for i in range(periods)],
        },
        index=index,
    )
    calls: list[str] = []

    def fake_fetch(symbol, *args, **kwargs):
        calls.append(symbol)
        return bars.copy()

    monkeypatch.setattr("src.data.fetch_bars", fake_fetch)

    store = PointInTimeFeatureStore(str(tmp_path / "feature_store"))
    summary = populate_feature_store(
        store,
        symbols=["AAPL"],
        lookback_days=60,
        include_edgar=False,
        connectors={"fred": _FakeFred()},
    )

    assert calls == ["AAPL"]  # one fetch shared by both builders
    assert summary["by_source"]["alpaca"] > 0

    intraday_bars = [
        rec
        for rec in store._by_key.values()  # noqa: SLF001 - structural assertion
        if rec.field == "volume" and rec.entity_id == "AAPL"
    ]
    window = timedelta(days=float(INTRADAY_INGEST_DAYS))
    assert intraday_bars  # intraday records were ingested
    assert len(intraday_bars) <= int(window.total_seconds() // 3600) + 1
    assert all(rec.event_time >= end - window for rec in intraday_bars)

    # Daily closes are retained alongside the intraday bars: daily revision ids
    # are date-only, intraday ones are "<symbol>:<bar start>".
    closes = [
        rec
        for rec in store._by_key.values()  # noqa: SLF001
        if rec.source == "alpaca" and rec.field == "close"
    ]
    daily_closes = [r for r in closes if ":" not in str(r.revision_id)]
    intraday_closes = [r for r in closes if ":" in str(r.revision_id)]
    assert len(daily_closes) >= 2  # 30 days of history
    assert len(intraday_closes) == len(intraday_bars)
    assert all(r.available_at == r.event_time for r in daily_closes)
