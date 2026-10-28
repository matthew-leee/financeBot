"""Append-only point-in-time store for Wave 3 intelligence facts (SPEC-W3-01).

Design
------
* One SQLite database holds ``events``, ``rejected`` and ``schema_meta``.
* Every table is guarded by ``BEFORE UPDATE`` / ``BEFORE DELETE`` triggers that
  abort with ``intel store is append-only``, plus ``BEFORE INSERT``
  no-replacement guards that abort whenever the primary/unique key already
  exists -- so ``INSERT OR REPLACE`` / ``REPLACE INTO`` is refused at the
  database level even on an external connection with
  ``PRAGMA recursive_triggers = OFF``.  There is deliberately no update or
  delete method, and :meth:`IntelStore.vacuum_forbidden` refuses VACUUM because
  it can rewrite/remove pages.
* A row is only returned when it can be validated: the schema version on the
  row matches, timestamps parse as aware UTC, and the raw payload still hashes
  to the stored ``content_hash``.  A modified file therefore fails closed
  instead of being silently re-initialized.
* ``events_as_of`` is the only decision-time read path.  It filters on
  ``available_at <= as_of`` (never ``event_time``) and orders deterministically.
"""

from __future__ import annotations

import json
import math
import numbers
import os
import sqlite3
import tempfile
import threading
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pandas as pd

from src.data import PointInTimeRecord

from .models import (
    FILTER_VERSION_PREFIX,
    MACRO_SOURCES,
    FilterVerdict,
    GateResult,
    IntelEvent,
    canonical_json,
    compute_content_hash,
    ensure_utc,
)

SCHEMA_VERSION = 1
STORE_KIND = "intel_pit_store"
JSONL_FORMAT = "intel-jsonl"
JSONL_FORMAT_VERSION = 1


class IntelStoreError(RuntimeError):
    """Base class for intel-store failures (including corruption and conflicts)."""


class IntelStoreCorruptionError(IntelStoreError):
    """The on-disk store is not the database this schema version expects."""


class IntelStoreConflictError(IntelStoreError):
    """An immutable event id was re-appended with a different payload."""


_REQUIRED_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "events": ("event_id",),
    "rejected": ("event_id", "filter_version", "decided_at"),
    "schema_meta": ("key",),
}

_REQUIRED_COLUMNS: dict[str, frozenset[str]] = {
    "events": frozenset(
        {
            "event_id",
            "source",
            "source_version",
            "event_time",
            "available_at",
            "retrieved_at",
            "entity_ids",
            "title",
            "body",
            "url",
            "content_hash",
            "revision_id",
            "raw",
            "ontology_version",
            "filter_version",
            "schema_version",
            "inserted_at",
        }
    ),
    "rejected": frozenset(
        {
            "event_id",
            "filter_version",
            "ontology_version",
            "passed",
            "confidence",
            "causal_horizon",
            "novelty",
            "decided_at",
            "gate_results",
            "schema_version",
            "inserted_at",
        }
    ),
    "schema_meta": frozenset({"key", "value"}),
}

_REQUIRED_TRIGGERS: dict[str, tuple[str, str]] = {
    "events_no_update": ("events", "update"),
    "events_no_delete": ("events", "delete"),
    "events_no_replace": ("events", "insert"),
    "rejected_no_update": ("rejected", "update"),
    "rejected_no_delete": ("rejected", "delete"),
    "rejected_no_replace": ("rejected", "insert"),
    "schema_meta_no_update": ("schema_meta", "update"),
    "schema_meta_no_delete": ("schema_meta", "delete"),
    "schema_meta_no_replace": ("schema_meta", "insert"),
}

_REQUIRED_META: tuple[tuple[str, str], ...] = (
    ("schema_version", str(SCHEMA_VERSION)),
)

#: ``schema_meta`` keys that are *computed* from the stored marker rows by
#: :meth:`IntelStore.schema_meta` / :meth:`IntelStore.export_jsonl`.  They are
#: never stored as rows (they would need ``ON CONFLICT DO UPDATE``) and never
#: restored verbatim on import -- only validated (SPEC-W3-01 I5).
_COMPUTED_META_KEYS = frozenset(
    {
        "ontology_version",
        "latest_ontology_version",
        "filter_version",
        "latest_filter_version",
    }
)

#: Marker-key prefix -> (computed summary key, computed latest-summary key).
_META_MARKERS: tuple[tuple[str, str, str], ...] = (
    ("filter_version:", "filter_version", "latest_filter_version"),
    ("ontology_version:", "ontology_version", "latest_ontology_version"),
)

#: Every ``schema_meta`` key an import may carry (markers add ``<prefix><v>``).
_ALLOWED_META_KEYS = frozenset({"schema_version", "created_at"}) | (
    _COMPUTED_META_KEYS
)

#: Canonical ``CREATE TRIGGER`` DDL for each append-only guard.  These exact
#: statements are both executed at initialization and compared (normalized for
#: case/whitespace) against ``sqlite_master`` on every open and read, so a
#: counterfeit trigger that merely *contains* the guard text can never pass.
_TRIGGER_DDL: dict[str, str] = {
    "events_no_update": (
        "CREATE TRIGGER IF NOT EXISTS events_no_update\n"
        "BEFORE UPDATE ON events\n"
        "BEGIN\n"
        "    SELECT RAISE(ABORT, 'intel store is append-only');\n"
        "END;"
    ),
    "events_no_delete": (
        "CREATE TRIGGER IF NOT EXISTS events_no_delete\n"
        "BEFORE DELETE ON events\n"
        "BEGIN\n"
        "    SELECT RAISE(ABORT, 'intel store is append-only');\n"
        "END;"
    ),
    "rejected_no_update": (
        "CREATE TRIGGER IF NOT EXISTS rejected_no_update\n"
        "BEFORE UPDATE ON rejected\n"
        "BEGIN\n"
        "    SELECT RAISE(ABORT, 'intel store is append-only');\n"
        "END;"
    ),
    "rejected_no_delete": (
        "CREATE TRIGGER IF NOT EXISTS rejected_no_delete\n"
        "BEFORE DELETE ON rejected\n"
        "BEGIN\n"
        "    SELECT RAISE(ABORT, 'intel store is append-only');\n"
        "END;"
    ),
    "schema_meta_no_update": (
        "CREATE TRIGGER IF NOT EXISTS schema_meta_no_update\n"
        "BEFORE UPDATE ON schema_meta\n"
        "BEGIN\n"
        "    SELECT RAISE(ABORT, 'intel store is append-only');\n"
        "END;"
    ),
    "schema_meta_no_delete": (
        "CREATE TRIGGER IF NOT EXISTS schema_meta_no_delete\n"
        "BEFORE DELETE ON schema_meta\n"
        "BEGIN\n"
        "    SELECT RAISE(ABORT, 'intel store is append-only');\n"
        "END;"
    ),
    # BEFORE INSERT guards abort when the primary/unique key already exists.
    # A BEFORE INSERT trigger fires before any INSERT OR REPLACE / REPLACE
    # conflict resolution -- even when recursive_triggers = OFF (the default on
    # an external sqlite3 connection) -- so no connection can replace a row.
    "events_no_replace": (
        "CREATE TRIGGER IF NOT EXISTS events_no_replace\n"
        "BEFORE INSERT ON events\n"
        "WHEN EXISTS (\n"
        "    SELECT 1 FROM events\n"
        "    WHERE event_id = NEW.event_id\n"
        "       OR (source = NEW.source AND entity_ids = NEW.entity_ids\n"
        "           AND event_time = NEW.event_time\n"
        "           AND revision_id = NEW.revision_id\n"
        "           AND available_at = NEW.available_at\n"
        "           AND content_hash = NEW.content_hash)\n"
        ")\n"
        "BEGIN\n"
        "    SELECT RAISE(ABORT, 'intel store is append-only');\n"
        "END;"
    ),
    "rejected_no_replace": (
        "CREATE TRIGGER IF NOT EXISTS rejected_no_replace\n"
        "BEFORE INSERT ON rejected\n"
        "WHEN EXISTS (\n"
        "    SELECT 1 FROM rejected\n"
        "    WHERE event_id = NEW.event_id\n"
        "       AND filter_version = NEW.filter_version\n"
        "       AND decided_at = NEW.decided_at\n"
        ")\n"
        "BEGIN\n"
        "    SELECT RAISE(ABORT, 'intel store is append-only');\n"
        "END;"
    ),
    "schema_meta_no_replace": (
        "CREATE TRIGGER IF NOT EXISTS schema_meta_no_replace\n"
        "BEFORE INSERT ON schema_meta\n"
        "WHEN EXISTS (\n"
        "    SELECT 1 FROM schema_meta WHERE key = NEW.key\n"
        ")\n"
        "BEGIN\n"
        "    SELECT RAISE(ABORT, 'intel store is append-only');\n"
        "END;"
    ),
}

_TRIGGER_SCRIPT = "\n".join(_TRIGGER_DDL.values())

_SCHEMA_META_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_version TEXT NOT NULL,
    event_time TEXT NOT NULL,
    available_at TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    entity_ids TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    url TEXT,
    content_hash TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    raw TEXT NOT NULL,
    ontology_version TEXT NOT NULL,
    filter_version TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    inserted_at TEXT NOT NULL,
    UNIQUE (source, entity_ids, event_time, revision_id, available_at,
            content_hash)
);

CREATE INDEX IF NOT EXISTS idx_events_available_at
    ON events(available_at, event_time, event_id);

CREATE TABLE IF NOT EXISTS rejected (
    event_id TEXT NOT NULL,
    filter_version TEXT NOT NULL,
    ontology_version TEXT NOT NULL,
    passed INTEGER NOT NULL,
    confidence REAL NOT NULL,
    causal_horizon TEXT NOT NULL,
    novelty REAL NOT NULL,
    decided_at TEXT NOT NULL,
    gate_results TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    inserted_at TEXT NOT NULL,
    PRIMARY KEY (event_id, filter_version, decided_at)
);

CREATE INDEX IF NOT EXISTS idx_rejected_decided_at
    ON rejected(decided_at, event_id, filter_version);

{_SCHEMA_META_TABLE_DDL}
{_TRIGGER_SCRIPT}
"""

_INSERT_EVENT_SQL = """
INSERT INTO events (
    event_id, source, source_version, event_time, available_at, retrieved_at,
    entity_ids, title, body, url, content_hash, revision_id, raw,
    ontology_version, filter_version, schema_version, inserted_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_INSERT_REJECTED_SQL = """
INSERT INTO rejected (
    event_id, filter_version, ontology_version, passed, confidence,
    causal_horizon, novelty, decided_at, gate_results, schema_version,
    inserted_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_RESERVED_RAW_FIELDS = frozenset({"fields", "field", "macro", "entity_id"})


# ---------------------------------------------------------------------------
# Small normalization helpers
# ---------------------------------------------------------------------------


def _dump_dt(value: datetime) -> str:
    """Fixed-width UTC ISO-8601, so SQLite TEXT ordering is chronological."""

    return ensure_utc(value, "datetime").isoformat(timespec="microseconds")


def _parse_dt(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise IntelStoreCorruptionError(
            f"{field_name} is not a stored timestamp: {value!r}"
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise IntelStoreCorruptionError(
            f"{field_name} is not a valid timestamp: {value!r}"
        ) from exc
    return ensure_utc(parsed, field_name)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _as_float(value: Any) -> float | None:
    """Best-effort finite float from a raw payload value (never bool)."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, numbers.Real):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except (TypeError, ValueError):
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _extract_field_value(raw: Mapping[str, Any], field_name: str) -> float | None:
    """Read one numeric field from the documented raw payload shapes.

    Precedence matches the spec: ``raw['fields'][field]``, then the
    ``{'field': field, 'value': number}`` pair, then a top-level
    ``raw[field]``.  A key that exists but is non-numeric returns ``None``
    rather than silently falling through to a different value.
    """

    fields = raw.get("fields")
    if isinstance(fields, Mapping) and field_name in fields:
        return _as_float(fields.get(field_name))
    if raw.get("field") == field_name:
        return _as_float(raw.get("value"))
    if field_name in raw:
        return _as_float(raw.get(field_name))
    return None


def _event_numeric_fields(raw: Mapping[str, Any]) -> dict[str, float]:
    """All numeric fields in an event payload, in deterministic precedence.

    Enumerates the structured forms (``fields`` and ``field``/``value``) plus
    plain top-level numeric keys, excluding metadata keys that are not
    measurements.  Later sources never overwrite an earlier, more explicit one.
    """

    out: dict[str, float] = {}
    claimed: set[str] = set()

    fields = raw.get("fields")
    if isinstance(fields, Mapping):
        for key, value in fields.items():
            if isinstance(key, str) and key:
                claimed.add(key)
                number = _as_float(value)
                if number is not None:
                    out.setdefault(key, number)

    field_name = raw.get("field")
    if isinstance(field_name, str) and field_name:
        claimed.add(field_name)
        number = _as_float(raw.get("value"))
        if number is not None:
            out.setdefault(field_name, number)

    for key, value in raw.items():
        if key in _RESERVED_RAW_FIELDS or not isinstance(key, str) or not key:
            continue
        if key in claimed:
            continue
        # ``value`` names the measurement only when a separate ``field`` key
        # gives it a name; otherwise it is itself a top-level numeric field.
        if key == "value" and isinstance(field_name, str) and field_name:
            continue
        number = _as_float(value)
        if number is not None:
            out.setdefault(key, number)
    return out


#: Raw payload keys that may carry a specific series/entity identifier.
_RAW_ENTITY_KEYS: tuple[str, ...] = (
    "entity_id",
    "series_id",
    "series",
    "natural_key",
)


def _pit_entity_ids(event: IntelEvent) -> tuple[str, ...]:
    """Entity ids an event is addressed by, for matching and PIT keying.

    Canonical ``entity_ids`` win outright.  An entity-free macro fact is
    addressed by the specific series identifiers its payload carries
    (``entity_id`` / ``series_id`` / ``series`` / ``natural_key``, in that
    precedence, deduplicated) -- never by its bare source name while such an
    identifier exists -- and only falls back to the source name when the
    payload names no series at all.  ``_event_matches_entity`` and
    ``to_pit_records`` share this function so series reads and PIT writes
    always agree on the key (SPEC-W3-01).
    """

    if event.entity_ids:
        return event.entity_ids
    identifiers: list[str] = []
    for key in _RAW_ENTITY_KEYS:
        value = event.raw.get(key)
        if isinstance(value, str) and value and value not in identifiers:
            identifiers.append(value)
    return tuple(identifiers) if identifiers else (event.source,)


def _event_matches_entity(event: IntelEvent, entity_id: str) -> bool:
    """Strict entity matching (SPEC-W3-01 I2).

    An event that declares canonical ``entity_ids`` matches **only** against
    them: a contradicting ``raw['entity_id']`` can never re-attribute a company
    event to another issuer (and ``IntelEvent`` rejects such payloads up
    front).  An entity-free macro fact is addressed by the specific series
    identifiers its payload carries (``entity_id`` / ``series_id`` / ``series``
    / ``natural_key``); only a fact with no such identifier falls back to its
    source name (e.g. ``series_as_of("fred", "yield", as_of)``), so one FRED
    series is never lumped under ``"fred"`` together with every other macro
    event when it names itself.
    """

    return entity_id in _pit_entity_ids(event)


def _normalize_filter(
    values: Iterable[str] | None, field_name: str
) -> frozenset[str] | None:
    if values is None:
        return None
    if isinstance(values, (str, bytes)):
        raise TypeError(f"{field_name} must be an iterable of strings")
    try:
        items = tuple(values)
    except TypeError as exc:
        raise TypeError(
            f"{field_name} must be an iterable of strings"
        ) from exc
    for item in items:
        if not isinstance(item, str) or not item:
            raise ValueError(f"{field_name} must contain only non-empty strings")
    return frozenset(items)


def _normalize_sql(sql: str) -> str:
    """Case/whitespace-normalized SQL text for exact-DDL comparison.

    SQLite strips ``IF NOT EXISTS`` and trailing semicolons when it stores a
    ``CREATE TRIGGER`` statement in ``sqlite_master``, so normalization drops
    those too.  Anything else -- an extra statement, a comment, a different
    ``RAISE`` mode -- survives normalization and fails the comparison.
    """

    normalized = sql.lower().replace("if not exists", " ")
    normalized = " ".join(normalized.split())
    return normalized.rstrip(";").strip()


def _validate_trigger_rows(triggers: Mapping[str, str | None]) -> None:
    for name, (table, action) in _REQUIRED_TRIGGERS.items():
        sql = triggers.get(name)
        if sql is None:
            raise IntelStoreCorruptionError(
                f"missing append-only trigger {name!r}; refusing to use a "
                "database whose mutation guards were removed"
            )
        canonical = _TRIGGER_DDL[name]
        if _normalize_sql(sql) != _normalize_sql(canonical):
            raise IntelStoreCorruptionError(
                f"trigger {name!r} does not match the canonical append-only "
                f"BEFORE {action.upper()} guard on {table}: its SQL differs "
                "from the exact CREATE TRIGGER DDL; refusing to use a "
                "database with a counterfeit or non-aborting guard"
            )


def _validate_export_meta(payload: Mapping[str, Any], lineno: int) -> None:
    fmt = payload.get("format")
    if fmt is not None and fmt != JSONL_FORMAT:
        raise IntelStoreError(
            f"unsupported JSONL format {fmt!r} at line {lineno}"
        )
    fmt_version = payload.get("format_version")
    if fmt_version is not None and str(fmt_version) != str(JSONL_FORMAT_VERSION):
        raise IntelStoreError(
            f"unsupported JSONL format_version {fmt_version!r} at line {lineno}"
        )
    version = payload.get("schema_version")
    if version is not None and str(version) != str(SCHEMA_VERSION):
        raise IntelStoreError(
            f"JSONL schema_version {version!r} does not match store "
            f"schema {SCHEMA_VERSION} (line {lineno})"
        )
    store_kind = payload.get("store_kind")
    if store_kind is not None and store_kind != STORE_KIND:
        raise IntelStoreError(
            f"JSONL store_kind {store_kind!r} is not {STORE_KIND!r}"
        )
    prefix = payload.get("filter_version_prefix")
    if prefix is not None and prefix != FILTER_VERSION_PREFIX:
        raise IntelStoreError(
            f"JSONL filter_version_prefix {prefix!r} is not "
            f"{FILTER_VERSION_PREFIX!r}"
        )


def _extract_inserted_at(
    payload: Mapping[str, Any], lineno: int
) -> str | None:
    """Validated ``inserted_at`` from a JSONL row, kept verbatim (lossless)."""

    value = payload.get("inserted_at")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise IntelStoreError(
            f"inserted_at must be a non-empty string (JSONL line {lineno})"
        )
    try:
        _parse_dt(value, "inserted_at")
    except ValueError as exc:
        raise IntelStoreError(
            f"inserted_at is not a valid timestamp (JSONL line {lineno}): "
            f"{value!r}"
        ) from exc
    return value


def _validate_meta_against_rows(
    exported_meta: Mapping[str, str],
    records: Iterable[tuple[str, IntelEvent | FilterVerdict, str | None]],
) -> None:
    """Reject imported metadata that contradicts the versions of its rows.

    Every ``schema_meta`` key is validated (SPEC-W3-01 I5): only
    ``schema_version``, ``created_at``, the computed summary keys and the
    ``ontology_version:<v>`` / ``filter_version:<v>`` markers may appear.
    Marker rows are immutable: their value must be ``"1"`` (a filter marker's
    version must also carry ``FILTER_VERSION_PREFIX``).

    Supplied metadata must never misrepresent the rows or the version
    history:

    * when markers of a family are supplied, every version the imported rows
      carry must have its marker (SPEC-W3-01 I5);
    * *additional* markers are legitimate -- they carry the history of an
      earlier metadata-only import plus a later append, so ``metadata-only
      import -> append new version row -> export_jsonl -> import_jsonl``
      round-trips;
    * the computed summary keys (``ontology_version`` /
      ``latest_ontology_version`` and ``filter_version`` /
      ``latest_filter_version``) must equal the **first and last** marker
      version in marker (insertion/dict) order -- or the first and last
      version seen in ``records`` when a family has no markers
      (SPEC-W3-01 I6).  Swapped or otherwise contradicting summary keys are
      rejected.  A summary key with neither markers nor rows to summarize --
      a metadata-only import carrying summary versions but no
      ``<family>:<v>`` marker -- is rejected as well: there is nothing it
      could honestly summarize.
    """

    records = tuple(records)
    row_filter_versions = {
        record.filter_version for _kind, record, _ts in records
    }
    row_ontology_versions = {
        record.ontology_version for _kind, record, _ts in records
    }

    marker_versions: dict[str, list[str]] = {
        prefix: [] for prefix, _summary, _latest in _META_MARKERS
    }
    for key, value in exported_meta.items():
        matched_prefix = None
        for prefix, _summary, _latest in _META_MARKERS:
            if key.startswith(prefix):
                matched_prefix = prefix
                break
        if matched_prefix is None:
            if key not in _ALLOWED_META_KEYS:
                raise IntelStoreError(
                    f"JSONL schema_meta key {key!r} is unknown; only "
                    "schema_version, created_at, the computed summary keys "
                    "and filter_version:<v>/ontology_version:<v> markers are "
                    "allowed"
                )
            continue
        version = key[len(matched_prefix):]
        if not version:
            raise IntelStoreError(
                f"JSONL schema_meta marker {key!r} has an empty version; "
                "markers must be 'filter_version:<v>' or "
                "'ontology_version:<v>'"
            )
        if value != "1":
            raise IntelStoreError(
                f"JSONL schema_meta marker {key!r} must have value '1', "
                f"got {value!r}"
            )
        if (
            matched_prefix == "filter_version:"
            and not version.startswith(FILTER_VERSION_PREFIX)
        ):
            raise IntelStoreError(
                f"JSONL schema_meta marker {key!r} version must start with "
                f"{FILTER_VERSION_PREFIX!r}, got {version!r}"
            )
        marker_versions[matched_prefix].append(version)

    # I5: when markers of a family are supplied, every version the rows carry
    # must have its marker.  Extra markers are allowed (see docstring).
    for prefix, _summary, _latest in _META_MARKERS:
        if not marker_versions[prefix]:
            continue
        row_versions = (
            row_filter_versions
            if prefix == "filter_version:"
            else row_ontology_versions
        )
        missing = sorted(
            version
            for version in row_versions
            if exported_meta.get(f"{prefix}{version}") != "1"
        )
        if missing:
            raise IntelStoreError(
                f"JSONL schema_meta is missing marker(s) {missing} for the "
                "imported rows' versions; supplied metadata must never "
                "misrepresent row versions"
            )

    # I6: the computed summary versions must be the first and last marker
    # version in marker (insertion/dict) order -- or the first/last version
    # seen in the rows when a family carries no markers.
    for prefix, summary_key, latest_key in _META_MARKERS:
        ordered = marker_versions[prefix]
        if ordered:
            expected_first, expected_last = ordered[0], ordered[-1]
            basis = f"the {prefix}* marker order {ordered}"
        else:
            attr = (
                "filter_version"
                if prefix == "filter_version:"
                else "ontology_version"
            )
            seen: list[str] = []
            for _kind, record, _ts in records:
                version = getattr(record, attr)
                if version not in seen:
                    seen.append(version)
            if not seen:
                family = prefix[:-1]
                if (
                    exported_meta.get(summary_key) is not None
                    or exported_meta.get(latest_key) is not None
                ):
                    raise IntelStoreError(
                        f"JSONL schema_meta summary {family} requires "
                        f"{family}:<v> marker or rows"
                    )
                continue
            expected_first, expected_last = seen[0], seen[-1]
            basis = f"the imported rows' {attr} order {seen}"
        for key, expected in (
            (summary_key, expected_first),
            (latest_key, expected_last),
        ):
            value = exported_meta.get(key)
            if value is not None and value != expected:
                raise IntelStoreError(
                    f"JSONL schema_meta[{key!r}]={value!r} contradicts "
                    f"{basis}; it must be {expected!r}. Summary versions are "
                    "the first and last marker (or row) version, so swapped "
                    "or stale summary keys must never misrepresent the "
                    "version history"
                )


def _event_to_json(
    event: IntelEvent, inserted_at: str | None = None
) -> dict[str, Any]:
    return {
        "type": "event",
        "event_id": event.event_id,
        "source": event.source,
        "source_version": event.source_version,
        "event_time": _dump_dt(event.event_time),
        "available_at": _dump_dt(event.available_at),
        "retrieved_at": _dump_dt(event.retrieved_at),
        "entity_ids": list(event.entity_ids),
        "title": event.title,
        "body": event.body,
        "url": event.url,
        "content_hash": event.content_hash,
        "revision_id": event.revision_id,
        "raw": event.raw,
        "ontology_version": event.ontology_version,
        "filter_version": event.filter_version,
        "inserted_at": inserted_at,
    }


def _verdict_to_json(
    verdict: FilterVerdict, inserted_at: str | None = None
) -> dict[str, Any]:
    return {
        "type": "rejected",
        "event_id": verdict.event_id,
        "passed": verdict.passed,
        "gate_results": [
            {
                "gate": gate.gate,
                "passed": gate.passed,
                "reason": gate.reason,
                "detail": gate.detail,
            }
            for gate in verdict.gate_results
        ],
        "filter_version": verdict.filter_version,
        "ontology_version": verdict.ontology_version,
        "confidence": verdict.confidence,
        "causal_horizon": verdict.causal_horizon,
        "novelty": verdict.novelty,
        "decided_at": _dump_dt(verdict.decided_at),
        "inserted_at": inserted_at,
    }


def _json_line(payload: Mapping[str, Any]) -> str:
    return canonical_json(payload) + "\n"


def _meta_json_line(payload: Mapping[str, Any]) -> str:
    """Meta line with keys emitted in insertion order (never re-sorted).

    The ``schema_meta`` mapping is serialized in ``rowid`` order so an
    export -> import -> export round-trip preserves each marker's first-seen
    order byte-for-byte -- the computed summary versions depend on it.
    """

    return (
        json.dumps(
            payload,
            sort_keys=False,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n"
    )


def _event_from_json(payload: Mapping[str, Any], lineno: int) -> IntelEvent:
    try:
        return IntelEvent(
            event_id=payload["event_id"],
            source=payload["source"],
            source_version=payload["source_version"],
            event_time=_parse_dt(payload["event_time"], "event_time"),
            available_at=_parse_dt(payload["available_at"], "available_at"),
            retrieved_at=_parse_dt(payload["retrieved_at"], "retrieved_at"),
            entity_ids=payload["entity_ids"],
            title=payload["title"],
            body=payload["body"],
            url=payload.get("url"),
            content_hash=payload["content_hash"],
            revision_id=payload["revision_id"],
            raw=payload["raw"],
            ontology_version=payload["ontology_version"],
            filter_version=payload["filter_version"],
        )
    except IntelStoreError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise IntelStoreError(
            f"invalid event record at JSONL line {lineno}: {exc}"
        ) from exc


def _verdict_from_json(payload: Mapping[str, Any], lineno: int) -> FilterVerdict:
    try:
        raw_gates = payload["gate_results"]
        if not isinstance(raw_gates, list):
            raise ValueError("gate_results must be a list")
        gate_results = tuple(
            GateResult(
                gate=gate["gate"],
                passed=gate["passed"],
                reason=gate["reason"],
                detail=gate.get("detail") or {},
            )
            for gate in raw_gates
        )
        verdict = FilterVerdict(
            event_id=payload["event_id"],
            passed=payload["passed"],
            gate_results=gate_results,
            filter_version=payload["filter_version"],
            ontology_version=payload["ontology_version"],
            confidence=payload["confidence"],
            causal_horizon=payload["causal_horizon"],
            novelty=payload["novelty"],
            decided_at=_parse_dt(payload["decided_at"], "decided_at"),
        )
    except IntelStoreError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise IntelStoreError(
            f"invalid rejected-verdict record at JSONL line {lineno}: {exc}"
        ) from exc
    if verdict.passed:
        raise IntelStoreError(
            f"JSONL line {lineno} is a passing verdict; insert_rejected only "
            "accepts gate rejections"
        )
    return verdict


def to_pit_records(event: IntelEvent) -> tuple[PointInTimeRecord, ...]:
    """Flatten one event's numeric raw fields into shared PIT records.

    ``PointInTimeRecord`` is the type the live ``PointInTimeFeatureStore``
    consumes.  A macro event with no ``entity_ids`` is keyed by the specific
    series identifiers its payload carries (``entity_id`` / ``series_id`` /
    ``series`` / ``natural_key``), else by its source name; that keeps later
    ``series_as_of`` lookups consistent with the store read path.
    """

    if not isinstance(event, IntelEvent):
        raise TypeError("to_pit_records expects an IntelEvent")
    numeric_fields = _event_numeric_fields(event.raw)
    if not numeric_fields:
        return ()

    entity_ids = _pit_entity_ids(event)

    records = [
        PointInTimeRecord(
            event_time=event.event_time,
            available_at=event.available_at,
            source=event.source,
            entity_id=entity_id,
            field=field_name,
            value=value,
            revision_id=event.revision_id,
            confidence=1.0,
        )
        for entity_id in entity_ids
        for field_name, value in numeric_fields.items()
    ]
    records.sort(
        key=lambda rec: (
            rec.entity_id,
            rec.event_time,
            rec.field,
            rec.revision_id or "",
        )
    )
    return tuple(records)


class IntelStore:
    """Append-only SQLite PIT store with a JSONL audit export."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.schema_version = SCHEMA_VERSION
        self._lock = threading.RLock()

        if self.path.exists():
            try:
                if self.path.is_dir():
                    raise IntelStoreCorruptionError(
                        f"intel store path is a directory: {self.path}"
                    )
                size = self.path.stat().st_size
            except OSError as exc:
                raise IntelStoreError(
                    f"cannot inspect intel store {self.path}: {exc}"
                ) from exc
            if size > 0:
                self._validate_existing()
                return
            # A pre-existing empty file is NOT treated as a fresh store: it
            # may be a store truncated by a crash or an attacker.  Silently
            # initializing it would hide that data loss, so fail closed and
            # require an explicit operator decision to remove it.
            raise IntelStoreCorruptionError(
                f"{self.path} exists but is empty; refusing to silently "
                "re-initialize it (remove the file explicitly if this is a "
                "new store path)"
            )
        self._initialize()

    # -- connections -------------------------------------------------------

    @staticmethod
    def _read_only_uri(path: Path) -> str:
        return f"file:{quote(str(path.resolve()))}?mode=ro"

    def _connect(
        self, *, read_only: bool = False, path: Path | None = None
    ) -> sqlite3.Connection:
        target = self.path if path is None else path
        try:
            if read_only:
                connection = sqlite3.connect(
                    self._read_only_uri(target),
                    uri=True,
                    isolation_level=None,
                    timeout=30.0,
                )
            else:
                connection = sqlite3.connect(
                    str(target),
                    isolation_level=None,
                    timeout=30.0,
                )
        except sqlite3.Error as exc:
            raise IntelStoreError(
                f"cannot open intel store {self.path}: {exc}"
            ) from exc

        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout = 30000")
            # recursive_triggers makes REPLACE-style conflict resolution
            # (INSERT OR REPLACE / REPLACE INTO) fire the BEFORE DELETE
            # trigger, so the append-only guard aborts a silent row
            # replacement on every connection this store hands out.
            connection.execute("PRAGMA recursive_triggers = ON")
            if read_only:
                connection.execute("PRAGMA query_only = ON")
        except sqlite3.Error as exc:
            connection.close()
            raise IntelStoreError(
                f"cannot configure intel store {self.path}: {exc}"
            ) from exc
        return connection

    @contextmanager
    def _read_connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect(read_only=True)
        try:
            try:
                connection.execute("BEGIN")
            except sqlite3.Error as exc:
                raise IntelStoreError(
                    f"cannot start intel store read transaction: {exc}"
                ) from exc
            # Reads also fail closed if a guard was removed at runtime: an
            # append-only database whose triggers are missing is not trustworthy.
            self._assert_append_only_guards(connection)
            yield connection
        finally:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            connection.close()

    @contextmanager
    def _write_connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self._connect()
            try:
                try:
                    connection.execute("BEGIN IMMEDIATE")
                except sqlite3.Error as exc:
                    raise IntelStoreError(
                        f"cannot start intel store write transaction: {exc}"
                    ) from exc
                self._assert_append_only_guards(connection)
                yield connection
                try:
                    connection.execute("COMMIT")
                except sqlite3.Error as exc:
                    raise IntelStoreError(
                        f"cannot commit intel store write: {exc}"
                    ) from exc
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                connection.close()

    # -- schema validation -------------------------------------------------

    def _check_header(self, path: Path | None = None) -> None:
        target = self.path if path is None else path
        try:
            with target.open("rb") as handle:
                header = handle.read(16)
        except OSError as exc:
            raise IntelStoreCorruptionError(
                f"cannot read intel store {target}: {exc}"
            ) from exc
        if header != b"SQLite format 3\x00":
            raise IntelStoreCorruptionError(
                f"{target} is not a SQLite database (invalid header); "
                "refusing to re-initialize a corrupt file"
            )

    def _validate_existing(self, path: Path | None = None) -> None:
        target = self.path if path is None else path
        self._check_header(target)
        connection = self._connect(read_only=True, path=target)
        try:
            self._validate_schema(connection)
        except IntelStoreError:
            raise
        except sqlite3.Error as exc:
            raise IntelStoreCorruptionError(
                f"intel store {target} is corrupt: {exc}"
            ) from exc
        finally:
            connection.close()

    def _validate_schema(self, connection: sqlite3.Connection) -> None:
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            missing_tables = sorted(set(_REQUIRED_COLUMNS) - tables)
            if missing_tables:
                raise IntelStoreCorruptionError(
                    "intel store is missing required table(s): "
                    + ", ".join(missing_tables)
                )

            for table, required in _REQUIRED_COLUMNS.items():
                actual = {
                    row[1]
                    for row in connection.execute(
                        f"PRAGMA table_info({table})"
                    )
                }
                missing = sorted(required - actual)
                if missing:
                    raise IntelStoreCorruptionError(
                        f"intel store table {table!r} is missing column(s): "
                        + ", ".join(missing)
                    )

            for table, expected_pk in _REQUIRED_PRIMARY_KEYS.items():
                info = connection.execute(
                    f"PRAGMA table_info({table})"
                ).fetchall()
                actual_pk = tuple(
                    row[1]
                    for row in sorted(
                        (row for row in info if int(row[5]) > 0),
                        key=lambda row: int(row[5]),
                    )
                )
                if actual_pk != expected_pk:
                    raise IntelStoreCorruptionError(
                        f"intel store table {table!r} has primary key "
                        f"{actual_pk!r}, expected {expected_pk!r}"
                    )

            unique_index_columns: set[tuple[str, ...]] = set()
            for index in connection.execute("PRAGMA index_list(events)"):
                if int(index[2]) != 1 or index[3] != "u":
                    continue
                columns = tuple(
                    row[2]
                    for row in connection.execute(
                        f"PRAGMA index_info({index[1]})"
                    )
                )
                unique_index_columns.add(columns)
            if (
                "source",
                "entity_ids",
                "event_time",
                "revision_id",
                "available_at",
                "content_hash",
            ) not in (unique_index_columns):
                raise IntelStoreCorruptionError(
                    "intel store table 'events' is missing the "
                    "UNIQUE(source, entity_ids, event_time, revision_id, "
                    "available_at, content_hash) constraint; the same natural "
                    "fact could be stored twice under two event ids"
                )

            triggers = {
                row["name"]: row["sql"]
                for row in connection.execute(
                    "SELECT name, sql FROM sqlite_master "
                    "WHERE type = 'trigger'"
                )
            }
            _validate_trigger_rows(triggers)

            meta = {
                row["key"]: row["value"]
                for row in connection.execute(
                    "SELECT key, value FROM schema_meta"
                )
            }
            for key, expected in _REQUIRED_META:
                actual = meta.get(key)
                if actual != expected:
                    raise IntelStoreCorruptionError(
                        f"schema_meta[{key!r}] is {actual!r}, expected "
                        f"{expected!r}; refusing to open a mismatched store"
                    )
        except sqlite3.Error as exc:
            raise IntelStoreCorruptionError(
                f"intel store {self.path} is corrupt: {exc}"
            ) from exc

    def _assert_append_only_guards(
        self, connection: sqlite3.Connection
    ) -> None:
        try:
            triggers = {
                row["name"]: row["sql"]
                for row in connection.execute(
                    "SELECT name, sql FROM sqlite_master "
                    "WHERE type = 'trigger'"
                )
            }
        except sqlite3.Error as exc:
            raise IntelStoreCorruptionError(
                f"cannot verify intel store guards: {exc}"
            ) from exc
        _validate_trigger_rows(triggers)

    def _verify_integrity(self, connection: sqlite3.Connection) -> None:
        """Fail-closed schema + guard verification on an open connection.

        Used by read paths that would otherwise return early (e.g. an empty
        filter): a damaged store must never be masked by a shortcut that
        skips touching the database.
        """

        self._validate_schema(connection)

    def _initialize(self) -> None:
        """Create a brand-new store **without ever unlinking** ``self.path``.

        A concurrent process (or an attacker) may create ``self.path`` at any
        moment, so this method never claims the path by deleting whatever is
        there: the schema is built and fail-closed validated in a temporary
        sibling file, then atomically linked into place with ``os.link`` --
        which fails with ``FileExistsError`` instead of ever replacing an
        existing file.  When the race is lost, the winner's store is opened
        and validated (fail-closed) and adopted as-is; only the temporary
        sibling (``tmp_path`` and its journal sidecars) is ever unlinked.
        """

        # Another process may have won the race between the constructor's
        # existence check and this call (or an attacker restored a file).
        # Adopt and validate the winner; never delete it.
        if self.path.exists():
            self._validate_existing()
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise IntelStoreError(
                f"cannot create intel store directory {self.path.parent}: {exc}"
            ) from exc

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".init.tmp",
            dir=str(self.path.parent),
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            connection = self._connect(path=tmp_path)
            try:
                connection.executescript(_SCHEMA_SQL)
                connection.execute("BEGIN IMMEDIATE")
                # Only the immutable schema version is seeded here.
                # ``created_at`` is materialized exactly once, lazily, by
                # the first append/insert_rejected/export_jsonl/schema_meta
                # call (or restored from a JSONL import), so a backup
                # round-trip never needs to replace or erase a row.
                connection.execute(
                    "INSERT INTO schema_meta (key, value) VALUES (?, ?)",
                    ("schema_version", str(SCHEMA_VERSION)),
                )
                connection.execute("COMMIT")
            except sqlite3.Error as exc:
                raise IntelStoreError(
                    f"cannot initialize intel store {self.path}: {exc}"
                ) from exc
            finally:
                connection.close()

            # Prove our own DDL satisfies every fail-closed check *before*
            # the store is linked into its final name.
            self._validate_existing(tmp_path)
            try:
                os.link(tmp_name, self.path)
            except FileExistsError:
                # The race was lost: the winner's store is now (and stays) at
                # self.path.  Open and validate it instead of replacing it.
                self._validate_existing()
                return
            except OSError as exc:
                raise IntelStoreError(
                    f"cannot create intel store {self.path}: {exc}"
                ) from exc
            # tmp_name and self.path now name the same database; only the
            # temporary name is dropped below.  self.path itself is NEVER
            # unlinked here -- not even when a later check fails.
        finally:
            # Unlink only the temporary sibling (and possible journal
            # sidecars); never self.path.
            for suffix in ("", "-journal", "-wal", "-shm"):
                try:
                    os.unlink(tmp_name + suffix)
                except OSError:
                    pass

        # Prove the claimed store still passes every fail-closed check.
        self._validate_existing()

    # -- row conversion ----------------------------------------------------

    def _row_to_event(self, row: sqlite3.Row) -> IntelEvent:
        try:
            row_schema = int(row["schema_version"])
            if row_schema != SCHEMA_VERSION:
                raise IntelStoreCorruptionError(
                    f"event {row['event_id']!r} has schema_version "
                    f"{row_schema}, expected {SCHEMA_VERSION}"
                )
            raw_payload = json.loads(row["raw"])
            entity_ids = json.loads(row["entity_ids"])
            if not isinstance(entity_ids, list):
                raise ValueError("entity_ids column is not a JSON list")
            event = IntelEvent(
                event_id=row["event_id"],
                source=row["source"],
                source_version=row["source_version"],
                event_time=_parse_dt(row["event_time"], "event_time"),
                available_at=_parse_dt(row["available_at"], "available_at"),
                retrieved_at=_parse_dt(row["retrieved_at"], "retrieved_at"),
                entity_ids=entity_ids,
                title=row["title"],
                body=row["body"],
                url=row["url"],
                content_hash=row["content_hash"],
                revision_id=row["revision_id"],
                raw=raw_payload,
                ontology_version=row["ontology_version"],
                filter_version=row["filter_version"],
            )
            # IntelEvent.__post_init__ already enforces this; keeping the
            # explicit check makes the on-read tamper contract obvious.
            if compute_content_hash(raw_payload) != event.content_hash:
                raise IntelStoreCorruptionError(
                    f"event {event.event_id!r} has a content_hash that does "
                    "not match its raw payload"
                )
            return event
        except IntelStoreError:
            raise
        except Exception as exc:  # noqa: BLE001 - any bad row must fail closed
            raise IntelStoreCorruptionError(
                f"corrupt event row in {self.path}: {exc}"
            ) from exc

    def _row_to_verdict(self, row: sqlite3.Row) -> FilterVerdict:
        try:
            row_schema = int(row["schema_version"])
            if row_schema != SCHEMA_VERSION:
                raise IntelStoreCorruptionError(
                    f"rejected {row['event_id']!r} has schema_version "
                    f"{row_schema}, expected {SCHEMA_VERSION}"
                )
            passed_raw = int(row["passed"])
            if passed_raw not in (0, 1):
                raise ValueError("passed column is not 0/1")
            raw_gates = json.loads(row["gate_results"])
            if not isinstance(raw_gates, list):
                raise ValueError("gate_results column is not a JSON list")
            verdict = FilterVerdict(
                event_id=row["event_id"],
                passed=bool(passed_raw),
                gate_results=tuple(
                    GateResult(
                        gate=gate["gate"],
                        passed=gate["passed"],
                        reason=gate["reason"],
                        detail=gate.get("detail") or {},
                    )
                    for gate in raw_gates
                ),
                filter_version=row["filter_version"],
                ontology_version=row["ontology_version"],
                confidence=row["confidence"],
                causal_horizon=row["causal_horizon"],
                novelty=row["novelty"],
                decided_at=_parse_dt(row["decided_at"], "decided_at"),
            )
            if verdict.passed:
                raise ValueError("rejected row has passed=True")
            return verdict
        except IntelStoreError:
            raise
        except Exception as exc:  # noqa: BLE001 - any bad row must fail closed
            raise IntelStoreCorruptionError(
                f"corrupt rejected row in {self.path}: {exc}"
            ) from exc

    # -- writes ------------------------------------------------------------

    @staticmethod
    def _insert_meta_row(
        connection: sqlite3.Connection, key: str, value: str
    ) -> None:
        """Insert one immutable ``schema_meta`` row, fail-closed on conflicts.

        ``schema_meta`` is append-only (``schema_meta_no_update``,
        ``schema_meta_no_delete`` and ``schema_meta_no_replace``), so the
        existing value is checked first: the same key with the same value is a
        no-op, a different value raises :class:`IntelStoreConflictError`, and
        an absent key is inserted without any ``ON CONFLICT`` clause.
        """

        existing = connection.execute(
            "SELECT value FROM schema_meta WHERE key = ?", (key,)
        ).fetchone()
        if existing is None:
            connection.execute(
                "INSERT INTO schema_meta (key, value) VALUES (?, ?)",
                (key, value),
            )
        elif str(existing["value"]) != value:
            raise IntelStoreConflictError(
                f"schema_meta[{key!r}] is {existing['value']!r} in the store "
                f"but {value!r} is being recorded; conflicting metadata is "
                "rejected, never silently ignored"
            )

    @staticmethod
    def _ensure_created_at(connection: sqlite3.Connection) -> None:
        """Materialize ``schema_meta['created_at']`` exactly once (lazy).

        A brand-new store carries no creation stamp until its first
        append/insert_rejected/export_jsonl/schema_meta() call; once written it
        is immutable, so an import can restore an exported ``created_at``
        without ever replacing an existing row.
        """

        existing = connection.execute(
            "SELECT value FROM schema_meta WHERE key = 'created_at'"
        ).fetchone()
        if existing is None:
            connection.execute(
                "INSERT INTO schema_meta (key, value) VALUES (?, ?)",
                ("created_at", _dump_dt(_now_utc())),
            )

    def _insert_version_markers(
        self,
        connection: sqlite3.Connection,
        *,
        filter_version: str,
        ontology_version: str,
    ) -> None:
        """Record the immutable ``filter_version:<v>`` / ``ontology_version:<v>``
        marker rows; the summary keys are computed from them on read/export.
        """

        for key in (
            f"filter_version:{filter_version}",
            f"ontology_version:{ontology_version}",
        ):
            self._insert_meta_row(connection, key, "1")

    def _append_events(
        self,
        connection: sqlite3.Connection,
        events: Iterable[IntelEvent],
        *,
        inserted_at: str | None = None,
    ) -> int:
        inserted = 0
        for event in events:
            # Defense in depth: the store persists event._raw_json (the
            # immutable canonical JSON string), so re-verify that the payload
            # the caller handed in still hashes to event.content_hash before
            # anything is written (SPEC-W3-01 I4).
            if compute_content_hash(event.raw) != event.content_hash:
                raise IntelStoreError(
                    f"event {event.event_id!r} raw payload does not match its "
                    "content_hash; refusing to persist a tampered payload"
                )
            row = connection.execute(
                "SELECT * FROM events WHERE event_id = ?",
                (event.event_id,),
            ).fetchone()
            if row is not None:
                existing = self._row_to_event(row)
                if existing != event:
                    raise IntelStoreConflictError(
                        f"event_id {event.event_id!r} already exists with a "
                        "different payload; the intel store is append-only"
                    )
                stored_inserted_at = str(row["inserted_at"])
                if (
                    inserted_at is not None
                    and stored_inserted_at != inserted_at
                ):
                    raise IntelStoreConflictError(
                        f"event_id {event.event_id!r} was inserted at "
                        f"{stored_inserted_at!r} but the import supplies "
                        f"inserted_at={inserted_at!r}; an identical row with a "
                        "different inserted_at is a conflict, never silently "
                        "ignored"
                    )
                continue

            # PIT uniqueness key (SPEC-W3-01 I1): the same natural fact
            # (same PIT tuple *and* same content) must never be stored twice
            # under two different event ids.  Distinct contents at the same
            # PIT tuple (e.g. two entity-free FRED series such as DGS10 and
            # DGS2) are different facts and are both accepted.
            natural = connection.execute(
                "SELECT event_id FROM events WHERE source = ? "
                "AND entity_ids = ? AND event_time = ? AND revision_id = ? "
                "AND available_at = ? AND content_hash = ?",
                (
                    event.source,
                    canonical_json(list(event.entity_ids)),
                    _dump_dt(event.event_time),
                    event.revision_id,
                    _dump_dt(event.available_at),
                    event.content_hash,
                ),
            ).fetchone()
            if natural is not None and natural["event_id"] != event.event_id:
                raise IntelStoreConflictError(
                    f"natural event content (source={event.source!r}, "
                    f"entity_ids={canonical_json(list(event.entity_ids))!r}, "
                    f"event_time={_dump_dt(event.event_time)!r}, "
                    f"revision_id={event.revision_id!r}, "
                    f"available_at={_dump_dt(event.available_at)}, "
                    f"content_hash={event.content_hash!r}) is already "
                    f"stored under event_id {natural['event_id']!r}; refusing "
                    f"to store the same content again under {event.event_id!r}"
                )

            try:
                connection.execute(
                    _INSERT_EVENT_SQL,
                    (
                        event.event_id,
                        event.source,
                        event.source_version,
                        _dump_dt(event.event_time),
                        _dump_dt(event.available_at),
                        _dump_dt(event.retrieved_at),
                        canonical_json(list(event.entity_ids)),
                        event.title,
                        event.body,
                        event.url,
                        event.content_hash,
                        event.revision_id,
                        event._raw_json,
                        event.ontology_version,
                        event.filter_version,
                        SCHEMA_VERSION,
                        inserted_at
                        if inserted_at is not None
                        else _dump_dt(_now_utc()),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise IntelStoreConflictError(
                    f"event {event.event_id!r} violates the append-only "
                    f"schema constraints (event_id and the UNIQUE(source, "
                    f"entity_ids, event_time, revision_id, available_at, "
                    f"content_hash) PIT key must be unique): {exc}"
                ) from exc
            self._insert_version_markers(
                connection,
                filter_version=event.filter_version,
                ontology_version=event.ontology_version,
            )
            inserted += 1
        return inserted

    def _insert_rejected(
        self,
        connection: sqlite3.Connection,
        verdict: FilterVerdict,
        *,
        inserted_at: str | None = None,
    ) -> int:
        gate_payload = [
            {
                "gate": gate.gate,
                "passed": gate.passed,
                "reason": gate.reason,
                "detail": gate.detail,
            }
            for gate in verdict.gate_results
        ]
        gate_json = canonical_json(gate_payload)
        decided_at = _dump_dt(verdict.decided_at)

        existing = connection.execute(
            "SELECT * FROM rejected WHERE event_id = ? "
            "AND filter_version = ? AND decided_at = ?",
            (verdict.event_id, verdict.filter_version, decided_at),
        ).fetchone()
        if existing is not None:
            same = (
                str(existing["ontology_version"]) == verdict.ontology_version
                and int(existing["passed"]) == 0
                and float(existing["confidence"]) == verdict.confidence
                and str(existing["causal_horizon"]) == verdict.causal_horizon
                and float(existing["novelty"]) == verdict.novelty
                and str(existing["gate_results"]) == gate_json
                and int(existing["schema_version"]) == SCHEMA_VERSION
            )
            if not same:
                raise IntelStoreConflictError(
                    f"rejected verdict for {verdict.event_id!r} at "
                    f"{decided_at!r} already exists with a different payload"
                )
            stored_inserted_at = str(existing["inserted_at"])
            if (
                inserted_at is not None
                and stored_inserted_at != inserted_at
            ):
                raise IntelStoreConflictError(
                    f"rejected verdict for {verdict.event_id!r} at "
                    f"{decided_at!r} was inserted at "
                    f"{stored_inserted_at!r} but the import supplies "
                    f"inserted_at={inserted_at!r}; an identical row with a "
                    "different inserted_at is a conflict, never silently "
                    "ignored"
                )
            return 0

        try:
            connection.execute(
                _INSERT_REJECTED_SQL,
                (
                    verdict.event_id,
                    verdict.filter_version,
                    verdict.ontology_version,
                    0,
                    verdict.confidence,
                    verdict.causal_horizon,
                    verdict.novelty,
                    decided_at,
                    gate_json,
                    SCHEMA_VERSION,
                    inserted_at
                    if inserted_at is not None
                    else _dump_dt(_now_utc()),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise IntelStoreConflictError(
                f"rejected verdict for {verdict.event_id!r} at {decided_at!r} "
                f"violates the append-only schema constraints: {exc}"
            ) from exc
        self._insert_version_markers(
            connection,
            filter_version=verdict.filter_version,
            ontology_version=verdict.ontology_version,
        )
        return 1

    def append(self, events: Iterable[IntelEvent]) -> int:
        """Append events, idempotent by ``event_id``; return rows inserted.

        Re-appending the exact same event is a no-op (returns 0).  Re-using an
        ``event_id`` with any different field, raw payload or timestamp is a
        conflict and raises :class:`IntelStoreError`; the entire batch is
        rolled back rather than partially accepted.
        """

        if isinstance(events, (str, bytes)) or not isinstance(
            events, Iterable
        ):
            raise TypeError("events must be an iterable of IntelEvent")
        try:
            batch = tuple(events)
        except TypeError as exc:
            raise TypeError(
                "events must be an iterable of IntelEvent"
            ) from exc
        for event in batch:
            if not isinstance(event, IntelEvent):
                raise TypeError(
                    "events must contain only IntelEvent instances"
                )
        if not batch:
            return 0
        with self._write_connection() as connection:
            try:
                self._ensure_created_at(connection)
                return self._append_events(connection, batch)
            except sqlite3.Error as exc:
                raise IntelStoreError(
                    f"cannot append events to {self.path}: {exc}"
                ) from exc

    def insert_rejected(self, verdict: FilterVerdict) -> None:
        """Append a gate rejection to the audit table (never a passing verdict)."""

        if not isinstance(verdict, FilterVerdict):
            raise TypeError("verdict must be a FilterVerdict")
        if verdict.passed:
            raise ValueError(
                "insert_rejected only accepts rejected verdicts (passed=False)"
            )
        with self._write_connection() as connection:
            try:
                self._ensure_created_at(connection)
                self._insert_rejected(connection, verdict)
            except sqlite3.Error as exc:
                raise IntelStoreError(
                    f"cannot append rejected verdict to {self.path}: {exc}"
                ) from exc

    def _restore_exported_meta(
        self,
        connection: sqlite3.Connection,
        exported_meta: Mapping[str, str],
    ) -> None:
        """Restore imported ``schema_meta`` rows; reject conflicting values.

        ``schema_meta`` is append-only (no update, no delete, no replace), so
        an existing key whose value differs from the imported one is a
        conflict and fails closed instead of being silently kept or ignored.
        The exported ``created_at`` is inserted exactly once when the store
        does not have one yet -- the backup-restore round-trip case, which is
        why a fresh store is created *without* a creation stamp.  The computed
        summary keys (``filter_version`` / ``ontology_version`` / ``latest_*``)
        are validated against the rows and recomputed from the marker rows on
        export; they are never stored verbatim.
        """

        existing = {
            row["key"]: row["value"]
            for row in connection.execute(
                "SELECT key, value FROM schema_meta ORDER BY rowid"
            )
        }
        for key, value in exported_meta.items():
            if key in _COMPUTED_META_KEYS:
                continue
            current = existing.get(key)
            if current is not None and str(current) != value:
                raise IntelStoreConflictError(
                    f"schema_meta[{key!r}] is {current!r} in the store "
                    f"but {value!r} in the JSONL import; conflicting "
                    "metadata is rejected, never silently ignored"
                )
            if current is None:
                self._insert_meta_row(connection, key, value)

    def import_jsonl(self, path: str | Path) -> int:
        """Import an :meth:`export_jsonl` file; all-or-nothing, idempotent.

        Every line is parsed and validated before the first write, and the
        writes then share one transaction.  A malformed, tampered or
        conflicting line leaves the store byte-for-byte unchanged.  Exported
        ``inserted_at`` timestamps and ``schema_meta['created_at']`` are
        restored, so an export -> import round-trip is lossless across every
        column.  Conflicting ``schema_meta`` keys are rejected, never silently
        ignored; metadata-only imports (no ``event``/``rejected`` rows) still
        restore ``schema_meta``.
        """

        source = Path(path)
        records: list[tuple[str, IntelEvent | FilterVerdict, str | None]] = []
        exported_meta: dict[str, str] = {}
        try:
            with source.open("r", encoding="utf-8") as handle:
                for lineno, line in enumerate(handle, 1):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        payload = json.loads(stripped)
                    except json.JSONDecodeError as exc:
                        raise IntelStoreError(
                            f"invalid JSON in {source} at line {lineno}: {exc}"
                        ) from exc
                    if not isinstance(payload, dict):
                        raise IntelStoreError(
                            f"JSONL line {lineno} is not a JSON object"
                        )
                    kind = payload.get("type")
                    if kind == "meta":
                        _validate_export_meta(payload, lineno)
                        raw_meta = payload.get("schema_meta")
                        if raw_meta is not None:
                            if not isinstance(raw_meta, dict) or any(
                                not isinstance(key, str)
                                or not isinstance(value, str)
                                for key, value in raw_meta.items()
                            ):
                                raise IntelStoreError(
                                    "JSONL schema_meta must map strings to "
                                    f"strings (line {lineno})"
                                )
                            exported_meta.update(raw_meta)
                    elif kind == "event":
                        records.append(
                            (
                                "event",
                                _event_from_json(payload, lineno),
                                _extract_inserted_at(payload, lineno),
                            )
                        )
                    elif kind == "rejected":
                        records.append(
                            (
                                "rejected",
                                _verdict_from_json(payload, lineno),
                                _extract_inserted_at(payload, lineno),
                            )
                        )
                    else:
                        raise IntelStoreError(
                            f"unknown JSONL record type {kind!r} at line {lineno}"
                        )
        except (OSError, UnicodeDecodeError) as exc:
            raise IntelStoreError(
                f"cannot read JSONL export {source}: {exc}"
            ) from exc

        # Metadata-only imports are legitimate (events and rejected empty):
        # never return early without restoring schema_meta.
        if not records and not exported_meta:
            return 0

        # Supplied metadata that contradicts the versions of the rows it ships
        # with is rejected before anything is written.
        _validate_meta_against_rows(exported_meta, records)

        inserted = 0
        with self._write_connection() as connection:
            try:
                # Restore auditable metadata before the rows that derive from
                # it.  Conflicting keys are rejected, never ignored; the
                # exported created_at is inserted exactly once when the store
                # does not have one yet (the backup-restore round-trip case).
                self._restore_exported_meta(connection, exported_meta)
                for kind, record, row_inserted_at in records:
                    if kind == "event":
                        assert isinstance(record, IntelEvent)
                        inserted += self._append_events(
                            connection, (record,), inserted_at=row_inserted_at
                        )
                    else:
                        assert isinstance(record, FilterVerdict)
                        inserted += self._insert_rejected(
                            connection, record, inserted_at=row_inserted_at
                        )
            except sqlite3.Error as exc:
                raise IntelStoreError(
                    f"cannot import JSONL into {self.path}: {exc}"
                ) from exc
        return inserted

    def export_jsonl(self, path: str | Path) -> int:
        """Write a deterministic JSONL audit export; return records written.

        The meta line carries the store schema/filter versions.  Event records
        follow in ``(available_at, event_time, event_id)`` order, then rejected
        verdicts in ``(decided_at, event_id, filter_version)`` order.  The
        return value counts events plus rejected verdicts (not the meta line).
        The target is replaced atomically and is never the database itself.
        """

        target = Path(path)
        try:
            if target.resolve() == self.path.resolve():
                raise ValueError(
                    "export_jsonl target must not be the intel store database"
                )
        except OSError as exc:
            raise IntelStoreError(f"cannot resolve export target: {exc}") from exc

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise IntelStoreError(
                f"cannot create export directory {target.parent}: {exc}"
            ) from exc

        # The first export materializes ``created_at`` (append-only, exactly
        # once), so the export carries the store's creation stamp even when no
        # row has ever been appended.
        with self._write_connection() as connection:
            self._ensure_created_at(connection)

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        written = 0
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                with self._read_connection() as connection:
                    handle.write(
                        _meta_json_line(
                            {
                                "type": "meta",
                                "format": JSONL_FORMAT,
                                "format_version": JSONL_FORMAT_VERSION,
                                "schema_version": SCHEMA_VERSION,
                                "store_kind": STORE_KIND,
                                "filter_version_prefix": FILTER_VERSION_PREFIX,
                                "schema_meta": self._schema_meta_snapshot(
                                    connection
                                ),
                            }
                        )
                    )
                    for row in connection.execute(
                        "SELECT * FROM events "
                        "ORDER BY available_at, event_time, event_id"
                    ):
                        handle.write(
                            _json_line(
                                _event_to_json(
                                    self._row_to_event(row), row["inserted_at"]
                                )
                            )
                        )
                        written += 1
                    for row in connection.execute(
                        "SELECT * FROM rejected "
                        "ORDER BY decided_at, event_id, filter_version"
                    ):
                        handle.write(
                            _json_line(
                                _verdict_to_json(
                                    self._row_to_verdict(row),
                                    row["inserted_at"],
                                )
                            )
                        )
                        written += 1
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return written

    def _schema_meta_snapshot(
        self, connection: sqlite3.Connection
    ) -> dict[str, str]:
        """Stored ``schema_meta`` rows plus the computed summary versions.

        ``filter_version``/``latest_filter_version`` and
        ``ontology_version``/``latest_ontology_version`` are derived from the
        marker rows in first-seen (``rowid``) order -- falling back to the
        ``events``/``rejected`` rows when no markers exist -- so they never
        need an ``ON CONFLICT DO UPDATE`` (SPEC-W3-01 I3/I5).
        """

        meta = {
            row["key"]: row["value"]
            for row in connection.execute(
                "SELECT key, value FROM schema_meta ORDER BY rowid"
            )
        }
        for prefix, summary_key, latest_key in _META_MARKERS:
            versions = [
                key[len(prefix):]
                for key in meta
                if key.startswith(prefix) and len(key) > len(prefix)
            ]
            if not versions:
                seen: list[str] = []
                for table in ("events", "rejected"):
                    for row in connection.execute(
                        f"SELECT {summary_key} AS version FROM {table} "
                        "ORDER BY rowid"
                    ):
                        version = str(row["version"])
                        if version not in seen:
                            seen.append(version)
                versions = seen
            if versions:
                meta[summary_key] = versions[0]
                meta[latest_key] = versions[-1]
        return meta

    def schema_meta(self) -> dict[str, str]:
        """Full ``schema_meta`` view: stored rows plus computed summary keys.

        The first call materializes ``created_at`` (append-only, exactly once).
        """

        with self._write_connection() as connection:
            self._ensure_created_at(connection)
            return self._schema_meta_snapshot(connection)

    # -- reads -------------------------------------------------------------

    def events_as_of(
        self,
        as_of: datetime,
        *,
        entity_ids: Iterable[str] | None = None,
        sources: Iterable[str] | None = None,
        since: datetime | None = None,
    ) -> tuple[IntelEvent, ...]:
        """Events knowable at ``as_of``, in deterministic PIT order.

        Only ``available_at <= as_of`` is visible.  ``since`` is a lower bound
        on ``event_time`` (not availability) and is also required to be aware.
        An explicit empty ``entity_ids``/``sources`` filter matches nothing.
        """

        as_of_utc = ensure_utc(as_of, "as_of")
        since_utc = ensure_utc(since, "since") if since is not None else None
        entity_filter = _normalize_filter(entity_ids, "entity_ids")
        source_filter = _normalize_filter(sources, "sources")
        if (entity_filter is not None and not entity_filter) or (
            source_filter is not None and not source_filter
        ):
            # An empty filter matches nothing, but it must never mask a
            # corrupt or damaged store: verify the schema and append-only
            # guards before honouring the empty result.
            with self._read_connection() as connection:
                self._verify_integrity(connection)
            return ()

        sql = "SELECT * FROM events WHERE available_at <= ?"
        params: list[Any] = [_dump_dt(as_of_utc)]
        if since_utc is not None:
            sql += " AND event_time >= ?"
            params.append(_dump_dt(since_utc))
        if source_filter is not None:
            ordered_sources = sorted(source_filter)
            placeholders = ",".join("?" for _ in ordered_sources)
            sql += f" AND source IN ({placeholders})"
            params.extend(ordered_sources)

        try:
            with self._read_connection() as connection:
                rows = connection.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise IntelStoreCorruptionError(
                f"cannot read intel store {self.path}: {exc}"
            ) from exc

        events: list[IntelEvent] = []
        for row in rows:
            event = self._row_to_event(row)
            # Defense in depth: re-check normalized values in Python rather
            # than trusting TEXT ordering alone.
            if event.available_at > as_of_utc:
                continue
            if since_utc is not None and event.event_time < since_utc:
                continue
            if source_filter is not None and event.source not in source_filter:
                continue
            if entity_filter is not None and not any(
                _event_matches_entity(event, wanted)
                for wanted in entity_filter
            ):
                continue
            events.append(event)

        events.sort(
            key=lambda event: (
                event.available_at,
                event.event_time,
                event.event_id,
            )
        )
        return tuple(events)

    def series_as_of(
        self, entity_id: str, field: str, as_of: datetime
    ) -> pd.Series:
        """Numeric PIT series for one entity/field, gated by ``available_at``.

        Semantics mirror ``src.data.PointInTimeFeatureStore._series``: the
        latest available vintage of each ``(event_time, revision_id)`` wins,
        then exactly one observation per ``event_time`` remains.  The result is
        sorted by event time and never contains a value that was not knowable
        at ``as_of``.
        """

        if not isinstance(entity_id, str) or not entity_id:
            raise ValueError("entity_id must be a non-empty string")
        if not isinstance(field, str) or not field:
            raise ValueError("field must be a non-empty string")
        as_of_utc = ensure_utc(as_of, "as_of")

        latest_by_revision: dict[
            tuple[datetime, str], tuple[datetime, str, float]
        ] = {}
        for event in self.events_as_of(as_of_utc, entity_ids=[entity_id]):
            if not _event_matches_entity(event, entity_id):
                continue
            value = _extract_field_value(event.raw, field)
            if value is None:
                continue
            key = (event.event_time, event.revision_id)
            candidate = (event.available_at, event.event_id, value)
            current = latest_by_revision.get(key)
            if current is None or candidate[:2] > current[:2]:
                latest_by_revision[key] = candidate

        latest_by_event: dict[datetime, tuple[datetime, str, float]] = {}
        for (event_time, _revision_id), candidate in latest_by_revision.items():
            current = latest_by_event.get(event_time)
            if current is None or candidate[:2] > current[:2]:
                latest_by_event[event_time] = candidate

        if not latest_by_event:
            return pd.Series(dtype="float64")

        items = sorted(latest_by_event.items(), key=lambda pair: pair[0])
        index = pd.DatetimeIndex([event_time for event_time, _ in items])
        if index.tz is None:
            index = index.tz_localize("UTC")
        values = [float(candidate[2]) for _, candidate in items]
        return pd.Series(values, index=index, dtype="float64")

    @staticmethod
    def to_pit_records(event: IntelEvent) -> tuple[PointInTimeRecord, ...]:
        """Convenience wrapper around the module-level :func:`to_pit_records`."""

        return to_pit_records(event)

    def rejected_verdicts(self) -> tuple[FilterVerdict, ...]:
        """Audit read of gate rejections in deterministic decision order."""

        try:
            with self._read_connection() as connection:
                rows = connection.execute(
                    "SELECT * FROM rejected "
                    "ORDER BY decided_at, event_id, filter_version"
                ).fetchall()
        except sqlite3.Error as exc:
            raise IntelStoreCorruptionError(
                f"cannot read rejected verdicts from {self.path}: {exc}"
            ) from exc
        return tuple(self._row_to_verdict(row) for row in rows)

    def counts(self) -> dict[str, int]:
        """Row counts: ``events``, ``rejected`` and distinct event ``sources``."""

        try:
            with self._read_connection() as connection:
                events = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM events"
                    ).fetchone()[0]
                )
                rejected = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM rejected"
                    ).fetchone()[0]
                )
                sources = int(
                    connection.execute(
                        "SELECT COUNT(DISTINCT source) FROM events"
                    ).fetchone()[0]
                )
        except sqlite3.Error as exc:
            raise IntelStoreCorruptionError(
                f"cannot count intel store rows in {self.path}: {exc}"
            ) from exc
        return {
            "events": events,
            "rejected": rejected,
            "sources": sources,
        }

    def vacuum_forbidden(self) -> None:
        """Fail closed: VACUUM can drop/rewrite pages, so it is never allowed."""

        raise IntelStoreError(
            "VACUUM is forbidden: the intel store is append-only"
        )


__all__ = [
    "FILTER_VERSION_PREFIX",
    "SCHEMA_VERSION",
    "IntelStore",
    "IntelStoreConflictError",
    "IntelStoreCorruptionError",
    "IntelStoreError",
    "to_pit_records",
]
