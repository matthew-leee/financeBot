"""SPEC-W3-01: append-only PIT store, models, hashes, versions and JSONL.

Every test is offline.  The suite proves the six SPEC-W3-01 invariants plus the
fail-closed requirements: aware-only datetimes, available_at >= event_time,
filter/schema/ontology version gates, entity-id requirements, immutable raw
payloads, tamper detection and corrupt-database refusal.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from src.intel import store as intel_store
from src.intel import (
    FILTER_VERSION_PREFIX,
    SCHEMA_VERSION,
    DriverLink,
    Entity,
    FilterVerdict,
    GateResult,
    IntelEvent,
    IntelStore,
    IntelStoreConflictError,
    IntelStoreCorruptionError,
    IntelStoreError,
    canonical_json,
    compute_content_hash,
    compute_event_id,
    to_pit_records,
)
from src.intel.models import MACRO_SOURCES, VALID_INTEL_SOURCES

UTC = timezone.utc
BASE = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
FAR = BASE + timedelta(days=365)
EVENT_ID = "a" * 64


# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------


def _dt(*, days: int = 0, hours: int = 0, minutes: int = 0) -> datetime:
    return BASE + timedelta(days=days, hours=hours, minutes=minutes)


def _default_raw(source: str) -> dict:
    if source in MACRO_SOURCES:
        return {"macro": True, "fields": {"yield": 4.1}}
    return {"fields": {"material_event": 1.0}}


def _event(
    *,
    source: str = "fred",
    revision_id: str = "rev-1",
    event_time: datetime | None = None,
    available_at: datetime | None = None,
    retrieved_at: datetime | None = None,
    raw: object | None = None,
    entity_ids: tuple[str, ...] | None = None,
    content_hash: str | None = None,
    event_id: str | None = None,
    filter_version: str = "4g-v1",
    ontology_version: str = "1.0.0",
    **overrides: object,
) -> IntelEvent:
    et = BASE if event_time is None else event_time
    av = et if available_at is None else available_at
    rt = av + timedelta(minutes=1) if retrieved_at is None else retrieved_at
    if raw is None:
        raw = _default_raw(source)
    if entity_ids is None:
        entity_ids = () if source in MACRO_SOURCES else ("equity:US:AAPL",)
    if content_hash is None:
        content_hash = compute_content_hash(raw)  # type: ignore[arg-type]
    if event_id is None:
        event_id = compute_event_id(source, revision_id, av)

    params: dict[str, object] = {
        "event_id": event_id,
        "source": source,
        "source_version": "1.0.0",
        "event_time": et,
        "available_at": av,
        "retrieved_at": rt,
        "entity_ids": entity_ids,
        "title": "Synthetic event",
        "body": "Synthetic body",
        "url": "https://example.com/synthetic",
        "content_hash": content_hash,
        "revision_id": revision_id,
        "raw": raw,
        "ontology_version": ontology_version,
        "filter_version": filter_version,
    }
    params.update(overrides)
    return IntelEvent(**params)  # type: ignore[arg-type]


def _verdict(
    *,
    event_id: str = "evt-1",
    passed: bool = False,
    confidence: float = 0.4,
    novelty: float = 0.5,
    decided_at: datetime | None = None,
    filter_version: str = "4g-v1",
    ontology_version: str = "1.0.0",
    gates: tuple[GateResult, ...] | None = None,
) -> FilterVerdict:
    if gates is None:
        gates = (
            GateResult(
                gate=1,
                passed=True,
                reason="entity_resolved",
                detail={"entity": "equity:US:AAPL", "precision": 0.9},
            ),
            GateResult(
                gate=2,
                passed=passed,
                reason="tier_ok" if passed else "gate2_banned_tier3",
                detail={"domain": "fool.com", "tier": 3},
            ),
        )
    return FilterVerdict(
        event_id=event_id,
        passed=passed,
        gate_results=gates,
        filter_version=filter_version,
        ontology_version=ontology_version,
        confidence=confidence,
        causal_horizon="DAYS_1_5",
        novelty=novelty,
        decided_at=decided_at or _dt(hours=2),
    )


@contextmanager
def _db(path: Path):
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def _meta(path: Path) -> dict[str, str]:
    with _db(path) as connection:
        return {
            row["key"]: row["value"]
            for row in connection.execute("SELECT key, value FROM schema_meta")
        }


def _recreate_guards(connection: sqlite3.Connection) -> None:
    for name, table, action in (
        ("events_no_update", "events", "UPDATE"),
        ("events_no_delete", "events", "DELETE"),
        ("rejected_no_update", "rejected", "UPDATE"),
        ("rejected_no_delete", "rejected", "DELETE"),
        ("schema_meta_no_update", "schema_meta", "UPDATE"),
        ("schema_meta_no_delete", "schema_meta", "DELETE"),
    ):
        connection.execute(
            f"CREATE TRIGGER IF NOT EXISTS {name} BEFORE {action} ON {table} "
            "BEGIN SELECT RAISE(ABORT, 'intel store is append-only'); END"
        )


def _seed(path: Path, events: list[IntelEvent]) -> IntelStore:
    store = IntelStore(path)
    store.append(events)
    return store


def _line(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"


def _meta_line(payload: dict) -> str:
    """Order-preserving meta line: marker insertion order is data (I6)."""

    return json.dumps(payload, sort_keys=False, separators=(",", ":")) + "\n"


# ---------------------------------------------------------------------------
# I1: idempotent append / conflict detection
# ---------------------------------------------------------------------------


def test_append_is_idempotent_by_event_id(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    event = _event()

    assert store.append([event]) == 1
    assert store.append([event]) == 0
    assert store.append([event, event]) == 0
    assert store.counts()["events"] == 1


def test_append_duplicate_inside_one_batch_is_written_once(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    event = _event()
    assert store.append([event, event]) == 1
    assert store.counts()["events"] == 1


def test_same_event_id_with_changed_title_is_a_conflict(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    original = _event(revision_id="r1")
    store.append([original])

    conflicting = _event(revision_id="r1", title="Changed title")
    assert conflicting.event_id == original.event_id
    with pytest.raises(IntelStoreConflictError):
        store.append([conflicting])
    assert store.counts()["events"] == 1


def test_same_event_id_with_changed_raw_is_a_conflict(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    store.append([_event(revision_id="r1")])

    changed_raw = {"macro": True, "fields": {"yield": 9.9}}
    conflicting = _event(revision_id="r1", raw=changed_raw)
    with pytest.raises(IntelStoreConflictError):
        store.append([conflicting])
    assert store.counts()["events"] == 1


def test_conflicting_batch_is_rolled_back_atomically(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    original = _event(revision_id="r1")
    store.append([original])

    new_event = _event(revision_id="r2", event_time=_dt(hours=1))
    conflicting = _event(revision_id="r1", title="different")

    with pytest.raises(IntelStoreConflictError):
        # new_event is valid and precedes the conflict, but must not survive.
        store.append([new_event, conflicting])

    assert store.counts()["events"] == 1
    stored = store.events_as_of(FAR)
    assert [event.event_id for event in stored] == [original.event_id]


def test_append_rejects_non_event_values(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    with pytest.raises(TypeError):
        store.append([{"not": "an event"}])  # type: ignore[list-item]
    with pytest.raises(TypeError):
        store.append("not-an-iterable-of-events")  # type: ignore[arg-type]
    assert store.counts()["events"] == 0


# ---------------------------------------------------------------------------
# I2: as-of boundary and deterministic ordering
# ---------------------------------------------------------------------------


def test_as_of_returns_only_available_events_in_pit_order(
    tmp_path: Path,
) -> None:
    store = IntelStore(tmp_path / "intel.db")
    a = _event(revision_id="a", event_time=BASE, available_at=BASE)
    b = _event(revision_id="b", event_time=BASE, available_at=BASE)
    # c happened earlier but only became knowable an hour later.
    c = _event(
        revision_id="c",
        event_time=_dt(hours=-1),
        available_at=_dt(hours=1),
    )
    d = _event(
        revision_id="d",
        event_time=_dt(hours=1),
        available_at=_dt(hours=1),
    )
    store.append([d, c, b, a])

    visible_at_base = store.events_as_of(BASE)
    assert {event.event_id for event in visible_at_base} == {
        a.event_id,
        b.event_id,
    }
    assert [event.event_id for event in visible_at_base] == sorted(
        [a.event_id, b.event_id]
    )

    visible_later = store.events_as_of(_dt(hours=1))
    assert [event.event_id for event in visible_later] == [
        *sorted([a.event_id, b.event_id]),
        c.event_id,
        d.event_id,
    ]
    assert [event.available_at for event in visible_later] == [
        BASE,
        BASE,
        _dt(hours=1),
        _dt(hours=1),
    ]


def test_as_of_boundary_is_inclusive(tmp_path: Path) -> None:
    event = _event(revision_id="boundary", available_at=BASE)
    store = _seed(tmp_path / "intel.db", [event])

    assert store.events_as_of(BASE - timedelta(microseconds=1)) == ()
    assert store.events_as_of(BASE) == (event,)


def test_as_of_filters_since_sources_and_entities(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    old_macro = _event(revision_id="old", event_time=_dt(days=-2))
    new_macro = _event(revision_id="new", event_time=_dt(days=1))
    company = _event(
        source="sec_8k",
        revision_id="filing",
        event_time=_dt(days=1, hours=1),
        entity_ids=("equity:US:AAPL",),
        raw={"fields": {"material_event": 1.0}},
    )
    store.append([old_macro, new_macro, company])

    assert store.events_as_of(FAR, since=_dt(days=0)) == (
        new_macro,
        company,
    )
    assert store.events_as_of(FAR, sources=["sec_8k"]) == (company,)
    assert store.events_as_of(
        FAR, entity_ids=["equity:US:AAPL"]
    ) == (company,)
    assert store.events_as_of(FAR, entity_ids=["fred"]) == (
        old_macro,
        new_macro,
    )
    assert store.events_as_of(FAR, entity_ids=[]) == ()
    assert store.events_as_of(FAR, sources=[]) == ()
    with pytest.raises(TypeError):
        store.events_as_of(FAR, entity_ids="fred")  # type: ignore[arg-type]


def test_as_of_requires_aware_datetimes(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    naive = datetime(2026, 1, 5, 14, 30)
    with pytest.raises(ValueError, match="timezone-aware"):
        store.events_as_of(naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        store.events_as_of(FAR, since=naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        store.series_as_of("fred", "yield", naive)


def test_as_of_returns_immutable_tuple_and_raw(tmp_path: Path) -> None:
    store = _seed(tmp_path / "intel.db", [_event()])
    events = store.events_as_of(FAR)
    assert isinstance(events, tuple)
    with pytest.raises(TypeError):
        events[0].raw["macro"] = False  # type: ignore[index]
    with pytest.raises(TypeError):
        events[0].raw["fields"]["yield"] = 99.0  # type: ignore[index]


# ---------------------------------------------------------------------------
# I3: append-only triggers + no delete API + VACUUM forbidden
# ---------------------------------------------------------------------------


def test_sqlite_triggers_reject_update_and_delete(tmp_path: Path) -> None:
    path = tmp_path / "intel.db"
    store = _seed(path, [_event()])
    store.insert_rejected(_verdict())

    statements = [
        "UPDATE events SET title = 'tampered'",
        "DELETE FROM events",
        "UPDATE rejected SET causal_horizon = 'tampered'",
        "DELETE FROM rejected",
        "UPDATE schema_meta SET value = 'tampered'",
        "DELETE FROM schema_meta",
    ]
    for statement in statements:
        with _db(path) as connection:
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                connection.execute(statement)


def test_vacuum_forbidden_raises(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    with pytest.raises(IntelStoreError, match="VACUUM"):
        store.vacuum_forbidden()


def test_no_update_or_delete_methods_exist(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    for forbidden in (
        "update",
        "delete",
        "update_event",
        "delete_event",
        "delete_all",
    ):
        assert not hasattr(store, forbidden)


# ---------------------------------------------------------------------------
# I4: immutable raw + canonical content hashes
# ---------------------------------------------------------------------------


def test_raw_is_deeply_frozen_and_detached_from_input() -> None:
    payload = {
        "macro": True,
        "fields": {"yield": 4.1, "nested": {"a": [1, 2]}},
    }
    event = _event(raw=payload)
    expected_hash = compute_content_hash(payload)

    payload["fields"]["yield"] = 99.0
    payload["fields"]["nested"]["a"].append(3)

    assert event.raw["fields"]["yield"] == 4.1
    assert event.raw["fields"]["nested"]["a"] == (1, 2)
    assert event.content_hash == expected_hash
    with pytest.raises(TypeError):
        event.raw["macro"] = False  # type: ignore[index]
    with pytest.raises(TypeError):
        event.raw["fields"]["yield"] = 1.0  # type: ignore[index]
    with pytest.raises(AttributeError):
        event.raw["fields"]["nested"]["a"].append(3)  # type: ignore[union-attr]
    assert canonical_json(event.raw) == canonical_json(payload | {
        "fields": {"yield": 4.1, "nested": {"a": [1, 2]}}
    })


def test_content_hash_is_canonical_and_key_order_stable() -> None:
    left = {"b": 1, "a": {"d": 2, "c": 3}, "labels": ["x", "y"]}
    right = {"labels": ["x", "y"], "a": {"c": 3, "d": 2}, "b": 1}
    assert canonical_json(left) == canonical_json(right)
    assert compute_content_hash(left) == compute_content_hash(right)
    assert len(compute_content_hash(left)) == 64


@pytest.mark.parametrize(
    "raw",
    [
        {"macro": True, "fields": {"x": float("nan")}},
        {"macro": True, "fields": {"x": float("inf")}},
        {"macro": True, "fields": {"x": float("-inf")}},
        {"macro": True, "x": object()},
        {"macro": True, "x": {1, 2}},
        {"macro": True, "x": {1: "not-a-string-key"}},
        {"macro": True, "x": datetime(2026, 1, 1, tzinfo=UTC)},
        [1, 2, 3],
    ],
)
def test_raw_rejects_non_json_or_non_finite_payloads(raw: object) -> None:
    with pytest.raises(ValueError):
        _event(raw=raw, content_hash=EVENT_ID)


def test_compute_event_id_is_deterministic_and_utc_normalized() -> None:
    plus_two = timezone(timedelta(hours=2))
    first = compute_event_id("sec_8k", "0000320193-26-000001", BASE)
    second = compute_event_id(
        "sec_8k",
        "0000320193-26-000001",
        BASE.astimezone(plus_two),
    )
    assert first == second
    assert len(first) == 64
    assert first == first.lower()
    with pytest.raises(ValueError):
        compute_event_id("sec_8k", "k", datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        compute_event_id("", "k", BASE)
    with pytest.raises(ValueError):
        compute_event_id("sec_8k", "", BASE)


def test_content_hash_mismatch_is_rejected() -> None:
    raw = {"macro": True, "fields": {"x": 1.0}}
    with pytest.raises(ValueError, match="content_hash"):
        _event(raw=raw, content_hash="f" * 64)
    with pytest.raises(ValueError, match="content_hash"):
        _event(raw=raw, content_hash="A" * 64)
    with pytest.raises(ValueError, match="content_hash"):
        _event(raw=raw, content_hash="")


# ---------------------------------------------------------------------------
# I5: versions per row and in schema_meta
# ---------------------------------------------------------------------------


def test_versions_are_persisted_per_row_and_in_schema_meta(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    store = IntelStore(path)
    first = _event(
        revision_id="r1",
        filter_version="4g-v1",
        ontology_version="1.0.0",
    )
    second = _event(
        revision_id="r2",
        event_time=_dt(hours=1),
        filter_version="4g-v2",
        ontology_version="1.1.0",
    )
    store.append([first, second])
    store.insert_rejected(
        _verdict(filter_version="4g-v1", ontology_version="1.0.0")
    )

    meta = store.schema_meta()
    assert meta["schema_version"] == str(SCHEMA_VERSION)
    # Summary versions are computed from the marker rows' first-seen order;
    # the store identity lives on the JSONL meta line, not in schema_meta.
    assert meta["filter_version"] == "4g-v1"
    assert meta["latest_filter_version"] == "4g-v2"
    assert meta["ontology_version"] == "1.0.0"
    assert meta["latest_ontology_version"] == "1.1.0"
    assert meta["filter_version:4g-v1"] == "1"
    assert meta["filter_version:4g-v2"] == "1"
    assert meta["ontology_version:1.0.0"] == "1"
    assert meta["ontology_version:1.1.0"] == "1"
    assert "created_at" in meta
    raw_meta = _meta(path)
    assert raw_meta["schema_version"] == str(SCHEMA_VERSION)
    # Only immutable rows are stored; identity/summary keys are computed.
    assert "store_kind" not in raw_meta
    assert "filter_version_prefix" not in raw_meta
    assert "filter_version" not in raw_meta

    with _db(path) as connection:
        rows = {
            row["event_id"]: row
            for row in connection.execute(
                "SELECT event_id, schema_version, filter_version, "
                "ontology_version FROM events"
            )
        }
        rejected = connection.execute(
            "SELECT schema_version, filter_version, ontology_version "
            "FROM rejected"
        ).fetchone()
    assert rows[first.event_id]["schema_version"] == SCHEMA_VERSION
    assert rows[first.event_id]["filter_version"] == "4g-v1"
    assert rows[first.event_id]["ontology_version"] == "1.0.0"
    assert rows[second.event_id]["filter_version"] == "4g-v2"
    assert rows[second.event_id]["ontology_version"] == "1.1.0"
    assert rejected["schema_version"] == SCHEMA_VERSION
    assert rejected["filter_version"] == "4g-v1"
    assert rejected["ontology_version"] == "1.0.0"
    assert store.schema_version == SCHEMA_VERSION


def test_filter_version_prefix_is_enforced() -> None:
    with pytest.raises(ValueError, match="filter_version"):
        _event(filter_version="4f-v1")
    with pytest.raises(ValueError, match="filter_version"):
        _event(filter_version="")


# ---------------------------------------------------------------------------
# Fail-closed event validation
# ---------------------------------------------------------------------------


def test_naive_datetimes_are_rejected() -> None:
    naive = datetime(2026, 1, 5, 14, 30)
    with pytest.raises(ValueError, match="event_time"):
        _event(event_time=naive, event_id=EVENT_ID)
    with pytest.raises(ValueError, match="available_at"):
        _event(available_at=naive, event_id=EVENT_ID)
    with pytest.raises(ValueError, match="retrieved_at"):
        _event(retrieved_at=naive, event_id=EVENT_ID)


def test_available_at_may_not_precede_event_time() -> None:
    with pytest.raises(ValueError, match="available_at"):
        _event(
            event_time=BASE,
            available_at=BASE - timedelta(seconds=1),
            event_id=EVENT_ID,
        )


def test_timezone_offsets_are_normalized_to_utc() -> None:
    plus_two = timezone(timedelta(hours=2))
    event = _event(
        event_time=datetime(2026, 1, 5, 16, 30, tzinfo=plus_two),
        available_at=datetime(2026, 1, 5, 14, 30, tzinfo=UTC),
        retrieved_at=datetime(2026, 1, 5, 14, 31, tzinfo=UTC),
    )
    assert event.event_time == BASE
    assert event.event_time.utcoffset() == timedelta(0)
    assert event.available_at.utcoffset() == timedelta(0)
    assert event.retrieved_at.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    "field_name",
    [
        "source",
        "source_version",
        "ontology_version",
        "revision_id",
    ],
)
def test_required_version_and_identity_strings_must_be_non_empty(
    field_name: str,
) -> None:
    with pytest.raises(ValueError, match=field_name):
        _event(event_id=EVENT_ID, **{field_name: ""})


def test_event_id_and_content_hash_must_be_non_empty() -> None:
    with pytest.raises(ValueError, match="event_id"):
        _event(event_id="")
    with pytest.raises(ValueError, match="content_hash"):
        _event(content_hash="")


def test_entity_ids_are_required_for_company_sources() -> None:
    with pytest.raises(ValueError, match="entity_ids"):
        _event(
            source="sec_8k",
            entity_ids=(),
            raw={"fields": {"material_event": 1.0}},
        )
    # A company-source event explicitly tagged macro=True is allowed to be
    # entity-free (macro facts can come through any connector).
    tagged = _event(
        source="sec_8k",
        entity_ids=(),
        raw={"macro": True, "fields": {"material_event": 1.0}},
    )
    assert tagged.entity_ids == ()
    # And a macro source never needs an entity id.
    assert _event(source="fred", entity_ids=()).entity_ids == ()


@pytest.mark.parametrize(
    "entity_ids",
    [("a", "a"), ("a", ""), "AAPL"],
)
def test_entity_ids_must_be_unique_non_empty_strings(
    entity_ids: object,
) -> None:
    with pytest.raises(ValueError, match="entity_ids"):
        _event(entity_ids=entity_ids)  # type: ignore[arg-type]


def test_text_and_url_types_are_checked() -> None:
    with pytest.raises(ValueError, match="title"):
        _event(title=123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="body"):
        _event(body=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="url"):
        _event(url=123)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Entity / DriverLink / FilterVerdict models
# ---------------------------------------------------------------------------


def test_driver_link_validation() -> None:
    link = DriverLink(
        driver_id="rates:us10y",
        sign=-1,
        weight=1.0,
        rationale="Long-duration Treasury ETF falls when yields rise.",
    )
    assert link.weight == 1.0
    with pytest.raises(ValueError):
        DriverLink(driver_id="x", sign=0, weight=1.0, rationale="x")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        DriverLink(driver_id="x", sign=True, weight=1.0, rationale="x")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        DriverLink(driver_id="x", sign=1, weight=0.0, rationale="x")
    with pytest.raises(ValueError):
        DriverLink(driver_id="x", sign=1, weight=1.5, rationale="x")


def test_entity_validation_and_immutability() -> None:
    link = DriverLink(
        driver_id="rates:us10y",
        sign=-1,
        weight=1.0,
        rationale="duration",
    )
    entity = Entity(
        entity_id="etf:US:TLT",
        ticker="TLT",
        legal_name="iShares 20+ Year Treasury Bond ETF",
        aliases=("TLT", "Treasury Bond ETF"),
        cik="0001092334",
        alpaca_asset_name="iShares 20+ Year Treasury Bond ETF",
        asset_class="etf",
        driver_links=(link,),
    )
    assert entity.driver_links == (link,)
    assert isinstance(entity.aliases, tuple)
    with pytest.raises(ValueError):
        Entity(
            entity_id="etf:US:TLT",
            ticker="TLT",
            legal_name="x",
            aliases=(),
            cik="123",
            alpaca_asset_name=None,
            asset_class="etf",
        )
    with pytest.raises(ValueError):
        Entity(
            entity_id="etf:US:TLT",
            ticker="TLT",
            legal_name="x",
            aliases=(),
            cik=None,
            alpaca_asset_name=None,
            asset_class="fund",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        Entity(
            entity_id="etf:US:TLT",
            ticker="",
            legal_name="x",
            aliases=(),
            cik=None,
            alpaca_asset_name=None,
            asset_class="etf",
        )


def test_filter_verdict_validation() -> None:
    with pytest.raises(ValueError, match="decided_at"):
        _verdict(decided_at=datetime(2026, 1, 1))
    with pytest.raises(ValueError, match="filter_version"):
        _verdict(filter_version="4f-v1")
    with pytest.raises(ValueError, match="confidence"):
        _verdict(confidence=1.1)
    with pytest.raises(ValueError, match="novelty"):
        _verdict(novelty=float("nan"))
    with pytest.raises(ValueError):
        _verdict(passed="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="gate"):
        GateResult(gate=0, passed=True, reason="x")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bool"):
        GateResult(gate=1, passed=1, reason="x")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        GateResult(
            gate=1,
            passed=True,
            reason="x",
            detail={"bad": float("nan")},
        )
    with pytest.raises(ValueError):
        FilterVerdict(
            event_id="e",
            passed=False,
            gate_results=("not-a-gate",),  # type: ignore[arg-type]
            filter_version="4g-v1",
            ontology_version="1.0.0",
            confidence=0.5,
            causal_horizon="DAYS_1_5",
            novelty=0.5,
            decided_at=_dt(),
        )


# ---------------------------------------------------------------------------
# Rejected audit table
# ---------------------------------------------------------------------------


def test_insert_rejected_is_auditable_and_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "intel.db"
    store = IntelStore(path)
    verdict = _verdict()

    store.insert_rejected(verdict)
    store.insert_rejected(verdict)  # same key + payload => no second row

    assert store.rejected_verdicts() == (verdict,)
    assert store.counts()["rejected"] == 1


def test_insert_rejected_conflict_raises(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    store.insert_rejected(_verdict(confidence=0.4))
    with pytest.raises(IntelStoreConflictError):
        store.insert_rejected(_verdict(confidence=0.9))
    assert store.counts()["rejected"] == 1


def test_insert_rejected_refuses_passing_verdict(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    with pytest.raises(ValueError, match="passed=False"):
        store.insert_rejected(_verdict(passed=True))
    with pytest.raises(TypeError):
        store.insert_rejected("not-a-verdict")  # type: ignore[arg-type]
    assert store.counts()["rejected"] == 0


# ---------------------------------------------------------------------------
# I6: JSONL export / import
# ---------------------------------------------------------------------------


def _round_trip_store(tmp_path: Path) -> tuple[IntelStore, Path, list[IntelEvent]]:
    source = IntelStore(tmp_path / "source.db")
    macro = _event(
        revision_id="macro-1",
        title="Café ☕ CPI print",
        body="line one\nline two",
        url=None,
        raw={
            "macro": True,
            "fields": {
                "yield": 4.1,
                "nested": {"a": [1, 2]},
                "label": "tier-1",
            },
            "tags": ["x", "y"],
        },
    )
    company = _event(
        source="sec_8k",
        revision_id="filing-1",
        event_time=_dt(hours=2),
        entity_ids=("equity:US:AAPL", "equity:US:MSFT"),
        raw={"fields": {"material_event": 1.0, "insider_cluster": 3.0}},
        filter_version="4g-v2",
        ontology_version="1.1.0",
    )
    # Append the v2 event first, then the v1 event whose available_at is
    # earlier. Export order therefore differs from the source's first-seen
    # schema_meta; the JSONL meta line must still restore the original.
    source.append([company, macro])
    source.insert_rejected(_verdict(event_id=macro.event_id))
    export_path = tmp_path / "intel.jsonl"
    assert source.export_jsonl(export_path) == 3
    return source, export_path, [macro, company]


def test_jsonl_round_trip_is_lossless(tmp_path: Path) -> None:
    source, export_path, events = _round_trip_store(tmp_path)
    target = IntelStore(tmp_path / "target.db")

    assert target.import_jsonl(export_path) == 3
    assert target.counts() == source.counts()
    source_meta = source.schema_meta()
    target_meta = target.schema_meta()
    assert source_meta["filter_version"] == "4g-v2"
    assert source_meta["latest_filter_version"] == "4g-v1"
    assert source_meta["ontology_version"] == "1.1.0"
    assert source_meta["latest_ontology_version"] == "1.0.0"
    # Fully lossless: schema_meta (including created_at and the computed
    # summary keys) round-trips too, both as raw rows and as the full view.
    assert _meta(target.path) == _meta(source.path)
    assert target_meta == source_meta
    assert target.events_as_of(FAR) == source.events_as_of(FAR)
    assert target.rejected_verdicts() == source.rejected_verdicts()
    pd.testing.assert_series_equal(
        target.series_as_of("fred", "yield", FAR),
        source.series_as_of("fred", "yield", FAR),
    )
    assert target.events_as_of(FAR) == tuple(events)

    # Importing the same file again is a no-op.
    assert target.import_jsonl(export_path) == 0
    assert target.counts() == source.counts()


def test_jsonl_export_is_deterministic_and_has_meta_header(
    tmp_path: Path,
) -> None:
    source, export_path, _ = _round_trip_store(tmp_path)
    first = export_path.read_text(encoding="utf-8")
    second_path = tmp_path / "second.jsonl"
    assert source.export_jsonl(second_path) == 3
    assert second_path.read_text(encoding="utf-8") == first

    lines = [line for line in first.splitlines() if line.strip()]
    meta = json.loads(lines[0])
    assert meta["type"] == "meta"
    assert meta["format"] == "intel-jsonl"
    assert meta["format_version"] == 1
    assert meta["schema_version"] == SCHEMA_VERSION
    assert meta["store_kind"] == "intel_pit_store"
    assert meta["filter_version_prefix"] == FILTER_VERSION_PREFIX
    assert meta["schema_meta"]["schema_version"] == str(SCHEMA_VERSION)
    assert [json.loads(line)["type"] for line in lines[1:]] == [
        "event",
        "event",
        "rejected",
    ]


def test_jsonl_export_refuses_to_overwrite_the_database(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    with pytest.raises(ValueError, match="must not be the intel store"):
        store.export_jsonl(store.path)
    assert store.path.exists()


@pytest.mark.parametrize(
    "bad_line",
    [
        "not json\n",
        '{"type": "bogus"}\n',
        '{"type": "meta", "schema_version": 2}\n',
        '{"type": "meta", "format": "not-intel"}\n',
    ],
)
def test_jsonl_import_is_atomic_and_fail_closed(
    tmp_path: Path, bad_line: str
) -> None:
    source, export_path, _ = _round_trip_store(tmp_path)
    exported_lines = export_path.read_text(encoding="utf-8").splitlines()
    event_line = next(
        line for line in exported_lines if '"type":"event"' in line
    )
    bad_path = tmp_path / "bad.jsonl"
    bad_path.write_text(event_line + "\n" + bad_line, encoding="utf-8")

    fresh = IntelStore(tmp_path / "fresh.db")
    with pytest.raises(IntelStoreError):
        fresh.import_jsonl(bad_path)
    assert fresh.counts()["events"] == 0
    assert fresh.counts()["rejected"] == 0
    assert source.counts()["events"] == 2


def test_jsonl_import_rejects_tampered_content_hash(tmp_path: Path) -> None:
    source, export_path, _ = _round_trip_store(tmp_path)
    lines = export_path.read_text(encoding="utf-8").splitlines()
    event_index = next(
        index for index, line in enumerate(lines) if '"type":"event"' in line
    )
    payload = json.loads(lines[event_index])
    payload["content_hash"] = "0" * 64
    lines[event_index] = _line(payload).rstrip("\n")
    bad_path = tmp_path / "tampered.jsonl"
    bad_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    fresh = IntelStore(tmp_path / "fresh.db")
    with pytest.raises(IntelStoreError):
        fresh.import_jsonl(bad_path)
    assert fresh.counts()["events"] == 0


def test_jsonl_import_rejects_naive_timestamps(tmp_path: Path) -> None:
    source, export_path, _ = _round_trip_store(tmp_path)
    lines = export_path.read_text(encoding="utf-8").splitlines()
    event_index = next(
        index for index, line in enumerate(lines) if '"type":"event"' in line
    )
    payload = json.loads(lines[event_index])
    payload["event_time"] = "2026-01-05T14:30:00"  # naive
    lines[event_index] = _line(payload).rstrip("\n")
    bad_path = tmp_path / "naive.jsonl"
    bad_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    fresh = IntelStore(tmp_path / "fresh.db")
    with pytest.raises(IntelStoreError):
        fresh.import_jsonl(bad_path)
    assert fresh.counts()["events"] == 0


def test_jsonl_import_rejects_non_utf8_file(tmp_path: Path) -> None:
    bad_path = tmp_path / "not-utf8.jsonl"
    bad_path.write_bytes(b"\xff\xfe\x00not utf-8")
    fresh = IntelStore(tmp_path / "fresh.db")
    with pytest.raises(IntelStoreError, match="cannot read JSONL"):
        fresh.import_jsonl(bad_path)
    assert fresh.counts()["events"] == 0


def test_jsonl_import_conflict_is_atomic(tmp_path: Path) -> None:
    source, export_path, events = _round_trip_store(tmp_path)
    target = IntelStore(tmp_path / "target.db")
    # Same event_id as the first exported event, but a different title.
    target.append([_event(revision_id="macro-1", title="different")])

    with pytest.raises(IntelStoreConflictError):
        target.import_jsonl(export_path)
    assert target.counts()["events"] == 1
    assert target.events_as_of(FAR)[0].title == "different"
    assert source.events_as_of(FAR)[0].title == "Café ☕ CPI print"
    assert source.counts()["events"] == 2


def test_export_jsonl_is_atomic_when_source_is_corrupt(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    store = _seed(path, [_event()])
    target = tmp_path / "export.jsonl"
    target.write_text("keep me\n", encoding="utf-8")

    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        connection.execute(
            "UPDATE events SET content_hash = ?", ("0" * 64,)
        )
        _recreate_guards(connection)
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError):
        store.export_jsonl(target)
    assert target.read_text(encoding="utf-8") == "keep me\n"
    assert list(tmp_path.glob(".export.jsonl.*.tmp")) == []


# ---------------------------------------------------------------------------
# Point-in-time series
# ---------------------------------------------------------------------------


def test_series_as_of_excludes_future_and_keeps_latest_vintage(
    tmp_path: Path,
) -> None:
    store = IntelStore(tmp_path / "intel.db")
    past = _event(
        revision_id="past",
        event_time=_dt(hours=-1),
        available_at=_dt(hours=-1),
        raw={"macro": True, "fields": {"yield": 3.9}},
    )
    first = _event(
        revision_id="r1",
        event_time=BASE,
        available_at=BASE,
        raw={"macro": True, "fields": {"yield": 4.0}},
    )
    revision = _event(
        revision_id="r2",
        event_time=BASE,
        available_at=_dt(hours=1),
        raw={"macro": True, "fields": {"yield": 4.5}},
    )
    later = _event(
        revision_id="r3",
        event_time=_dt(hours=2),
        available_at=_dt(hours=2),
        raw={"macro": True, "fields": {"yield": 4.6}},
    )
    future = _event(
        revision_id="future",
        event_time=_dt(hours=3),
        available_at=_dt(hours=10),
        raw={"macro": True, "fields": {"yield": 4.9}},
    )
    store.append([past, first, revision, later, future])

    early = store.series_as_of("fred", "yield", _dt(minutes=30))
    assert list(early.values) == [3.9, 4.0]
    assert list(early.index) == [past.event_time, BASE]

    middle = store.series_as_of("fred", "yield", _dt(hours=2, minutes=30))
    assert list(middle.values) == [3.9, 4.5, 4.6]
    assert list(middle.index) == [past.event_time, BASE, later.event_time]

    full = store.series_as_of("fred", "yield", _dt(hours=10))
    assert list(full.values) == [3.9, 4.5, 4.6, 4.9]
    assert full.index.tz is not None
    assert str(full.index.tz) == "UTC"
    assert full.dtype == "float64"

    assert store.series_as_of("unknown", "yield", FAR).empty


def test_series_dedupes_by_event_time_and_revision(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    store.append(
        [
            _event(
                revision_id="same-revision",
                event_time=BASE,
                available_at=BASE,
                raw={"macro": True, "fields": {"yield": 1.0}},
            ),
            _event(
                revision_id="same-revision",
                event_time=BASE,
                available_at=_dt(hours=1),
                raw={"macro": True, "fields": {"yield": 2.0}},
            ),
        ]
    )

    assert list(store.series_as_of("fred", "yield", _dt(minutes=30)).values) == [
        1.0
    ]
    after = store.series_as_of("fred", "yield", _dt(hours=2))
    assert list(after.values) == [2.0]
    assert len(after) == 1


def test_series_entity_matching_and_field_shapes(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    cpi = _event(
        revision_id="cpi",
        raw={
            "macro": True,
            "entity_id": "macro:US:CPIAUCSL",
            "fields": {"cpi": 3.2},
        },
    )
    company = _event(
        source="sec_8k",
        revision_id="8k",
        event_time=_dt(hours=1),
        entity_ids=("equity:US:AAPL",),
        raw={"fields": {"material_event": 1.0}},
    )
    pair = _event(
        source="gpr",
        revision_id="gpr",
        event_time=_dt(hours=2),
        raw={"macro": True, "field": "gpr", "value": 1.5},
    )
    top_level = _event(
        source="gdelt",
        revision_id="gdelt",
        event_time=_dt(hours=3),
        raw={"macro": True, "gpr": 2.5, "label": "not-numeric"},
    )
    numeric_string = _event(
        source="kalshi",
        revision_id="kalshi",
        event_time=_dt(hours=4),
        raw={"macro": True, "fields": {"probability": "0.62"}},
    )
    store.append([cpi, company, pair, top_level, numeric_string])

    assert list(
        store.series_as_of("macro:US:CPIAUCSL", "cpi", FAR).values
    ) == [3.2]
    # A specific raw series identifier claims the fact: it is addressed by
    # that identifier alone and never lumped under its bare source name.  The
    # source name stays a valid address only for facts that name no series at
    # all (the gpr/gdelt/kalshi facts below).
    assert store.series_as_of("fred", "cpi", FAR).empty
    assert list(
        store.series_as_of("equity:US:AAPL", "material_event", FAR).values
    ) == [1.0]
    assert store.series_as_of("equity:US:MSFT", "material_event", FAR).empty
    assert list(store.series_as_of("gpr", "gpr", FAR).values) == [1.5]
    assert list(store.series_as_of("gdelt", "gpr", FAR).values) == [2.5]
    assert list(
        store.series_as_of("kalshi", "probability", FAR).values
    ) == [0.62]
    assert store.series_as_of("gdelt", "label", FAR).empty


def test_to_pit_records_flattens_numeric_payload_fields() -> None:
    event = _event(
        source="fred",
        raw={
            "macro": True,
            "entity_id": "macro:US:DGS10",
            "fields": {"yield": 4.1, "spread": 0.8},
            "field": "yield_dup",
            "value": 4.2,
            "count": 3,
            "label": "not-numeric",
        },
    )
    records = to_pit_records(event)
    by_field = {record.field: record for record in records}

    assert set(by_field) == {"yield", "spread", "yield_dup", "count"}
    assert by_field["yield"].value == 4.1
    assert by_field["spread"].value == 0.8
    assert by_field["yield_dup"].value == 4.2
    assert by_field["count"].value == 3.0
    assert all(record.entity_id == "macro:US:DGS10" for record in records)
    assert all(record.source == "fred" for record in records)
    assert all(record.revision_id == event.revision_id for record in records)
    assert all(record.event_time == event.event_time for record in records)
    assert all(record.available_at == event.available_at for record in records)
    assert IntelStore.to_pit_records(event) == records


def test_to_pit_records_precedence_matches_series_reads(
    tmp_path: Path,
) -> None:
    value_only = _event(
        source="fred", raw={"macro": True, "value": 4.2}
    )
    assert {
        record.field: record.value
        for record in to_pit_records(value_only)
    } == {"value": 4.2}

    # A field present in the structured map but non-numeric is claimed there:
    # neither the series nor the PIT conversion silently falls through to a
    # different top-level number.
    shadowed = _event(
        source="fred",
        revision_id="shadowed",
        event_time=_dt(hours=1),
        raw={
            "macro": True,
            "fields": {"yield": "not-a-number"},
            "yield": 9.9,
            "spread": 0.8,
        },
    )
    by_field = {
        record.field: record.value for record in to_pit_records(shadowed)
    }
    assert by_field == {"spread": 0.8}

    store = IntelStore(tmp_path / "intel.db")
    store.append([value_only, shadowed])
    assert list(store.series_as_of("fred", "value", FAR).values) == [4.2]
    assert store.series_as_of("fred", "yield", FAR).empty
    assert list(store.series_as_of("fred", "spread", FAR).values) == [0.8]


def test_to_pit_records_handles_multiple_entities_and_empty_payloads() -> None:
    event = _event(
        source="sec_8k",
        entity_ids=("equity:US:AAPL", "equity:US:MSFT"),
        raw={"fields": {"material_event": 1.0}},
    )
    records = to_pit_records(event)
    assert {record.entity_id for record in records} == {
        "equity:US:AAPL",
        "equity:US:MSFT",
    }
    assert len(records) == 2

    empty = _event(source="fred", raw={"macro": True, "label": "only text"})
    assert to_pit_records(empty) == ()

    with pytest.raises(TypeError):
        to_pit_records("not-an-event")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Fail-closed corrupt / tampered databases
# ---------------------------------------------------------------------------


def test_invalid_header_fails_closed_without_reinitializing(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    payload = b"this is definitely not a sqlite database"
    path.write_bytes(payload)

    with pytest.raises(IntelStoreError, match="invalid header|not a SQLite"):
        IntelStore(path)
    assert path.read_bytes() == payload


def test_sqlite_header_with_garbage_pages_fails_closed(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    payload = b"SQLite format 3\x00" + b"\x00" * 200
    path.write_bytes(payload)

    with pytest.raises(IntelStoreError):
        IntelStore(path)
    assert path.read_bytes() == payload


def test_missing_required_table_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "intel.db"
    _seed(path, [_event()])
    with _db(path) as connection:
        connection.execute("DROP TABLE events")
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError, match="missing required table"):
        IntelStore(path)


def test_missing_append_only_trigger_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "intel.db"
    _seed(path, [_event()])
    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_delete")
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError, match="append-only trigger"):
        IntelStore(path)


def test_after_trigger_does_not_satisfy_before_trigger_guard(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    _seed(path, [_event()])
    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        connection.execute(
            "CREATE TRIGGER events_no_update AFTER UPDATE ON events "
            "BEGIN SELECT RAISE(ABORT, 'intel store is append-only'); END"
        )
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError, match="BEFORE UPDATE"):
        IntelStore(path)


def test_schema_version_mismatch_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "intel.db"
    _seed(path, [_event()])
    with _db(path) as connection:
        connection.execute("DROP TRIGGER schema_meta_no_update")
        connection.execute(
            "UPDATE schema_meta SET value = '2' WHERE key = 'schema_version'"
        )
        _recreate_guards(connection)
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError, match="schema_version"):
        IntelStore(path)


def test_row_schema_version_mismatch_fails_closed_on_read(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    store = _seed(path, [_event()])
    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        connection.execute("UPDATE events SET schema_version = 2")
        _recreate_guards(connection)
        connection.commit()

    reopened = IntelStore(path)  # metadata is intact
    with pytest.raises(IntelStoreCorruptionError, match="schema_version"):
        reopened.events_as_of(FAR)
    with pytest.raises(IntelStoreCorruptionError):
        store.events_as_of(FAR)


def test_tampered_content_hash_fails_closed_on_read(tmp_path: Path) -> None:
    path = tmp_path / "intel.db"
    store = _seed(path, [_event()])
    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        connection.execute(
            "UPDATE events SET content_hash = ?", ("0" * 64,)
        )
        _recreate_guards(connection)
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError, match="content_hash"):
        store.events_as_of(FAR)
    reopened = IntelStore(path)
    with pytest.raises(IntelStoreCorruptionError, match="content_hash"):
        reopened.events_as_of(FAR)


def test_tampered_raw_payload_fails_closed_on_read(tmp_path: Path) -> None:
    path = tmp_path / "intel.db"
    store = _seed(path, [_event()])
    tampered_raw = canonical_json(
        {"macro": True, "fields": {"yield": 9.9}}
    )
    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        connection.execute("UPDATE events SET raw = ?", (tampered_raw,))
        _recreate_guards(connection)
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError, match="content_hash"):
        store.events_as_of(FAR)


def test_append_fails_closed_if_guards_are_removed_at_runtime(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    store = _seed(path, [_event()])
    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError, match="append-only trigger"):
        store.append([_event(revision_id="new")])
    # Verify the rollback through a direct connection: the store's own read
    # path now (correctly) refuses to touch a database without guards too.
    with _db(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_read_fails_closed_if_guards_are_removed_at_runtime(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    store = _seed(path, [_event()])
    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError, match="append-only trigger"):
        store.events_as_of(FAR)
    with pytest.raises(IntelStoreCorruptionError, match="append-only trigger"):
        store.counts()


def test_empty_existing_file_fails_closed(tmp_path: Path) -> None:
    # A zero-byte file may be a store truncated by a crash or an attacker.
    # Initializing it would hide data loss, so it must fail closed and stay
    # untouched until an operator explicitly removes it.
    path = tmp_path / "intel.db"
    path.touch()
    with pytest.raises(IntelStoreError, match="empty"):
        IntelStore(path)
    assert path.read_bytes() == b""


def test_truncated_store_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "intel.db"
    _seed(path, [_event()])
    path.write_bytes(b"")
    with pytest.raises(IntelStoreError, match="empty"):
        IntelStore(path)
    assert path.read_bytes() == b""


# ---------------------------------------------------------------------------
# Regression: reviewer-task findings on SPEC-W3-01 (I1 / I2 / I3 / I5 / I6)
# ---------------------------------------------------------------------------


# -- I1: source whitelist, event id format/derivation, strict macro bool ----


def test_source_must_be_a_valid_intel_source() -> None:
    for source in sorted(VALID_INTEL_SOURCES):
        _event(source=source)
    with pytest.raises(ValueError, match="source"):
        _event(source="bloomberg")
    with pytest.raises(ValueError, match="source"):
        _event(source="")


def test_event_id_must_be_lowercase_64_char_sha256_hex() -> None:
    with pytest.raises(ValueError, match="event_id"):
        _event(event_id="z" * 64)
    with pytest.raises(ValueError, match="event_id"):
        _event(event_id="A" * 64)
    with pytest.raises(ValueError, match="event_id"):
        _event(event_id="a" * 63)
    with pytest.raises(ValueError, match="event_id"):
        _event(event_id="nonsense")


def test_event_id_must_match_natural_key_derivation() -> None:
    raw = {
        "natural_key": "0000320193-26-000001",
        "fields": {"material_event": 1.0},
    }
    derived = compute_event_id("sec_8k", "0000320193-26-000001", BASE)
    event = _event(
        source="sec_8k",
        revision_id="filing-1",
        raw=raw,
        event_id=derived,
    )
    assert event.event_id == derived

    # The derivation is timezone-representation independent.
    plus_two = timezone(timedelta(hours=2))
    shifted = _event(
        source="sec_8k",
        revision_id="filing-1",
        available_at=datetime(2026, 1, 5, 16, 30, tzinfo=plus_two),
        raw=raw,
        event_id=derived,
    )
    assert shifted.event_id == derived

    # A well-formed but un-derived id is rejected once natural_key is present.
    with pytest.raises(ValueError, match="event_id"):
        _event(
            source="sec_8k",
            revision_id="filing-1",
            raw=raw,
            event_id=EVENT_ID,
        )


def test_macro_flag_must_be_a_strict_boolean() -> None:
    for bad_macro in ("yes", "true", 1, 0, [True], {"value": True}):
        with pytest.raises(ValueError, match="macro"):
            _event(raw={"macro": bad_macro, "fields": {"yield": 1.0}})
        with pytest.raises(ValueError, match="macro"):
            _event(
                source="sec_8k",
                entity_ids=("equity:US:AAPL",),
                raw={"macro": bad_macro, "fields": {"material_event": 1.0}},
            )

    # A strict False is valid JSON but never authorizes an entity-free event.
    with pytest.raises(ValueError, match="entity_ids"):
        _event(
            source="sec_8k",
            entity_ids=(),
            raw={"macro": False, "fields": {"material_event": 1.0}},
        )
    # A strict True does.
    assert _event(
        source="sec_8k",
        entity_ids=(),
        raw={"macro": True, "fields": {"material_event": 1.0}},
    ).entity_ids == ()


def test_append_rejects_one_natural_event_under_two_event_ids(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    store = IntelStore(path)
    raw = {"macro": True, "fields": {"yield": 4.1}}
    content_hash = compute_content_hash(raw)
    # The exact same content (identical raw payload) under two different
    # derived event ids is one natural fact stored twice: rejected.
    first = _event(
        revision_id="r1",
        raw=raw,
        event_id=compute_event_id("fred", "r1", BASE),
    )
    second = _event(
        revision_id="r1",
        raw=raw,
        event_id=compute_event_id("fred", content_hash, BASE),
    )
    assert first.event_id != second.event_id
    assert first.content_hash == second.content_hash

    assert store.append([first]) == 1
    with pytest.raises(IntelStoreConflictError, match="natural event"):
        store.append([second])
    assert store.counts()["events"] == 1

    # Same content twice inside one batch is also rejected, atomically.
    third = _event(
        revision_id="r2",
        event_time=_dt(hours=1),
        raw=raw,
        event_id=compute_event_id("fred", "r2", _dt(hours=1)),
    )
    fourth = _event(
        revision_id="r2",
        event_time=_dt(hours=1),
        raw=raw,
        event_id=compute_event_id("fred", content_hash, _dt(hours=1)),
    )
    with pytest.raises(IntelStoreConflictError):
        store.append([third, fourth])
    assert store.counts()["events"] == 1

    # The DB-level PIT UNIQUE backstop exists: the same natural fact can
    # never be stored twice under two event ids.
    with _db(path) as connection:
        unique_columns = set()
        for index in connection.execute("PRAGMA index_list(events)"):
            if int(index[2]) != 1:
                continue
            columns = tuple(
                row[2]
                for row in connection.execute(
                    f"PRAGMA index_info({index[1]})"
                )
            )
            unique_columns.add(columns)
        assert (
            "source",
            "entity_ids",
            "event_time",
            "revision_id",
            "available_at",
            "content_hash",
        ) in unique_columns


# -- I2: empty filter verifies integrity; strict entity matching -----------


def test_empty_filter_still_verifies_store_integrity(tmp_path: Path) -> None:
    path = tmp_path / "intel.db"
    store = _seed(path, [_event()])
    assert store.events_as_of(FAR, entity_ids=[]) == ()
    assert store.events_as_of(FAR, sources=[]) == ()

    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError, match="append-only trigger"):
        store.events_as_of(FAR, entity_ids=[])
    with pytest.raises(IntelStoreCorruptionError, match="append-only trigger"):
        store.events_as_of(FAR, sources=[])


def test_entity_matching_is_strict_for_entity_carrying_events(
    tmp_path: Path,
) -> None:
    # A contradicting raw entity id on an entity-carrying event is rejected
    # at construction: it can never re-attribute a company event.
    with pytest.raises(ValueError, match="entity_id"):
        _event(
            source="sec_8k",
            entity_ids=("equity:US:AAPL",),
            raw={
                "entity_id": "equity:US:MSFT",
                "fields": {"material_event": 1.0},
            },
        )

    store = IntelStore(tmp_path / "intel.db")
    company = _event(
        source="sec_8k",
        revision_id="8k",
        event_time=_dt(hours=1),
        entity_ids=("equity:US:AAPL",),
        raw={"fields": {"material_event": 1.0}},
    )
    macro = _event(
        revision_id="macro",
        raw={
            "macro": True,
            "entity_id": "macro:US:CPIAUCSL",
            "fields": {"cpi": 1.0},
        },
    )
    store.append([company, macro])

    # When entity_ids are declared, ONLY they match.
    assert store.events_as_of(FAR, entity_ids=["equity:US:AAPL"]) == (company,)
    assert store.events_as_of(FAR, entity_ids=["equity:US:MSFT"]) == ()
    assert store.events_as_of(FAR, entity_ids=["macro:US:CPIAUCSL"]) == (macro,)
    # The raw entity_id claims the fact: it is addressed by that identifier
    # alone and never lumped under its bare source name.
    assert store.events_as_of(FAR, entity_ids=["fred"]) == ()
    assert list(
        store.series_as_of("equity:US:AAPL", "material_event", FAR).values
    ) == [1.0]
    assert store.series_as_of("equity:US:MSFT", "material_event", FAR).empty
    # Entity-free macro events are addressed by their raw identifiers; only
    # facts that name no series fall back to the source name.
    assert list(store.series_as_of("macro:US:CPIAUCSL", "cpi", FAR).values) == [
        1.0
    ]
    assert store.series_as_of("fred", "cpi", FAR).empty


# -- I3: recursive triggers block REPLACE; exact trigger DDL verification ---


def test_insert_or_replace_is_blocked_when_recursive_triggers_are_on(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    store = _seed(path, [_event()])
    connection = store._connect()
    try:
        assert (
            connection.execute("PRAGMA recursive_triggers").fetchone()[0] == 1
        )
        row = connection.execute("SELECT * FROM events").fetchone()
        placeholders = ",".join("?" for _ in tuple(row))
        for statement in (
            f"INSERT OR REPLACE INTO events VALUES ({placeholders})",
            f"REPLACE INTO events VALUES ({placeholders})",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                connection.execute(statement, tuple(row))
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "REPLACE INTO schema_meta VALUES (?, ?)",
                ("schema_version", "evil-store"),
            )
        # The guarded rows are untouched and genuinely new keys still insert.
        assert connection.execute("SELECT * FROM events").fetchone() == row
        connection.execute(
            "INSERT INTO schema_meta (key, value) VALUES (?, ?)",
            ("probe", "first"),
        )
        # A second insert of the same key is a replacement attempt and is
        # aborted even by INSERT OR IGNORE (BEFORE INSERT fires first).
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?, ?)",
                ("probe", "second"),
            )
        assert (
            connection.execute(
                "SELECT value FROM schema_meta WHERE key = 'probe'"
            ).fetchone()[0]
            == "first"
        )
    finally:
        connection.close()

    read_only = store._connect(read_only=True)
    try:
        assert (
            read_only.execute("PRAGMA recursive_triggers").fetchone()[0] == 1
        )
    finally:
        read_only.close()


def test_counterfeit_trigger_with_guard_text_in_comment_is_rejected(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    _seed(path, [_event()])
    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        connection.execute(
            "CREATE TRIGGER events_no_update BEFORE UPDATE ON events "
            "BEGIN /* 'intel store is append-only' */ SELECT 1; END"
        )
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError, match="BEFORE UPDATE"):
        IntelStore(path)


def test_non_aborting_trigger_with_guard_text_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "intel.db"
    _seed(path, [_event()])
    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_delete")
        connection.execute(
            "CREATE TRIGGER events_no_delete BEFORE DELETE ON events "
            "BEGIN SELECT RAISE(IGNORE), 'intel store is append-only'; END"
        )
        connection.commit()

    with pytest.raises(IntelStoreCorruptionError, match="BEFORE DELETE"):
        IntelStore(path)


def test_trigger_ddl_verification_normalizes_whitespace_and_case(
    tmp_path: Path,
) -> None:
    path = tmp_path / "intel.db"
    store = _seed(path, [_event()])
    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        connection.execute(
            "create trigger if not exists events_no_update "
            "before update on events begin "
            "select raise(abort, 'intel store is append-only'); end"
        )
        connection.commit()
    # Whitespace/case variants of the exact canonical DDL are accepted.
    assert store.events_as_of(FAR)

    # A trigger with different semantics is not.
    with _db(path) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        connection.execute(
            "CREATE TRIGGER events_no_update BEFORE UPDATE ON events "
            "BEGIN SELECT RAISE(ABORT, 'different message'); END"
        )
        connection.commit()
    with pytest.raises(IntelStoreCorruptionError, match="BEFORE UPDATE"):
        store.events_as_of(FAR)


# -- I5 / I6: lossless JSONL round-trip, metadata-only import, conflicts ----


def _db_rows(path: Path) -> list[dict]:
    with _db(path) as connection:
        events = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM events ORDER BY event_id"
            )
        ]
        rejected = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM rejected ORDER BY event_id, filter_version, "
                "decided_at"
            )
        ]
    return events + rejected


def test_jsonl_round_trip_restores_inserted_at_and_created_at(
    tmp_path: Path,
) -> None:
    source, export_path, _ = _round_trip_store(tmp_path)
    target = IntelStore(tmp_path / "target.db")

    assert target.import_jsonl(export_path) == 3

    # Every column -- including each row's inserted_at -- round-trips losslessly.
    assert _db_rows(target.path) == _db_rows(source.path)
    assert _meta(target.path) == _meta(source.path)  # incl. created_at
    # A full export after the round-trip is byte-identical.
    reexport = tmp_path / "reexport.jsonl"
    assert target.export_jsonl(reexport) == 3
    assert reexport.read_text(encoding="utf-8") == export_path.read_text(
        encoding="utf-8"
    )


def test_jsonl_metadata_only_import_restores_schema_meta(tmp_path: Path) -> None:
    source, export_path, _ = _round_trip_store(tmp_path)
    lines = export_path.read_text(encoding="utf-8").splitlines()
    meta_only = tmp_path / "meta-only.jsonl"
    meta_only.write_text(lines[0] + "\n", encoding="utf-8")

    target = IntelStore(tmp_path / "target.db")
    # No event/rejected rows at all: metadata is still restored, never skipped.
    assert target.import_jsonl(meta_only) == 0
    assert _meta(target.path) == _meta(source.path)  # incl. created_at
    assert target.counts() == {"events": 0, "rejected": 0, "sources": 0}
    # Re-importing the same metadata is idempotent.
    assert target.import_jsonl(meta_only) == 0
    assert _meta(target.path) == _meta(source.path)


def test_jsonl_import_rejects_conflicting_schema_meta(tmp_path: Path) -> None:
    source, export_path, _ = _round_trip_store(tmp_path)
    lines = export_path.read_text(encoding="utf-8").splitlines()

    # 1) A schema_meta key that contradicts the store's own value is
    #    rejected instead of silently ignored (ON CONFLICT DO NOTHING).
    payload = json.loads(lines[0])
    payload["schema_meta"]["schema_version"] = "999"
    bad_meta = tmp_path / "bad-meta.jsonl"
    bad_meta.write_text(
        _meta_line(payload) + "\n".join(lines[1:]) + "\n", encoding="utf-8"
    )
    target = IntelStore(tmp_path / "target.db")
    with pytest.raises(IntelStoreConflictError, match="schema_meta"):
        target.import_jsonl(bad_meta)
    assert target.counts()["events"] == 0

    # 2) Imported metadata whose summary versions contradict the marker
    #    order is rejected: summary keys must never misrepresent the
    #    version history.
    payload = json.loads(lines[0])
    payload["schema_meta"]["latest_filter_version"] = "4g-v9"
    bad_rows = tmp_path / "bad-rows.jsonl"
    bad_rows.write_text(
        _meta_line(payload) + "\n".join(lines[1:]) + "\n", encoding="utf-8"
    )
    with pytest.raises(IntelStoreError, match="misrepresent"):
        target.import_jsonl(bad_rows)
    assert target.counts()["events"] == 0

    # 3) A created_at conflict is rejected once the store holds data (only a
    #    provably empty store's auto-generated stamp is restore-eligible).
    holder = IntelStore(tmp_path / "holder.db")
    holder.append([_event(revision_id="holder")])
    with pytest.raises(IntelStoreConflictError, match="created_at"):
        holder.import_jsonl(export_path)
    assert holder.counts()["events"] == 1

    # 4) Even a metadata-only import must not silently ignore a conflict.
    meta_only_conflict = tmp_path / "meta-only-conflict.jsonl"
    meta_only_conflict.write_text(lines[0] + "\n", encoding="utf-8")
    with pytest.raises(IntelStoreConflictError, match="created_at"):
        holder.import_jsonl(meta_only_conflict)


def test_jsonl_import_restores_exported_inserted_at_verbatim(
    tmp_path: Path,
) -> None:
    source, export_path, _ = _round_trip_store(tmp_path)
    lines = export_path.read_text(encoding="utf-8").splitlines()
    event_index = next(
        index for index, line in enumerate(lines) if '"type":"event"' in line
    )
    payload = json.loads(lines[event_index])
    assert payload["inserted_at"]  # exported with every event line
    # The single crafted row carries its own filter_version, so the header's
    # schema_meta must declare that same version (no misrepresentation).
    meta_payload = json.loads(lines[0])
    for key in ("filter_version", "latest_filter_version"):
        meta_payload["schema_meta"][key] = payload["filter_version"]
    for key in ("ontology_version", "latest_ontology_version"):
        meta_payload["schema_meta"][key] = payload["ontology_version"]
    # The single crafted row carries only its own versions, so the marker
    # keys must declare exactly those versions too (no misrepresentation).
    meta_payload["schema_meta"] = {
        key: value
        for key, value in meta_payload["schema_meta"].items()
        if not (
            (
                key.startswith("filter_version:")
                and key != f"filter_version:{payload['filter_version']}"
            )
            or (
                key.startswith("ontology_version:")
                and key
                != f"ontology_version:{payload['ontology_version']}"
            )
        )
    }
    crafted = tmp_path / "crafted.jsonl"
    crafted.write_text(
        "\n".join([_line(meta_payload).rstrip("\n"), _line(payload).rstrip("\n")])
        + "\n",
        encoding="utf-8",
    )

    target = IntelStore(tmp_path / "target.db")
    assert target.import_jsonl(crafted) == 1
    with _db(target.path) as connection:
        stored = connection.execute(
            "SELECT inserted_at FROM events"
        ).fetchone()[0]
    assert stored == payload["inserted_at"]

    # A malformed inserted_at is rejected, never invented.
    payload["inserted_at"] = "2026-01-05T14:30:00"  # naive
    broken = tmp_path / "broken.jsonl"
    broken.write_text(
        "\n".join([_line(meta_payload).rstrip("\n"), _line(payload).rstrip("\n")])
        + "\n",
        encoding="utf-8",
    )
    fresh = IntelStore(tmp_path / "fresh.db")
    with pytest.raises(IntelStoreError):
        fresh.import_jsonl(broken)
    assert fresh.counts()["events"] == 0


# ---------------------------------------------------------------------------
# Regression: SPEC-W3-01 reviewer fixes I1..I6
# ---------------------------------------------------------------------------


def test_independent_connection_insert_or_replace_is_blocked_at_db_level(
    tmp_path: Path,
) -> None:
    """BEFORE INSERT guards abort replacement with recursive_triggers OFF.

    An external ``sqlite3.connect(db_path)`` never enables recursive_triggers,
    so ``INSERT OR REPLACE`` would bypass the BEFORE DELETE guards -- the
    BEFORE INSERT no-replace triggers abort it at the database level.
    """

    path = tmp_path / "intel.db"
    store = _seed(path, [_event()])
    store.insert_rejected(_verdict())

    connection = sqlite3.connect(str(path))  # independent, un-configured
    try:
        assert (
            connection.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        )
        event_row = tuple(
            connection.execute("SELECT * FROM events").fetchone()
        )
        verdict_row = tuple(
            connection.execute("SELECT * FROM rejected").fetchone()
        )
        event_slots = ",".join("?" for _ in event_row)
        verdict_slots = ",".join("?" for _ in verdict_row)
        for statement, params in (
            (
                f"INSERT OR REPLACE INTO events VALUES ({event_slots})",
                event_row,
            ),
            (f"REPLACE INTO events VALUES ({event_slots})", event_row),
            (
                f"INSERT OR REPLACE INTO rejected VALUES ({verdict_slots})",
                verdict_row,
            ),
            (
                f"REPLACE INTO rejected VALUES ({verdict_slots})",
                verdict_row,
            ),
            (
                "INSERT OR REPLACE INTO schema_meta VALUES (?, ?)",
                ("schema_version", "999"),
            ),
            (
                "REPLACE INTO schema_meta VALUES (?, ?)",
                ("schema_version", "999"),
            ),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                connection.execute(statement, params)
            connection.rollback()
        assert (
            connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            == 1
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM rejected").fetchone()[0]
            == 1
        )
        assert (
            connection.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()[0]
            == "1"
        )
        # A genuinely new key still inserts: the guard blocks replacement.
        connection.execute(
            "INSERT INTO schema_meta (key, value) VALUES (?, ?)",
            ("probe", "1"),
        )
        connection.commit()
    finally:
        connection.close()


def test_schema_meta_never_drops_or_deletes_and_created_at_is_lazy(
    tmp_path: Path,
) -> None:
    """No DROP/DELETE SQL anywhere; created_at materializes exactly once."""

    store_source = (
        Path(__file__).resolve().parents[2] / "src" / "intel" / "store.py"
    ).read_text(encoding="utf-8")
    for forbidden in ("DROP TRIGGER", "DROP TABLE", "DELETE FROM"):
        assert forbidden not in store_source

    path = tmp_path / "intel.db"
    store = IntelStore(path)
    # A fresh store carries no creation stamp until its first write/export.
    assert "created_at" not in _meta(path)

    store.append([_event()])
    created_at = _meta(path)["created_at"]

    export_path = tmp_path / "intel.jsonl"
    store.export_jsonl(export_path)
    assert _meta(path)["created_at"] == created_at  # never replaced
    meta_line = json.loads(
        export_path.read_text(encoding="utf-8").splitlines()[0]
    )
    assert meta_line["schema_meta"]["created_at"] == created_at

    # import_jsonl inserts the exported created_at exactly once...
    target = IntelStore(tmp_path / "target.db")
    assert "created_at" not in _meta(target.path)
    target.import_jsonl(export_path)
    assert _meta(target.path)["created_at"] == created_at
    assert target.import_jsonl(export_path) == 0  # idempotent, never replaced
    assert _meta(target.path)["created_at"] == created_at

    # ...and a different value is a conflict once one exists.
    conflicting = tmp_path / "conflict.jsonl"
    conflicting.write_text(
        _line(
            {
                "type": "meta",
                "schema_meta": {
                    "schema_version": "1",
                    "created_at": "2000-01-01T00:00:00+00:00",
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(IntelStoreConflictError, match="created_at"):
        target.import_jsonl(conflicting)
    assert _meta(target.path)["created_at"] == created_at

    # schema_meta() materializes the stamp on first call too.
    fresh = IntelStore(tmp_path / "fresh.db")
    assert "created_at" not in _meta(fresh.path)
    snapshot = fresh.schema_meta()
    assert snapshot["created_at"] == _meta(fresh.path)["created_at"]


def test_event_id_must_be_derived_and_pit_key_permits_distinct_facts(
    tmp_path: Path,
) -> None:
    # A random 64-hex id matches no deterministic key and is rejected.
    with pytest.raises(
        ValueError,
        match=r"event_id must equal sha256\(source\|natural_key\|available_at\)",
    ):
        _event(event_id=EVENT_ID)

    # Each deterministic derivation key is accepted without a natural_key.
    by_revision = _event(revision_id="rev-x")
    assert by_revision.event_id == compute_event_id("fred", "rev-x", BASE)

    entity_ids = ("equity:US:AAPL",)
    composite = f"{'|'.join(entity_ids)}|{BASE.isoformat()}|rev-y"
    by_composite = _event(
        source="sec_8k",
        revision_id="rev-y",
        entity_ids=entity_ids,
        event_id=compute_event_id("sec_8k", composite, BASE),
    )
    assert by_composite.event_id == compute_event_id(
        "sec_8k", composite, BASE
    )

    raw = {"macro": True, "fields": {"yield": 4.1}}
    content_hash = compute_content_hash(raw)
    by_hash = _event(
        raw=raw,
        content_hash=content_hash,
        event_id=compute_event_id("fred", content_hash, BASE),
    )
    assert by_hash.event_id == compute_event_id("fred", content_hash, BASE)

    # PIT uniqueness key: two distinct facts that share source, revision_id
    # and available_at may both be stored...
    path = tmp_path / "intel.db"
    store = IntelStore(path)
    apple = _event(
        source="sec_8k",
        revision_id="pit-1",
        entity_ids=("equity:US:AAPL",),
        raw={"natural_key": "pit-a", "fields": {"material_event": 1.0}},
        event_id=compute_event_id("sec_8k", "pit-a", BASE),
    )
    msft = _event(
        source="sec_8k",
        revision_id="pit-1",
        entity_ids=("equity:US:MSFT",),
        raw={"natural_key": "pit-b", "fields": {"material_event": 1.0}},
        event_id=compute_event_id("sec_8k", "pit-b", BASE),
    )
    earlier = _event(
        source="sec_8k",
        revision_id="pit-1",
        entity_ids=("equity:US:AAPL",),
        event_time=BASE - timedelta(hours=1),
        available_at=BASE,
        raw={"natural_key": "pit-d", "fields": {"material_event": 0.5}},
        event_id=compute_event_id("sec_8k", "pit-d", BASE),
    )
    assert store.append([apple, msft, earlier]) == 3

    # A different content at the same PIT tuple is a different fact and is
    # accepted (the PIT uniqueness key includes content_hash)...
    clone = _event(
        source="sec_8k",
        revision_id="pit-1",
        entity_ids=("equity:US:AAPL",),
        raw={"natural_key": "pit-c", "fields": {"material_event": 2.0}},
        event_id=compute_event_id("sec_8k", "pit-c", BASE),
        title="different",
    )
    assert store.append([clone]) == 1
    assert store.counts()["events"] == 4

    # ...while identical content under a different event_id is one fact
    # stored twice and stays a conflict.
    same_raw = {"macro": True, "fields": {"yield": 4.1}}
    same_hash = compute_content_hash(same_raw)
    twin = _event(
        revision_id="pit-1",
        event_time=_dt(hours=3),
        raw=same_raw,
        event_id=compute_event_id("fred", same_hash, _dt(hours=3)),
    )
    double = _event(
        revision_id="pit-1",
        event_time=_dt(hours=3),
        raw=same_raw,
        event_id=compute_event_id("fred", "pit-1", _dt(hours=3)),
    )
    assert twin.event_id != double.event_id
    assert store.append([double]) == 1
    with pytest.raises(IntelStoreConflictError, match="natural event"):
        store.append([twin])
    assert store.counts()["events"] == 5


def test_event_raw_is_json_dumpable_but_immutable() -> None:
    event = _event(
        raw={"macro": True, "fields": {"yield": 4.1}, "label": "x"}
    )
    assert isinstance(event.raw, dict)
    # Standard json.dumps works directly on the frozen payload (I4).
    assert json.loads(json.dumps(event.raw)) == {
        "macro": True,
        "fields": {"yield": 4.1},
        "label": "x",
    }
    with pytest.raises(TypeError, match="does not support item assignment"):
        event.raw["k"] = "v"
    for mutate in (
        lambda: event.raw.__setitem__("k", "v"),
        lambda: event.raw.__delitem__("label"),
        lambda: event.raw.pop("label"),
        lambda: event.raw.popitem(),
        lambda: event.raw.clear(),
        lambda: event.raw.update({"k": "v"}),
        lambda: event.raw.setdefault("k", "v"),
        lambda: event.raw.__ior__({"k": "v"}),
    ):
        with pytest.raises(TypeError, match="does not support item assignment"):
            mutate()


def test_import_validates_every_schema_meta_key(tmp_path: Path) -> None:
    _source, export_path, _ = _round_trip_store(tmp_path)
    lines = export_path.read_text(encoding="utf-8").splitlines()
    base_meta = json.loads(lines[0])["schema_meta"]
    rows = lines[1:]

    cases = (
        ("unknown", {"bogus": "1"}, "unknown"),
        ("marker-value", {"filter_version:4g-v1": "2"}, "value '1'"),
        ("empty-version", {"ontology_version:": "1"}, "empty version"),
        ("filter-prefix", {"filter_version:5g-v1": "1"}, "must start"),
        ("marker-not-in-rows", {"filter_version:4g-v9": "1"}, "misrepresent"),
    )
    for label, extra, match in cases:
        meta = dict(base_meta)
        meta.update(extra)
        payload = json.loads(lines[0])
        payload["schema_meta"] = meta
        bad = tmp_path / f"bad-{label}.jsonl"
        bad.write_text(
            "\n".join([_line(payload).rstrip("\n"), *rows]) + "\n",
            encoding="utf-8",
        )
        target = IntelStore(tmp_path / f"target-{label}.db")
        with pytest.raises(IntelStoreError, match=match):
            target.import_jsonl(bad)
        assert target.counts()["events"] == 0

    # A row version whose marker is missing while other markers are present
    # misrepresents the rows just as badly.
    meta = {
        key: value
        for key, value in base_meta.items()
        if key != "filter_version:4g-v1"
    }
    payload = json.loads(lines[0])
    payload["schema_meta"] = meta
    bad = tmp_path / "bad-missing-marker.jsonl"
    bad.write_text(
        "\n".join([_line(payload).rstrip("\n"), *rows]) + "\n",
        encoding="utf-8",
    )
    target = IntelStore(tmp_path / "target-missing-marker.db")
    with pytest.raises(IntelStoreError, match="missing marker"):
        target.import_jsonl(bad)
    assert target.counts()["events"] == 0


def test_import_conflicts_when_inserted_at_differs(tmp_path: Path) -> None:
    source, export_path, _ = _round_trip_store(tmp_path)
    lines = export_path.read_text(encoding="utf-8").splitlines()

    for row_type in ("event", "rejected"):
        drifted = []
        changed = False
        for line in lines:
            payload = json.loads(line)
            if not changed and payload.get("type") == row_type:
                payload["inserted_at"] = "2030-01-01T00:00:00+00:00"
                changed = True
                drifted.append(_line(payload).rstrip("\n"))
            else:
                drifted.append(line)
        drift_path = tmp_path / f"drift-{row_type}.jsonl"
        drift_path.write_text("\n".join(drifted) + "\n", encoding="utf-8")

        target = IntelStore(tmp_path / f"target-{row_type}.db")
        assert target.import_jsonl(export_path) == 3
        # An identical row whose inserted_at differs is a conflict.
        with pytest.raises(IntelStoreConflictError, match="inserted_at"):
            target.import_jsonl(drift_path)
        # The failed import left the store unchanged.
        assert target.counts() == source.counts()


# ---------------------------------------------------------------------------
# SPEC-W3-01 review regressions: concurrent initialization safety, C-level
# raw immutability, PIT key with content_hash, historical version markers
# ---------------------------------------------------------------------------


def test_concurrent_initialization_never_unlinks_existing_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store another process creates mid-initialization is adopted as-is.

    Losing the creation race must never unlink (or replace) the file the
    winner put on disk -- the old failure path deleted ``self.path`` in its
    exception handler and could destroy the other process's store.
    """

    competitor_path = tmp_path / "competitor.db"
    competitor = IntelStore(competitor_path)
    competitor.append([_event(revision_id="other-process")])
    competitor_bytes = competitor_path.read_bytes()
    competitor_created_at = _meta(competitor_path)["created_at"]

    path = tmp_path / "intel.db"
    real_link = os.link

    def racing_link(src, dst, **kwargs):  # noqa: ANN001, ANN003
        if not Path(dst).exists():
            path.write_bytes(competitor_bytes)  # the "other process" wins
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(intel_store.os, "link", racing_link)
    store = IntelStore(path)

    # The winner's store survives byte-for-byte and is adopted, not rebuilt.
    assert path.read_bytes() == competitor_bytes
    assert _meta(path)["created_at"] == competitor_created_at
    assert store.counts() == {"events": 1, "rejected": 0, "sources": 1}
    assert [event.revision_id for event in store.events_as_of(FAR)] == [
        "other-process"
    ]
    # No initialization litter is left behind.
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".init.tmp")]


def test_failed_open_of_concurrent_file_never_unlinks_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "intel.db"
    garbage = b"this is definitely not a sqlite database"
    real_link = os.link

    def racing_link(src, dst, **kwargs):  # noqa: ANN001, ANN003
        if not Path(dst).exists():
            path.write_bytes(garbage)  # the "other process" wrote garbage
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(intel_store.os, "link", racing_link)
    with pytest.raises(IntelStoreCorruptionError):
        IntelStore(path)

    # A failed open never deletes the store (or file) already on disk.
    assert path.read_bytes() == garbage
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".init.tmp")]


def test_failed_initialization_leaves_no_store_and_no_tmp_litter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "intel.db"

    def broken_link(src, dst, **kwargs):  # noqa: ANN001, ANN003
        raise OSError("simulated link failure")

    monkeypatch.setattr(intel_store.os, "link", broken_link)
    with pytest.raises(IntelStoreError, match="cannot create"):
        IntelStore(path)
    assert not path.exists()
    # No half-built store or temporary sibling is left behind.
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".init.tmp")]


def test_dict_setitem_bypass_never_mutates_raw_or_persisted_payload(
    tmp_path: Path,
) -> None:
    raw = {"macro": True, "fields": {"yield": 4.1}, "label": "x"}
    event = _event(raw=raw)
    pristine = canonical_json(event.raw)

    # FrozenDict subclasses dict, so dict.__setitem__ called directly bypasses
    # its guards.  It must only ever mutate a detached temporary copy.
    stolen = event.raw
    dict.__setitem__(stolen, "x", 2)
    assert stolen["x"] == 2  # the temporary copy really did change
    assert canonical_json(event.raw) == pristine
    assert "x" not in event.raw
    assert isinstance(event.raw, dict)
    assert compute_content_hash(event.raw) == event.content_hash
    json.dumps(event.raw)  # standard serialization still works

    store = IntelStore(tmp_path / "intel.db")
    assert store.append([event]) == 1

    # Neither the persisted payload nor any later read sees the injected key.
    with _db(tmp_path / "intel.db") as connection:
        (raw_text,) = connection.execute("SELECT raw FROM events").fetchone()
    assert raw_text == pristine
    stored = store.events_as_of(FAR)[0]
    assert stored == event
    assert canonical_json(stored.raw) == pristine
    assert "x" not in stored.raw


def test_two_entity_free_fred_series_share_the_pit_tuple(tmp_path: Path) -> None:
    store = IntelStore(tmp_path / "intel.db")
    dgs10 = _event(
        revision_id="2026-01-05",
        title="DGS10",
        raw={
            "natural_key": "fred:DGS10:2026-01-05",
            "series_id": "DGS10",
            "macro": True,
            "fields": {"yield": 4.25},
        },
        event_id=compute_event_id("fred", "fred:DGS10:2026-01-05", BASE),
    )
    dgs2 = _event(
        revision_id="2026-01-05",
        title="DGS2",
        raw={
            "natural_key": "fred:DGS2:2026-01-05",
            "series_id": "DGS2",
            "macro": True,
            "fields": {"yield": 4.10},
        },
        event_id=compute_event_id("fred", "fred:DGS2:2026-01-05", BASE),
    )
    # Same source, entity_ids, event_time, revision_id and available_at but
    # different natural_key / payload / event_id: two distinct series, both
    # must be accepted.
    assert store.append([dgs10, dgs2]) == 2
    assert store.counts()["events"] == 2
    assert {event.title for event in store.events_as_of(FAR)} == {
        "DGS10",
        "DGS2",
    }

    # Each series is addressed by its own identifier with zero cross-series
    # collision: DGS10 never leaks into the DGS2 read and vice versa, and
    # neither series is lumped under the shared "fred" source name while it
    # names itself.
    assert store.series_as_of("DGS10", "yield", FAR).tolist() == [4.25]
    assert store.series_as_of("DGS2", "yield", FAR).tolist() == [4.10]
    assert store.series_as_of("fred", "yield", FAR).empty

    # The exact same content under two different event_ids is still rejected.
    clone_raw = {"macro": True, "fields": {"yield": 3.9}}
    clone_hash = compute_content_hash(clone_raw)
    double = _event(
        revision_id="dup-1",
        raw=clone_raw,
        event_id=compute_event_id("fred", "dup-1", BASE),
    )
    twin = _event(
        revision_id="dup-1",
        raw=clone_raw,
        event_id=compute_event_id("fred", clone_hash, BASE),
    )
    assert double.event_id != twin.event_id
    assert store.append([double]) == 1
    with pytest.raises(IntelStoreConflictError, match="natural event"):
        store.append([twin])
    assert store.counts()["events"] == 3


def test_metadata_only_import_then_new_version_round_trip(tmp_path: Path) -> None:
    # A: one 1.0.0/4g-v1 row exported; only its meta line is imported into B.
    source = IntelStore(tmp_path / "source.db")
    first = _event(
        revision_id="v1",
        ontology_version="1.0.0",
        filter_version="4g-v1",
    )
    assert source.append([first]) == 1
    export_one = tmp_path / "one.jsonl"
    source.export_jsonl(export_one)
    meta_only = tmp_path / "meta-only.jsonl"
    meta_only.write_text(
        export_one.read_text(encoding="utf-8").splitlines()[0] + "\n",
        encoding="utf-8",
    )

    upgraded = IntelStore(tmp_path / "upgraded.db")
    assert upgraded.import_jsonl(meta_only) == 0  # metadata-only (1.0.0)
    second = _event(
        revision_id="v2",
        event_time=_dt(hours=1),
        ontology_version="1.1.0",
        filter_version="4g-v2",
    )
    assert upgraded.append([second]) == 1

    # The historical 1.0.0 markers survive the metadata-only import, so the
    # export of the newer rows still round-trips into a fresh store.
    export_two = tmp_path / "two.jsonl"
    assert upgraded.export_jsonl(export_two) == 1
    target = IntelStore(tmp_path / "target.db")
    assert target.import_jsonl(export_two) == 1
    meta = target.schema_meta()
    assert meta["ontology_version"] == "1.0.0"
    assert meta["latest_ontology_version"] == "1.1.0"
    assert meta["filter_version"] == "4g-v1"
    assert meta["latest_filter_version"] == "4g-v2"
    assert meta["ontology_version:1.0.0"] == "1"
    assert meta["ontology_version:1.1.0"] == "1"
    assert [event.revision_id for event in target.events_as_of(FAR)] == ["v2"]

    # Swapped ontology_version / latest_ontology_version summary keys are
    # rejected: they contradict the marker order.
    lines = export_two.read_text(encoding="utf-8").splitlines()
    payload = json.loads(lines[0])
    schema_meta = payload["schema_meta"]
    schema_meta["ontology_version"], schema_meta["latest_ontology_version"] = (
        schema_meta["latest_ontology_version"],
        schema_meta["ontology_version"],
    )
    swapped = tmp_path / "swapped.jsonl"
    swapped.write_text(
        "\n".join([_meta_line(payload).rstrip("\n"), *lines[1:]]) + "\n",
        encoding="utf-8",
    )
    broken = IntelStore(tmp_path / "broken.db")
    with pytest.raises(IntelStoreError, match="misrepresent"):
        broken.import_jsonl(swapped)
    assert broken.counts()["events"] == 0


def test_metadata_only_import_summary_versions_need_markers_or_rows(
    tmp_path: Path,
) -> None:
    # Regression (SPEC-W3-01): a metadata-only import whose schema_meta
    # carries summary versions but neither <family>:<v> markers nor rows to
    # summarize misrepresents the version history and must be rejected.
    source = IntelStore(tmp_path / "source.db")
    assert source.append([_event(revision_id="v1")]) == 1
    export_path = tmp_path / "one.jsonl"
    source.export_jsonl(export_path)
    payload = json.loads(
        export_path.read_text(encoding="utf-8").splitlines()[0]
    )
    without_markers = {
        key: value
        for key, value in payload["schema_meta"].items()
        if ":" not in key
    }
    summaries = (
        "ontology_version",
        "latest_ontology_version",
        "filter_version",
        "latest_filter_version",
    )
    assert all(key in without_markers for key in summaries)

    for keep, match in (
        (
            ("ontology_version", "latest_ontology_version"),
            "summary ontology_version requires ontology_version:<v> marker "
            "or rows",
        ),
        (
            ("filter_version", "latest_filter_version"),
            "summary filter_version requires filter_version:<v> marker "
            "or rows",
        ),
    ):
        payload["schema_meta"] = {
            key: value
            for key, value in without_markers.items()
            if key not in summaries or key in keep
        }
        bad_path = tmp_path / f"meta-only-{keep[0]}.jsonl"
        bad_path.write_text(
            _meta_line(payload) + "\n", encoding="utf-8"
        )
        fresh = IntelStore(tmp_path / f"fresh-{keep[0]}.db")
        with pytest.raises(IntelStoreError, match=match):
            fresh.import_jsonl(bad_path)
        assert fresh.counts() == {"events": 0, "rejected": 0, "sources": 0}
