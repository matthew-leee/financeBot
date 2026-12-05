"""SPEC-W3-03: SEC EDGAR 8-K + Form 4 insider purchase clusters.

Offline only: every HTTP transport is an injected fake; no test reaches
the network.  Covers the spec invariants I1-I6: no-look-ahead cluster
availability, exclusion of sales/grants/derivatives/10b5-1/price-less
purchases, deterministic ids + store round-trip, rate-limit sleeper
between SEC calls, malformed payloads recorded (never raised), and the
9.01 poison pill.
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta, timezone

import pytest

from src.intel.connectors.sec_edgar import (
    MATERIAL_8K_ITEMS,
    PENDING_FILTER_VERSION,
    POISON_PILL_ITEMS,
    SEC_CONNECTOR_VERSION,
    InsiderPurchase,
    clusters_to_events,
    fetch_8k_events,
    fetch_form4_purchases,
    insider_purchase_clusters,
    parse_8k_events,
    parse_form4_xml,
)
from src.intel.models import compute_event_id
from src.intel.ontology import ONTOLOGY_VERSION
from src.intel.store import IntelStore

UTC = timezone.utc
CIK = "0000320193"
ENTITY = "equity:CIK:0000320193"  # CIK fallback for an unseeded CIK
ACC = "0000320193-26-000001"
BASE = datetime(2026, 1, 5, 15, 0, tzinfo=UTC)
RETRIEVED = BASE + timedelta(days=1)


def _submissions(rows, cik=320193):
    """Build a SEC submissions payload from (form, date, acc, accept, items)."""
    recent = {"form": [], "filingDate": [], "accessionNumber": [],
              "acceptanceDateTime": [], "items": [], "primaryDocument": []}
    for form, filing_date, accession, acceptance, items in rows:
        recent["form"].append(form)
        recent["filingDate"].append(filing_date)
        recent["accessionNumber"].append(accession)
        recent["acceptanceDateTime"].append(acceptance)
        recent["items"].append(items)
        recent["primaryDocument"].append("doc.xml")
    return {"cik": cik, "filings": {"recent": recent}}


def _purchase(*, insider="Alice A", insider_cik="1111111111", code="P",
              price=100.0, shares=300.0, days=0, accession="ACC-1",
              derivative=False, plan=False, acceptance=None,
              issuer=CIK, aggregate=None):
    return InsiderPurchase(
        issuer_cik=issuer, insider_name=insider, insider_cik=insider_cik,
        transaction_code=code, transaction_date=date(2026, 1, 5),
        shares=shares, price_per_share=price,
        aggregate_usd=(shares * price if price is not None else 0.0) if aggregate is None else aggregate,
        is_10b5_1_plan=plan, is_derivative=derivative, accession=accession,
        acceptance_time=acceptance or (BASE + timedelta(days=days)))


def _form4_xml(*, code="P", shares="100", price="150.25", table="nonDerivativeTable",
               txn="nonDerivativeTransaction", aff10b5=None, doc_aff10b5=None,
               date_str="2026-01-02",
               owner="DOE JOHN", owner_cik="1234567890", issuer_cik="0000320193",
               extra_txn=""):
    aff = f"<aff10b5One>{aff10b5}</aff10b5One>" if aff10b5 is not None else ""
    doc_aff = f"<aff10b5One>{doc_aff10b5}</aff10b5One>" if doc_aff10b5 is not None else ""
    price_xml = f"<transactionPricePerShare>{price}</transactionPricePerShare>" if price is not None else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<ownershipDocument>{doc_aff}
  <issuer><issuerCik>{issuer_cik}</issuerCik><issuerName>APPLE INC</issuerName>
  <issuerTradingSymbol>AAPL</issuerTradingSymbol></issuer>
  <reportingOwner><reportingOwnerId><rptOwnerCik>{owner_cik}</rptOwnerCik>
  <rptOwnerName>{owner}</rptOwnerName></reportingOwnerId></reportingOwner>
  <{table}><{txn}>
    <transactionDate>{date_str}</transactionDate>
    <transactionCoding><transactionCode>{code}</transactionCode></transactionCoding>
    <transactionAmounts><transactionShares>{shares}</transactionShares>{price_xml}
    </transactionAmounts>{aff}{extra_txn}
  </{txn}></{table}>
</ownershipDocument>"""


# ------------------------------------------------------------- constants / 8-K


def test_constants_match_spec():
    assert SEC_CONNECTOR_VERSION == "1.0.0"
    assert PENDING_FILTER_VERSION == "4g-pending"
    assert PENDING_FILTER_VERSION.startswith("4g")
    assert len(MATERIAL_8K_ITEMS) == 15
    for item in ("1.01", "2.02", "5.02", "8.01"):
        assert item in MATERIAL_8K_ITEMS
    assert POISON_PILL_ITEMS == {"9.01"}


@pytest.mark.parametrize("items", ["1.01", "2.02", "5.02", "1.01, 2.02", " 2.02 , 5.02 ", "9.01, 1.01"])
def test_material_8k_items_produce_events(items):
    payload = _submissions([("8-K", "2026-01-05", ACC, "2026-01-05T15:00:00Z", items)])
    result = parse_8k_events(payload, retrieved_at=RETRIEVED)
    assert len(result.events) == 1
    event = result.events[0]
    assert event.source == "sec_8k"
    assert event.source_version == SEC_CONNECTOR_VERSION
    assert event.revision_id == ACC
    assert event.entity_ids == (ENTITY,)
    assert event.ontology_version == ONTOLOGY_VERSION
    assert event.filter_version == PENDING_FILTER_VERSION
    assert event.raw["natural_key"] == ACC
    assert event.raw["accession"] == ACC
    assert event.raw["issuer_cik"] == CIK
    assert event.raw["form"] == "8-K"
    assert tuple(event.raw["items"]) == tuple(i.strip() for i in items.split(","))
    assert result.errors == ()


def test_poison_pill_9_01_alone_never_material():
    payload = _submissions([("8-K", "2026-01-05", ACC, "2026-01-05T15:00:00Z", "9.01")])
    result = parse_8k_events(payload, retrieved_at=RETRIEVED)
    assert result.events == ()
    assert result.errors == ()


def test_non_material_and_non_8k_forms_produce_no_event():
    payload = _submissions([
        ("8-K", "2026-01-05", "ACC-1", "2026-01-05T15:00:00Z", "6.01"),
        ("10-Q", "2026-01-05", "ACC-2", "2026-01-05T15:00:00Z", "1.01"),
        ("8-K", "2026-01-05", "ACC-3", "2026-01-05T15:00:00Z", ""),
    ])
    assert parse_8k_events(payload, retrieved_at=RETRIEVED).events == ()


def test_acceptance_datetime_preferred_over_filing_date():
    payload = _submissions([("8-K", "2026-01-01", ACC, "2026-01-05T15:00:00Z", "2.02")])
    (event,) = parse_8k_events(payload, retrieved_at=RETRIEVED).events
    assert event.event_time == BASE
    assert event.available_at == BASE


def test_acceptance_14_digit_format_preferred():
    payload = _submissions([("8-K", "2026-01-01", ACC, "20260105150000", "1.01")])
    (event,) = parse_8k_events(payload, retrieved_at=RETRIEVED).events
    assert event.event_time == BASE
    assert event.available_at == BASE


def test_filing_date_fallback_uses_one_day_lag():
    payload = _submissions([("8-K", "2026-01-05", ACC, "", "5.02")])
    (event,) = parse_8k_events(payload, retrieved_at=RETRIEVED).events
    expected = datetime(2026, 1, 5, tzinfo=UTC) + timedelta(days=1)
    assert event.event_time == expected
    assert event.available_at == expected


def test_malformed_acceptance_falls_back_and_is_reported():
    payload = _submissions([("8-K", "2026-01-05", ACC, "not-a-date", "1.01")])
    result = parse_8k_events(payload, retrieved_at=RETRIEVED)
    assert len(result.events) == 1
    assert result.events[0].event_time == datetime(2026, 1, 6, tzinfo=UTC)
    assert any("acceptanceDateTime" in e for e in result.errors)


def test_deterministic_event_id_and_store_round_trip(tmp_path):
    payload = _submissions([("8-K", "2026-01-05", ACC, "2026-01-05T15:00:00Z", "1.01, 2.02")])
    first = parse_8k_events(payload, retrieved_at=RETRIEVED).events
    second = parse_8k_events(payload, retrieved_at=RETRIEVED).events
    assert first[0].event_id == second[0].event_id
    assert first[0].event_id == compute_event_id("sec_8k", ACC, BASE)
    store = IntelStore(tmp_path / "intel.db")
    assert store.append(first) == 1
    assert store.append(second) == 0  # idempotent by event_id (I3)
    (stored,) = store.events_as_of(BASE + timedelta(days=2))
    assert stored.event_id == first[0].event_id
    assert stored.revision_id == ACC
    assert stored.source == "sec_8k"


def test_explicit_entity_id_and_cik_mapping():
    payload = _submissions([("8-K", "2026-01-05", ACC, "2026-01-05T15:00:00Z", "1.01")])
    (event,) = parse_8k_events(payload, entity_id="equity:US:AAPL", retrieved_at=RETRIEVED).events
    assert event.entity_ids == ("equity:US:AAPL",)
    (mapped,) = parse_8k_events(payload, cik_to_entity={CIK: "equity:US:AAPL"}, retrieved_at=RETRIEVED).events
    assert mapped.entity_ids == ("equity:US:AAPL",)


def test_single_dict_and_list_payload_shapes():
    single = {"form": "8-K", "filingDate": "2026-01-05", "accessionNumber": ACC,
              "acceptanceDateTime": "2026-01-05T15:00:00Z", "items": "2.02", "cik": 320193}
    assert len(parse_8k_events(single, retrieved_at=RETRIEVED).events) == 1
    assert len(parse_8k_events([single], retrieved_at=RETRIEVED).events) == 1
    assert len(parse_8k_events(json.dumps(single), retrieved_at=RETRIEVED).events) == 1


# -------------------------------------------------------------- Form 4 parsing


def test_form4_open_market_purchase_parsed():
    result = parse_form4_xml(_form4_xml(), accession="ACC-4", acceptance_time=BASE)
    assert result.errors == ()
    (purchase,) = result.purchases
    assert purchase.issuer_cik == CIK
    assert purchase.insider_name == "DOE JOHN"
    assert purchase.insider_cik == "1234567890"
    assert purchase.transaction_code == "P"
    assert purchase.transaction_date == date(2026, 1, 2)
    assert purchase.shares == 100.0
    assert purchase.price_per_share == 150.25
    assert purchase.aggregate_usd == 100.0 * 150.25
    assert purchase.is_10b5_1_plan is False
    assert purchase.is_derivative is False
    assert purchase.accession == "ACC-4"
    assert purchase.acceptance_time == BASE


def test_form4_missing_price_is_none_never_zero():
    result = parse_form4_xml(_form4_xml(price=None), accession="ACC-4", acceptance_time=BASE)
    (purchase,) = result.purchases
    assert purchase.price_per_share is None
    assert purchase.aggregate_usd == 0.0


def test_form4_10b5_1_flag_variants():
    assert parse_form4_xml(_form4_xml(aff10b5="1"), acceptance_time=BASE).purchases[0].is_10b5_1_plan is True
    assert parse_form4_xml(_form4_xml(aff10b5="true"), acceptance_time=BASE).purchases[0].is_10b5_1_plan is True
    assert parse_form4_xml(_form4_xml(aff10b5="0"), acceptance_time=BASE).purchases[0].is_10b5_1_plan is False


def test_form4_derivative_table_flagged():
    result = parse_form4_xml(
        _form4_xml(table="derivativeTable", txn="derivativeTransaction"),
        acceptance_time=BASE)
    (purchase,) = result.purchases
    assert purchase.is_derivative is True


def test_form4_sales_and_grants_parsed_but_excluded_from_clusters():
    errors: list[str] = []
    purchases = []
    for code in ("S", "A"):
        purchases.extend(parse_form4_xml(
            _form4_xml(code=code), accession=f"ACC-{code}", acceptance_time=BASE).purchases)
    purchases.append(_purchase(insider="Bob B", insider_cik="2222222222", accession="ACC-P"))
    assert insider_purchase_clusters(purchases, errors=errors) == ()
    assert errors == []  # known exclusions are silent; only missing price reports


def test_derivative_and_10b5_1_excluded_from_clusters():
    buys = [
        _purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
        _purchase(insider="Bob B", insider_cik="2222222222", accession="A2", derivative=True),
        _purchase(insider="Carol C", insider_cik="3333333333", accession="A3", plan=True),
    ]
    assert insider_purchase_clusters(buys) == ()


def test_missing_price_purchase_excluded_and_reported():
    errors: list[str] = []
    buys = [
        _purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
        _purchase(insider="Bob B", insider_cik="2222222222", accession="A2", price=None),
    ]
    assert insider_purchase_clusters(buys, errors=errors) == ()
    assert len(errors) == 1
    assert "price" in errors[0].lower()
    assert "A2" in errors[0]


def test_non_positive_and_nan_price_excluded_and_reported():
    for bad_price in (0.0, -5.0, float("nan")):
        errors: list[str] = []
        buys = [_purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
                _purchase(insider="Bob B", insider_cik="2222222222", accession="A2", price=bad_price)]
        assert insider_purchase_clusters(buys, errors=errors) == ()
        assert len(errors) == 1


# ------------------------------------------------------------------- clustering


def test_cluster_qualifies_with_two_insiders_and_exact_score():
    buys = [_purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
            _purchase(insider="Bob B", insider_cik="2222222222", accession="A2", days=3)]
    (cluster,) = insider_purchase_clusters(buys)
    assert cluster.issuer_cik == CIK
    assert cluster.distinct_insiders == 2
    assert cluster.insiders == ("Alice A", "Bob B")
    assert cluster.aggregate_usd == 60_000.0
    assert cluster.cluster_score == math.log1p(60_000.0) * 2
    assert cluster.accessions == ("A1", "A2")
    assert cluster.revision_id == f"{CIK}:A1|A2"


def test_cluster_no_look_ahead_availability():
    later = BASE + timedelta(days=5)
    buys = [_purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
            _purchase(insider="Bob B", insider_cik="2222222222", accession="A2", acceptance=later)]
    (cluster,) = insider_purchase_clusters(buys)
    assert cluster.available_at == later  # max acceptance, never earlier (I1)
    assert cluster.event_time == later


def test_cluster_window_day_14_included_day_15_excluded():
    buys14 = [_purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
              _purchase(insider="Bob B", insider_cik="2222222222", accession="A2", days=14)]
    assert len(insider_purchase_clusters(buys14)) == 1
    assert insider_purchase_clusters(buys14)[0].aggregate_usd == 60_000.0
    buys15 = [_purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
              _purchase(insider="Bob B", insider_cik="2222222222", accession="A2", days=15)]
    assert insider_purchase_clusters(buys15) == ()


def test_min_distinct_insiders_boundary():
    same_insider_twice = [_purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
                          _purchase(insider="Alice A", insider_cik="1111111111", accession="A2", days=1)]
    assert insider_purchase_clusters(same_insider_twice) == ()
    # Same normalized name, different formatting/CASE, no CIK -> still one insider.
    same_name = [_purchase(insider="Alice A", insider_cik=None, accession="A1"),
                 _purchase(insider="ALICE   A", insider_cik=None, accession="A2", days=1)]
    assert insider_purchase_clusters(same_name) == ()
    # Same CIK, different name spelling -> still one insider.
    same_cik = [_purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
                _purchase(insider="A. Alice", insider_cik="1111111111", accession="A2", days=1)]
    assert insider_purchase_clusters(same_cik) == ()
    # One insider + one more distinct insider (even via name only) qualifies.
    two = [_purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
           _purchase(insider="Bob B", insider_cik=None, accession="A2", days=1)]
    assert insider_purchase_clusters(two)[0].distinct_insiders == 2


def test_min_aggregate_boundary():
    def pair(a1, a2):
        return [_purchase(insider="Alice A", insider_cik="1111111111", accession="A1", aggregate=a1),
                _purchase(insider="Bob B", insider_cik="2222222222", accession="A2", aggregate=a2)]
    assert insider_purchase_clusters(pair(25_000.0, 24_999.99)) == ()
    (cluster,) = insider_purchase_clusters(pair(25_000.0, 25_000.0))
    assert cluster.aggregate_usd == 50_000.0
    assert cluster.cluster_score == math.log1p(50_000.0) * 2


def test_clusters_grouped_per_issuer():
    buys = [_purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
            _purchase(insider="Bob B", insider_cik="2222222222", accession="A2"),
            _purchase(insider="Carol C", insider_cik="3333333333", accession="B1", issuer="0000789019"),
            _purchase(insider="Dave D", insider_cik="4444444444", accession="B2", issuer="0000789019")]
    clusters = insider_purchase_clusters(buys)
    assert [c.issuer_cik for c in clusters] == ["0000320193", "0000789019"]


def test_clusters_to_events_store_round_trip(tmp_path):
    buys = [_purchase(insider="Alice A", insider_cik="1111111111", accession="A1"),
            _purchase(insider="Bob B", insider_cik="2222222222", accession="A2", days=2)]
    (cluster,) = insider_purchase_clusters(buys)
    events = clusters_to_events([cluster], retrieved_at=RETRIEVED)
    assert len(events) == 1
    event = events[0]
    assert event.source == "sec_form4"
    assert event.revision_id == cluster.revision_id
    assert event.filter_version == PENDING_FILTER_VERSION
    assert event.entity_ids == (ENTITY,)
    assert event.event_id == compute_event_id("sec_form4", cluster.revision_id, cluster.available_at)
    store = IntelStore(tmp_path / "intel.db")
    assert store.append(events) == 1
    assert store.append(events) == 0
    (stored,) = store.events_as_of(cluster.available_at)
    assert stored.revision_id == cluster.revision_id


# ------------------------------------------------------------------ fetch seams


def test_fetch_8k_rate_limit_sleeper_between_calls():
    sleeps: list[float] = []
    calls: list[str] = []

    def fake_http_get(url=None, headers=None, **_kw):
        calls.append(url)
        return json.dumps(_submissions([("8-K", "2026-01-05", ACC, "2026-01-05T15:00:00Z", "1.01")]))

    result = fetch_8k_events(ciks=["0000320193", "0000789019", "0000012345"],
                             http_get=fake_http_get, sleeper=sleeps.append,
                             delay_seconds=0.25, retrieved_at=RETRIEVED)
    assert len(result.events) == 3
    assert len(calls) == 3
    assert sleeps == [0.25, 0.25]  # between calls, never before the first (I4)


def test_fetch_form4_rate_limit_and_primary_document():
    sleeps: list[float] = []
    submissions = _submissions([("4", "2026-01-02", "0000320193-26-000099",
                                 "2026-01-05T15:00:00Z", "")])

    def fake_http_get(url=None, headers=None, **_kw):
        if "submissions" in url:
            return json.dumps(submissions)
        assert url.endswith("doc.xml")
        return _form4_xml()

    result = fetch_form4_purchases(cik=CIK, http_get=fake_http_get,
                                   sleeper=sleeps.append, delay_seconds=0.5,
                                   retrieved_at=RETRIEVED)
    assert len(result.purchases) == 1
    assert result.purchases[0].accession == "0000320193-26-000099"
    assert result.purchases[0].acceptance_time == BASE
    assert sleeps == [0.5]  # submissions -> XML


def test_fetch_form4_direct_xml_urls():
    sleeps: list[float] = []

    def fake_http_get(url=None, headers=None, **_kw):
        return _form4_xml()

    result = fetch_form4_purchases(xml_urls=["https://example.invalid/a.xml", "https://example.invalid/b.xml"],
                                   http_get=fake_http_get, sleeper=sleeps.append,
                                   accession="ACC-D", acceptance_time=BASE)
    assert len(result.purchases) == 2
    assert sleeps == [1.0]  # default config.API_CALL_DELAY_SECONDS


# ------------------------------------------------------------- malformed (I5)


def test_malformed_xml_recorded_never_raises():
    result = parse_form4_xml("<ownershipDocument><unclosed>", acceptance_time=BASE)
    assert result.purchases == ()
    assert len(result.errors) == 1
    assert "malformed XML" in result.errors[0]


def test_malformed_json_recorded_never_raises():
    result = parse_8k_events("{not json", retrieved_at=RETRIEVED)
    assert result.events == ()
    assert len(result.errors) == 1
    assert "malformed JSON" in result.errors[0]


def test_malformed_payload_entries_recorded_never_raises():
    result = parse_8k_events(["nope", {"form": "8-K", "nomatch": 1}], retrieved_at=RETRIEVED)
    assert result.events == ()
    assert result.errors  # entry errors recorded, no raise


def test_http_error_recorded_never_raises():
    def failing(url=None, headers=None, **_kw):
        raise RuntimeError("boom")

    result = fetch_8k_events(cik=CIK, http_get=failing, sleeper=lambda s: None,
                             retrieved_at=RETRIEVED)
    assert result.events == ()
    assert len(result.errors) == 1
    assert "boom" in result.errors[0]

    form4 = fetch_form4_purchases(xml_urls=["https://example.invalid/x.xml"],
                                  http_get=failing, sleeper=lambda s: None)
    assert form4.purchases == ()
    assert len(form4.errors) == 1


def test_http_malformed_body_recorded_never_raises():
    def bad_json(url=None, headers=None, **_kw):
        return "{broken"

    result = fetch_8k_events(cik=CIK, http_get=bad_json, sleeper=lambda s: None,
                             retrieved_at=RETRIEVED)
    assert result.events == ()
    assert result.errors


# ------------------------------------------------- reviewer findings F1, F2, F3


def test_form4_real_sec_schema_with_value_children():
    """F1: real SEC Form 4 XML wraps text in <value> children."""
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<ownershipDocument>
  <documentType>4</documentType>
  <issuer><issuerCik>0000320193</issuerCik><issuerName>APPLE INC</issuerName>
  <issuerTradingSymbol>AAPL</issuerTradingSymbol></issuer>
  <reportingOwner><reportingOwnerId><rptOwnerCik>1234567890</rptOwnerCik>
  <rptOwnerName>DOE JOHN</rptOwnerName></reportingOwnerId></reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-01-02</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>1000</value></transactionShares>
        <transactionPricePerShare><value>50.00</value></transactionPricePerShare>
        <transactionValue><value>50000</value></transactionValue>
      </transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-01-02</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>200</value></transactionShares>
        <transactionPricePerShare><value>51.00</value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>"""
    result = parse_form4_xml(xml, accession="ACC-REAL", acceptance_time=BASE)
    assert result.errors == ()
    assert len(result.purchases) == 2
    purchase, sale = result.purchases
    assert purchase.transaction_code == "P"
    assert purchase.transaction_date == date(2026, 1, 2)
    assert purchase.shares == 1000.0
    assert purchase.price_per_share == 50.0
    assert purchase.aggregate_usd == 50_000.0
    assert sale.transaction_code == "S"
    assert sale.shares == 200.0


@pytest.mark.parametrize("flag", ["1", "true", "<value>1</value>"])
def test_form4_document_level_aff10b5_marks_plan(flag):
    """F2: <ownershipDocument>/<aff10b5One> marks the purchase 10b5-1."""
    result = parse_form4_xml(_form4_xml(doc_aff10b5=flag), accession="ACC-DOC",
                             acceptance_time=BASE)
    (purchase,) = result.purchases
    assert purchase.is_10b5_1_plan is True
    buys = [purchase,
            _purchase(insider="Alice A", insider_cik="1111111111", accession="A1")]
    assert insider_purchase_clusters(buys) == ()  # excluded from clusters (I2)


def test_form4_missing_acceptance_uses_conservative_lag_and_warns():
    """F3: no acceptance_time -> transaction_date + 3d, with an error."""
    result = parse_form4_xml(_form4_xml(date_str="2026-01-02"), accession="ACC-NA")
    (purchase,) = result.purchases
    expected = datetime(2026, 1, 2, tzinfo=UTC) + timedelta(days=3)
    assert purchase.acceptance_time == expected
    assert any("acceptance_time" in e and "transaction_date+3d" in e for e in result.errors)


def test_form4_missing_acceptance_respects_retrieved_at_floor():
    """F3: retrieved_at is used only when >= transaction_date + 3d."""
    xml = _form4_xml(date_str="2026-01-02")
    floor = datetime(2026, 1, 2, tzinfo=UTC) + timedelta(days=3)
    late = floor + timedelta(days=2)
    (p1,) = parse_form4_xml(xml, accession="A", retrieved_at=late).purchases
    assert p1.acceptance_time == late
    (p2,) = parse_form4_xml(xml, accession="A", retrieved_at=floor - timedelta(days=1)).purchases
    assert p2.acceptance_time == floor  # never earlier than the conservative lag


# ------------------------------------------------------------ F5 cluster(t)


def test_cluster_emits_day1_and_day14_clusters():
    """F5: earlier qualifying cluster(t) still emitted when extended."""
    buys = [
        _purchase(insider="Alice A", insider_cik="1111111111", accession="A1", aggregate=30_000.0),
        _purchase(insider="Bob B", insider_cik="2222222222", accession="A2", days=1, aggregate=30_000.0),
        _purchase(insider="Carol C", insider_cik="3333333333", accession="A3", days=14, aggregate=10_000.0),
    ]
    clusters = insider_purchase_clusters(buys)
    assert len(clusters) == 2
    day1, day14 = clusters
    assert day1.accessions == ("A1", "A2")
    assert day1.aggregate_usd == 60_000.0
    assert day1.available_at == BASE + timedelta(days=1)
    assert day1.event_time == BASE + timedelta(days=1)
    assert day14.accessions == ("A1", "A2", "A3")
    assert day14.aggregate_usd == 70_000.0
    assert day14.available_at == BASE + timedelta(days=14)
    assert day14.event_time == BASE + timedelta(days=14)
    assert day1.revision_id != day14.revision_id


# ---------------------------------------------------------------- F6 guards


@pytest.mark.parametrize("payload", [
    '<?xml version="1.0"?><!DOCTYPE ownershipDocument [<!ENTITY xxe "boom">]><ownershipDocument></ownershipDocument>',
    '<?xml version="1.0"?><!doctype ownershipDocument><ownershipDocument></ownershipDocument>',
])
def test_form4_doctype_entity_rejected(payload):
    """F6: DOCTYPE/ENTITY payloads are rejected before ET.fromstring."""
    result = parse_form4_xml(payload, acceptance_time=BASE)
    assert result.purchases == ()
    assert len(result.errors) == 1
    assert "DOCTYPE" in result.errors[0]


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le"])
def test_form4_utf16_doctype_entity_rejected(encoding):
    """F6b: UTF-16 DOCTYPE/ENTITY bypasses the UTF-8 probe; expat must reject."""
    xml_text = ('<?xml version="1.0" encoding="UTF-16"?>'
                '<!DOCTYPE ownershipDocument [<!ENTITY cik "0000320193">]>'
                '<ownershipDocument><issuer><issuerCik>&cik;</issuerCik></issuer>'
                '<reportingOwner><reportingOwnerId><rptOwnerCik>1234567890</rptOwnerCik>'
                '<rptOwnerName>DOE JOHN</rptOwnerName></reportingOwnerId></reportingOwner>'
                '<nonDerivativeTable><nonDerivativeTransaction>'
                '<transactionDate><value>2026-01-02</value></transactionDate>'
                '<transactionCoding><transactionCode>P</transactionCode></transactionCoding>'
                '<transactionAmounts><transactionShares><value>100</value></transactionShares>'
                '<transactionPricePerShare><value>50.00</value></transactionPricePerShare>'
                '</transactionAmounts></nonDerivativeTransaction></nonDerivativeTable>'
                '</ownershipDocument>')
    result = parse_form4_xml(xml_text.encode(encoding), acceptance_time=BASE)
    assert result.purchases == ()
    assert result.errors
    assert any("disallowed" in e for e in result.errors)


@pytest.mark.parametrize("bad_form", ["8-K", None, 42])
def test_8k_recent_form_not_list_recorded(bad_form):
    """F6: non-list filings.recent.form is recorded, never silent."""
    payload = {"cik": 320193, "filings": {"recent": {"form": bad_form,
                                                     "accessionNumber": [ACC],
                                                     "items": ["1.01"]}}}
    result = parse_8k_events(payload, retrieved_at=RETRIEVED)
    assert result.events == ()
    assert len(result.errors) == 1
    assert "filings.recent.form" in result.errors[0]
