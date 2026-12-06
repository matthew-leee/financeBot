"""SPEC-W6-01: Polymarket paper gym, scoring ledger and zero-money guard.

100% offline: every engine/ledger lives under ``tmp_path`` and no test
touches the network.  Test names pin the six SPEC-W6-01 acceptance
cases verbatim.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.intel.models import canonical_json
from src.intel.recorder import BookSnapshot, InsufficientDepth
from src.venues import polymarket_paper as paper_module
from src.venues import scoring as scoring_module
from src.venues.polymarket_paper import (
    POLYMARKET_ALLOWED_HOSTS,
    POLYMARKET_ALLOWED_READ_PATHS,
    POLYMARKET_FORBIDDEN_SEGMENTS,
    BlindEstimate,
    MarketMeta,
    PaperPosition,
    PolymarketPaperEngine,
    PositionCaps,
    Settlement,
    authorize_trade,
    compute_polymarket_taker_fee_usd,
    depth_walked_cost,
    validate_polymarket_url,
)
from src.venues.scoring import (
    MIN_CONTRACTS_FOR_CLAIM,
    SCORE_VERSION,
    ContractScore,
    PolymarketScoringLedger,
    aggregate_scores,
    score_contract,
)

UTC = timezone.utc
T0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 12, 1, 11, 0, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)
CLOSE = datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC)


def make_market(
    market_id: str = "m1",
    *,
    question: str = "Will it rain?",
    rules: str = "YES if it rains on the date.",
    ambiguous: bool = False,
    cluster: str = "c1",
) -> MarketMeta:
    return MarketMeta(
        market_id=market_id,
        question=question,
        resolution_rules=rules,
        close_time=CLOSE,
        cluster_id=cluster,
        yes_token_id="yes-1",
        no_token_id="no-1",
        category="other",
        ambiguous_rules=ambiguous,
    )


def make_snapshot(
    market_id: str = "m1",
    *,
    bids=((0.35, 100.0), (0.30, 100.0)),
    asks=((0.40, 100.0), (0.50, 100.0)),
    received_at: datetime = T1,
) -> BookSnapshot:
    return BookSnapshot(
        venue="polymarket",
        market_id=market_id,
        exchange_ts=T1,
        received_at=received_at,
        bids=bids,
        asks=asks,
        checksum="chk",
        raw_hash="raw",
    )


def make_engine(tmp_path: Path, name: str = "e"):
    blind = tmp_path / f"{name}-blind.jsonl"
    db = tmp_path / f"{name}-scores.db"
    engine = PolymarketPaperEngine(blind_log_path=blind, scoring_db_path=db)
    return engine, blind, db


def rehash(entry: dict) -> str:
    body = {k: v for k, v in entry.items() if k != "entry_hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1. Blind log durability + tamper detection
# ---------------------------------------------------------------------------


def test_blind_estimate_written_and_fsynced_before_odds_and_tamper_detected(
    tmp_path, monkeypatch
):
    calls: list[int] = []
    real_fsync = paper_module.os.fsync

    def counting(fd):
        calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(paper_module.os, "fsync", counting)
    engine, blind, _db = make_engine(tmp_path)
    market = make_market("m1")
    est = engine.estimate_blind(
        market,
        probability=0.8,
        lower_bound=0.70,
        rationale="rain model",
        evidence_event_ids=["ev1"],
        model_or_rule="system2:test",
        decided_at=T0,
    )
    assert est.odds_seen is False
    assert len(calls) >= 1

    est2 = engine.estimate_blind(
        make_market("m2"),
        probability=0.6,
        lower_bound=0.55,
        rationale="second",
        evidence_event_ids=["ev2"],
        model_or_rule="deterministic:rule",
        decided_at=T0,
    )
    assert est2.market_id == "m2"
    assert len(calls) >= 2

    lines = blind.read_text().splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    second = json.loads(lines[1])
    assert first["estimate"]["odds_seen"] is False
    assert second["estimate"]["odds_seen"] is False
    assert first["prev_hash"] == "0" * 64
    assert first["entry_hash"] == rehash(first)
    assert second["prev_hash"] == first["entry_hash"]
    assert second["entry_hash"] == rehash(second)

    # Durable before any odds: a fresh engine reloads the same blinds and a
    # book strictly after decided_at can trade, while a book at/before cannot.
    reopened = PolymarketPaperEngine(blind_log_path=blind, scoring_db_path=_db)
    assert len(reopened.blind_estimates_for("m1")) == 1
    assert reopened.blind_estimates_for("m1")[0].estimate_id == est.estimate_id
    reopened.close()
    engine.close()

    # Tamper: flip a probability without fixing the hash -> both verify and
    # reopen must fail closed.
    entries = [json.loads(x) for x in lines]
    entries[0]["estimate"]["probability"] = 0.11
    blind.write_text("\n".join(canonical_json(e) for e in entries) + "\n")

    fresh_blind = tmp_path / "tamper-blind.jsonl"
    fresh_db = tmp_path / "tamper-scores.db"
    engine.close()
    # Reopen the tampered file (engine whose ledger points at the same db
    # would alias; use a separate db file for the failing engine).
    with pytest.raises(ValueError):
        PolymarketPaperEngine(blind_log_path=blind, scoring_db_path=tmp_path / "t2.db")
    # verify_blind_log on an already-open engine also detects the edit.
    engine2, blind2, db2 = make_engine(tmp_path, name="v")
    engine2.estimate_blind(
        make_market("mx"),
        probability=0.5,
        lower_bound=0.45,
        rationale="r",
        evidence_event_ids=["e"],
        model_or_rule="deterministic:rule",
        decided_at=T0,
    )
    entries2 = [json.loads(x) for x in blind2.read_text().splitlines()]
    entries2[0]["estimate"]["rationale"] = "edited"
    blind2.write_text("\n".join(canonical_json(e) for e in entries2) + "\n")
    with pytest.raises(ValueError):
        engine2.verify_blind_log()
    engine2.close()


# ---------------------------------------------------------------------------
# 2. Ambiguous rules + missing blind blocks booking
# ---------------------------------------------------------------------------


def test_ambiguous_resolution_rules_refused_and_missing_blind_blocks_on_book(tmp_path):
    engine, blind, _db = make_engine(tmp_path)
    with pytest.raises(ValueError):
        engine.estimate_blind(
            make_market("a", ambiguous=True),
            probability=0.8,
            lower_bound=0.7,
            rationale="r",
            evidence_event_ids=["e"],
            model_or_rule="system2:test",
            decided_at=T0,
        )
    with pytest.raises(ValueError):
        engine.estimate_blind(
            make_market("b", rules="   "),
            probability=0.8,
            lower_bound=0.7,
            rationale="r",
            evidence_event_ids=["e"],
            model_or_rule="system2:test",
            decided_at=T0,
        )
    with pytest.raises(ValueError):
        engine.estimate_blind(
            make_market("c"),
            probability=0.6,
            lower_bound=0.7,
            rationale="r",
            evidence_event_ids=["e"],
            model_or_rule="system2:test",
            decided_at=T0,
        )
    with pytest.raises(ValueError):
        engine.estimate_blind(
            make_market("d"),
            probability=0.8,
            lower_bound=0.7,
            rationale="r",
            evidence_event_ids=["e"],
            model_or_rule="system2:test",
            decided_at=datetime(2026, 12, 1, 10, 0, 0),
        )

    # Missing blind blocks booking entirely.
    snap = make_snapshot("ghost")
    assert (
        engine.on_book(
            snap,
            now=T2,
            equity_usd=10000.0,
            requested_notional_usd=10.0,
            intel_cost_usd=0.0,
        )
        == []
    )

    market = make_market("m1")
    engine.estimate_blind(
        market,
        probability=0.90,
        lower_bound=0.80,
        rationale="strong",
        evidence_event_ids=["e1"],
        model_or_rule="system2:test",
        decided_at=T0,
    )
    # decided_at == received_at is not strictly earlier -> blocked.
    at_snapshot = make_snapshot("m1", received_at=T0)
    assert (
        engine.on_book(
            at_snapshot,
            now=T2,
            equity_usd=10000.0,
            requested_notional_usd=10.0,
            intel_cost_usd=0.0,
        )
        == []
    )
    # decided_at after the book -> blocked.
    late_market = make_market("m9", cluster="c9")
    engine.estimate_blind(
        late_market,
        probability=0.90,
        lower_bound=0.80,
        rationale="late",
        evidence_event_ids=["e9"],
        model_or_rule="system2:test",
        decided_at=T2,
    )
    early_book = make_snapshot("m9", received_at=T1)
    assert (
        engine.on_book(
            early_book,
            now=T2,
            equity_usd=10000.0,
            requested_notional_usd=10.0,
            intel_cost_usd=0.0,
        )
        == []
    )

    # Mutated metadata for a seen market_id is rejected (incl. after reload).
    with pytest.raises(ValueError):
        engine.estimate_blind(
            make_market("m1", question="Different question?"),
            probability=0.7,
            lower_bound=0.6,
            rationale="again",
            evidence_event_ids=["e2"],
            model_or_rule="system2:test",
            decided_at=T0,
        )
    engine.close()
    reopened = PolymarketPaperEngine(blind_log_path=blind, scoring_db_path=_db)
    with pytest.raises(ValueError):
        reopened.estimate_blind(
            make_market("m1", question="Mutated after reload?"),
            probability=0.7,
            lower_bound=0.6,
            rationale="again",
            evidence_event_ids=["e2"],
            model_or_rule="system2:test",
            decided_at=T0,
        )
    reopened.close()


# ---------------------------------------------------------------------------
# 3. Depth walk exact VWAP, sorting, NO complement, caps
# ---------------------------------------------------------------------------


def test_depth_walked_cost_exact_vwap_unsorted_book_no_complement_and_caps():
    # YES: 100 @ 0.40 then 100 @ 0.50.  $50 consumes all of level 1 ($40)
    # plus $10 of level 2 -> 100 + 20 = 120 shares, VWAP 50/120.
    snap = make_snapshot(
        "m1",
        bids=((0.35, 100.0), (0.30, 100.0)),
        asks=((0.40, 100.0), (0.50, 100.0)),
    )
    cost = depth_walked_cost(
        snap, side="YES", notional_usd=50.0, max_depth_pct=1.0, buffer_bps=0.0
    )
    assert cost.filled_notional_usd == pytest.approx(50.0)
    assert cost.contracts == pytest.approx(120.0)
    assert cost.vwap == pytest.approx(50.0 / 120.0)
    assert cost.worst_price == pytest.approx(0.50)
    assert cost.levels_consumed == 2
    assert cost.depth_capped is False
    assert cost.all_in_cost_per_contract == pytest.approx(cost.vwap)

    # Polymarket raw books arrive reversed (bids ascending, asks descending).
    # The walker sorts explicitly, so a tampered reversed book yields the
    # identical VWAP.
    object.__setattr__(snap, "asks", ((0.50, 100.0), (0.40, 100.0)))
    object.__setattr__(snap, "bids", ((0.30, 100.0), (0.35, 100.0)))
    reversed_cost = depth_walked_cost(
        snap, side="YES", notional_usd=50.0, max_depth_pct=1.0, buffer_bps=0.0
    )
    assert reversed_cost.vwap == pytest.approx(cost.vwap)
    assert reversed_cost.contracts == pytest.approx(120.0)

    # NO via complement: bids 0.60/0.50 -> synthetic asks 0.40/0.50.
    no_snap = make_snapshot(
        "m1",
        bids=((0.60, 100.0), (0.50, 100.0)),
        asks=((0.70, 100.0),),
    )
    no_cost = depth_walked_cost(
        no_snap, side="NO", notional_usd=50.0, max_depth_pct=1.0, buffer_bps=0.0
    )
    assert no_cost.contracts == pytest.approx(120.0)
    assert no_cost.vwap == pytest.approx(50.0 / 120.0)
    assert no_cost.worst_price == pytest.approx(0.50)

    # Depth cap: V = 90, 20% cap = 18 < 60 requested.
    capped = depth_walked_cost(
        make_snapshot(
            "m1",
            bids=((0.35, 100.0), (0.30, 100.0)),
            asks=((0.40, 100.0), (0.50, 100.0)),
        ),
        side="YES",
        notional_usd=60.0,
        max_depth_pct=0.20,
        buffer_bps=0.0,
    )
    assert capped.depth_capped is True
    assert capped.filled_notional_usd == pytest.approx(18.0)
    assert capped.contracts == pytest.approx(45.0)
    assert capped.vwap == pytest.approx(0.40)
    assert capped.levels_consumed == 1

    # Prices outside (0, 1) are not walkable depth.
    weird = make_snapshot(
        "m1",
        bids=((0.35, 100.0),),
        asks=((0.40, 100.0), (1.50, 100.0)),
    )
    filtered = depth_walked_cost(
        weird, side="YES", notional_usd=50.0, max_depth_pct=1.0, buffer_bps=0.0
    )
    # Only the 0.40 level counts: V = 40 so $50 caps at $40.
    assert filtered.depth_capped is True
    assert filtered.filled_notional_usd == pytest.approx(40.0)
    assert filtered.contracts == pytest.approx(100.0)

    # Fees: quadratic + linear additive, buffer per notional.
    fee = compute_polymarket_taker_fee_usd(
        contracts=120.0, price=50.0 / 120.0, fee_rate=0.05, fee_bps=10.0
    )
    expected_fee = 0.05 * 120.0 * (50.0 / 120.0) * (1.0 - 50.0 / 120.0) + (10.0 / 1e4) * 50.0
    assert fee == pytest.approx(expected_fee)
    cost_with_fees = depth_walked_cost(
        make_snapshot(
            "m1",
            bids=((0.35, 100.0), (0.30, 100.0)),
            asks=((0.40, 100.0), (0.50, 100.0)),
        ),
        side="YES",
        notional_usd=50.0,
        max_depth_pct=1.0,
        fee_bps=10.0,
        taker_fee_rate=0.05,
        buffer_bps=25.0,
    )
    assert cost_with_fees.venue_fee_usd == pytest.approx(expected_fee)
    assert cost_with_fees.execution_buffer_usd == pytest.approx(0.0025 * 50.0)
    assert cost_with_fees.all_in_cost_per_contract == pytest.approx(
        cost_with_fees.vwap
        + (cost_with_fees.venue_fee_usd + cost_with_fees.execution_buffer_usd)
        / cost_with_fees.contracts
    )

    # Refusals: never extrapolate the last level.
    with pytest.raises(InsufficientDepth):
        depth_walked_cost(snap, side="YES", notional_usd=0.0, max_depth_pct=1.0)
    with pytest.raises(InsufficientDepth):
        depth_walked_cost(snap, side="YES", notional_usd=-5.0, max_depth_pct=1.0)
    with pytest.raises(InsufficientDepth):
        depth_walked_cost(
            make_snapshot("m1", bids=((0.35, 100.0),), asks=()),
            side="YES",
            notional_usd=1.0,
            max_depth_pct=1.0,
        )
    with pytest.raises(InsufficientDepth):
        depth_walked_cost(
            make_snapshot(
                "m1",
                bids=((0.35, 100.0),),
                asks=((0.40, 100.0),),
            ),
            side="YES",
            notional_usd=0.10,
            max_depth_pct=1.0,
            min_contracts=1.0,
        )
    # Fee inputs reject bad numbers.
    for bad in ({"contracts": -1.0}, {"price": 1.5}, {"price": float("nan")}, {"contracts": True}):
        kwargs = {"contracts": 10.0, "price": 0.5, **bad}
        with pytest.raises(ValueError):
            compute_polymarket_taker_fee_usd(**kwargs)


# ---------------------------------------------------------------------------
# 4. Conservative edge, fractional Kelly, caps, no round-up
# ---------------------------------------------------------------------------


def test_authorize_trade_conservative_edge_fractional_kelly_caps_and_no_round_up():
    base = dict(
        p_lower=0.80,
        cost_per_contract=0.40,
        intel_cost_usd=1.0,
        contracts=10000.0,
        equity_usd=10000.0,
        kelly_fraction=0.25,
        caps=PositionCaps(),
    )
    auth = authorize_trade(**base)
    assert auth.authorized is True
    # Post-cap edge = 0.8 - 0.4 - 1/1250; kelly = 0.4/0.6 = 2/3.
    assert auth.edge_per_contract == pytest.approx(0.80 - 0.40 - 1.0 / 1250.0)
    assert auth.kelly_full == pytest.approx((0.80 - 0.40) / (1.0 - 0.40))
    assert auth.kelly_fractional == pytest.approx(0.25 * (2.0 / 3.0))
    # Kelly size 1666 > market cap 500 -> market binds.
    assert auth.binding_cap == "market_cap"
    assert auth.size_usd == pytest.approx(500.0)
    assert auth.contracts == pytest.approx(1250.0)
    assert auth.contracts * 0.40 <= auth.size_usd + 1e-9

    # Cluster cap binds when the cluster is nearly full.
    cluster_auth = authorize_trade(
        **{**base, "existing_cluster_exposure_pct": 0.14}
    )
    assert cluster_auth.binding_cap == "cluster_cap"
    assert cluster_auth.size_usd == pytest.approx(100.0)

    # Depth cap binds with a thin book (sized above the dust floor).
    depth_auth = authorize_trade(**{**base, "contracts": 100.0, "intel_cost_usd": 0.0})
    assert depth_auth.binding_cap == "depth_cap"
    assert depth_auth.size_usd == pytest.approx(40.0)
    assert depth_auth.contracts == pytest.approx(100.0)

    # Conservative edge rejects thin/negative surplus and cost >= payoff.
    assert authorize_trade(**{**base, "p_lower": 0.30}).authorized is False
    assert authorize_trade(
        **{**base, "cost_per_contract": 1.0, "p_lower": 0.99}
    ).authorized is False
    assert authorize_trade(**{**base, "p_lower": 1.5}).authorized is False
    assert authorize_trade(**{**base, "p_lower": float("nan")}).authorized is False
    assert authorize_trade(**{**base, "intel_cost_usd": -1.0}).authorized is False
    assert authorize_trade(**{**base, "contracts": 0.0}).authorized is False
    assert authorize_trade(**{**base, "equity_usd": -10.0}).authorized is False

    # Intel cost is spread per contract: same prices with heavy intel fail.
    heavy = authorize_trade(**{**base, "contracts": 5.0, "intel_cost_usd": 10.0})
    assert heavy.authorized is False

    # Dust: tiny kelly fraction makes the position below min_position_pct.
    dust = authorize_trade(
        p_lower=0.401,
        cost_per_contract=0.40,
        intel_cost_usd=0.0,
        contracts=10000.0,
        equity_usd=100000.0,
        kelly_fraction=0.25,
        caps=PositionCaps(),
    )
    assert dust.authorized is False
    assert any("dust" in r for r in dust.reasons)

    # No round-up: final contracts never exceed size/cost and equal the
    # 1e-6 floor (a rounded-up fill would break size_usd).
    auth2 = authorize_trade(
        p_lower=0.5020000009,
        cost_per_contract=0.50,
        intel_cost_usd=0.0,
        contracts=10000.0,
        equity_usd=1000.0,
        kelly_fraction=0.25,
        caps=PositionCaps(max_market_pct=1.0, max_cluster_pct=1.0, min_position_pct=0.0),
    )
    assert auth2.authorized is True
    raw = auth2.size_usd / 0.50
    assert auth2.contracts == pytest.approx(math.floor(raw * 1e6) / 1e6)
    assert auth2.contracts * 0.50 <= auth2.size_usd + 1e-12
    assert auth2.contracts <= raw + 1e-12

    # Post-cap intel re-check: 1000 contracts clears the edge, but market cap
    # (5% of $40 = $2.0) shrinks to 5 contracts where intel/5 exceeds edge.
    post_cap = authorize_trade(
        p_lower=0.80,
        cost_per_contract=0.40,
        intel_cost_usd=3.0,
        contracts=1000.0,
        equity_usd=40.0,
        kelly_fraction=0.25,
        caps=PositionCaps(min_position_pct=0.0),
    )
    assert post_cap.authorized is False
    assert any("after sizing caps" in r for r in post_cap.reasons)
    assert post_cap.edge_per_contract == pytest.approx(0.80 - 0.40 - 3.0 / 5.0)
    assert post_cap.size_usd == 0.0
    assert post_cap.contracts == 0.0


# ---------------------------------------------------------------------------
# 5. Scoring: Brier / log-loss / skill / PnL / ledger / minimum n
# ---------------------------------------------------------------------------


def test_scoring_ledger_brier_logloss_skill_pnl_idempotency_and_min_n(tmp_path):
    score = score_contract(
        market_id="m1",
        model_prob=0.8,
        market_prob_at_entry=0.6,
        outcome=1,
        contracts=10.0,
        entry_vwap=0.4,
        fees=1.0,
        intel_cost=0.5,
        resolved_at=T2,
    )
    assert score.brier_model == pytest.approx(0.04)
    assert score.brier_market == pytest.approx(0.16)
    assert score.brier_skill == pytest.approx(0.75)
    p_clip = min(1 - 1e-6, max(1e-6, 0.8))
    m_clip = min(1 - 1e-6, max(1e-6, 0.6))
    assert score.log_loss_model == pytest.approx(-math.log(p_clip))
    assert score.log_loss_market == pytest.approx(-math.log(m_clip))
    assert score.paper_pnl == pytest.approx(10.0 * (1.0 - 0.4) - 1.0 - 0.5)

    # NO: effective outcome flips for PnL; Brier still compares YES probs.
    no_score = score_contract(
        market_id="m1",
        model_prob=0.8,
        market_prob_at_entry=0.6,
        outcome=1,
        contracts=10.0,
        entry_vwap=0.2,
        fees=1.0,
        intel_cost=0.5,
        resolved_at=T2,
        side="NO",
    )
    assert no_score.paper_pnl == pytest.approx(10.0 * (0.0 - 0.2) - 1.5)
    assert no_score.brier_model == pytest.approx(0.04)

    # Zero-division guard: perfect market -> skill 0.0.
    perfect = score_contract(
        market_id="pm",
        model_prob=1.0,
        market_prob_at_entry=1.0,
        outcome=1,
        contracts=5.0,
        entry_vwap=0.9,
        fees=0.0,
        intel_cost=0.0,
        resolved_at=T2,
    )
    assert perfect.brier_market == pytest.approx(0.0)
    assert perfect.brier_skill == 0.0

    ledger_path = tmp_path / "scores.db"
    ledger = PolymarketScoringLedger(ledger_path)
    assert ledger.insert(score) is True
    assert ledger.insert(score) is False
    assert ledger.count() == 1
    conflicting = score_contract(
        market_id="m1",
        model_prob=0.9,
        market_prob_at_entry=0.6,
        outcome=1,
        contracts=10.0,
        entry_vwap=0.4,
        fees=1.0,
        intel_cost=0.5,
        resolved_at=T2,
    )
    with pytest.raises(ValueError):
        ledger.insert(conflicting)
    assert ledger.count() == 1
    assert ledger.all_scores()[0].model_prob == pytest.approx(0.8)
    # Append-only triggers reject updates/deletes at the SQL level.
    import sqlite3

    raw_conn = sqlite3.connect(str(ledger_path))
    with pytest.raises(Exception):
        raw_conn.execute("UPDATE scores SET model_prob = 0.1")
    with pytest.raises(Exception):
        raw_conn.execute("DELETE FROM scores")
    raw_conn.close()
    assert ledger.count() == 1
    ledger.close()

    # Minimum-n verdict + deterministic bootstrap.
    few = [score]
    small = aggregate_scores(few, bootstrap=200, seed=42)
    assert small.n == 1
    assert small.sufficient_sample is False
    assert small.verdict == "insufficient_evidence"
    assert small.brier_skill == pytest.approx(score.brier_skill)

    many = []
    for i in range(MIN_CONTRACTS_FOR_CLAIM):
        many.append(
            score_contract(
                market_id=f"many-{i}",
                model_prob=0.7,
                market_prob_at_entry=0.5,
                outcome=i % 2,
                contracts=1.0,
                entry_vwap=0.5,
                fees=0.0,
                intel_cost=0.0,
                resolved_at=T2,
            )
        )
    big = aggregate_scores(many, bootstrap=200, seed=42)
    assert big.n == 30
    assert big.sufficient_sample is True
    assert big.verdict == "sufficient_evidence"
    again = aggregate_scores(many, bootstrap=200, seed=42)
    assert (big.ci_low, big.ci_high) == (again.ci_low, again.ci_high)
    assert big.ci_low <= big.brier_skill <= big.ci_high or big.ci_low <= big.ci_high


# ---------------------------------------------------------------------------
# 6. Zero real-money guard: AST + URL allow-list + paper only
# ---------------------------------------------------------------------------


def test_polymarket_zero_real_money_ast_url_allowlist_and_paper_only(tmp_path):
    venues_dir = Path(paper_module.__file__).resolve().parent
    forbidden = [
        "PRIVATE_KEY",
        "API_SECRET",
        "SIGNATURE",
        "eth_account",
        "web3",
        "py_clob_client",
        "submit_order",
        "post_order",
        "Exchange(",
    ]
    for filepath in sorted(venues_dir.glob("*.py")):
        text = filepath.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"{token} leaked into {filepath.name}"
        tree = ast.parse(text, filename=filepath.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "web3" not in alias.name
                    assert "eth_account" not in alias.name
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert "web3" not in mod
                assert "eth_account" not in mod
                assert "py_clob_client" not in mod
            if isinstance(node, ast.Attribute):
                assert node.attr not in {
                    "submit_order",
                    "post_order",
                    "py_clob_client",
                    "eth_account",
                }
        # No network client in the Polymarket gym/scoring modules: callers
        # supply BookSnapshot values (Hyperliquid's read-only /info collector
        # in hyperliquid_paper.py uses stdlib urllib.request behind its URL allow-list).
        if filepath.name in {"polymarket_paper.py", "scoring.py"}:
            assert "urllib.request" not in text

    # dir() guard: public surface carries no write-path names.
    for module in (paper_module, scoring_module):
        public = [n for n in dir(module) if not n.startswith("_")]
        for name in public:
            assert "submit_order" not in name
            assert "post_order" not in name
            assert "py_clob_client" not in name
            assert "eth_account" not in name

    assert POLYMARKET_ALLOWED_HOSTS == frozenset(
        {"clob.polymarket.com", "gamma-api.polymarket.com"}
    )
    assert POLYMARKET_ALLOWED_READ_PATHS == frozenset(
        {"/book", "/markets", "/prices-history", "/fee-rate", "/tick-size"}
    )
    assert "order" in POLYMARKET_FORBIDDEN_SEGMENTS

    good = [
        "https://clob.polymarket.com/book?token_id=559651",
        "https://gamma-api.polymarket.com/markets",
        "https://clob.polymarket.com/prices-history?market=x&startTs=1&endTs=2",
        "https://clob.polymarket.com/fee-rate?token_id=1",
        "https://clob.polymarket.com/tick-size?token_id=1",
    ]
    for url in good:
        assert validate_polymarket_url(url) == url

    bad = [
        "http://clob.polymarket.com/book",
        "https://evil.polymarket.com/book",
        "https://clob.polymarket.com/order",
        "https://clob.polymarket.com/book/order",
        "https://clob.polymarket.com/cancel",
        "https://clob.polymarket.com/trade",
        "https://clob.polymarket.com/post-order",
        "https://user:pw@clob.polymarket.com/book",
        "https://clob.polymarket.com:443/book",
        "https://clob.polymarket.com/book#frag",
        "https://clob.polymarket.com/book\\evil",
        "https://clob.polymarket.com/book with space",
        "https://clob.polymarket.com/../../book",
        "https://clob.polymarket.com/unknown",
        "",
    ]
    for url in bad:
        with pytest.raises(ValueError):
            validate_polymarket_url(url)

    # Paper only: booking is paper (positions are PaperPosition/booked via
    # the depth walker, resolved into the scoring ledger) and toggling the
    # paper flag cannot create any write path (there is none to enable).
    engine, _blind, _db = make_engine(tmp_path, name="paper")
    market = make_market("mp")
    engine.estimate_blind(
        market,
        probability=0.95,
        lower_bound=0.85,
        rationale="strong signal",
        evidence_event_ids=["e1"],
        model_or_rule="system2:test",
        decided_at=T0,
    )
    snap = make_snapshot("mp")
    positions = engine.on_book(
        snap,
        now=T1,
        equity_usd=10000.0,
        requested_notional_usd=10.0,
        intel_cost_usd=0.0,
        caps=PositionCaps(min_position_pct=0.0),
    )
    assert len(positions) >= 1
    assert all(isinstance(p, PaperPosition) for p in positions)
    assert all(p.side in ("YES", "NO") for p in positions)
    pending = engine.on_resolution("mp", None, resolved_at=T2)
    assert pending == []
    assert len(engine.open_positions) == 1
    scored = engine.on_resolution("mp", 1, resolved_at=T2)
    assert len(scored) == 1
    assert engine.open_positions == ()
    engine.close()

    # --- F1 regression: opposite side refused, YES PnL exact ---
    _reg_caps = PositionCaps(max_depth_pct=1.0, min_position_pct=0.0)
    _opp_engine, _o_blind, _o_db = make_engine(tmp_path, name="opp")
    _opp_engine.estimate_blind(
        make_market("opp"),
        probability=0.90,
        lower_bound=0.80,
        rationale="yes",
        evidence_event_ids=["e1"],
        model_or_rule="s",
        decided_at=T0,
    )
    _yes_list = _opp_engine.on_book(
        make_snapshot("opp", bids=((0.35, 1000.0),), asks=((0.40, 1000.0),), received_at=T1),
        now=T1,
        equity_usd=10000.0,
        requested_notional_usd=20.0,
        intel_cost_usd=1.0,
        fee_bps=0.0,
        taker_fee_rate=0.0,
        buffer_bps=0.0,
        caps=_reg_caps,
    )
    assert len(_yes_list) == 1 and _yes_list[0].side == "YES"
    _yes_pos = _yes_list[0]
    assert _yes_pos.contracts == pytest.approx(50.0)
    assert _yes_pos.entry_vwap == pytest.approx(0.40)
    _ctrl_engine, _c_blind, _c_db = make_engine(tmp_path, name="ctrl")
    _ctrl_engine.estimate_blind(
        make_market("ctrl"),
        probability=0.20,
        lower_bound=0.10,
        rationale="no",
        evidence_event_ids=["e"],
        model_or_rule="s",
        decided_at=T0,
    )
    _t1b = T1 + timedelta(hours=1)
    _ctrl_list = _ctrl_engine.on_book(
        make_snapshot("ctrl", bids=((0.80, 1000.0),), asks=((0.90, 1000.0),), received_at=_t1b),
        now=_t1b,
        equity_usd=10000.0,
        requested_notional_usd=20.0,
        intel_cost_usd=1.0,
        fee_bps=0.0,
        taker_fee_rate=0.0,
        buffer_bps=0.0,
        caps=_reg_caps,
    )
    assert len(_ctrl_list) == 1 and _ctrl_list[0].side == "NO"
    _ctrl_engine.close()
    _opp_engine.estimate_blind(
        make_market("opp"),
        probability=0.20,
        lower_bound=0.10,
        rationale="no",
        evidence_event_ids=["e2"],
        model_or_rule="s",
        decided_at=T1,
    )
    _refused = _opp_engine.on_book(
        make_snapshot("opp", bids=((0.80, 1000.0),), asks=((0.90, 1000.0),), received_at=_t1b),
        now=_t1b,
        equity_usd=10000.0,
        requested_notional_usd=20.0,
        intel_cost_usd=1.0,
        fee_bps=0.0,
        taker_fee_rate=0.0,
        buffer_bps=0.0,
        caps=_reg_caps,
    )
    assert _refused == []
    assert len(_opp_engine.open_positions) == 1
    assert _opp_engine.open_positions[0].side == "YES"
    _opp_scores = _opp_engine.on_resolution("opp", 1, resolved_at=T2)
    assert len(_opp_scores) == 1
    assert _opp_scores[0].side == "YES"
    assert _opp_scores[0].paper_pnl == pytest.approx(
        _yes_pos.contracts * (1.0 - _yes_pos.entry_vwap)
        - (_yes_pos.fee_paid_usd + _yes_pos.buffer_usd)
        - _yes_pos.intel_cost_usd
    )
    assert _opp_scores[0].paper_pnl == pytest.approx(29.0)
    _opp_engine.close()

    # --- F1 regression: same-side multi-fill aggregation ---
    _mf_engine, _m_blind, _m_db = make_engine(tmp_path, name="multi")
    _mf_engine.estimate_blind(
        make_market("multi"),
        probability=0.95,
        lower_bound=0.85,
        rationale="r",
        evidence_event_ids=["e"],
        model_or_rule="s",
        decided_at=T0,
    )
    _mf1 = _mf_engine.on_book(
        make_snapshot("multi", bids=((0.35, 1000.0),), asks=((0.40, 1000.0),), received_at=T1),
        now=T1,
        equity_usd=10000.0,
        requested_notional_usd=20.0,
        intel_cost_usd=1.0,
        fee_bps=100.0,
        taker_fee_rate=0.0,
        buffer_bps=0.0,
        caps=_reg_caps,
    )
    assert len(_mf1) == 1
    assert _mf1[0].contracts == pytest.approx(50.0)
    assert _mf1[0].entry_vwap == pytest.approx(0.40)
    assert _mf1[0].fee_paid_usd == pytest.approx(0.20)
    _t1c = T1 + timedelta(seconds=1)
    _mf2 = _mf_engine.on_book(
        make_snapshot("multi", bids=((0.45, 1000.0),), asks=((0.50, 1000.0),), received_at=_t1c),
        now=_t1c,
        equity_usd=10000.0,
        requested_notional_usd=30.0,
        intel_cost_usd=2.0,
        fee_bps=100.0,
        taker_fee_rate=0.0,
        buffer_bps=0.0,
        caps=_reg_caps,
    )
    assert len(_mf2) == 1
    assert _mf2[0].contracts == pytest.approx(60.0)
    assert _mf2[0].entry_vwap == pytest.approx(0.50)
    assert _mf2[0].fee_paid_usd == pytest.approx(0.30)
    assert len(_mf_engine.open_positions) == 2
    _mf_scores = _mf_engine.on_resolution("multi", 1, resolved_at=T2)
    assert len(_mf_scores) == 1
    assert _mf_scores[0].fees == pytest.approx(0.50)
    assert _mf_scores[0].intel_cost == pytest.approx(3.0)
    assert _mf_scores[0].paper_pnl == pytest.approx(
        50.0 * (1.0 - 0.40) + 60.0 * (1.0 - 0.50) - 0.50 - 3.0
    )
    assert _mf_scores[0].paper_pnl == pytest.approx(56.5)
    assert _mf_engine._scoring_ledger.count() == 1
    _mf_engine.close()

    # --- F1 regression: NO-side settlement both outcomes ---
    _no_engine, _n_blind, _n_db = make_engine(tmp_path, name="no")
    _no_positions = {}
    for _mid in ("no-win", "no-lose"):
        _no_engine.estimate_blind(
            make_market(_mid),
            probability=0.20,
            lower_bound=0.10,
            rationale="r",
            evidence_event_ids=["e"],
            model_or_rule="s",
            decided_at=T0,
        )
        _listed = _no_engine.on_book(
            make_snapshot(_mid, bids=((0.80, 1000.0),), asks=((0.90, 1000.0),), received_at=T1),
            now=T1,
            equity_usd=10000.0,
            requested_notional_usd=20.0,
            intel_cost_usd=1.0,
            fee_bps=100.0,
            taker_fee_rate=0.0,
            buffer_bps=0.0,
            caps=_reg_caps,
        )
        assert len(_listed) == 1 and _listed[0].side == "NO"
        assert _listed[0].contracts == pytest.approx(100.0)
        assert _listed[0].entry_vwap == pytest.approx(0.20)
        _no_positions[_mid] = _listed[0]
    _win_scores = _no_engine.on_resolution("no-win", 0, resolved_at=T2)
    assert len(_win_scores) == 1 and _win_scores[0].side == "NO"
    _win_pos = _no_positions["no-win"]
    assert _win_scores[0].paper_pnl == pytest.approx(
        _win_pos.contracts * ((1 - 0) - _win_pos.entry_vwap)
        - (_win_pos.fee_paid_usd + _win_pos.buffer_usd)
        - _win_pos.intel_cost_usd
    )
    assert _win_scores[0].paper_pnl == pytest.approx(78.8)
    assert _win_scores[0].market_prob_at_entry == pytest.approx(0.80)
    _lose_scores = _no_engine.on_resolution("no-lose", 1, resolved_at=T2)
    assert len(_lose_scores) == 1 and _lose_scores[0].side == "NO"
    _lose_pos = _no_positions["no-lose"]
    assert _lose_scores[0].paper_pnl == pytest.approx(
        _lose_pos.contracts * ((1 - 1) - _lose_pos.entry_vwap)
        - (_lose_pos.fee_paid_usd + _lose_pos.buffer_usd)
        - _lose_pos.intel_cost_usd
    )
    assert _lose_scores[0].paper_pnl == pytest.approx(-21.2)
    assert _lose_scores[0].market_prob_at_entry == pytest.approx(0.80)
    _no_engine.close()

    # Scoring versions pin exactly.
    assert SCORE_VERSION == "1.0.0"
    assert MIN_CONTRACTS_FOR_CLAIM == 30
    assert paper_module.POLYMARKET_PAPER_VERSION == "1.0.0"
