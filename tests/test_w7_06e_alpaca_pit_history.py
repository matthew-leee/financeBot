"""SPEC-W7-06e offline tests: real Alpaca + SEC EDGAR PIT history fetcher.

100% offline.  Every SEC and Alpaca call is injected; an autouse fixture makes
``urllib.request.urlopen`` fail hard, proving pytest never opens a socket.
Adversarial cases cover true ``acceptanceDateTime`` PIT stamps, the
``filingDate + 3d`` fallback (never same-day), distress 8-K vetoes, Form 4
clusters/rejections, hard-banned ETFs, universe floors, provenance/SHA-256,
direct Engine 3 replay round-trip, missing-credential fail-closed exit and the
AST zero-order/zero-secret guard.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


fetchpit = _load_module(
    "fetch_alpaca_pit_history_w706e",
    PROJECT_ROOT / "ops" / "fetch_alpaca_pit_history.py",
)
replays = _load_module(
    "run_w7_replays_w706e",
    PROJECT_ROOT / "ops" / "run_w7_replays.py",
)


@pytest.fixture(autouse=True)
def _forbid_network(monkeypatch):
    """Any accidental real network path fails the test immediately."""

    def _no_network(*_args, **_kwargs):
        raise AssertionError("pytest must never open a network socket")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _sessions(start: date, count: int) -> list[date]:
    out: list[date] = []
    cursor = start
    while len(out) < count:
        if cursor.weekday() < 5:
            out.append(cursor)
        cursor += timedelta(days=1)
    return out


def _stamp(day: date, hour: int = 0, minute: int = 0) -> str:
    return datetime.combine(day, dt_time(hour, minute), tzinfo=UTC).isoformat()


def _make_bars(
    days,
    *,
    base: float = 50.0,
    gap_days=(),
    low_price: bool = False,
    illiquid: bool = False,
):
    """Deterministic OHLCV with variable overnight gaps and a rising trend."""
    gap_days = set(gap_days)
    bars: list[dict[str, object]] = []
    previous_close = base
    for index, day in enumerate(days):
        if low_price:
            open_price = close = 2.0
            volume = 1_500_000.0
        else:
            if day in gap_days:
                gap = 0.05
                close_multiplier = 0.995
                volume = 3_000_000.0
            else:
                # Non-zero, alternating gap history so the PEAD z-score is
                # computable without any forward-looking data.
                gap = 0.0005 + 0.002 * ((((index * 37) % 11) - 5) / 5.0)
                close_multiplier = 1.001
                volume = 10_000.0 if illiquid else 1_000_000.0
            open_price = previous_close * (1.0 + gap)
            close = open_price * close_multiplier
        high = max(open_price, close) * 1.01
        low = min(open_price, close) * 0.99
        bars.append(
            {
                "timestamp": _stamp(day),
                "open": open_price,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
            }
        )
        previous_close = close
    return bars


def _make_sgov(days, *, start_price: float = 100.0):
    bars = []
    for index, day in enumerate(days):
        close = start_price + 0.001 * index
        bars.append(
            {
                "timestamp": _stamp(day),
                "open": close - 0.0005,
                "high": close,
                "low": close - 0.0005,
                "close": close,
                "volume": 1_000.0,
            }
        )
    return bars


def _submissions(entries):
    keys = (
        "form",
        "filingDate",
        "accessionNumber",
        "acceptanceDateTime",
        "items",
        "primaryDocument",
    )
    recent = {key: [entry.get(key, "") for entry in entries] for key in keys}
    return {"filings": {"recent": recent}}


def _form4_xml(
    *,
    owner_cik: str,
    name: str,
    transaction_date: str = "2026-01-09",
    code: str = "P",
    shares: float = 1000.0,
    price: float = 75.0,
    officer: bool = True,
    director: bool = True,
    tenb5_1: bool = False,
    issuer_cik: str = "0000001234",
) -> bytes:
    return f"""<?xml version="1.0"?>
<ownershipDocument>
  <issuer>
    <issuerCik>{issuer_cik}</issuerCik>
    <issuerName>Mid Cap Inc.</issuerName>
  </issuer>
  <reportingOwner>
    <reportingOwnerId>
      <rptOwnerCik>{owner_cik}</rptOwnerCik>
      <rptOwnerName>{name}</rptOwnerName>
    </reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>{1 if director else 0}</isDirector>
      <isOfficer>{1 if officer else 0}</isOfficer>
      <officerTitle>{"Chief Executive Officer" if officer else ""}</officerTitle>
    </reportingOwnerRelationship>
  </reportingOwner>
  <aff10b5One>{1 if tenb5_1 else 0}</aff10b5One>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>{transaction_date}</value></transactionDate>
      <transactionCode>{code}</transactionCode>
      <transactionShares><value>{shares}</value></transactionShares>
      <transactionPricePerShare><value>{price}</value></transactionPricePerShare>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>
""".encode("utf-8")


def _sec_transport(tickers, submissions_by_cik, *, form4_by_url=None, calls=None):
    """Fake read-only SEC transport keyed by the real allow-listed URLs."""
    form4_by_url = form4_by_url or {}
    calls = calls if calls is not None else []

    def transport(url, headers):
        calls.append((url, dict(headers)))
        if url == fetchpit.SEC_TICKERS_URL:
            return json.dumps(tickers).encode("utf-8")
        match = re.fullmatch(
            r"https://data\.sec\.gov/submissions/CIK(\d{10})\.json", url
        )
        if match:
            payload = submissions_by_cik.get(match.group(1), _submissions([]))
            return json.dumps(payload).encode("utf-8")
        if url in form4_by_url:
            return form4_by_url[url]
        raise AssertionError(f"unexpected SEC URL in test: {url}")

    return transport, calls


def _bars_fetcher(bars_by_symbol, *, calls=None):
    calls = calls if calls is not None else []

    def fetch(symbols, start, end):
        calls.append(tuple(symbols))
        return {
            symbol: bars_by_symbol[symbol]
            for symbol in symbols
            if symbol in bars_by_symbol
        }

    return fetch, calls


def _base_scenario():
    days = _sessions(date(2025, 9, 1), 180)
    assert date(2026, 1, 6) in days
    bars = _make_bars(days, gap_days=(date(2026, 1, 6),))
    sgov = _make_sgov(days)
    return days, bars, sgov


def _build_dataset(*, symbols=("MID1",), include_form4=False):
    days, bars, sgov = _base_scenario()
    submissions = _submissions(
        [
            {
                "form": "8-K",
                "filingDate": "2026-01-05",
                "accessionNumber": "0000000001-26-000001",
                "acceptanceDateTime": "2026-01-05T21:00:00.000Z",
                "items": "2.02",
                "primaryDocument": "a.htm",
            },
            {
                "form": "8-K",
                "filingDate": "2026-01-07",
                "accessionNumber": "0000000001-26-000002",
                "acceptanceDateTime": "2026-01-07T15:00:00.000Z",
                "items": "1.01",
                "primaryDocument": "b.htm",
            },
        ]
    )
    tickers = {"0": {"ticker": "MID1", "cik_str": 1234}}
    transport, _calls = _sec_transport(tickers, {"0000001234": submissions})
    fetcher, _bar_calls = _bars_fetcher({"MID1": bars, "SGOV": sgov})
    return fetchpit.build_alpaca_pit_dataset(
        symbols=list(symbols),
        days=400,
        include_form4=include_form4,
        bars_fetcher=fetcher,
        sec_transport=transport,
        now=datetime(2026, 3, 1, tzinfo=UTC),
        sleep_fn=lambda _seconds: None,
    )


# ---------------------------------------------------------------------------
# SEC EDGAR extraction
# ---------------------------------------------------------------------------


def test_sec_8k_pead_and_material_events_use_true_acceptance_timestamps():
    days, bars, _sgov = _base_scenario()
    submissions = _submissions(
        [
            {
                "form": "8-K",
                "filingDate": "2026-01-05",
                "accessionNumber": "0000000001-26-000001",
                "acceptanceDateTime": "2026-01-05T21:00:00.000Z",
                "items": "2.02",
            },
            {
                "form": "8-K",
                "filingDate": "2026-01-07",
                "accessionNumber": "0000000001-26-000002",
                "acceptanceDateTime": "2026-01-07T15:00:00.000Z",
                "items": "1.01",
            },
        ]
    )
    events = fetchpit.extract_pit_catalyst_events(
        "MID1",
        submissions,
        bars,
        window_start=datetime(2025, 9, 1, tzinfo=UTC),
        window_end=datetime(2026, 3, 1, tzinfo=UTC),
        cik="0000001234",
    )
    by_type = {event["catalyst_type"]: event for event in events}
    assert set(by_type) == {"pead", "material_8k"}

    pead = by_type["pead"]
    assert pead["available_at"] == "2026-01-05T21:00:00+00:00"
    # Decision is the 2026-01-06 session close: the gap/rvol are known then.
    assert pead["decision_time"] == "2026-01-06T22:00:00+00:00"
    assert pead["hold_days_min"] == 20
    assert pead["hold_days_max"] == 60
    assert pead["trailing_stop_atr_mult"] == 2.0
    assert pead["expected_return"] > 0.0
    assert pead["metadata"]["pead_gap_z"] > 0.0
    assert pead["metadata"]["rvol"] == pytest.approx(3.0)
    assert pead["metadata"]["accession"] == "0000000001-26-000001"

    material = by_type["material_8k"]
    assert material["available_at"] == "2026-01-07T15:00:00+00:00"
    # Accepted during the session, so the decision waits for the next close.
    assert material["decision_time"] == "2026-01-08T22:00:00+00:00"
    assert material["hold_days_max"] == 20
    assert material["trailing_stop_atr_mult"] == 2.0
    assert material["metadata"]["items"] == ["1.01"]
    assert material["metadata"]["accession"] == "0000000001-26-000002"

    for event in events:
        available = datetime.fromisoformat(event["available_at"])
        decision = datetime.fromisoformat(event["decision_time"])
        assert available.tzinfo is not None
        assert decision.tzinfo is not None
        assert available <= decision
        assert event["symbol"] not in fetchpit.HARD_BANNED_CATALYST_SYMBOLS


def test_missing_acceptance_uses_plus_three_day_fallback_never_same_day():
    days, bars, _sgov = _base_scenario()
    submissions = _submissions(
        [
            {
                "form": "8-K",
                "filingDate": "2026-01-05",
                "accessionNumber": "0000000001-26-000003",
                "acceptanceDateTime": "",
                "items": "1.01",
            }
        ]
    )
    events = fetchpit.extract_pit_catalyst_events(
        "MID1",
        submissions,
        bars,
        window_start=datetime(2025, 9, 1, tzinfo=UTC),
        window_end=datetime(2026, 3, 1, tzinfo=UTC),
        cik="0000001234",
    )
    assert len(events) == 1
    material = events[0]
    assert material["catalyst_type"] == "material_8k"
    assert material["available_at"] == "2026-01-08T00:00:00+00:00"
    assert material["available_at"][:10] != "2026-01-05"
    assert material["decision_time"] >= material["available_at"]


def test_future_acceptance_timestamp_is_not_knowable_and_is_rejected():
    days, bars, _sgov = _base_scenario()
    submissions = _submissions(
        [
            {
                "form": "8-K",
                "filingDate": "2030-01-02",
                "accessionNumber": "0000000001-30-000001",
                "acceptanceDateTime": "2030-01-02T21:00:00.000Z",
                "items": "1.01",
            }
        ]
    )
    events = fetchpit.extract_pit_catalyst_events(
        "MID1",
        submissions,
        bars,
        window_start=datetime(2025, 9, 1, tzinfo=UTC),
        window_end=datetime(2030, 3, 1, tzinfo=UTC),
        cik="0000001234",
        retrieved_at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    assert events == []


def test_missing_accession_or_filing_date_is_rejected_fail_closed():
    days, bars, _sgov = _base_scenario()
    submissions = _submissions(
        [
            {
                "form": "8-K",
                "filingDate": "",
                "accessionNumber": "0000000001-26-000004",
                "acceptanceDateTime": "",
                "items": "1.01",
            },
            {
                "form": "8-K",
                "filingDate": "2026-01-05",
                "accessionNumber": "",
                "acceptanceDateTime": "2026-01-05T21:00:00.000Z",
                "items": "1.01",
            },
        ]
    )
    events = fetchpit.extract_pit_catalyst_events(
        "MID1",
        submissions,
        bars,
        window_start=datetime(2025, 9, 1, tzinfo=UTC),
        window_end=datetime(2026, 3, 1, tzinfo=UTC),
        cik="0000001234",
    )
    assert events == []


@pytest.mark.parametrize("item", ["1.01", "2.01", "5.02"])
def test_material_8k_items_1_01_2_01_5_02_emit(item):
    days, bars, _sgov = _base_scenario()
    submissions = _submissions(
        [
            {
                "form": "8-K",
                "filingDate": "2026-01-12",
                "accessionNumber": "0000000001-26-000030",
                "acceptanceDateTime": "2026-01-12T21:00:00.000Z",
                "items": item,
            }
        ]
    )
    events = fetchpit.extract_pit_catalyst_events(
        "MID1",
        submissions,
        bars,
        window_start=datetime(2025, 9, 1, tzinfo=UTC),
        window_end=datetime(2026, 3, 1, tzinfo=UTC),
        cik="0000001234",
    )
    assert len(events) == 1
    assert events[0]["catalyst_type"] == "material_8k"
    assert events[0]["metadata"]["items"] == [item]
    assert events[0]["available_at"] == "2026-01-12T21:00:00+00:00"
    assert events[0]["decision_time"] == "2026-01-13T22:00:00+00:00"


def test_pead_requires_both_four_percent_gap_and_two_x_rvol():
    days, bars, _sgov = _base_scenario()
    submissions = _submissions(
        [
            {
                "form": "8-K",
                "filingDate": "2026-01-05",
                "accessionNumber": "0000000001-26-000040",
                "acceptanceDateTime": "2026-01-05T21:00:00.000Z",
                "items": "2.02",
            }
        ]
    )
    reaction_index = next(
        index for index, bar in enumerate(bars) if bar["timestamp"].startswith("2026-01-06")
    )

    def _extract(mutated):
        return fetchpit.extract_pit_catalyst_events(
            "MID1",
            submissions,
            mutated,
            window_start=datetime(2025, 9, 1, tzinfo=UTC),
            window_end=datetime(2026, 3, 1, tzinfo=UTC),
            cik="0000001234",
        )

    small_gap = [dict(bar) for bar in bars]
    previous_close = small_gap[reaction_index - 1]["close"]
    small_gap[reaction_index]["open"] = previous_close * 1.02
    small_gap[reaction_index]["high"] = max(
        small_gap[reaction_index]["open"], small_gap[reaction_index]["close"]
    ) * 1.01
    small_gap[reaction_index]["low"] = min(
        small_gap[reaction_index]["open"], small_gap[reaction_index]["close"]
    ) * 0.99
    assert not any(
        event["catalyst_type"] == "pead" for event in _extract(small_gap)
    )

    low_rvol = [dict(bar) for bar in bars]
    low_rvol[reaction_index]["volume"] = 1_500_000.0
    assert not any(event["catalyst_type"] == "pead" for event in _extract(low_rvol))


def test_naive_bar_timestamp_is_rejected_before_any_event_is_emitted():
    days, bars, _sgov = _base_scenario()
    broken = [dict(bar) for bar in bars]
    broken[0]["timestamp"] = "2025-09-01T00:00:00"  # naive: fail closed
    with pytest.raises(fetchpit.PitHistoryError):
        fetchpit.extract_pit_catalyst_events(
            "MID1",
            _submissions([]),
            broken,
            window_start=datetime(2025, 9, 1, tzinfo=UTC),
            window_end=datetime(2026, 3, 1, tzinfo=UTC),
            cik="0000001234",
        )


def test_distress_8k_vetoes_material_and_form4_candidates():
    days, bars, _sgov = _base_scenario()
    material_filing = {
        "form": "8-K",
        "filingDate": "2026-01-12",
        "accessionNumber": "0000000001-26-000010",
        "acceptanceDateTime": "2026-01-12T21:00:00.000Z",
        "items": "1.01",
    }
    distress_filing = {
        "form": "8-K",
        "filingDate": "2026-01-10",
        "accessionNumber": "0000000001-26-000011",
        "acceptanceDateTime": "2026-01-10T15:00:00.000Z",
        "items": "1.03",
    }
    purchases = [
        {
            "insider_name": "Jane Officer",
            "insider_cik": "0000000001",
            "is_officer": True,
            "is_director": True,
            "is_10b5_1": False,
            "is_derivative": False,
            "transaction_code": "P",
            "transaction_date": "2026-01-09",
            "acceptance_time": "2026-01-12T21:00:00+00:00",
            "shares": 1000,
            "price_per_share": 75,
            "accession": "0000000001-26-000012",
        },
        {
            "insider_name": "John Director",
            "insider_cik": "0000000002",
            "is_officer": True,
            "is_director": True,
            "is_10b5_1": False,
            "is_derivative": False,
            "transaction_code": "P",
            "transaction_date": "2026-01-09",
            "acceptance_time": "2026-01-12T21:00:00+00:00",
            "shares": 1000,
            "price_per_share": 75,
            "accession": "0000000001-26-000013",
        },
    ]

    with_distress = fetchpit.extract_pit_catalyst_events(
        "MID1",
        _submissions([material_filing, distress_filing]),
        bars,
        window_start=datetime(2025, 9, 1, tzinfo=UTC),
        window_end=datetime(2026, 3, 1, tzinfo=UTC),
        cik="0000001234",
        form4_purchases=purchases,
    )
    assert with_distress == []

    same_filing = fetchpit.extract_pit_catalyst_events(
        "MID1",
        _submissions([{**material_filing, "items": "1.01,1.03"}]),
        bars,
        window_start=datetime(2025, 9, 1, tzinfo=UTC),
        window_end=datetime(2026, 3, 1, tzinfo=UTC),
        cik="0000001234",
    )
    assert same_filing == []

    clean = fetchpit.extract_pit_catalyst_events(
        "MID1",
        _submissions([material_filing]),
        bars,
        window_start=datetime(2025, 9, 1, tzinfo=UTC),
        window_end=datetime(2026, 3, 1, tzinfo=UTC),
        cik="0000001234",
        form4_purchases=purchases,
    )
    assert {event["catalyst_type"] for event in clean} == {
        "material_8k",
        "form4_cluster",
    }
    form4 = next(event for event in clean if event["catalyst_type"] == "form4_cluster")
    assert form4["metadata"]["distinct_insiders"] == 2
    assert form4["metadata"]["total_buy_usd"] == pytest.approx(150_000.0)
    assert form4["hold_days_max"] == 60
    assert form4["trailing_stop_atr_mult"] == 2.5


# ---------------------------------------------------------------------------
# Form 4 XML fetch / cluster
# ---------------------------------------------------------------------------


def _form4_scenario(
    *,
    second_xml=None,
    first_xml=None,
):
    days, bars, _sgov = _base_scenario()
    entries = [
        {
            "form": "4",
            "filingDate": "2026-01-12",
            "accessionNumber": "0000000001-26-000021",
            "acceptanceDateTime": "2026-01-12T21:00:00.000Z",
            "items": "",
            "primaryDocument": "xslF345X05/ownership1.xml",
        },
    ]
    if second_xml is not None:
        entries.append(
            {
                "form": "4",
                "filingDate": "2026-01-12",
                "accessionNumber": "0000000001-26-000022",
                "acceptanceDateTime": "2026-01-12T21:00:00.000Z",
                "items": "",
                "primaryDocument": "ownership2.xml",
            }
        )
    submissions = _submissions(entries)
    base_url = "https://www.sec.gov/Archives/edgar/data/1234/"
    form4_by_url = {
        base_url + "000000000126000021/ownership1.xml": first_xml
        or _form4_xml(owner_cik="0000000001", name="Jane Officer"),
    }
    if second_xml is not None:
        form4_by_url[
            base_url + "000000000126000022/ownership2.xml"
        ] = second_xml
    return days, bars, submissions, form4_by_url


def test_form4_xml_cluster_requires_two_officers_and_full_size():
    days, bars, submissions, form4_by_url = _form4_scenario(
        second_xml=_form4_xml(owner_cik="0000000002", name="John Director")
    )
    transport, calls = _sec_transport(
        {"0": {"ticker": "MID1", "cik_str": 1234}},
        {"0000001234": submissions},
        form4_by_url=form4_by_url,
    )
    purchases, errors = fetchpit.fetch_form4_purchases_for_symbol(
        symbol="MID1",
        submissions=submissions,
        cik="0000001234",
        transport=transport,
        sleep_fn=lambda _seconds: None,
        delay_seconds=fetchpit.SEC_MIN_REQUEST_DELAY_SECONDS,
        user_agent="financeBot research@financebot.local",
    )
    assert errors == []
    assert len(purchases) == 2
    assert all(purchase.transaction_code == "P" for purchase in purchases)
    assert sum(purchase.aggregate_usd for purchase in purchases) == pytest.approx(
        150_000.0
    )
    assert all(
        url.startswith("https://www.sec.gov/Archives/edgar/data/")
        for url, _headers in calls
    )

    events = fetchpit.extract_pit_catalyst_events(
        "MID1",
        submissions,
        bars,
        window_start=datetime(2025, 9, 1, tzinfo=UTC),
        window_end=datetime(2026, 3, 1, tzinfo=UTC),
        cik="0000001234",
        form4_purchases=purchases,
    )
    form4 = [event for event in events if event["catalyst_type"] == "form4_cluster"]
    assert len(form4) == 1
    assert form4[0]["metadata"]["distinct_insiders"] == 2
    assert form4[0]["metadata"]["total_buy_usd"] == pytest.approx(150_000.0)
    assert form4[0]["metadata"]["close"] > form4[0]["metadata"]["sma_20"]


def test_form4_rejects_single_insider_10b5_1_and_sale_filings():
    days, bars, _sgov = _base_scenario()
    window_start = datetime(2025, 9, 1, tzinfo=UTC)
    window_end = datetime(2026, 3, 1, tzinfo=UTC)

    def _events_for(first_xml, second_xml):
        _days, _bars, submissions, form4_by_url = _form4_scenario(
            first_xml=first_xml, second_xml=second_xml
        )
        transport, _calls = _sec_transport(
            {"0": {"ticker": "MID1", "cik_str": 1234}},
            {"0000001234": submissions},
            form4_by_url=form4_by_url,
        )
        purchases, _errors = fetchpit.fetch_form4_purchases_for_symbol(
            symbol="MID1",
            submissions=submissions,
            cik="0000001234",
            transport=transport,
            sleep_fn=lambda _seconds: None,
            delay_seconds=fetchpit.SEC_MIN_REQUEST_DELAY_SECONDS,
            user_agent="financeBot research@financebot.local",
        )
        return fetchpit.extract_pit_catalyst_events(
            "MID1",
            submissions,
            bars,
            window_start=window_start,
            window_end=window_end,
            cik="0000001234",
            form4_purchases=purchases,
        )

    single = _events_for(
        _form4_xml(owner_cik="0000000001", name="Solo Officer", shares=2000, price=75),
        None,
    )
    assert not any(event["catalyst_type"] == "form4_cluster" for event in single)

    tenb5 = _events_for(
        _form4_xml(owner_cik="0000000001", name="Jane Officer", tenb5_1=True),
        _form4_xml(owner_cik="0000000002", name="John Director", tenb5_1=True),
    )
    assert not any(event["catalyst_type"] == "form4_cluster" for event in tenb5)

    sales = _events_for(
        _form4_xml(owner_cik="0000000001", name="Jane Officer", code="S"),
        _form4_xml(owner_cik="0000000002", name="John Director", code="S"),
    )
    assert not any(event["catalyst_type"] == "form4_cluster" for event in sales)

    grants = _events_for(
        _form4_xml(
            owner_cik="0000000001",
            name="Jane Officer",
            code="P",
            officer=False,
            director=False,
        ),
        _form4_xml(
            owner_cik="0000000002",
            name="John Director",
            code="P",
            officer=False,
            director=False,
        ),
    )
    assert not any(event["catalyst_type"] == "form4_cluster" for event in grants)


def test_form4_cluster_requires_close_above_sma_20():
    days, _bars, _sgov = _base_scenario()
    downtrend: list[dict[str, object]] = []
    previous_close = 100.0
    for index, day in enumerate(days):
        gap = 0.002 * (((index % 7) - 3) / 3.0)
        open_price = previous_close * (1.0 + gap)
        close = open_price * 0.998
        downtrend.append(
            {
                "timestamp": _stamp(day),
                "open": open_price,
                "high": max(open_price, close) * 1.01,
                "low": min(open_price, close) * 0.99,
                "close": close,
                "volume": 1_000_000.0,
            }
        )
        previous_close = close
    purchases = [
        {
            "insider_name": "Jane Officer",
            "insider_cik": "0000000001",
            "is_officer": True,
            "is_director": True,
            "is_10b5_1": False,
            "is_derivative": False,
            "transaction_code": "P",
            "transaction_date": "2026-01-09",
            "acceptance_time": "2026-01-12T21:00:00+00:00",
            "shares": 1000,
            "price_per_share": 75,
            "accession": "0000000001-26-000050",
        },
        {
            "insider_name": "John Director",
            "insider_cik": "0000000002",
            "is_officer": True,
            "is_director": True,
            "is_10b5_1": False,
            "is_derivative": False,
            "transaction_code": "P",
            "transaction_date": "2026-01-09",
            "acceptance_time": "2026-01-12T21:00:00+00:00",
            "shares": 1000,
            "price_per_share": 75,
            "accession": "0000000001-26-000051",
        },
    ]
    events = fetchpit.extract_pit_catalyst_events(
        "MID1",
        _submissions([]),
        downtrend,
        window_start=datetime(2025, 9, 1, tzinfo=UTC),
        window_end=datetime(2026, 3, 1, tzinfo=UTC),
        cik="0000001234",
        form4_purchases=purchases,
    )
    assert not any(event["catalyst_type"] == "form4_cluster" for event in events)


# ---------------------------------------------------------------------------
# Hard bans / universe screening
# ---------------------------------------------------------------------------


def test_banned_etfs_are_never_fetched_or_emitted():
    days, bars, sgov = _base_scenario()
    banned_symbols = ["TLT", "IEF", "LQD", "HYG", "PSQ", "SQQQ"]
    tickers = {"0": {"ticker": "MID1", "cik_str": 1234}}
    transport, sec_calls = _sec_transport(
        tickers, {"0000001234": _submissions([])}
    )
    fetcher, bar_calls = _bars_fetcher({"MID1": bars, "SGOV": sgov})
    dataset = fetchpit.build_alpaca_pit_dataset(
        symbols=[*banned_symbols, "MID1"],
        days=400,
        bars_fetcher=fetcher,
        sec_transport=transport,
        now=datetime(2026, 3, 1, tzinfo=UTC),
        sleep_fn=lambda _seconds: None,
    )
    assert bar_calls == [("MID1", "SGOV")]
    all_banned = set(banned_symbols)
    for key in ("bars", "universe"):
        assert not all_banned.intersection(dataset[key])
    assert not all_banned.intersection(event["symbol"] for event in dataset["events"])
    screened = dataset["source"]["screened_out"]
    assert set(screened["banned_symbols"]) == all_banned
    assert screened["counts"]["banned_symbols"] == len(banned_symbols)
    assert dataset["source"]["symbols_requested"] == len(banned_symbols) + 1
    assert dataset["source"]["symbols_included"] == 1
    assert all(fetchpit.validate_sec_url(url) == url for url, _headers in sec_calls)
    assert len(sec_calls) == 2  # tickers + MID1 submissions only


def test_universe_screening_rejects_low_price_and_illiquid_names():
    days, bars, sgov = _base_scenario()
    low_price = _make_bars(days, low_price=True)
    illiquid = _make_bars(days, illiquid=True)
    tickers = {"0": {"ticker": "MID1", "cik_str": 1234}}
    transport, _calls = _sec_transport(tickers, {"0000001234": _submissions([])})
    fetcher, _bar_calls = _bars_fetcher(
        {
            "MID1": bars,
            "LOWP": low_price,
            "ILLIQ": illiquid,
            "BIG": bars,
            "SGOV": sgov,
        }
    )
    dataset = fetchpit.build_alpaca_pit_dataset(
        symbols=["MID1", "LOWP", "ILLIQ", "BIG"],
        days=400,
        bars_fetcher=fetcher,
        sec_transport=transport,
        market_caps={"BIG": 10_000_000_000_000.0},  # above $5T (SPEC-W7-07d)
        now=datetime(2026, 3, 1, tzinfo=UTC),
        sleep_fn=lambda _seconds: None,
    )
    assert set(dataset["bars"]) == {"MID1"}
    assert set(dataset["universe"]) == {"MID1"}
    screened = dataset["source"]["screened_out"]
    assert screened["reasons"]["LOWP"] == ["price_below_floor"]
    assert screened["reasons"]["ILLIQ"] == ["adv_below_floor"]
    assert screened["reasons"]["BIG"] == ["market_cap_out_of_band"]
    assert screened["counts"]["price_below_floor"] == 1
    assert screened["counts"]["adv_below_floor"] == 1
    assert screened["counts"]["market_cap_out_of_band"] == 1


# ---------------------------------------------------------------------------
# End-to-end contract / round-trip
# ---------------------------------------------------------------------------


def test_dataset_contract_and_engine3_round_trip(tmp_path):
    dataset = _build_dataset()
    assert dataset["data_provenance"] == "real_market_history"
    source = dataset["source"]
    assert source["venues"] == ["sec_edgar", "alpaca_market_data"]
    fetched_at = datetime.fromisoformat(source["fetched_at"])
    assert fetched_at.tzinfo is not None
    assert datetime.fromisoformat(source["window_start"]) < datetime.fromisoformat(
        source["window_end"]
    )
    assert source["symbols_requested"] == 1
    assert source["symbols_included"] == 1
    assert source["screened_out"]["counts"]["banned_symbols"] == 0
    assert source["form4_included"] is False
    assert source["catalyst_types"] == ["pead", "form4_cluster", "material_8k"]
    assert "material_8k" in source["event_counts"]
    assert re.fullmatch(r"[0-9a-f]{64}", source["dataset_sha256"])
    assert fetchpit.compute_dataset_sha256(dataset) == source["dataset_sha256"]
    canonical = json.dumps(
        {
            key: dataset[key]
            for key in ("events", "bars", "sgov", "universe")
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    assert (
        hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        == source["dataset_sha256"]
    )

    bars = dataset["bars"]["MID1"]
    assert bars == sorted(bars, key=lambda bar: bar["timestamp"])
    assert all(
        {"timestamp", "open", "high", "low", "close", "volume"} <= set(bar)
        for bar in bars
    )
    sgov = dataset["sgov"]
    assert sgov == sorted(sgov, key=lambda bar: bar["timestamp"])
    assert all({"timestamp", "close"} <= set(bar) for bar in sgov)
    assert dataset["universe"]["MID1"]["is_inverse_etf"] is False
    assert dataset["universe"]["MID1"]["adv_usd"] >= fetchpit.CATALYST_MIN_ADV_USD
    assert dataset["universe"]["MID1"]["price"] >= fetchpit.CATALYST_MIN_PRICE

    for event in dataset["events"]:
        available = datetime.fromisoformat(event["available_at"])
        decision = datetime.fromisoformat(event["decision_time"])
        assert available.tzinfo is not None and decision.tzinfo is not None
        assert available <= decision
        assert event["catalyst_type"] in {"pead", "form4_cluster", "material_8k"}

    path = tmp_path / "alpaca_pit.json"
    path.write_text(json.dumps(dataset), encoding="utf-8")
    loaded = replays.load_alpaca_dataset(path)
    report = replays.run_alpaca_catalyst_replay(loaded).to_dict()

    assert report["data_provenance"] == "real_market_history"
    assert report["real_market_verified"] is True
    assert report["pit_violations_blocked"] == 0
    assert report["replay_events"] >= 1
    assert report["banned_symbol_blocks"] == 0
    assert report["window_days"] > 0
    assert report["trading_net_pnl_usd"] == pytest.approx(
        sum(trade["net_pnl_usd"] for trade in report["trades"])
    )
    assert report["sgov_carry_usd"] > 0.0
    # SGOV carry is a separate ledger line, never folded into trading PnL.
    assert report["sgov_carry_usd"] != report["trading_net_pnl_usd"]


def test_cli_defaults_match_the_two_year_contract():
    args = fetchpit.build_parser().parse_args(["--output", "out.json"])
    assert args.days == 730
    assert args.symbols is None
    assert args.include_form4 is False
    assert args.catalyst_types is None
    assert args.run_replay_out_json is None
    assert args.run_replay_out_md is None


def test_cli_replay_convenience_writes_engine3_outputs(tmp_path, monkeypatch, capsys):
    dataset = _build_dataset()
    monkeypatch.setattr(
        fetchpit, "build_alpaca_pit_dataset", lambda **_kwargs: dataset
    )
    dataset_path = tmp_path / "alpaca.json"
    report_path = tmp_path / "engine3.json"
    markdown_path = tmp_path / "engine3.md"
    rc = fetchpit.main(
        [
            "--output",
            str(dataset_path),
            "--run-replay-out-json",
            str(report_path),
            "--run-replay-out-md",
            str(markdown_path),
        ]
    )
    assert rc == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["data_provenance"] == "real_market_history"
    assert report["real_market_verified"] is True
    assert report["pit_violations_blocked"] == 0
    assert "sgov_carry_usd" in markdown_path.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "engine3" in out
    assert "real_market_verified=True" in out


# ---------------------------------------------------------------------------
# Credentials / SEC allow-list / retry
# ---------------------------------------------------------------------------


def test_missing_alpaca_credentials_exits_two_without_writing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    output = tmp_path / "must_not_exist.json"
    rc = fetchpit.main(["--output", str(output), "--symbols", "MID1"])
    assert rc == 2
    assert not output.exists()
    stderr = capsys.readouterr().err
    assert "APCA_API_KEY_ID" in stderr
    assert "synthetic" not in stderr.lower()

    with pytest.raises(fetchpit.AlpacaCredentialsError):
        fetchpit.fetch_alpaca_daily_bars(
            ["MID1"],
            start=datetime(2025, 1, 1, tzinfo=UTC),
            end=datetime(2025, 2, 1, tzinfo=UTC),
            sleep_fn=lambda _seconds: None,
        )


def test_sec_url_allow_list_rejects_non_sec_hosts():
    for allowed in (
        fetchpit.SEC_TICKERS_URL,
        "https://data.sec.gov/submissions/CIK0000001234.json",
        "https://www.sec.gov/Archives/edgar/data/1234/000000000126000001/a.xml",
    ):
        assert fetchpit.validate_sec_url(allowed) == allowed
    for rejected in (
        "https://evil.example/files/company_tickers.json",
        "http://www.sec.gov/files/company_tickers.json",
        "https://www.sec.gov/other/path",
        "https://data.sec.gov/submissions/CIK0000001234.json?x=1",
        "https://user:pass@www.sec.gov/files/company_tickers.json",
        "https://www.sec.gov:8443/files/company_tickers.json",
    ):
        with pytest.raises(fetchpit.PitHistoryError):
            fetchpit.validate_sec_url(rejected)


def test_sec_fetch_paces_requests_and_only_hits_allow_listed_urls():
    tickers = {
        "0": {"ticker": "MID1", "cik_str": 1234},
        "1": {"ticker": "MID2", "cik_str": 5678},
    }
    transport, calls = _sec_transport(
        tickers,
        {
            "0000001234": _submissions([]),
            "0000005678": _submissions([]),
        },
    )
    sleeps: list[float] = []
    result = fetchpit.fetch_sec_submissions(
        ["MID1", "MID2"],
        transport=transport,
        sleep_fn=sleeps.append,
        user_agent="financeBot research@financebot.local",
        retrieved_at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    assert set(result.cik_by_symbol) == {"MID1", "MID2"}
    assert len(calls) == 3  # tickers + two submissions
    assert all(
        fetchpit.validate_sec_url(url) == url for url, _headers in calls
    )
    assert all(headers["User-Agent"] == "financeBot research@financebot.local" for _url, headers in calls)
    assert sleeps == [fetchpit.SEC_MIN_REQUEST_DELAY_SECONDS] * 2


def test_sec_pacing_pacer_is_shared_across_submissions_and_form4_fetches():
    """Every consecutive SEC request in a run must be separated by a sleep."""
    _days, bars, sgov = _base_scenario()
    tickers = {
        "0": {"ticker": "MID1", "cik_str": 1234},
        "1": {"ticker": "MID2", "cik_str": 5678},
    }
    submissions_by_cik = {}
    form4_by_url = {}
    archive = "https://www.sec.gov/Archives/edgar/data"
    for index, (_symbol, cik) in enumerate(
        (("MID1", 1234), ("MID2", 5678)), start=1
    ):
        accession = f"0000000001-26-0001{index:02d}"
        primary = f"ownership{index}.xml"
        submissions_by_cik[f"{cik:010d}"] = _submissions(
            [
                {
                    "form": "4",
                    "filingDate": "2026-01-12",
                    "accessionNumber": accession,
                    "acceptanceDateTime": "2026-01-12T21:00:00.000Z",
                    "items": "",
                    "primaryDocument": primary,
                }
            ]
        )
        form4_by_url[
            f"{archive}/{cik}/{accession.replace('-', '')}/{primary}"
        ] = _form4_xml(
            owner_cik=f"000000000{index}",
            name=f"Officer {index}",
            issuer_cik=f"{cik:010d}",
        )

    base_transport, calls = _sec_transport(
        tickers, submissions_by_cik, form4_by_url=form4_by_url
    )
    events: list[tuple[str, object]] = []

    def transport(url, headers):
        events.append(("request", url))
        return base_transport(url, headers)

    def sleep_fn(seconds):
        events.append(("sleep", seconds))

    fetcher, _bar_calls = _bars_fetcher(
        {"MID1": bars, "MID2": bars, "SGOV": sgov}
    )
    dataset = fetchpit.build_alpaca_pit_dataset(
        symbols=["MID1", "MID2"],
        days=400,
        include_form4=True,
        bars_fetcher=fetcher,
        sec_transport=transport,
        now=datetime(2026, 3, 1, tzinfo=UTC),
        sleep_fn=sleep_fn,
    )
    assert dataset["source"]["symbols_included"] == 2
    assert len(calls) == 5  # tickers + 2 submissions + 2 Form 4 XMLs
    request_positions = [
        position
        for position, (kind, _value) in enumerate(events)
        if kind == "request"
    ]
    assert len(request_positions) == len(calls)
    for previous, current in zip(request_positions, request_positions[1:]):
        gap_sleeps = [
            value
            for kind, value in events[previous + 1 : current]
            if kind == "sleep"
        ]
        assert gap_sleeps, (
            "consecutive SEC requests without a pacing sleep: "
            f"{events[previous][1]} -> {events[current][1]}"
        )
        assert max(gap_sleeps) >= fetchpit.SEC_MIN_REQUEST_DELAY_SECONDS


def test_sec_transport_retries_429_then_succeeds():
    attempts = 0
    sleeps: list[float] = []

    def flaky(url, headers):
        nonlocal attempts
        if url == fetchpit.SEC_TICKERS_URL:
            attempts += 1
            if attempts < 3:
                raise urllib.error.HTTPError(url, 429, "rate limited", {}, None)
            return json.dumps({"0": {"ticker": "MID1", "cik_str": 1234}}).encode(
                "utf-8"
            )
        return json.dumps(_submissions([])).encode("utf-8")

    result = fetchpit.fetch_sec_submissions(
        ["MID1"],
        transport=flaky,
        sleep_fn=sleeps.append,
        user_agent="financeBot research@financebot.local",
        retrieved_at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    assert attempts == 3
    assert set(result.cik_by_symbol) == {"MID1"}
    assert any(delay >= fetchpit.SEC_MIN_REQUEST_DELAY_SECONDS for delay in sleeps)


def test_sec_user_agent_env_is_used_and_newlines_are_rejected(monkeypatch):
    tickers = {"0": {"ticker": "MID1", "cik_str": 1234}}
    transport, calls = _sec_transport(tickers, {"0000001234": _submissions([])})
    monkeypatch.setenv("FINANCEBOT_SEC_USER_AGENT", "financeBot ops@example.org")
    fetchpit.fetch_sec_submissions(
        ["MID1"],
        transport=transport,
        sleep_fn=lambda _seconds: None,
        retrieved_at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    assert calls
    assert all(
        headers["User-Agent"] == "financeBot ops@example.org"
        for _url, headers in calls
    )
    monkeypatch.setenv("FINANCEBOT_SEC_USER_AGENT", "bad\r\nInjected: 1")
    with pytest.raises(fetchpit.PitHistoryError):
        fetchpit.sec_user_agent()


def test_all_screened_out_symbols_fail_closed():
    days, _bars, sgov = _base_scenario()
    low_price = _make_bars(days, low_price=True)
    fetcher, _calls = _bars_fetcher({"LOWP": low_price, "SGOV": sgov})
    with pytest.raises(fetchpit.PitHistoryError, match="universe screen"):
        fetchpit.build_alpaca_pit_dataset(
            symbols=["LOWP"],
            days=400,
            bars_fetcher=fetcher,
            sec_transport=lambda _url, _headers: b"{}",
            now=datetime(2026, 3, 1, tzinfo=UTC),
            sleep_fn=lambda _seconds: None,
        )


def test_fetch_alpaca_daily_bars_uses_read_only_split_adjusted_client(
    monkeypatch,
):
    alpaca_historical = pytest.importorskip("alpaca.data.historical")

    captured: dict[str, object] = {}

    class FakeClient:
        def __init__(self, api_key, secret_key):
            captured["credentials"] = (api_key, secret_key)

        def get_stock_bars(self, request):
            captured["request"] = request
            return SimpleNamespace(
                data={
                    "MID1": [
                        {
                            "timestamp": datetime(2025, 1, 2, 5, tzinfo=UTC),
                            "open": 10.0,
                            "high": 10.5,
                            "low": 9.8,
                            "close": 10.2,
                            "volume": 2_000_000.0,
                        },
                        {
                            "timestamp": datetime(2025, 1, 3, 5, tzinfo=UTC),
                            "open": 10.2,
                            "high": 10.8,
                            "low": 10.0,
                            "close": 10.6,
                            "volume": 2_100_000.0,
                        },
                    ]
                }
            )

    monkeypatch.setenv("APCA_API_KEY_ID", "test-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test-secret")
    monkeypatch.setattr(
        alpaca_historical, "StockHistoricalDataClient", FakeClient
    )
    sleeps: list[float] = []
    bars = fetchpit.fetch_alpaca_daily_bars(
        ["MID1"],
        start=date(2025, 1, 2),
        end=date(2025, 1, 10),
        sleep_fn=sleeps.append,
    )
    assert captured["credentials"] == ("test-key", "test-secret")
    request = captured["request"]
    assert request.symbol_or_symbols == ["MID1"]
    assert request.adjustment.value == "split"
    assert request.feed.value == "iex"
    assert str(request.timeframe).lower().startswith("1day")
    assert [bar.day for bar in bars["MID1"]] == [date(2025, 1, 2), date(2025, 1, 3)]
    assert sleeps == []


def test_sec_tickers_failure_is_fail_closed():
    def broken(_url, _headers):
        raise OSError("network down")

    with pytest.raises(fetchpit.PitHistoryError):
        fetchpit.fetch_sec_submissions(
            ["MID1"],
            transport=broken,
            sleep_fn=lambda _seconds: None,
            user_agent="financeBot research@financebot.local",
            retrieved_at=datetime(2026, 3, 1, tzinfo=UTC),
        )


# ---------------------------------------------------------------------------
# SPEC-W7-06f: catalyst-type replay filter
# ---------------------------------------------------------------------------


def _catalyst_filter_dataset(*, with_distress: bool):
    days, bars, sgov = _base_scenario()
    entries = [
        {
            "form": "8-K",
            "filingDate": "2026-01-05",
            "accessionNumber": "0000000001-26-000201",
            "acceptanceDateTime": "2026-01-05T21:00:00.000Z",
            "items": "2.02",
            "primaryDocument": "pead.htm",
        },
        {
            "form": "8-K",
            "filingDate": "2026-01-12",
            "accessionNumber": "0000000001-26-000202",
            "acceptanceDateTime": "2026-01-12T21:00:00.000Z",
            "items": "1.01",
            "primaryDocument": "material.htm",
        },
        {
            "form": "4",
            "filingDate": "2026-01-12",
            "accessionNumber": "0000000001-26-000203",
            "acceptanceDateTime": "2026-01-12T21:00:00.000Z",
            "items": "",
            "primaryDocument": "ownership1.xml",
        },
        {
            "form": "4",
            "filingDate": "2026-01-12",
            "accessionNumber": "0000000001-26-000204",
            "acceptanceDateTime": "2026-01-12T21:00:00.000Z",
            "items": "",
            "primaryDocument": "ownership2.xml",
        },
    ]
    if with_distress:
        entries.insert(
            2,
            {
                "form": "8-K",
                "filingDate": "2026-01-10",
                "accessionNumber": "0000000001-26-000205",
                "acceptanceDateTime": "2026-01-10T15:00:00.000Z",
                "items": "1.03",
                "primaryDocument": "distress.htm",
            },
        )
    submissions = _submissions(entries)
    archive = "https://www.sec.gov/Archives/edgar/data/1234/"
    form4_by_url = {
        archive
        + "000000000126000203/ownership1.xml": _form4_xml(
            owner_cik="0000000001", name="Jane Officer"
        ),
        archive
        + "000000000126000204/ownership2.xml": _form4_xml(
            owner_cik="0000000002", name="John Director"
        ),
    }
    transport, _calls = _sec_transport(
        {"0": {"ticker": "MID1", "cik_str": 1234}},
        {"0000001234": submissions},
        form4_by_url=form4_by_url,
    )
    fetcher, _bar_calls = _bars_fetcher({"MID1": bars, "SGOV": sgov})
    return fetchpit.build_alpaca_pit_dataset(
        symbols=["MID1"],
        days=400,
        include_form4=True,
        catalyst_types=("pead", "form4_cluster"),
        bars_fetcher=fetcher,
        sec_transport=transport,
        now=datetime(2026, 3, 1, tzinfo=UTC),
        sleep_fn=lambda _seconds: None,
    )


def test_build_alpaca_pit_dataset_catalyst_types_excludes_material_8k():
    dataset = _catalyst_filter_dataset(with_distress=False)
    source = dataset["source"]
    assert source["catalyst_types"] == ["pead", "form4_cluster"]
    assert source["form4_included"] is True
    assert source["event_counts"]["material_8k"] == 0
    types = [event["catalyst_type"] for event in dataset["events"]]
    assert set(types) == {"pead", "form4_cluster"}
    assert types.count("material_8k") == 0
    assert source["event_counts"] == {
        "pead": 1,
        "form4_cluster": 1,
        "material_8k": 0,
    }


def test_catalyst_type_filter_still_applies_distress_8k_veto():
    clean = _catalyst_filter_dataset(with_distress=False)
    assert "form4_cluster" in {event["catalyst_type"] for event in clean["events"]}
    distressed = _catalyst_filter_dataset(with_distress=True)
    assert {event["catalyst_type"] for event in distressed["events"]} == {"pead"}
    assert "form4_cluster" not in {
        event["catalyst_type"] for event in distressed["events"]
    }


def test_parse_catalyst_types_is_strict_and_defaults_to_all():
    assert fetchpit.VALID_CATALYST_TYPES == frozenset(
        {"pead", "form4_cluster", "material_8k"}
    )
    assert fetchpit._parse_catalyst_types(None) == (
        "pead",
        "form4_cluster",
        "material_8k",
    )
    assert fetchpit._parse_catalyst_types("pead, form4_cluster") == (
        "pead",
        "form4_cluster",
    )
    assert fetchpit._parse_catalyst_types(["MATERIAL_8K", "pead", "pead"]) == (
        "material_8k",
        "pead",
    )
    for invalid in (
        "",
        ",",
        "pead,",
        "pead,,form4_cluster",
        "pead,unknown",
        ["pead", ""],
        [""],
        [1],
        123,
    ):
        with pytest.raises(ValueError):
            fetchpit._parse_catalyst_types(invalid)
    with pytest.raises(ValueError):
        fetchpit.build_alpaca_pit_dataset(
            symbols=["MID1"],
            days=400,
            catalyst_types=("pead", "not_a_catalyst"),
        )


def test_cli_rejects_invalid_catalyst_types_without_writing(
    tmp_path, monkeypatch, capsys
):
    calls: list[dict[str, object]] = []
    dataset = _build_dataset()

    def fake_build(**kwargs):
        calls.append(dict(kwargs))
        return dataset

    monkeypatch.setattr(fetchpit, "build_alpaca_pit_dataset", fake_build)
    output = tmp_path / "catalyst-filter.json"
    assert (
        fetchpit.main(
            ["--output", str(output), "--catalyst-types", "pead,unknown"]
        )
        == 2
    )
    assert not output.exists()
    assert calls == []
    assert "unknown catalyst type" in capsys.readouterr().err

    assert fetchpit.main(["--output", str(output), "--catalyst-types", ""]) == 2
    assert not output.exists()
    assert calls == []
    capsys.readouterr()

    rc = fetchpit.main(
        [
            "--output",
            str(output),
            "--catalyst-types",
            "pead,form4_cluster",
            "--include-form4",
        ]
    )
    assert rc == 0
    assert calls[-1]["catalyst_types"] == ("pead", "form4_cluster")
    assert calls[-1]["include_form4"] is True
    assert output.is_file()


# ---------------------------------------------------------------------------
# AST guard
# ---------------------------------------------------------------------------


def test_ast_guard_zero_order_client_zero_order_endpoint_zero_secrets():
    path = PROJECT_ROOT / "ops" / "fetch_alpaca_pit_history.py"
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    forbidden_names = {
        "TradingClient",
        "submit_order",
        "submit_order_request",
        "create_order",
    }
    forbidden_string_fragments = (
        "tradingclient",
        "submit_order",
        "/v2/orders",
        "api.alpaca.markets",
        "paper-api.alpaca.markets",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert node.id not in forbidden_names
        if isinstance(node, ast.Attribute):
            assert node.attr not in forbidden_names
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("alpaca.trading")
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("alpaca.trading")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            lowered = node.value.lower()
            for fragment in forbidden_string_fragments:
                assert fragment not in lowered, (
                    f"forbidden order/write fragment {fragment!r} in string literal"
                )

    # Credentials are env-only; no secret-like literal assignment exists.
    secret_assignment = re.compile(
        r"(?:api[_-]?key|secret[_-]?key|access[_-]?token)\s*=\s*[\"'][A-Za-z0-9/+_-]{12,}[\"']",
        re.IGNORECASE,
    )
    assert secret_assignment.search(source) is None
    assert 'os.environ.get("APCA_API_KEY_ID"' in source
    assert 'os.environ.get("APCA_API_SECRET_KEY"' in source
    assert "StockHistoricalDataClient" in source
    assert "Adjustment.SPLIT" in source
    assert "validate_sec_url" in source
    assert "FINANCEBOT_SEC_USER_AGENT" in source


def test_module_exposes_no_synthetic_fallback_path():
    source = (PROJECT_ROOT / "ops" / "fetch_alpaca_pit_history.py").read_text(
        encoding="utf-8"
    )
    lowered = source.lower()
    for fragment in (
        "build_synthetic",
        "synthetic_fallback",
        "fallback_to_synthetic",
        "random.",
    ):
        assert fragment not in lowered
