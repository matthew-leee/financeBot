"""SPEC-W7-02: Polymarket + Kalshi velocity printer (paper-pure).

100% offline: every engine/ledger lives under ``tmp_path`` and no test
touches the network.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.intel.models import canonical_json
from src.intel.recorder import BookSnapshot, InsufficientDepth
from src.venues import kalshi_paper, polymarket_paper, pm_arb_scanner, pm_velocity_engine
from src.venues.kalshi_paper import (
    KalshiPaperCollector,
    ceil_cent,
    compute_kalshi_maker_fee_usd,
    compute_kalshi_taker_fee_usd,
    depth_walked_cost as kalshi_depth_walked_cost,
    parse_kalshi_orderbook,
    validate_kalshi_url,
)
from src.venues.pm_arb_scanner import (
    DominatingPair,
    PartitionLeg,
    RuleEquivalenceReceipt,
    evaluate_cross_venue_parity,
    evaluate_monotonicity,
    scan_monotonicity_arb,
    scan_negrisk_partition,
    simulate_leg2_partial_unwind,
)
from src.venues.pm_velocity_engine import (
    LagPitEvent,
    PmVelocityEngine,
    learn_kappa_from_resolved,
    shrink_probability,
    simulate_taker_shadow_fill,
)
from src.venues.polymarket_paper import (
    OFFENSIVE_FORECAST_CAPS,
    OFFENSIVE_POSITION_CAPS,
    BlindEstimate,
    MarketMeta,
    PolymarketPaperEngine,
    PositionCaps,
    compute_polymarket_maker_fee_usd,
    compute_venue_taker_fee_usd,
    depth_walked_cost,
    get_venue_fee_profile,
    offensive_position_caps,
    polymarket_taker_rate_for_category,
    resolve_venue_profile,
    simulate_maker_fill,
)

UTC = timezone.utc
T0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 12, 1, 11, 0, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)
CLOSE = datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC)


def make_market(market_id="m1", *, category="economics", cluster="c1", ambiguous=False, rules="YES if it rains on the date."):
    return MarketMeta(
        market_id=market_id,
        question="Will it rain?",
        resolution_rules=rules,
        close_time=CLOSE,
        cluster_id=cluster,
        yes_token_id="yes-1",
        no_token_id="no-1",
        category=category,
        ambiguous_rules=ambiguous,
    )


def make_snapshot(market_id="m1", *, bids=((0.35, 1000.0),), asks=((0.40, 1000.0),), received_at=T1, venue="polymarket"):
    return BookSnapshot(
        venue=venue,
        market_id=market_id,
        exchange_ts=T1,
        received_at=received_at,
        bids=bids,
        asks=asks,
        checksum="chk",
        raw_hash="raw",
    )


def make_engine(tmp_path, name="e", market_category="economics"):
    blind = tmp_path / f"{name}-blind.jsonl"
    db = tmp_path / f"{name}-scores.db"
    engine = PolymarketPaperEngine(blind_log_path=blind, scoring_db_path=db)
    return engine, blind, db


def book_position(engine, market_id="m1", *, now=T1):
    snap = make_snapshot(market_id, bids=((0.35, 1000.0),), asks=((0.40, 1000.0),), received_at=now)
    return engine.on_book(
        snap, now=now, equity_usd=10000.0, requested_notional_usd=20.0,
        intel_cost_usd=1.0, fee_bps=0.0, taker_fee_rate=0.0, buffer_bps=0.0,
        caps=PositionCaps(max_depth_pct=1.0, min_position_pct=0.0),
    )


# ---------------------------------------------------------------------------
# 1. Durable SQLite _positions across restarts
# ---------------------------------------------------------------------------

def test_sqlite_positions_persist_across_engine_restarts(tmp_path):
    engine, blind, db = make_engine(tmp_path)
    market = make_market("m1")
    est = engine.estimate_blind(
        market, probability=0.90, lower_bound=0.80, rationale="r",
        evidence_event_ids=["e1"], model_or_rule="s", decided_at=T0,
    )
    positions = book_position(engine, "m1")
    assert len(positions) == 1
    pos = positions[0]
    # Positions DB lives next to the scoring ledger and holds the row.
    assert engine.positions_db_path.parent == db.parent
    assert engine.positions_db_path.name == db.stem + ".positions.db"
    assert engine.positions_db_path.exists()
    conn = sqlite3.connect(str(engine.positions_db_path))
    rows = conn.execute("SELECT position_id, market_id, side FROM _positions").fetchall()
    assert rows == [(pos.position_id, "m1", "YES")]
    erows = conn.execute("SELECT estimate_json FROM _position_estimates WHERE position_id=?", (pos.position_id,)).fetchall()
    assert len(erows) == 1
    payload = json.loads(erows[0][0])
    assert payload["estimate_id"] == est.estimate_id
    assert payload["odds_seen"] is False
    conn.close()
    engine.close()

    # Restart: a fresh engine reloads open positions + blind evidence.
    reopened = PolymarketPaperEngine(blind_log_path=blind, scoring_db_path=db)
    assert len(reopened.open_positions) == 1
    restored = reopened.open_positions[0]
    assert restored.position_id == pos.position_id
    assert restored.contracts == pytest.approx(pos.contracts)
    assert restored.entry_vwap == pytest.approx(pos.entry_vwap)
    assert restored.blind_estimate_id == est.estimate_id
    assert reopened.blind_estimates_for("m1")[0].estimate_id == est.estimate_id
    # reload() also never wipes open positions.
    reopened.reload()
    assert len(reopened.open_positions) == 1
    # Resolution after restart scores once and removes the persisted row.
    scores = reopened.on_resolution("m1", 1, resolved_at=T2)
    assert len(scores) == 1
    assert reopened.open_positions == ()
    reopened.close()
    again = PolymarketPaperEngine(blind_log_path=blind, scoring_db_path=db)
    assert again.open_positions == ()
    assert len(again._scoring_ledger.all_scores()) == 1
    again.close()


# ---------------------------------------------------------------------------
# 2. Global vs US Polymarket fee profiles
# ---------------------------------------------------------------------------

def test_global_vs_us_polymarket_fee_math_and_fail_closed(monkeypatch):
    # Global: geopolitics free, economics 1%, finance 5%.
    assert polymarket_taker_rate_for_category("geopolitics", "polymarket_global") == 0.0
    assert polymarket_taker_rate_for_category("economics", "polymarket_global") == 0.01
    assert polymarket_taker_rate_for_category("culture", "polymarket_global") == 0.01
    assert polymarket_taker_rate_for_category("weather", "polymarket_global") == 0.01
    assert polymarket_taker_rate_for_category("politics", "polymarket_global") == 0.01
    assert polymarket_taker_rate_for_category("crypto", "polymarket_global") == 0.01
    assert polymarket_taker_rate_for_category("finance", "polymarket_global") == 0.05
    assert polymarket_taker_rate_for_category("sports", "polymarket_global") == 0.05
    assert polymarket_taker_rate_for_category("elections", "polymarket_global") == 0.05
    assert polymarket_taker_rate_for_category("tech", "polymarket_global") == 0.05
    assert polymarket_taker_rate_for_category("crypto_short", "polymarket_global") == 0.05
    # C=100, p=0.5 -> rate * 25
    assert compute_venue_taker_fee_usd(contracts=100.0, price=0.5, category="geopolitics") == pytest.approx(0.0)
    assert compute_venue_taker_fee_usd(contracts=100.0, price=0.5, category="economics") == pytest.approx(0.25)
    assert compute_venue_taker_fee_usd(contracts=100.0, price=0.5, category="finance") == pytest.approx(1.25)
    # US: C * 0.0695 * p * (1-p) = 100 * 0.0695 * 0.25
    assert polymarket_taker_rate_for_category("economics", "polymarket_us") == pytest.approx(0.0695)
    assert compute_venue_taker_fee_usd(contracts=100.0, price=0.5, category="economics", profile="polymarket_us") == pytest.approx(1.7375)
    assert compute_venue_taker_fee_usd(contracts=100.0, price=0.5, category="geopolitics", profile="polymarket_us") == pytest.approx(1.7375)
    # Maker is 0% on both.
    assert compute_polymarket_maker_fee_usd(contracts=100.0, price=0.5) == 0.0
    with pytest.raises(ValueError):
        compute_polymarket_maker_fee_usd(contracts=-1.0, price=0.5)
    # Resolved profile object + env var.
    prof = get_venue_fee_profile("economics", "polymarket_global")
    assert prof.maker_rate == 0.0 and prof.taker_rate == pytest.approx(0.01)
    monkeypatch.setenv("FINANCEBOT_POLYMARKET_VENUE_PROFILE", "polymarket_us")
    assert resolve_venue_profile() == "polymarket_us"
    monkeypatch.setenv("FINANCEBOT_POLYMARKET_VENUE_PROFILE", "bogus")
    with pytest.raises(ValueError):
        resolve_venue_profile()
    monkeypatch.delenv("FINANCEBOT_POLYMARKET_VENUE_PROFILE")
    assert resolve_venue_profile() == "polymarket_global"
    # Fail closed on unknown profile/category.
    with pytest.raises(ValueError):
        polymarket_taker_rate_for_category("economics", "nope")
    with pytest.raises(ValueError):
        polymarket_taker_rate_for_category("unknown-cat", "polymarket_global")
    with pytest.raises(ValueError):
        polymarket_taker_rate_for_category("", "polymarket_global")
    # Depth walk honours the venue profile when category is supplied.
    snap = make_snapshot("m1")
    global_cost = depth_walked_cost(snap, side="YES", notional_usd=40.0, max_depth_pct=1.0, buffer_bps=0.0, venue_profile="polymarket_global", category="finance")
    us_cost = depth_walked_cost(snap, side="YES", notional_usd=40.0, max_depth_pct=1.0, buffer_bps=0.0, venue_profile="polymarket_us", category="finance")
    assert global_cost.contracts == pytest.approx(100.0)
    assert global_cost.venue_fee_usd == pytest.approx(0.05 * 100.0 * 0.4 * 0.6)
    assert us_cost.venue_fee_usd == pytest.approx(0.0695 * 100.0 * 0.4 * 0.6)
    with pytest.raises(ValueError):
        depth_walked_cost(snap, side="YES", notional_usd=40.0, venue_profile="polymarket_global", category="nope")
    with pytest.raises(ValueError):
        depth_walked_cost(snap, side="YES", notional_usd=40.0, venue_profile="polymarket_global")


def test_offensive_position_caps_preserve_wave6_defaults():
    default = PositionCaps()
    assert (default.max_market_pct, default.max_cluster_pct, default.max_depth_pct) == (0.05, 0.15, 0.20)
    assert (OFFENSIVE_POSITION_CAPS.max_market_pct, OFFENSIVE_POSITION_CAPS.max_cluster_pct, OFFENSIVE_POSITION_CAPS.max_depth_pct) == (0.10, 0.25, 0.25)
    assert (OFFENSIVE_FORECAST_CAPS.max_market_pct, OFFENSIVE_FORECAST_CAPS.max_cluster_pct) == (0.04, 0.15)
    assert offensive_position_caps("structural") == OFFENSIVE_POSITION_CAPS
    assert offensive_position_caps("lag") == OFFENSIVE_POSITION_CAPS
    assert offensive_position_caps("forecast") == OFFENSIVE_FORECAST_CAPS
    with pytest.raises(ValueError):
        offensive_position_caps("bogus")


# ---------------------------------------------------------------------------
# 3. Kalshi quadratic ceil-cent fees + depth walk + URL allow-list
# ---------------------------------------------------------------------------

def test_kalshi_quadratic_ceil_cent_fees():
    # raw taker 0.07*100*0.25 = 1.75 exactly on the cent.
    assert compute_kalshi_taker_fee_usd(contracts=100.0, price=0.5) == pytest.approx(1.75)
    # raw maker 0.0175*100*0.25 = 0.4375 -> ceil to 0.44.
    assert compute_kalshi_maker_fee_usd(contracts=100.0, price=0.5) == pytest.approx(0.44)
    # raw taker 0.07*10*0.09 = 0.063 -> 0.07; maker 0.01575 -> 0.02.
    assert compute_kalshi_taker_fee_usd(contracts=10.0, price=0.1) == pytest.approx(0.07)
    assert compute_kalshi_maker_fee_usd(contracts=10.0, price=0.1) == pytest.approx(0.02)
    # Exact cent is never rounded up an extra cent.
    assert ceil_cent(0.01) == pytest.approx(0.01)
    assert ceil_cent(0.0) == 0.0
    assert ceil_cent(0.001) == pytest.approx(0.01)
    # Artifact-safe: 0.07*3*0.5*0.5 floating point must not over-round.
    raw = 0.07 * 3.0 * 0.5 * 0.5
    assert compute_kalshi_taker_fee_usd(contracts=3.0, price=0.5) == pytest.approx(ceil_cent(raw))
    with pytest.raises(ValueError):
        compute_kalshi_taker_fee_usd(contracts=-1.0, price=0.5)
    with pytest.raises(ValueError):
        compute_kalshi_taker_fee_usd(contracts=10.0, price=1.5)


def test_kalshi_depth_walk_sorting_and_no_extrapolation():
    snap = make_snapshot("KX1", bids=((0.35, 100.0),), asks=((0.40, 100.0), (0.50, 100.0)), venue="kalshi")
    cost = kalshi_depth_walked_cost(snap, side="YES", notional_usd=50.0)
    assert cost.contracts == pytest.approx(120.0)
    assert cost.vwap == pytest.approx(50.0 / 120.0)
    assert cost.worst_price == pytest.approx(0.50)
    assert cost.levels_consumed == 2
    # Unsorted raw levels are sorted before walking.
    raw_cost = kalshi_depth_walked_cost(
        (), side="YES", notional_usd=50.0,
        bids=[(0.35, 100.0)], asks=[(0.50, 100.0), (0.40, 100.0)],
    )
    assert raw_cost.vwap == pytest.approx(cost.vwap)
    assert raw_cost.contracts == pytest.approx(120.0)
    # Never extrapolate past visible depth.
    with pytest.raises(InsufficientDepth):
        kalshi_depth_walked_cost(snap, side="YES", notional_usd=1000.0)
    with pytest.raises(InsufficientDepth):
        kalshi_depth_walked_cost(snap, side="YES", notional_usd=0.0)
    with pytest.raises(InsufficientDepth):
        kalshi_depth_walked_cost(make_snapshot("KX1", bids=((0.35, 100.0),), asks=(), venue="kalshi"), side="YES", notional_usd=1.0)


def test_kalshi_url_allowlist_parse_and_offline_collector():
    good = [
        "https://api.elections.kalshi.com/trade-api/v2/markets/KXTEST",
        "https://api.elections.kalshi.com/trade-api/v2/markets/KXTEST/orderbook",
        "https://api.elections.kalshi.com/trade-api/v2/markets/KXTEST/candlesticks?start_ts=1",
    ]
    for url in good:
        assert validate_kalshi_url(url) == url
    bad = [
        "http://api.elections.kalshi.com/trade-api/v2/markets/KXTEST",
        "https://evil.example.com/trade-api/v2/markets/KXTEST",
        "https://api.elections.kalshi.com/trade-api/v2/markets/KXTEST/order",
        "https://api.elections.kalshi.com/trade-api/v2/portfolio",
        "https://api.elections.kalshi.com/unknown",
        "https://api.elections.kalshi.com/trade-api/v2/markets/KXTEST/orderbook/cancel",
    ]
    for url in bad:
        with pytest.raises(ValueError):
            validate_kalshi_url(url)
    # Offline transport: no network.
    calls = []
    def fake_transport(url, timeout):
        calls.append(url)
        return {"orderbook": {"yes": [[35, 100.0]], "no": [[60, 100.0]]}}
    collector = KalshiPaperCollector(transport=fake_transport)
    snap = collector.fetch_orderbook_snapshot("KXTEST", received_at=T1)
    assert snap.venue == "kalshi" and snap.market_id == "KXTEST"
    assert snap.asks[0][0] == pytest.approx(0.40)
    assert snap.bids[0][0] == pytest.approx(0.35)
    assert calls and "orderbook" in calls[0]
    parsed = parse_kalshi_orderbook(
        {"orderbook": {"yes_bids": [[35, 100.0]], "yes_asks": [[40, 100.0]]}},
        ticker="KX2", received_at=T1,
    )
    assert parsed.bids[0][0] == pytest.approx(0.35)
    assert parsed.asks[0][0] == pytest.approx(0.40)


# ---------------------------------------------------------------------------
# 4. E1 NegRisk 4-bucket arb
# ---------------------------------------------------------------------------

def _four_bucket_legs(vwap=0.20, fee=0.0):
    return [
        PartitionLeg("A", vwap_ask=vwap, fee_per_contract=fee),
        PartitionLeg("B", vwap_ask=vwap, fee_per_contract=fee),
        PartitionLeg("C", vwap_ask=vwap, fee_per_contract=fee),
        PartitionLeg("Other", vwap_ask=vwap, fee_per_contract=fee, is_other=True),
    ]


def test_negrisk_four_bucket_arb_and_rejections():
    opp = scan_negrisk_partition(_four_bucket_legs(0.20), t_days=10.0, exhaustive=True)
    assert opp is not None
    assert opp.total_cost == pytest.approx(0.80)
    assert opp.edge_ratio == pytest.approx(0.25)
    assert opp.annualized_velocity == pytest.approx(0.25 * 365.0 / 10.0)
    # Thin edge: K=0.99 -> edge ~0.0101, annualized at 30d ~0.123 < 0.25.
    assert scan_negrisk_partition(_four_bucket_legs(0.2475), t_days=30.0, exhaustive=True) is None
    # No arb at all: K > 1.
    assert scan_negrisk_partition(_four_bucket_legs(0.30), t_days=5.0, exhaustive=True) is None
    # Horizon too long.
    assert scan_negrisk_partition(_four_bucket_legs(0.20), t_days=31.0, exhaustive=True) is None
    # Non-exhaustive / missing Other / empty / duplicates fail closed.
    with pytest.raises(ValueError):
        scan_negrisk_partition(_four_bucket_legs(0.20), t_days=10.0, exhaustive=False)
    with pytest.raises(ValueError):
        scan_negrisk_partition(
            [PartitionLeg("A", vwap_ask=0.2), PartitionLeg("B", vwap_ask=0.2)],
            t_days=10.0, exhaustive=True,
        )
    with pytest.raises(ValueError):
        scan_negrisk_partition([], t_days=10.0, exhaustive=True)
    with pytest.raises(ValueError):
        scan_negrisk_partition(
            [PartitionLeg("A", vwap_ask=0.2), PartitionLeg("A", vwap_ask=0.2, is_other=True)],
            t_days=10.0, exhaustive=True,
        )
    # Missing/empty book carried on a leg is rejected.
    empty_book_snap = make_snapshot("A", bids=((0.35, 100.0),), asks=())
    # BookSnapshot allows empty asks; leg with empty book must raise.
    legs = [
        PartitionLeg("A", vwap_ask=0.2, book=empty_book_snap),
        PartitionLeg("Other", vwap_ask=0.2, is_other=True),
    ]
    with pytest.raises(ValueError):
        scan_negrisk_partition(legs, t_days=10.0, exhaustive=True)
    # Mapping-shaped legs (incl. literal "Other") also work.
    opp2 = scan_negrisk_partition(
        [{"market_id": "X", "vwap_ask": 0.2}, {"market_id": "Other", "vwap_ask": 0.2}, {"market_id": "Y", "vwap_ask": 0.2}, {"market_id": "Z", "vwap_ask": 0.2}],
        t_days=10.0, exhaustive=True,
    )
    assert opp2 is not None and opp2.total_cost == pytest.approx(0.80)


# ---------------------------------------------------------------------------
# 5. E2 cross-venue parity + rule-mismatch hard rejection + leg-2 unwind
# ---------------------------------------------------------------------------

def _good_receipt(**overrides):
    fields = dict(
        market_a_id="PM1", market_b_id="KX1",
        source_a="fred", source_b="fred",
        deadline_a="2026-12-31", deadline_b="2026-12-31",
        threshold_a="4.5%", threshold_b="4.5%",
        auditor_match=True, resolution_equivalence="same", ambiguous=False,
    )
    fields.update(overrides)
    return RuleEquivalenceReceipt(**fields)


def test_cross_venue_parity_and_rule_mismatch_hard_rejection():
    opp = evaluate_cross_venue_parity(
        vwap_a=0.40, fee_a=0.0, vwap_b=0.40, fee_b=0.0,
        contracts=100.0, t_days=10.0, receipt=_good_receipt(),
        market_a_id="PM1", market_b_id="KX1",
    )
    assert opp is not None
    assert opp.total_cost == pytest.approx(0.81)
    assert opp.edge == pytest.approx(0.19)
    assert opp.gate_value > 0.005
    # Every receipt defect hard-rejects (None, never an opportunity).
    bad_receipts = [
        None,
        _good_receipt(source_b="gdelt"),
        _good_receipt(deadline_b="2027-01-01"),
        _good_receipt(threshold_b="5.0%"),
        _good_receipt(auditor_match=False),
        _good_receipt(resolution_equivalence="different"),
        _good_receipt(resolution_equivalence="abstain"),
        _good_receipt(ambiguous=True),
    ]
    for receipt in bad_receipts:
        assert evaluate_cross_venue_parity(
            vwap_a=0.40, fee_a=0.0, vwap_b=0.40, fee_b=0.0,
            contracts=100.0, t_days=10.0, receipt=receipt,
            market_a_id="PM1", market_b_id="KX1",
        ) is None
    # Thin gate and long horizon also reject.
    assert evaluate_cross_venue_parity(
        vwap_a=0.49, fee_a=0.0, vwap_b=0.49, fee_b=0.0,
        contracts=100.0, t_days=10.0, receipt=_good_receipt(),
        market_a_id="PM1", market_b_id="KX1",
    ) is None
    assert evaluate_cross_venue_parity(
        vwap_a=0.40, fee_a=0.0, vwap_b=0.40, fee_b=0.0,
        contracts=100.0, t_days=31.0, receipt=_good_receipt(),
        market_a_id="PM1", market_b_id="KX1",
    ) is None


def test_leg2_partial_fill_unwind_loss_accounting():
    sim = simulate_leg2_partial_unwind(
        contracts_total=100.0, leg2_filled_contracts=60.0,
        leg2_cost_per_contract=0.45, unwind_bid=0.40, tick_size=0.01,
        leg1_cost_per_contract=0.40,
    )
    assert sim.unwind_price == pytest.approx(0.39)
    assert sim.contracts_unwound == pytest.approx(40.0)
    assert sim.unwind_proceeds == pytest.approx(15.60)
    # Hand-derived: 40 * (0.40 - 0.39) = 0.40
    assert sim.unwind_loss == pytest.approx(0.40)
    # 60 + 15.60 - 100*0.40 - 60*0.45 = 60 + 15.60 - 40 - 27 = 8.60
    assert sim.net_pnl_if_unwound == pytest.approx(8.60)
    # Leg-1 cost is required (no silent default).
    with pytest.raises(TypeError):
        simulate_leg2_partial_unwind(
            contracts_total=100.0, leg2_filled_contracts=60.0,
            leg2_cost_per_contract=0.45, unwind_bid=0.40,
        )
    # Fully filled leg-2 unwinds nothing.
    full = simulate_leg2_partial_unwind(
        contracts_total=10.0, leg2_filled_contracts=10.0,
        leg2_cost_per_contract=0.45, unwind_bid=0.40,
        leg1_cost_per_contract=0.40,
    )
    assert full.contracts_unwound == 0.0 and full.unwind_loss == 0.0
    assert full.net_pnl_if_unwound == pytest.approx(10.0 - 10.0 * 0.40 - 10.0 * 0.45)
    with pytest.raises(ValueError):
        simulate_leg2_partial_unwind(
            contracts_total=10.0, leg2_filled_contracts=11.0,
            leg2_cost_per_contract=0.45, unwind_bid=0.40,
            leg1_cost_per_contract=0.40,
        )


# ---------------------------------------------------------------------------
# 6. Logical monotonicity / term-structure arb
# ---------------------------------------------------------------------------

def test_logical_monotonicity_arb():
    pair = DominatingPair(
        subset_id="A", superset_id="B",
        subset_outcomes=frozenset({"x"}), superset_outcomes=frozenset({"x", "y"}),
        ask_superset=0.30, ask_not_subset=0.30, fees_per_contract=0.0, delta_leg=0.01,
    )
    opp = evaluate_monotonicity(pair)
    assert opp is not None
    assert opp.total_cost == pytest.approx(0.61)
    assert opp.margin == pytest.approx(0.39)
    assert scan_monotonicity_arb([pair]) == (opp,)
    # Not a subset, equal sets, and thin margin all reject.
    non_subset = DominatingPair(
        subset_id="A", superset_id="B",
        subset_outcomes=frozenset({"z"}), superset_outcomes=frozenset({"x", "y"}),
        ask_superset=0.30, ask_not_subset=0.30,
    )
    assert evaluate_monotonicity(non_subset) is None
    equal = DominatingPair(
        subset_id="A", superset_id="B",
        subset_outcomes=frozenset({"x"}), superset_outcomes=frozenset({"x"}),
        ask_superset=0.30, ask_not_subset=0.30,
    )
    assert evaluate_monotonicity(equal) is None
    thin = DominatingPair(
        subset_id="A", superset_id="B",
        subset_outcomes=frozenset({"x"}), superset_outcomes=frozenset({"x", "y"}),
        ask_superset=0.50, ask_not_subset=0.49, fees_per_contract=0.0, delta_leg=0.01,
    )
    assert evaluate_monotonicity(thin) is None  # 1.00 is not < 0.994


# ---------------------------------------------------------------------------
# 7. E3 resolution-lag sniper
# ---------------------------------------------------------------------------

def test_e3_lag_sniper_gates_and_fail_closed():
    engine = PmVelocityEngine()
    market = make_market("m1")
    decision = engine.evaluate_lag_sniper(
        event_type="sec_8k", pit_timestamp=T0, market=market,
        c_all_in=0.90, equity_usd=10000.0, t_days=10.0,
        system1_signal="resolves_yes", now=T1,
        market_id="m1", mapped_rule="YES if it rains on the date.",
        contracts_depth=10000.0,
    )
    assert decision.authorized is True
    assert decision.p_l == pytest.approx(0.985)
    # Kelly 0.5 * (0.985-0.90)/0.10 = 0.425 -> $4250, market cap 10% binds.
    assert decision.kelly_fractional == pytest.approx(0.425)
    assert decision.binding_cap == "market_cap"
    assert decision.size_usd == pytest.approx(1000.0)
    assert decision.contracts == pytest.approx(1000.0 / 0.90)
    # Cluster cap binds when the sniper cluster is nearly full.
    clustered = engine.evaluate_lag_sniper(
        event_type="fred", pit_timestamp=T0, market=market,
        c_all_in=0.90, equity_usd=10000.0, t_days=10.0,
        system1_signal="resolves_yes", now=T1, existing_cluster_pct=0.24,
        market_id="m1", mapped_rule="rule", contracts_depth=10000.0,
    )
    assert clustered.size_usd == pytest.approx(100.0)
    # LagPitEvent object form works too.
    via_event = engine.evaluate_lag_sniper(
        pit_event=LagPitEvent(
            event_type="gpr", event_id="e1", pit_timestamp=T0,
            market_id="m1", mapped_rule="YES if it rains on the date.",
        ),
        market=market, c_all_in=0.90, equity_usd=10000.0, t_days=5.0,
        system1_signal="resolves_no", now=T1, contracts_depth=10000.0,
    )
    assert via_event.authorized is True
    # Fail-closed cases.
    base = dict(market=market, c_all_in=0.90, equity_usd=10000.0, t_days=10.0, system1_signal="resolves_yes", now=T1, market_id="m1", mapped_rule="rule", contracts_depth=10000.0)
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=None, **base).authorized is False
    assert engine.evaluate_lag_sniper(event_type="twitter", pit_timestamp=T0, **base).authorized is False
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **{**base, "market": make_market("m1", ambiguous=True)}).authorized is False
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **{**base, "market": None}).authorized is False
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **{**base, "system1_signal": None}).authorized is False
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **{**base, "system1_signal": "abstain"}).authorized is False
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **{**base, "c_all_in": 0.98}).authorized is False
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **{**base, "t_days": 22.0}).authorized is False


# ---------------------------------------------------------------------------
# 8. E4 blind-Kelly: hash chain, shrinkage, kappa learning, maker-first
# ---------------------------------------------------------------------------

def test_e4_blind_before_odds_hash_chain_shrinkage_and_kappa(tmp_path):
    engine, blind, _db = make_engine(tmp_path, name="blind")
    market = make_market("m1")
    est = engine.estimate_blind(
        market, probability=0.90, lower_bound=0.80, rationale="r",
        evidence_event_ids=["e1"], model_or_rule="s", decided_at=T0,
    )
    # Hash chain intact and blind-before-odds ordering holds.
    assert engine.verify_blind_log() is True
    lines = blind.read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["prev_hash"] == "0" * 64
    body = {k: v for k, v in entry.items() if k != "entry_hash"}
    assert entry["entry_hash"] == hashlib.sha256(canonical_json(body).encode()).hexdigest()
    assert est.odds_seen is False
    assert pm_velocity_engine.verify_blind_before_odds(est, T1) is True
    assert pm_velocity_engine.verify_blind_before_odds(est, T0) is False
    engine.close()

    # Shrinkage: 0.60 + 0.30 * (0.90 - 0.60) = 0.69.
    assert shrink_probability(0.60, 0.90, 0.30) == pytest.approx(0.69)
    assert shrink_probability(0.60, 0.90) == pytest.approx(0.69)
    # Kappa learning from resolved Brier outcomes moves kappa up when the
    # model beats the market, and stays put with no signal.
    learned = learn_kappa_from_resolved(
        [{"p_mkt": 0.5, "p_model": 0.9, "outcome": 1}] * 10
    )
    assert learned == pytest.approx(1.0)
    assert learn_kappa_from_resolved([]) == pytest.approx(0.30)
    vel = PmVelocityEngine()
    vel.update_kappa_from_resolved([{"p_mkt": 0.5, "p_model": 0.9, "outcome": 1}] * 5)
    assert vel.kappa == pytest.approx(1.0)

    # Blind-Kelly decision uses the shrunk probability and 4% cap.
    vel2 = PmVelocityEngine(kappa=0.30)
    decision = vel2.evaluate_blind_kelly(
        estimate=est, market=market, p_mkt=0.60, c_all_in=0.55,
        equity_usd=10000.0, t_days=10.0, contracts=10000.0,
        intel_cost_usd=0.0, spread=0.05, quote_time=T1, paper_engine=engine,
    )
    assert decision.authorized is True
    assert decision.p_l == pytest.approx(0.69)
    assert decision.size_usd == pytest.approx(400.0)  # 4% cap binds
    assert decision.binding_cap == "market_cap"
    assert decision.maker_first is True
    assert decision.execution_mode == "maker_limit"
    taker_decision = vel2.evaluate_blind_kelly(
        estimate=est, market=market, p_mkt=0.60, c_all_in=0.55,
        equity_usd=10000.0, t_days=10.0, contracts=10000.0,
        intel_cost_usd=0.0, spread=0.01, quote_time=T1, paper_engine=engine,
    )
    assert taker_decision.maker_first is False
    assert taker_decision.execution_mode == "taker"
    # Thin shrunk edge after intel fails, as does a quote before the blind.
    thin = vel2.evaluate_blind_kelly(
        estimate=est, market=market, p_mkt=0.60, c_all_in=0.68,
        equity_usd=10000.0, t_days=10.0, contracts=10000.0,
        intel_cost_usd=5.0, spread=0.01, quote_time=T1, paper_engine=engine,
    )
    assert thin.authorized is False
    early = vel2.evaluate_blind_kelly(
        estimate=est, market=market, p_mkt=0.60, c_all_in=0.55,
        equity_usd=10000.0, t_days=10.0, contracts=10000.0,
        intel_cost_usd=0.0, spread=0.01, quote_time=T0 - timedelta(seconds=1),
        paper_engine=engine,
    )
    assert early.authorized is False
    assert any("before odds" in r for r in early.reasons)
    far = vel2.evaluate_blind_kelly(
        estimate=est, market=market, p_mkt=0.60, c_all_in=0.55,
        equity_usd=10000.0, t_days=22.0, contracts=10000.0,
        intel_cost_usd=0.0, spread=0.01, quote_time=T1, paper_engine=engine,
    )
    assert far.authorized is False


# ---------------------------------------------------------------------------
# 9. E5 maker-reward shadow (0% live-eligible)
# ---------------------------------------------------------------------------

def test_e5_maker_shadow_only_zero_live_eligible():
    vel = PmVelocityEngine()
    filled_book = make_snapshot("m1", bids=((0.35, 1000.0),), asks=((0.38, 1000.0),))
    shadow = vel.evaluate_maker_quote(
        quote_price=0.40, next_book=filled_book, side="buy",
        contracts=10.0, mid_at_quote=0.365, mid_after=0.42,
    )
    assert shadow.filled is True
    assert shadow.live_eligible is False
    assert shadow.simulated_pnl == pytest.approx(10.0 * (0.42 - 0.40))
    assert shadow.adverse_drift == pytest.approx(0.365 - 0.42)
    assert len(vel.maker_shadow_log) == 1
    # Even a profitable shadow quote stays 0% live-eligible, and an
    # unfilled quote logs zero PnL without ever becoming live.
    unfilled_book = make_snapshot("m1", bids=((0.35, 1000.0),), asks=((0.50, 1000.0),))
    shadow2 = vel.evaluate_maker_quote(
        quote_price=0.40, next_book=unfilled_book, side="buy", contracts=10.0,
    )
    assert shadow2.filled is False and shadow2.simulated_pnl == 0.0
    assert shadow2.live_eligible is False
    with pytest.raises(ValueError):
        # Direct construction guarding the invariant.
            type(shadow)(filled=True, quote_price=0.4, side="buy", contracts=1.0, simulated_pnl=1.0, adverse_drift=0.0, live_eligible=True)


# ---------------------------------------------------------------------------
# 10. trade_through maker fill (never mid-price) + taker t+2s worse price
# ---------------------------------------------------------------------------

def test_trade_through_maker_fill_rejects_mid_price():
    # Ask through the buy price -> fill at the order price.
    through = make_snapshot("m1", bids=((0.35, 1000.0),), asks=((0.39, 1000.0),))
    res = simulate_maker_fill(0.40, through, side="buy")
    assert res.filled is True and res.fill_price == pytest.approx(0.40)
    # Ask exactly at the order price also fills (<=).
    at = make_snapshot("m1", bids=((0.35, 1000.0),), asks=((0.40, 1000.0),))
    assert simulate_maker_fill(0.40, at, side="buy").filled is True
    # Trade print below the buy price fills even with a higher ask.
    high_ask = make_snapshot("m1", bids=((0.35, 1000.0),), asks=((0.50, 1000.0),))
    assert simulate_maker_fill(0.40, high_ask, side="buy", trade_print=0.39).filled is True
    assert simulate_maker_fill(0.40, high_ask, side="buy", trade_print=0.40).filled is False
    # Mid below the order price but ask above it: NEVER a mid-price fill.
    mid_below = make_snapshot("m1", bids=((0.38, 1000.0),), asks=((0.41, 1000.0),))
    mid = (0.38 + 0.41) / 2.0
    assert mid < 0.40
    assert simulate_maker_fill(0.40, mid_below, side="buy").filled is False
    # Sell symmetry: bid >= sell price or print > sell price fills.
    sell_through = make_snapshot("m1", bids=((0.45, 1000.0),), asks=((0.50, 1000.0),))
    assert simulate_maker_fill(0.40, sell_through, side="sell").filled is True
    assert simulate_maker_fill(0.40, high_ask, side="sell", trade_print=0.41).filled is True
    assert simulate_maker_fill(0.40, high_ask, side="sell", trade_print=0.40).filled is False
    with pytest.raises(ValueError):
        simulate_maker_fill(1.50, through, side="buy")
    with pytest.raises(ValueError):
        simulate_maker_fill(0.40, through, side="hold")


def test_taker_shadow_fill_takes_worse_t_plus_2s_price():
    decision = make_snapshot("m1", bids=((0.35, 1000.0),), asks=((0.40, 1000.0),), received_at=T1)
    delayed = make_snapshot("m1", bids=((0.35, 1000.0),), asks=((0.45, 1000.0),), received_at=T1 + timedelta(seconds=2))
    fill = simulate_taker_shadow_fill(decision, delayed, side="buy", notional_usd=20.0)
    assert fill.vwap_decision == pytest.approx(0.40)
    assert fill.vwap_delayed == pytest.approx(0.45)
    assert fill.vwap_used == pytest.approx(0.45)
    assert fill.contracts == pytest.approx(20.0 / 0.45)
    assert fill.delayed_available is True
    # A better delayed price must not improve the used (worse) price.
    better = make_snapshot("m1", bids=((0.35, 1000.0),), asks=((0.38, 1000.0),), received_at=T1 + timedelta(seconds=2))
    fill2 = simulate_taker_shadow_fill(decision, better, side="buy", notional_usd=20.0)
    assert fill2.vwap_used == pytest.approx(0.40)
    # Without a delayed snapshot the decision price is used.
    fill3 = simulate_taker_shadow_fill(decision, None, side="buy", notional_usd=20.0)
    assert fill3.vwap_used == pytest.approx(0.40) and fill3.delayed_available is False
    # Sell: worse means lower proceeds.
    sell_decision = make_snapshot("m1", bids=((0.60, 1000.0),), asks=((0.65, 1000.0),), received_at=T1)
    sell_delayed = make_snapshot("m1", bids=((0.55, 1000.0),), asks=((0.65, 1000.0),), received_at=T1 + timedelta(seconds=2))
    sell_fill = simulate_taker_shadow_fill(sell_decision, sell_delayed, side="sell", notional_usd=20.0)
    assert sell_fill.vwap_decision == pytest.approx(0.60)
    assert sell_fill.vwap_used == pytest.approx(0.55)
    # Engine wrapper agrees.
    vel = PmVelocityEngine()
    assert vel.taker_shadow_fill(decision, delayed, side="buy", notional_usd=20.0).vwap_used == pytest.approx(0.45)


# ---------------------------------------------------------------------------
# Reviewer Round-1 regressions (SPEC-W7-02 FAIL fixes)
# ---------------------------------------------------------------------------

def test_review_leg2_unwind_hand_derived_regression():
    sim = simulate_leg2_partial_unwind(
        contracts_total=100.0, leg2_filled_contracts=60.0,
        leg2_cost_per_contract=0.45, unwind_bid=0.40, tick_size=0.01,
        leg1_cost_per_contract=0.40,
    )
    assert sim.unwind_price == pytest.approx(0.39)
    assert sim.unwind_proceeds == pytest.approx(15.60)
    assert sim.net_pnl_if_unwound == pytest.approx(8.60)
    assert sim.unwind_loss == pytest.approx(0.40)


def test_review_e4_blind_before_odds_strict_regressions(tmp_path):
    engine, _blind, _db = make_engine(tmp_path, name="review-blind")
    market = make_market("m1")
    logged = engine.estimate_blind(
        market, probability=0.90, lower_bound=0.80, rationale="r",
        evidence_event_ids=["e1"], model_or_rule="s", decided_at=T0,
    )
    vel = PmVelocityEngine(kappa=0.30)
    base = dict(
        estimate=logged, market=market, p_mkt=0.60, c_all_in=0.55,
        equity_usd=10000.0, t_days=10.0, contracts=10000.0,
        intel_cost_usd=0.0, spread=0.01, paper_engine=engine,
    )
    # Missing quote_time is rejected even when now is supplied.
    assert vel.evaluate_blind_kelly(quote_time=None, now=T1, **base).authorized is False
    assert vel.evaluate_blind_kelly(quote_time=None, **base).authorized is False
    # decided_at >= quote_time is rejected (equality and later).
    assert vel.evaluate_blind_kelly(quote_time=T0, **base).authorized is False
    assert vel.evaluate_blind_kelly(quote_time=T0 - timedelta(seconds=1), **base).authorized is False
    # Ad-hoc estimate not in the hash-chained log is rejected.
    adhoc = BlindEstimate(
        estimate_id="ad-hoc-not-logged", market_id="m1", decided_at=T0,
        probability=0.90, lower_bound=0.80, rationale="r",
        evidence_event_ids=("e1",), model_or_rule="s",
        prompt_hash=None, odds_seen=False,
    )
    assert vel.evaluate_blind_kelly(estimate=adhoc, market=market, p_mkt=0.60, c_all_in=0.55, equity_usd=10000.0, t_days=10.0, contracts=10000.0, quote_time=T1, paper_engine=engine).authorized is False
    # Missing engine also fails closed.
    assert vel.evaluate_blind_kelly(estimate=logged, market=market, p_mkt=0.60, c_all_in=0.55, equity_usd=10000.0, t_days=10.0, contracts=10000.0, quote_time=T1).authorized is False
    # The logged estimate strictly before quote_time still authorizes.
    assert vel.evaluate_blind_kelly(quote_time=T1, **base).authorized is True


def test_review_e3_depth_pit_and_mapping_regressions():
    engine = PmVelocityEngine()
    market = make_market("m1")
    base = dict(
        market=market, c_all_in=0.50, equity_usd=1000.0, t_days=10.0,
        system1_signal="resolves_yes", now=T1,
        market_id="m1", mapped_rule="YES if it rains on the date.",
        contracts_depth=100.0,
    )
    # contracts_depth=None never fabricates depth.
    missing_depth = {k: v for k, v in base.items() if k != "contracts_depth"}
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **missing_depth).authorized is False
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **{**base, "contracts_depth": 0.0}).authorized is False
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **{**base, "contracts_depth": -1.0}).authorized is False
    # max_depth_pct=0.25 binds: 100 * 0.25 = 25 contracts -> $12.50.
    depth_capped = engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **base)
    assert depth_capped.authorized is True
    assert depth_capped.size_usd == pytest.approx(12.50)
    assert depth_capped.contracts == pytest.approx(25.0)
    assert depth_capped.binding_cap == "depth_cap"
    # now is required.
    no_now = {k: v for k, v in base.items() if k != "now"}
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **no_now).authorized is False
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **{**base, "now": None}).authorized is False
    # Future PIT timestamp is rejected.
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T1 + timedelta(hours=1), **base).authorized is False
    # Future available_at on the event is rejected.
    future_event = LagPitEvent(
        event_type="sec_8k", event_id="e1", pit_timestamp=T0,
        market_id="m1", mapped_rule="rule", available_at=T1 + timedelta(hours=2),
    )
    assert engine.evaluate_lag_sniper(pit_event=future_event, market=market, c_all_in=0.50, equity_usd=1000.0, t_days=10.0, system1_signal="resolves_yes", now=T1, contracts_depth=100.0).authorized is False
    # Mismatched event market_id is rejected.
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **{**base, "market_id": "other"}).authorized is False
    # Empty / missing mapped_rule is rejected.
    assert engine.evaluate_lag_sniper(event_type="sec_8k", pit_timestamp=T0, **{**base, "mapped_rule": "   "}).authorized is False
    unmapped_event = LagPitEvent(event_type="sec_8k", event_id="e1", pit_timestamp=T0, market_id="m1", mapped_rule=None)
    assert engine.evaluate_lag_sniper(pit_event=unmapped_event, market=market, c_all_in=0.50, equity_usd=1000.0, t_days=10.0, system1_signal="resolves_yes", now=T1, contracts_depth=100.0).authorized is False


def test_review_kalshi_parse_preserves_yes_bids_and_no_asks():
    snap = parse_kalshi_orderbook(
        {"orderbook": {"yes": [[35, 100.0], [30, 100.0]], "no": [[60, 100.0], [50, 100.0]]}},
        ticker="KX-review", received_at=T1,
    )
    assert snap.bids == ((0.35, 100.0), (0.30, 100.0))
    assert snap.asks == ((0.40, 100.0), (0.50, 100.0))


def test_review_cross_venue_receipt_binding_rejected():
    receipt = _good_receipt()
    assert evaluate_cross_venue_parity(
        vwap_a=0.40, fee_a=0.0, vwap_b=0.40, fee_b=0.0,
        contracts=100.0, t_days=10.0, receipt=receipt,
        market_a_id="PM1", market_b_id="KX1",
    ) is not None
    assert evaluate_cross_venue_parity(
        vwap_a=0.40, fee_a=0.0, vwap_b=0.40, fee_b=0.0,
        contracts=100.0, t_days=10.0, receipt=receipt,
        market_a_id="OTHER", market_b_id="KX1",
    ) is None
    assert evaluate_cross_venue_parity(
        vwap_a=0.40, fee_a=0.0, vwap_b=0.40, fee_b=0.0,
        contracts=100.0, t_days=10.0, receipt=receipt,
        market_a_id="PM1", market_b_id="OTHER",
    ) is None
    assert evaluate_cross_venue_parity(
        vwap_a=0.40, fee_a=0.0, vwap_b=0.40, fee_b=0.0,
        contracts=100.0, t_days=10.0, receipt=receipt,
    ) is None


def test_review_taker_delayed_thin_depth_fails_closed():
    decision = make_snapshot("m1", bids=((0.35, 1000.0),), asks=((0.40, 1000.0),), received_at=T1)
    thin_delayed = make_snapshot("m1", bids=((0.35, 1000.0),), asks=((0.45, 10.0),), received_at=T1 + timedelta(seconds=2))
    with pytest.raises(InsufficientDepth):
        simulate_taker_shadow_fill(decision, thin_delayed, side="buy", notional_usd=20.0)
    empty_delayed = make_snapshot("m1", bids=((0.35, 1000.0),), asks=(), received_at=T1 + timedelta(seconds=2))
    with pytest.raises(InsufficientDepth):
        simulate_taker_shadow_fill(decision, empty_delayed, side="buy", notional_usd=20.0)


# ---------------------------------------------------------------------------
# 11. AST zero-real-money guards across all four modules
# ---------------------------------------------------------------------------

def test_ast_zero_real_money_guards_across_all_four_modules():
    modules = [polymarket_paper, kalshi_paper, pm_arb_scanner, pm_velocity_engine]
    banned_roots = {
        "eth_account", "web3", "py_clob_client", "cryptography", "ccxt",
        "eth_keys", "coincurve", "boto3",
    }
    banned_attrs = {
        "submit_order", "post_order", "create_order", "send_transaction",
        "sign_transaction", "sign_message", "place_order", "cancel_order",
    }
    banned_names = {"PRIVATE_KEY", "API_SECRET", "MNEMONIC", "SEED_PHRASE"}
    for module in modules:
        path = Path(module.__file__).resolve()
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=path.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in banned_roots, f"{root} in {path.name}"
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or "").split(".")[0]
                assert root not in banned_roots, f"{root} in {path.name}"
            elif isinstance(node, ast.Attribute):
                assert node.attr not in banned_attrs, f"{node.attr} in {path.name}"
            elif isinstance(node, ast.Name):
                assert node.id not in banned_names, f"{node.id} in {path.name}"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                lowered = node.value.lower()
                for token in ("eth_account", "web3", "py_clob_client", "submit_order", "post_order"):
                    assert token not in lowered, f"{token} string in {path.name}"
        public = [n for n in dir(module) if not n.startswith("_")]
        for name in public:
            for token in ("submit_order", "post_order", "py_clob_client", "eth_account"):
                assert token not in name
    # Polymarket gym must carry no network client at all.
    poly_text = Path(polymarket_paper.__file__).read_text(encoding="utf-8")
    assert "urllib.request" not in poly_text
    # Kalshi is the sole GET collector: it uses the stdlib client and
    # every request construction is a GET.
    kalshi_text = Path(kalshi_paper.__file__).read_text(encoding="utf-8")
    assert "urllib.request" in kalshi_text
    kalshi_tree = ast.parse(kalshi_text)
    for node in ast.walk(kalshi_tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "Request":
            methods = [kw.value.value for kw in node.keywords if kw.arg == "method" and isinstance(kw.value, ast.Constant)]
            assert methods == ["GET"]
    # Durable positions store is present in the Polymarket engine.
    assert "_positions" in poly_text
    assert "FINANCEBOT_POLYMARKET_VENUE_PROFILE" in poly_text
    # No *.db artifacts were left in the repository tree by these tests.
    repo = Path(__file__).resolve().parents[2]
    assert not list(repo.glob("*.db"))


def test_kalshi_parse_orderbook_v3_orderbook_fp_fixed_point_strings():
    """Kalshi v3.39.0 live schema uses orderbook_fp with yes_dollars/no_dollars strings."""
    payload = {
        "orderbook_fp": {
            "yes_dollars": [["0.1500", "250.00"], ["0.2000", "100.50"]],
            "no_dollars": [["0.6500", "400.00"], ["0.7500", "1200.00"]],
        }
    }
    snap = kalshi_paper.parse_kalshi_orderbook(
        payload, ticker="KXHORMUZAVG-27JAN01-A70", received_at=T1
    )
    assert snap.bids == ((0.2, 100.5), (0.15, 250.0))
    # NO bids at 0.75 / 0.65 convert to YES asks at 0.25 / 0.35.
    assert snap.asks[0][0] == pytest.approx(0.25)
    assert snap.asks[0][1] == pytest.approx(1200.0)
    assert snap.asks[1][0] == pytest.approx(0.35)
    assert snap.asks[1][1] == pytest.approx(400.0)
    # Legacy cents orderbook continues to parse cleanly.
    legacy = kalshi_paper.parse_kalshi_orderbook(
        {"orderbook": {"yes": [[15, 250]], "no": [[75, 1200]]}},
        ticker="KXLEGACY",
        received_at=T1,
    )
    assert legacy.bids == ((0.15, 250.0),)
    assert legacy.asks[0][0] == pytest.approx(0.25)
    assert legacy.asks[0][1] == pytest.approx(1200.0)

    # Dollar-denominated v3 strings and *_dollars fields NEVER divide by 100 and fail closed.
    bad_levels = [
        ["nan", "10.00"],
        ["inf", "10.00"],
        ["", "10.00"],
        [True, "10.00"],
        ["0", "10.00"],
        ["1.0000", "10.00"],
        ["1.5", "10.00"],
        ["5", "10.00"],
        [1.5, "10.00"],
        ["0.50", "bad"],
        ["0.50", "0"],
        ["0.50", "-5.00"],
        ["0.50", False],
    ]
    for bad_pair in bad_levels:
        with pytest.raises(ValueError):
            kalshi_paper.parse_kalshi_orderbook(
                {"orderbook_fp": {"yes_dollars": [bad_pair]}},
                ticker="KXBAD",
                received_at=T1,
            )
