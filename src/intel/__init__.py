"""Wave 3 intelligence engine (SPEC-W3-01 foundation).

The package exposes the append-only PIT store and its immutable models.  Later
Wave 3 specs add ``ontology``, connectors, ``filter``, ``features`` and
``service`` modules on top of these types; those modules must reuse
:class:`IntelStore` rather than fork a second point-in-time store.
"""

from .models import (
    FILTER_VERSION_PREFIX,
    MACRO_SOURCES,
    DriverLink,
    Entity,
    FilterVerdict,
    GateResult,
    IntelEvent,
    IntelValidationError,
    canonical_json,
    compute_content_hash,
    compute_event_id,
    ensure_utc,
    freeze_json,
)
from .store import (
    SCHEMA_VERSION,
    IntelStore,
    IntelStoreConflictError,
    IntelStoreCorruptionError,
    IntelStoreError,
    to_pit_records,
)

__all__ = [
    "FILTER_VERSION_PREFIX",
    "MACRO_SOURCES",
    "SCHEMA_VERSION",
    "DriverLink",
    "Entity",
    "FilterVerdict",
    "GateResult",
    "IntelEvent",
    "IntelStore",
    "IntelStoreConflictError",
    "IntelStoreCorruptionError",
    "IntelStoreError",
    "IntelValidationError",
    "canonical_json",
    "compute_content_hash",
    "compute_event_id",
    "ensure_utc",
    "freeze_json",
    "to_pit_records",
]
