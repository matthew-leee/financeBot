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
