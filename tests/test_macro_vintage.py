"""SPEC-W1-09: vintage-safe macro revision ids and SEC acceptance timestamps.

Every HTTP transport and sleep is injected -- these tests NEVER touch the
network (AGENTS.md rule).

The invariant under test is reconstructive point-in-time truth: a revision must
APPEND a new vintage, never overwrite the value that was knowable earlier. The
store key is ``(source, entity_id, field, event_time, revision_id)``, so the
revision id is what makes two vintages of the same observation coexist.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import config
from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.macro import BlsConnector, FredConnector, SecEdgarConnector

UTC = timezone.utc

EVENT = datetime(2025, 1, 1, tzinfo=UTC)


def _fred_body(value: str, *, sid: str = "CPIAUCSL", date: str = "2025-01-01") -> bytes:
    return f"observation_date,{sid}\n{date},{value}\n".encode()


def _fred_fetch(
    value: str,
    *,
    retrieved_at: datetime,
    lag_days: float | None = None,
):
    """Run one FRED fetch pass and return (connector, records)."""
    sid = "CPIAUCSL"
    original = config.FRED_SERIES[sid]
    if lag_days is not None:
        config.FRED_SERIES[sid] = (original[0], original[1], lag_days)
    try:
        conn = FredConnector(
            http_get=lambda **kw: _fred_body(value),
            sleeper=lambda s: None,
            delay_seconds=0,
            retrieved_at=retrieved_at,
        )
        recs = conn.fetch_series(
            series_ids=(sid,),
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2026, 12, 31, tzinfo=UTC),
        )
    finally:
        config.FRED_SERIES[sid] = original
    return conn, recs


# ---------------------------------------------------------------------------
# FRED vintages
# ---------------------------------------------------------------------------


def test_fred_revision_appends_not_overwrites() -> None:
    store = PointInTimeFeatureStore(":mem:")

    _conn1, first = _fred_fetch("315.0", retrieved_at=EVENT + timedelta(days=22))
    store.upsert_records(first)
    _conn2, second = _fred_fetch("316.0", retrieved_at=EVENT + timedelta(days=60))
    store.upsert_records(second)

    assert len(first) == 1 and len(second) == 1
    # Same observation, two different values => two DISTINCT vintages.
    assert first[0].event_time == second[0].event_time == EVENT
    assert first[0].value == 315.0 and second[0].value == 316.0
    assert first[0].revision_id != second[0].revision_id
    assert first[0].revision_id.startswith(f"CPIAUCSL:{EVENT.isoformat()}:")
    assert store.record_count == 2  # I1: len(store) grows by 2


def test_earlier_vintage_available_at_is_immutable() -> None:
    store = PointInTimeFeatureStore(":mem:")
    _conn1, first = _fred_fetch("315.0", retrieved_at=EVENT + timedelta(days=22))
    store.upsert_records(first)
    earlier_vintage = first[0]

    before = store.query_asof(
        entity_ids=["CPI"], fields=["index"], as_of=EVENT + timedelta(days=30)
    )

    _conn2, second = _fred_fetch("316.0", retrieved_at=EVENT + timedelta(days=60))
    store.upsert_records(second)

    after = store.query_asof(
        entity_ids=["CPI"], fields=["index"], as_of=EVENT + timedelta(days=30)
    )

    # The earlier vintage is byte-identical before and after the later fetch:
    # no forward shift of available_at, no overwrite of the value.
    assert before.loc["CPI", "index"] == after.loc["CPI", "index"] == 315.0
    # Re-fetching vintage 1 afterwards reproduces it exactly (same available_at,
    # same value, same revision id) and does not grow the store.
    _c3, replay = _fred_fetch("315.0", retrieved_at=EVENT + timedelta(days=22))
    assert replay[0] == earlier_vintage
    store.upsert_records(replay)
    assert store.record_count == 2


def test_as_of_selects_historical_vintage() -> None:
    store = PointInTimeFeatureStore(":mem:")
    _c1, first = _fred_fetch("315.0", retrieved_at=EVENT + timedelta(days=22))
    store.upsert_records(first)
    _c2, second = _fred_fetch("316.0", retrieved_at=EVENT + timedelta(days=60))
    store.upsert_records(second)

    early = store.query_asof(
        entity_ids=["CPI"], fields=["index"], as_of=EVENT + timedelta(days=30)
    )
    late = store.query_asof(
        entity_ids=["CPI"], fields=["index"], as_of=EVENT + timedelta(days=70)
    )

    assert early.loc["CPI", "index"] == 315.0  # I3: vintage 1 at T1
    assert late.loc["CPI", "index"] == 316.0  # I3: vintage 2 at T2 > T1


def test_reingest_is_idempotent() -> None:
    store = PointInTimeFeatureStore(":mem:")
    retrieved = EVENT + timedelta(days=22)
    _c1, first = _fred_fetch("315.0", retrieved_at=retrieved)
    store.upsert_records(first)
    count_after_first = store.record_count

    # Same payload AND same retrieval stamp => identical revision id => no growth.
    _c2, again = _fred_fetch("315.0", retrieved_at=retrieved)
    store.upsert_records(again)

    assert first[0].revision_id == again[0].revision_id
    assert store.record_count == count_after_first == 1


def test_same_value_new_retrieval_is_a_new_vintage_but_keeps_history() -> None:
    """Adversarial: identical value re-fetched later proves WHEN we knew it."""

    store = PointInTimeFeatureStore(":mem:")
    _c1, first = _fred_fetch("315.0", retrieved_at=EVENT + timedelta(days=22))
    store.upsert_records(first)
    _c2, later = _fred_fetch("315.0", retrieved_at=EVENT + timedelta(days=90))
    store.upsert_records(later)

    assert first[0].revision_id != later[0].revision_id
    assert store.record_count == 2
    # I3 still holds: the value knowable at T1 is unchanged.
    early = store.query_asof(
        entity_ids=["CPI"], fields=["index"], as_of=EVENT + timedelta(days=30)
    )
    assert early.loc["CPI", "index"] == 315.0


# ---------------------------------------------------------------------------
# BLS vintages
# ---------------------------------------------------------------------------

_BLS_SID = "W1P0BUNRATE"


def _bls_fetch(values: list[tuple[str, str]], *, retrieved_at: datetime):
    """Run one BLS fetch with the given [(year, value), ...] M05 observations."""
    payload = {
        "status": "REQUEST_SUCCEEDED",
        "Results": {
            "series": [
                {
                    "seriesID": _BLS_SID,
                    "data": [
                        {"year": year, "period": "M05", "value": value}
                        for year, value in values
                    ],
                }
            ]
        },
    }
    config.BLS_SERIES[_BLS_SID] = ("UNEMPLOYMENT", "rate", 38.0)
    try:
        conn = BlsConnector(
            http_get=lambda **kw: json.dumps(payload).encode(),
            sleeper=lambda s: None,
            delay_seconds=0,
            retrieved_at=retrieved_at,
        )
        recs = conn.fetch_series(
            series_ids=(_BLS_SID,),
            start=datetime(2025, 1, 1, tzinfo=UTC),
            end=datetime(2026, 12, 31, tzinfo=UTC),
        )
    finally:
        config.BLS_SERIES.pop(_BLS_SID, None)
    return conn, recs


def test_bls_revision_appends_not_overwrites() -> None:
    period_end = datetime(2025, 5, 31, tzinfo=UTC)
    store = PointInTimeFeatureStore(":mem:")

    _c1, first = _bls_fetch([("2025", "4.0")], retrieved_at=period_end + timedelta(days=40))
    store.upsert_records(first)
    _c2, second = _bls_fetch([("2025", "4.2")], retrieved_at=period_end + timedelta(days=90))
    store.upsert_records(second)

    assert len(first) == 1 and len(second) == 1
    assert first[0].event_time == second[0].event_time == period_end
    assert first[0].revision_id != second[0].revision_id
    assert store.record_count == 2

    early = store.query_asof(
        entity_ids=["UNEMPLOYMENT"],
        fields=["rate"],
        as_of=period_end + timedelta(days=60),
    )
    assert early.loc["UNEMPLOYMENT", "rate"] == 4.0


def test_bls_repeated_rows_in_one_payload_keep_every_distinct_vintage() -> None:
    """Adversarial: a payload repeating a period with a different value."""

    period_end = datetime(2025, 5, 31, tzinfo=UTC)
    conn, recs = _bls_fetch(
        [("2025", "4.0"), ("2025", "4.2")],
        retrieved_at=period_end + timedelta(days=90),
    )

    assert not conn.result.errors
    assert len(recs) == 2
    assert {r.value for r in recs} == {4.0, 4.2}
    assert len({r.revision_id for r in recs}) == 2
    assert {r.event_time for r in recs} == {period_end}


# ---------------------------------------------------------------------------
# SEC EDGAR acceptance timestamps
# ---------------------------------------------------------------------------

TRACKERS = json.dumps({"0": {"cik_str": 320193, "ticker": "AAPL", "title": "APPLE"}}).encode()


def _edgar_conn(submissions: dict, *, retrieved_at: datetime | None = None):
    submissions_body = json.dumps(submissions).encode()

    def http_get(*, url, headers=None, timeout=30.0, method="GET", body=None):
        # NB: `body` is the request body kwarg, not our payload.
        return TRACKERS if "company_tickers" in url else submissions_body

    return SecEdgarConnector(
        http_get=http_get,
        sleeper=lambda s: None,
        delay_seconds=0,
        retrieved_at=retrieved_at,
    )


def _filings_payload(**columns) -> dict:
    return {"filings": {"recent": columns}}


def test_sec_uses_acceptance_datetime_when_present() -> None:
    conn = _edgar_conn(
        _filings_payload(
            form=["10-K"],
            filingDate=["2025-02-01"],
            accessionNumber=["0000320193-25-000001"],
            acceptanceDateTime=["2025-02-01T21:04:11.000Z"],
        )
    )
    recs = conn.fetch_filings(
        symbols=["AAPL"],
        start=datetime(2025, 1, 1, tzinfo=UTC),
        end=datetime(2025, 6, 30, tzinfo=UTC),
    )

    assert not conn.result.errors
    assert len(recs) == 1
    acceptance = datetime(2025, 2, 1, 21, 4, 11, tzinfo=UTC)
    assert recs[0].event_time == acceptance  # I5: acceptance beats filingDate
    assert recs[0].available_at == acceptance
    assert recs[0].revision_id == "0000320193-25-000001"


def test_sec_acceptance_14_digit_format_is_supported() -> None:
    conn = _edgar_conn(
        _filings_payload(
            form=["8-K"],
            filingDate=["2025-03-05"],
            accessionNumber=["0002"],
            acceptanceDateTime=["20250305154500"],
        )
    )
    recs = conn.fetch_filings(
        symbols=["AAPL"],
        start=datetime(2025, 1, 1, tzinfo=UTC),
        end=datetime(2025, 6, 30, tzinfo=UTC),
    )

    assert [r.event_time for r in recs] == [datetime(2025, 3, 5, 15, 45, tzinfo=UTC)]
    assert recs[0].available_at == recs[0].event_time


def test_sec_falls_back_to_conservative_lag() -> None:
    conn = _edgar_conn(
        _filings_payload(
            form=["10-Q"],
            filingDate=["2025-04-10"],
            accessionNumber=["0003"],
        )
    )
    recs = conn.fetch_filings(
        symbols=["AAPL"],
        start=datetime(2025, 1, 1, tzinfo=UTC),
        end=datetime(2025, 6, 30, tzinfo=UTC),
    )

    lag = timedelta(days=float(config.SEC_FILING_AVAILABLE_LAG_DAYS))
    filing_date = datetime(2025, 4, 10, tzinfo=UTC)
    assert recs[0].event_time == filing_date
    # I6: never available at 00:00 of the filing day when acceptance is unknown.
    assert recs[0].available_at == filing_date + lag
    assert recs[0].available_at > filing_date


def test_sec_acceptance_naive_timestamp_treated_as_utc() -> None:
    conn = _edgar_conn(
        _filings_payload(
            form=["10-K"],
            filingDate=["2025-02-01"],
            accessionNumber=["0004"],
            acceptanceDateTime=["2025-02-01T21:04:11"],  # no Z / offset
        )
    )
    recs = conn.fetch_filings(
        symbols=["AAPL"],
        start=datetime(2025, 1, 1, tzinfo=UTC),
        end=datetime(2025, 6, 30, tzinfo=UTC),
    )

    assert recs[0].event_time == datetime(2025, 2, 1, 21, 4, 11, tzinfo=UTC)
    assert recs[0].event_time.tzinfo is UTC
    assert recs[0].available_at == recs[0].event_time


def test_sec_malformed_acceptance_warns_and_falls_back(caplog) -> None:
    conn = _edgar_conn(
        _filings_payload(
            form=["10-K"],
            filingDate=["2025-02-01"],
            accessionNumber=["0005"],
            acceptanceDateTime=["not-a-date"],
        )
    )
    lag = timedelta(days=float(config.SEC_FILING_AVAILABLE_LAG_DAYS))
    with caplog.at_level("WARNING", logger="src.macro"):
        recs = conn.fetch_filings(
            symbols=["AAPL"],
            start=datetime(2025, 1, 1, tzinfo=UTC),
            end=datetime(2025, 6, 30, tzinfo=UTC),
        )

    assert len(recs) == 1  # never crashes the connector
    filing_date = datetime(2025, 2, 1, tzinfo=UTC)
    assert recs[0].event_time == filing_date
    assert recs[0].available_at == filing_date + lag
    assert any("Malformed acceptanceDateTime" in message for message in caplog.messages)


def test_sec_future_acceptance_is_rejected_with_an_error() -> None:
    conn = _edgar_conn(
        _filings_payload(
            form=["10-K"],
            filingDate=["2025-02-01"],
            accessionNumber=["0006"],
            acceptanceDateTime=["2030-01-01T00:00:00Z"],  # data from the future
        )
    )
    recs = conn.fetch_filings(
        symbols=["AAPL"],
        start=datetime(2025, 1, 1, tzinfo=UTC),
        end=datetime(2025, 6, 30, tzinfo=UTC),
    )

    assert recs == []
    assert any("future" in error.lower() for error in conn.result.errors)


def test_sec_acceptance_after_retrieval_is_rejected_with_an_error() -> None:
    """A filing accepted AFTER we fetched the payload cannot have been in it.

    ``retrieved_at < acceptance_time < end`` is the subtle case: the filing is
    inside the requested window, so the ``end`` check alone would admit it and
    fabricate data we could not have known at retrieval. The bound is therefore
    ``min(end, retrieved_at)``, and the rejection is counted in
    ``connector.result.errors`` (never silently dropped).
    """
    retrieved_at = datetime(2025, 1, 15, tzinfo=UTC)
    acceptance = datetime(2025, 2, 1, 21, 4, 11, tzinfo=UTC)
    assert retrieved_at < acceptance < datetime(2025, 6, 30, tzinfo=UTC)

    conn = _edgar_conn(
        _filings_payload(
            form=["10-K"],
            filingDate=["2025-02-01"],
            accessionNumber=["0007"],
            acceptanceDateTime=["2025-02-01T21:04:11.000Z"],
        ),
        retrieved_at=retrieved_at,
    )
    recs = conn.fetch_filings(
        symbols=["AAPL"],
        start=datetime(2025, 1, 1, tzinfo=UTC),
        end=datetime(2025, 6, 30, tzinfo=UTC),
    )

    assert recs == []
    assert conn.result.errors
    message = conn.result.errors[0]
    assert "future" in message.lower()
    assert retrieved_at.isoformat() in message  # names the retrieval bound


def test_sec_acceptance_before_retrieval_is_accepted() -> None:
    """Control case: an acceptance already known at retrieval is kept."""
    conn = _edgar_conn(
        _filings_payload(
            form=["10-K"],
            filingDate=["2025-02-01"],
            accessionNumber=["0008"],
            acceptanceDateTime=["2025-02-01T21:04:11.000Z"],
        ),
        retrieved_at=datetime(2025, 3, 1, tzinfo=UTC),
    )
    recs = conn.fetch_filings(
        symbols=["AAPL"],
        start=datetime(2025, 1, 1, tzinfo=UTC),
        end=datetime(2025, 6, 30, tzinfo=UTC),
    )

    assert len(recs) == 1
    assert recs[0].event_time == datetime(2025, 2, 1, 21, 4, 11, tzinfo=UTC)
    assert not conn.result.errors


# ---------------------------------------------------------------------------
# Cross-source isolation
# ---------------------------------------------------------------------------


def test_two_sources_with_identical_ids_do_not_collide() -> None:
    event = datetime(2025, 1, 31, tzinfo=UTC)
    shared = dict(
        event_time=event,
        available_at=event + timedelta(days=1),
        entity_id="CPI",
        field="yield",
        value=4.0,
        revision_id="same-id",
    )
    store = PointInTimeFeatureStore(":mem:")
    store.upsert_records(
        [
            PointInTimeRecord(source="fred", **shared),
            PointInTimeRecord(source="bls", **shared),
        ]
    )

    assert store.record_count == 2  # `source` is part of the dedupe key


@pytest.mark.parametrize("value", ["315.0", "316.0"])
def test_fred_revision_id_is_deterministic_for_same_input(value: str) -> None:
    retrieved = EVENT + timedelta(days=22)
    _c1, first = _fred_fetch(value, retrieved_at=retrieved)
    _c2, second = _fred_fetch(value, retrieved_at=retrieved)

    # I7: no wall-clock inside the id when the retrieval vintage is explicit.
    assert first[0].revision_id == second[0].revision_id
