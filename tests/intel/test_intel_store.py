"""Active IntelStore PIT persistence, integrity, and macro-series invariants."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.intel.models import (
    FilterVerdict,
    GateResult,
    IntelEvent,
    compute_content_hash,
    compute_event_id,
)
from src.intel.store import IntelStore, IntelStoreCorruptionError, to_pit_records

UTC = timezone.utc
T0 = datetime(2026, 6, 1, 14, 0, 0, tzinfo=UTC)


def _event(
    *,
    source: str = "sec_8k",
    nk: str = "ev-1",
    event_time: datetime = T0 - timedelta(minutes=30),
    available_at: datetime = T0,
    entity_ids: tuple[str, ...] = ("equity:US:AAPL",),
    raw: dict | None = None,
) -> IntelEvent:
    raw_obj = dict(raw) if raw is not None else {"sentiment_hint": 0.5, "macro": False}
    raw_obj.setdefault("natural_key", nk)
    return IntelEvent(
        event_id=compute_event_id(source, nk, available_at),
        source=source,
        source_version="1.0",
        event_time=event_time,
        available_at=available_at,
        retrieved_at=available_at,
        entity_ids=entity_ids,
        title="Test Intel Event",
        body="Body text",
        url="https://www.sec.gov/Archives/edgar/data/320193/test.htm",
        content_hash=compute_content_hash(raw_obj),
        revision_id="rev-1",
        raw=raw_obj,
        ontology_version="1.0.0",
        filter_version="4g-v1",
    )


def test_append_idempotency_and_pit_as_of_filtering(tmp_path: Path):
    store = IntelStore(tmp_path / "intel.db")
    try:
        ev1 = _event(nk="k1", available_at=T0)
        ev_future = _event(nk="k2", available_at=T0 + timedelta(hours=1))
        assert store.append([ev1, ev_future]) == 2
        # Duplicate append is idempotent
        assert store.append([ev1]) == 0
        assert store.counts()["events"] == 2

        # PIT lookup excludes future event
        visible = store.events_as_of(T0)
        assert [e.event_id for e in visible] == [ev1.event_id]

        # Entity and source filters
        assert len(store.events_as_of(T0 + timedelta(hours=2), entity_ids=["equity:US:AAPL"])) == 2
        assert store.events_as_of(T0, entity_ids=["equity:US:MSFT"]) == ()
        assert len(store.events_as_of(T0, sources=["sec_8k"])) == 1
        assert store.events_as_of(T0, sources=["gdelt"]) == ()
    finally:
        store.close()


def test_events_as_of_rejects_naive_timestamps(tmp_path: Path):
    store = IntelStore(tmp_path / "intel.db")
    try:
        with pytest.raises(ValueError):
            store.events_as_of(datetime(2026, 6, 1, 14, 0, 0))
    finally:
        store.close()


def test_series_as_of_reads_entity_and_macro_gpr_series(tmp_path: Path):
    store = IntelStore(tmp_path / "intel.db")
    try:
        e1 = _event(
            source="gpr",
            nk="gpr-1",
            event_time=T0 - timedelta(days=1),
            available_at=T0,
            entity_ids=(),
            raw={"macro": True, "series": "GPRD", "field": "GPRD", "GPRD": 102.5},
        )
        e2 = _event(
            source="gpr",
            nk="gpr-2",
            event_time=T0,
            available_at=T0 + timedelta(days=1),
            entity_ids=(),
            raw={"macro": True, "series": "GPRD", "field": "GPRD", "GPRD": 115.0},
        )
        store.append([e1, e2])
        s0 = store.series_as_of("GPRD", "GPRD", T0)
        assert list(s0.values) == [102.5]
        s1 = store.series_as_of("GPRD", "GPRD", T0 + timedelta(days=2))
        assert list(s1.values) == [102.5, 115.0]
    finally:
        store.close()


def test_insert_rejected_refuses_passing_and_persists_rejected(tmp_path: Path):
    store = IntelStore(tmp_path / "intel.db")
    try:
        ev = _event(nk="rej-1")
        bad = FilterVerdict(
            event_id=ev.event_id,
            passed=False,
            gate_results=(GateResult(gate=2, passed=False, reason="banned_tier3"),),
            filter_version="4g-v1",
            ontology_version="1.0.0",
            confidence=0.0,
            causal_horizon="NONE",
            novelty=0.0,
            decided_at=T0,
        )
        store.insert_rejected(bad)
        assert store.counts()["rejected"] == 1
        loaded = store.rejected_verdicts()
        assert len(loaded) == 1 and loaded[0].event_id == ev.event_id

        passing = FilterVerdict(
            event_id=ev.event_id,
            passed=True,
            gate_results=(GateResult(gate=1, passed=True, reason="ok"),),
            filter_version="4g-v1",
            ontology_version="1.0.0",
            confidence=0.9,
            causal_horizon="1D",
            novelty=1.0,
            decided_at=T0,
        )
        with pytest.raises(ValueError):
            store.insert_rejected(passing)
    finally:
        store.close()


def test_tampered_content_hash_raises_corruption_error(tmp_path: Path):
    db_path = tmp_path / "corrupt.db"
    store = IntelStore(db_path)
    store.append([_event(nk="tamp-1")])
    store.close()

    with sqlite3.connect(str(db_path)) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE events SET raw = ? WHERE 1=1", (json.dumps({"tampered": 1}),))
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM events WHERE 1=1")
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("UPDATE events SET raw = ? WHERE 1=1", (json.dumps({"tampered": 1}),))
        conn.commit()

    reopened = IntelStore(db_path)
    try:
        with pytest.raises(IntelStoreCorruptionError):
            reopened.events_as_of(T0 + timedelta(days=1))
    finally:
        reopened.close()


def test_jsonl_export_import_round_trip_and_to_pit_records(tmp_path: Path):
    src_store = IntelStore(tmp_path / "a.db")
    ev1 = _event(nk="r1", raw={"gpr_shock_z": 1.25})
    ev2 = _event(nk="r2", raw={"gpr_shock_z": -0.5}, available_at=T0 + timedelta(minutes=5))
    src_store.append([ev1, ev2])
    pit = to_pit_records(ev1)
    assert any(r.field == "intel:gpr_shock_z" and r.value == pytest.approx(1.25) for r in pit)

    jsonl = tmp_path / "events.jsonl"
    assert src_store.export_jsonl(jsonl) == 2
    src_store.close()

    dst_store = IntelStore(tmp_path / "b.db")
    try:
        assert dst_store.import_jsonl(jsonl) == 2
        assert len(dst_store.events_as_of(T0 + timedelta(hours=1))) == 2
    finally:
        dst_store.close()
