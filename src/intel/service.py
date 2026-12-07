"""Intel v2 orchestrator, PIT feature materializer and audit trace (SPEC-W3-10).

``IntelService`` is the decision-path entry point for Intel v2 features:

  * :meth:`IntelService.ingest` runs the deterministic 4-gate filter over a
    batch of connector events and persists the passing ones (stamped with the
    verdict's ``filter_version``/``ontology_version``) and the rejected ones
    (audit table) -- future ``available_at`` events are skipped cleanly, never
    leaked into passing state at ``as_of``.
  * :meth:`IntelService.derive_intel_features` recomputes the Wave 3
    ``intel:*`` features plus the four signed catalyst features from the PIT
    store at ``as_of`` only
    (``available_at <= as_of``, invariant I4). Every verdict is recomputed with
    ``apply_filter(..., known_events=prior_events)`` so feature values are
    100% reproducible at ``as_of`` (I3). Each feature is emitted ONLY when
    real contributing events exist (absent => no record => ``*_missing==1``,
    never a fabricated 0.0).
  * :meth:`IntelService.trace_feature` recomputes the exact contributing
    ``event_id`` set for one feature (I2) from the store, so audit traces work
    even across fresh service instances.

Live decision inputs (contract, SPEC-W3-10):
    ``intel:entity_precision``, ``intel:novelty_weighted_count``,
    ``intel:material_8k_count_5d``, ``intel:insider_cluster_score_14d``,
    ``intel:gpr_shock_z``, ``intel:gdelt_shock_intensity``,
    ``intel:causal_horizon_mode`` (+ ``<field>_missing`` indicators).

Trust boundary (D-029/D-030): validation is strict at external/loader/disk/
config boundaries; in-process Python callers are trusted code -- no
``ContextVar`` capability mints or ``weakref`` registries.
"""

from __future__ import annotations

import hashlib
import logging
import math
import numbers
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

import pandas as pd

from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.intel.connectors.gdelt import shock_intensity
from src.intel.connectors.gpr import gpr_shock
from src.intel.connectors.sec_edgar import MATERIAL_8K_ITEMS, POISON_PILL_ITEMS
from src.intel.filter import apply_filter
from src.intel.models import FilterVerdict, IntelEvent, ensure_utc
from src.intel.ontology import DEFAULT_ONTOLOGY, Ontology
from src.intel.store import IntelStore

_LOGGER = logging.getLogger(__name__)

INTEL_SERVICE_VERSION = "1.0.0"

INTEL_FEATURE_FIELDS: tuple[str, ...] = (
    "intel:entity_precision",
    "intel:novelty_weighted_count",
    "intel:material_8k_count_5d",
    "intel:insider_cluster_score_14d",
    "intel:gpr_shock_z",
    "intel:gdelt_shock_intensity",
    "intel:causal_horizon_mode",
)

#: Signed Intel v2 + System 1 catalyst features (SPEC-W7-04).  Kept as a
#: separate additive tuple so the Wave 3 ``INTEL_FEATURE_FIELDS`` contract and
#: every Wave 1-6 test stay byte-identical; ``ALL_INTEL_FEATURE_FIELDS`` is the
#: full derivation surface.
SIGNED_INTEL_FEATURE_FIELDS: tuple[str, ...] = (
    "intel:pead_gap_z",
    "intel:insider_cluster_usd_pct_mcap",
    "intel:digest_signed_score",
    "intel:s1_signed_conviction",
)

#: Backwards-friendly alias for callers that omit the ``INTEL_`` prefix.
SIGNED_FEATURE_FIELDS = SIGNED_INTEL_FEATURE_FIELDS

ALL_INTEL_FEATURE_FIELDS: tuple[str, ...] = (
    INTEL_FEATURE_FIELDS + SIGNED_INTEL_FEATURE_FIELDS
)

INTEL_MACRO_FIELDS = ("intel:gpr_shock_z", "intel:gdelt_shock_intensity")

CAUSAL_HORIZON_ENCODING: dict[str, float] = {
    "INTRADAY": 1.0,
    "DAYS_1_5": 2.0,
    "WEEKS_1_4": 3.0,
    "MONTHS_1_12": 4.0,
    "STRUCTURAL": 5.0,
}

#: Entity id used for market-wide (macro) intel features.
MACRO_ENTITY_ID = "MACRO"


@dataclass(frozen=True)
class IngestResult:
    """Outcome of one :meth:`IntelService.ingest` batch."""

    as_of: datetime
    ingested: tuple[IntelEvent, ...]
    rejected: tuple[FilterVerdict, ...]
    skipped_future: tuple[IntelEvent, ...]
    verdicts: tuple[FilterVerdict, ...]


@dataclass(frozen=True)
class IntelFeatureTrace:
    """Audit trace (I2): one materialized feature -> contributing event ids."""

    entity_id: str
    field: str
    as_of: datetime
    value: float
    revision_id: str
    event_ids: tuple[str, ...]


@dataclass(frozen=True)
class MaterializedIntel:
    """Derived intel features + audit traces, ready for the PIT feature store."""

    as_of: datetime
    records: tuple[PointInTimeRecord, ...]
    traces: dict[tuple[str, str], IntelFeatureTrace]
    # Explicit ``value=None`` tombstones for every requested (entity/field)
    # with NO contributing events at ``as_of``. Materializing them supersedes
    # an older present value once a rolling window empties (HIGH-1/HIGH-2).
    # Absence never creates traces.
    absence_records: tuple[PointInTimeRecord, ...] = ()


def _as_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, numbers.Real):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None
    return None


def _precision_of(verdict: FilterVerdict) -> float:
    for gate in verdict.gate_results:
        if gate.gate == 1 and isinstance(gate.detail, Mapping):
            precision = _as_float(gate.detail.get("entity_precision"))
            if precision is not None:
                return precision
    return 1.0


def _collect_8k_items(raw: Mapping) -> list[str]:
    items: list[str] = []
    for key in (
        "items",
        "item",
        "8k_items",
        "material_items",
        "material_8k_items",
        "eight_k_items",
    ):
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, str):
            items.extend(s.strip() for s in value.split(",") if s.strip())
        elif isinstance(value, (list, tuple)):
            for entry in value:
                text = str(entry).strip()
                if text:
                    items.append(text)
        elif value is not None and not isinstance(value, bool):
            text = str(value).strip()
            if text:
                items.append(text)
    return items


def _is_material_8k(event: IntelEvent) -> bool:
    raw = event.raw
    # Only an explicit false flag disqualifies the filing; an absent flag
    # defaults to material, and the material-items test must still pass.
    if raw.get("is_material", True) is False:
        return False
    items = _collect_8k_items(raw)
    return any(
        item in MATERIAL_8K_ITEMS and item not in POISON_PILL_ITEMS
        for item in items
    )


def _cluster_score(event: IntelEvent) -> float:
    raw = event.raw
    score = _as_float(raw.get("cluster_score"))
    if score is not None:
        return float(score)
    aggregate = _as_float(raw.get("aggregate_usd"))
    distinct = _as_float(raw.get("distinct_insiders"))
    if aggregate is not None and distinct is not None:
        return math.log1p(max(aggregate, 0.0)) * distinct
    if distinct is not None:
        return float(distinct)
    return 1.0


def _raw_first_float(raw: Mapping, *names: str) -> float | None:
    """First finite REAL value among ``names``; bools/strings are rejected."""
    for name in names:
        if name not in raw:
            continue
        value = raw.get(name)
        if isinstance(value, bool) or not isinstance(value, numbers.Real):
            continue
        number = float(value)
        if math.isfinite(number):
            return number
    return None


def _pead_gap_z(event: IntelEvent) -> float | None:
    raw = event.raw
    value = _raw_first_float(raw, "pead_gap_z", "gap_z", "abnormal_gap_z")
    if value is not None:
        return value
    gap = _raw_first_float(raw, "gap_pct", "abnormal_gap", "earnings_gap")
    if gap is None:
        return None
    sigma = _raw_first_float(raw, "gap_sigma", "gap_std", "gap_volatility")
    if sigma is not None and sigma > 0.0:
        return gap / sigma
    history = raw.get("gap_history") or raw.get("prior_gaps")
    if isinstance(history, (list, tuple)) and len(history) >= 2:
        values = [
            value
            for value in (_as_float(entry) for entry in history)
            if value is not None
        ]
        if len(values) >= 2:
            mean = sum(values) / len(values)
            variance = sum((item - mean) ** 2 for item in values) / (
                len(values) - 1
            )
            if variance > 0.0:
                return (gap - mean) / math.sqrt(variance)
    return None


def _insider_cluster_pct_mcap(event: IntelEvent) -> float | None:
    raw = event.raw
    direct = _raw_first_float(
        raw, "insider_cluster_usd_pct_mcap", "cluster_usd_pct_mcap"
    )
    if direct is not None:
        return direct if direct >= 0.0 else None
    total = _raw_first_float(
        raw, "total_buy_usd", "aggregate_usd", "insider_buy_usd"
    )
    market_cap = _raw_first_float(raw, "market_cap_usd", "market_cap", "mcap_usd")
    if total is None or market_cap is None or market_cap <= 0.0:
        return None
    return total / market_cap


def _digest_signed_value(event: IntelEvent) -> float | None:
    raw = event.raw
    direct = _raw_first_float(
        raw, "digest_signed_score", "signed_digest_score"
    )
    if direct is not None:
        return direct if -1.0 <= direct <= 1.0 else None
    digest = raw.get("digest") or raw.get("digest_brief") or raw.get("brief")
    if not isinstance(digest, Mapping):
        digest = raw
    relevance = _as_float(
        digest.get("relevance") if isinstance(digest, Mapping) else None
    )
    direction = digest.get("direction") if isinstance(digest, Mapping) else None
    if relevance is None or isinstance(direction, bool) or direction not in (-1, 0, 1):
        return None
    return float(relevance) * float(direction)


def _signed_conviction(event: IntelEvent) -> float | None:
    raw = event.raw
    direct = _raw_first_float(
        raw,
        "s1_signed_conviction",
        "signed_conviction",
        "signed_conviction_score",
    )
    if direct is not None:
        return direct if -1.0 <= direct <= 1.0 else None
    verdict = raw.get("s1_verdict") or raw.get("verdict")
    if verdict is None and (
        "rubric_id" in raw or "probabilities" in raw or "choice_probabilities" in raw
    ):
        verdict = raw
    if verdict is None:
        return None
    try:
        from src.system1.rubrics import signed_conviction_score

        return float(signed_conviction_score(verdict))
    except Exception:  # noqa: BLE001 -- malformed/no evidence -> absent feature
        return None


class IntelService:
    """Orchestrates Intel v2 ingest, PIT feature derivation and audit traces."""

    def __init__(
        self,
        intel_store: IntelStore,
        ontology: Ontology | None = None,
    ) -> None:
        if intel_store is None:
            raise TypeError("intel_store must be an IntelStore")
        self.intel_store = intel_store
        self.ontology = DEFAULT_ONTOLOGY if ontology is None else ontology

    # -- ingest ---------------------------------------------------------------

    def ingest(
        self, events: Iterable[IntelEvent], *, as_of: datetime
    ) -> IngestResult:
        """Filter and persist a batch of connector events at ``as_of``.

        Events are processed deterministically in
        ``(available_at, event_time, event_id)`` order.  Events with
        ``available_at > as_of`` are skipped cleanly: they are never appended
        and never added to the known-events set, so they cannot leak into any
        passing state at ``as_of``.
        """
        as_of_utc = ensure_utc(as_of, "as_of")
        batch = list(events)
        for event in batch:
            if not isinstance(event, IntelEvent):
                raise TypeError("events must contain only IntelEvent instances")
        batch.sort(key=lambda e: (e.available_at, e.event_time, e.event_id))

        known_so_far: list[IntelEvent] = list(
            self.intel_store.events_as_of(as_of_utc)
        )
        ingested: list[IntelEvent] = []
        rejected: list[FilterVerdict] = []
        skipped_future: list[IntelEvent] = []
        verdicts: list[FilterVerdict] = []

        for event in batch:
            if event.available_at > as_of_utc:
                skipped_future.append(event)
                continue
            verdict = apply_filter(
                event,
                as_of=as_of_utc,
                known_events=known_so_far,
                ontology=self.ontology,
            )
            verdicts.append(verdict)
            if verdict.passed:
                stamped = IntelEvent(
                    event_id=event.event_id,
                    source=event.source,
                    source_version=event.source_version,
                    event_time=event.event_time,
                    available_at=event.available_at,
                    retrieved_at=event.retrieved_at,
                    entity_ids=event.entity_ids,
                    title=event.title,
                    body=event.body,
                    url=event.url,
                    content_hash=event.content_hash,
                    revision_id=event.revision_id,
                    raw=event.raw,
                    ontology_version=verdict.ontology_version,
                    filter_version=verdict.filter_version,
                )
                self.intel_store.append([stamped])
                known_so_far.append(stamped)
                ingested.append(stamped)
            else:
                self.intel_store.insert_rejected(verdict)
                rejected.append(verdict)

        return IngestResult(
            as_of=as_of_utc,
            ingested=tuple(ingested),
            rejected=tuple(rejected),
            skipped_future=tuple(skipped_future),
            verdicts=tuple(verdicts),
        )

    # -- feature derivation ---------------------------------------------------

    def _resolve_symbol(self, symbol: str) -> str | None:
        if symbol == MACRO_ENTITY_ID:
            return MACRO_ENTITY_ID
        # Callers may pass a canonical entity_id directly ("equity:US:AAPL");
        # check the ontology's entity registry first so both ticker symbols
        # and canonical ids resolve cleanly.
        try:
            self.ontology.entity(symbol)
            return symbol
        except Exception:  # noqa: BLE001 -- not a canonical id; try ticker
            pass
        try:
            return self.ontology.resolve_exact(symbol).entity_id
        except Exception:  # noqa: BLE001 -- any resolver failure is neutral
            _LOGGER.info(
                "[intel] unknown symbol %r: no canonical entity; emitting no "
                "symbol-scoped intel records (neutral treatment)",
                symbol,
            )
            return None

    def _passing_events(
        self, as_of_utc: datetime
    ) -> tuple[list[IntelEvent], dict[str, FilterVerdict]]:
        prior_events = self.intel_store.events_as_of(as_of_utc)
        verdicts: dict[str, FilterVerdict] = {}
        passing: list[IntelEvent] = []
        # Hardening: ``prior_events`` is already in deterministic PIT order
        # ((available_at, event_time, event_id)); build ``known_events``
        # incrementally so Gate 3 sees only events BEFORE the candidate. A
        # later duplicate is then rejected cleanly against the passing
        # original, but an earlier event can never be rejected because a
        # later equivalent event exists.
        seen_so_far: list[IntelEvent] = []
        for event in prior_events:
            verdict = apply_filter(
                event,
                as_of=as_of_utc,
                known_events=seen_so_far,
                ontology=self.ontology,
            )
            verdicts[event.event_id] = verdict
            if verdict.passed:
                passing.append(event)
                seen_so_far.append(event)
        return passing, verdicts

    @staticmethod
    def _window(
        events: list[IntelEvent],
        *,
        as_of_utc: datetime,
        days: int,
        source: str | None = None,
        entity_id: str | None = None,
    ) -> list[IntelEvent]:
        start = as_of_utc - timedelta(days=days)
        out: list[IntelEvent] = []
        for event in events:
            if not (start <= event.event_time <= as_of_utc):
                continue
            if event.available_at > as_of_utc:
                continue
            if source is not None and event.source != source:
                continue
            if entity_id is not None and entity_id not in event.entity_ids:
                continue
            out.append(event)
        return out

    def _gpr_shock_value(
        self, passing: list[IntelEvent]
    ) -> tuple[float, tuple[IntelEvent, ...]] | None:
        gpr_events = [e for e in passing if e.source == "gpr"]
        if not gpr_events:
            return None
        # Primary path: shock z-score from the passing-history series.
        series: dict[datetime, tuple[datetime, str, float, IntelEvent]] = {}
        for event in gpr_events:
            raw = event.raw
            value = _as_float(raw.get("GPRD"))
            if value is None and (
                raw.get("series") == "GPRD" or raw.get("field") == "GPRD"
            ):
                value = _as_float(raw.get("value"))
            if value is None:
                continue
            candidate = (event.available_at, event.event_id, float(value), event)
            current = series.get(event.event_time)
            if current is None or candidate[:2] > current[:2]:
                series[event.event_time] = candidate
        if len(series) >= 252:
            ordered = sorted(series.items(), key=lambda pair: pair[0])
            values = [cand[2] for _, cand in ordered]
            # Event times are already UTC-aware (enforced at ingest), so
            # tz_convert is the correct call; tz_localize would raise
            # TypeError("Already tz-aware") once this path runs.
            index = pd.DatetimeIndex([et for et, _ in ordered]).tz_convert("UTC")
            frame = gpr_shock(pd.Series(values, index=index, dtype="float64"))
            z = frame["z_score"].iloc[-1]
            if z is not None and pd.notna(z) and math.isfinite(float(z)):
                contributors = tuple(cand[3] for _, cand in ordered)
                return float(z), contributors
        # Fallback: latest directly-carried z-score in raw.
        best: IntelEvent | None = None
        best_value: float | None = None
        for event in gpr_events:
            raw = event.raw
            value = None
            for key in ("z_score", "gpr_z", "zscore", "z"):
                if key in raw:
                    value = _as_float(raw.get(key))
                    break
            if value is None:
                continue
            if best is None or (
                event.event_time,
                event.available_at,
                event.event_id,
            ) >= (best.event_time, best.available_at, best.event_id):
                best = event
                best_value = float(value)
        if best is not None and best_value is not None:
            return best_value, (best,)
        return None

    def _gdelt_intensity_value(
        self, passing: list[IntelEvent], *, as_of_utc: datetime
    ) -> tuple[float, tuple[IntelEvent, ...]] | None:
        window_start = as_of_utc - timedelta(hours=24)
        contributors = tuple(
            event
            for event in passing
            if event.source == "gdelt"
            and window_start < event.event_time <= as_of_utc
            and event.available_at <= as_of_utc
        )
        if not contributors:
            return None
        counts = shock_intensity(
            list(contributors), as_of=as_of_utc, window_hours=24
        )
        return float(sum(counts.values())), contributors

    def _field_value(
        self,
        *,
        entity_id: str,
        field: str,
        passing: list[IntelEvent],
        verdicts: dict[str, FilterVerdict],
        as_of_utc: datetime,
    ) -> tuple[float, tuple[IntelEvent, ...]] | None:
        if field == "intel:entity_precision":
            contributing = self._window(
                passing, as_of_utc=as_of_utc, days=7, entity_id=entity_id
            )
            if not contributing:
                return None
            total_conf = sum(
                float(verdicts[e.event_id].confidence) for e in contributing
            )
            if total_conf > 0.0:
                value = sum(
                    _precision_of(verdicts[e.event_id])
                    * float(verdicts[e.event_id].confidence)
                    for e in contributing
                ) / total_conf
            else:
                value = sum(
                    _precision_of(verdicts[e.event_id]) for e in contributing
                ) / len(contributing)
            return float(value), tuple(contributing)
        if field == "intel:novelty_weighted_count":
            contributing = self._window(
                passing, as_of_utc=as_of_utc, days=7, entity_id=entity_id
            )
            if not contributing:
                return None
            return (
                float(sum(float(verdicts[e.event_id].confidence) for e in contributing)),
                tuple(contributing),
            )
        if field == "intel:material_8k_count_5d":
            contributing = tuple(
                event
                for event in self._window(
                    passing, as_of_utc=as_of_utc, days=5,
                    source="sec_8k", entity_id=entity_id,
                )
                if _is_material_8k(event)
            )
            if not contributing:
                return None
            return float(len(contributing)), contributing
        if field == "intel:insider_cluster_score_14d":
            contributing = tuple(
                self._window(
                    passing, as_of_utc=as_of_utc, days=14,
                    source="sec_form4", entity_id=entity_id,
                )
            )
            if not contributing:
                return None
            return (
                float(sum(_cluster_score(event) for event in contributing)),
                contributing,
            )
        if field == "intel:pead_gap_z":
            events = sorted(
                self._window(
                    passing, as_of_utc=as_of_utc, days=5,
                    source="sec_8k", entity_id=entity_id,
                ),
                key=lambda e: (e.event_time, e.available_at, e.event_id),
                reverse=True,
            )
            for event in events:
                value = _pead_gap_z(event)
                if value is not None:
                    return float(value), (event,)
            return None
        if field == "intel:insider_cluster_usd_pct_mcap":
            events = self._window(
                passing, as_of_utc=as_of_utc, days=14,
                source="sec_form4", entity_id=entity_id,
            )
            contributions: list[tuple[float, IntelEvent]] = []
            for event in events:
                value = _insider_cluster_pct_mcap(event)
                if value is not None:
                    contributions.append((value, event))
            if not contributions:
                return None
            return (
                float(sum(value for value, _ in contributions)),
                tuple(event for _, event in contributions),
            )
        if field == "intel:digest_signed_score":
            events = sorted(
                self._window(
                    passing, as_of_utc=as_of_utc, days=5,
                    source="sec_8k", entity_id=entity_id,
                ),
                key=lambda e: (e.event_time, e.available_at, e.event_id),
                reverse=True,
            )
            for event in events:
                value = _digest_signed_value(event)
                if value is not None:
                    return float(value), (event,)
            return None
        if field == "intel:s1_signed_conviction":
            events = sorted(
                self._window(
                    passing, as_of_utc=as_of_utc, days=7, entity_id=entity_id
                ),
                key=lambda e: (e.event_time, e.available_at, e.event_id),
                reverse=True,
            )
            for event in events:
                value = _signed_conviction(event)
                if value is not None:
                    return float(value), (event,)
            return None
        if field == "intel:gpr_shock_z":
            return self._gpr_shock_value(passing)
        if field == "intel:gdelt_shock_intensity":
            return self._gdelt_intensity_value(passing, as_of_utc=as_of_utc)
        if field == "intel:causal_horizon_mode":
            contributing = self._window(
                passing, as_of_utc=as_of_utc, days=7, entity_id=entity_id
            )
            if not contributing:
                return None
            totals: dict[str, float] = {}
            counts: dict[str, int] = {}
            for event in contributing:
                horizon = verdicts[event.event_id].causal_horizon
                if horizon not in CAUSAL_HORIZON_ENCODING:
                    continue
                totals[horizon] = totals.get(horizon, 0.0) + float(
                    verdicts[event.event_id].confidence
                )
                counts[horizon] = counts.get(horizon, 0) + 1
            if not totals:
                return None
            mode = max(
                totals,
                key=lambda h: (
                    totals[h],
                    counts[h],
                    -CAUSAL_HORIZON_ENCODING[h],
                ),
            )
            return float(CAUSAL_HORIZON_ENCODING[mode]), tuple(contributing)
        return None

    @staticmethod
    def _revision_id(
        entity_id: str,
        field: str,
        contributing: tuple[IntelEvent, ...],
        value: float,
        as_of_utc: datetime,
    ) -> str:
        # ``as_of`` is part of the revision material: intel features are
        # as_of-evaluated (novelty decay + window expiry), so distinct
        # evaluation times must carry distinct revisions (HIGH-1).
        material = "|".join(
            (
                INTEL_SERVICE_VERSION,
                entity_id,
                field,
                ",".join(sorted(e.event_id for e in contributing)),
                f"{value:.17g}",
                as_of_utc.isoformat(),
            )
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _absence_revision_id(
        entity_id: str, field: str, as_of_utc: datetime
    ) -> str:
        """Deterministic revision id for an absence tombstone."""
        return hashlib.sha256(
            "|".join(
                (
                    INTEL_SERVICE_VERSION,
                    "absent",
                    entity_id,
                    field,
                    as_of_utc.isoformat(),
                )
            ).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _make_record(
        *,
        entity_id: str,
        field: str,
        value: float,
        contributing: tuple[IntelEvent, ...],
        revision_id: str,
        as_of_utc: datetime,
    ) -> PointInTimeRecord:
        # HIGH-1/HIGH-2: stamp with the EVALUATION time, not max(e.event_time)
        # / max(e.available_at). Every contributor is guaranteed
        # ``e.available_at <= as_of_utc`` (IntelStore.events_as_of), so this
        # is strictly PIT-safe, newer derivations cleanly supersede older
        # ones, and later materializations never leak into earlier as_of
        # queries.
        return PointInTimeRecord(
            event_time=as_of_utc,
            available_at=as_of_utc,
            source="intel",
            entity_id=entity_id,
            field=field,
            value=float(value),
            revision_id=revision_id,
            confidence=1.0,
        )

    def derive_intel_features(
        self, *, symbols: Iterable[str], as_of: datetime
    ) -> MaterializedIntel:
        """Pure PIT derivation of all ``intel:*`` features at ``as_of``."""
        as_of_utc = ensure_utc(as_of, "as_of")
        passing, verdicts = self._passing_events(as_of_utc)

        # Requested symbols resolve to canonical entity ids for EVENT MATCHING
        # (events carry canonical ids), but records are ALSO keyed by each
        # requested symbol string so PIT-store lookups (keyed by universe
        # symbols / ``entity_ids=symbols``) find them directly. Traces stay
        # keyed by canonical entity id (the audit namespace).
        entity_aliases: dict[str, list[str]] = {}
        for symbol in symbols:
            if not isinstance(symbol, str) or not symbol:
                continue
            resolved = self._resolve_symbol(symbol)
            if resolved is None:
                continue
            aliases = entity_aliases.setdefault(resolved, [])
            if symbol != resolved and symbol not in aliases:
                aliases.append(symbol)

        entity_ids = list(entity_aliases)
        symbol_fields = tuple(
            f for f in ALL_INTEL_FEATURE_FIELDS if f not in INTEL_MACRO_FIELDS
        )

        records: list[PointInTimeRecord] = []
        absence_records: list[PointInTimeRecord] = []
        traces: dict[tuple[str, str], IntelFeatureTrace] = {}

        def emit(
            entity_id: str, field: str, record_keys: tuple[str, ...]
        ) -> None:
            found = self._field_value(
                entity_id=entity_id,
                field=field,
                passing=passing,
                verdicts=verdicts,
                as_of_utc=as_of_utc,
            )
            if found is None:
                # Explicit absence tombstone: a later empty-window
                # materialization must supersede an older present value
                # (HIGH-1). Absence produces no trace and no value record.
                for key in record_keys:
                    absence_records.append(
                        PointInTimeRecord(
                            event_time=as_of_utc,
                            available_at=as_of_utc,
                            source="intel",
                            entity_id=key,
                            field=field,
                            value=None,
                            revision_id=self._absence_revision_id(
                                key, field, as_of_utc
                            ),
                            confidence=0.0,
                        )
                    )
                return
            value, contributing = found
            for key in record_keys:
                revision_id = self._revision_id(
                    key, field, contributing, value, as_of_utc
                )
                records.append(
                    self._make_record(
                        entity_id=key,
                        field=field,
                        value=value,
                        contributing=contributing,
                        revision_id=revision_id,
                        as_of_utc=as_of_utc,
                    )
                )
            traces[(entity_id, field)] = IntelFeatureTrace(
                entity_id=entity_id,
                field=field,
                as_of=as_of_utc,
                value=float(value),
                revision_id=self._revision_id(
                    entity_id, field, contributing, value, as_of_utc
                ),
                event_ids=tuple(sorted(e.event_id for e in contributing)),
            )

        for entity_id in entity_ids:
            keys = tuple([entity_id, *entity_aliases[entity_id]])
            for field in symbol_fields:
                emit(entity_id, field, keys)
        macro_keys: list[str] = [MACRO_ENTITY_ID]
        for entity_id in entity_ids:
            macro_keys.append(entity_id)
            macro_keys.extend(entity_aliases[entity_id])
        for field in INTEL_MACRO_FIELDS:
            emit(MACRO_ENTITY_ID, field, tuple(macro_keys))

        records.sort(key=lambda r: (r.entity_id, r.field, r.event_time, r.revision_id))
        absence_records.sort(
            key=lambda r: (r.entity_id, r.field, r.event_time, r.revision_id)
        )
        return MaterializedIntel(
            as_of=as_of_utc,
            records=tuple(records),
            traces=traces,
            absence_records=tuple(absence_records),
        )

    def trace_feature(
        self, symbol: str, field: str, as_of: datetime
    ) -> tuple[str, ...]:
        """Sorted contributing ``event_id``s for one feature (audit join, I2).

        Recomputed from ``IntelStore.events_as_of(as_of)``, so traces verify
        across fresh service instances.  Unknown symbols/fields (or absent
        features) return ``()`` -- never fabricated ids.
        """
        as_of_utc = ensure_utc(as_of, "as_of")
        if field not in ALL_INTEL_FEATURE_FIELDS:
            return ()
        entity_id = self._resolve_symbol(symbol)
        if entity_id is None:
            return ()
        # Macro features are materialized under MACRO and per-symbol alike;
        # both copies trace to the same contributing events, so the same
        # ``_field_value`` path serves both.
        passing, verdicts = self._passing_events(as_of_utc)
        found = self._field_value(
            entity_id=entity_id,
            field=field,
            passing=passing,
            verdicts=verdicts,
            as_of_utc=as_of_utc,
        )
        if found is None:
            return ()
        _, contributing = found
        return tuple(sorted(e.event_id for e in contributing))

    def materialize_intel_features(
        self,
        *,
        feature_store: PointInTimeFeatureStore,
        symbols: Iterable[str],
        as_of: datetime,
    ) -> MaterializedIntel:
        """Derive intel features and upsert them into the PIT feature store.

        Both present records AND absence tombstones are upserted, so a
        re-materialization at a later ``as_of`` with an emptied window
        supersedes the older present value while earlier ``as_of`` queries
        stay untouched (HIGH-1/HIGH-2).
        """
        if feature_store is None:
            raise TypeError("feature_store must be a PointInTimeFeatureStore")
        result = self.derive_intel_features(symbols=symbols, as_of=as_of)
        feature_store.upsert_records(result.records)
        feature_store.upsert_records(result.absence_records)
        return result
