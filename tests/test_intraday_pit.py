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

import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import config
from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.fifo import FIFOInventory
from src.guardrails import RiskLimits, RiskState, RiskStateMachine
from src.macro import _daily_bar_records, _intraday_bar_records
from src.portfolio_manager import PortfolioManager, PortfolioSnapshot
from src.strategist import AllocationMatrix, TargetAllocation
from src.tactical_executor import (
    TacticalExecutor,
    compute_tactical_signal,
    convert_weight_delta_to_order_intent,
)
from tests.conftest import MockBroker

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
    # The LATEST bar's traded volume is a real feature (the executor's
    # participation cap reads it), never a derived percentile.
    assert features["bar_volume"] == pytest.approx(1300.0)
    assert features["bar_volume_missing"] == 0.0
    # No quote provider -> the missing indicator is explicit, not a zero spread.
    assert features["spread_bps_missing"] == 1.0


def test_intraday_snapshot_bar_volume_is_the_latest_eligible_bar(patched_bars) -> None:
    """``bar_volume`` is point-in-time: it never reports an incomplete bar."""
    patched_bars(_bars(volume=(900.0, 1100.0, 1300.0, 1700.0)))
    records, _errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, records)

    # Last COMPLETED bar is the 20:00 one (volume 1700), so that is the volume.
    at_close = store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=DAY_START + timedelta(hours=21), lookback_minutes=240
    ).frame.loc["AAPL"]
    assert at_close["bar_volume"] == pytest.approx(1700.0)

    # Mid-bar on the 20:00 bar: its volume is not knowable yet -> 1300.
    mid_bar = store.build_intraday_snapshot(
        symbols=["AAPL"],
        as_of=DAY_START + timedelta(hours=20, minutes=30),
        lookback_minutes=240,
    ).frame.loc["AAPL"]
    assert mid_bar["bar_volume"] == pytest.approx(1300.0)


def test_intraday_snapshot_without_volume_bars_flags_bar_volume_missing(
    patched_bars,
) -> None:
    """A store with no volume history reports UNKNOWN volume, not 0 traded."""
    frame = _bars().drop(columns=["volume"])
    patched_bars(frame)
    records, _errors = _intraday_bar_records(
        symbols=["AAPL"], start=DAY_START, end=DAY_START + timedelta(days=1)
    )
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, records)

    features = store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=DAY_START + timedelta(hours=21), lookback_minutes=240
    ).frame.loc["AAPL"]

    assert features["bar_volume_missing"] == 1.0
    # The store's NaN fill is 0.0 -- that is why the ``_missing`` indicator is
    # authoritative: the executor must read the pair, never the fill alone.
    assert features["bar_volume"] == 0.0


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
    # SPEC-W2-04 I2: an entry is limit-priced from a PASSING breakdown, so the
    # executor's own hurdle verdict is supplied here.
    from src.edge import evaluate_net_edge

    reference = float(features["last_price"])
    half = 2.0 / 2.0 / 10_000.0
    edge = evaluate_net_edge(
        expected_return=0.05,
        horizon_days=1,
        reference_price=reference,
        bid=reference * (1.0 - half),
        ask=reference * (1.0 + half),
        atr_bps=None,
        urgency=1.0,
        symbol="AAPL",
        quote_age_seconds=0.0,
    )
    assert edge.allowed is True
    intent = convert_weight_delta_to_order_intent(
        symbol="AAPL",
        delta_weight=0.10,
        snapshot=snapshot,
        latest_price=reference,
        signal=signal,
        edge=edge,
    )

    assert intent is not None
    notional = min(0.10 * snapshot.equity, config.MAX_POSITION_SIZE)
    from src.guardrails import clamp_position_size

    # SPEC-W2-04 I2: sized against the LIMIT the entry may pay (a marketable
    # limit above the reference price), so the notional never exceeds the cap.
    assert intent.quantity == clamp_position_size(notional, intent.limit_price)
    assert intent.quantity * intent.limit_price <= notional + 1e-9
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


# ---------------------------------------------------------------------------
# SPEC-W1-08: daily vs. intraday resolution (mixed-store regression)
# ---------------------------------------------------------------------------
# ``_daily_bar_records`` and ``_intraday_bar_records`` both emit
# source='alpaca', field='close'. ``_series`` used to merge every vintage for
# (entity_id, field), so once hourly bars were in the store ``ret_20`` in
# ``build_interday_snapshot`` became a 20-HOUR return and ``horizon=5`` in
# ``build_forward_return_labels`` became a 5-HOUR label. These tests pin the
# resolution split: interday features/labels are DAILY, intraday snapshots still
# see every hourly bar.

_MIXED_START = datetime(2026, 1, 1, tzinfo=UTC)  # 30 consecutive UTC days
_MIXED_DAYS = 30
_MIXED_BARS = 48  # config.MAX_INTRADAY_LOOKBACK_BARS


def _mixed_daily_close_records(symbol: str = "AAPL", days: int = _MIXED_DAYS):
    """Daily-close records laid out exactly like ``_daily_bar_records``.

    event_time = last bar completion of the UTC date (20:00 UTC here) and
    revision_id = the date only (``'YYYY-MM-DD'``), i.e. no ``'T'``: that is the
    ONLY thing telling a daily close apart from an hourly bar.

    Each day also carries a contemporaneous bid/ask record: a close is a PRICE,
    not an executable quote, and the SPEC-W2-04 hurdle refuses an entry whose
    book is unknown (``missing_quote``).
    """
    records = []
    for i in range(days):
        day = _MIXED_START + timedelta(days=i)
        stamp = day + timedelta(hours=20)
        records.append(
            PointInTimeRecord(
                event_time=stamp,
                available_at=stamp,
                source="alpaca",
                entity_id=symbol,
                field="close",
                value=100.0 + i,
                revision_id=day.date().isoformat(),
            )
        )
        for field, value in (("bid", 99.99 + i), ("ask", 100.01 + i)):
            records.append(
                PointInTimeRecord(
                    event_time=stamp,
                    available_at=stamp,
                    source="alpaca",
                    entity_id=symbol,
                    field=field,
                    value=value,
                    revision_id=f"quote-{day.isoformat()}",
                )
            )
    return records


def _mixed_intraday_bar_records(
    symbol: str = "AAPL",
    *,
    as_of: datetime,
    bars: int = _MIXED_BARS,
):
    """Hourly bars ending exactly at ``as_of`` (last bar's completion)."""
    records: list[PointInTimeRecord] = []
    for i in range(bars):
        bar_start = as_of - timedelta(hours=bars - i)
        close = 1000.0 + 0.5 * i
        for field, value in (
            ("close", close),
            ("high", close + 2.0),
            ("low", close - 2.0),
            ("volume", 5000.0 + i),
        ):
            records.append(
                PointInTimeRecord(
                    event_time=bar_start,
                    available_at=bar_start + timedelta(hours=1),
                    source="alpaca",
                    entity_id=symbol,
                    field=field,
                    value=value,
                    revision_id=f"{symbol}:{bar_start.isoformat()}",
                )
            )
    return records


def test_mixed_daily_and_intraday_store_preserves_daily_interday_features_and_5day_labels() -> None:
    """A store holding BOTH record kinds must keep interday semantics DAILY."""
    from src.validation import build_forward_return_labels

    as_of = _MIXED_START + timedelta(days=_MIXED_DAYS - 1, hours=20)
    daily = _mixed_daily_close_records()
    intraday = _mixed_intraday_bar_records(as_of=as_of)

    daily_only_store = PointInTimeFeatureStore(":mem:")
    _ingest(daily_only_store, daily)
    mixed_store = PointInTimeFeatureStore(":mem:")
    _ingest(mixed_store, daily + intraday)
    assert mixed_store.record_count > daily_only_store.record_count

    # (a) close_panel: exactly ONE row per (symbol, UTC calendar date) -- never
    # hourly rows, and the daily close values win over any bar close.
    panel = mixed_store.close_panel(universe=["AAPL"], end=as_of, lookback_days=400)
    assert list(panel.columns) == ["timestamp", "symbol", "close"]
    assert len(panel) == _MIXED_DAYS
    calendar_dates = pd.to_datetime(panel["timestamp"], utc=True).dt.date
    assert calendar_dates.nunique() == _MIXED_DAYS
    assert not calendar_dates.duplicated().any()
    assert panel["close"].to_numpy().tolist() == [100.0 + i for i in range(_MIXED_DAYS)]
    # The last bar close (1023.5) must NOT become the last daily close.
    assert float(panel["close"].iloc[-1]) == 129.0

    # return_panel uses the same daily resolution (29 one-day returns).
    returns = mixed_store.return_panel(universe=["AAPL"], as_of=as_of)
    assert len(returns) == _MIXED_DAYS - 1
    assert pd.DatetimeIndex(returns.index).date.tolist() == [
        (_MIXED_START + timedelta(days=i + 1)).date() for i in range(_MIXED_DAYS - 1)
    ]

    # (b) build_interday_snapshot: ret_20 is the 20-DAY return, identical with
    # and without the hourly bars present in the store.
    mixed_snapshot = mixed_store.build_interday_snapshot(
        universe=["AAPL"], as_of=as_of, news_tau=timedelta(days=7)
    )
    daily_snapshot = daily_only_store.build_interday_snapshot(
        universe=["AAPL"], as_of=as_of, news_tau=timedelta(days=7)
    )
    expected_ret_20 = 129.0 / 109.0 - 1.0
    assert mixed_snapshot.frame.loc["AAPL", "ret_20"] == pytest.approx(expected_ret_20)
    assert mixed_snapshot.frame.loc["AAPL", "ret_20"] == pytest.approx(
        daily_snapshot.frame.loc["AAPL", "ret_20"]
    )
    # Per-day volatility is equally unaffected by the extra hourly bars.
    mixed_vol = mixed_snapshot.frame.loc["AAPL", "vol_20"]
    assert np.isfinite(mixed_vol)
    assert mixed_vol == pytest.approx(
        daily_snapshot.frame.loc["AAPL", "vol_20"], rel=1e-12
    )

    # (c) horizon=5 spans 5 DAYS, never 5 hourly bars.
    labels = build_forward_return_labels(panel, horizons=(5,), benchmark_symbol=None)
    assert len(labels) == _MIXED_DAYS - 5  # 25 rows have a known future price
    span = pd.to_datetime(labels["label_end_time_5"], utc=True) - pd.to_datetime(
        labels["timestamp"], utc=True
    )
    assert (span == pd.Timedelta(days=5)).all()
    first_close = float(panel["close"].iloc[0])
    sixth_close = float(panel["close"].iloc[5])
    assert float(labels["fwd_return_5"].iloc[0]) == pytest.approx(
        sixth_close / first_close - 1.0
    )

    # (d) The intraday snapshot on the SAME store still sees every hourly bar.
    intraday_features = mixed_store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=as_of, lookback_minutes=_MIXED_BARS * 60
    ).frame.loc["AAPL"]
    bar_closes = [1000.0 + 0.5 * i for i in range(_MIXED_BARS)]
    assert intraday_features["last_price"] == pytest.approx(bar_closes[-1])
    assert intraday_features["ret_1m"] == pytest.approx(
        bar_closes[-1] / bar_closes[-2] - 1.0
    )
    assert intraday_features["ret_5m"] == pytest.approx(
        bar_closes[-1] / bar_closes[-6] - 1.0
    )
    assert intraday_features["bar_range_bps"] == pytest.approx(
        (bar_closes[-1] + 2.0 - (bar_closes[-1] - 2.0)) / bar_closes[-1] * 1e4
    )
    assert intraday_features["price_age_seconds"] == 0.0


def test_intraday_only_symbol_is_resampled_to_one_close_per_utc_day() -> None:
    """No daily record for a symbol => daily resolution collapses to 1 row/day.

    The fallback must keep the symbol usable (last completed bar of each UTC
    date) instead of dropping it, and it must still be ONE row per day.
    """
    as_of = _MIXED_START + timedelta(days=2, hours=19)
    intraday = _mixed_intraday_bar_records(as_of=as_of, bars=48)  # 3 UTC dates

    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, intraday)

    panel = store.close_panel(universe=["AAPL"], end=as_of, lookback_days=10)
    dates = pd.to_datetime(panel["timestamp"], utc=True).dt.date
    assert len(panel) == 3
    assert dates.nunique() == 3
    assert not dates.duplicated().any()
    # One observation per UTC date: the LAST COMPLETED bar of that date.
    # 48 bars ending 2026-01-03T19:00 span 5 bars on Jan 1 (19:00-23:00), 24 on
    # Jan 2 and 19 on Jan 3, so the retained bars are offsets 4, 28 and 47.
    assert [float(v) for v in panel["close"]] == pytest.approx(
        [1000.0 + 0.5 * 4, 1000.0 + 0.5 * 28, 1000.0 + 0.5 * 47]
    )

    # 'any' resolution still exposes every hourly bar (intraday contract).
    raw = store._series(entity_id="AAPL", field="close", as_of=as_of)  # noqa: SLF001
    assert len(raw) == 48
    daily = store._series(  # noqa: SLF001
        entity_id="AAPL", field="close", as_of=as_of, resolution="daily"
    )
    assert len(daily) == 3


def test_intraday_snapshot_still_prices_off_daily_close_when_no_bars_exist() -> None:
    """No hourly bars (first run / ingest failure): daily close is the fallback."""
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, _mixed_daily_close_records(days=3))

    as_of = _MIXED_START + timedelta(days=2, hours=20)
    features = store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=as_of, lookback_minutes=48 * 60
    ).frame.loc["AAPL"]

    assert features["last_price"] == pytest.approx(102.0)
    assert features["price_age_seconds"] == 0.0


# ---------------------------------------------------------------------------
# SPEC-W1-08 F1: daily-close price PROVENANCE (never mislabelled intraday)
#
# The real fallback path (no hourly bars at all) used to label a DAILY close
# ``intraday_close``: the order was priced off yesterday's close while the
# telemetry claimed a fresh intraday print. The snapshot now carries
# ``last_price_is_daily`` and ``lineage['price_sources']``, and the executor
# reports ``daily_close`` for that price while STILL enforcing the freshness
# gate (a fresh daily close is usable; a stale one is rejected).
# ---------------------------------------------------------------------------

# ``_MIXED_START + 2 days + 20h`` is the stamp of the last daily close in
# ``_mixed_daily_close_records(days=3)`` -- i.e. a FRESH close at that instant.
_FRESH_DAILY_NOW = _MIXED_START + timedelta(days=2, hours=20)


class _DailyProvenanceRegistry:
    """Minimal model-registry double: ``verify()`` always succeeds (W1-07)."""

    def verify(self, required_roles) -> None:
        return None


class _DailyProvenanceBroker(MockBroker):
    """Broker double with honest risk telemetry (unknown telemetry fails closed)."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.open_order_count = 0
        self.api_error_rate = 0.0


def _daily_provenance_target(symbol: str, *, now: datetime) -> TargetAllocation:
    target_weight = 0.10
    band = target_weight * 0.25
    return TargetAllocation(
        symbol=symbol,
        target_weight=target_weight,
        min_weight=target_weight - band,
        max_weight=target_weight + band,
        direction_bias="long",
        volatility_ceiling=0.12,
        rebalance_priority=target_weight,
        horizon_days=1,
        as_of=now,
        expected_return=0.05,  # 500bps over 1 day clears every hurdle
    )


def _daily_provenance_executor(tmp_path, store, *, now: datetime):
    """Executor wired to a REAL store (no fabricated snapshot rows)."""
    broker = _DailyProvenanceBroker(equity=1000.0)
    pm = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    curve_path = str(tmp_path / "equity_curve.jsonl")
    with open(curve_path, "w", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": (
                        now
                        - timedelta(hours=config.ROLLING_PNL_WINDOW_HOURS + 1)
                    ).isoformat(),
                    "equity": 1000.0,
                }
            )
            + "\n"
        )
    executor = TacticalExecutor(
        strategist=None,
        portfolio_manager=pm,
        feature_store=store,
        risk_machine=risk,
        broker=broker,
        model_registry=_DailyProvenanceRegistry(),
        equity_curve_path=curve_path,
    )
    matrix = AllocationMatrix(
        as_of=now,
        rows={"AAPL": _daily_provenance_target("AAPL", now=now)},
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )
    # Prime the entry-gate telemetry exactly like ``run_once`` does.
    executor.build_risk_metrics(pm.snapshot(), [], now=now)
    return executor, matrix, risk


def test_daily_only_snapshot_reports_daily_provenance_in_frame_and_lineage() -> None:
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, _mixed_daily_close_records(days=3))

    snapshot = store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=_FRESH_DAILY_NOW, lookback_minutes=48 * 60
    )

    assert float(snapshot.frame.loc["AAPL", "last_price_is_daily"]) == pytest.approx(
        1.0
    )
    assert snapshot.lineage["price_sources"] == {"AAPL": "daily_close"}
    # Provenance is an annotation, not a model feature: no ``*_missing`` column
    # and no NaN-fill can disguise it.
    assert "last_price_is_daily_missing" not in snapshot.frame.columns

    # An hourly-bar store reports the opposite provenance on the same contract.
    bars_store = PointInTimeFeatureStore(":mem:")
    _ingest(bars_store, _mixed_intraday_bar_records(as_of=_FRESH_DAILY_NOW))
    bars = bars_store.build_intraday_snapshot(
        symbols=["AAPL"], as_of=_FRESH_DAILY_NOW, lookback_minutes=48 * 60
    )
    assert float(bars.frame.loc["AAPL", "last_price_is_daily"]) == pytest.approx(0.0)
    assert bars.lineage["price_sources"] == {"AAPL": "intraday_close"}


def test_fresh_daily_close_order_is_reported_as_daily_close(tmp_path) -> None:
    """A fresh daily-close price is usable, but MUST say ``daily_close``."""
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, _mixed_daily_close_records(days=3))
    executor, matrix, risk = _daily_provenance_executor(
        tmp_path, store, now=_FRESH_DAILY_NOW
    )

    intent = executor.process_symbol(
        symbol="AAPL",
        allocation=matrix,
        risk_decision=risk.permissions_for_state(RiskState.NORMAL),
        now=_FRESH_DAILY_NOW,
    )

    telemetry = executor._last_price_telemetry["AAPL"]  # noqa: SLF001
    assert telemetry["price_source"] == "daily_close"
    assert telemetry["price"] == pytest.approx(102.0)
    assert telemetry["price_age_seconds"] == pytest.approx(0.0)
    assert telemetry["stale"] is False
    assert intent is not None and intent.side == "buy"


def test_stale_daily_close_order_is_rejected_with_stale_price(
    tmp_path, capsys
) -> None:
    """``daily_close`` provenance is NOT a freshness exemption (I4)."""
    store = PointInTimeFeatureStore(":mem:")
    _ingest(store, _mixed_daily_close_records(days=3))
    stale_now = _FRESH_DAILY_NOW + timedelta(
        seconds=2 * config.MAX_DATA_STALENESS_SECONDS
    )
    executor, matrix, risk = _daily_provenance_executor(
        tmp_path, store, now=stale_now
    )

    intent = executor.process_symbol(
        symbol="AAPL",
        allocation=matrix,
        risk_decision=risk.permissions_for_state(RiskState.NORMAL),
        now=stale_now,
    )

    assert intent is None
    out = capsys.readouterr().out
    assert "stale_price" in out
    assert "price_source=daily_close" in out
    telemetry = executor._last_price_telemetry["AAPL"]  # noqa: SLF001
    assert telemetry["price_source"] == "daily_close"
    assert telemetry["price_age_seconds"] == pytest.approx(
        2 * config.MAX_DATA_STALENESS_SECONDS
    )
    assert telemetry["stale"] is True
