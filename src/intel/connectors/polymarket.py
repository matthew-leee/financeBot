"""Polymarket CLOB historical backfill (SPEC-W3-07, FBOT-04(e)).

Read-only history only: every outbound URL is validated against a strict
HTTPS allow-list before the injected transport is called, and no order or
trading endpoint is ever reachable.  ``prices-history`` points are validated
to probabilities in ``[0.0, 1.0]`` (booleans, NaN/Inf, out-of-range and
non-numeric values rejected and counted), bucket-close availability is
enforced (a candle is never available before its bucket closes), and the
backfill is deterministic, resumable and rate-limited.

Trust boundary (D-029/D-030): validation is strict at the external
payload/URL boundary and fails closed; in-process Python callers are
trusted.  When ``retrieved_at`` is not supplied each event records
``retrieved_at == available_at`` so a re-run produces identical events
that :class:`IntelStore` accepts idempotently.

Shared contract types (:class:`MarketPricePoint`,
:class:`BackfillCoverage`, :class:`BackfillResult`) live here and are
re-exported by the Kalshi connector so both venues share identical types.

Coverage grid (documented, tested): the expected grid is anchored at
``start`` with step ``bucket_minutes`` over ``[start, end)``::

    grid = [start + k * bucket  for k in 0, 1, ... while grid < end]

``event_time`` is the raw bucket timestamp as UTC (no flooring); in
practice the API returns already-bucketed timestamps aligned to this
grid.  ``stored_buckets`` counts grid timestamps whose deterministic
revision was fetched or supplied via ``existing_revision_ids``;
off-grid points are emitted as events but do not affect coverage.
"""

from __future__ import annotations

import hashlib
import json
import math
import numbers
import re
import time
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlparse

import config

from ..models import (
    IntelEvent,
    IntelValidationError,
    compute_content_hash,
    compute_event_id,
    ensure_utc,
    freeze_json,
)
from ..ontology import ONTOLOGY_VERSION

POLYMARKET_CONNECTOR_VERSION = "1.0.0"

#: The 4-gate filter (SPEC-W3-09) re-stamps events before they are actionable.
PENDING_FILTER_VERSION = "4g-pending"

POLYMARKET_HOST = "clob.polymarket.com"
POLYMARKET_BASE_URL = "https://clob.polymarket.com"
POLYMARKET_PRICES_HISTORY_PATH = "/prices-history"
POLYMARKET_PRICES_HISTORY_URL = (
    "https://clob.polymarket.com/prices-history"
)
POLYMARKET_MARKETS_PATH = "/markets"

#: Path segments that name order/trading endpoints and are never allowed,
#: even as a prefix segment of a longer path.
_FORBIDDEN_SEGMENTS = frozenset({"order", "orders", "cancel", "trade"})

_MARKETS_PATH_RE = re.compile(r"^/markets/[^/]+$")

_UTC = timezone.utc


@dataclass(frozen=True)
class MarketPricePoint:
    """One bucketed probability observation (venue-agnostic, SPEC-W3-07)."""

    market_id: str
    event_time: datetime
    probability: float
    bid: float | None
    ask: float | None
    volume: float | None
    available_at: datetime
    revision_id: str


@dataclass(frozen=True)
class BackfillCoverage:
    """Per-market bucket coverage over the documented ``[start, end)`` grid."""

    market_id: str
    expected_buckets: int
    stored_buckets: int
    missing_timestamps: tuple[datetime, ...]


@dataclass(frozen=True)
class BackfillResult:
    """One backfill attempt: points/events plus non-fatal diagnostics."""

    points: tuple[MarketPricePoint, ...] = ()
    events: tuple[IntelEvent, ...] = ()
    rejected_count: int = 0
    coverage: BackfillCoverage | None = None
    errors: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Validation helpers (external boundary: identifiers, URLs, probabilities)
# ---------------------------------------------------------------------------


def _validate_identifier(value: Any, field_name: str) -> str:
    """Return ``value`` as a safe URL path/query identifier or fail closed.

    Rejects path traversal and query injection (``..``, ``/``, ``?``,
    ``#``, whitespace, backslash, percent-encoding marker, control
    characters) and non-strings/empties.  Hyphen, underscore and a single
    dot are allowed (venue tickers need them).
    """
    if not isinstance(value, str):
        raise IntelValidationError(
            f"{field_name} must be a string, got {type(value).__name__}"
        )
    if not value or value != value.strip():
        raise IntelValidationError(
            f"{field_name} must be a non-empty string without surrounding "
            "whitespace"
        )
    if any(ch.isspace() for ch in value):
        raise IntelValidationError(
            f"{field_name} must not contain whitespace"
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise IntelValidationError(
            f"{field_name} must not contain control characters"
        )
    if (
        ".." in value
        or "/" in value
        or "\\" in value
        or "?" in value
        or "#" in value
        or "%" in value
    ):
        raise IntelValidationError(
            f"{field_name} contains forbidden path traversal or query "
            f"injection characters: {value!r}"
        )
    return value


def _validate_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise IntelValidationError(
            f"{field_name} must be a positive integer, got {value!r}"
        )
    return value


def _validate_probability(value: Any, context: str = "probability") -> float:
    """Return ``value`` as a float in ``[0.0, 1.0]`` or fail closed.

    Booleans, strings, non-real numbers, NaN/Inf and out-of-range values
    are rejected.  Values are never rescaled (never divided by 100).
    """
    if isinstance(value, bool):
        raise IntelValidationError(f"{context} must be a number, got bool")
    if isinstance(value, str):
        raise IntelValidationError(f"{context} must be a number, got string")
    if not isinstance(value, numbers.Real):
        raise IntelValidationError(
            f"{context} must be a number, got {type(value).__name__}"
        )
    number = float(value)
    if not math.isfinite(number):
        raise IntelValidationError(f"{context} must be finite, got {value!r}")
    if not 0.0 <= number <= 1.0:
        raise IntelValidationError(
            f"{context} must be between 0.0 and 1.0 inclusive, got {value!r}"
        )
    return number


def _contains_forbidden_segment(path: str) -> bool:
    return any(
        segment.lower() in _FORBIDDEN_SEGMENTS
        for segment in path.split("/")
    )


def _validate_outbound_url(url: str) -> str:
    """Validate an outbound URL against the read-only allow-list (I5).

    Only HTTPS on ``clob.polymarket.com`` with path ``/prices-history`` or
    ``/markets/{token}`` (or ``/markets``) is allowed.  Order/trading
    segments, traversal, credentials, ports and fragments are rejected.
    """
    if not isinstance(url, str) or not url:
        raise IntelValidationError("outbound URL must be a non-empty string")
    try:
        parsed = urlparse(url)
        port = parsed.port  # raises ValueError on malformed/out-of-range port
        hostname = parsed.hostname
    except ValueError as exc:
        raise IntelValidationError(
            f"invalid outbound URL {url!r}: {exc}"
        ) from exc
    if parsed.scheme.lower() != "https":
        raise IntelValidationError(
            f"outbound URL must use https: {url!r}"
        )
    if hostname is None or hostname.lower() != POLYMARKET_HOST:
        raise IntelValidationError(
            f"outbound URL host must be {POLYMARKET_HOST!r}: {url!r}"
        )
    if (
        parsed.username is not None
        or parsed.password is not None
        or port is not None
    ):
        raise IntelValidationError(
            f"outbound URL must not carry credentials or a port: {url!r}"
        )
    if parsed.fragment:
        raise IntelValidationError(
            f"outbound URL must not carry a fragment: {url!r}"
        )
    path = parsed.path or ""
    lowered = path.lower()
    if ".." in path or "%2e" in lowered or "\\" in path or "//" in path:
        raise IntelValidationError(
            f"outbound URL path contains traversal sequences: {path!r}"
        )
    if _contains_forbidden_segment(path):
        raise IntelValidationError(
            f"outbound URL path is a forbidden order/trading endpoint: "
            f"{path!r}"
        )
    if path == POLYMARKET_PRICES_HISTORY_PATH or path == POLYMARKET_MARKETS_PATH:
        return url
    if _MARKETS_PATH_RE.fullmatch(path):
        segment = path[len(POLYMARKET_MARKETS_PATH) + 1 :]
        try:
            _validate_identifier(segment, "token_id")
        except IntelValidationError as exc:
            raise IntelValidationError(
                f"invalid market metadata path segment: {exc}"
            ) from exc
        return url
    raise IntelValidationError(
        f"outbound URL path is not in the read-only allow-list: {path!r}"
    )


#: Public alias for tests/reviewers that need to assert the allow-list.
validate_outbound_url = _validate_outbound_url


def _parse_timestamp_value(value: Any) -> datetime:
    """Parse an epoch-seconds number, ISO-8601 aware string or datetime.

    Naive ISO strings are rejected (fail closed, never assumed UTC).
    Returns an aware UTC datetime.  Raises ValueError on any bad value.
    """
    if isinstance(value, bool):
        raise ValueError("timestamp must not be a bool")
    if isinstance(value, datetime):
        base = value
        if base.tzinfo is None or base.utcoffset() is None:
            raise ValueError("timestamp datetime must be timezone-aware")
        return base.astimezone(_UTC)
    if isinstance(value, numbers.Real):
        epoch = float(value)
        if not math.isfinite(epoch):
            raise ValueError(f"timestamp must be finite, got {value!r}")
        try:
            return datetime.fromtimestamp(epoch, tz=_UTC)
        except (OverflowError, ValueError, OSError) as exc:
            raise ValueError(f"epoch timestamp out of range: {value!r}") from exc
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("timestamp string is empty")
        iso = stripped[:-1] + "+00:00" if stripped.endswith("Z") else stripped
        try:
            parsed = datetime.fromisoformat(iso)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValueError("ISO timestamp must carry a timezone")
            try:
                return parsed.astimezone(_UTC)
            except (OverflowError, ValueError, OSError) as exc:
                raise ValueError(
                    f"ISO timestamp out of range: {value!r}"
                ) from exc
        # Fall back to a numeric epoch string.
        try:
            epoch = float(stripped)
        except ValueError as exc:
            raise ValueError(
                f"unparseable timestamp: {value!r}"
            ) from exc
        if not math.isfinite(epoch):
            raise ValueError(f"timestamp must be finite, got {value!r}")
        try:
            return datetime.fromtimestamp(epoch, tz=_UTC)
        except (OverflowError, ValueError, OSError) as exc:
            raise ValueError(f"epoch timestamp out of range: {value!r}") from exc
    raise ValueError(
        f"timestamp must be a number, ISO string or datetime, got "
        f"{type(value).__name__}"
    )


def _revision_id(
    source: str, market_id: str, event_time: datetime, bucket_minutes: int
) -> str:
    """Deterministic revision per ``(source, market_id, event_time, bucket)``."""
    material = (
        f"{source}|{market_id}|"
        f"{event_time.astimezone(_UTC).isoformat(timespec='microseconds')}|"
        f"bucket_minutes={bucket_minutes}|v={POLYMARKET_CONNECTOR_VERSION}"
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _build_grid(
    start: datetime, end: datetime, bucket: timedelta
) -> tuple[datetime, ...]:
    """Start-anchored grid: ``start + k*bucket`` while ``< end``."""
    if start >= end:
        return ()
    grid: list[datetime] = []
    current = start
    while current < end:
        grid.append(current)
        try:
            current = current + bucket
        except OverflowError:
            break
    return tuple(grid)


def _validate_chunk_hours(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise IntelValidationError(
            f"chunk_hours must be a positive number or None, got {value!r}"
        )
    hours = float(value)
    if not math.isfinite(hours) or hours <= 0.0:
        raise IntelValidationError(
            f"chunk_hours must be a positive finite number, got {value!r}"
        )
    return hours


def _validate_max_buckets(value: Any) -> int | None:
    if value is None:
        return None
    return _validate_positive_int(value, "max_buckets_per_request")


def _plan_chunks(
    grid: tuple[datetime, ...],
    bucket: timedelta,
    *,
    start: datetime,
    end: datetime,
    chunk_hours: float | None,
    max_buckets_per_request: int | None,
) -> tuple[tuple[datetime, datetime], ...]:
    """Split the grid into contiguous, bucket-aligned request windows."""
    if not grid:
        return ()
    candidates: list[int] = []
    if max_buckets_per_request is not None:
        candidates.append(max_buckets_per_request)
    if chunk_hours is not None:
        per_chunk = timedelta(hours=chunk_hours)
        # Round down to whole buckets, at least one bucket per request.
        count = int(per_chunk // bucket) if bucket > timedelta(0) else 1
        candidates.append(max(1, count))
    if not candidates:
        return ((start, end),)
    size = min(candidates)
    if size >= len(grid):
        return ((start, end),)
    chunks: list[tuple[datetime, datetime]] = []
    for index in range(0, len(grid), size):
        chunk_start = grid[index]
        following = index + size
        chunk_end = grid[following] if following < len(grid) else end
        chunks.append((chunk_start, chunk_end))
    return tuple(chunks)


def _compute_coverage(
    *,
    source: str,
    market_id: str,
    grid: tuple[datetime, ...],
    fetched_ids: Iterable[str],
    existing_ids: Iterable[str],
    bucket_minutes: int,
) -> BackfillCoverage:
    combined = set(fetched_ids) | set(existing_ids)
    missing: list[datetime] = []
    stored = 0
    for stamp in grid:
        if _revision_id(source, market_id, stamp, bucket_minutes) in combined:
            stored += 1
        else:
            missing.append(stamp)
    return BackfillCoverage(
        market_id=market_id,
        expected_buckets=len(grid),
        stored_buckets=stored,
        missing_timestamps=tuple(sorted(missing)),
    )


def _normalize_existing(value: Any) -> frozenset[str]:
    if value is None:
        return frozenset()
    if isinstance(value, (str, bytes)):
        raise IntelValidationError(
            "existing_revision_ids must be an iterable of strings, not a "
            "single string"
        )
    try:
        items = tuple(value)
    except TypeError as exc:
        raise IntelValidationError(
            "existing_revision_ids must be an iterable of strings"
        ) from exc
    for item in items:
        if not isinstance(item, str) or not item:
            raise IntelValidationError(
                "existing_revision_ids must contain only non-empty strings"
            )
    return frozenset(items)


def _default_delay() -> float:
    try:
        value = float(getattr(config, "API_CALL_DELAY_SECONDS", 1.0))
    except (TypeError, ValueError, OverflowError):
        return 1.0
    return value if math.isfinite(value) and value >= 0.0 else 1.0


def _validate_delay(value: Any) -> float:
    if value is None:
        return _default_delay()
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise IntelValidationError(
            f"delay must be a non-negative finite number or None, got "
            f"{value!r}"
        )
    delay = float(value)
    if not math.isfinite(delay) or delay < 0.0:
        raise IntelValidationError(
            f"delay must be a non-negative finite number, got {value!r}"
        )
    return delay


def _jsonable_metadata_value(value: Any) -> Any:
    """Recursively normalize datetimes/dates for JSON-safe persistence."""
    if isinstance(value, datetime):
        aware = value
        if aware.tzinfo is None or aware.utcoffset() is None:
            raise IntelValidationError(
                "market_metadata datetime values must be timezone-aware"
            )
        return aware.astimezone(_UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise IntelValidationError(
                    "market_metadata keys must be strings"
                )
            out[key] = _jsonable_metadata_value(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_jsonable_metadata_value(item) for item in value]
    return value


def _json_safe_metadata(value: Any) -> dict[str, Any]:
    """Validate and copy caller-supplied market metadata (fail closed)."""
    if not isinstance(value, Mapping):
        raise IntelValidationError("market_metadata must be a mapping or None")
    converted = _jsonable_metadata_value(value)
    if not isinstance(converted, dict):
        raise IntelValidationError("market_metadata must be a mapping or None")
    try:
        freeze_json(converted)
    except IntelValidationError as exc:
        raise IntelValidationError(
            f"market_metadata is not JSON-safe: {exc}"
        ) from exc
    return converted


def _default_http_get(url: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "financeBot/1.0 (read-only)",
            "Accept": "application/json",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=30) as response:  # noqa: S310
        return response.read()


def _coerce_payload(raw: Any) -> Any:
    if isinstance(raw, (bytes, bytearray)):
        return json.loads(bytes(raw).decode("utf-8"))
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _build_event(
    *,
    source: str,
    source_version: str,
    market_id: str,
    point: MarketPricePoint,
    bucket_minutes: int,
    price_basis: str,
    retrieved_at: datetime | None,
    market_metadata: Mapping[str, Any] | None,
    extra_raw: Mapping[str, Any] | None = None,
) -> IntelEvent:
    """Build one deterministic IntelEvent for a validated point."""
    raw: dict[str, Any] = {
        "macro": True,
        "natural_key": point.revision_id,
        "market_id": market_id,
        "probability": point.probability,
        "price_basis": price_basis,
        "bid": point.bid,
        "ask": point.ask,
        "volume": point.volume,
        "bucket_minutes": bucket_minutes,
    }
    if extra_raw:
        raw.update(dict(extra_raw))
    if market_metadata is not None:
        raw["market_metadata"] = dict(market_metadata)
    title = (
        f"{source} probability {point.probability:.6f} for {market_id} "
        f"at {point.event_time.isoformat()}"
    )
    body = (
        f"{source} bucket starting {point.event_time.isoformat()} "
        f"available at {point.available_at.isoformat()} "
        f"(bucket {bucket_minutes}m, price basis {price_basis}, "
        f"probability {point.probability:.6f})."
    )
    effective_retrieved = (
        point.available_at if retrieved_at is None else retrieved_at
    )
    return IntelEvent(
        event_id=compute_event_id(source, point.revision_id, point.available_at),
        source=source,
        source_version=source_version,
        event_time=point.event_time,
        available_at=point.available_at,
        retrieved_at=effective_retrieved,
        entity_ids=(),
        title=title,
        body=body,
        url=None,
        content_hash=compute_content_hash(raw),
        revision_id=point.revision_id,
        raw=raw,
        ontology_version=ONTOLOGY_VERSION,
        filter_version=PENDING_FILTER_VERSION,
    )


def _build_prices_history_url(
    token_id: str, start: datetime, end: datetime, fidelity_minutes: int
) -> str:
    params = {
        "market": token_id,
        "startTs": str(int(start.timestamp())),
        "endTs": str(int(end.timestamp())),
        "fidelity": str(fidelity_minutes),
    }
    return (
        f"{POLYMARKET_BASE_URL}{POLYMARKET_PRICES_HISTORY_PATH}?"
        f"{urlencode(params)}"
    )


def build_market_metadata_url(token_id: str) -> str:
    """Read-only market metadata URL (allow-listed, validated)."""
    token = _validate_identifier(token_id, "token_id")
    url = f"{POLYMARKET_BASE_URL}/markets/{token}"
    _validate_outbound_url(url)
    return url


def _extract_history_list(payload: Any) -> tuple[list[Any] | None, str | None]:
    if isinstance(payload, list):
        return payload, None
    if isinstance(payload, Mapping):
        for key in ("history", "prices", "data", "points"):
            if key in payload:
                value = payload[key]
                if isinstance(value, list):
                    return value, None
                return None, (
                    f"polymarket response '{key}' is not a list"
                )
        return None, "polymarket response is missing 'history' list"
    return None, "polymarket response is not a JSON object or list"


def _extract_payload_metadata(payload: Any) -> dict[str, Any] | None:
    """Return a JSON-safe market metadata mapping from a payload, if any."""
    if not isinstance(payload, Mapping):
        return None
    for key in ("market", "market_metadata", "metadata"):
        candidate = payload.get(key)
        if isinstance(candidate, Mapping):
            converted = _jsonable_metadata_value(candidate)
            if isinstance(converted, dict):
                try:
                    freeze_json(converted)
                except IntelValidationError:
                    return None
                return converted
    return None


def fetch_prices_history(
    *,
    token_id: str,
    start: datetime,
    end: datetime,
    fidelity_minutes: int = 60,
    http_get: Callable[[str], Any] | None = None,
    sleeper: Callable[[float], None] | None = None,
    delay: float | None = None,
    retrieved_at: datetime | None = None,
    existing_revision_ids: Iterable[str] | None = None,
    chunk_hours: float | int | None = None,
    max_buckets_per_request: int | None = None,
    market_metadata: Mapping[str, Any] | None = None,
) -> BackfillResult:
    """Backfill Polymarket CLOB ``prices-history`` into PIT events.

    ``http_get(url)`` and ``sleeper(seconds)`` are injected (tests never
    touch the network).  Feed/network/JSON failures degrade into
    ``errors``; invalid caller arguments (naive timestamps, ``start``
    after ``end``, non-positive fidelity, traversal identifiers,
    disallowed URL paths) raise :class:`IntelValidationError`.
    """
    token = _validate_identifier(token_id, "token_id")
    start_utc = ensure_utc(start, "start")
    end_utc = ensure_utc(end, "end")
    if start_utc > end_utc:
        raise IntelValidationError("start must be on or before end")
    fidelity = _validate_positive_int(fidelity_minutes, "fidelity_minutes")
    bucket = timedelta(minutes=fidelity)
    retrieved_utc = (
        None
        if retrieved_at is None
        else ensure_utc(retrieved_at, "retrieved_at")
    )
    effective_delay = _validate_delay(delay)
    existing_ids = _normalize_existing(existing_revision_ids)
    chunk_hours_val = _validate_chunk_hours(chunk_hours)
    max_buckets_val = _validate_max_buckets(max_buckets_per_request)
    caller_metadata = (
        None if market_metadata is None else _json_safe_metadata(market_metadata)
    )

    grid = _build_grid(start_utc, end_utc, bucket)
    chunks = _plan_chunks(
        grid,
        bucket,
        start=start_utc,
        end=end_utc,
        chunk_hours=chunk_hours_val,
        max_buckets_per_request=max_buckets_val,
    )
    sleep_fn = time.sleep if sleeper is None else sleeper
    get_fn = _default_http_get if http_get is None else http_get

    errors: list[str] = []
    rejected_count = 0
    parsed: list[tuple[datetime, float, datetime, str]] = []
    payload_metadata: dict[str, Any] | None = None

    for index, (chunk_start, chunk_end) in enumerate(chunks):
        if index > 0:
            sleep_fn(effective_delay)
        url = _build_prices_history_url(
            token, chunk_start, chunk_end, fidelity
        )
        _validate_outbound_url(url)
        try:
            raw_payload = get_fn(url)
        except Exception as exc:  # noqa: BLE001 - feed errors are non-fatal
            errors.append(
                f"polymarket fetch failed for chunk {index} "
                f"[{chunk_start.isoformat()}, {chunk_end.isoformat()}): {exc}"
            )
            continue
        try:
            payload = _coerce_payload(raw_payload)
        except Exception as exc:  # noqa: BLE001 - bad JSON is non-fatal
            errors.append(
                f"polymarket response is not valid JSON for chunk {index}: "
                f"{exc}"
            )
            continue
        if payload_metadata is None:
            extracted = _extract_payload_metadata(payload)
            if extracted is not None:
                payload_metadata = extracted
        history, schema_error = _extract_history_list(payload)
        if schema_error is not None:
            errors.append(schema_error)
            continue
        assert history is not None
        for position, item in enumerate(history):
            if not isinstance(item, Mapping):
                rejected_count += 1
                errors.append(
                    f"polymarket point {position} is not a JSON object"
                )
                continue
            if "t" not in item or "p" not in item:
                rejected_count += 1
                errors.append(
                    f"polymarket point {position} is missing 't' or 'p'"
                )
                continue
            try:
                event_time = _parse_timestamp_value(item["t"])
            except (ValueError, OverflowError, OSError) as exc:
                rejected_count += 1
                errors.append(
                    f"polymarket point {position} bad t: {exc}"
                )
                continue
            if not (start_utc <= event_time < end_utc):
                continue
            try:
                probability = _validate_probability(item["p"], "p")
            except IntelValidationError as exc:
                rejected_count += 1
                errors.append(
                    f"polymarket point {position} invalid p: {exc}"
                )
                continue
            explicit_close: datetime | None = None
            for key in ("close_ts", "end_ts", "available_at", "close_time"):
                if key in item and item[key] is not None:
                    try:
                        explicit_close = _parse_timestamp_value(item[key])
                    except (ValueError, OverflowError, OSError) as exc:
                        errors.append(
                            f"polymarket point {position} bad {key} "
                            f"ignored: {exc}"
                        )
                        explicit_close = None
                    break
            try:
                bucket_close = event_time + bucket
            except OverflowError as exc:
                rejected_count += 1
                errors.append(
                    f"polymarket point {position} bucket close overflows: "
                    f"{exc}"
                )
                continue
            available_at = (
                bucket_close
                if explicit_close is None
                else max(bucket_close, explicit_close)
            )
            revision = _revision_id(
                "polymarket", token, event_time, fidelity
            )
            parsed.append((event_time, probability, available_at, revision))

    effective_metadata = (
        caller_metadata if caller_metadata is not None else payload_metadata
    )
    extra_raw: dict[str, Any] = {"token_id": token}

    parsed.sort(key=lambda row: (row[0], row[3]))
    points: list[MarketPricePoint] = []
    events: list[IntelEvent] = []
    seen: set[str] = set()
    fetched_ids: list[str] = []
    for event_time, probability, available_at, revision in parsed:
        if revision in seen:
            continue
        seen.add(revision)
        fetched_ids.append(revision)
        if revision in existing_ids:
            continue
        point = MarketPricePoint(
            market_id=token,
            event_time=event_time,
            probability=probability,
            bid=None,
            ask=None,
            volume=None,
            available_at=available_at,
            revision_id=revision,
        )
        try:
            event = _build_event(
                source="polymarket",
                source_version=POLYMARKET_CONNECTOR_VERSION,
                market_id=token,
                point=point,
                bucket_minutes=fidelity,
                price_basis="last",
                retrieved_at=retrieved_utc,
                market_metadata=effective_metadata,
                extra_raw=extra_raw,
            )
        except (TypeError, ValueError, OverflowError) as exc:
            rejected_count += 1
            errors.append(
                f"polymarket event build failed at "
                f"{event_time.isoformat()}: {exc}"
            )
            continue
        points.append(point)
        events.append(event)

    coverage = _compute_coverage(
        source="polymarket",
        market_id=token,
        grid=grid,
        fetched_ids=fetched_ids,
        existing_ids=frozenset(existing_ids),
        bucket_minutes=fidelity,
    )
    return BackfillResult(
        points=tuple(points),
        events=tuple(events),
        rejected_count=rejected_count,
        coverage=coverage,
        errors=tuple(errors),
    )


__all__ = [
    "PENDING_FILTER_VERSION",
    "POLYMARKET_BASE_URL",
    "POLYMARKET_CONNECTOR_VERSION",
    "POLYMARKET_HOST",
    "POLYMARKET_MARKETS_PATH",
    "POLYMARKET_PRICES_HISTORY_PATH",
    "POLYMARKET_PRICES_HISTORY_URL",
    "BackfillCoverage",
    "BackfillResult",
    "MarketPricePoint",
    "build_market_metadata_url",
    "fetch_prices_history",
    "validate_outbound_url",
]
