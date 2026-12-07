"""SPEC-W7-04 -- concentrated Alpaca catalyst engine & validation floor.

Fully offline: no broker, network, LLM, or live/paper Alpaca calls.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from src.catalyst_scanner import (
    CATALYST_MAX_SPREAD_BPS,
    CATALYST_MARKET_CAP_MAX_USD,
    CATALYST_MARKET_CAP_MIN_USD,
    CATALYST_MIN_ADV_USD,
    CATALYST_MIN_PRICE,
    CATALYST_PREFERRED_ADV_USD,
    CatalystDataError,
    CatalystScanner,
    CatalystUniverseFilter,
    build_pead_entry_order,
    evaluate_catalyst_exit,
    passes_catalyst_universe,
    scan_form4_cluster,
    scan_material_8k_catalyst,
    scan_pead_catalyst,
)
from src.intel.filter import FILTER_VERSION
from src.intel.models import IntelEvent, compute_content_hash, compute_event_id
from src.intel.ontology import (
    AMBIGUOUS_TICKERS,
    DEFAULT_ONTOLOGY,
    OntologyIntegrityError,
    load_sec_cik_ontology,
)
from src.intel.service import (
    SIGNED_INTEL_FEATURE_FIELDS,
    IntelService,
)
from src.intel.store import IntelStore
from src.strategist import (
    MAX_CATALYST_PAIRWISE_CORRELATION,
    MAX_CATALYST_SYMBOL_WEIGHT,
    VOLATILITY_TARGET_ANNUAL,
    OffensiveCatalystAllocation,
    PortfolioStrategist,
    allocate_offensive_catalysts,
)
from src.validation import (
    PanelWalkForwardReport,
    ValidationGateError,
    ValidationMetrics,
    assert_validation_gate,
)

UTC = timezone.utc
T = datetime(2026, 12, 4, 21, 0, tzinfo=UTC)
SYMBOL = "ACME"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _universe(**overrides):
    payload = {
        "symbol": SYMBOL,
        "market_cap_usd": 1_000_000_000.0,
        "price": 25.0,
        "adv_usd": 10_000_000.0,
        "quoted_spread_bps": 8.0,
        "asset_class": "equity",
        "name": "Acme Industrial Corp",
    }
    payload.update(overrides)
    return payload


def _purchase(**overrides):
    record = {
        "insider_name": "Alice Officer",
        "insider_cik": "0000000001",
        "is_officer_or_director": True,
        "transaction_code": "P",
        "is_10b5_1": False,
        "shares": 1_000.0,
        "price_per_share": 60.0,
        "transaction_date": "2026-12-01",
        "available_at": "2026-12-01T21:00:00Z",
    }
    record.update(overrides)
    return record


def _filing(items, available_at="2026-12-04T12:00:00Z", **overrides):
    record = {"items": list(items), "available_at": available_at}
    record.update(overrides)
    return record


def _pead_verdict(decision="bullish_catalyst", p=0.70):
    return {
        "rubric_id": "catalyst_direction",
        "decision": decision,
        "p_best": p,
        "probabilities": {decision: p, "abstain": 1.0 - p},
    }


def _authenticity_verdict(decision="authentic", p=0.80):
    return {
        "rubric_id": "catalyst_authenticity",
        "decision": decision,
        "p_best": p,
    }


def _digest(relevance=0.80, direction=1):
    return {
        "event_id": "evt-1",
        "summary": "Material agreement signed",
        "relevance": relevance,
        "direction": direction,
        "catalyst_type": "material_agreement",
        "entities": (SYMBOL,),
    }


def _scan_pead(**overrides):
    filing = _filing(["2.02"], gap_pct=0.05, rvol=2.5, gap_z=2.2)
    filing.update(overrides.pop("filing", {}))
    kwargs = {
        "symbol": SYMBOL,
        "decision_time": T,
        "filing": filing,
        "s1_verdict": _pead_verdict(),
        "opening_stabilized": True,
    }
    kwargs.update(overrides)
    return scan_pead_catalyst(**kwargs)


def _scan_material(**overrides):
    filing = _filing(["1.01"], event_id="evt-1")
    filing.update(overrides.pop("filing", {}))
    kwargs = {
        "symbol": SYMBOL,
        "decision_time": T,
        "filing": filing,
        "digest": _digest(),
        "s1_verdict": _authenticity_verdict(),
    }
    kwargs.update(overrides)
    return scan_material_8k_catalyst(**kwargs)


def _scan_form4(**overrides):
    purchases = [
        _purchase(),
        _purchase(
            insider_name="Bob Director",
            insider_cik="0000000002",
            is_officer_or_director=False,
            role="Director",
            shares=1_000.0,
            price_per_share=60.0,
        ),
    ]
    kwargs = {
        "symbol": SYMBOL,
        "decision_time": T,
        "purchases": purchases,
        "filings": (),
        "close": 25.0,
        "sma_20": 23.0,
        "market_cap_usd": 1_000_000_000.0,
    }
    kwargs.update(overrides)
    return scan_form4_cluster(**kwargs)


# ---------------------------------------------------------------------------
# Dynamic SEC CIK ontology
# ---------------------------------------------------------------------------


def test_load_sec_cik_ontology_band_seed_preservation_and_determinism(tmp_path):
    payload = {
        "0": {
            "cik_str": 1174610,
            "ticker": "PSQ",
            "title": "ProShares Short QQQ",
            "market_cap_usd": 1_000_000_000.0,
        },
        "1": {
            "cik_str": 1847064,
            "ticker": "PSQH",
            "title": "PSQ Holdings, Inc.",
            "market_cap_usd": 1_000_000_000.0,
        },
        "2": {
            "cik_str": 1234567,
            "ticker": "INBAND",
            "title": "In Band Industrial Corp",
            "market_cap_usd": 1_000_000_000.0,
        },
        "4": {
            "cik_str": 1234568,
            "ticker": "SMALLCO",
            "title": "Small Co",
            "market_cap_usd": 100_000_000.0,
        },
        "5": {
            "cik_str": 1234569,
            "ticker": "BIGCO",
            "title": "Big Co",
            "market_cap_usd": 20_000_000_000.0,
        },
        "6": {
            "cik_str": 1234570,
            "ticker": "NOCAP",
            "title": "No Cap Co",
        },
        # Same issuer, two share-class tickers -> one entity + alias.
        "7": {
            "cik_str": 1234571,
            "ticker": "DUAL",
            "title": "Dual Class Corp",
            "market_cap_usd": 2_000_000_000.0,
        },
        "8": {
            "cik_str": 1234571,
            "ticker": "DUALA",
            "title": "Dual Class Corp",
            "market_cap_usd": 2_000_000_000.0,
        },
    }
    path = tmp_path / "company_tickers.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = load_sec_cik_ontology(path)
    assert loaded.resolve_exact("PSQ").entity_id == "etf:US:PSQ"
    assert loaded.resolve_exact("PSQ").cik == "0001174610"
    assert loaded.resolve_exact("PSQH").entity_id == "equity:US:PSQH"
    assert loaded.resolve_exact("PSQH").cik == "0001847064"
    assert loaded.resolve_exact("PSQ").asset_class == "etf"
    assert loaded.resolve_exact("PSQH").asset_class == "equity"
    assert loaded.resolve_exact("INBAND").cik == "0001234567"
    assert loaded.resolve_exact("NOCAP").cik == "0001234570"
    assert loaded.resolve_exact("DUALA").entity_id == "equity:US:DUAL"
    for ticker in ("SMALLCO", "BIGCO"):
        with pytest.raises(Exception):
            loaded.resolve_exact(ticker)
    assert set(AMBIGUOUS_TICKERS) == {"SH", "DOG", "AI", "MO", "ALL", "KEY"}
    assert loaded.content_fingerprint == load_sec_cik_ontology(path).content_fingerprint

    # A conflicting snapshot identity never overwrites the canonical seed.
    conflicting = load_sec_cik_ontology(
        [{"cik_str": 999999999, "ticker": "PSQH", "title": "PSQ Holdings, Inc."}]
    )
    assert conflicting.resolve_exact("PSQH").cik == "0001847064"
    assert conflicting.resolve_exact("PSQH").entity_id == "equity:US:PSQH"

    # List-of-dicts shape round-trips to the identical deterministic registry.
    list_payload = [dict(record) for record in payload.values()]
    assert (
        load_sec_cik_ontology(list_payload).content_fingerprint
        == loaded.content_fingerprint
    )


def test_load_sec_cik_ontology_never_mutates_existing_seed_entities(tmp_path):
    snapshot = [
        {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
        {"cik_str": 1174610, "ticker": "SH", "title": "ProShares Short S&P500"},
        {"cik_str": 1847064, "ticker": "PSQH", "title": "PSQ Holdings, Inc."},
        {"cik_str": 999999, "ticker": "NEWCO", "title": "New World Co"},
    ]
    path = tmp_path / "tickers.json"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    loaded = load_sec_cik_ontology(path)
    seed_aapl = DEFAULT_ONTOLOGY.resolve_exact("AAPL")
    assert loaded.resolve_exact("AAPL") == seed_aapl
    assert loaded.resolve_exact("AAPL").cik is None
    assert loaded.resolve_exact("SH", asset_class="etf").entity_id == "etf:US:SH"
    assert loaded.resolve_exact("SH", asset_class="etf").cik == "0001174610"
    assert loaded.resolve_exact("PSQH").cik == "0001847064"
    assert loaded.resolve_exact("NEWCO").cik == "0000999999"
    # No duplicate seed entity and no merged/overwritten CIK.
    assert len([e for e in loaded.entities if e.ticker == "PSQH"]) == 1
    assert len([e for e in loaded.entities if e.ticker == "SH"]) == 1


def test_load_sec_cik_ontology_market_cap_bounds_are_optional(tmp_path):
    path = tmp_path / "tickers.json"
    path.write_text(
        json.dumps(
            [
                {"cik_str": 1, "ticker": "AONE", "title": "A One", "market_cap_usd": 300_000_000},
                {"cik_str": 2, "ticker": "ATWO", "title": "A Two", "market_cap_usd": 10_000_000_000},
                {"cik_str": 3, "ticker": "ATHREE", "title": "A Three", "market_cap_usd": 299_999_999},
                {"cik_str": 4, "ticker": "AFOUR", "title": "A Four", "market_cap_usd": 10_000_000_001},
            ]
        ),
        encoding="utf-8",
    )
    loaded = load_sec_cik_ontology(path)
    assert loaded.resolve_exact("AONE").cik == "0000000001"
    assert loaded.resolve_exact("ATWO").cik == "0000000002"
    with pytest.raises(Exception):
        loaded.resolve_exact("ATHREE")
    with pytest.raises(Exception):
        loaded.resolve_exact("AFOUR")

    # Bounds can be disabled explicitly; every finite-cap record is included.
    unrestricted = load_sec_cik_ontology(
        path, min_market_cap_usd=None, max_market_cap_usd=None
    )
    assert unrestricted.resolve_exact("ATHREE").cik == "0000000003"
    assert unrestricted.resolve_exact("AFOUR").cik == "0000000004"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        [],
        [{"ticker": "X", "title": "Missing CIK"}],
        [{"cik_str": 1, "title": "Missing Ticker"}],
        [{"cik_str": 1, "ticker": "X"}],
        [{"cik_str": True, "ticker": "X", "title": "Bool CIK"}],
        [{"cik_str": 1, "ticker": "BAD TICKER", "title": "Bad Ticker"}],
        [{"cik_str": 1, "ticker": "X", "title": "Bad Cap", "market_cap_usd": math.nan}],
        [{"cik_str": 1, "ticker": "X", "title": "Bad Cap", "market_cap_usd": True}],
        ["not-a-record"],
    ],
)
def test_load_sec_cik_ontology_fails_closed_on_malformed_payload(tmp_path, payload):
    path = tmp_path / "tickers.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises((OntologyIntegrityError, ValueError)):
        load_sec_cik_ontology(path)


def test_load_sec_cik_ontology_fails_closed_on_missing_or_corrupt_file(tmp_path):
    with pytest.raises(OntologyIntegrityError):
        load_sec_cik_ontology(tmp_path / "missing.json")
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    with pytest.raises(OntologyIntegrityError):
        load_sec_cik_ontology(corrupt)
    with pytest.raises(OntologyIntegrityError):
        load_sec_cik_ontology(
            tmp_path / "missing.json", min_market_cap_usd=10, max_market_cap_usd=1
        )


# ---------------------------------------------------------------------------
# Universe filter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ticker", ["TLT", "IEF", "LQD", "HYG"])
def test_universe_hard_bans_duration_and_credit_etfs(ticker):
    assert passes_catalyst_universe(
        **_universe(symbol=ticker, asset_class="etf", name="Bond ETF")
    ) is False


@pytest.mark.parametrize(
    "ticker",
    [
        "PSQ",
        "SH",
        "DOG",
        "RWM",
        "SETH",
        "BITI",
        "SARK",
        "SQQQ",
        "SPXU",
        "SDOW",
        "QID",
        "SDS",
        "TZA",
        "SOXS",
        "UVXY",
        "VXX",
        "SPXS",
    ],
)
def test_universe_hard_bans_inverse_etfs(ticker):
    assert passes_catalyst_universe(
        **_universe(symbol=ticker, asset_class="etf", name="Inverse ETF")
    ) is False


def test_universe_ban_markers_and_flags():
    assert passes_catalyst_universe(
        **_universe(asset_class="etf", name="Acme Ultra Short QQQ ETF")
    ) is False
    assert passes_catalyst_universe(**_universe(is_inverse_etf=True)) is False
    assert passes_catalyst_universe(**_universe(is_inverse_etf=False)) is True


def test_universe_boundaries_and_preferred_adv():
    screen = CatalystUniverseFilter().evaluate(**_universe())
    assert screen.passed is True
    assert screen.preferred_adv_met is True
    assert screen.market_cap_usd == 1_000_000_000.0

    at_floor = CatalystUniverseFilter().evaluate(
        **_universe(
            market_cap_usd=CATALYST_MARKET_CAP_MIN_USD,
            price=CATALYST_MIN_PRICE,
            adv_usd=CATALYST_MIN_ADV_USD,
            quoted_spread_bps=CATALYST_MAX_SPREAD_BPS,
        )
    )
    assert at_floor.passed is True
    assert at_floor.preferred_adv_met is False

    assert passes_catalyst_universe(
        **_universe(market_cap_usd=CATALYST_MARKET_CAP_MIN_USD - 1)
    ) is False
    assert passes_catalyst_universe(
        **_universe(market_cap_usd=CATALYST_MARKET_CAP_MAX_USD + 1)
    ) is False
    assert passes_catalyst_universe(**_universe(price=4.99)) is False
    assert passes_catalyst_universe(
        **_universe(adv_usd=CATALYST_MIN_ADV_USD - 1)
    ) is False
    assert passes_catalyst_universe(**_universe(quoted_spread_bps=25.01)) is False
    assert passes_catalyst_universe(
        **_universe(adv_usd=CATALYST_PREFERRED_ADV_USD)
    ) is True


@pytest.mark.parametrize(
    "bad_value",
    [None, True, False, math.nan, math.inf, -math.inf, "1000000000"],
)
def test_universe_fails_closed_on_invalid_market_cap(bad_value):
    assert passes_catalyst_universe(**_universe(market_cap_usd=bad_value)) is False


@pytest.mark.parametrize("field", ["price", "adv_usd", "quoted_spread_bps"])
def test_universe_fails_closed_on_invalid_numeric_field(field):
    for bad_value in (None, True, math.nan, math.inf):
        assert passes_catalyst_universe(**_universe(**{field: bad_value})) is False


# ---------------------------------------------------------------------------
# S1 -- Form 4 cluster
# ---------------------------------------------------------------------------


def test_form4_cluster_positive_candidate_and_metadata():
    candidate = _scan_form4()
    assert candidate is not None
    assert candidate.catalyst_type == "form4_cluster"
    assert candidate.hold_days_min == 20
    assert candidate.hold_days_max == 60
    assert candidate.trailing_stop_atr_mult == 2.5
    assert candidate.metadata["distinct_insiders"] == 2
    assert candidate.metadata["total_buy_usd"] == pytest.approx(120_000.0)
    assert candidate.metadata["insider_cluster_usd_pct_mcap"] == pytest.approx(
        0.00012
    )
    assert candidate.available_at <= T


def test_form4_cluster_requires_two_distinct_officers_or_directors():
    only_one = [_purchase()]
    assert _scan_form4(purchases=only_one) is None
    duplicate_person = [
        _purchase(),
        _purchase(insider_name="Alice Officer", insider_cik="0000000001", shares=2_000.0),
    ]
    assert _scan_form4(purchases=duplicate_person) is None
    not_officer = [
        _purchase(is_officer_or_director=False),
        _purchase(
            insider_name="Bob Shareholder",
            insider_cik="0000000003",
            is_officer_or_director=False,
            role="10% Owner",
        ),
    ]
    assert _scan_form4(purchases=not_officer) is None


@pytest.mark.parametrize("code", ["S", "A", "M", "G", "F", "p", ""])
def test_form4_cluster_rejects_non_open_market_purchase_codes(code):
    purchases = [_purchase(), _purchase(insider_cik="0000000002", insider_name="Bob", transaction_code=code)]
    assert _scan_form4(purchases=purchases) is None


@pytest.mark.parametrize("bad_flag", [True, None, "false", 0])
def test_form4_cluster_rejects_10b5_1_or_missing_flag(bad_flag):
    purchases = [
        _purchase(),
        _purchase(
            insider_cik="0000000002",
            insider_name="Bob",
            is_10b5_1=bad_flag,
            is_10b5_1_plan=None,
        ),
    ]
    assert _scan_form4(purchases=purchases) is None


def test_form4_cluster_rejects_missing_ten_b5_flag_entirely():
    purchases = [
        _purchase(is_10b5_1=None),
        _purchase(insider_cik="0000000002", insider_name="Bob", is_10b5_1_plan=None),
    ]
    for record in purchases:
        record.pop("is_10b5_1", None)
    assert _scan_form4(purchases=purchases) is None


def test_form4_cluster_rejects_below_100k_notional():
    purchases = [
        _purchase(shares=100.0, price_per_share=60.0),
        _purchase(insider_cik="0000000002", insider_name="Bob", shares=100.0, price_per_share=60.0),
    ]
    assert _scan_form4(purchases=purchases) is None
    # Price-less rows are never fabricated into a notional.
    purchases[1].pop("price_per_share")
    purchases[1].pop("shares")
    purchases[1]["aggregate_usd"] = 60_000.0
    assert _scan_form4(purchases=purchases) is None


@pytest.mark.parametrize("item", ["1.03", "3.01", "4.02"])
def test_form4_cluster_rejects_distress_8k_in_window(item):
    distress = _filing([item], available_at="2026-12-02T12:00:00Z")
    assert _scan_form4(filings=(distress,)) is None
    # Distress outside the lookback window is not a veto.
    old_distress = _filing([item], available_at="2026-10-01T12:00:00Z")
    assert _scan_form4(filings=(old_distress,)) is not None


def test_form4_cluster_rejects_no_trend_confirmation():
    assert _scan_form4(close=22.0, sma_20=23.0) is None
    assert _scan_form4(close=23.0, sma_20=23.0) is None
    with pytest.raises(CatalystDataError):
        _scan_form4(close=math.nan, sma_20=23.0)


def test_form4_cluster_excludes_future_and_naive_timestamps():
    future = _purchase(available_at="2026-12-05T12:00:00Z")
    assert _scan_form4(purchases=[future]) is None
    naive = _purchase(available_at=datetime(2026, 12, 1, 21, 0))
    assert _scan_form4(purchases=[naive]) is None
    # One future + one knowable purchase => only one distinct insider.
    assert _scan_form4(purchases=[_purchase(), future]) is None


def test_form4_cluster_rejects_out_of_window_purchase():
    old = _purchase(transaction_date="2026-10-01")
    assert _scan_form4(purchases=[old]) is None


# ---------------------------------------------------------------------------
# S2 -- PEAD
# ---------------------------------------------------------------------------


def test_pead_positive_candidate_metadata():
    candidate = _scan_pead()
    assert candidate is not None
    assert candidate.catalyst_type == "pead"
    assert candidate.hold_days_min == 20
    assert candidate.hold_days_max == 60
    assert candidate.trailing_stop_atr_mult == 2.0
    assert candidate.metadata["pead_gap_z"] == pytest.approx(2.2)
    assert candidate.metadata["gap_pct"] == pytest.approx(0.05)
    assert candidate.metadata["rvol"] == pytest.approx(2.5)


def test_pead_rejects_stale_future_or_naive_8k():
    assert _scan_pead(filing={"available_at": "2026-12-03T19:00:00Z"}) is None
    assert _scan_pead(filing={"available_at": "2026-12-05T01:00:00Z"}) is None
    assert _scan_pead(filing={"available_at": datetime(2026, 12, 4, 12, 0)}) is None
    assert _scan_pead(filing={"available_at": None}) is None


def test_pead_requires_item_2_02():
    assert _scan_pead(filing={"items": ["8.01"], "gap_pct": 0.05, "rvol": 2.5}) is None


@pytest.mark.parametrize("gap", [0.0399, 0.0, -0.05, math.nan, True])
def test_pead_rejects_gap_below_four_percent_or_invalid(gap):
    assert _scan_pead(filing={"gap_pct": gap}) is None


@pytest.mark.parametrize("rvol", [1.99, 0.0, math.inf, True])
def test_pead_rejects_weak_or_invalid_rvol(rvol):
    assert _scan_pead(filing={"rvol": rvol}) is None


@pytest.mark.parametrize(
    "verdict",
    [
        _pead_verdict("bullish_catalyst", 0.649),
        _pead_verdict("bearish_catalyst", 0.90),
        _pead_verdict("abstain", 0.90),
        {"rubric_id": "catalyst_direction", "decision": "bullish_catalyst"},
    ],
)
def test_pead_rejects_system1_non_bullish_or_low_probability(verdict):
    assert _scan_pead(s1_verdict=verdict) is None


def test_pead_requires_opening_stabilization():
    assert _scan_pead(opening_stabilized=False) is None
    assert _scan_pead(opening_stabilized=None) is None


def test_pead_entry_order_shape_and_fractional_quantity():
    order = build_pead_entry_order(
        "ACME", 2.5, ask=10.0, opening_stabilized=True
    )
    assert order.symbol == "ACME"
    assert order.qty == pytest.approx(2.5)
    assert order.order_type == "limit"
    assert order.time_in_force == "day"
    assert order.side == "buy"
    assert order.reduce_only is False
    assert order.limit_price == pytest.approx(10.0 * 1.0005)
    payload = order.as_dict()
    assert payload["time_in_force"] == "day"
    assert payload["limit_price"] == pytest.approx(10.005)


@pytest.mark.parametrize("ask", [0.0, -1.0, math.nan, math.inf, True, None])
def test_pead_entry_order_rejects_invalid_ask(ask):
    with pytest.raises(CatalystDataError):
        build_pead_entry_order(
            "ACME", 1.0, ask=ask, opening_stabilized=True
        )


@pytest.mark.parametrize("qty", [0.0, -1.0, math.nan, math.inf, True])
def test_pead_entry_order_rejects_invalid_quantity(qty):
    with pytest.raises(CatalystDataError):
        build_pead_entry_order(
            "ACME", qty, ask=10.0, opening_stabilized=True
        )


def test_pead_entry_order_fails_closed_without_stabilization():
    with pytest.raises(CatalystDataError):
        build_pead_entry_order("ACME", 1.0, ask=10.0, opening_stabilized=False)
    with pytest.raises(CatalystDataError):
        build_pead_entry_order(
            "ACME", 1.0, ask=10.0, opening_stabilized=True, reduce_only=True
        )


# ---------------------------------------------------------------------------
# S3 -- material 8-K
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("item", ["1.01", "2.01", "5.02"])
def test_material_8k_positive_for_each_item(item):
    candidate = _scan_material(filing={"items": [item]})
    assert candidate is not None
    assert candidate.catalyst_type == "material_8k"
    assert candidate.hold_days_min == 10
    assert candidate.hold_days_max == 20
    assert candidate.metadata["digest_signed_score"] == pytest.approx(0.80)
    assert candidate.metadata["digest_direction"] == 1


@pytest.mark.parametrize(
    "digest",
    [
        _digest(relevance=0.749),
        _digest(relevance=math.nan),
        _digest(direction=0),
        _digest(direction=-1),
        _digest(direction=True),
        {"relevance": 0.90},
    ],
)
def test_material_8k_rejects_invalid_signed_digest(digest):
    assert _scan_material(digest=digest) is None


@pytest.mark.parametrize(
    "verdict",
    [
        _authenticity_verdict("not_authentic", 0.95),
        _authenticity_verdict("abstain", 0.95),
        {"rubric_id": "catalyst_authenticity", "decision": None},
    ],
)
def test_material_8k_rejects_non_authentic_system1(verdict):
    assert _scan_material(s1_verdict=verdict) is None


def test_material_8k_rejects_future_available_or_distress_overlap():
    assert _scan_material(filing={"available_at": "2026-12-05T01:00:00Z"}) is None
    assert _scan_material(filing={"items": ["1.01", "1.03"]}) is None


def test_material_8k_rejects_non_material_or_mismatched_digest():
    assert _scan_material(filing={"items": ["8.01"]}) is None
    assert _scan_material(digest={**_digest(), "event_id": "other"}) is None


# ---------------------------------------------------------------------------
# Unified scanner
# ---------------------------------------------------------------------------


def test_unified_scanner_dispatches_and_enforces_universe():
    pead_payload = {
        **_universe(),
        "filing": _filing(["2.02"], gap_pct=0.05, rvol=2.5, gap_z=2.2),
        "s1_verdict": _pead_verdict(),
        "opening_stabilized": True,
    }
    form4_payload = {
        **_universe(symbol="INBAND"),
        "purchases": [
            _purchase(),
            _purchase(
                insider_cik="0000000002",
                insider_name="Bob",
                role="Director",
                is_officer_or_director=False,
            ),
        ],
        "close": 25.0,
        "sma_20": 23.0,
        "market_cap_usd": 1_000_000_000.0,
    }
    material_payload = {
        **_universe(symbol="BIGEVENT"),
        "filing": _filing(["5.02"], event_id="evt-1"),
        "digest": _digest(),
        "s1_verdict": _authenticity_verdict(),
    }
    banned_payload = {
        **_universe(symbol="TLT", asset_class="etf"),
        "purchases": form4_payload["purchases"],
        "close": 25.0,
        "sma_20": 23.0,
        "market_cap_usd": 1_000_000_000.0,
    }
    scanner = CatalystScanner()
    results = scanner.scan(
        decision_time=T,
        form4_payloads=[form4_payload, banned_payload],
        pead_payloads=[pead_payload],
        material_8k_payloads=[material_payload],
    )
    assert {candidate.symbol for candidate in results} == {
        "ACME",
        "INBAND",
        "BIGEVENT",
    }
    assert {candidate.catalyst_type for candidate in results} == {
        "pead",
        "form4_cluster",
        "material_8k",
    }
    assert results == tuple(
        sorted(results, key=lambda c: (-c.score, c.symbol, c.catalyst_type))
    )


def test_unified_scanner_rejects_missing_universe_fields():
    payload = {
        **_universe(),
        "filing": _filing(["2.02"], gap_pct=0.05, rvol=2.5),
        "s1_verdict": _pead_verdict(),
        "opening_stabilized": True,
    }
    payload.pop("adv_usd")
    assert (
        CatalystScanner().scan(decision_time=T, pead_payloads=[payload])
        == ()
    )


# ---------------------------------------------------------------------------
# Exit evaluator
# ---------------------------------------------------------------------------


def _exit(**overrides):
    kwargs = {
        "symbol": SYMBOL,
        "entry_price": 100.0,
        "current_price": 101.0,
        "peak_price": 100.0,
        "atr_14": 1.0,
        "days_held": 1.0,
        "hold_days_max": 60,
        "trailing_stop_atr_mult": 2.5,
        "thesis_integrity": None,
    }
    kwargs.update(overrides)
    return evaluate_catalyst_exit(**kwargs)


def test_exit_trailing_atr_stop_is_reduce_only():
    decision = _exit(current_price=95.0, peak_price=100.0, atr_14=2.0)
    assert decision.should_exit is True
    assert decision.reduce_only is True
    assert "trailing_atr_stop" in decision.reasons


def test_exit_hard_minus_12_percent_is_reduce_only():
    decision = _exit(current_price=88.0, peak_price=90.0, atr_14=1.0)
    assert decision.should_exit is True
    assert decision.reduce_only is True
    assert "hard_stop_-12pct" in decision.reasons
    assert not _exit(current_price=88.01, peak_price=90.0, atr_14=1.0).should_exit


def test_exit_time_stop_is_reduce_only():
    decision = _exit(days_held=60, hold_days_max=60)
    assert decision.should_exit is True
    assert decision.reduce_only is True
    assert "time_stop" in decision.reasons


def test_exit_thesis_broken_requires_070_probability():
    broken = {
        "rubric_id": "thesis_integrity",
        "decision": "broken",
        "p_best": 0.70,
    }
    decision = _exit(thesis_integrity=broken)
    assert decision.should_exit is True
    assert decision.reduce_only is True
    assert "thesis_integrity_broken" in decision.reasons

    below = dict(broken, p_best=0.699)
    quiet = _exit(thesis_integrity=below)
    assert quiet.should_exit is False
    assert quiet.reduce_only is False


def test_exit_no_trigger_is_not_an_exit():
    decision = _exit()
    assert decision.should_exit is False
    assert decision.reduce_only is False
    assert decision.reasons == ()


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("entry_price", math.nan),
        ("current_price", math.inf),
        ("peak_price", True),
        ("atr_14", 0.0),
        ("days_held", -1.0),
        ("hold_days_max", None),
        ("trailing_stop_atr_mult", math.inf),
    ],
)
def test_exit_fails_closed_on_invalid_inputs(field, bad_value):
    with pytest.raises(CatalystDataError):
        _exit(**{field: bad_value})


# ---------------------------------------------------------------------------
# Concentrated offensive strategist
# ---------------------------------------------------------------------------


def _catalyst_candidates(count=10, *, gap_start=1.0):
    return [
        {
            "symbol": f"S{index}",
            "catalyst_type": "pead",
            "metadata": {
                "pead_gap_z": gap_start + index * 0.1,
                "s1_signed_conviction": 0.5,
            },
        }
        for index in range(count)
    ]


def _diagonal_cov(symbols, daily_vol=0.20):
    values = np.eye(len(symbols)) * float(daily_vol) ** 2
    return pd.DataFrame(values, index=symbols, columns=symbols)


def test_concentrated_slots_scale_from_five_to_eight_and_sgov_is_zero():
    candidates = _catalyst_candidates()
    symbols = [candidate["symbol"] for candidate in candidates]
    covariance = _diagonal_cov(symbols)
    expected = {symbol: 0.05 for symbol in symbols}

    mid = allocate_offensive_catalysts(
        equity=3_000.0,
        candidates=candidates,
        expected_returns=expected,
        covariance=covariance,
        as_of=T,
    )
    assert 4 <= mid.slot_count <= 5
    assert mid.target_slots == 5
    assert mid.sgov_weight == 0.0
    assert mid.sgov_notional == 0.0
    assert mid.gross_weight == pytest.approx(1.0)
    assert all(weight <= 0.25 + 1e-12 for weight in mid.weights.values())

    full = allocate_offensive_catalysts(
        equity=10_000.0,
        candidates=candidates,
        expected_returns=expected,
        covariance=covariance,
        as_of=T,
    )
    assert 6 <= full.slot_count <= 8
    assert full.target_slots == 8
    assert full.sgov_weight == 0.0
    assert full.sgov_notional == 0.0
    assert full.gross_weight == pytest.approx(1.0)


def test_sgov_receives_only_unallocated_residual():
    candidates = _catalyst_candidates(count=3)
    symbols = [candidate["symbol"] for candidate in candidates]
    covariance = _diagonal_cov(symbols)
    allocation = allocate_offensive_catalysts(
        equity=10_000.0,
        candidates=candidates,
        expected_returns={symbol: 0.05 for symbol in symbols},
        covariance=covariance,
    )
    assert allocation.slot_count == 3
    assert allocation.gross_weight == pytest.approx(0.75)
    assert allocation.sgov_weight == pytest.approx(0.25)
    assert allocation.sgov_notional == pytest.approx(2_500.0)
    assert allocation.gross_weight + allocation.sgov_weight == pytest.approx(1.0)


def test_volatility_target_scales_gross_and_leaves_sgov_residual():
    candidates = _catalyst_candidates()
    symbols = [candidate["symbol"] for candidate in candidates]
    covariance = _diagonal_cov(symbols, daily_vol=0.75)
    allocation = allocate_offensive_catalysts(
        equity=10_000.0,
        candidates=candidates,
        expected_returns={symbol: 0.05 for symbol in symbols},
        covariance=covariance,
    )
    assert allocation.portfolio_volatility <= VOLATILITY_TARGET_ANNUAL + 1e-9
    assert allocation.volatility_scale < 1.0
    assert allocation.gross_weight < 1.0
    assert allocation.sgov_weight == pytest.approx(1.0 - allocation.gross_weight)
    assert allocation.sgov_notional == pytest.approx(10_000.0 * allocation.sgov_weight)


def test_allocator_uses_annualized_estimate_covariance_output():
    from src.strategist import InterdayStrategist, StrategistConfig

    symbols = ["A", "B", "C", "D"]
    cfg = StrategistConfig(
        core_universe=tuple(symbols),
        hedge_universe=(),
        max_gross_exposure=1.0,
        max_net_exposure=1.0,
        max_symbol_weight=0.25,
        max_hedge_weight=0.25,
        volatility_target=0.25,
        covariance_halflife_days=63,
        covariance_shrinkage=0.0,
        covariance_eigen_floor=1e-10,
        risk_aversion=8.0,
        turnover_penalty_bps=0.0,
        hedge_decay_penalty_bps=0.0,
        min_hedge_effectiveness=0.15,
    )
    strategist = InterdayStrategist(
        config=cfg, feature_store=object(), model_registry=None
    )
    rng = np.random.default_rng(7)
    index = pd.date_range("2025-01-01", periods=120, freq="D", tz="UTC")
    returns = pd.DataFrame(
        {symbol: rng.normal(0.0, 0.01, size=120) for symbol in symbols},
        index=index,
    )
    covariance = strategist.estimate_covariance(
        returns, halflife_days=63, shrinkage=0.0
    )
    # W7-01 annualizes once: a 1%-daily-vol asset is ~15.87% annualized
    # (sampling noise on 120 draws keeps this well above the raw 1% daily).
    annual_vol = math.sqrt(float(covariance.loc["A", "A"]))
    assert 0.10 <= annual_vol <= 0.22
    allocation = allocate_offensive_catalysts(
        equity=3_000.0,
        candidates=[
            {
                "symbol": symbol,
                "catalyst_type": "pead",
                "metadata": {"pead_gap_z": 2.0},
            }
            for symbol in symbols
        ],
        expected_returns={symbol: 0.05 for symbol in symbols},
        covariance=covariance,
    )
    assert allocation.slot_count == 4
    assert allocation.sgov_weight == 0.0


def test_pairwise_correlation_cap_uses_annualized_covariance():
    candidates = _catalyst_candidates()
    symbols = [candidate["symbol"] for candidate in candidates]
    covariance = _diagonal_cov(symbols)
    covariance.iloc[8, 9] = covariance.iloc[9, 8] = 0.04 * 0.99
    allocation = allocate_offensive_catalysts(
        equity=10_000.0,
        candidates=candidates,
        expected_returns={symbol: 0.05 for symbol in symbols},
        covariance=covariance,
    )
    assert allocation.diagnostics["correlation_rejections"] >= 1.0
    assert not ("S9" in allocation.weights and "S8" in allocation.weights)
    assert MAX_CATALYST_PAIRWISE_CORRELATION == 0.85


def test_max_symbol_weight_is_hard_capped():
    symbols = ["LOWVOL", "B", "C", "D"]
    covariance = pd.DataFrame(
        np.diag([0.05**2, 0.20**2, 0.20**2, 0.20**2]),
        index=symbols,
        columns=symbols,
    )
    candidates = [
        {
            "symbol": symbol,
            "catalyst_type": "pead",
            "metadata": {"pead_gap_z": 1.0},
        }
        for symbol in symbols
    ]
    allocation = allocate_offensive_catalysts(
        equity=3_000.0,
        candidates=candidates,
        expected_returns={symbol: 0.05 for symbol in symbols},
        covariance=covariance,
    )
    assert max(allocation.weights.values()) <= 0.25 + 1e-12
    assert MAX_CATALYST_SYMBOL_WEIGHT == 0.25
    assert VOLATILITY_TARGET_ANNUAL == 0.25


def test_strategist_filters_non_positive_or_missing_signed_features():
    symbols = ["S0", "S1"]
    covariance = _diagonal_cov(symbols)
    candidates = [
        {
            "symbol": "S0",
            "catalyst_type": "material_8k",
            "metadata": {"digest_signed_score": -0.9},
        },
        {
            "symbol": "S1",
            "catalyst_type": "form4_cluster",
            "metadata": {"insider_cluster_usd_pct_mcap": 0.001},
        },
    ]
    allocation = allocate_offensive_catalysts(
        equity=3_000.0,
        candidates=candidates,
        expected_returns={"S0": 0.05, "S1": 0.05},
        covariance=covariance,
    )
    assert "S0" not in allocation.weights
    assert "S1" in allocation.weights


def test_strategist_expected_return_filter_and_portfolio_facade():
    symbols = ["S0", "S1"]
    covariance = _diagonal_cov(symbols)
    candidates = _catalyst_candidates(count=2)
    allocation = allocate_offensive_catalysts(
        equity=3_000.0,
        candidates=candidates,
        expected_returns={"S0": -0.01, "S1": 0.05},
        covariance=covariance,
    )
    assert "S0" not in allocation.weights
    assert "S1" in allocation.weights

    facade = PortfolioStrategist(sgov_symbol="SGOV")
    via_facade = facade.allocate_offensive_catalysts(
        equity=3_000.0,
        candidates=candidates,
        expected_returns={"S0": 0.05, "S1": 0.05},
        covariance=covariance,
        as_of=T,
    )
    assert isinstance(via_facade, OffensiveCatalystAllocation)
    assert via_facade.sgov_symbol == "SGOV"
    assert set(via_facade.symbols) <= {"S0", "S1"}


def test_strategist_below_catalyst_equity_floor_holds_sgov_residual():
    symbols = ["S0"]
    allocation = allocate_offensive_catalysts(
        equity=2_000.0,
        candidates=_catalyst_candidates(count=1),
        expected_returns={"S0": 0.05},
        covariance=_diagonal_cov(symbols),
    )
    assert allocation.slot_count == 0
    assert allocation.sgov_weight == 1.0
    assert allocation.sgov_notional == pytest.approx(2_000.0)


# ---------------------------------------------------------------------------
# IntelService signed features
# ---------------------------------------------------------------------------


def _intel_event(
    *,
    source,
    natural_key,
    event_time,
    raw,
    entity="equity:US:AAPL",
    title="Apple event",
):
    available = event_time
    full_raw = {"natural_key": natural_key, **raw}
    return IntelEvent(
        event_id=compute_event_id(source, natural_key, available),
        source=source,
        source_version="1.0.0",
        event_time=event_time,
        available_at=available,
        retrieved_at=available + timedelta(seconds=1),
        entity_ids=(entity,),
        title=title,
        body=title,
        url=None,
        content_hash=compute_content_hash(full_raw),
        revision_id=f"rev-{natural_key}",
        raw=full_raw,
        ontology_version=DEFAULT_ONTOLOGY.ontology_version,
        filter_version=FILTER_VERSION,
    )


def test_intel_service_emits_four_signed_features_with_pit_discipline(tmp_path):
    pead_event = _intel_event(
        source="sec_8k",
        natural_key="pead-1",
        event_time=T - timedelta(hours=2),
        raw={
            "items": ["2.02"],
            "form": "8-K",
            "pead_gap_z": 2.4,
            "digest_signed_score": 0.8,
            "s1_signed_conviction": 0.6,
        },
        title="Apple 8-K Item 2.02 results",
    )
    form4_event = _intel_event(
        source="sec_form4",
        natural_key="form4-1",
        event_time=T - timedelta(hours=3),
        raw={
            "transaction_code": "P",
            "insiders": ["A", "B"],
            "distinct_insiders": 2,
            "aggregate_usd": 200_000.0,
            "market_cap_usd": 1_000_000_000.0,
        },
        title="Apple Form 4 insider purchase cluster",
    )
    future_event = _intel_event(
        source="sec_8k",
        natural_key="pead-future",
        event_time=T + timedelta(hours=1),
        raw={"items": ["2.02"], "pead_gap_z": 9.9},
        title="Apple future 8-K",
    )
    store = IntelStore(str(tmp_path / "intel.db"))
    service = IntelService(store, ontology=DEFAULT_ONTOLOGY)
    result = service.ingest(
        [pead_event, form4_event, future_event], as_of=T
    )
    assert {event.event_id for event in result.ingested} == {
        pead_event.event_id,
        form4_event.event_id,
    }
    assert result.skipped_future == (future_event,)

    materialized = service.derive_intel_features(symbols=["AAPL"], as_of=T)
    values = {
        (record.entity_id, record.field): record.value
        for record in materialized.records
        if record.value is not None
    }
    assert values[("equity:US:AAPL", "intel:pead_gap_z")] == pytest.approx(2.4)
    assert values[
        ("equity:US:AAPL", "intel:insider_cluster_usd_pct_mcap")
    ] == pytest.approx(0.0002)
    assert values[("equity:US:AAPL", "intel:digest_signed_score")] == pytest.approx(0.8)
    assert values[("equity:US:AAPL", "intel:s1_signed_conviction")] == pytest.approx(0.6)
    assert set(SIGNED_INTEL_FEATURE_FIELDS) == {
        "intel:pead_gap_z",
        "intel:insider_cluster_usd_pct_mcap",
        "intel:digest_signed_score",
        "intel:s1_signed_conviction",
    }
    assert service.trace_feature("AAPL", "intel:pead_gap_z", T) == (
        pead_event.event_id,
    )
    assert service.trace_feature("AAPL", "intel:insider_cluster_usd_pct_mcap", T) == (
        form4_event.event_id,
    )

    # Before the events were knowable there is no value: absence tombstones,
    # never a look-ahead value.
    earlier = service.derive_intel_features(
        symbols=["AAPL"], as_of=T - timedelta(hours=4)
    )
    assert not [
        record
        for record in earlier.records
        if record.field in SIGNED_INTEL_FEATURE_FIELDS and record.value is not None
    ]
    assert service.trace_feature("AAPL", "intel:pead_gap_z", T - timedelta(hours=4)) == ()


# ---------------------------------------------------------------------------
# Validation gate G8
# ---------------------------------------------------------------------------


def _fold(fold_id=1, *, performance=True, **overrides):
    values = dict(
        fold_id=fold_id,
        n_train=100,
        n_test=20,
        rank_ic=0.05,
        hit_rate=0.55,
        mean_return=0.01,
        turnover=0.3,
        max_drawdown=-0.02 if performance else None,
        net_sharpe=0.8 if performance else None,
        cost_adjusted_pnl=0.03 if performance else None,
        n_return_windows=4 if performance else 0,
        performance_status="performance" if performance else "ic_only",
    )
    values.update(overrides)
    return ValidationMetrics(**values)


def _report(*, performance_folds=2, aggregate=None, folds=None):
    metrics = folds or [
        _fold(index + 1, performance=index < performance_folds)
        for index in range(3)
    ]
    agg = {
        "folds": 3.0,
        "requested_folds": 4.0,
        "skipped_folds": 1.0,
        "mean_rank_ic": 0.05,
        "mean_hit_rate": 0.55,
        "mean_return": 0.01,
        "mean_net_sharpe": 0.8 if performance_folds else None,
        "total_cost_adjusted_pnl": 0.06 if performance_folds else None,
        "worst_max_drawdown": -0.02 if performance_folds else None,
        "performance_folds": float(performance_folds),
        "ic_only_folds": float(3 - performance_folds),
    }
    if aggregate:
        agg.update(aggregate)
    return PanelWalkForwardReport(
        metrics_by_fold=list(metrics),
        aggregate=agg,
        leakage_checks={
            "no_train_after_test_start": True,
            "no_label_overlap": True,
            "all_symbols_split_by_time": True,
            "deterministic_after_shuffle": True,
            "embargo_covers_max_label_horizon": True,
        },
        requested_folds=4,
        skipped_folds=1,
    )


def test_g8_positive_oos_expectancy_passes_and_records_check():
    gate = assert_validation_gate(_report())
    assert gate.passed is True
    assert gate.checks["positive_oos_expectancy"] is True


@pytest.mark.parametrize(
    "aggregate",
    [
        {"cost_adjusted_pnl": -0.043},
        {"total_cost_adjusted_pnl": -0.043},
        {"mean_return": -0.043},
        {"cost_adjusted_pnl": 0.0},
        {"mean_return": 0.0},
        {"mean_return": None},
        {"mean_return": math.nan},
        {"mean_return": math.inf},
        {"total_cost_adjusted_pnl": None},
    ],
)
def test_g8_rejects_non_positive_or_missing_oos_metrics(aggregate):
    with pytest.raises(ValidationGateError) as excinfo:
        assert_validation_gate(_report(aggregate=aggregate))
    message = str(excinfo.value)
    assert "out-of-sample" in message
    assert "positive" in message or "missing" in message


def test_g8_negative_oos_model_is_allowed_only_by_explicit_opt_in():
    rejected = _report(aggregate={"cost_adjusted_pnl": -0.043})
    with pytest.raises(ValidationGateError):
        assert_validation_gate(rejected)
    allowed = assert_validation_gate(rejected, allow_negative_oos=True)
    assert allowed.passed is True
    assert allowed.checks["positive_oos_expectancy"] is True

    negative_mean = _report(aggregate={"mean_return": -0.043})
    with pytest.raises(ValidationGateError):
        assert_validation_gate(negative_mean)
    assert assert_validation_gate(
        negative_mean, allow_negative_oos=True
    ).passed is True


def test_g8_does_not_gate_ic_only_without_performance_claim():
    gate = assert_validation_gate(
        _report(performance_folds=0), accept_ic_only=True
    )
    assert gate.passed is True
    assert gate.evidence_grade == "ic_only"
    assert gate.checks["positive_oos_expectancy"] is True
