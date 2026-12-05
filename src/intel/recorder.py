"""Append-only, hash-linked live order-book snapshot recorder (SPEC-W3-08).

The recorder persists :class:`BookSnapshot` values as canonical JSONL and can
answer point-in-time depth questions against the snapshots it has seen.  Three
constraints shape the implementation:

* **Append-only + tamper evident.**  Every line carries ``prev_hash`` and
  ``entry_hash = sha256(canonical_json(entry without entry_hash))``.  Segments
  rotate on size and each rotated segment starts with a header whose
  ``prev_hash`` is the exact tail hash of the previous segment, so the chain
  spans files (I1/I5).  :meth:`SnapshotRecorder.verify_chain` re-reads every
  segment and raises :class:`RecorderIntegrityError` on malformed JSON, a bad
  entry hash, a broken ``prev_hash`` link, a missing/reordered line, a bad
  segment header, or a deserialized book that no longer satisfies the model
  (crossed / unordered / non-positive levels).
* **Never kill the trading loop.**  :meth:`SnapshotRecorder.record` catches
  disk/I/O failures, retries a bounded FIFO buffer on later calls, and only
  drops (with a counter + alert) when that buffer is full (I4).  A failed
  append never advances the chain tail, so recovery cannot fork the hash chain.
* **Loader-boundary trust (D-029/D-030).**  JSON read from disk is untrusted
  and is validated strictly by reconstruction of :class:`BookSnapshot`; an
  in-process caller that constructs a valid snapshot is trusted, so there is
  no ``dataclasses.replace`` DRM, ``ContextVar`` capability mint or
  ``weakref`` registry here.

The recorder is single-writer (one live trading process per path).  Reopening
an existing path verifies the on-disk chain before appending; a corrupt chain
fails closed instead of being silently extended.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import numbers
import os
import re
import threading
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from .models import IntelValidationError, canonical_json, ensure_utc

logger = logging.getLogger(__name__)

#: Venues allowed to produce recorded books (SPEC-W3-08 contract).
VALID_VENUES = frozenset({"polymarket", "kalshi", "hyperliquid"})

#: A negative skew (exchange timestamp in the future) is always flagged; a
#: positive skew is flagged only when it exceeds this many seconds (I3).
CLOCK_SKEW_THRESHOLD_SECONDS = 5.0

#: ``prev_hash`` of the first entry in segment 0.
GENESIS_PREV_HASH = "0" * 64

#: Decimal precision used by the depth walk.  Float-derived Decimals carry at
#: most 17 significant digits, so a product needs at most 34; 60 leaves ample
#: headroom for sums and divisions while keeping the walk exact.
_DEPTH_DECIMAL_PRECISION = 60

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


class InsufficientDepth(ValueError):
    """The requested notional cannot be filled from the visible book.

    Raised instead of extrapolating the last visible level (I2).
    """


class RecorderIntegrityError(ValueError):
    """An on-disk recorder artifact failed hash-chain or book validation."""


@dataclass(frozen=True)
class BookSnapshot:
    """One immutable order-book observation.

    Timestamps are stored as the exact instant supplied by the caller,
    normalized to UTC.  They are never clamped to each other or to "now": a
    future ``exchange_ts`` is a fact the skew flag reports, not a value the
    recorder is allowed to repair.
    """

    venue: str
    market_id: str
    exchange_ts: datetime | None
    received_at: datetime
    bids: tuple[tuple[float, float], ...]
    asks: tuple[tuple[float, float], ...]
    checksum: str
    raw_hash: str

    def __post_init__(self) -> None:
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise IntelValidationError("venue must be a non-empty string")
        if self.venue not in VALID_VENUES:
            raise IntelValidationError(
                f"venue must be one of {sorted(VALID_VENUES)}, "
                f"got {self.venue!r}"
            )
        for field_name in ("market_id", "checksum", "raw_hash"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise IntelValidationError(
                    f"{field_name} must be a non-empty string"
                )

        received_at = ensure_utc(self.received_at, "received_at")
        exchange_ts = (
            None
            if self.exchange_ts is None
            else ensure_utc(self.exchange_ts, "exchange_ts")
        )
        object.__setattr__(self, "received_at", received_at)
        object.__setattr__(self, "exchange_ts", exchange_ts)

        bids = _coerce_levels(self.bids, "bids")
        asks = _coerce_levels(self.asks, "asks")
        _validate_level_ordering(bids, "bids", descending=True)
        _validate_level_ordering(asks, "asks", descending=False)
        if bids and asks and not bids[0][0] < asks[0][0]:
            raise IntelValidationError(
                "crossed book: best bid "
                f"{bids[0][0]!r} must be strictly below best ask "
                f"{asks[0][0]!r}"
            )
        object.__setattr__(self, "bids", bids)
        object.__setattr__(self, "asks", asks)


@dataclass(frozen=True)
class DepthQuote:
    """Result of a notional depth walk (used again by Wave 6 cost math)."""

    vwap: float
    levels_consumed: int
    worst_price: float
    filled: float

    def __post_init__(self) -> None:
        for field_name in ("vwap", "worst_price", "filled"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, numbers.Real):
                raise IntelValidationError(f"{field_name} must be a number")
            number = float(value)
            if not math.isfinite(number) or number <= 0.0:
                raise IntelValidationError(
                    f"{field_name} must be finite and greater than zero"
                )
            object.__setattr__(self, field_name, number)
        if (
            isinstance(self.levels_consumed, bool)
            or not isinstance(self.levels_consumed, int)
            or self.levels_consumed < 1
        ):
            raise IntelValidationError(
                "levels_consumed must be a positive integer"
            )


def _coerce_levels(
    value: Iterable[tuple[float, float]], field_name: str
) -> tuple[tuple[float, float], ...]:
    """Validate and freeze ``(price, size)`` levels, rejecting bad numbers."""

    if isinstance(value, (str, bytes)):
        raise IntelValidationError(f"{field_name} must be an iterable of pairs")
    try:
        raw_levels = tuple(value)
    except TypeError as exc:
        raise IntelValidationError(
            f"{field_name} must be an iterable of pairs"
        ) from exc

    levels: list[tuple[float, float]] = []
    for index, level in enumerate(raw_levels):
        if isinstance(level, (str, bytes)):
            raise IntelValidationError(
                f"{field_name}[{index}] must be a (price, size) pair"
            )
        try:
            pair = tuple(level)
        except TypeError as exc:
            raise IntelValidationError(
                f"{field_name}[{index}] must be a (price, size) pair"
            ) from exc
        if len(pair) != 2:
            raise IntelValidationError(
                f"{field_name}[{index}] must contain exactly price and size"
            )
        price, size = pair
        for label, number in (("price", price), ("size", size)):
            if isinstance(number, bool) or not isinstance(number, numbers.Real):
                raise IntelValidationError(
                    f"{field_name}[{index}] {label} must be a number"
                )
            normalized = float(number)
            if not math.isfinite(normalized):
                raise IntelValidationError(
                    f"{field_name}[{index}] {label} must be finite"
                )
            if normalized <= 0.0:
                raise IntelValidationError(
                    f"{field_name}[{index}] {label} must be greater than zero"
                )
        levels.append((float(price), float(size)))
    return tuple(levels)


def _validate_level_ordering(
    levels: tuple[tuple[float, float], ...],
    field_name: str,
    *,
    descending: bool,
) -> None:
    for index in range(len(levels) - 1):
        current = levels[index][0]
        following = levels[index + 1][0]
        ordered = current > following if descending else current < following
        if not ordered:
            direction = "descending" if descending else "ascending"
            raise IntelValidationError(
                f"{field_name} prices must be strictly {direction}: "
                f"index {index} has {current!r} then {following!r}"
            )


def _validate_book(
    bids: tuple[tuple[float, float], ...],
    asks: tuple[tuple[float, float], ...],
) -> None:
    """Re-validate both sides and the uncrossed constraint (I2)."""

    bids = _coerce_levels(bids, "bids")
    asks = _coerce_levels(asks, "asks")
    _validate_level_ordering(bids, "bids", descending=True)
    _validate_level_ordering(asks, "asks", descending=False)
    if bids and asks and not bids[0][0] < asks[0][0]:
        raise IntelValidationError(
            "crossed book: best bid must be strictly below best ask"
        )


def _clock_skew(snapshot: BookSnapshot) -> tuple[float | None, bool]:
    """Return ``(seconds, flagged)`` for a snapshot's timestamps (I3)."""

    if snapshot.exchange_ts is None:
        return None, False
    seconds = (snapshot.received_at - snapshot.exchange_ts).total_seconds()
    flagged = (
        snapshot.received_at < snapshot.exchange_ts
        or abs(seconds) > CLOCK_SKEW_THRESHOLD_SECONDS
    )
    return seconds, flagged


def _validate_side(side: str) -> str:
    if not isinstance(side, str) or side not in {"buy", "sell"}:
        raise ValueError("side must be 'buy' or 'sell'")
    return side


def _validate_notional(notional: float) -> float:
    if isinstance(notional, bool) or not isinstance(notional, numbers.Real):
        raise ValueError("notional must be a finite number")
    number = float(notional)
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError("notional must be finite and greater than zero")
    return number


def _decimal(value: float) -> Decimal:
    """Exact decimal for the float's *printed* value (not its binary noise)."""

    return Decimal(str(value))


def _float_book_notional(levels: tuple[tuple[float, float], ...]) -> float:
    """Reproduce the ordinary ``sum(price * size)`` a caller would compute."""

    total = 0.0
    for price, size in levels:
        total += price * size
    return total


def _is_float_boundary_fill(
    notional: float,
    levels: tuple[tuple[float, float], ...],
    remainder: Decimal,
) -> bool:
    """Detect the harmless decimal/float disagreement at an exact boundary.

    A caller who asks for ``sum(price * size)`` gets a float whose binary
    rounding can sit a few ULPs above the exact decimal sum of the book.  That
    is not missing depth, so the sub-ULP remainder is attributed to the last
    visible level.  A genuinely larger request never matches the float sum and
    still raises :class:`InsufficientDepth`.
    """

    float_total = _float_book_notional(levels)
    if notional != float_total and notional != math.fsum(
        price * size for price, size in levels
    ):
        return False
    tolerance = Decimal(
        str(math.ulp(float_total) * (len(levels) + 2))
    )
    return remainder <= tolerance


def walk_book_depth(
    snapshot: BookSnapshot, side: str, notional: float
) -> DepthQuote:
    """Walk ``snapshot`` for ``notional`` and return the exact share VWAP.

    ``side="buy"`` consumes asks from the best (lowest) price upward;
    ``side="sell"`` consumes bids from the best (highest) price downward.  The
    walk is Decimal-exact and refuses insufficient depth: the last level is
    never extrapolated (I2).
    """

    side = _validate_side(side)
    requested_float = _validate_notional(notional)
    levels = snapshot.asks if side == "buy" else snapshot.bids
    _validate_book(snapshot.bids, snapshot.asks)

    if not levels:
        raise InsufficientDepth(
            f"no {'asks' if side == 'buy' else 'bids'} to fill "
            f"{requested_float!r} notional for {snapshot.market_id}"
        )

    with localcontext() as context:
        context.prec = _DEPTH_DECIMAL_PRECISION
        requested = _decimal(requested_float)
        remaining = requested
        shares = Decimal(0)
        worst_price: float | None = None
        levels_consumed = 0

        for price_float, size_float in levels:
            price = _decimal(price_float)
            size = _decimal(size_float)
            level_notional = price * size
            take = min(remaining, level_notional)
            shares += take / price
            remaining -= take
            worst_price = price_float
            levels_consumed += 1
            if remaining <= 0:
                break

        if remaining > 0:
            if worst_price is None or not _is_float_boundary_fill(
                requested_float, levels, remaining
            ):
                available = sum(
                    price * size for price, size in levels
                )
                raise InsufficientDepth(
                    f"requested {requested_float!r} notional but visible "
                    f"{side} depth is only {available!r} for "
                    f"{snapshot.market_id}"
                )
            # Exact-boundary float rounding: attribute the sub-ULP remainder
            # to the worst level already touched; this is not a new level.
            shares += remaining / _decimal(worst_price)
            remaining = Decimal(0)

        vwap = requested / shares
        return DepthQuote(
            vwap=float(vwap),
            levels_consumed=levels_consumed,
            worst_price=float(worst_price),  # type: ignore[arg-type]
            filled=float(requested),
        )


# ---------------------------------------------------------------------------
# JSONL serialization helpers
# ---------------------------------------------------------------------------


def _entry_hash(payload: dict[str, Any]) -> str:
    """SHA-256 of canonical JSON of ``payload`` without ``entry_hash``."""

    body = {key: value for key, value in payload.items() if key != "entry_hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _serialize_entry(payload: dict[str, Any]) -> tuple[bytes, str]:
    """Return ``(line_bytes, entry_hash)`` with the hash embedded in the line."""

    digest = _entry_hash(payload)
    entry = dict(payload)
    entry["entry_hash"] = digest
    line = canonical_json(entry).encode("utf-8") + b"\n"
    return line, digest


def _parse_datetime(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise IntelValidationError(f"{field_name} must be an ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise IntelValidationError(
            f"{field_name} is not a valid ISO-8601 datetime"
        ) from exc
    return ensure_utc(parsed, field_name)


def _snapshot_payload(
    snapshot: BookSnapshot, prev_hash: str
) -> dict[str, Any]:
    skew_seconds, skew_flagged = _clock_skew(snapshot)
    return {
        "entry_type": "snapshot",
        "venue": snapshot.venue,
        "market_id": snapshot.market_id,
        "exchange_ts": (
            None
            if snapshot.exchange_ts is None
            else snapshot.exchange_ts.isoformat()
        ),
        "received_at": snapshot.received_at.isoformat(),
        "bids": [[price, size] for price, size in snapshot.bids],
        "asks": [[price, size] for price, size in snapshot.asks],
        "checksum": snapshot.checksum,
        "raw_hash": snapshot.raw_hash,
        "clock_skew_seconds": skew_seconds,
        "clock_skew_flagged": skew_flagged,
        "prev_hash": prev_hash,
    }


def _snapshot_from_entry(
    entry: dict[str, Any], segment_index: int, line_number: int
) -> BookSnapshot:
    """Reconstruct and fully validate a snapshot from an untrusted JSON line."""

    try:
        if "exchange_ts" not in entry:
            raise KeyError("exchange_ts")
        received_at = _parse_datetime(entry["received_at"], "received_at")
        exchange_value = entry["exchange_ts"]
        exchange_ts = (
            None
            if exchange_value is None
            else _parse_datetime(exchange_value, "exchange_ts")
        )
        snapshot = BookSnapshot(
            venue=entry["venue"],
            market_id=entry["market_id"],
            exchange_ts=exchange_ts,
            received_at=received_at,
            bids=entry["bids"],
            asks=entry["asks"],
            checksum=entry["checksum"],
            raw_hash=entry["raw_hash"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RecorderIntegrityError(
            f"segment {segment_index} line {line_number}: invalid snapshot "
            f"payload: {exc}"
        ) from exc

    if "clock_skew_seconds" not in entry or "clock_skew_flagged" not in entry:
        raise RecorderIntegrityError(
            f"segment {segment_index} line {line_number}: missing clock-skew "
            "fields"
        )
    recorded_seconds = entry["clock_skew_seconds"]
    recorded_flagged = entry["clock_skew_flagged"]
    if not isinstance(recorded_flagged, bool):
        raise RecorderIntegrityError(
            f"segment {segment_index} line {line_number}: "
            "clock_skew_flagged must be a boolean"
        )
    if recorded_seconds is not None and (
        isinstance(recorded_seconds, bool)
        or not isinstance(recorded_seconds, numbers.Real)
    ):
        raise RecorderIntegrityError(
            f"segment {segment_index} line {line_number}: "
            "clock_skew_seconds must be a number or null"
        )

    expected_seconds, expected_flagged = _clock_skew(snapshot)
    if expected_seconds is None:
        if recorded_seconds is not None or recorded_flagged is not False:
            raise RecorderIntegrityError(
                f"segment {segment_index} line {line_number}: clock-skew "
                "fields do not match the timestamps"
            )
    elif (
        recorded_seconds is None
        or not math.isclose(
            float(recorded_seconds),
            expected_seconds,
            rel_tol=1e-9,
            abs_tol=1e-9,
        )
        or recorded_flagged is not expected_flagged
    ):
        raise RecorderIntegrityError(
            f"segment {segment_index} line {line_number}: clock-skew fields "
            "do not match the timestamps"
        )
    return snapshot


@dataclass(frozen=True)
class _ChainState:
    indices: tuple[int, ...]
    snapshots: tuple[BookSnapshot, ...]
    tail_hash: str
    active_index: int
    active_size: int
    active_snapshot_count: int


class SnapshotRecorder:
    """Append-only JSONL book recorder with rotation and a bounded retry buffer.

    Counters (all read-only and scoped to this recorder instance):

    * ``recorded_count`` -- snapshots successfully appended to disk;
    * ``buffered_count`` -- snapshots waiting for a retry;
    * ``dropped_count`` -- snapshots lost because the retry buffer was full;
    * ``error_count`` -- failed write/fsync/retry attempts plus drops;
    * ``clock_skew_count`` -- snapshots whose skew flag was true.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        fsync_interval: int = 100,
        max_bytes: int = 10 * 1024 * 1024,
        max_buffer_size: int = 1000,
        on_alert: Callable[[str], None] | None = None,
    ) -> None:
        if isinstance(fsync_interval, bool) or not isinstance(
            fsync_interval, int
        ):
            raise ValueError("fsync_interval must be an integer")
        if fsync_interval < 1:
            raise ValueError("fsync_interval must be at least 1")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
            raise ValueError("max_bytes must be an integer")
        if max_bytes < 1:
            raise ValueError("max_bytes must be at least 1")
        if isinstance(max_buffer_size, bool) or not isinstance(
            max_buffer_size, int
        ):
            raise ValueError("max_buffer_size must be an integer")
        if max_buffer_size < 0:
            raise ValueError("max_buffer_size must be non-negative")
        if on_alert is not None and not callable(on_alert):
            raise TypeError("on_alert must be callable or None")
        try:
            location = Path(path)
        except TypeError as exc:
            raise TypeError("path must be a string or path-like object") from exc
        if not location.name:
            raise ValueError("path must name a file")
        if location.exists() and not location.is_file():
            raise ValueError(f"recorder path is not a file: {location}")

        self.path = location
        self.fsync_interval = fsync_interval
        self.max_bytes = max_bytes
        self.max_buffer_size = max_buffer_size
        self._on_alert = on_alert

        self._lock = threading.RLock()
        self._buffer: deque[BookSnapshot] = deque()
        self._snapshots_by_market: dict[str, list[BookSnapshot]] = {}
        self._recorded_count = 0
        self._dropped_count = 0
        self._error_count = 0
        self._clock_skew_count = 0
        self._last_persistence_error = "pending buffered snapshots"

        self._file: Any | None = None
        self._current_index = 0
        self._tail_hash = GENESIS_PREV_HASH
        self._segment_size = 0
        self._segment_snapshot_count = 0
        self._writes_since_fsync = 0
        self._needs_recovery = False
        self._closed = False

        self.path.parent.mkdir(parents=True, exist_ok=True)

        # Reopening validates the full chain before extending it (loader
        # boundary, D-029/D-030).  A corrupt artifact fails closed.
        state = self._scan_and_verify()
        self._tail_hash = state.tail_hash
        self._current_index = state.active_index
        self._segment_size = state.active_size
        self._segment_snapshot_count = state.active_snapshot_count
        for snapshot in state.snapshots:
            self._snapshots_by_market.setdefault(
                snapshot.market_id, []
            ).append(snapshot)

        if state.indices:
            self._file = open(
                self._segment_path(state.active_index), "r+b"
            )
        else:
            self._file = open(self.path, "w+b")
        self._file.seek(0, os.SEEK_END)
        self._segment_size = self._file.tell()

    # -- public counters ---------------------------------------------------

    @property
    def recorded_count(self) -> int:
        return self._recorded_count

    @property
    def dropped_count(self) -> int:
        return self._dropped_count

    @property
    def error_count(self) -> int:
        return self._error_count

    @property
    def clock_skew_count(self) -> int:
        return self._clock_skew_count

    @property
    def buffered_count(self) -> int:
        return len(self._buffer)

    # -- recording ---------------------------------------------------------

    def record(self, snap: BookSnapshot) -> bool:
        """Append ``snap``; return ``True`` only when it reached the disk.

        Disk/I/O failures are swallowed into the retry buffer (or dropped with
        an alert when that buffer is full).  A closed recorder is also handled
        non-fatally with an alert, never by raising into the trading loop.
        """

        if not isinstance(snap, BookSnapshot):
            raise TypeError("snap must be a BookSnapshot")

        with self._lock:
            if self._closed:
                self._error_count += 1
                self._alert_locked(
                    "SnapshotRecorder is closed; snapshot for "
                    f"{snap.venue}/{snap.market_id} was not persisted"
                )
                return False

            _, skew_flagged = _clock_skew(snap)
            if skew_flagged:
                self._clock_skew_count += 1

            if self._buffer:
                try:
                    drained = self._drain_locked()
                except Exception as exc:  # defensive: _drain is non-raising
                    self._error_count += 1
                    drained = False
                    self._last_persistence_error = (
                        f"{type(exc).__name__}: {exc}"
                    )
                if not drained:
                    self._buffer_or_drop_locked(
                        snap, self._last_persistence_error
                    )
                    return False

            try:
                self._append_snapshot_locked(snap)
            except Exception as exc:
                self._error_count += 1
                self._last_persistence_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "SnapshotRecorder write failed for %s/%s: %s",
                    snap.venue,
                    snap.market_id,
                    exc,
                )
                self._buffer_or_drop_locked(
                    snap, self._last_persistence_error
                )
                return False

            self._recorded_count += 1
            self._index_snapshot_locked(snap)
            return True

    # -- depth walk --------------------------------------------------------

    def depth_walk(
        self,
        market_id: str,
        side: str,
        notional: float,
        *,
        as_of: datetime | None = None,
    ) -> DepthQuote:
        """Walk the latest snapshot for ``market_id`` visible at ``as_of``.

        ``as_of`` is validated as aware UTC.  Only snapshots with
        ``received_at <= as_of`` are eligible (strict PIT: no look-ahead).
        A missing snapshot and insufficient depth both raise
        :class:`InsufficientDepth`.
        """

        if not isinstance(market_id, str) or not market_id.strip():
            raise ValueError("market_id must be a non-empty string")
        side = _validate_side(side)
        _validate_notional(notional)
        if as_of is not None:
            as_of = ensure_utc(as_of, "as_of")

        with self._lock:
            candidates = self._snapshots_by_market.get(market_id, ())
            selected: BookSnapshot | None = None
            for snapshot in candidates:
                if as_of is not None and snapshot.received_at > as_of:
                    continue
                if (
                    selected is None
                    or snapshot.received_at >= selected.received_at
                ):
                    selected = snapshot

        if selected is None:
            boundary = "" if as_of is None else f" at or before {as_of.isoformat()}"
            raise InsufficientDepth(
                f"no recorded snapshot for market_id={market_id!r}{boundary}"
            )
        return walk_book_depth(selected, side, notional)

    # -- durability --------------------------------------------------------

    def flush(self) -> bool:
        """Retry buffered snapshots and fsync; never raises on I/O failure."""

        with self._lock:
            if self._closed:
                return not self._buffer
            ok = True
            if self._buffer:
                try:
                    ok = self._drain_locked()
                except Exception as exc:  # defensive
                    self._error_count += 1
                    self._last_persistence_error = (
                        f"{type(exc).__name__}: {exc}"
                    )
                    ok = False
            if self._file is not None:
                ok = self._fsync_locked(force=True) and ok
            return ok and not self._buffer

    def close(self) -> None:
        """Best-effort drain, fsync and close.  Safe to call repeatedly."""

        with self._lock:
            if self._closed:
                return
            if self._buffer:
                try:
                    self._drain_locked()
                except Exception as exc:  # defensive
                    self._error_count += 1
                    self._last_persistence_error = (
                        f"{type(exc).__name__}: {exc}"
                    )
            if self._file is not None:
                self._fsync_locked(force=True)
                try:
                    self._file.close()
                except OSError as exc:
                    self._error_count += 1
                    logger.warning(
                        "SnapshotRecorder close failed for %s: %s",
                        self.path,
                        exc,
                    )
                self._file = None
            self._closed = True

    def __enter__(self) -> "SnapshotRecorder":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    # -- verification ------------------------------------------------------

    def verify_chain(self) -> bool:
        """Re-read every segment and validate the whole chain.

        Returns ``True`` when the chain is intact.  Raises
        :class:`RecorderIntegrityError` on malformed JSON, a bad entry hash, a
        broken ``prev_hash`` link, a missing/reordered line, a bad segment
        header, or an invalid reconstructed book.  There is deliberately no
        silent ``False`` path here: an integrity failure is exceptional.
        """

        with self._lock:
            self._scan_and_verify()
            return True

    def verify_integrity(self) -> bool:
        """Boolean companion to :meth:`verify_chain` (``False`` on failure)."""

        try:
            return self.verify_chain()
        except RecorderIntegrityError:
            return False

    # -- segment discovery / verification ---------------------------------

    def _segment_path(self, index: int) -> Path:
        if index == 0:
            return self.path
        return self.path.with_name(f"{self.path.name}.{index:05d}")

    def _discover_segment_indices(self) -> list[int]:
        indices: list[int] = []
        if self.path.exists():
            if not self.path.is_file():
                raise RecorderIntegrityError(
                    f"recorder path is not a file: {self.path}"
                )
            indices.append(0)
        pattern = re.compile(rf"^{re.escape(self.path.name)}\.(\d+)$")
        try:
            children = list(self.path.parent.iterdir())
        except OSError as exc:
            raise RecorderIntegrityError(
                f"cannot list recorder directory {self.path.parent}: {exc}"
            ) from exc
        for child in children:
            match = pattern.match(child.name)
            if match is None or not child.is_file():
                continue
            index = int(match.group(1))
            if index == 0:
                continue
            if child != self._segment_path(index):
                # e.g. ``book.jsonl.1`` when this recorder writes five digits
                continue
            indices.append(index)
        return sorted(set(indices))

    def _parse_segment(
        self, index: int, data: bytes
    ) -> list[tuple[int, dict[str, Any]]]:
        if not data:
            return []
        if not data.endswith(b"\n"):
            raise RecorderIntegrityError(
                f"segment {index} does not end with a newline "
                "(truncated or partially written line)"
            )
        entries: list[tuple[int, dict[str, Any]]] = []
        for line_number, raw in enumerate(data[:-1].split(b"\n"), start=1):
            if not raw.strip():
                raise RecorderIntegrityError(
                    f"segment {index} line {line_number}: empty line"
                )
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RecorderIntegrityError(
                    f"segment {index} line {line_number}: not valid UTF-8"
                ) from exc
            try:
                entry = json.loads(text)
            except json.JSONDecodeError as exc:
                raise RecorderIntegrityError(
                    f"segment {index} line {line_number}: invalid JSON: {exc}"
                ) from exc
            if not isinstance(entry, dict):
                raise RecorderIntegrityError(
                    f"segment {index} line {line_number}: JSON value is not "
                    "an object"
                )
            entries.append((line_number, entry))
        return entries

    def _verified_entry_hash(
        self, entry: dict[str, Any], segment_index: int, line_number: int
    ) -> str:
        digest = entry.get("entry_hash")
        if not isinstance(digest, str) or not _SHA256_HEX.fullmatch(digest):
            raise RecorderIntegrityError(
                f"segment {segment_index} line {line_number}: entry_hash must "
                "be a lowercase 64-character sha256 digest"
            )
        try:
            expected = _entry_hash(entry)
        except (IntelValidationError, TypeError, ValueError) as exc:
            raise RecorderIntegrityError(
                f"segment {segment_index} line {line_number}: entry is not "
                f"canonical JSON: {exc}"
            ) from exc
        if not hmac.compare_digest(digest, expected):
            raise RecorderIntegrityError(
                f"segment {segment_index} line {line_number}: entry_hash does "
                "not match the entry payload"
            )
        return digest

    def _validate_prev_hash(
        self,
        entry: dict[str, Any],
        expected_prev: str,
        segment_index: int,
        line_number: int,
    ) -> None:
        prev_hash = entry.get("prev_hash")
        if not isinstance(prev_hash, str) or not _SHA256_HEX.fullmatch(prev_hash):
            raise RecorderIntegrityError(
                f"segment {segment_index} line {line_number}: prev_hash must "
                "be a lowercase 64-character sha256 digest"
            )
        if not hmac.compare_digest(prev_hash, expected_prev):
            raise RecorderIntegrityError(
                f"segment {segment_index} line {line_number}: prev_hash does "
                "not match the previous entry (deleted, reordered or forged "
                "line)"
            )

    def _scan_and_verify(self) -> _ChainState:
        """Read every segment and validate hashes, links and book payloads."""

        indices = self._discover_segment_indices()
        if not indices:
            return _ChainState(
                indices=(),
                snapshots=(),
                tail_hash=GENESIS_PREV_HASH,
                active_index=0,
                active_size=0,
                active_snapshot_count=0,
            )
        if indices != list(range(len(indices))):
            raise RecorderIntegrityError(
                f"recorder segments are not contiguous from 0: {indices}"
            )

        snapshots: list[BookSnapshot] = []
        expected_prev = GENESIS_PREV_HASH
        active_size = 0
        active_snapshot_count = 0

        for position, segment_index in enumerate(indices):
            segment_path = self._segment_path(segment_index)
            try:
                data = segment_path.read_bytes()
            except OSError as exc:
                raise RecorderIntegrityError(
                    f"cannot read segment {segment_path}: {exc}"
                ) from exc
            entries = self._parse_segment(segment_index, data)
            is_final = position == len(indices) - 1
            active_size = len(data)
            active_snapshot_count = 0

            if segment_index == 0:
                if not entries:
                    if not is_final or len(indices) != 1:
                        raise RecorderIntegrityError(
                            "segment 0 is empty but later segments exist"
                        )
                    expected_prev = GENESIS_PREV_HASH
                    continue
                if entries[0][1].get("entry_type") != "snapshot":
                    raise RecorderIntegrityError(
                        "segment 0 must start with a snapshot entry"
                    )
                snapshot_entries = entries
            else:
                if not entries:
                    raise RecorderIntegrityError(
                        f"segment {segment_index} is empty (missing header)"
                    )
                header_line, header = entries[0]
                header_hash = self._verified_entry_hash(
                    header, segment_index, header_line
                )
                if header.get("entry_type") != "segment_header":
                    raise RecorderIntegrityError(
                        f"segment {segment_index} line {header_line}: first "
                        "entry must be a segment_header"
                    )
                header_index = header.get("segment_index")
                if (
                    isinstance(header_index, bool)
                    or not isinstance(header_index, int)
                    or header_index != segment_index
                ):
                    raise RecorderIntegrityError(
                        f"segment {segment_index} line {header_line}: "
                        "segment_index does not match the file name"
                    )
                self._validate_prev_hash(
                    header,
                    expected_prev,
                    segment_index,
                    header_line,
                )
                expected_prev = header_hash
                snapshot_entries = entries[1:]

            for line_number, entry in snapshot_entries:
                entry_hash = self._verified_entry_hash(
                    entry, segment_index, line_number
                )
                if entry.get("entry_type") != "snapshot":
                    raise RecorderIntegrityError(
                        f"segment {segment_index} line {line_number}: "
                        f"unexpected entry_type "
                        f"{entry.get('entry_type')!r}"
                    )
                self._validate_prev_hash(
                    entry, expected_prev, segment_index, line_number
                )
                snapshot = _snapshot_from_entry(
                    entry, segment_index, line_number
                )
                snapshots.append(snapshot)
                active_snapshot_count += 1
                expected_prev = entry_hash

            if not is_final and active_snapshot_count == 0:
                raise RecorderIntegrityError(
                    f"segment {segment_index} has no snapshots but is not the "
                    "final segment"
                )

        return _ChainState(
            indices=tuple(indices),
            snapshots=tuple(snapshots),
            tail_hash=expected_prev,
            active_index=indices[-1],
            active_size=active_size,
            active_snapshot_count=active_snapshot_count,
        )

    # -- writing -----------------------------------------------------------

    def _index_snapshot_locked(self, snapshot: BookSnapshot) -> None:
        self._snapshots_by_market.setdefault(
            snapshot.market_id, []
        ).append(snapshot)

    def _alert_locked(self, message: str) -> None:
        logger.warning("%s", message)
        if self._on_alert is None:
            return
        try:
            self._on_alert(message)
        except Exception:  # an alert callback must never break the loop
            logger.exception("SnapshotRecorder on_alert callback failed")

    def _buffer_or_drop_locked(
        self, snapshot: BookSnapshot, reason: str
    ) -> bool:
        if len(self._buffer) >= self.max_buffer_size:
            self._dropped_count += 1
            self._error_count += 1
            self._alert_locked(
                "SnapshotRecorder dropped snapshot for "
                f"{snapshot.venue}/{snapshot.market_id}: {reason}; retry "
                f"buffer full (size={self.max_buffer_size}, "
                f"dropped={self._dropped_count})"
            )
            return False
        self._buffer.append(snapshot)
        self._index_snapshot_locked(snapshot)
        return False

    def _drain_locked(self) -> bool:
        while self._buffer:
            snapshot = self._buffer[0]
            try:
                self._append_snapshot_locked(snapshot)
            except Exception as exc:
                self._error_count += 1
                self._last_persistence_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "SnapshotRecorder retry failed for %s/%s: %s",
                    snapshot.venue,
                    snapshot.market_id,
                    exc,
                )
                return False
            self._buffer.popleft()
            self._recorded_count += 1
        return True

    def _ensure_writer_locked(self) -> None:
        if self._file is not None and not self._needs_recovery:
            return
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None

        state = self._scan_and_verify()
        if state.indices:
            handle = open(self._segment_path(state.active_index), "r+b")
        else:
            handle = open(self.path, "w+b")
        handle.seek(0, os.SEEK_END)
        self._file = handle
        self._tail_hash = state.tail_hash
        self._current_index = state.active_index
        self._segment_size = handle.tell()
        self._segment_snapshot_count = state.active_snapshot_count
        self._writes_since_fsync = 0
        self._needs_recovery = False

    def _rollback_locked(self, offset: int) -> None:
        handle = self._file
        try:
            if handle is None:
                raise OSError("writer is not open")
            handle.seek(offset)
            handle.truncate(offset)
            handle.flush()
            self._segment_size = offset
        except Exception as exc:
            self._needs_recovery = True
            logger.warning(
                "SnapshotRecorder could not roll back a partial write for "
                "%s: %s",
                self.path,
                exc,
            )

    def _write_line_locked(self, line: bytes) -> None:
        self._ensure_writer_locked()
        handle = self._file
        if handle is None:  # pragma: no cover - _ensure_writer guarantees it
            raise OSError("writer is not open")

        start = self._segment_size
        try:
            handle.seek(0, os.SEEK_END)
            written = handle.write(line)
            if written is not None and written != len(line):
                raise OSError(
                    f"short write: {written} of {len(line)} bytes"
                )
            handle.flush()
        except Exception:
            self._rollback_locked(start)
            raise
        self._segment_size = start + len(line)
        self._writes_since_fsync += 1
        self._maybe_fsync_locked()

    def _fsync_locked(self, *, force: bool) -> bool:
        handle = self._file
        if handle is None:
            return False
        if not force and self._writes_since_fsync < self.fsync_interval:
            return True
        try:
            handle.flush()
            os.fsync(handle.fileno())
        except Exception as exc:
            self._error_count += 1
            logger.warning(
                "SnapshotRecorder fsync failed for %s: %s", self.path, exc
            )
            return False
        self._writes_since_fsync = 0
        return True

    def _maybe_fsync_locked(self) -> None:
        if self._writes_since_fsync >= self.fsync_interval:
            self._fsync_locked(force=True)

    def _append_snapshot_locked(self, snapshot: BookSnapshot) -> None:
        self._ensure_writer_locked()
        line, digest = _serialize_entry(
            _snapshot_payload(snapshot, self._tail_hash)
        )
        if (
            self._segment_snapshot_count >= 1
            and self._segment_size + len(line) > self.max_bytes
        ):
            self._rotate_locked()
            line, digest = _serialize_entry(
                _snapshot_payload(snapshot, self._tail_hash)
            )
        self._write_line_locked(line)
        self._tail_hash = digest
        self._segment_snapshot_count += 1

    def _reopen_previous_locked(
        self,
        previous_index: int,
        previous_tail_hash: str,
        previous_size: int,
        previous_snapshot_count: int,
    ) -> None:
        try:
            handle = open(self._segment_path(previous_index), "r+b")
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if size != previous_size:
                handle.close()
                raise OSError(
                    f"segment size changed during rotation: {size} != "
                    f"{previous_size}"
                )
        except Exception as exc:
            self._file = None
            self._needs_recovery = True
            logger.warning(
                "SnapshotRecorder could not reopen segment %s after a failed "
                "rotation: %s",
                previous_index,
                exc,
            )
            return
        self._file = handle
        self._current_index = previous_index
        self._tail_hash = previous_tail_hash
        self._segment_size = previous_size
        self._segment_snapshot_count = previous_snapshot_count
        self._writes_since_fsync = 0
        self._needs_recovery = False

    def _rotate_locked(self) -> None:
        previous_index = self._current_index
        previous_tail_hash = self._tail_hash
        previous_size = self._segment_size
        previous_snapshot_count = self._segment_snapshot_count

        # Durability on rotation, then release the old segment.
        self._fsync_locked(force=True)
        old_handle = self._file
        if old_handle is None:
            raise OSError("writer is not open")
        try:
            old_handle.close()
        except OSError as exc:
            self._file = None
            self._needs_recovery = True
            raise OSError(f"could not close rotated segment: {exc}") from exc
        self._file = None

        new_index = previous_index + 1
        new_path = self._segment_path(new_index)
        try:
            new_handle = open(new_path, "x+b")
        except Exception:
            self._reopen_previous_locked(
                previous_index,
                previous_tail_hash,
                previous_size,
                previous_snapshot_count,
            )
            raise

        self._file = new_handle
        self._current_index = new_index
        self._segment_size = 0
        self._segment_snapshot_count = 0
        self._writes_since_fsync = 0

        header = {
            "entry_type": "segment_header",
            "segment_index": new_index,
            "prev_hash": previous_tail_hash,
        }
        try:
            line, digest = _serialize_entry(header)
            self._write_line_locked(line)
            self._tail_hash = digest
            self._fsync_locked(force=True)
        except Exception:
            try:
                new_handle.close()
            except OSError:
                pass
            self._file = None
            try:
                new_path.unlink()
            except OSError:
                pass
            self._reopen_previous_locked(
                previous_index,
                previous_tail_hash,
                previous_size,
                previous_snapshot_count,
            )
            raise


__all__ = [
    "CLOCK_SKEW_THRESHOLD_SECONDS",
    "GENESIS_PREV_HASH",
    "VALID_VENUES",
    "BookSnapshot",
    "DepthQuote",
    "InsufficientDepth",
    "RecorderIntegrityError",
    "SnapshotRecorder",
    "walk_book_depth",
]
