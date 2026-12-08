"""SPEC-W7-07e (Stage 4) offline tests: broad discovery & full wiring.

Covers T4.1 (breadth defaults, Gamma pagination, resolution polling, real
1B fees/buffer/intel/kappa, bakeoff snapshot relocation), T4.2 (Gamma
NegRisk catch-all handling, unified rule receipts, Kalshi candlesticks,
Poly<->Kalshi matching/auditor and deduplicated simulated 1A PnL) and
T4.3 (Hyperliquid spot/candle discovery, wrapped pairs, live 2B/2C and
Engine 3 ledger metrics) including fail-closed negative cases.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

import ops.venues_paper_runner as runner
from ops.venues_paper_runner import (
    _enrich_negrisk_partitions,
    _group_negrisk_partitions,
    _is_exhaustive_negrisk,
    _is_gamma_other_leg,
)
from src.accounting import AccountScope, AccountingLedger
from src.intel.recorder import BookSnapshot
from src.llm.prompts import RuleEquivalenceReceipt as AuditorReceipt
from src.venues import hyperliquid_paper as hl
from src.venues.hl_offensive_engine import (
    build_tsmom_context_from_candles,
    plan_carry_entry,
)
from src.venues.kalshi_paper import KalshiPaperCollector, validate_kalshi_url
from src.venues.pm_arb_scanner import (
    RuleEquivalenceReceipt,
    scan_negrisk_partition,
)
from src.venues.polymarket_paper import (
    MarketMeta,
    PolymarketPaperEngine,
    parse_gamma_market_resolution,
    polymarket_taker_rate_for_category,
    poll_resolved_polymarket_positions,
    resolve_pm_category_taker_rate,
)
from src.venues.pm_velocity_engine import learn_kappa_from_resolved

PROJECT_ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
CLOSE = NOW + timedelta(days=10)


def _market(market_id: str, question: str = "Will it resolve yes?") -> MarketMeta:
    return MarketMeta(
        market_id=market_id,
        question=question,
        resolution_rules="YES if it resolves yes per the source.",
        close_time=CLOSE,
        cluster_id="cluster",
        yes_token_id=f"yes-{market_id}",
        no_token_id=f"no-{market_id}",
        category="economics",
    )


def _book(market_id: str, bid: float, ask: float, at: datetime = NOW) -> BookSnapshot:
    return BookSnapshot(
        venue="polymarket",
        market_id=market_id,
        exchange_ts=at,
        received_at=at,
        bids=((bid, 1000.0),),
        asks=((ask, 1000.0),),
        checksum=f"t:{market_id}",
        raw_hash=f"t:{market_id}",
    )


# ---------------------------------------------------------------------------
# T4.1: breadth defaults + env overrides
# ---------------------------------------------------------------------------


def test_t41_breadth_constants_and_env_overrides(monkeypatch):
    assert runner.DEFAULT_MAX_PM_MARKETS == 150
    assert runner.DEFAULT_MAX_KALSHI_MARKETS == 150
    assert runner.DISCOVERY_FETCH_LIMIT_MAX == 500
    assert runner.DEFAULT_HL_MIN_OI_USD == 5_000_000.0
    monkeypatch.setenv("FINANCEBOT_MAX_PM_MARKETS", "42")
    monkeypatch.setenv("FINANCEBOT_MAX_KALSHI_MARKETS", "33")
    monkeypatch.setenv("FINANCEBOT_HL_MIN_OI_USD", "1000000")
    assert runner.resolve_max_pm_markets() == 42
    assert runner.resolve_max_kalshi_markets() == 33
    assert runner.resolve_hl_min_oi_usd() == 1_000_000.0
    # Explicit CLI/programmatic values win over the environment.
    assert runner.resolve_max_pm_markets(7) == 7
    assert runner.resolve_hl_min_oi_usd(9.0) == 9.0


def _gamma_raw(market_id: str, volume: float, **extra):
    raw = {
        "id": market_id,
        "question": f"Will {market_id} resolve yes?",
        "description": "YES if it resolves yes.",
        "endDate": CLOSE.isoformat(),
        "clobTokenIds": [f"yes-{market_id}", f"no-{market_id}"],
        "active": True,
        "closed": False,
        "enableOrderBook": True,
        "category": "economics",
        "volume24hr": volume,
    }
    raw.update(extra)
    return raw


def test_t41_gamma_offset_pagination_fetches_second_page():
    # Page 1 returns 100 rows but only a few survive the horizon filter, so
    # the runner must fetch page 2 via offset=100 (bounded pagination).
    page_one = [_gamma_raw(f"p1-{i}", 1000.0 - i, active=False) for i in range(99)]
    page_one.append(_gamma_raw("p1-survivor", 1.0))
    page_two = [_gamma_raw("p2-survivor", 0.5)]
    seen_offsets: list[int | None] = []

    def transport(url, timeout):
        query = __import__("urllib.parse", fromlist=["parse_qs"]).parse_qs(
            __import__("urllib.parse", fromlist=["urlsplit"]).urlsplit(url).query
        )
        offset = int(query["offset"][0]) if "offset" in query else None
        seen_offsets.append(offset)
        if offset is None:
            return {"data": page_one}
        return {"data": page_two}

    markets, blinds, _partitions = runner.discover_polymarket_markets(
        transport=transport, now=NOW, limit=10
    )
    ids = {market.market_id for market in markets}
    assert "p1-survivor" in ids
    assert "p2-survivor" in ids
    assert seen_offsets == [None, 100]


def test_t41_gamma_single_page_when_page_is_small():
    seen: list[str] = []

    def transport(url, timeout):
        seen.append(url)
        return {"data": [_gamma_raw("only", 5.0)]}

    markets, _blinds, _partitions = runner.discover_polymarket_markets(
        transport=transport, now=NOW, limit=10
    )
    assert [market.market_id for market in markets] == ["only"]
    assert len(seen) == 1
    assert "offset=" not in seen[0]


# ---------------------------------------------------------------------------
# T4.1: Hyperliquid liquid-coin discovery
# ---------------------------------------------------------------------------


def _hl_transport(meta_universe, meta_ctxs, spot_universe=None, spot_ctxs=None):
    def transport(url, payload, timeout):
        kind = payload.get("type")
        if kind == "metaAndAssetCtxs":
            return [{"universe": meta_universe}, meta_ctxs]
        if kind == "spotMetaAndAssetCtxs":
            return [{"universe": spot_universe}, spot_ctxs]
        if kind == "candleSnapshot":
            # Live /info requires the nested ``req`` shape; flat payloads 422.
            assert isinstance(payload.get("req"), dict), payload
            assert payload["req"].get("coin"), payload
            assert "interval" in payload["req"] and "startTime" in payload["req"]
            return [
                {
                    "t": 1_700_000_000_000 + i * 86_400_000,
                    "o": "100",
                    "h": "101",
                    "l": "99",
                    "c": "100.5",
                    "v": "10",
                }
                for i in range(70)
            ]
        if kind == "l2Book":
            return {
                "coin": payload["coin"],
                "time": 1_700_000_000_000,
                "levels": [
                    [{"px": "99", "sz": "10"}],
                    [{"px": "101", "sz": "10"}],
                ],
            }
        raise AssertionError(f"unexpected payload {payload!r}")

    return transport


def test_t41_discover_liquid_coins_sorts_by_oi_usd_descending():
    universe = [
        {"name": "BTC"},
        {"name": "ETH"},
        {"name": "SOL"},
        {"name": "DUST"},
    ]
    ctxs = [
        {"markPx": "50000", "openInterest": "100", "funding": "0.0001"},
        {"markPx": "3000", "openInterest": "2000", "funding": "0.0001"},
        {"markPx": "150", "openInterest": "100000", "funding": "0.0001"},
        {"markPx": "1", "openInterest": "1", "funding": "0.0001"},
    ]
    collector = hl.HyperliquidReadOnlyCollector(
        transport=_hl_transport(universe, ctxs)
    )
    coins = collector.discover_liquid_coins(min_oi_usd=5_000_000.0)
    # ETH 6M, SOL 15M, BTC 5M -> SOL, ETH, BTC; DUST below floor.
    assert coins == ("SOL", "ETH", "BTC")
    assert collector.discover_liquid_coins(min_oi_usd=10_000_000.0) == ("SOL",)


# ---------------------------------------------------------------------------
# T4.1: Gamma resolution parsing + polling
# ---------------------------------------------------------------------------


def test_t41_parse_gamma_market_resolution_yes_no_and_voided():
    yes = {"closed": True, "outcomePrices": '["1", "0"]', "endDate": CLOSE.isoformat()}
    no = {"closed": True, "outcomePrices": ["0", "1"]}
    voided = {"closed": True, "outcomePrices": ["0", "0"]}
    active = {"closed": False, "outcomePrices": ["1", "0"]}
    split = {"closed": True, "outcomePrices": ["0.6", "0.4"]}
    assert parse_gamma_market_resolution(yes) == (1, CLOSE)
    assert parse_gamma_market_resolution(no) == (0, None)
    assert parse_gamma_market_resolution(voided) is None
    assert parse_gamma_market_resolution(active) is None
    assert parse_gamma_market_resolution(split) is None
    assert parse_gamma_market_resolution({"closed": True}) is None
    assert parse_gamma_market_resolution(None) is None
    assert parse_gamma_market_resolution("nope") is None


def test_t41_poll_resolved_isolates_failures_and_validates_urls():
    calls: list[str] = []

    def transport(url, timeout):
        calls.append(url)
        assert runner.validate_polymarket_url(url) == url
        if "/boom" in url:
            raise RuntimeError("venue down")
        if "/yes-1" in url:
            return {"closed": True, "outcomePrices": ["1", "0"]}
        return {"closed": False, "outcomePrices": ["1", "0"]}

    result = poll_resolved_polymarket_positions(
        ["yes-1", "boom", "still-open"], transport=transport
    )
    assert result == {"yes-1": (1, None)}
    assert len(calls) == 3


def test_t41_resolution_poll_settles_finished_open_bet(tmp_path):
    models = tmp_path / "models"
    market = _market("settle-1")
    blinds = {
        "settle-1": {
            "probability": 0.9,
            "lower_bound": 0.8,
            "rationale": "test",
            "model_or_rule": "test-model",
        }
    }
    summary1 = runner.run_pm_cycle(
        models_dir=models,
        now=NOW,
        pm_markets=(market,),
        pm_blind_estimates=blinds,
        pm_fetcher=lambda m: _book(m.market_id, 0.35, 0.40),
    )
    assert summary1["positions_opened"] == 1

    def resolution_transport(url, timeout):
        assert runner.validate_polymarket_url(url) == url
        return {"closed": True, "outcomePrices": ["1", "0"]}

    summary2 = runner.run_pm_cycle(
        models_dir=models,
        now=NOW + timedelta(hours=2),
        pm_markets=(),
        pm_blind_estimates={},
        poll_resolutions=True,
        resolution_transport=resolution_transport,
    )
    assert summary2["scores_recorded"] == 1
    conn = sqlite3.connect(str(models / "scoring.db"))
    rows = conn.execute("SELECT COUNT(*) FROM scores").fetchone()
    conn.close()
    assert rows[0] == 1
    # Voided markets never settle: polling an open market that returns
    # ["0", "0"] leaves scores untouched.
    voided = runner.run_pm_cycle(
        models_dir=tmp_path / "models-voided",
        now=NOW,
        pm_markets=(market,),
        pm_blind_estimates=blinds,
        pm_fetcher=lambda m: _book(m.market_id, 0.35, 0.40),
    )
    assert voided["positions_opened"] == 1
    voided2 = runner.run_pm_cycle(
        models_dir=tmp_path / "models-voided",
        now=NOW + timedelta(hours=2),
        pm_markets=(),
        pm_blind_estimates={},
        poll_resolutions=True,
        resolution_transport=lambda url, timeout: {
            "closed": True,
            "outcomePrices": ["0", "0"],
        },
    )
    assert voided2["scores_recorded"] == 0


# ---------------------------------------------------------------------------
# T4.1: real 1B fees, buffer, intel, kappa
# ---------------------------------------------------------------------------


def test_t41_category_taker_rate_fallback_and_fail_closed():
    assert resolve_pm_category_taker_rate("other") == 0.02
    assert resolve_pm_category_taker_rate("economics") == pytest.approx(0.01)
    assert resolve_pm_category_taker_rate("") == 0.02
    with pytest.raises(ValueError):
        polymarket_taker_rate_for_category("other")


def test_t41_learn_kappa_reads_market_prob_at_entry():
    # ContractScore-shaped objects expose market_prob_at_entry only.
    class _Score:
        def __init__(self, mkt, model, outcome):
            self.market_prob_at_entry = mkt
            self.model_prob = model
            self.outcome = outcome

    learned = learn_kappa_from_resolved(
        [_Score(0.5, 0.9, 1), _Score(0.5, 0.9, 1)], initial_kappa=0.30
    )
    assert learned == pytest.approx(1.0)
    by_dict = learn_kappa_from_resolved(
        [{"market_prob_at_entry": 0.4, "model_prob": 0.8, "outcome": 0}],
        initial_kappa=0.30,
    )
    assert by_dict == pytest.approx(0.0)


def test_t41_on_book_kappa_shrinkage_changes_authorization(tmp_path):
    engine = PolymarketPaperEngine(
        blind_log_path=tmp_path / "blind.jsonl",
        scoring_db_path=tmp_path / "scoring.db",
        positions_db_path=tmp_path / "pos.db",
    )
    market = _market("kappa-1")
    engine.estimate_blind(
        market,
        probability=0.9,
        lower_bound=0.8,
        rationale="test",
        evidence_event_ids=[],
        model_or_rule="m",
        decided_at=NOW - timedelta(hours=1),
    )
    snapshot = _book("kappa-1", 0.35, 0.40, NOW)
    # kappa=0 collapses the model to the market mid -> no edge -> no trade.
    none = engine.on_book(
        snapshot,
        now=NOW,
        equity_usd=10_000.0,
        requested_notional_usd=20.0,
        intel_cost_usd=0.0,
        kappa=0.0,
    )
    assert none == []
    # kappa=1 trusts the blind model fully -> YES position opens.
    some = engine.on_book(
        snapshot,
        now=NOW,
        equity_usd=10_000.0,
        requested_notional_usd=20.0,
        intel_cost_usd=0.0,
        kappa=1.0,
    )
    assert len(some) == 1 and some[0].side == "YES"
    engine.close()


def test_t41_run_pm_cycle_books_real_fees_buffer_and_intel(tmp_path):
    models = tmp_path / "models"
    market = _market("fees-1")
    blinds = {
        "fees-1": {
            "probability": 0.9,
            "lower_bound": 0.8,
            "rationale": "test",
            "model_or_rule": "test-model",
            "intel_cost_usd": 0.05,
        }
    }
    summary = runner.run_pm_cycle(
        models_dir=models,
        now=NOW,
        pm_markets=(market,),
        pm_blind_estimates=blinds,
        pm_fetcher=lambda m: _book(m.market_id, 0.35, 0.40),
    )
    assert summary["positions_opened"] == 1
    assert summary["learned_kappa"] == pytest.approx(0.30)
    conn = sqlite3.connect(str(models / "polymarket_positions.db"))
    row = conn.execute(
        "SELECT fee_paid_usd, buffer_usd, intel_cost_usd FROM _positions"
    ).fetchone()
    conn.close()
    assert row[0] > 0.0  # real category taker fee
    assert row[1] > 0.0  # 25 bps buffer
    assert row[2] == pytest.approx(0.05)  # real intel cost


def test_t41_bakeoff_snapshot_bundled_and_fixture_free():
    from src.llm.bakeoff import (
        DEFAULT_BAKEOFF_SNAPSHOT_PATH,
        load_default_bakeoff_snapshot,
    )
    from src.llm.digestor import DEFAULT_BAKEOFF_SNAPSHOT_PATH as DIGESTOR_PATH

    fixture = (
        PROJECT_ROOT / "tests" / "llm" / "fixtures" / "w4_bakeoff_snapshot.json"
    )
    assert DEFAULT_BAKEOFF_SNAPSHOT_PATH.is_file()
    assert DEFAULT_BAKEOFF_SNAPSHOT_PATH.read_bytes() == fixture.read_bytes()
    assert DIGESTOR_PATH == DEFAULT_BAKEOFF_SNAPSHOT_PATH
    loaded = load_default_bakeoff_snapshot()
    assert loaded is not None and loaded["schema_version"] == "1.0.0"
    for rel in ("src/llm/bakeoff.py", "src/llm/digestor.py"):
        text = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        assert "tests/llm/fixtures" not in text
        assert "tests" not in text or "fixtures" not in text


# ---------------------------------------------------------------------------
# T4.2: Gamma NegRisk catch-all + exhaustive detection
# ---------------------------------------------------------------------------


def test_t42_gamma_other_leg_detection():
    assert _is_gamma_other_leg({"negRiskOther": True}, "12345") is True
    assert _is_gamma_other_leg({"neg_risk_other": True}, "12345") is True
    assert _is_gamma_other_leg({"groupItemTitle": "Other"}, "12345") is True
    assert _is_gamma_other_leg({"groupItemTitle": "Other / None"}, "999") is True
    assert _is_gamma_other_leg({"groupItemTitle": "Other outcome"}, "999") is True
    assert _is_gamma_other_leg({"group_item_title": "None of the above"}, "999") is True
    assert _is_gamma_other_leg({"groupItemTitle": "Any other"}, "999") is True
    assert _is_gamma_other_leg({"groupItemTitle": "Winner (other)"}, "999") is True
    assert _is_gamma_other_leg({"groupItemTitle": "Other special"}, "999") is True
    assert _is_gamma_other_leg({}, "other") is True
    assert _is_gamma_other_leg({"groupItemTitle": "Lakers"}, "12345") is False
    assert _is_gamma_other_leg({}, "12345") is False


def test_t42_exhaustive_detection_reads_events_nested_augmented():
    nested = {
        "negRisk": True,
        "events": [{"negRiskAugmented": False}],
    }
    assert _is_exhaustive_negrisk(nested) is True
    top_none_nested_true = {
        "negRisk": True,
        "negRiskAugmented": None,
        "events": [{"negRiskAugmented": True}],
    }
    assert _is_exhaustive_negrisk(top_none_nested_true) is False
    assert _is_exhaustive_negrisk({"negRisk": True, "negRiskAugmented": True}) is False
    assert _is_exhaustive_negrisk({"negRisk": False, "negRiskAugmented": False}) is False


def test_t42_group_and_enrich_preserve_is_other():
    survivors = [
        (_market("1"), {"negRisk": True, "negRiskAugmented": False,
                        "negRiskMarketID": "grp", "groupItemTitle": "Lakers"}),
        (_market("2"), {"negRisk": True, "negRiskAugmented": False,
                        "negRiskMarketID": "grp", "negRiskOther": True}),
    ]
    partitions = _group_negrisk_partitions(survivors)
    assert len(partitions) == 1
    legs = partitions[0]["legs"]
    assert legs[0]["is_other"] is False
    assert legs[1]["is_other"] is True
    books = {
        "1": _book("1", 0.30, 0.35),
        "2": _book("2", 0.10, 0.15),
    }
    enriched = _enrich_negrisk_partitions(partitions, books)
    assert len(enriched) == 1
    enriched_legs = enriched[0]["legs"]
    assert enriched_legs[0]["is_other"] is False
    assert enriched_legs[1]["is_other"] is True


def test_t42_scan_negrisk_require_other_contract():
    legs = [
        {"market_id": "a", "vwap_ask": 0.30},
        {"market_id": "b", "vwap_ask": 0.20},
    ]
    # Default keeps the fail-closed Other requirement.
    with pytest.raises(ValueError):
        scan_negrisk_partition(legs, t_days=5.0, exhaustive=True)
    # require_other=False needs exhaustive + >=2 legs (verified complete).
    opp = scan_negrisk_partition(
        legs, t_days=5.0, exhaustive=True, require_other=False
    )
    assert opp is not None
    with pytest.raises(ValueError):
        scan_negrisk_partition(legs, t_days=5.0, exhaustive=False, require_other=False)
    with_other = legs + [{"market_id": "Other", "vwap_ask": 0.10, "is_other": True}]
    assert scan_negrisk_partition(with_other, t_days=5.0, exhaustive=True) is not None


# ---------------------------------------------------------------------------
# T4.2: unified rule equivalence receipts
# ---------------------------------------------------------------------------


def _auditor_dict(equivalent=True, source=True, deadline=True, threshold=True):
    return {
        "market_question": "Will it happen?",
        "equivalent": equivalent,
        "source_match": source,
        "deadline_match": deadline,
        "threshold_match": threshold,
        "rationale": "checked",
    }


def test_t42_from_auditor_output_fail_closed():
    kwargs = dict(
        market_a_id="pm-1",
        market_b_id="K-1",
        source_a="same-source",
        source_b="same-source",
        deadline_a="same-deadline",
        deadline_b="same-deadline",
        threshold_a="same-threshold",
        threshold_b="same-threshold",
    )
    good = RuleEquivalenceReceipt.from_auditor_output(_auditor_dict(), **kwargs)
    assert good.auditor_match is True
    assert good.resolution_equivalence == "same"
    assert good.is_valid_equivalence() is True
    bad_flag = RuleEquivalenceReceipt.from_auditor_output(
        _auditor_dict(source=False), **kwargs
    )
    assert bad_flag.auditor_match is False
    assert bad_flag.is_valid_equivalence() is False
    not_equiv = RuleEquivalenceReceipt.from_auditor_output(
        _auditor_dict(equivalent=False), **kwargs
    )
    assert not_equiv.auditor_match is False
    # A receipt carrying a False element flag is never valid, even with
    # auditor_match=True and identical strings.
    manual = RuleEquivalenceReceipt(
        market_a_id="pm-1",
        market_b_id="K-1",
        source_a="same-source",
        source_b="same-source",
        deadline_a="same-deadline",
        deadline_b="same-deadline",
        threshold_a="same-threshold",
        threshold_b="same-threshold",
        auditor_match=True,
        resolution_equivalence="same",
        source_match=False,
    )
    assert manual.is_valid_equivalence() is False


def test_t42_to_scanner_receipt_round_trip():
    auditor = AuditorReceipt(
        market_question="Will it happen?",
        equivalent=True,
        source_match=True,
        deadline_match=True,
        threshold_match=True,
        rationale="all match",
    )
    scanner = auditor.to_scanner_receipt(
        "pm-1",
        "K-1",
        "s",
        "s",
        "d",
        "d",
        "t",
        "t",
    )
    assert isinstance(scanner, RuleEquivalenceReceipt)
    assert scanner.auditor_match is True
    assert scanner.is_valid_equivalence() is True
    with pytest.raises(ValueError):
        RuleEquivalenceReceipt.from_auditor_output(_auditor_dict())


# ---------------------------------------------------------------------------
# T4.2: Kalshi candlestick URL + metadata discovery + matching + auditor
# ---------------------------------------------------------------------------


def test_t42_kalshi_candlestick_url_and_validate_allow_deny():
    seen: list[str] = []

    def transport(url, timeout):
        seen.append(url)
        return {"candlesticks": []}

    collector = KalshiPaperCollector(transport=transport)
    collector.get_candlesticks("KXBTC-26DEC31")
    assert seen[-1] == (
        "https://api.elections.kalshi.com/trade-api/v2/series/KXBTC"
        "/markets/KXBTC-26DEC31/candlesticks"
    )
    collector.get_candlesticks("KXBTC-26DEC31", series_ticker="EXPLICIT")
    assert "/series/EXPLICIT/markets/KXBTC-26DEC31/candlesticks" in seen[-1]
    good = (
        "https://api.elections.kalshi.com/trade-api/v2/series/ABC"
        "/markets/K-1/candlesticks"
    )
    assert validate_kalshi_url(good) == good
    legacy_good = "https://api.elections.kalshi.com/series/ABC/markets/K-1/candlesticks"
    assert validate_kalshi_url(legacy_good) == legacy_good
    for bad in (
        "https://api.elections.kalshi.com/trade-api/v2/markets/K-1/order",
        "https://api.elections.kalshi.com/trade-api/v2/orders",
        "https://api.elections.kalshi.com/trade-api/v2/series/ABC/markets/K-1/cancel",
        "https://api.elections.kalshi.com/trade-api/v2/positions",
    ):
        with pytest.raises(ValueError):
            validate_kalshi_url(bad)


def test_t42_kalshi_discovery_with_meta_preserves_fields():
    close_iso = (NOW + timedelta(days=5)).isoformat()
    payload = {
        "markets": [
            {
                "ticker": "KEL-A",
                "status": "open",
                "title": "Federal Reserve rate decision?",
                "rules_primary": "Resolves per FOMC announcement.",
                "close_time": close_iso,
                "series_ticker": "KXFED",
                "event_ticker": "KXFED-26",
                "volume_24h": 1000,
            }
        ]
    }

    def transport(url, timeout):
        return payload

    metas = runner.discover_kalshi_markets_with_meta(
        transport=transport, now=NOW, limit=10
    )
    assert len(metas) == 1
    assert metas[0]["ticker"] == "KEL-A"
    assert metas[0]["title"] == "Federal Reserve rate decision?"
    assert metas[0]["rules_primary"] == "Resolves per FOMC announcement."
    assert metas[0]["close_time"] == NOW + timedelta(days=5)
    assert metas[0]["series_ticker"] == "KXFED"
    assert metas[0]["event_ticker"] == "KXFED-26"
    tickers = runner.discover_kalshi_markets(transport=transport, now=NOW, limit=10)
    assert tickers == ("KEL-A",)


def test_t42_match_polymarket_kalshi_candidates_scores_overlap():
    pm_markets = (_market("pm-fed", "Will the Federal Reserve hold rates?"),)
    kalshi_metas = (
        {
            "ticker": "KEL-FED",
            "title": "Federal Reserve rate decision",
            "close_time": CLOSE,
        },
        {"ticker": "KEL-OTHER", "title": "Basketball game winner", "close_time": CLOSE},
    )
    candidates = runner.match_polymarket_kalshi_candidates(pm_markets, kalshi_metas, now=NOW)
    assert candidates
    assert candidates[0]["pm_market_id"] == "pm-fed"
    assert candidates[0]["kalshi_ticker"] == "KEL-FED"
    assert candidates[0]["token_overlap"] >= 2
    assert candidates[0]["deadline_days"] == pytest.approx(0.0)


def test_t42_cached_pm_rule_auditor_audits_once(tmp_path):
    models = tmp_path / "models"
    calls: list[object] = []

    def llm_caller(rendered):
        calls.append(rendered)
        return json.dumps(_auditor_dict())

    auditor = runner.build_live_pm_rule_auditor(
        models_dir=models, now=NOW, llm_caller=llm_caller
    )
    assert auditor is not None
    pm_market = _market("pm-fed", "Will the Federal Reserve hold rates?")
    kalshi_meta = {"ticker": "KEL-FED", "title": "Federal Reserve rate decision",
                   "rules_primary": "Same rules.", "close_time": CLOSE}
    first = auditor(pm_market, kalshi_meta)
    second = auditor(pm_market, kalshi_meta)
    assert first is not None and first.auditor_match is True
    assert second is not None and second.auditor_match is True
    assert len(calls) == 1  # second call served from cache
    cache_file = models / "pm_rule_auditor_cache.json"
    assert cache_file.is_file()
    cached = json.loads(cache_file.read_text(encoding="utf-8"))
    assert "pm-fed|KEL-FED" in cached

    def bad_caller(rendered):
        calls.append(rendered)
        return "not-json"

    failing = runner.build_live_pm_rule_auditor(
        models_dir=tmp_path / "models2", now=NOW, llm_caller=bad_caller
    )
    assert failing(pm_market, kalshi_meta) is None  # schema failure fails closed


def test_t42_live_pm_rule_auditor_uses_reasoning_budget_for_ember(
    tmp_path, monkeypatch
):
    # Live meta/muse-ember needs 1024 tokens + low reasoning; 512 returns
    # empty content (verified against live OpenRouter during SPEC-W7-07e).
    from src.llm.models import ChatRequest, ChatResponse, Usage

    monkeypatch.setenv("FINANCEBOT_PM_LLM_ENABLED", "true")
    seen_reqs: list[ChatRequest] = []

    class _StubOR:
        def chat(self, req: ChatRequest, *, allowed_model_aliases=()):
            seen_reqs.append(req)
            return ChatResponse(
                model_id=allowed_model_aliases[0] if allowed_model_aliases else req.model_id,
                requested_model_id=req.model_id,
                provider="openrouter",
                content=json.dumps(_auditor_dict()),
                usage=Usage(
                    prompt_tokens=200,
                    completion_tokens=100,
                    cached_tokens=0,
                    cache_write_tokens=0,
                    reasoning_tokens=0,
                    provider_cost_usd=Decimal("0.0002"),
                ),
                latency_ms=50,
                raw={"id": "stub"},
                logprobs=None,
            )

    models = tmp_path / "models"
    auditor = runner.build_live_pm_rule_auditor(
        models_dir=models, now=NOW, openrouter_client=_StubOR()
    )
    assert auditor is not None
    pm_market = _market("pm-fed", "Will the Federal Reserve hold rates?")
    kalshi_meta = {
        "ticker": "KEL-FED",
        "title": "Federal Reserve rate decision",
        "rules_primary": "Same rules.",
        "close_time": CLOSE,
    }
    receipt = auditor(pm_market, kalshi_meta)
    assert isinstance(receipt, RuleEquivalenceReceipt)
    assert receipt.market_a_id == "pm-fed"
    assert receipt.market_b_id == "KEL-FED"
    assert len(seen_reqs) == 1
    assert seen_reqs[0].max_tokens == 1024
    assert seen_reqs[0].reasoning_effort == "low"
    assert (models / "pm_rule_auditor_cache.json").is_file()


def test_t42_simulated_1a_pnl_deduplicated_and_exported(tmp_path):
    models = tmp_path / "models"
    market = _market("arb-1")
    blinds = {
        str(mid): {
            "probability": 0.9,
            "lower_bound": 0.8,
            "rationale": "test",
            "model_or_rule": "test-model",
        }
        for mid in ("arb-1", "fixture-m2")
    }
    market2 = _market("fixture-m2")
    partitions = (
        {
            "legs": (
                {"market_id": "arb-1", "vwap_ask": 0.40},
                {"market_id": "fixture-m2", "vwap_ask": 0.30},
                {"market_id": "Other", "vwap_ask": 0.10, "is_other": True},
            ),
            "is_exhaustive": True,
        },
    )
    fetcher = lambda m: _book(m.market_id, 0.35, 0.40)  # noqa: E731
    state = runner.load_runner_state(models)
    summary1 = runner.run_pm_cycle(
        models_dir=models,
        state=state,
        now=NOW,
        pm_markets=(market, market2),
        pm_blind_estimates=blinds,
        pm_fetcher=fetcher,
        negrisk_partitions=partitions,
    )
    runner.save_runner_state(models, state)
    assert summary1["arb_negrisk"] == 1
    assert summary1["arb_simulated_net_pnl_usd"] == pytest.approx(0.20)
    state1 = runner.load_runner_state(models)
    assert state1["pm"]["arb"]["simulated_net_pnl_usd"] == pytest.approx(0.20)
    # Repeat cycle with the same keys never double-counts.
    summary2 = runner.run_pm_cycle(
        models_dir=models,
        now=NOW + timedelta(hours=1),
        pm_markets=(market, market2),
        pm_blind_estimates=blinds,
        pm_fetcher=fetcher,
        negrisk_partitions=partitions,
    )
    assert summary2["arb_simulated_net_pnl_usd"] == pytest.approx(0.20)
    doc = runner.export_graduation_inputs(models_dir=models, now=NOW)
    assert doc["engines"]["1A"]["net_pnl_usd"] == pytest.approx(0.20)
    assert doc["engines"]["1A"]["verified_opportunities"] == 1


# ---------------------------------------------------------------------------
# T4.3: Hyperliquid info types, spot prices, candles
# ---------------------------------------------------------------------------


def test_t43_allowed_info_types_include_spot_and_candles():
    assert hl.HYPERLIQUID_ALLOWED_INFO_TYPES == frozenset(
        {
            "metaAndAssetCtxs",
            "spotMetaAndAssetCtxs",
            "l2Book",
            "fundingHistory",
            "candleSnapshot",
        }
    )
    assert hl.validate_info_payload({"type": "candleSnapshot"})["type"] == "candleSnapshot"
    assert hl.validate_info_payload({
        "type": "candleSnapshot",
        "req": {"coin": "BTC", "interval": "1d", "startTime": 1, "endTime": 2},
    })["req"]["coin"] == "BTC"
    assert hl.validate_info_payload({"type": "spotMetaAndAssetCtxs"})["type"] == "spotMetaAndAssetCtxs"
    with pytest.raises(hl.HyperliquidPayloadError):
        hl.validate_info_payload({"type": "cancelOrder"})


def test_t43_fetch_spot_market_prices_matches_by_coin_not_position():
    # Universe order and ctx order deliberately disagree; coin-matching wins.
    spot_universe = [
        {"name": "UBTC/USDC"},
        {"name": "UETH/USDC"},
        {"name": "USOL/USDC"},
        {"name": "HYPE/USDC"},
    ]
    spot_ctxs = [
        {"coin": "HYPE/USDC", "midPx": "30.5"},
        {"coin": "USOL/USDC", "midPx": "150.25"},
        {"coin": "UETH/USDC", "midPx": "3100.5"},
        {"coin": "UBTC/USDC", "midPx": "67000.5"},
    ]
    collector = hl.HyperliquidReadOnlyCollector(
        transport=_hl_transport([], [], spot_universe, spot_ctxs)
    )
    prices = collector.fetch_spot_market_prices()
    assert prices["BTC"] == pytest.approx(67000.5)
    assert prices["ETH"] == pytest.approx(3100.5)
    assert prices["SOL"] == pytest.approx(150.25)
    assert prices["HYPE"] == pytest.approx(30.5)
    assert hl.canonical_perp_base_for_spot("UBTC") == "BTC"
    assert hl.canonical_perp_base_for_spot("UETH/USDC") == "ETH"
    assert hl.canonical_perp_base_for_spot("PURR/USDC") == "PURR"
    assert hl.HYPERLIQUID_WRAPPED_SPOT_BASE_MAP == {
        "UBTC": "BTC",
        "UETH": "ETH",
        "USOL": "SOL",
        "UFART": "FARTCOIN",
        "UPUMP": "PUMP",
        "UXPL": "XPL",
    }


def _live_spot_payload():
    tokens = [
        {"index": 0, "name": "USDC"},
        {"index": 107, "name": "HYPE"},
        {"index": 151, "name": "UBTC"},
        {"index": 156, "name": "UETH"},
        {"index": 197, "name": "USOL"},
        {"index": 200, "name": "PURR"},
        {"index": 300, "name": "USDT0"},
    ]
    universe = [
        {"name": "@151", "tokens": [151, 0]},
        {"name": "@156", "tokens": [156, 0]},
        {"name": "@197", "tokens": [197, 0]},
        {"name": "@107", "tokens": [107, 0]},
        {"name": "PURR/USDC"},
        {"name": "@999", "tokens": [200, 300]},
    ]
    ctxs = [
        {"coin": "@107", "midPx": "30.5"},
        {"coin": "@197", "midPx": "150.25"},
        {"coin": "@156", "midPx": "3100.5"},
        {"coin": "@151", "midPx": "67000.5"},
        {"coin": "PURR/USDC", "midPx": "0.5"},
        {"coin": "@999", "midPx": "0.4"},
    ]
    return [{"universe": universe, "tokens": tokens}, ctxs]


def test_t43_fetch_spot_market_prices_resolves_live_token_indices():
    payload = _live_spot_payload()

    def transport(url, request_payload, timeout):
        assert request_payload.get("type") == "spotMetaAndAssetCtxs"
        return payload

    collector = hl.HyperliquidReadOnlyCollector(transport=transport)
    prices = collector.fetch_spot_market_prices()
    assert prices["BTC"] == pytest.approx(67000.5)
    assert prices["ETH"] == pytest.approx(3100.5)
    assert prices["SOL"] == pytest.approx(150.25)
    assert prices["HYPE"] == pytest.approx(30.5)
    assert prices["PURR"] == pytest.approx(0.5)
    # Non-USDC quote pair resolved via tokens must never overwrite prices.
    assert set(prices) == {"BTC", "ETH", "SOL", "HYPE", "PURR"}


def test_t43_fetch_candles_uses_candle_snapshot_type():
    seen: list[str] = []
    payloads: list[dict] = []

    def transport(url, payload, timeout):
        seen.append(str(payload.get("type")))
        payloads.append(dict(payload))
        # Flat payloads are the B1 defect (live 422): reject them in the mock.
        assert isinstance(payload.get("req"), dict), payload
        return [{"t": 1, "o": "1", "h": "2", "l": "1", "c": "1.5", "v": "3"}]

    collector = hl.HyperliquidReadOnlyCollector(transport=transport)
    candles = collector.fetch_candles("BTC", interval="1d", start_ms=1, end_ms=2)
    assert seen == ["candleSnapshot"]
    assert payloads[0]["req"] == {
        "coin": "BTC",
        "interval": "1d",
        "startTime": 1,
        "endTime": 2,
    }
    assert candles[0]["c"] == "1.5"


def test_t43_select_spot_perp_universe_wrapped_and_raw_payload():
    contexts = {
        "BTC": {"markPx": "50000", "openInterest": "100000"},
        "ETH": {"markPx": "3000", "openInterest": "60000"},
    }
    wrapped = hl.select_spot_perp_universe(
        contexts, [{"name": "UBTC/USDC"}, {"name": "UETH/USDC"}]
    )
    assert [entry.coin for entry in wrapped] == ["BTC", "ETH"]
    assert wrapped[0].spot_pair == "UBTC/USDC"
    raw_payload = [
        {"universe": [{"name": "UBTC/USDC"}, {"name": "UETH/USDC"}]},
        [{"coin": "UETH/USDC"}, {"coin": "UBTC/USDC"}],
    ]
    raw_entries = hl.select_spot_perp_universe(contexts, raw_payload)
    assert [entry.coin for entry in raw_entries] == ["BTC", "ETH"]


def test_t43_plan_carry_entry_wrapped_pairs_and_mismatch_rejection():
    base_kwargs = dict(
        spot_price=100.0,
        perp_price=100.0,
        funding_ema_72h_apr=0.25,
        notional_usd=200.0,
        sleeve_capital_usd=1000.0,
    )
    good = plan_carry_entry(coin="BTC", spot_pair="UBTC/USDC", **base_kwargs)
    assert good.authorized is True
    assert good.spot_pair == "UBTC/USDC"
    eth_good = plan_carry_entry(coin="ETH", spot_pair="UETH/USDC", **{
        **base_kwargs, "spot_price": 3000.0, "perp_price": 3000.0,
    })
    assert eth_good.authorized is True
    bad = plan_carry_entry(coin="BTC", spot_pair="ETH/USDC", **base_kwargs)
    assert bad.authorized is False
    assert "spot_pair_mismatch" in bad.reasons


def test_t43_build_tsmom_context_from_candles_levels():
    def candles(n=70, drift=0.002):
        closes = [100.0 * (1.0 + drift) ** i for i in range(n)]
        return [
            {"high": close * 1.01, "low": close * 0.99, "close": close}
            for close in closes
        ]

    context = build_tsmom_context_from_candles(candles())
    assert context is not None
    assert context["r_20"] > 0.0
    assert context["r_60"] > 0.0
    assert context["sigma_ann"] > 0.0
    assert context["atr_bps"] > 0.0
    assert len(context["bars"]) == 70
    # Hyperliquid wire shape (c/h/l strings) works the same way.
    wire = [
        {"t": i, "h": str(c["high"]), "l": str(c["low"]), "c": str(c["close"])}
        for i, c in enumerate(candles())
    ]
    assert build_tsmom_context_from_candles(wire) is not None
    # Short or invalid inputs fail closed.
    assert build_tsmom_context_from_candles(candles(60)) is None
    assert build_tsmom_context_from_candles(candles(61)) is not None
    assert build_tsmom_context_from_candles([{"close": "bad"}] * 70) is None
    assert build_tsmom_context_from_candles(None) is None
    assert build_tsmom_context_from_candles([]) is None


# ---------------------------------------------------------------------------
# T4.3: HL cycle wiring (spot basis, live TSMOM, shadow episodes)
# ---------------------------------------------------------------------------


class _LiveHlFake:
    def __init__(self, spot_prices, candles_by_coin, coins=("BTC", "DOGE")):
        self._spot = spot_prices
        self._candles = candles_by_coin
        self._coins = coins

    def discover_liquid_coins(self, min_oi_usd=5_000_000.0):
        return self._coins

    def fetch_snapshots(self, symbols=("BTC", "ETH", "SOL", "HYPE")):
        snaps = []
        for index, symbol in enumerate(symbols):
            book = BookSnapshot(
                venue="hyperliquid",
                market_id=symbol,
                exchange_ts=NOW,
                received_at=NOW,
                bids=((99.0, 1000.0),),
                asks=((101.0, 1000.0),),
                checksum=f"live:{symbol}",
                raw_hash=f"live:{symbol}",
            )
            snaps.append(
                hl.HlMarketSnapshot(
                    symbol=symbol,
                    exchange_ts=NOW,
                    received_at=NOW,
                    clock_skew_seconds=0.0,
                    clock_skew_flagged=False,
                    mark_price=100.0 + index,
                    mid_price=100.0,
                    bid=99.0,
                    ask=101.0,
                    funding_hourly=0.25 / 8760.0,
                    funding_apr=0.25,
                    open_interest=100000.0,
                    book=book,
                )
            )
        return tuple(snaps)

    def fetch_funding_history(self, coin, start_ms, end_ms):
        return tuple(
            hl.FundingHistoryPoint(
                coin=coin,
                time_ms=end_ms - (79 - index) * 3_600_000,
                funding_rate=0.25 / 8760.0,
            )
            for index in range(80)
        )

    def fetch_spot_market_prices(self):
        return dict(self._spot)

    def fetch_candles(self, coin, interval="1d", start_ms=None, end_ms=None):
        return tuple(self._candles.get(coin, ()))


def _trending_candles():
    closes = [100.0 * (1.003) ** i for i in range(70)]
    return [
        {"high": close * 1.005, "low": close * 0.995, "close": close}
        for close in closes
    ]


def test_t43_hl_cycle_live_tsmom_and_shadow_episodes(tmp_path):
    models = tmp_path / "models"
    candles = {"BTC": _trending_candles(), "DOGE": _trending_candles()}
    fake = _LiveHlFake({"BTC": 99.0, "DOGE": 100.5}, candles)
    state = runner.load_runner_state(models)
    summary = runner.run_hl_cycle(models_dir=models, state=state, now=NOW, collector=fake)
    runner.save_runner_state(models, state)
    assert summary["status"] == "ok"
    assert summary["tsmom_checked"] == 2
    assert summary["coins"] == ["BTC", "DOGE"]
    # True spot-perp basis: BTC spot (99) differs from the 100 mark.
    assert summary["carry_entries"] >= 1
    # 2C opens statefully on extreme funding and writes ZERO episodes on
    # the opening cycle (no fabricated zeros).
    conn = sqlite3.connect(str(models / "hl_paper.db"))
    shadow = conn.execute(
        "SELECT coin FROM hl_shadow_episodes"
    ).fetchall()
    conn.close()
    assert shadow == []
    assert summary["shadow_episodes"] == 0
    assert set(state["hl"]["open_shadow_2c_by_coin"]) == {"DOGE"}


def test_t43_hl_cycle_skips_carry_without_real_spot(tmp_path):
    models = tmp_path / "models"
    candles = {"BTC": _trending_candles()}
    fake = _LiveHlFake({}, candles, coins=("BTC",))
    summary = runner.run_hl_cycle(models_dir=models, now=NOW, collector=fake)
    assert summary["status"] == "ok"
    assert summary["carry_entries"] == 0  # never fakes spot_price = mark


def test_t43_hl_cycle_fixture_spot_differs_from_mark():
    spots = runner._FixtureHlCollector(NOW).fetch_spot_market_prices()
    assert spots["BTC"] != 100.0
    assert len(spots) == 4


# ---------------------------------------------------------------------------
# T4.3: auto-replays + Engine 3 ledger metrics
# ---------------------------------------------------------------------------


def test_t43_export_auto_discovers_replays_verified_wins(tmp_path):
    models = tmp_path / "models"
    research = tmp_path / "artifacts" / "research"
    research.mkdir(parents=True)
    synthetic = {
        "engines": {
            "2B": {
                "data_provenance": "synthetic",
                "real_market_verified": False,
                "replay_ci_low": -1.0,
                "replay_completed": True,
                "replay_events": 10,
            }
        }
    }
    verified = {
        "engines": {
            "hl_tsmom": {
                "data_provenance": "real_market_history",
                "real_market_verified": True,
                "replay_ci_low": 0.05,
                "replay_completed": True,
                "replay_events": 120,
            },
            "alpaca_catalyst": {
                "data_provenance": "real_market_history",
                "real_market_verified": True,
                "replay_ci_low": 0.01,
                "replay_completed": True,
                "replay_events": 90,
            },
        }
    }
    (research / "W7-replays-a.json").write_text(json.dumps(synthetic), encoding="utf-8")
    (research / "W7-replays-b.json").write_text(json.dumps(verified), encoding="utf-8")
    doc = runner.export_graduation_inputs(models_dir=models, now=NOW)
    assert doc["engines"]["2B"]["replay_ci_low"] == pytest.approx(0.05)
    assert doc["engines"]["2B"]["replay_completed"] is True
    assert doc["engines"]["3"]["replay_ci_low"] == pytest.approx(0.01)
    assert doc["engines"]["3"]["replay_events"] == 90


def _make_paper_ledger(path: Path) -> None:
    ledger = AccountingLedger(
        path,
        AccountScope("paper", "acct-1"),
        Decimal("10000"),
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        empty_start_confirmed=True,
        strategy_fingerprint="strategy-v1",
        config_fingerprint="config-v1",
    )
    ledger.ingest_activities(
        [
            {
                "id": "b1",
                "type": "FILL",
                "symbol": "AAPL",
                "side": "buy",
                "qty": "10",
                "price": "100",
                "transaction_time": "2026-01-02T15:00:00Z",
                "reference_price": "100",
            },
            {
                "id": "s1",
                "type": "FILL",
                "symbol": "AAPL",
                "side": "sell",
                "qty": "10",
                "price": "110",
                "transaction_time": "2026-01-03T15:00:00Z",
                "reference_price": "100",
            },
            {
                "id": "g1",
                "type": "FILL",
                "symbol": "SGOV",
                "side": "buy",
                "qty": "100",
                "price": "100",
                "transaction_time": "2026-01-04T15:00:00Z",
            },
        ]
    )
    ledger.close()


def test_t43_export_engine3_metrics_from_readonly_ledger(tmp_path):
    models = tmp_path / "models"
    models.mkdir(parents=True)
    _make_paper_ledger(models / "account_ledger.paper.db")
    doc = runner.export_graduation_inputs(
        models_dir=models, now=datetime(2026, 2, 1, tzinfo=timezone.utc)
    )
    engine3 = doc["engines"]["3"]
    assert engine3["live_paper_round_trips"] == 1  # one non-carry sell fill
    assert engine3["slippage_bps"] == pytest.approx(1000.0)
    assert engine3["net_pnl_usd"] == pytest.approx(100.0)  # SGOV carry excluded


def test_t43_export_engine3_fails_closed_without_ledger(tmp_path):
    models = tmp_path / "models"
    doc = runner.export_graduation_inputs(models_dir=models, now=NOW)
    assert doc["engines"]["3"]["live_paper_round_trips"] == 0
    assert doc["engines"]["3"]["slippage_bps"] is None
    assert doc["engines"]["3"]["net_pnl_usd"] == 0.0


def test_t43_no_filesystem_pollution_in_repo():
    assert not list(PROJECT_ROOT.glob("*.db"))


# ---------------------------------------------------------------------------
# B3: stateful 2C shadow lifecycle (no fabricated zeros)
# ---------------------------------------------------------------------------


class _ShadowMultiCycleFake:
    def __init__(self, *, mark, funding_apr, exchange_ts):
        self._mark = mark
        self._funding_apr = funding_apr
        self._exchange_ts = exchange_ts

    def discover_liquid_coins(self, min_oi_usd=5_000_000.0):
        return ("DOGE",)

    def fetch_snapshots(self, symbols=("DOGE",)):
        book = BookSnapshot(
            venue="hyperliquid",
            market_id="DOGE",
            exchange_ts=self._exchange_ts,
            received_at=self._exchange_ts,
            bids=((self._mark - 1.0, 1000.0),),
            asks=((self._mark + 1.0, 1000.0),),
            checksum="shadow:live",
            raw_hash="shadow:live",
        )
        return (
            hl.HlMarketSnapshot(
                symbol="DOGE",
                exchange_ts=self._exchange_ts,
                received_at=self._exchange_ts,
                clock_skew_seconds=0.0,
                clock_skew_flagged=False,
                mark_price=self._mark,
                mid_price=self._mark,
                bid=self._mark - 1.0,
                ask=self._mark + 1.0,
                funding_hourly=self._funding_apr / 8760.0,
                funding_apr=self._funding_apr,
                open_interest=100000.0,
                book=book,
            ),
        )

    def fetch_funding_history(self, coin, start_ms, end_ms):
        return tuple(
            hl.FundingHistoryPoint(
                coin=coin,
                time_ms=end_ms - (79 - index) * 3_600_000,
                funding_rate=self._funding_apr / 8760.0,
            )
            for index in range(80)
        )

    def fetch_spot_market_prices(self):
        return {}

    def fetch_candles(self, coin, interval="1d", start_ms=None, end_ms=None):
        return tuple(_trending_candles())


def test_t43_shadow_2c_multi_cycle_close_uses_real_metrics(tmp_path):
    models = tmp_path / "models"
    state = runner.load_runner_state(models)
    entry_mark = 100.0
    exit_mark = 110.0  # +10% adverse move for a short: breaches stop
    fake1 = _ShadowMultiCycleFake(mark=entry_mark, funding_apr=0.25, exchange_ts=NOW)
    summary1 = runner.run_hl_cycle(models_dir=models, state=state, now=NOW, collector=fake1)
    runner.save_runner_state(models, state)
    assert summary1["shadow_episodes"] == 0
    conn = sqlite3.connect(str(models / "hl_paper.db"))
    assert conn.execute("SELECT COUNT(*) FROM hl_shadow_episodes").fetchone()[0] == 0
    conn.close()
    open_after_open = state["hl"]["open_shadow_2c_by_coin"]["DOGE"]
    assert open_after_open["direction"] == -1
    assert open_after_open["entry_mark"] == pytest.approx(entry_mark)
    state2 = runner.load_runner_state(models)
    fake2 = _ShadowMultiCycleFake(
        mark=exit_mark, funding_apr=0.25, exchange_ts=NOW + timedelta(hours=1)
    )
    summary2 = runner.run_hl_cycle(
        models_dir=models,
        state=state2,
        now=NOW + timedelta(hours=1),
        collector=fake2,
    )
    runner.save_runner_state(models, state2)
    assert summary2["shadow_episodes"] == 1
    assert "DOGE" not in state2["hl"]["open_shadow_2c_by_coin"]
    conn = sqlite3.connect(str(models / "hl_paper.db"))
    rows = conn.execute(
        "SELECT coin, entry_ts, exit_ts, worst_stop_multiple, max_drawdown_pct,"
        " net_pnl_usd FROM hl_shadow_episodes"
    ).fetchall()
    conn.close()
    assert len(rows) == 1
    coin, entry_ts, exit_ts, worst, max_dd, net_pnl = rows[0]
    assert coin == "DOGE"
    assert entry_ts < exit_ts
    stop_distance = float(open_after_open["stop_distance_pct"])
    assert stop_distance > 0.0
    expected_qty = 100.0 / entry_mark
    expected_worst = max(0.0, ((exit_mark - entry_mark) / entry_mark) / stop_distance)
    assert worst == pytest.approx(expected_worst)
    merged = dict(open_after_open)
    merged["accrued_funding_usd"] = float(merged.get("accrued_funding_usd") or 0.0)
    # Recompute exact accrual from the fake's new funding points: each new
    # point pays -direction*qty*exit_mark*rate; cycle 2 adds exactly one hour.
    rate = 0.25 / 8760.0
    expected_accrued = merged["accrued_funding_usd"] + 1 * (
        -(-1) * expected_qty * exit_mark * rate
    )
    entry_fee = 100.0 * hl.HYPERLIQUID_PERP_MAKER_FEE_BPS / 1e4
    exit_fee = expected_qty * exit_mark * hl.HYPERLIQUID_PERP_TAKER_FEE_BPS / 1e4
    expected_pnl = (
        -1 * expected_qty * (exit_mark - entry_mark)
        + expected_accrued
        - entry_fee
        - exit_fee
    )
    assert net_pnl == pytest.approx(expected_pnl)
    equity_now = (100.0 / 1.25) + (
        -1 * expected_qty * (exit_mark - entry_mark)
        + expected_accrued
        - entry_fee
    )
    peak = max(100.0 / 1.25, equity_now)
    assert max_dd == pytest.approx(max(0.0, (peak - equity_now) / peak))


# ---------------------------------------------------------------------------
# B4: auditor flags decide without byte-identical prose
# ---------------------------------------------------------------------------


def _valid_receipt_different_prose(
    *,
    pm_id="pm-id",
    kalshi_id="KEL",
    source_match=True,
    deadline_match=True,
    threshold_match=True,
):
    return RuleEquivalenceReceipt(
        market_a_id=pm_id,
        market_b_id=kalshi_id,
        source_a="Polymarket resolves YES iff the official Fed statement uses the exact phrase hold steady by 23:59 UTC.",
        source_b="Kalshi resolves YES when the FOMC meeting outcome announced in the press release is no change, before midnight ET.",
        deadline_a="2026-12-31 23:59 UTC per the Polymarket market close.",
        deadline_b="December 31, 2026 11:59 PM Eastern Time per Kalshi close.",
        threshold_a="threshold: zero basis points change in the fed funds upper bound",
        threshold_b="no change means the target rate stays inside its current band",
        auditor_match=True,
        resolution_equivalence="same",
        source_match=source_match,
        deadline_match=deadline_match,
        threshold_match=threshold_match,
    )


def test_t42_receipt_valid_with_differing_prose_and_flags():
    receipt = _valid_receipt_different_prose()
    assert receipt.source_a != receipt.source_b
    assert receipt.deadline_a != receipt.deadline_b
    assert receipt.threshold_a != receipt.threshold_b
    assert receipt.is_valid_equivalence() is True
    for kwargs in (
        {"source_match": False},
        {"deadline_match": False},
        {"threshold_match": False},
    ):
        assert _valid_receipt_different_prose(**kwargs).is_valid_equivalence() is False
    # Legacy receipts without auditor flags still require prose equality.
    legacy = RuleEquivalenceReceipt(
        market_a_id="pm-id",
        market_b_id="KEL",
        source_a="same",
        source_b="same",
        deadline_a="same",
        deadline_b="same",
        threshold_a="same",
        threshold_b="same",
        auditor_match=True,
        resolution_equivalence="same",
    )
    assert legacy.is_valid_equivalence() is True
    legacy_diff = RuleEquivalenceReceipt(
        market_a_id="pm-id",
        market_b_id="KEL",
        source_a="same",
        source_b="different",
        deadline_a="same",
        deadline_b="same",
        threshold_a="same",
        threshold_b="same",
        auditor_match=True,
        resolution_equivalence="same",
    )
    assert legacy_diff.is_valid_equivalence() is False


# ---------------------------------------------------------------------------
# B5: opposite-side hedged parity only
# ---------------------------------------------------------------------------


def _kalshi_book(ticker, bid, ask, at=NOW):
    return BookSnapshot(
        venue="kalshi",
        market_id=ticker,
        exchange_ts=at,
        received_at=at,
        bids=((bid, 1000.0),),
        asks=((ask, 1000.0),),
        checksum=f"k:{ticker}",
        raw_hash=f"k:{ticker}",
    )


def _pm_cross_summary(tmp_path, *, pm_book, kalshi_book, receipt):
    models = tmp_path / "modelsCp"
    market = _market("pm-id", "Will the Federal Reserve hold rates?")
    blinds = {
        "pm-id": {
            "probability": 0.9,
            "lower_bound": 0.8,
            "rationale": "test",
            "model_or_rule": "test-model",
        }
    }

    def pm_fetcher(_market):
        return pm_book

    def kalshi_fetcher(_ticker):
        return kalshi_book

    return runner.run_pm_cycle(
        models_dir=models,
        now=NOW,
        pm_markets=(market,),
        pm_blind_estimates=blinds,
        pm_fetcher=pm_fetcher,
        kalshi_tickers=("KEL",),
        kalshi_fetcher=kalshi_fetcher,
        pm_receipt=receipt,
    )


def test_t42_cross_venue_opposite_side_hedge_only(tmp_path):
    receipt = _valid_receipt_different_prose()
    # Same-side trade: YES asks sum to 0.80 < 1.0 but the hedged cost
    # 0.40 + (1 - 0.38) = 1.02 > 1.0 means there is no hedge arb.
    summary_flat = _pm_cross_summary(
        tmp_path,
        pm_book=_book("pm-id", 0.38, 0.40),
        kalshi_book=_kalshi_book("KEL", 0.38, 0.40),
        receipt=receipt,
    )
    assert summary_flat["arb_cross_venue"] == 0
    assert summary_flat["arb_simulated_net_pnl_usd"] == pytest.approx(0.0)
    # Real discrepancy: PM YES 0.40 + Kalshi NO (1 - 0.65 = 0.35) = 0.75.
    summary_gap = _pm_cross_summary(
        tmp_path,
        pm_book=_book("pm-id", 0.38, 0.40),
        kalshi_book=_kalshi_book("KEL", 0.65, 0.68),
        receipt=receipt,
    )
    assert summary_gap["arb_cross_venue"] == 1
    contracts = runner.KALSHI_CONTRACTS
    rate = runner.resolve_pm_category_taker_rate("economics")
    price_a = 0.40
    price_b = 1.0 - 0.65
    fee_a = rate * contracts * price_a * (1.0 - price_a)
    from src.venues.kalshi_paper import compute_kalshi_taker_fee_usd

    fee_b = compute_kalshi_taker_fee_usd(contracts=contracts, price=price_b)
    from src.venues.pm_arb_scanner import evaluate_cross_venue_parity

    expected = evaluate_cross_venue_parity(
        vwap_a=price_a,
        fee_a=fee_a,
        vwap_b=price_b,
        fee_b=fee_b,
        contracts=contracts,
        t_days=runner.PM_ARB_T_DAYS,
        receipt=receipt,
        market_a_id="pm-id",
        market_b_id="KEL",
    )
    assert expected is not None
    assert summary_gap["arb_simulated_net_pnl_usd"] == pytest.approx(
        expected.edge * expected.contracts
    )


def test_t42_differing_prose_auditor_fires_through_pm_cycle(tmp_path):
    models = tmp_path / "modelsAudit"
    market = _market("pm-fed", "Will the Federal Reserve hold rates?")
    market = MarketMeta(
        market_id=market.market_id,
        question=market.question,
        resolution_rules="Polymarket resolves YES iff the official statement uses the exact phrase hold steady by 23:59 UTC.",
        close_time=market.close_time,
        cluster_id=market.cluster_id,
        yes_token_id=market.yes_token_id,
        no_token_id=market.no_token_id,
        category=market.category,
    )
    blinds = {
        "pm-fed": {
            "probability": 0.9,
            "lower_bound": 0.8,
            "rationale": "test",
            "model_or_rule": "test-model",
        }
    }
    kalshi_meta = {
        "ticker": "KEL-FED",
        "title": "Federal Reserve rate decision",
        "rules_primary": "Kalshi resolves YES when no change is announced before midnight ET.",
        "close_time": CLOSE + timedelta(days=1),
    }

    def llm_caller(_rendered):
        return json.dumps(_auditor_dict())

    auditor = runner.build_live_pm_rule_auditor(
        models_dir=models, now=NOW, llm_caller=llm_caller
    )
    assert auditor is not None
    audited = auditor(market, kalshi_meta)
    assert audited is not None
    assert audited.source_a != audited.source_b
    assert audited.is_valid_equivalence() is True
    summary = runner.run_pm_cycle(
        models_dir=models,
        now=NOW,
        pm_markets=(market,),
        pm_blind_estimates=blinds,
        pm_fetcher=lambda m: _book(m.market_id, 0.38, 0.40),
        kalshi_tickers=("KEL-FED",),
        kalshi_fetcher=lambda t: _kalshi_book(t, 0.65, 0.68),
        kalshi_markets_meta=(kalshi_meta,),
        pm_rule_auditor=auditor,
    )
    assert summary["arb_cross_venue"] == 1
    assert summary["arb_simulated_net_pnl_usd"] > 0.0
    # Any False auditor flag hard-rejects through the full cycle.
    models_bad = tmp_path / "modelsAuditBad"

    def bad_caller(_rendered):
        return json.dumps(_auditor_dict(threshold=False))

    bad_auditor = runner.build_live_pm_rule_auditor(
        models_dir=models_bad, now=NOW, llm_caller=bad_caller
    )
    summary_bad = runner.run_pm_cycle(
        models_dir=models_bad,
        now=NOW,
        pm_markets=(market,),
        pm_blind_estimates=blinds,
        pm_fetcher=lambda m: _book(m.market_id, 0.38, 0.40),
        kalshi_tickers=("KEL-FED",),
        kalshi_fetcher=lambda t: _kalshi_book(t, 0.65, 0.68),
        kalshi_markets_meta=(kalshi_meta,),
        pm_rule_auditor=bad_auditor,
    )
    assert summary_bad["arb_cross_venue"] == 0
    assert summary_bad["arb_simulated_net_pnl_usd"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# B2: 2A exit never fabricates spot from mark
# ---------------------------------------------------------------------------


def _carry_open_record(*, liquidation_price, last_spot_price, negative_hours=0.0):
    return {
        "position_id": "hl-carry-BTC-seeded",
        "entry_ts": NOW.isoformat(),
        "spot_price": 99.0,
        "last_spot_price": last_spot_price,
        "perp_price": 100.0,
        "spot_qty": 2.0,
        "perp_qty": -2.0,
        "notional_usd": 200.0,
        "leverage": 2.0,
        "margin_mode": "isolated",
        "maintenance_margin_rate": 0.05,
        "margin_required_usd": 100.0,
        "liquidation_price": liquidation_price,
        "funding_ema_72h_apr": 0.25,
        "spot_maker_fee_bps": 4.0,
        "perp_maker_fee_bps": 1.5,
        "entry_fee_usd": 0.0,
        "accrued_funding_usd": 0.0,
        "accrued_hours": 0,
        "low_ema_hours": 0.0,
        "negative_hours": negative_hours,
        "last_mark_price": 100.0,
    }


def test_t43_carry_exit_defers_without_live_spot_and_liquidation_uses_last(tmp_path):
    models = tmp_path / "modelsCarry"
    state = runner.load_runner_state(models)
    state["hl"].setdefault("open_carry_by_coin", {})["BTC"] = _carry_open_record(
        liquidation_price=1000.0,
        last_spot_price=99.0,
        negative_hours=float(runner.SLEEVE_2A_EXIT_NEGATIVE_FUNDING_HOURS),
    )

    class _NegativeFundingFake:
        def discover_liquid_coins(self, min_oi_usd=5_000_000.0):
            return ("BTC",)

        def fetch_snapshots(self, symbols=("BTC",)):
            book = BookSnapshot(
                venue="hyperliquid",
                market_id="BTC",
                exchange_ts=NOW,
                received_at=NOW,
                bids=((99.0, 1000.0),),
                asks=((101.0, 1000.0),),
                checksum="carry:live",
                raw_hash="carry:live",
            )
            return (
                hl.HlMarketSnapshot(
                    symbol="BTC",
                    exchange_ts=NOW,
                    received_at=NOW,
                    clock_skew_seconds=0.0,
                    clock_skew_flagged=False,
                    mark_price=100.0,
                    mid_price=100.0,
                    bid=99.0,
                    ask=101.0,
                    funding_hourly=-0.25 / 8760.0,
                    funding_apr=-0.25,
                    open_interest=100000.0,
                    book=book,
                ),
            )

        def fetch_funding_history(self, coin, start_ms, end_ms):
            return tuple(
                hl.FundingHistoryPoint(
                    coin=coin,
                    time_ms=end_ms - (79 - index) * 3_600_000,
                    funding_rate=-0.25 / 8760.0,
                )
                for index in range(80)
            )

        def fetch_spot_market_prices(self):
            return {}

        def fetch_candles(self, coin, interval="1d", start_ms=None, end_ms=None):
            return tuple(_trending_candles())

    fake = _NegativeFundingFake()
    # Negative funding re-triggers the close reason, but with no live spot
    # the non-liquidation close must be deferred, never priced at mark.
    summary = runner.run_hl_cycle(
        models_dir=models, state=state, now=NOW + timedelta(hours=1), collector=fake
    )
    assert "BTC" in state["hl"]["open_carry_by_coin"]
    conn = sqlite3.connect(str(models / "hl_paper.db"))
    closed = conn.execute(
        "SELECT position_id, status FROM hl_positions"
        " WHERE position_id='hl-carry-BTC-seeded' ORDER BY position_id"
    ).fetchall()
    conn.close()
    assert closed == [("hl-carry-BTC-seeded", "OPEN")]
    # Forced liquidation may close with the last observed spot price.
    state2 = runner.load_runner_state(models)
    state2["hl"]["open_carry_by_coin"]["BTC"] = _carry_open_record(
        liquidation_price=50.0,
        last_spot_price=99.25,
    )
    runner.run_hl_cycle(
        models_dir=models,
        state=state2,
        now=NOW + timedelta(hours=2),
        collector=fake,
    )
    conn = sqlite3.connect(str(models / "hl_paper.db"))
    rows = conn.execute(
        "SELECT status, exit_price, exit_reason FROM hl_positions"
        " WHERE position_id='hl-carry-BTC-seeded'"
    ).fetchall()
    conn.close()
    assert rows == [("CLOSED", pytest.approx(99.25), "liquidation")]
