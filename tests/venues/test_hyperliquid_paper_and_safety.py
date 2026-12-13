"""SPEC-W6-02 — offline tests for the Hyperliquid read-only paper venue.

Every test here is fully offline: the collector's transport is always an
injected fake and the repository-wide conftest additionally blocks nonlocal
sockets.  The five pinned test IDs cover the read-only collector, the
delta-neutral funding-arb plan/simulator, the maker-limit breakout
plan/simulator, and the hard no-mainnet-write safety guard.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import json
import re
import socket
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import src.venues.hyperliquid_paper as hl
from src.edge import SymbolCostModel
from src.intel.recorder import CLOCK_SKEW_THRESHOLD_SECONDS, BookSnapshot

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = Path(__file__).parent / "fixtures" / "venue_protocols_verified.json"
SOURCE_PATH = PROJECT_ROOT / "src" / "venues" / "hyperliquid_paper.py"
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _load_fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _exchange_ts_from_ms(value: int) -> datetime:
    seconds, milliseconds = divmod(value, 1000)
    return datetime.fromtimestamp(seconds, tz=timezone.utc) + timedelta(
        milliseconds=milliseconds
    )


def _meta_response(sample: dict) -> list:
    return [
        {"universe": [{"name": coin, "szDecimals": 5} for coin in sample]},
        [dict(context) for context in sample.values()],
    ]


def _book_payload(
    coin: str, mid: float, time_ms: int, *, tick: float = 0.5
) -> dict:
    return {
        "coin": coin,
        "time": time_ms,
        "levels": [
            [
                {"px": str(mid - tick), "sz": "1.0", "n": 1},
                {"px": str(mid - 3.0 * tick), "sz": "2.0", "n": 2},
            ],
            [
                {"px": str(mid + tick), "sz": "1.0", "n": 1},
                {"px": str(mid + 3.0 * tick), "sz": "2.0", "n": 2},
            ],
        ],
    }


def _fixture_transport(fixture: dict, books: dict | None = None):
    sample = fixture["hyperliquid"]["meta_and_asset_ctxs_sample"]
    book_payloads = {"BTC": fixture["hyperliquid"]["l2_book_btc_sample"]}
    if books:
        book_payloads.update(books)

    def transport(url, payload, timeout):
        assert url == hl.HYPERLIQUID_INFO_URL
        if payload["type"] == "metaAndAssetCtxs":
            return _meta_response(sample)
        if payload["type"] == "l2Book":
            return book_payloads[payload["coin"]]
        raise AssertionError(f"unexpected information type {payload['type']!r}")

    return transport


def _make_snapshot(
    *,
    symbol: str = "BTC",
    mid_price: float = 100.0,
    mark_price: float = 100.0,
    funding_hourly: float = 0.30 / (24.0 * 365.0),
    spread_bps: float = 2.0,
) -> hl.HlMarketSnapshot:
    bid = mid_price * (1.0 - spread_bps / 2.0 / 1e4)
    ask = mid_price * (1.0 + spread_bps / 2.0 / 1e4)
    exchange_ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    received_at = exchange_ts + timedelta(milliseconds=250)
    bids = ((bid, 1.0), (bid - 1.0, 2.0))
    asks = ((ask, 1.0), (ask + 1.0, 2.0))
    book = BookSnapshot(
        venue="hyperliquid",
        market_id=symbol,
        exchange_ts=exchange_ts,
        received_at=received_at,
        bids=bids,
        asks=asks,
        checksum="c" * 64,
        raw_hash="a" * 64,
    )
    return hl.HlMarketSnapshot(
        symbol=symbol,
        exchange_ts=exchange_ts,
        received_at=received_at,
        clock_skew_seconds=0.25,
        clock_skew_flagged=False,
        mark_price=mark_price,
        mid_price=mid_price,
        bid=bid,
        ask=ask,
        funding_hourly=funding_hourly,
        funding_apr=funding_hourly * 24.0 * 365.0,
        open_interest=1_000.0,
        book=book,
    )


# Removed obsolete MakerBreakout / FundingArb planner tests (deleted in 70d6b74).


# ---------------------------------------------------------------------------
# 1. Read-only collector
# ---------------------------------------------------------------------------


def test_readonly_collector_parses_verified_fixture_skew_and_rejects_malformed():
    fixture = _load_fixture()
    sample = fixture["hyperliquid"]["meta_and_asset_ctxs_sample"]
    book_payload = fixture["hyperliquid"]["l2_book_btc_sample"]
    exchange_ts = _exchange_ts_from_ms(book_payload["time"])
    received_at = exchange_ts + timedelta(seconds=2.0)
    seen: list[tuple[str, dict, float]] = []

    def transport(url, payload, timeout):
        seen.append((url, dict(payload), timeout))
        if payload["type"] == "metaAndAssetCtxs":
            return _meta_response(sample)
        return book_payload

    collector = hl.HyperliquidReadOnlyCollector(
        transport=transport, clock=lambda: received_at
    )
    snapshots = collector.fetch_snapshots(["BTC"])

    assert len(snapshots) == 1
    snapshot = snapshots[0]
    assert snapshot.symbol == "BTC"
    assert snapshot.mark_price == pytest.approx(43854.0)
    assert snapshot.bid == pytest.approx(43855.0)
    assert snapshot.ask == pytest.approx(43856.0)
    assert snapshot.mid_price == pytest.approx(43855.5)
    assert snapshot.bid <= snapshot.mid_price <= snapshot.ask
    assert snapshot.mid_price != pytest.approx(float(sample["BTC"]["midPx"]))
    assert snapshot.funding_hourly == pytest.approx(0.0000125)
    assert snapshot.funding_apr == pytest.approx(0.0000125 * 24.0 * 365.0)
    assert snapshot.open_interest == pytest.approx(51791.1958000001)
    assert snapshot.exchange_ts == exchange_ts
    assert snapshot.received_at == received_at
    assert snapshot.clock_skew_seconds == pytest.approx(2.0)
    assert snapshot.clock_skew_flagged is False

    assert snapshot.book.venue == "hyperliquid"
    assert snapshot.book.market_id == "BTC"
    assert snapshot.book.exchange_ts == exchange_ts
    assert snapshot.book.received_at == received_at
    assert snapshot.book.bids[0] == pytest.approx((43855.0, 8.19504))
    assert snapshot.book.asks[0] == pytest.approx((43856.0, 6.80366))
    assert HEX64.fullmatch(snapshot.book.checksum)
    assert HEX64.fullmatch(snapshot.book.raw_hash)

    assert {payload["type"] for _, payload, _ in seen} == {
        "metaAndAssetCtxs",
        "l2Book",
    }
    assert all(url == hl.HYPERLIQUID_INFO_URL for url, _, _ in seen)
    assert all(timeout == 15.0 for _, _, timeout in seen)

    # The offline injection point accepts the documented three-argument call
    # shape and the common short two-argument fake without retrying failures.
    def short_transport(url, payload):
        assert url == hl.HYPERLIQUID_INFO_URL
        if payload["type"] == "metaAndAssetCtxs":
            return _meta_response(sample)
        return book_payload

    short = hl.HyperliquidReadOnlyCollector(
        transport=short_transport, clock=lambda: received_at
    ).fetch_snapshots(["BTC"])
    assert len(short) == 1
    assert short[0].mid_price == pytest.approx(43855.5)

    # A future venue stamp is preserved verbatim (never clamped) and flagged.
    future_clock = exchange_ts - timedelta(seconds=7.0)
    negative = hl.HyperliquidReadOnlyCollector(
        transport=_fixture_transport(fixture), clock=lambda: future_clock
    ).fetch_snapshots(["BTC"])[0]
    assert negative.received_at == future_clock
    assert negative.received_at < negative.exchange_ts
    assert negative.clock_skew_seconds == pytest.approx(-7.0)
    assert negative.clock_skew_flagged is True
    assert negative.book.received_at == future_clock
    assert negative.book.exchange_ts == exchange_ts

    # The Wave 3 threshold is strict: exactly +5 s is not flagged, +5.1 s is.
    boundary = hl.HyperliquidReadOnlyCollector(
        transport=_fixture_transport(fixture),
        clock=lambda: exchange_ts + timedelta(seconds=CLOCK_SKEW_THRESHOLD_SECONDS),
    ).fetch_snapshots(["BTC"])[0]
    assert boundary.clock_skew_seconds == pytest.approx(
        CLOCK_SKEW_THRESHOLD_SECONDS
    )
    assert boundary.clock_skew_flagged is False
    late = hl.HyperliquidReadOnlyCollector(
        transport=_fixture_transport(fixture),
        clock=lambda: exchange_ts + timedelta(seconds=5.1),
    ).fetch_snapshots(["BTC"])[0]
    assert late.clock_skew_flagged is True

    # -- malformed payloads: every path raises, never a partial snapshot ----
    def collect(book, *, meta=None, symbols=("BTC",)):
        meta_payload = _meta_response(sample) if meta is None else meta

        def transport(_url, payload, _timeout):
            if payload["type"] == "metaAndAssetCtxs":
                return meta_payload
            return book

        return hl.HyperliquidReadOnlyCollector(
            transport=transport, clock=lambda: received_at
        ).fetch_snapshots(list(symbols))

    crossed = copy.deepcopy(book_payload)
    crossed["levels"][0][0]["px"] = "43857.0"
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(crossed)

    nan_price = copy.deepcopy(book_payload)
    nan_price["levels"][1][0]["px"] = "NaN"
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(nan_price)

    missing_side = copy.deepcopy(book_payload)
    missing_side["levels"] = [missing_side["levels"][0]]
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(missing_side)

    bad_time = copy.deepcopy(book_payload)
    bad_time["time"] = "1796548078539"
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(bad_time)

    huge_time = copy.deepcopy(book_payload)
    huge_time["time"] = 10**30
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(huge_time)

    with pytest.raises(hl.HyperliquidPayloadError):
        collect(book_payload, meta=[{"universe": []}, []])

    broken_meta = _meta_response(sample)
    broken_meta[1][0] = {"funding": "0.0000125", "markPx": "NaN"}
    with pytest.raises(hl.HyperliquidPayloadError):
        collect(book_payload, meta=broken_meta)

    # BTC parses, then ETH is crossed: the whole call still fails with zero
    # snapshots returned, proving there is no partial result.
    eth_crossed = _book_payload("ETH", 1394.25, book_payload["time"])
    eth_crossed["levels"][0][0]["px"] = "1395.0"
    mixed = _fixture_transport(fixture, books={"ETH": eth_crossed})
    with pytest.raises(hl.HyperliquidPayloadError):
        hl.HyperliquidReadOnlyCollector(
            transport=mixed, clock=lambda: received_at
        ).fetch_snapshots(["BTC", "ETH"])

    with pytest.raises(hl.HyperliquidEndpointError):
        hl.HyperliquidReadOnlyCollector(
            transport=lambda *_: (_ for _ in ()).throw(RuntimeError("offline")),
            clock=lambda: received_at,
        ).fetch_snapshots(["BTC"])

    with pytest.raises(hl.HyperliquidPayloadError):
        hl.HyperliquidReadOnlyCollector(
            transport=lambda *_: "not-json", clock=lambda: received_at
        ).fetch_snapshots(["BTC"])

    # -- URL / payload type allow-lists fail closed -------------------------
    assert hl.HYPERLIQUID_ALLOWED_URLS == frozenset({hl.HYPERLIQUID_INFO_URL})
    assert hl.validate_hyperliquid_url(hl.HYPERLIQUID_INFO_URL) == (
        hl.HYPERLIQUID_INFO_URL
    )
    for bad_url in (
        "https://api.hyperliquid.xyz/exchange",
        "http://api.hyperliquid.xyz/info",
        hl.HYPERLIQUID_INFO_URL + "/",
        hl.HYPERLIQUID_INFO_URL + "?coin=BTC",
        hl.HYPERLIQUID_INFO_URL + "/../exchange",
        " https://api.hyperliquid.xyz/info",
    ):
        with pytest.raises(hl.HyperliquidEndpointError):
            hl.validate_hyperliquid_url(bad_url)
    with pytest.raises(hl.HyperliquidEndpointError):
        hl.HyperliquidReadOnlyCollector(
            endpoint="https://api.hyperliquid.xyz/exchange"
        )

    assert hl.HYPERLIQUID_ALLOWED_INFO_TYPES == frozenset(
        {
            "metaAndAssetCtxs",
            "spotMetaAndAssetCtxs",
            "l2Book",
            "fundingHistory",
            "candleSnapshot",
        }
    )
    for good_type in (
        "metaAndAssetCtxs",
        "spotMetaAndAssetCtxs",
        "l2Book",
        "fundingHistory",
        "candleSnapshot",
    ):
        assert hl.validate_info_payload({"type": good_type}) == {
            "type": good_type
        }
    for bad_type in ("exchange", "order", "cancelOrder", "modifyOrder", "sign"):
        with pytest.raises(hl.HyperliquidPayloadError):
            hl.validate_info_payload({"type": bad_type})
    with pytest.raises(hl.HyperliquidPayloadError):
        hl.validate_info_payload({})


# ---------------------------------------------------------------------------
# 5. Hard no-mainnet-write safety guard
# ---------------------------------------------------------------------------


CLOSURE_TOKENS = (
    "PRIVATE_KEY",
    "Exchange(",
    "submit_order",
    "post_order",
    "eth_account",
    "py_clob_client",
)
FORBIDDEN_NAME_TOKENS = (
    "order",
    "exchange",
    "sign",
    "cancel",
    "modify",
    "private_key",
    "Exchange",
    "eth_account",
)
TIMESTAMP_FIELD_EXEMPTION = "exchange_ts"
ALLOWED_IMPORT_ROOTS = {
    "__future__",
    "collections",
    "dataclasses",
    "datetime",
    "hashlib",
    "inspect",
    "json",
    "math",
    "numbers",
    "typing",
    "urllib",
    "src",
}


def _name_hits(names) -> set[tuple[str, str]]:
    hits: set[tuple[str, str]] = set()
    for name in names:
        if name == TIMESTAMP_FIELD_EXEMPTION:
            # The verbatim Wave 3 timestamp field is mandated by SPEC-W6-02
            # itself. It is a read-only datetime value, never a callable.
            continue
        lowered = name.lower()
        for token in FORBIDDEN_NAME_TOKENS:
            if token.lower() in lowered:
                hits.add((name, token))
    return hits


def test_hyperliquid_hard_no_mainnet_write_ast_attr_and_url_allowlist(monkeypatch):
    source = SOURCE_PATH.read_text(encoding="utf-8")
    for token in CLOSURE_TOKENS:
        assert token not in source

    tree = ast.parse(source)
    assert not [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and any(token in node.value for token in CLOSURE_TOKENS)
    ]
    assert not [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "/exchange" in node.value
    ]

    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_roots.update(
                alias.name.split(".")[0] for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert imported_roots <= ALLOWED_IMPORT_ROOTS, imported_roots
    for forbidden_root in (
        "hyperliquid",
        "eth_account",
        "web3",
        "eth_keys",
        "coincurve",
        "py_clob_client",
        "requests",
    ):
        assert forbidden_root not in imported_roots

    defined_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            defined_names.add(node.name)
        elif isinstance(node, ast.Name):
            defined_names.add(node.id)
        elif isinstance(node, ast.Attribute):
            defined_names.add(node.attr)
        elif isinstance(node, ast.arg):
            defined_names.add(node.arg)
        elif isinstance(node, ast.keyword) and node.arg:
            defined_names.add(node.arg)
    assert _name_hits(defined_names) == set(), _name_hits(defined_names)

    # Runtime `dir()` guard over the module, the collector instance, the
    # snapshots and every plan/result type.
    snapshot = _make_snapshot()
    runtime_objects = {
        "module": hl,
        "collector": hl.HyperliquidReadOnlyCollector(),
        "snapshot": snapshot,
    }
    for label, runtime_object in runtime_objects.items():
        assert _name_hits(dir(runtime_object)) == set(), (
            label,
            _name_hits(dir(runtime_object)),
        )
    assert not callable(snapshot.exchange_ts)
    assert isinstance(snapshot.exchange_ts, datetime)
    # The mandated read-only timestamp field is the ONLY `exchange`-bearing
    # name on a snapshot; everything else is clean.
    assert [
        name for name in dir(snapshot) if "exchange" in name.lower()
    ] == ["exchange_ts"]

    # URL and information-type allow-lists are exact, not prefix matches.
    assert hl.HYPERLIQUID_ALLOWED_URLS == frozenset({hl.HYPERLIQUID_INFO_URL})
    assert hl.validate_hyperliquid_url(hl.HYPERLIQUID_INFO_URL) == (
        hl.HYPERLIQUID_INFO_URL
    )
    for bad_url in (
        "https://api.hyperliquid.xyz/exchange",
        "https://api.hyperliquid.xyz/info/../exchange",
        "https://api.hyperliquid.xyz/info/",
        "http://api.hyperliquid.xyz/info",
        "https://evil.example/info",
    ):
        with pytest.raises(hl.HyperliquidEndpointError):
            hl.validate_hyperliquid_url(bad_url)
    for bad_type in ("exchange", "order", "cancelOrder", "modifyOrder"):
        with pytest.raises(hl.HyperliquidPayloadError):
            hl.validate_info_payload({"type": bad_type})

    # Zero live sockets: the collector must work through injected transport
    # even while every socket / urlopen entry point is poisoned.
    fixture = _load_fixture()
    sample = fixture["hyperliquid"]["meta_and_asset_ctxs_sample"]
    fixture_book = fixture["hyperliquid"]["l2_book_btc_sample"]
    exchange_ts = _exchange_ts_from_ms(fixture_book["time"])

    def _forbidden_network(*_args, **_kwargs):
        raise AssertionError("test attempted a live network call")

    monkeypatch.setattr(socket.socket, "connect", _forbidden_network)
    monkeypatch.setattr(socket.socket, "connect_ex", _forbidden_network)
    monkeypatch.setattr(socket, "create_connection", _forbidden_network)
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_network)

    offline = hl.HyperliquidReadOnlyCollector(
        transport=_fixture_transport(fixture),
        clock=lambda: exchange_ts + timedelta(seconds=1.0),
    ).fetch_snapshots(["BTC"])
    assert len(offline) == 1
    assert offline[0].symbol == "BTC"

    # The default stdlib transport is exercised through an offline fake too:
    # its only requests are the allow-listed information reads.
    request_payloads: list[dict] = []

    class _FakeResponse:
        status = 200

        def getcode(self):
            return 200

        def read(self):
            body = request_payloads[-1]
            data = (
                _meta_response(sample)
                if body["type"] == "metaAndAssetCtxs"
                else fixture_book
            )
            return json.dumps(data).encode("utf-8")

        def close(self):
            return None

    def _fake_urlopen(request, timeout=None):
        assert timeout == 15.0
        assert request.full_url == hl.HYPERLIQUID_INFO_URL
        request_payloads.append(json.loads(request.data.decode("utf-8")))
        return _FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    default_transport = hl.HyperliquidReadOnlyCollector(
        clock=lambda: exchange_ts + timedelta(seconds=1.0)
    ).fetch_snapshots(["BTC"])
    assert len(default_transport) == 1
    assert default_transport[0].mid_price == pytest.approx(43855.5)
    assert [payload["type"] for payload in request_payloads] == [
        "metaAndAssetCtxs",
        "l2Book",
    ]
    assert all(
        payload["type"] in hl.HYPERLIQUID_ALLOWED_INFO_TYPES
        for payload in request_payloads
    )

    # No SQLite/database artifact is produced by this offline suite.
    assert not list((PROJECT_ROOT / "tests" / "venues").rglob("*.db"))


# ---------------------------------------------------------------------------
# SPEC-W7-07k: verbatim wire coins + per-coin fault isolation
# ---------------------------------------------------------------------------


def _w707k_meta(sample: dict) -> list:
    return [
        {"universe": [{"name": coin, "szDecimals": 5} for coin in sample]},
        [dict(context) for context in sample.values()],
    ]


def _w707k_book(coin: str, mid: float, time_ms: int, tick: float) -> dict:
    return {
        "coin": coin,
        "time": time_ms,
        "levels": [
            [
                {"px": str(mid - tick), "sz": "1.0", "n": 1},
                {"px": str(mid - 3.0 * tick), "sz": "2.0", "n": 2},
            ],
            [
                {"px": str(mid + tick), "sz": "1.0", "n": 1},
                {"px": str(mid + 3.0 * tick), "sz": "2.0", "n": 2},
            ],
        ],
    }


def test_w7_07k_verbatim_wire_coins_and_isolated_partial():
    time_ms = 1_700_000_000_000
    exchange_ts = _exchange_ts_from_ms(time_ms)
    received_at = exchange_ts + timedelta(milliseconds=250)
    sample = {
        "BTC": {
            "markPx": "60000",
            "midPx": "60000",
            "oraclePx": "60000",
            "prevDayPx": "59000",
            "funding": "0.0000125",
            "openInterest": "10000",
        },
        "kPEPE": {
            "markPx": "0.00001",
            "midPx": "0.00001",
            "oraclePx": "0.00001",
            "prevDayPx": "0.00001",
            "funding": "0.0000125",
            "openInterest": "1000000000000",
        },
    }
    books = {
        "BTC": _w707k_book("BTC", 60000.0, time_ms, 0.5),
        "kPEPE": _w707k_book("kPEPE", 0.00001, time_ms, 0.000001),
    }
    wire_coins: list[str] = []

    def transport(url, payload, timeout):
        assert url == hl.HYPERLIQUID_INFO_URL
        if payload["type"] == "metaAndAssetCtxs":
            return _w707k_meta(sample)
        if payload["type"] == "l2Book":
            wire_coins.append(str(payload["coin"]))
            return books[payload["coin"]]
        raise AssertionError(f"unexpected type {payload['type']!r}")

    collector = hl.HyperliquidReadOnlyCollector(
        transport=transport, clock=lambda: received_at
    )
    # Mapping-shape parser preserves verbatim keys.
    parsed_map = hl._parse_meta_and_asset_contexts(dict(sample))
    assert set(parsed_map) == {"BTC", "kPEPE"}
    # Discovery preserves verbatim wire names.
    discovered = collector.discover_liquid_coins(min_oi_usd=1000.0)
    assert set(discovered) == {"BTC", "kPEPE"}
    assert "kPEPE" in discovered
    # Case-insensitive resolution: lowercase BTC + mixed-case input.
    snaps = collector.fetch_snapshots(["btc", "KPEPE"])
    assert [s.symbol for s in snaps] == ["BTC", "kPEPE"]
    assert wire_coins[-2:] == ["BTC", "kPEPE"]
    # Duplicate case variants collapse to one wire snapshot.
    one = collector.fetch_snapshots(["KPEPE", "kpepe", "kPEPE"])
    assert len(one) == 1 and one[0].symbol == "kPEPE"

    # Isolated partial failure: KPEPE book raises, BTC still succeeds.
    def flaky_transport(url, payload, timeout):
        assert url == hl.HYPERLIQUID_INFO_URL
        if payload["type"] == "metaAndAssetCtxs":
            return _w707k_meta(sample)
        if payload["type"] == "l2Book":
            if payload["coin"] == "kPEPE":
                raise RuntimeError("kPEPE book down")
            return books[payload["coin"]]
        raise AssertionError(f"unexpected type {payload['type']!r}")

    flaky = hl.HyperliquidReadOnlyCollector(
        transport=flaky_transport, clock=lambda: received_at
    )
    healthy, errors = flaky.fetch_snapshots_isolated(["BTC", "kPEPE"])
    assert [s.symbol for s in healthy] == ["BTC"]
    assert set(errors) == {"kPEPE"}
    assert "RuntimeError" in errors["kPEPE"]
    # Strict path still aborts on the same failure.
    with pytest.raises(hl.HyperliquidEndpointError):
        flaky.fetch_snapshots(["BTC", "kPEPE"])

    # Funding history: mixed-case wire preserved, lowercase normalizes.
    funding_seen: list[str] = []
    start_ms = time_ms
    end_ms = time_ms + 3_600_000

    def funding_transport(url, payload, timeout):
        funding_seen.append(str(payload["coin"]))
        coin = str(payload["coin"])
        return [
            {
                "coin": coin,
                "time": start_ms + index * 600_000,
                "fundingRate": "0.0000125",
            }
            for index in range(3)
        ]

    fcollector = hl.HyperliquidReadOnlyCollector(transport=funding_transport)
    pts = fcollector.fetch_funding_history("kPEPE", start_ms, end_ms)
    assert funding_seen == ["kPEPE"]
    assert all(p.coin == "kPEPE" for p in pts)
    pts2 = fcollector.fetch_funding_history("btc", start_ms, end_ms)
    assert funding_seen[-1] == "BTC"
    assert all(p.coin == "BTC" for p in pts2)
    assert hl.FundingHistoryPoint(
        coin="kPEPE", time_ms=start_ms, funding_rate=0.0001
    ).coin == "kPEPE"
    assert hl.FundingHistoryPoint(
        coin="btc", time_ms=start_ms, funding_rate=0.0001
    ).coin == "BTC"

    # Candles: wire coin preserved / normalized the same way.
    candle_seen: list[str] = []

    def candle_transport(url, payload, timeout):
        coin = str(payload["req"]["coin"])
        candle_seen.append(coin)
        return [{"coin": coin, "open": "1", "high": "1", "low": "1", "close": "1", "time": start_ms}]

    ccollector = hl.HyperliquidReadOnlyCollector(transport=candle_transport)
    ccollector.fetch_candles("kPEPE", interval="1d", start_ms=start_ms, end_ms=end_ms)
    ccollector.fetch_candles("btc", interval="1d", start_ms=start_ms, end_ms=end_ms)
    assert candle_seen == ["kPEPE", "BTC"]
