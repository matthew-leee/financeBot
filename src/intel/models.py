"""Immutable, fail-closed models for the Wave 3 intelligence engine.

``SPEC-W3-01`` owns this module's foundation types.  Two rules drive every
validation below:

* **Point in time.**  A fact has two timestamps -- when it happened
  (``event_time``) and when it became knowable to us (``available_at``).  A
  naive datetime is never assumed to be UTC: it is rejected.  A record may not
  be knowable before it happened.
* **Append-only content.**  ``raw`` is stored as a canonical JSON **string**
  (C-level immutable) and rebuilt as a deep-frozen :class:`FrozenDict` copy on
  every access -- real ``dict`` subclasses whose mutators raise, so standard
  ``json.dumps(event.raw)`` works while ``event.raw["k"] = "v"`` does not, and
  even ``dict.__setitem__(event.raw, ...)`` only ever mutates a detached
  temporary -- and ``content_hash`` is the SHA-256 of its canonical JSON.
  Callers therefore cannot mutate an event after construction, and a reader
  can detect a tampered payload by recomputing the hash.
"""

from __future__ import annotations

import hashlib
import json
import math
import numbers
import re
from collections.abc import Mapping
from dataclasses import InitVar, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

#: Every persisted ``filter_version`` must start with this prefix.  The concrete
#: version (``4g-v1``) is owned by ``src.intel.filter`` (SPEC-W3-09).
FILTER_VERSION_PREFIX = "4g"

#: Sources whose events are allowed to carry no entity id: they describe a
#: macro/geopolitical/prediction-market fact rather than one issuer.
MACRO_SOURCES = frozenset(
    {"fred", "gpr", "gdelt", "polymarket", "kalshi"}
)

#: The only connectors the intel store accepts (SPEC-W3-01 contract).  An
#: unknown ``source`` is rejected instead of being silently stored: the source
#: name is part of every event id and of the entity-matching rules, so a typo
#: or an invented connector must never enter the store.
VALID_INTEL_SOURCES = frozenset(
    {"sec_8k", "sec_form4", "fred", "gpr", "gdelt", "polymarket", "kalshi"}
)

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


class FrozenDict(dict):
    """Immutable ``dict`` used for frozen JSON payloads (SPEC-W3-01 I4).

    A :class:`dict` subclass (not a proxy), so standard-library consumers such
    as ``json.dumps(event.raw)`` work directly -- ``isinstance(raw, dict)`` is
    ``True``.  Every mutating method raises
    ``TypeError("'FrozenDict' object does not support item assignment")`` so a
    caller can never change a frozen payload after construction.
    """

    __slots__ = ()

    def _frozen(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError(
            "'FrozenDict' object does not support item assignment"
        )

    __setitem__ = _frozen
    __delitem__ = _frozen
    __ior__ = _frozen
    pop = _frozen
    popitem = _frozen
    clear = _frozen
    update = _frozen
    setdefault = _frozen

    def __reduce__(self) -> tuple[Any, ...]:
        # copy/pickle support: rebuild through the constructor so the frozen
        # contract survives a copy without routing through __setitem__.
        return (FrozenDict, (dict(self),))


class IntelValidationError(ValueError):
    """A caller supplied a date, version, entity id or payload that cannot be stored."""


def ensure_utc(value: datetime, field_name: str) -> datetime:
    """Return ``value`` normalized to UTC, rejecting naive datetimes.

    A naive datetime has no defensible interpretation in a PIT store: assuming
    UTC would silently shift the availability boundary and could let a test or
    connector look ahead.  Fail closed instead.
    """

    if not isinstance(value, datetime):
        raise IntelValidationError(
            f"{field_name} must be a datetime, got {type(value).__name__}"
        )
    try:
        offset = value.utcoffset()
    except (OverflowError, ValueError) as exc:  # hostile/custom tzinfo
        raise IntelValidationError(f"{field_name} has an invalid tzinfo") from exc
    if value.tzinfo is None or offset is None:
        raise IntelValidationError(
            f"{field_name} must be timezone-aware; naive datetimes are rejected"
        )
    return value.astimezone(timezone.utc)


def _to_jsonable(value: Any) -> Any:
    """Convert a frozen payload into plain JSON types (rejecting NaN/Inf)."""

    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        number = float(value)
        if not math.isfinite(number):
            raise IntelValidationError(
                "JSON payloads must not contain NaN or Infinity"
            )
        return number
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise IntelValidationError("JSON object keys must be strings")
            out[key] = _to_jsonable(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(item) for item in value]
    raise IntelValidationError(
        f"{type(value).__name__} is not JSON-serializable"
    )


def freeze_json(value: Any) -> Any:
    """Deep-copy ``value`` into an immutable, JSON-safe representation.

    Mappings become :class:`FrozenDict`, lists/arrays become tuples, and
    numbers are normalized.  The conversion is idempotent, so a frozen payload
    can be frozen again without changing its canonical JSON.
    """

    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        number = float(value)
        if not math.isfinite(number):
            raise IntelValidationError(
                "JSON payloads must not contain NaN or Infinity"
            )
        return number
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise IntelValidationError("JSON object keys must be strings")
            frozen[key] = freeze_json(item)
        return FrozenDict(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(freeze_json(item) for item in value)
    raise IntelValidationError(
        f"{type(value).__name__} is not JSON-serializable"
    )


def canonical_json(payload: Any) -> str:
    """Deterministic JSON encoding used for hashes and JSONL audit exports."""

    return json.dumps(
        _to_jsonable(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def compute_content_hash(raw: Mapping[str, Any]) -> str:
    """SHA-256 of ``canonical_json(raw)`` (SPEC-W3-01 I4)."""

    if not isinstance(raw, Mapping):
        raise IntelValidationError("raw must be a mapping")
    return hashlib.sha256(canonical_json(raw).encode("utf-8")).hexdigest()


def compute_event_id(source: str, natural_key: str, available_at: datetime) -> str:
    """Deterministic event id: ``sha256(source|natural_key|available_at)``.

    ``available_at`` is normalized to UTC before formatting so the same fact
    has the same id regardless of the caller's timezone representation.
    """

    if not isinstance(source, str) or not source.strip():
        raise IntelValidationError("source must be a non-empty string")
    if not isinstance(natural_key, str) or not natural_key.strip():
        raise IntelValidationError("natural_key must be a non-empty string")
    available = ensure_utc(available_at, "available_at")
    material = (
        f"{source}|{natural_key}|"
        f"{available.isoformat(timespec='microseconds')}"
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IntelValidationError(f"{field_name} must be a non-empty string")
    return value


def _coerce_text_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)):
        raise IntelValidationError(f"{field_name} must be an iterable of strings")
    try:
        items = tuple(value)
    except TypeError as exc:
        raise IntelValidationError(
            f"{field_name} must be an iterable of strings"
        ) from exc
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise IntelValidationError(
                f"{field_name} must contain only non-empty strings"
            )
    return items


def _require_unit_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise IntelValidationError(f"{field_name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise IntelValidationError(f"{field_name} must be finite")
    if not 0.0 <= number <= 1.0:
        raise IntelValidationError(
            f"{field_name} must be between 0.0 and 1.0 inclusive"
        )
    return number


@dataclass(frozen=True)
class IntelEvent:
    """One immutable, point-in-time intelligence fact.

    ``entity_ids`` may be empty only for a macro-ish source (``fred``, ``gpr``,
    ``gdelt``, ``polymarket``, ``kalshi``) or when the payload is explicitly
    tagged ``"macro": true`` (a strict JSON boolean -- strings like ``"yes"``
    never authorize an entity-free event).  An issuer event without an entity
    is rejected: entity precision comes before sentiment (Wave 3 rule 3).
    """

    event_id: str
    source: str
    source_version: str
    event_time: datetime
    available_at: datetime
    retrieved_at: datetime
    entity_ids: tuple[str, ...]
    title: str
    body: str
    url: str | None
    content_hash: str
    revision_id: str
    raw: InitVar[Mapping[str, Any]]
    ontology_version: str
    filter_version: str
    #: Canonical JSON of ``raw``: a Python ``str`` is immutable at the C
    #: level, so no aliasing trick (not even ``dict.__setitem__`` called
    #: directly on a handed-out payload object) can ever reach it.
    _raw_json: str = field(init=False, repr=False)

    def __post_init__(self, raw: Mapping[str, Any]) -> None:
        event_time = ensure_utc(self.event_time, "event_time")
        available_at = ensure_utc(self.available_at, "available_at")
        retrieved_at = ensure_utc(self.retrieved_at, "retrieved_at")
        if available_at < event_time:
            raise IntelValidationError(
                "available_at must be greater than or equal to event_time "
                "(a fact cannot be knowable before it happened)"
            )
        object.__setattr__(self, "event_time", event_time)
        object.__setattr__(self, "available_at", available_at)
        object.__setattr__(self, "retrieved_at", retrieved_at)

        for field_name in (
            "event_id",
            "source",
            "source_version",
            "content_hash",
            "revision_id",
            "ontology_version",
            "filter_version",
        ):
            _require_text(getattr(self, field_name), field_name)

        if self.source not in VALID_INTEL_SOURCES:
            raise IntelValidationError(
                f"source must be one of {sorted(VALID_INTEL_SOURCES)}, "
                f"got {self.source!r}"
            )
        if not _SHA256_HEX.fullmatch(self.event_id):
            raise IntelValidationError(
                "event_id must be a lowercase 64-character sha256 digest"
            )
        if not self.filter_version.startswith(FILTER_VERSION_PREFIX):
            raise IntelValidationError(
                f"filter_version must start with {FILTER_VERSION_PREFIX!r}, "
                f"got {self.filter_version!r}"
            )
        if not _SHA256_HEX.fullmatch(self.content_hash):
            raise IntelValidationError(
                "content_hash must be a lowercase 64-character sha256 digest"
            )

        if not isinstance(self.title, str):
            raise IntelValidationError("title must be a string")
        if not isinstance(self.body, str):
            raise IntelValidationError("body must be a string")
        if self.url is not None and not isinstance(self.url, str):
            raise IntelValidationError("url must be a string or None")

        if not isinstance(raw, Mapping):
            raise IntelValidationError("raw must be a mapping")
        try:
            frozen_raw = freeze_json(raw)
            raw_json = canonical_json(frozen_raw)
        except IntelValidationError as exc:
            raise IntelValidationError(f"raw is not JSON-safe: {exc}") from exc
        object.__setattr__(self, "_raw_json", raw_json)

        entity_ids = _coerce_text_tuple(self.entity_ids, "entity_ids")
        if len(set(entity_ids)) != len(entity_ids):
            raise IntelValidationError("entity_ids must not contain duplicates")
        object.__setattr__(self, "entity_ids", entity_ids)

        if "natural_key" in frozen_raw:
            # The event id is derived from the natural key whenever the payload
            # declares one: the same natural fact can therefore never be stored
            # twice under two different event ids.
            declared_key = frozen_raw["natural_key"]
            if not isinstance(declared_key, str) or not declared_key.strip():
                raise IntelValidationError(
                    "raw['natural_key'] must be a non-empty string when present"
                )
            candidate_keys: tuple[str, ...] = (str(declared_key),)
        else:
            # Without a declared natural key the id must still be derived from
            # one of the event's own deterministic keys; an arbitrary random
            # 64-hex id is rejected (SPEC-W3-01 I1).
            candidate_keys = (
                self.revision_id,
                f"{'|'.join(entity_ids)}|{event_time.isoformat()}|"
                f"{self.revision_id}",
                self.content_hash,
            )
        if not any(
            self.event_id == compute_event_id(self.source, key, available_at)
            for key in candidate_keys
        ):
            raise IntelValidationError(
                "event_id must equal sha256(source|natural_key|available_at)"
            )

        if "macro" in frozen_raw and not isinstance(frozen_raw["macro"], bool):
            raise IntelValidationError(
                "raw['macro'] must be a boolean when present; "
                f"got {frozen_raw['macro']!r}"
            )

        is_macro = self.source in MACRO_SOURCES or frozen_raw.get("macro") is True
        if not entity_ids and not is_macro:
            raise IntelValidationError(
                "entity_ids may be empty only for a macro source or raw['macro']=True; "
                f"source={self.source!r} requires an explicit entity"
            )

        if (
            entity_ids
            and "entity_id" in frozen_raw
            and frozen_raw["entity_id"] not in entity_ids
        ):
            raise IntelValidationError(
                "raw['entity_id'] must be one of entity_ids when entity_ids is "
                f"non-empty; got raw['entity_id']={frozen_raw['entity_id']!r} "
                f"with entity_ids={entity_ids!r}"
            )

        try:
            expected_hash = compute_content_hash(frozen_raw)
        except IntelValidationError as exc:
            raise IntelValidationError(f"raw is not JSON-safe: {exc}") from exc
        if expected_hash != self.content_hash:
            raise IntelValidationError(
                "content_hash does not match sha256(canonical_json(raw)); "
                "the payload and its hash must be supplied together"
            )

    def _fresh_raw(self) -> Mapping[str, Any]:
        """Rebuild the payload as a deep-frozen copy of ``_raw_json``.

        Every ``event.raw`` access decodes the immutable canonical JSON
        string into a brand-new :class:`FrozenDict`, so the event can never be
        mutated through a previously handed-out payload object: even
        ``dict.__setitem__(event.raw, "x", 2)`` -- which bypasses
        :class:`FrozenDict`'s guards because it subclasses ``dict`` -- only
        writes into a detached temporary that is discarded on the next
        access.
        """

        return freeze_json(json.loads(self._raw_json))


# ``raw`` is an ``InitVar`` (constructor-only) on the frozen dataclass, so the
# public accessor is a property attached after ``@dataclass`` has run: defined
# in the class body it would be picked up as the InitVar's default and break
# the generated ``__init__``.  This is the only supported way to make
# ``event.raw`` a fresh, tamper-proof copy per access while keeping the
# ``IntelEvent(raw=...)`` constructor contract.
IntelEvent.raw = property(IntelEvent._fresh_raw)  # type: ignore[misc]


@dataclass(frozen=True)
class DriverLink:
    """A macro driver exposure declared as data (never as a code path)."""

    driver_id: str
    sign: Literal[-1, 1]
    weight: float
    rationale: str

    def __post_init__(self) -> None:
        _require_text(self.driver_id, "driver_id")
        if isinstance(self.sign, bool) or self.sign not in (-1, 1):
            raise IntelValidationError("sign must be -1 or 1")
        if isinstance(self.weight, bool) or not isinstance(
            self.weight, numbers.Real
        ):
            raise IntelValidationError("weight must be a number")
        weight = float(self.weight)
        if not math.isfinite(weight) or not 0.0 < weight <= 1.0:
            raise IntelValidationError("weight must satisfy 0 < weight <= 1")
        object.__setattr__(self, "weight", weight)
        _require_text(self.rationale, "rationale")


@dataclass(frozen=True)
class Entity:
    """Canonical issuer/ETF/macro entity (SPEC-W3-02 owns resolution)."""

    entity_id: str
    ticker: str | None
    legal_name: str
    aliases: tuple[str, ...]
    cik: str | None
    alpaca_asset_name: str | None
    asset_class: Literal["equity", "etf", "crypto", "macro"]
    driver_links: tuple[DriverLink, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.entity_id, "entity_id")
        _require_text(self.legal_name, "legal_name")
        for field_name in ("ticker", "alpaca_asset_name"):
            value = getattr(self, field_name)
            if value is not None and (
                not isinstance(value, str) or not value.strip()
            ):
                raise IntelValidationError(
                    f"{field_name} must be a non-empty string or None"
                )
        if self.cik is not None and (
            not isinstance(self.cik, str) or not re.fullmatch(r"\d{10}", self.cik)
        ):
            raise IntelValidationError(
                "cik must be a zero-padded 10-digit string or None"
            )
        if self.asset_class not in {"equity", "etf", "crypto", "macro"}:
            raise IntelValidationError(
                "asset_class must be one of equity, etf, crypto, macro"
            )
        aliases = _coerce_text_tuple(self.aliases, "aliases")
        object.__setattr__(self, "aliases", aliases)
        if isinstance(self.driver_links, (str, bytes)):
            raise IntelValidationError("driver_links must be an iterable")
        try:
            links = tuple(self.driver_links)
        except TypeError as exc:
            raise IntelValidationError(
                "driver_links must be an iterable"
            ) from exc
        if any(not isinstance(link, DriverLink) for link in links):
            raise IntelValidationError(
                "driver_links must contain only DriverLink instances"
            )
        object.__setattr__(self, "driver_links", links)


@dataclass(frozen=True)
class GateResult:
    """Outcome of one deterministic filter gate (SPEC-W3-09)."""

    gate: Literal[1, 2, 3, 4]
    passed: bool
    reason: str
    detail: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.gate, bool) or self.gate not in (1, 2, 3, 4):
            raise IntelValidationError("gate must be one of 1, 2, 3, 4")
        if not isinstance(self.passed, bool):
            raise IntelValidationError("gate passed must be a bool")
        if not isinstance(self.reason, str):
            raise IntelValidationError("gate reason must be a string")
        if not isinstance(self.detail, Mapping):
            raise IntelValidationError("gate detail must be a mapping")
        try:
            frozen_detail = freeze_json(self.detail)
        except IntelValidationError as exc:
            raise IntelValidationError(f"gate detail is not JSON-safe: {exc}") from exc
        object.__setattr__(self, "detail", frozen_detail)


@dataclass(frozen=True)
class FilterVerdict:
    """Auditable result of the 4-gate filter for one event (SPEC-W3-09)."""

    event_id: str
    passed: bool
    gate_results: tuple[GateResult, ...]
    filter_version: str
    ontology_version: str
    confidence: float
    causal_horizon: str
    novelty: float
    decided_at: datetime

    def __post_init__(self) -> None:
        _require_text(self.event_id, "event_id")
        if not isinstance(self.passed, bool):
            raise IntelValidationError("passed must be a bool")
        _require_text(self.filter_version, "filter_version")
        if not self.filter_version.startswith(FILTER_VERSION_PREFIX):
            raise IntelValidationError(
                f"filter_version must start with {FILTER_VERSION_PREFIX!r}"
            )
        _require_text(self.ontology_version, "ontology_version")
        if isinstance(self.gate_results, (str, bytes)):
            raise IntelValidationError("gate_results must be an iterable")
        try:
            gates = tuple(self.gate_results)
        except TypeError as exc:
            raise IntelValidationError(
                "gate_results must be an iterable"
            ) from exc
        if any(not isinstance(gate, GateResult) for gate in gates):
            raise IntelValidationError(
                "gate_results must contain only GateResult instances"
            )
        object.__setattr__(self, "gate_results", gates)
        if not isinstance(self.causal_horizon, str):
            raise IntelValidationError("causal_horizon must be a string")
        object.__setattr__(
            self, "decided_at", ensure_utc(self.decided_at, "decided_at")
        )
        object.__setattr__(
            self, "confidence", _require_unit_float(self.confidence, "confidence")
        )
        object.__setattr__(self, "novelty", _require_unit_float(self.novelty, "novelty"))


__all__ = [
    "FILTER_VERSION_PREFIX",
    "MACRO_SOURCES",
    "VALID_INTEL_SOURCES",
    "DriverLink",
    "FrozenDict",
    "Entity",
    "FilterVerdict",
    "GateResult",
    "IntelEvent",
    "IntelValidationError",
    "canonical_json",
    "compute_content_hash",
    "compute_event_id",
    "ensure_utc",
    "freeze_json",
]
