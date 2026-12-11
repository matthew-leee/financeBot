"""Event-driven System 1 triggers (SPEC-W5-02).

Pure, deterministic, PIT-safe: no timers, no threads, no periodic per-symbol
polling.  A 24h window with no gate-passed event, no threshold crossing and no
thesis invalidation returns zero triggers, therefore zero ``/api/alpha/decisions``
calls.  The caller owns state (``last_run`` / ``last_seen_event_ids`` /
``recent_call_timestamps``); this module owns only the decision arithmetic.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import AbstractSet, Any

TRIGGER_VERSION = "1.0.0"

_EPS = 1e-12
_ONE_HOUR = timedelta(hours=1)

class TriggerReason(str, Enum):
    NEW_MATERIAL_EVENT = "new_material_event"
    CANDIDATE_THRESHOLD = "candidate_threshold"
    THESIS_INVALIDATION = "thesis_invalidation"
    MANUAL = "manual"

@dataclass(frozen=True)
class Trigger:
    reason: TriggerReason
    symbol: str
    event_id: str | None
    detail: dict[str, Any] = field(default_factory=dict)

@dataclass(frozen=True)
class TriggerCollectionResult:
    triggers: tuple[Trigger, ...]
    dropped: tuple[tuple[Trigger, str], ...]
    counts_by_reason: dict[str, int]

@dataclass(frozen=True)
class _MaterialEvent:
    event_id: str
    available_at: datetime
    symbols: tuple[str, ...]
    tier1_contradiction: bool
    detail: dict[str, Any]

def _as_utc(value: object, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware (UTC)")
    return value.astimezone(timezone.utc)

def _maybe_utc(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)

def _read(obj: object, key: str, default: Any = None) -> Any:
    """Read ``key`` from a mapping, an attribute, or the event's frozen ``raw``."""
    if isinstance(obj, Mapping):
        if key in obj:
            return obj[key]
        raw = obj.get("raw")
    else:
        if hasattr(obj, key):
            return getattr(obj, key)
        raw = getattr(obj, "raw", None)
    if isinstance(raw, Mapping) and key in raw:
        return raw[key]
    return default

def _norm_symbol(value: object) -> str:
    return str(value or "").strip().upper().replace("_", "")

def _symbol_aliases(symbol: str) -> frozenset[str]:
    key = _norm_symbol(symbol)
    aliases = {key}
    for separator in ("/", "-", ":"):
        if separator in key:
            head = key.split(separator, 1)[0]
            if head:
                aliases.add(head)
    return frozenset(aliases)

def _nonzero(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(float(value)) and abs(float(value)) > _EPS
    return False

def _position_is_open(value: object) -> bool:
    if _nonzero(value):
        return True
    if isinstance(value, Mapping):
        return any(_nonzero(value.get(k)) for k in ("weight", "qty", "quantity", "market_value"))
    return any(
        _nonzero(getattr(value, attr, None))
        for attr in ("weight", "qty", "quantity", "market_value")
    )

def _held_symbols(positions: object) -> tuple[str, ...]:
    """Held symbols from a mapping or a ``PortfolioSnapshot``-like object."""
    if positions is None:
        return ()
    source = positions
    if not isinstance(positions, Mapping):
        source = getattr(positions, "positions", None)
        if source is None:
            try:
                source = {getattr(p, "symbol", ""): p for p in positions}  # type: ignore[union-attr]
            except TypeError:
                return ()
    if not isinstance(source, Mapping):
        return ()
    return tuple(
        sorted(str(symbol) for symbol, value in source.items() if symbol and _position_is_open(value))
    )

def _allocation_symbols(allocation: object) -> tuple[str, ...]:
    if allocation is None:
        return ()
    rows = allocation if isinstance(allocation, Mapping) else getattr(allocation, "rows", None)
    if not isinstance(rows, Mapping):
        return ()
    symbols: list[str] = []
    for symbol, row in rows.items():
        if not symbol or row is None:
            continue
        if isinstance(row, Mapping):
            values = (row.get("target_weight"), row.get("min_weight"), row.get("max_weight"))
        else:
            values = (
                getattr(row, "target_weight", None),
                getattr(row, "min_weight", None),
                getattr(row, "max_weight", None),
            )
        if any(_nonzero(value) for value in values):
            symbols.append(str(symbol))
    return tuple(sorted(symbols))

def _event_symbols(event: object) -> frozenset[str]:
    keys: set[str] = set()
    for field_name in ("symbol", "ticker"):
        value = _read(event, field_name)
        if isinstance(value, str) and value.strip():
            keys.add(_norm_symbol(value))
    entity_ids = _read(event, "entity_ids", ()) or ()
    if isinstance(entity_ids, str):
        entity_ids = (entity_ids,)
    for entity_id in entity_ids:
        token = _norm_symbol(entity_id)
        if not token:
            continue
        keys.add(token)
        if ":" in token:
            keys.add(token.rsplit(":", 1)[-1])
    return frozenset(keys)

def _stamp_passed(value: object) -> bool:
    """True only when a gate stamp explicitly asserts a pass (fail closed).

    Strict by design: booleans must be the singleton ``True`` (``1`` /
    ``"true"`` / ``"yes"`` never pass), strings must strip to ``"PASS"``
    (case-insensitive), mappings must carry ``passed`` / ``gate_passed``
    as ``True``, and objects (e.g. a Wave 3 ``FilterVerdict``) must expose
    ``passed`` / ``gate_passed`` as ``True``.  Everything else — ``None``,
    missing, empty, or any falsy/ambiguous value — fails closed.
    """
    if isinstance(value, str):
        return value.strip().upper() == "PASS"
    if isinstance(value, Mapping):
        if value.get("passed") is True or value.get("gate_passed") is True:
            return True
        for key in ("verdict", "filter_verdict", "gate_verdict"):
            if key in value:
                if _stamp_passed(value.get(key)):  # type: ignore[arg-type]
                    return True
        return False
    if value is None or isinstance(value, (bool, int, float)):
        return False
    return getattr(value, "passed", None) is True or getattr(value, "gate_passed", None) is True

def _gate_passed(event: object) -> bool:
    if _read(event, "gate_passed") is True or _read(event, "passed") is True:
        return True
    for key in ("filter_verdict", "gate_verdict", "verdict"):
        if _stamp_passed(_read(event, key)):
            return True
    metadata = _read(event, "metadata")
    if isinstance(metadata, Mapping):
        if metadata.get("gate_passed") is True or metadata.get("passed") is True:
            return True
        for key in ("verdict", "filter_verdict", "gate_verdict"):
            if key in metadata:
                if _stamp_passed(metadata.get(key)):
                    return True
    return False

def _tier1_contradiction(event: object) -> bool:
    tier = _read(event, "tier")
    if tier is None:
        tier = _read(event, "material_tier")
    tier_one = not isinstance(tier, bool) and (tier == 1 or str(tier).strip() == "1")
    if not tier_one:
        return False
    flag = _read(event, "contradicts_thesis")
    if flag is None:
        flag = _read(event, "thesis_contradiction")
    if flag is None:
        flag = _read(event, "contradiction")
    return flag is True

def _event_detail(event: object, available_at: datetime) -> dict[str, Any]:
    detail: dict[str, Any] = {"available_at": available_at.isoformat()}
    for key in ("source", "title", "event_time"):
        value = _read(event, key)
        if value is not None:
            detail[key] = value.isoformat() if isinstance(value, datetime) else str(value)
    src_url = _read(event, "source_url") or _read(event, "url")
    if src_url is not None and str(src_url).strip():
        detail["source_url"] = str(src_url).strip()
    return detail

def _material_events(
    events: Sequence[object],
    *,
    now: datetime,
    last_run: datetime | None,
    universe: Mapping[str, str],
    seen: set[str],
) -> list[_MaterialEvent]:
    material: list[_MaterialEvent] = []
    for event in sorted(events, key=lambda e: (
        _maybe_utc(_read(e, "available_at")) or datetime.max.replace(tzinfo=timezone.utc),
        str(_read(e, "event_id") or ""),
    )):
        event_id = _read(event, "event_id")
        if not isinstance(event_id, str) or not event_id.strip():
            continue  # cannot deduplicate: fail closed
        event_id = event_id.strip()
        if event_id in seen:
            continue
        available_at = _maybe_utc(_read(event, "available_at"))
        if available_at is None or available_at > now:
            continue  # not PIT-safe
        if last_run is not None and available_at <= last_run:
            continue
        if not _gate_passed(event):
            continue
        seen.add(event_id)
        matched = tuple(sorted({
            universe[key]
            for key in _event_symbols(event)
            if key in universe
        }))
        if not matched:
            continue
        material.append(_MaterialEvent(
            event_id=event_id,
            available_at=available_at,
            symbols=matched,
            tier1_contradiction=_tier1_contradiction(event),
            detail=_event_detail(event, available_at),
        ))
    return material

def _sorted_norm(values: AbstractSet[str] | Sequence[str]) -> frozenset[str]:
    return frozenset(_norm_symbol(value) for value in values)

def collect_triggers(
    *,
    store: object | None = None,
    events: Sequence[object] | None = None,
    positions: object | None = None,
    allocation: object | None = None,
    now: datetime,
    last_run: datetime | None = None,
    last_seen_event_ids: AbstractSet[str] = frozenset(),
    candidate_edges: Mapping[str, tuple[float, float]] | None = None,
    regime_flips: AbstractSet[str] = frozenset(),
    stop_breaches: AbstractSet[str] = frozenset(),
    manual_triggers: Sequence[Trigger] = (),
    recent_call_timestamps: Mapping[str, Sequence[datetime]] | None = None,
    max_calls_per_symbol_per_hour: int = 3,
    max_calls_per_day: int = 100,
    threshold_band_pct: float = 0.20,
) -> TriggerCollectionResult:
    """Collect deterministic triggers; never polls, never sleeps, never calls out."""
    now_utc = _as_utc(now, "now")
    last_run_utc = _as_utc(last_run, "last_run") if last_run is not None else None
    if last_run_utc is not None and last_run_utc > now_utc:
        raise ValueError("last_run must not be after now")

    if events is None:
        events = ()
        if store is not None:
            loader = getattr(store, "events_as_of", None)
            if not callable(loader):
                raise TypeError("store must expose events_as_of(as_of)")
            events = tuple(loader(now_utc))
    events = tuple(events)

    held = _held_symbols(positions)
    candidates = _allocation_symbols(allocation)
    edges: Mapping[str, tuple[float, float]] = candidate_edges or {}
    universe_symbols = sorted(set(held) | set(candidates) | {str(s) for s in edges})
    universe: dict[str, str] = {}
    for symbol in universe_symbols:
        for alias in _symbol_aliases(symbol):
            universe.setdefault(alias, symbol)

    seen = {
        event_id.strip()
        for event_id in last_seen_event_ids
        if isinstance(event_id, str) and event_id.strip()
    }
    material = _material_events(
        events, now=now_utc, last_run=last_run_utc, universe=universe, seen=seen
    )

    triggers: list[Trigger] = []
    regime = _sorted_norm(regime_flips)
    stops = _sorted_norm(stop_breaches)
    for symbol in held:
        reasons: list[str] = []
        if _norm_symbol(symbol) in regime:
            reasons.append("regime_flip")
        if _norm_symbol(symbol) in stops:
            reasons.append("stop_breach")
        contradictory = [
            event for event in material
            if event.tier1_contradiction and symbol in event.symbols
        ]
        if contradictory:
            reasons.append("contradictory_tier1_event")
        if reasons:
            triggers.append(Trigger(
                reason=TriggerReason.THESIS_INVALIDATION,
                symbol=symbol,
                event_id=contradictory[0].event_id if contradictory else None,
                detail={"reasons": tuple(reasons)},
            ))

    for event in material:
        for symbol in event.symbols:
            triggers.append(Trigger(
                reason=TriggerReason.NEW_MATERIAL_EVENT,
                symbol=symbol,
                event_id=event.event_id,
                detail=dict(event.detail),
            ))

    band = max(float(threshold_band_pct), 0.0)
    if not math.isfinite(band):
        band = 0.0
    for symbol, pair in edges.items():
        try:
            expected_edge_bps, required_hurdle_bps = pair
            expected_edge_bps = float(expected_edge_bps)
            required_hurdle_bps = float(required_hurdle_bps)
        except (TypeError, ValueError):
            continue  # malformed candidate: fail closed
        if not (math.isfinite(expected_edge_bps) and math.isfinite(required_hurdle_bps)):
            continue
        if required_hurdle_bps == 0.0:
            triggered = abs(expected_edge_bps) <= band
        else:
            triggered = (
                abs(expected_edge_bps - required_hurdle_bps)
                <= band * abs(required_hurdle_bps)
            )
        if triggered:
            triggers.append(Trigger(
                reason=TriggerReason.CANDIDATE_THRESHOLD,
                symbol=str(symbol),
                event_id=None,
                detail={
                    "expected_edge_bps": expected_edge_bps,
                    "required_hurdle_bps": required_hurdle_bps,
                    "threshold_band_pct": band,
                },
            ))

    for trigger in manual_triggers:
        if not isinstance(trigger, Trigger):
            raise TypeError("manual_triggers must contain Trigger instances")
        triggers.append(trigger)

    triggers.sort(key=lambda trigger: (
        trigger.reason.value,
        _norm_symbol(trigger.symbol),
        trigger.event_id or "",
        json.dumps(trigger.detail, sort_keys=True, default=str),
    ))

    per_symbol_hour: dict[str, list[datetime]] = {}
    daily_calls = 0
    for symbol, stamps in (recent_call_timestamps or {}).items():
        key = _norm_symbol(symbol)
        for stamp in stamps:
            parsed = _maybe_utc(stamp)
            if parsed is None or parsed > now_utc:
                continue
            per_symbol_hour.setdefault(key, []).append(parsed)
            if parsed.date() == now_utc.date():
                daily_calls += 1
    hour_start = now_utc - _ONE_HOUR

    daily_cap = max(int(max_calls_per_day), 0)
    hour_cap = max(int(max_calls_per_symbol_per_hour), 0)
    accepted: list[Trigger] = []
    dropped: list[tuple[Trigger, str]] = []
    counts = {reason.value: 0 for reason in TriggerReason}
    for trigger in triggers:
        key = _norm_symbol(trigger.symbol)
        in_hour = sum(
            1 for stamp in per_symbol_hour.get(key, ())
            if stamp > hour_start and stamp <= now_utc
        )
        if daily_calls >= daily_cap:
            dropped.append((trigger, "rate_cap_daily"))
            continue
        if in_hour >= hour_cap:
            dropped.append((trigger, "rate_cap_symbol_hour"))
            continue
        accepted.append(trigger)
        counts[trigger.reason.value] += 1
        daily_calls += 1
        per_symbol_hour.setdefault(key, []).append(now_utc)

    return TriggerCollectionResult(
        triggers=tuple(accepted),
        dropped=tuple(dropped),
        counts_by_reason=counts,
    )

def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None

def _breakdown_value(breakdown: object, key: str) -> object:
    if isinstance(breakdown, Mapping):
        return breakdown.get(key)
    return getattr(breakdown, key, None)

def _extract_candidate_edges(symbol: object, breakdown: object) -> dict[str, tuple[float, float]] | None:
    """Extract ``{symbol: (expected, hurdle)}`` from a breakdown, fail closed."""
    if symbol is None or breakdown is None:
        return None
    symbol_text = str(symbol).strip()
    if not symbol_text:
        return None
    expected: float | None = None
    for key in ("expected_edge_bps", "gross_edge_bps", "directional_edge_bps"):
        expected = _finite_number(_breakdown_value(breakdown, key))
        if expected is not None:
            break
    hurdle: float | None = None
    for key in ("required_hurdle_bps", "required_edge_bps", "total_cost_bps"):
        hurdle = _finite_number(_breakdown_value(breakdown, key))
        if hurdle is not None:
            break
    if expected is None or hurdle is None:
        return None
    return {symbol_text: (expected, hurdle)}

class TriggerController:
    """Stateful event-driven trigger controller.

    Owns bounded ``last_run`` / ``last_seen_event_ids`` /
    ``recent_call_timestamps`` state and wraps the pure deterministic
    :func:`collect_triggers` helper so it plugs directly into
    ``SystemOneEntryGate(triggers_provider=...)``.  No timers, no polling:
    with no material gate-passed event, no threshold crossing and no thesis
    invalidation the result is empty (zero model calls).
    """

    def __init__(
        self,
        *,
        store: object | None = None,
        events_loader: Callable[[datetime], Sequence[object]] | None = None,
        max_calls_per_symbol_per_hour: int = 3,
        max_calls_per_day: int = 100,
        threshold_band_pct: float = 0.20,
        max_seen_event_ids: int = 5000,
    ) -> None:
        self.store = store
        self.events_loader = events_loader
        self.max_calls_per_symbol_per_hour = int(max_calls_per_symbol_per_hour)
        self.max_calls_per_day = int(max_calls_per_day)
        self.threshold_band_pct = float(threshold_band_pct)
        self.max_seen_event_ids = int(max_seen_event_ids)
        self.last_run: datetime | None = None
        self.last_seen_event_ids: set[str] = set()
        self.recent_call_timestamps: dict[str, list[datetime]] = {}

    @staticmethod
    def _empty() -> TriggerCollectionResult:
        return TriggerCollectionResult((), (), {r.value: 0 for r in TriggerReason})

    def _prune_timestamps(self, now_utc: datetime) -> None:
        cutoff = now_utc - timedelta(hours=24)
        for key in list(self.recent_call_timestamps.keys()):
            kept = [
                stamp
                for stamp in self.recent_call_timestamps[key]
                if isinstance(stamp, datetime)
                and stamp.tzinfo is not None
                and stamp.utcoffset() is not None
                and cutoff < stamp.astimezone(timezone.utc) <= now_utc
            ]
            if kept:
                self.recent_call_timestamps[key] = kept
            else:
                del self.recent_call_timestamps[key]

    def collect_triggers(
        self,
        *,
        symbol: object = None,
        target: object = None,
        allocation: object = None,
        breakdown: object = None,
        now: datetime | None = None,
        current_weight: float = 0.0,
        desired_delta_weight: float = 0.0,
        events: Sequence[object] | None = None,
        positions: object = None,
        candidate_edges: Mapping[str, tuple[float, float]] | None = None,
        regime_flips: AbstractSet[str] = (),
        stop_breaches: AbstractSet[str] = (),
        manual_triggers: Sequence[Trigger] = (),
    ) -> TriggerCollectionResult:
        del target, current_weight, desired_delta_weight  # context only
        now_utc = _maybe_utc(now) if now is not None else None
        if now_utc is None:
            return self._empty()
        self._prune_timestamps(now_utc)

        if candidate_edges is None and symbol is not None and breakdown is not None:
            candidate_edges = _extract_candidate_edges(symbol, breakdown)

        events_from_source = False
        loaded_events: Sequence[object]
        if events is not None:
            try:
                loaded_events = tuple(events)
            except TypeError:
                loaded_events = ()
        elif callable(self.events_loader):
            events_from_source = True
            try:
                loaded_events = tuple(self.events_loader(now_utc) or ())
            except Exception:
                loaded_events = ()
        elif self.store is not None and callable(getattr(self.store, "events_as_of", None)):
            events_from_source = True
            try:
                loaded_events = tuple(self.store.events_as_of(now_utc) or ())
            except Exception:
                loaded_events = ()
        else:
            loaded_events = ()

        scoped_sym = _norm_symbol(symbol) if symbol is not None else None
        effective_last_run = (
            getattr(self, "_last_run_by_symbol", {}).get(scoped_sym)
            if scoped_sym
            else self.last_run
        )
        effective_positions = positions
        if scoped_sym and effective_positions is None and allocation is None:
            effective_positions = {scoped_sym: 1.0}

        try:
            result = collect_triggers(
                events=loaded_events,
                positions=effective_positions,
                allocation=allocation,
                now=now_utc,
                last_run=effective_last_run,
                last_seen_event_ids=set(self.last_seen_event_ids),
                candidate_edges=candidate_edges,
                regime_flips=regime_flips or (),
                stop_breaches=stop_breaches or (),
                manual_triggers=tuple(manual_triggers or ()),
                recent_call_timestamps={
                    key: list(value) for key, value in self.recent_call_timestamps.items()
                },
                max_calls_per_symbol_per_hour=self.max_calls_per_symbol_per_hour,
                max_calls_per_day=self.max_calls_per_day,
                threshold_band_pct=self.threshold_band_pct,
            )
        except Exception:
            return self._empty()

        if scoped_sym:
            kept = tuple(t for t in result.triggers if _norm_symbol(t.symbol) == scoped_sym)
            result = TriggerCollectionResult(
                triggers=kept,
                dropped=result.dropped,
                counts_by_reason=result.counts_by_reason,
            )

        for trigger in result.triggers:
            norm_sym = _norm_symbol(trigger.symbol)
            if norm_sym:
                stamps = self.recent_call_timestamps.setdefault(norm_sym, [])
                stamps.append(now_utc)
            if isinstance(trigger.event_id, str) and trigger.event_id.strip():
                self.last_seen_event_ids.add(trigger.event_id.strip())
        if self.max_seen_event_ids >= 0 and len(self.last_seen_event_ids) > self.max_seen_event_ids:
            excess = sorted(self.last_seen_event_ids)[: len(self.last_seen_event_ids) - self.max_seen_event_ids]
            for event_id in excess:
                self.last_seen_event_ids.discard(event_id)
        self._prune_timestamps(now_utc)
        if events_from_source:
            if scoped_sym:
                if not hasattr(self, "_last_run_by_symbol"):
                    self._last_run_by_symbol = {}
                self._last_run_by_symbol[scoped_sym] = now_utc
            else:
                self.last_run = now_utc
        return result

    def __call__(
        self,
        *,
        symbol: object = None,
        target: object = None,
        allocation: object = None,
        breakdown: object = None,
        now: datetime | None = None,
        current_weight: float = 0.0,
        desired_delta_weight: float = 0.0,
        events: Sequence[object] | None = None,
        positions: object = None,
        candidate_edges: Mapping[str, tuple[float, float]] | None = None,
        regime_flips: AbstractSet[str] = (),
        stop_breaches: AbstractSet[str] = (),
        manual_triggers: Sequence[Trigger] = (),
    ) -> TriggerCollectionResult:
        return self.collect_triggers(
            symbol=symbol,
            target=target,
            allocation=allocation,
            breakdown=breakdown,
            now=now,
            current_weight=current_weight,
            desired_delta_weight=desired_delta_weight,
            events=events,
            positions=positions,
            candidate_edges=candidate_edges,
            regime_flips=regime_flips,
            stop_breaches=stop_breaches,
            manual_triggers=manual_triggers,
        )

__all__ = [
    "TRIGGER_VERSION",
    "Trigger",
    "TriggerCollectionResult",
    "TriggerController",
    "TriggerReason",
    "collect_triggers",
    "_gate_passed",
    "_stamp_passed",
]
