"""SPEC-W3-08: live order-book snapshot recorder.

The suite is fully offline and exercises the acceptance requirements directly:

* append-only JSONL whose entries are hash-linked across rotations;
* tamper detection for a modified price, deleted line, reordered line,
  corrupt JSON and a tampered segment header (plus book-level revalidation);
* exact Decimal depth walks vs hand-computed ladders, including the
  float-rounding exact-boundary case, and refusal on insufficient depth;
* PIT ``as_of`` filtering, verbatim timestamp storage and clock-skew flags;
* non-fatal write failures, bounded buffering, drop counters and alerts;
* reopening an existing chain and failing closed on a corrupt one.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.intel import recorder as recorder_module
from src.intel.models import IntelValidationError, canonical_json
from src.intel.recorder import (
    CLOCK_SKEW_THRESHOLD_SECONDS,
    GENESIS_PREV_HASH,
    VALID_VENUES,
    BookSnapshot,
    DepthQuote,
    InsufficientDepth,
    RecorderIntegrityError,
    SnapshotRecorder,
    walk_book_depth,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
DEFAULT_BIDS = ((0.45, 100.0), (0.44, 200.0))
DEFAULT_ASKS = ((0.46, 100.0), (0.47, 200.0))


def make_snapshot(
    *,
    venue: str = "polymarket",
    market_id: str = "market-1",
    exchange_ts: datetime | None = T0,
    received_at: datetime = T0 + timedelta(seconds=1),
    bids=DEFAULT_BIDS,
    asks=DEFAULT_ASKS,
    checksum: str = "checksum-1",
    raw_hash: str = "raw-hash-1",
) -> BookSnapshot:
    return BookSnapshot(
        venue=venue,
        market_id=market_id,
        exchange_ts=exchange_ts,
        received_at=received_at,
        bids=bids,
        asks=asks,
        checksum=checksum,
        raw_hash=raw_hash,
    )


def read_entries(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def segment_paths(path: Path) -> list[Path]:
    """Return segment 0 (``path``) followed by numbered rotations in order."""

    files = [path] if path.exists() else []
    prefix = path.name + "."
    for candidate in path.parent.iterdir():
        if candidate == path or not candidate.is_file():
            continue
        suffix = candidate.name[len(prefix) :] if candidate.name.startswith(prefix) else ""
        if candidate.name.startswith(prefix) and suffix.isdigit():
            files.append(candidate)
    return sorted(
        files,
        key=lambda item: 0 if item == path else int(item.name.rsplit(".", 1)[1]),
    )


def rehash_entry(entry: dict) -> str:
    body = {key: value for key, value in entry.items() if key != "entry_hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def rewrite_line(path: Path, index: int, mutate) -> None:
    """Mutate one JSONL entry and recompute only its own hash."""

    lines = path.read_text().splitlines()
    entry = json.loads(lines[index])
    mutate(entry)
    entry.pop("entry_hash", None)
    entry["entry_hash"] = rehash_entry(entry)
    lines[index] = canonical_json(entry)
    path.write_text("\n".join(lines) + "\n")


def write_lines(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Constants and BookSnapshot validation
# ---------------------------------------------------------------------------


def test_constants_match_contract():
    assert VALID_VENUES == frozenset(
        {"polymarket", "kalshi", "hyperliquid"}
    )
    assert CLOCK_SKEW_THRESHOLD_SECONDS == 5.0
    assert GENESIS_PREV_HASH == "0" * 64


def test_book_snapshot_accepts_valid_book_and_freezes_levels():
    snapshot = make_snapshot(bids=[[0.45, 100], [0.44, 200]])
    assert snapshot.bids == ((0.45, 100.0), (0.44, 200.0))
    assert snapshot.asks == DEFAULT_ASKS
    assert snapshot.exchange_ts == T0
    assert snapshot.received_at == T0 + timedelta(seconds=1)
    with pytest.raises(AttributeError):
        snapshot.bids.append((0.40, 1.0))


def test_book_snapshot_allows_missing_exchange_timestamp():
    snapshot = make_snapshot(exchange_ts=None)
    assert snapshot.exchange_ts is None


@pytest.mark.parametrize("field", ["received_at", "exchange_ts"])
def test_book_snapshot_rejects_naive_datetimes(field):
    kwargs = {field: datetime(2026, 1, 1, 12, 0, 0)}
    with pytest.raises(ValueError, match="timezone-aware"):
        make_snapshot(**kwargs)


def test_book_snapshot_normalizes_aware_offsets_preserving_the_instant():
    plus_two = timezone(timedelta(hours=2))
    received = datetime(2026, 1, 1, 14, 0, 0, tzinfo=plus_two)
    exchange = datetime(2026, 1, 1, 13, 59, 0, tzinfo=plus_two)
    snapshot = make_snapshot(received_at=received, exchange_ts=exchange)
    assert snapshot.received_at.utcoffset() == timedelta(0)
    assert snapshot.received_at == received
    assert snapshot.exchange_ts == exchange


@pytest.mark.parametrize(
    "kwargs",
    [
        {"venue": "binance"},
        {"venue": ""},
        {"market_id": ""},
        {"market_id": "   "},
        {"checksum": ""},
        {"raw_hash": "  "},
    ],
)
def test_book_snapshot_rejects_bad_identity_fields(kwargs):
    with pytest.raises(IntelValidationError):
        make_snapshot(**kwargs)


@pytest.mark.parametrize(
    ("bids", "asks"),
    [
        (((0.40, 0.0),), DEFAULT_ASKS),
        (((0.40, -1.0),), DEFAULT_ASKS),
        (((True, 1.0),), DEFAULT_ASKS),
        (((math.nan, 1.0),), DEFAULT_ASKS),
        (((0.40, math.inf),), DEFAULT_ASKS),
        (((0.40, 1.0), (0.45, 1.0)), DEFAULT_ASKS),
        (((0.40, 1.0), (0.40, 1.0)), DEFAULT_ASKS),
        (DEFAULT_BIDS, ((0.47, 1.0), (0.46, 1.0))),
        (((0.46, 1.0),), ((0.46, 1.0),)),
        (((0.47, 1.0),), ((0.46, 1.0),)),
        (((0.40,),), DEFAULT_ASKS),
        (("not-a-pair",), DEFAULT_ASKS),
    ],
)
def test_book_snapshot_rejects_invalid_levels_or_crossed_book(bids, asks):
    with pytest.raises(ValueError):
        make_snapshot(bids=bids, asks=asks)


def test_book_snapshot_rejects_non_iterable_sides():
    with pytest.raises(ValueError):
        make_snapshot(bids="nope")


def test_depth_quote_validates_fields_and_is_frozen():
    quote = DepthQuote(
        vwap=0.5, levels_consumed=2, worst_price=0.6, filled=10.0
    )
    with pytest.raises(AttributeError):
        quote.vwap = 1.0
    with pytest.raises(IntelValidationError):
        DepthQuote(vwap=0.0, levels_consumed=1, worst_price=1.0, filled=1.0)
    with pytest.raises(IntelValidationError):
        DepthQuote(vwap=1.0, levels_consumed=0, worst_price=1.0, filled=1.0)


# ---------------------------------------------------------------------------
# Append-only hash chain and reopening
# ---------------------------------------------------------------------------


def test_record_appends_canonical_hash_linked_jsonl(tmp_path):
    path = tmp_path / "books.jsonl"
    snapshot = make_snapshot()
    with SnapshotRecorder(path) as recorder:
        assert recorder.record(snapshot) is True
        assert recorder.record(make_snapshot(market_id="market-2")) is True
        assert recorder.record(make_snapshot(market_id="market-3")) is True
        assert recorder.recorded_count == 3
        assert recorder.verify_chain() is True

    entries = read_entries(path)
    assert len(entries) == 3
    previous = GENESIS_PREV_HASH
    for entry in entries:
        assert entry["entry_type"] == "snapshot"
        assert entry["prev_hash"] == previous
        assert entry["entry_hash"] == rehash_entry(entry)
        assert len(entry["entry_hash"]) == 64
        previous = entry["entry_hash"]

    first = entries[0]
    assert first["venue"] == "polymarket"
    assert first["market_id"] == "market-1"
    assert first["exchange_ts"] == snapshot.exchange_ts.isoformat()
    assert first["received_at"] == snapshot.received_at.isoformat()
    assert first["bids"] == [[0.45, 100.0], [0.44, 200.0]]
    assert first["asks"] == [[0.46, 100.0], [0.47, 200.0]]
    assert first["checksum"] == "checksum-1"
    assert first["raw_hash"] == "raw-hash-1"
    assert first["clock_skew_seconds"] == 1.0
    assert first["clock_skew_flagged"] is False


def test_empty_recorder_has_a_valid_empty_chain(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        assert path.exists()
        assert path.read_bytes() == b""
        assert recorder.verify_chain() is True
        assert recorder.verify_integrity() is True


def test_reopen_continues_tail_hash_and_segment_index(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        recorder.record(make_snapshot(market_id="a"))
        recorder.record(make_snapshot(market_id="b"))
    before = read_entries(path)
    tail = before[-1]["entry_hash"]

    with SnapshotRecorder(path) as recorder:
        assert recorder.recorded_count == 0
        assert recorder.verify_chain() is True
        assert recorder.record(make_snapshot(market_id="c")) is True
        assert recorder.recorded_count == 1
    after = read_entries(path)
    assert len(after) == 3
    assert after[2]["prev_hash"] == tail
    assert [entry["market_id"] for entry in after] == ["a", "b", "c"]

    with SnapshotRecorder(path) as recorder:
        assert recorder.verify_chain() is True


def test_reopen_fails_closed_on_a_corrupt_chain(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        recorder.record(make_snapshot())
    lines = path.read_text().splitlines()
    entry = json.loads(lines[0])
    entry["bids"][0][0] = 0.99
    write_lines(path, [json.dumps(entry)])

    with pytest.raises(RecorderIntegrityError):
        SnapshotRecorder(path)


# ---------------------------------------------------------------------------
# Tamper detection
# ---------------------------------------------------------------------------


def test_tamper_modified_price_is_detected(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        recorder.record(make_snapshot())
        lines = path.read_text().splitlines()
        entry = json.loads(lines[0])
        entry["bids"][0][0] = 0.451
        write_lines(path, [json.dumps(entry)])

        with pytest.raises(RecorderIntegrityError, match="entry_hash"):
            recorder.verify_chain()
        assert recorder.verify_integrity() is False


def test_tamper_deleted_middle_line_is_detected(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        for index in range(3):
            recorder.record(make_snapshot(market_id=f"m{index}"))
        lines = path.read_text().splitlines()
        del lines[1]
        write_lines(path, lines)

        with pytest.raises(RecorderIntegrityError, match="prev_hash"):
            recorder.verify_chain()


def test_tamper_reordered_lines_is_detected(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        for index in range(3):
            recorder.record(make_snapshot(market_id=f"m{index}"))
        lines = path.read_text().splitlines()
        lines[1], lines[2] = lines[2], lines[1]
        write_lines(path, lines)

        with pytest.raises(RecorderIntegrityError, match="prev_hash"):
            recorder.verify_chain()


def test_tamper_invalid_json_is_detected(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        recorder.record(make_snapshot())
        path.write_text(path.read_text() + "{not-json\n")
        with pytest.raises(RecorderIntegrityError, match="invalid JSON"):
            recorder.verify_chain()


def test_tamper_missing_final_newline_is_detected(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        recorder.record(make_snapshot())
        path.write_bytes(path.read_bytes().rstrip(b"\n"))
        with pytest.raises(RecorderIntegrityError, match="newline"):
            recorder.verify_chain()


def test_tamper_crossed_book_with_recomputed_hash_is_detected(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        recorder.record(make_snapshot())
        # The hash is recomputed so this can only be caught by rebuilding and
        # validating the BookSnapshot from disk.
        rewrite_line(
            path,
            0,
            lambda entry: entry["asks"].__setitem__(0, [0.40, 100.0]),
        )
        with pytest.raises(RecorderIntegrityError, match="invalid snapshot"):
            recorder.verify_chain()


def test_tamper_nonpositive_level_with_recomputed_hash_is_detected(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        recorder.record(make_snapshot())
        rewrite_line(
            path,
            0,
            lambda entry: entry["asks"].__setitem__(0, [0.0, 100.0]),
        )
        with pytest.raises(RecorderIntegrityError, match="invalid snapshot"):
            recorder.verify_chain()


def test_tamper_segment_header_is_detected(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path, max_bytes=1) as recorder:
        recorder.record(make_snapshot(market_id="a"))
        recorder.record(make_snapshot(market_id="b"))
        segment_one = segment_paths(path)[1]
        lines = segment_one.read_text().splitlines()
        header = json.loads(lines[0])
        header["prev_hash"] = "f" * 64
        lines[0] = json.dumps(header)
        write_lines(segment_one, lines)
        with pytest.raises(RecorderIntegrityError, match="entry_hash"):
            recorder.verify_chain()


def test_tamper_segment_header_index_with_valid_hash_is_detected(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path, max_bytes=1) as recorder:
        recorder.record(make_snapshot(market_id="a"))
        recorder.record(make_snapshot(market_id="b"))
        segment_one = segment_paths(path)[1]
        rewrite_line(
            segment_one, 0, lambda entry: entry.__setitem__("segment_index", 7)
        )
        with pytest.raises(RecorderIntegrityError, match="segment_index"):
            recorder.verify_chain()


def test_tamper_missing_segment_header_is_detected(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path, max_bytes=1) as recorder:
        recorder.record(make_snapshot(market_id="a"))
        recorder.record(make_snapshot(market_id="b"))
        segment_one = segment_paths(path)[1]
        lines = segment_one.read_text().splitlines()
        write_lines(segment_one, lines[1:])
        with pytest.raises(RecorderIntegrityError, match="segment_header"):
            recorder.verify_chain()


def test_tamper_deleted_segment_is_detected(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path, max_bytes=1) as recorder:
        for index in range(3):
            recorder.record(make_snapshot(market_id=f"m{index}"))
        segments = segment_paths(path)
        assert len(segments) == 3
        segments[1].unlink()
        with pytest.raises(RecorderIntegrityError, match="contiguous"):
            recorder.verify_chain()


# ---------------------------------------------------------------------------
# Rotation and fsync
# ---------------------------------------------------------------------------


def test_rotation_creates_numbered_segments_with_linked_headers(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path, max_bytes=1) as recorder:
        for index in range(3):
            assert recorder.record(make_snapshot(market_id=f"m{index}")) is True
        assert recorder.recorded_count == 3
        assert recorder.verify_chain() is True

    segments = segment_paths(path)
    assert segments == [
        path,
        path.with_name(path.name + ".00001"),
        path.with_name(path.name + ".00002"),
    ]
    segment_zero = read_entries(segments[0])
    assert len(segment_zero) == 1
    assert segment_zero[0]["entry_type"] == "snapshot"

    previous_tail = segment_zero[-1]["entry_hash"]
    for position, segment in enumerate(segments[1:], start=1):
        entries = read_entries(segment)
        assert len(entries) == 2
        header, snapshot_entry = entries
        assert header["entry_type"] == "segment_header"
        assert header["segment_index"] == position
        assert header["prev_hash"] == previous_tail
        assert header["entry_hash"] == rehash_entry(header)
        assert snapshot_entry["entry_type"] == "snapshot"
        assert snapshot_entry["prev_hash"] == header["entry_hash"]
        previous_tail = snapshot_entry["entry_hash"]


def test_no_rotation_before_the_first_snapshot_even_if_it_exceeds_max_bytes(
    tmp_path,
):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path, max_bytes=1) as recorder:
        recorder.record(make_snapshot())
        assert len(segment_paths(path)) == 1
        assert path.stat().st_size > 1
        assert recorder.verify_chain() is True


def test_reopen_after_rotation_continues_the_highest_segment(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path, max_bytes=1) as recorder:
        recorder.record(make_snapshot(market_id="a"))
        recorder.record(make_snapshot(market_id="b"))
    assert len(segment_paths(path)) == 2

    with SnapshotRecorder(path, max_bytes=1) as recorder:
        assert recorder.verify_chain() is True
        assert recorder.record(make_snapshot(market_id="c")) is True
        assert recorder.verify_chain() is True
    assert len(segment_paths(path)) == 3
    with SnapshotRecorder(path, max_bytes=1) as recorder:
        assert recorder.verify_chain() is True
        for market_id in ("a", "b", "c"):
            assert recorder.depth_walk(market_id, "buy", 1.0).filled == 1.0


def test_fsync_interval_and_explicit_flush(tmp_path, monkeypatch):
    path = tmp_path / "books.jsonl"
    calls: list[int] = []
    monkeypatch.setattr(
        recorder_module.os, "fsync", lambda fd: calls.append(fd)
    )
    recorder = SnapshotRecorder(path, fsync_interval=2)
    recorder.record(make_snapshot(market_id="a"))
    assert calls == []
    recorder.record(make_snapshot(market_id="b"))
    assert len(calls) == 1
    assert recorder.flush() is True
    assert len(calls) == 2
    recorder.close()
    assert len(calls) == 3


def test_rotation_fsyncs(tmp_path, monkeypatch):
    path = tmp_path / "books.jsonl"
    calls: list[int] = []
    monkeypatch.setattr(
        recorder_module.os, "fsync", lambda fd: calls.append(fd)
    )
    with SnapshotRecorder(
        path, fsync_interval=1000, max_bytes=1
    ) as recorder:
        recorder.record(make_snapshot(market_id="a"))
        recorder.record(make_snapshot(market_id="b"))
    assert len(calls) >= 2


# ---------------------------------------------------------------------------
# Depth walk
# ---------------------------------------------------------------------------


def test_walk_book_depth_buy_matches_hand_computed_ladder():
    snapshot = make_snapshot(
        bids=((99.0, 1.0),), asks=((100.0, 2.0), (101.0, 3.0))
    )
    quote = walk_book_depth(snapshot, "buy", 250.0)
    expected_vwap = 250.0 / (2.0 + 50.0 / 101.0)
    assert quote.vwap == pytest.approx(expected_vwap, rel=1e-15)
    assert quote.levels_consumed == 2
    assert quote.worst_price == 101.0
    assert quote.filled == 250.0


def test_walk_book_depth_sell_matches_hand_computed_ladder():
    snapshot = make_snapshot(
        bids=((100.0, 2.0), (99.0, 3.0)), asks=((101.0, 1.0),)
    )
    quote = walk_book_depth(snapshot, "sell", 250.0)
    expected_vwap = 250.0 / (2.0 + 50.0 / 99.0)
    assert quote.vwap == pytest.approx(expected_vwap, rel=1e-15)
    assert quote.levels_consumed == 2
    assert quote.worst_price == 99.0
    assert quote.filled == 250.0


def test_walk_book_depth_exact_level_boundaries():
    snapshot = make_snapshot(
        bids=((99.0, 1.0),), asks=((100.0, 2.0), (101.0, 3.0))
    )
    first = walk_book_depth(snapshot, "buy", 200.0)
    assert (first.vwap, first.levels_consumed, first.worst_price) == (
        100.0,
        1,
        100.0,
    )
    whole = walk_book_depth(snapshot, "buy", 503.0)
    assert whole.levels_consumed == 2
    assert whole.worst_price == 101.0
    assert whole.vwap == pytest.approx(503.0 / 5.0, rel=1e-15)


def test_walk_book_depth_fractional_boundary_never_false_raises():
    asks = ((0.1, 1.0), (0.2, 1.0))
    snapshot = make_snapshot(bids=((0.05, 1.0),), asks=asks)
    float_total = sum(price * size for price, size in asks)
    assert float_total == 0.30000000000000004

    quote = walk_book_depth(snapshot, "buy", float_total)
    assert quote.filled == float_total
    assert quote.levels_consumed == 2
    assert quote.worst_price == 0.2

    single = make_snapshot(bids=((0.05, 1.0),), asks=((0.1, 3.0),))
    single_total = 0.1 * 3.0
    single_quote = walk_book_depth(single, "buy", single_total)
    assert single_quote.filled == single_total
    assert single_quote.levels_consumed == 1
    assert single_quote.worst_price == 0.1


def test_walk_book_depth_insufficient_depth_never_extrapolates():
    snapshot = make_snapshot(
        bids=((99.0, 1.0),), asks=((100.0, 2.0), (101.0, 3.0))
    )
    with pytest.raises(InsufficientDepth):
        walk_book_depth(snapshot, "buy", 503.01)
    with pytest.raises(InsufficientDepth):
        walk_book_depth(snapshot, "sell", 99.01)
    with pytest.raises(ValueError):
        walk_book_depth(snapshot, "buy", 503.0 + 1e-9)
    assert issubclass(InsufficientDepth, ValueError)


def test_walk_book_depth_empty_side_raises_insufficient_depth():
    snapshot = make_snapshot(bids=(), asks=((0.5, 10.0),))
    with pytest.raises(InsufficientDepth):
        walk_book_depth(snapshot, "sell", 1.0)


@pytest.mark.parametrize(
    ("side", "notional"),
    [
        ("BUY", 1.0),
        ("hold", 1.0),
        ("", 1.0),
        ("buy", 0.0),
        ("buy", -1.0),
        ("buy", math.nan),
        ("buy", math.inf),
        ("buy", -math.inf),
        ("buy", True),
        ("buy", "10"),
    ],
)
def test_walk_book_depth_rejects_invalid_side_and_notional(side, notional):
    snapshot = make_snapshot()
    with pytest.raises(ValueError):
        walk_book_depth(snapshot, side, notional)


def test_walk_book_depth_revalidates_a_tampered_book():
    snapshot = make_snapshot()
    object.__setattr__(snapshot, "bids", ((0.47, 1.0),))
    with pytest.raises(ValueError, match="crossed"):
        walk_book_depth(snapshot, "sell", 1.0)

    snapshot = make_snapshot()
    object.__setattr__(snapshot, "bids", ((0.44, 1.0), (0.45, 1.0)))
    with pytest.raises(ValueError, match="descending"):
        walk_book_depth(snapshot, "sell", 1.0)

    snapshot = make_snapshot()
    object.__setattr__(snapshot, "asks", ((0.0, 1.0),))
    with pytest.raises(ValueError, match="greater than zero"):
        walk_book_depth(snapshot, "buy", 1.0)


def test_depth_walk_without_a_snapshot_is_insufficient(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        with pytest.raises(InsufficientDepth):
            recorder.depth_walk("missing", "buy", 1.0)


def test_depth_walk_uses_point_in_time_received_at(tmp_path):
    path = tmp_path / "books.jsonl"
    early = make_snapshot(
        market_id="pit",
        exchange_ts=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
        received_at=datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
        bids=((0.39, 100.0),),
        asks=((0.40, 100.0),),
    )
    late = make_snapshot(
        market_id="pit",
        exchange_ts=datetime(2026, 1, 1, 9, 50, tzinfo=UTC),
        received_at=datetime(2026, 1, 1, 10, 10, tzinfo=UTC),
        bids=((0.59, 100.0),),
        asks=((0.60, 100.0),),
    )
    with SnapshotRecorder(path) as recorder:
        # Recorded out of received_at order: selection must use received_at.
        recorder.record(late)
        recorder.record(early)

        assert recorder.depth_walk(
            "pit",
            "buy",
            10.0,
            as_of=datetime(2026, 1, 1, 10, 5, tzinfo=UTC),
        ).vwap == pytest.approx(0.40)
        assert recorder.depth_walk(
            "pit",
            "buy",
            10.0,
            as_of=datetime(2026, 1, 1, 10, 15, tzinfo=UTC),
        ).vwap == pytest.approx(0.60)
        assert recorder.depth_walk("pit", "buy", 10.0).vwap == pytest.approx(
            0.60
        )
        with pytest.raises(InsufficientDepth):
            recorder.depth_walk(
                "pit",
                "buy",
                10.0,
                as_of=datetime(2026, 1, 1, 9, 59, tzinfo=UTC),
            )


def test_depth_walk_rejects_naive_as_of(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        recorder.record(make_snapshot())
        with pytest.raises(ValueError, match="timezone-aware"):
            recorder.depth_walk(
                "market-1", "buy", 1.0, as_of=datetime(2026, 1, 1, 12, 0)
            )


def test_depth_walk_works_after_reopen(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        recorder.record(
            make_snapshot(
                market_id="reopen",
                bids=((100.0, 2.0),),
                asks=((101.0, 3.0),),
            )
        )
    with SnapshotRecorder(path) as recorder:
        quote = recorder.depth_walk("reopen", "buy", 101.0)
        assert quote.vwap == pytest.approx(101.0)
        assert quote.levels_consumed == 1


# ---------------------------------------------------------------------------
# Clock skew (I3)
# ---------------------------------------------------------------------------


def test_clock_skew_without_exchange_timestamp(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        assert recorder.record(make_snapshot(exchange_ts=None)) is True
        assert recorder.clock_skew_count == 0
    entry = read_entries(path)[0]
    assert entry["exchange_ts"] is None
    assert entry["clock_skew_seconds"] is None
    assert entry["clock_skew_flagged"] is False


def test_clock_skew_within_threshold_is_not_flagged(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        recorder.record(
            make_snapshot(
                exchange_ts=T0,
                received_at=T0 + timedelta(seconds=5),
            )
        )
        assert recorder.clock_skew_count == 0
        entry = read_entries(path)[0]
        assert entry["clock_skew_seconds"] == 5.0
        assert entry["clock_skew_flagged"] is False


def test_clock_skew_above_threshold_is_flagged_and_counted(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        recorder.record(
            make_snapshot(
                exchange_ts=T0,
                received_at=T0 + timedelta(seconds=5.001),
            )
        )
        recorder.record(
            make_snapshot(
                exchange_ts=T0,
                received_at=T0 + timedelta(seconds=2),
            )
        )
        assert recorder.clock_skew_count == 1
        entries = read_entries(path)
        assert entries[0]["clock_skew_flagged"] is True
        assert entries[0]["clock_skew_seconds"] == pytest.approx(5.001)
        assert entries[1]["clock_skew_flagged"] is False


def test_negative_clock_skew_is_always_flagged_without_clamping(tmp_path):
    future_exchange = T0 + timedelta(hours=1)
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        snapshot = make_snapshot(
            exchange_ts=future_exchange, received_at=T0
        )
        recorder.record(snapshot)
        assert recorder.clock_skew_count == 1
    entry = read_entries(path)[0]
    assert entry["exchange_ts"] == future_exchange.isoformat()
    assert entry["received_at"] == T0.isoformat()
    assert entry["clock_skew_seconds"] == pytest.approx(-3600.0)
    assert entry["clock_skew_flagged"] is True


# ---------------------------------------------------------------------------
# Non-fatal failure and bounded buffering (I4)
# ---------------------------------------------------------------------------


def test_write_failure_is_buffered_then_retried_with_a_valid_chain(
    tmp_path, monkeypatch
):
    path = tmp_path / "books.jsonl"
    recorder = SnapshotRecorder(path)
    original = recorder._write_line_locked

    def boom(line: bytes) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(recorder, "_write_line_locked", boom)
    assert recorder.record(make_snapshot(market_id="buffered")) is False
    assert recorder.buffered_count == 1
    assert recorder.recorded_count == 0
    assert recorder.error_count == 1
    assert recorder.dropped_count == 0
    assert path.read_bytes() == b""

    monkeypatch.setattr(recorder, "_write_line_locked", original)
    assert recorder.record(make_snapshot(market_id="next")) is True
    assert recorder.buffered_count == 0
    assert recorder.recorded_count == 2
    assert recorder.verify_chain() is True
    entries = read_entries(path)
    assert [entry["market_id"] for entry in entries] == ["buffered", "next"]
    assert entries[0]["prev_hash"] == GENESIS_PREV_HASH
    assert entries[1]["prev_hash"] == entries[0]["entry_hash"]
    recorder.close()


def test_buffer_full_drops_counts_and_alerts(tmp_path, monkeypatch):
    path = tmp_path / "books.jsonl"
    alerts: list[str] = []
    recorder = SnapshotRecorder(
        path, max_buffer_size=1, on_alert=alerts.append
    )

    def boom(line: bytes) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(recorder, "_write_line_locked", boom)
    assert recorder.record(make_snapshot(market_id="kept")) is False
    assert recorder.record(make_snapshot(market_id="dropped")) is False
    assert recorder.buffered_count == 1
    assert recorder.dropped_count == 1
    assert recorder.recorded_count == 0
    assert recorder.error_count >= 2
    assert alerts and "dropped" in alerts[-1].lower()
    assert recorder.verify_chain() is True
    recorder.close()


def test_failed_snapshot_after_rotation_recovers_from_the_header(
    tmp_path, monkeypatch
):
    path = tmp_path / "books.jsonl"
    recorder = SnapshotRecorder(path, max_bytes=1)
    original = recorder._write_line_locked
    snapshots_written = {"count": 0}

    def fail_second_snapshot(line: bytes) -> None:
        entry = json.loads(line)
        if entry.get("entry_type") == "segment_header":
            original(line)
            return
        snapshots_written["count"] += 1
        if snapshots_written["count"] == 1:
            original(line)
            return
        raise OSError("snapshot write failed after rotation")

    monkeypatch.setattr(
        recorder, "_write_line_locked", fail_second_snapshot
    )
    assert recorder.record(make_snapshot(market_id="a")) is True
    assert recorder.record(make_snapshot(market_id="b")) is False
    assert recorder.buffered_count == 1
    assert recorder.recorded_count == 1

    # Rotation produced a header-only final segment; that is a valid chain.
    assert recorder.verify_chain() is True
    segments = segment_paths(path)
    assert len(segments) == 2
    header = read_entries(segments[1])[0]
    assert header["entry_type"] == "segment_header"

    monkeypatch.setattr(recorder, "_write_line_locked", original)
    assert recorder.flush() is True
    assert recorder.recorded_count == 2
    assert recorder.buffered_count == 0
    assert recorder.verify_chain() is True
    entries = read_entries(segments[1])
    assert [entry["entry_type"] for entry in entries] == [
        "segment_header",
        "snapshot",
    ]
    assert entries[1]["prev_hash"] == entries[0]["entry_hash"]
    recorder.close()


def test_flush_retries_the_buffer_after_transient_failure(
    tmp_path, monkeypatch
):
    path = tmp_path / "books.jsonl"
    recorder = SnapshotRecorder(path, max_buffer_size=10)
    original = recorder._write_line_locked
    failures = {"remaining": 2}

    def flaky(line: bytes) -> None:
        if failures["remaining"] > 0:
            failures["remaining"] -= 1
            raise OSError("transient")
        original(line)

    monkeypatch.setattr(recorder, "_write_line_locked", flaky)
    recorder.record(make_snapshot(market_id="a"))
    recorder.record(make_snapshot(market_id="b"))
    assert recorder.buffered_count == 2
    assert recorder.recorded_count == 0

    assert recorder.flush() is True
    assert recorder.buffered_count == 0
    assert recorder.recorded_count == 2
    assert recorder.verify_chain() is True
    recorder.close()


def test_alert_callback_failure_never_escapes(tmp_path, monkeypatch):
    path = tmp_path / "books.jsonl"

    def bad_alert(message: str) -> None:
        raise RuntimeError("alert sink down")

    recorder = SnapshotRecorder(
        path, max_buffer_size=0, on_alert=bad_alert
    )

    def boom(line: bytes) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(recorder, "_write_line_locked", boom)
    assert recorder.record(make_snapshot()) is False
    assert recorder.dropped_count == 1
    recorder.close()


def test_fsync_failure_does_not_fail_the_append(tmp_path, monkeypatch):
    path = tmp_path / "books.jsonl"
    monkeypatch.setattr(
        recorder_module.os,
        "fsync",
        lambda fd: (_ for _ in ()).throw(OSError("fsync failed")),
    )
    recorder = SnapshotRecorder(path, fsync_interval=1)
    assert recorder.record(make_snapshot()) is True
    assert recorder.recorded_count == 1
    assert recorder.error_count == 1
    assert recorder.verify_chain() is True
    recorder.close()


def test_record_after_close_is_non_fatal(tmp_path):
    path = tmp_path / "books.jsonl"
    recorder = SnapshotRecorder(path)
    recorder.close()
    assert recorder.record(make_snapshot()) is False
    assert recorder.error_count == 1
    assert recorder.recorded_count == 0


def test_counters_are_read_only(tmp_path):
    path = tmp_path / "books.jsonl"
    with SnapshotRecorder(path) as recorder:
        for name in (
            "recorded_count",
            "dropped_count",
            "error_count",
            "clock_skew_count",
            "buffered_count",
        ):
            with pytest.raises(AttributeError):
                setattr(recorder, name, 1)


# ---------------------------------------------------------------------------
# Constructor validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fsync_interval": 0},
        {"fsync_interval": -1},
        {"fsync_interval": True},
        {"fsync_interval": 1.5},
        {"max_bytes": 0},
        {"max_bytes": True},
        {"max_bytes": 1.5},
        {"max_buffer_size": -1},
        {"max_buffer_size": True},
        {"max_buffer_size": 1.5},
        {"on_alert": 123},
    ],
)
def test_constructor_rejects_invalid_limits(tmp_path, kwargs):
    with pytest.raises((ValueError, TypeError)):
        SnapshotRecorder(tmp_path / "books.jsonl", **kwargs)


def test_constructor_rejects_a_directory_path(tmp_path):
    with pytest.raises(ValueError, match="not a file"):
        SnapshotRecorder(tmp_path)
