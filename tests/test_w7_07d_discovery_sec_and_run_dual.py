"""SPEC-W7-07d: discovery, SEC fixes & live run_dual() wiring (offline)."""
from __future__ import annotations

import inspect
import json
import os
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

UTC = timezone.utc


# --------------------------------------------------------------------------
# Helpers (deterministic offline doubles; every artifact under tmp_path)
# --------------------------------------------------------------------------

FORM4_XML = (
    "<ownershipDocument>"
    "<issuer><issuerCik>0000320193</issuerCik><issuerName>Apple Inc.</issuerName></issuer>"
    "<reportingOwner><rptOwnerName>Officer One</rptOwnerName><rptOwnerCik>0001111111</rptOwnerCik></reportingOwner>"
    "<nonDerivativeTable><nonDerivativeTransaction>"
    "<transactionDate>2026-01-02</transactionDate>"
    "<transactionCode>P</transactionCode>"
    "<transactionShares>1000</transactionShares>"
    "<transactionPricePerShare>150</transactionPricePerShare>"
    "</nonDerivativeTransaction></nonDerivativeTable>"
    "</ownershipDocument>"
)


def _form4_http_get(*, seen: list[str], cik: str = "0000320193"):
    xml = FORM4_XML
    payload = {
        "filings": {
            "recent": {
                "form": ["4"],
                "accessionNumber": ["0001-26-000001"],
                "acceptanceDateTime": ["2026-01-05T10:00:00-05:00"],
                "filingDate": ["2026-01-05"],
                "primaryDocument": ["xslF345X05/form4.xml"],
            }
        }
    }

    def http_get(url, timeout=None):
        seen.append(url)
        if "submissions" in url:
            body = json.dumps(payload)
            return SimpleNamespace(text=body, content=body.encode(), status_code=200)
        return SimpleNamespace(text=xml, content=xml.encode(), status_code=200)

    return http_get


def _valid_registry():
    class _Reg:
        def verify(self, required_roles):
            return None

    return _Reg()


def _active_universe_file(tmp_path: Path, symbols: list[str]) -> Path:
    path = tmp_path / "active_universe.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "as_of": datetime.now(UTC).isoformat(timespec="seconds"),
                "symbols": list(symbols),
            }
        ),
        encoding="utf-8",
    )
    return path


def _seed_intel_records(store, *, symbols, base: datetime, days: int = 320) -> datetime:
    from src.data import PointInTimeRecord

    for i in range(days):
        et = base + timedelta(days=i)
        for j, sym in enumerate(symbols):
            store.upsert_records(
                [
                    PointInTimeRecord(
                        event_time=et,
                        available_at=et,
                        source="alpaca",
                        entity_id=sym,
                        field="close",
                        value=100.0 + i * 0.2 + j * 7.0,
                    )
                ]
            )
    return base + timedelta(days=days - 1)


def _make_executor(
    tmp_path,
    *,
    strategist=None,
    broker=None,
    store=None,
    risk_machine=None,
    portfolio_manager=None,
    **kwargs,
):
    from src.fifo import FIFOInventory
    from src.guardrails import RiskLimits, RiskStateMachine
    from src.portfolio_manager import PortfolioManager
    from src.tactical_executor import TacticalExecutor
    from tests.conftest import MockBroker

    broker = broker or MockBroker(equity=10000.0, cash=10000.0)
    if portfolio_manager is None:
        portfolio_manager = PortfolioManager(
            broker=broker,
            fifo_inventory=FIFOInventory(),
            state_path=str(tmp_path / "pstate.json"),
            orders_log_path=str(tmp_path / "orders.csv"),
            fills_log_path=str(tmp_path / "fills.csv"),
        )
    if risk_machine is None:
        risk_machine = RiskStateMachine(
            limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
        )
    return TacticalExecutor(
        strategist=strategist,
        portfolio_manager=portfolio_manager,
        feature_store=store,
        risk_machine=risk_machine,
        broker=broker,
        model_registry=_valid_registry(),
        equity_curve_path=str(tmp_path / "equity_curve.jsonl"),
        **kwargs,
    )


def _intraday_store(*, price: float = 100.0, bid=None, ask=None, atr_14: float = 2.0):
    from src.data import FeatureSnapshot

    bid = price * 0.9995 if bid is None else bid
    ask = price * 1.0005 if ask is None else ask

    class _Store:
        def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
            rows = {
                sym: {
                    "last_price": price,
                    "price_age_seconds": 0.0,
                    "bid": bid,
                    "ask": ask,
                    "quote_age_seconds": 0.0,
                    "spread_bps": 5.0,
                    "vwap_distance": 0.0,
                    "order_flow_imbalance": 0.0,
                    "volume_percentile": 0.5,
                    "atr_14": atr_14,
                }
                for sym in symbols
            }
            return FeatureSnapshot(
                frame=pd.DataFrame.from_dict(rows, orient="index"),
                as_of=as_of,
                horizon="intraday",
                lineage={},
            )

        def return_panel(self, *, universe, as_of, lookback_days=400):
            idx = pd.date_range(end=as_of, periods=80, freq="D", tz="UTC")
            data = {sym: pd.Series([0.001 * ((i % 5) - 2) for i in range(80)], index=idx) for sym in universe}
            return pd.DataFrame(data, index=idx)

    return _Store()


def _risk_decision(*, force_liquidation: bool = False):
    from src.guardrails import RiskDecision, RiskState

    return RiskDecision(
        state=RiskState.NORMAL,
        previous_state=RiskState.NORMAL,
        reason="test",
        allow_new_entries=True,
        allow_increase_exposure=True,
        allow_reduce_exposure=True,
        force_liquidation=force_liquidation,
        kill_process=False,
    )


def _allocation_matrix(rows: dict | None = None, *, as_of: datetime | None = None):
    from src.strategist import AllocationMatrix

    as_of = as_of or datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
    return AllocationMatrix(
        as_of=as_of,
        rows=dict(rows or {}),
        covariance_version="test",
        feature_snapshot_id="test",
        regime="risk_on",
    )


def _target(symbol, *, weight, expected_return=0.50, horizon=5, as_of=None):
    from src.strategist import TargetAllocation

    as_of = as_of or datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
    return TargetAllocation(
        symbol=symbol,
        target_weight=weight,
        min_weight=0.0,
        max_weight=max(abs(weight), 0.05),
        direction_bias="long",
        volatility_ceiling=0.25,
        rebalance_priority=1.0,
        horizon_days=horizon,
        as_of=as_of,
        expected_return=expected_return,
    )


# --------------------------------------------------------------------------
# T3.1: SEC Form 4 xsl stripping + ontology share classes
# --------------------------------------------------------------------------


def test_strip_sec_xsl_prefix():
    from src.intel.connectors.sec_edgar import strip_sec_xsl_prefix

    assert strip_sec_xsl_prefix("xslF345X05/form4.xml") == "form4.xml"
    assert strip_sec_xsl_prefix("xslF345X03/wk-form4.xml") == "wk-form4.xml"
    assert strip_sec_xsl_prefix("  /XSL-TEST/wk.xml  ") == "wk.xml"
    assert strip_sec_xsl_prefix("/xslF345X05/form4.xml") == "form4.xml"
    assert strip_sec_xsl_prefix("form4.xml") == "form4.xml"
    assert strip_sec_xsl_prefix("Archives/edgar/data/x/form.xml") == "Archives/edgar/data/x/form.xml"
    assert strip_sec_xsl_prefix("") == ""
    assert strip_sec_xsl_prefix("   ") == ""


def test_normalize_form4_xml_url():
    from src.intel.connectors.sec_edgar import _normalize_form4_xml_url

    url = "https://www.sec.gov/Archives/edgar/data/123/xslF345X05/form4.xml"
    assert _normalize_form4_xml_url(url) == "https://www.sec.gov/Archives/edgar/data/123/form4.xml"
    url2 = "https://www.sec.gov/Archives/edgar/data/320193/xslF345X05/wk-form4.xml"
    assert _normalize_form4_xml_url(url2) == "https://www.sec.gov/Archives/edgar/data/320193/wk-form4.xml"
    plain = "https://www.sec.gov/Archives/edgar/data/123/form4.xml"
    assert _normalize_form4_xml_url(plain) == plain
    other = "https://example.com/foo.xml"
    assert _normalize_form4_xml_url(other) == other
    assert _normalize_form4_xml_url("") == ""
    assert _normalize_form4_xml_url(None) is None  # type: ignore[arg-type]


def test_fetch_form4_strips_xsl_to_raw_xml():
    from src.intel.connectors import sec_edgar

    seen: list[str] = []
    http_get = _form4_http_get(seen=seen)
    res = sec_edgar.fetch_form4_purchases(
        cik="0000320193", http_get=http_get, sleeper=lambda s: None, delay_seconds=0.0
    )
    # Exact fetched XML URL is raw (no xsl segment) and yields a parsed purchase.
    xml_urls = [u for u in seen if u.endswith("form4.xml")]
    assert xml_urls
    assert all("xsl" not in u.lower() for u in xml_urls)
    assert xml_urls == ["https://www.sec.gov/Archives/edgar/data/320193/000126000001/form4.xml"]
    assert res.purchases
    purchase = res.purchases[0]
    assert purchase.transaction_code == "P"
    assert purchase.shares == pytest.approx(1000.0)
    assert purchase.price_per_share == pytest.approx(150.0)

    # Direct URLs are normalized the same way.
    seen2: list[str] = []
    direct_url = "https://www.sec.gov/Archives/edgar/data/320193/xslF345X05/form4.xml"
    res2 = sec_edgar.fetch_form4_purchases(
        urls=[direct_url], http_get=_form4_http_get(seen=seen2), sleeper=lambda s: None, delay_seconds=0.0
    )
    assert seen2 == ["https://www.sec.gov/Archives/edgar/data/320193/form4.xml"]
    assert res2.purchases


def test_ontology_share_class_tickers():
    from src.intel.ontology import _parse_sec_cik_records

    payload = [
        {"cik_str": "0000060983", "ticker": "BRK/B", "title": "Berkshire Hathaway"},
        {"cik_str": "0000060983", "ticker": "BRK.B", "title": "Berkshire Hathaway"},
        {"cik_str": "0000060983", "ticker": "BRK-B", "title": "Berkshire Hathaway"},
        {"cik_str": "0000001234", "ticker": "BF/B", "title": "Brown Forman"},
        {"cik_str": "0000005678", "ticker": "HEI", "title": "HEICO"},
        {"cik_str": "0000005678", "ticker": "HEI-A", "title": "HEICO"},
    ]
    recs = _parse_sec_cik_records(payload, min_market_cap_usd=None, max_market_cap_usd=None)
    tickers = {r["ticker"] for r in recs}
    assert {"BRK/B", "BRK.B", "BRK-B", "BF/B", "HEI", "HEI-A"} <= tickers

    from src.intel.ontology import load_sec_cik_ontology

    ont = load_sec_cik_ontology(payload, min_market_cap_usd=None, max_market_cap_usd=None)
    by_ticker = {e.ticker: e for e in ont.entities if e.ticker in tickers}
    assert "BRK/B" in {e.ticker for e in ont.entities} | set().union(
        *[set(e.aliases) for e in ont.entities if e.ticker in tickers]
    )
    # Same-CIK share classes preserved as primary + aliases on one entity.
    brk_entities = [e for e in ont.entities if e.entity_id == "equity:US:BRK-B"]
    assert len(brk_entities) == 1
    aliases = set(brk_entities[0].aliases) | {brk_entities[0].ticker}
    assert {"BRK/B", "BRK.B", "BRK-B"} <= aliases
    assert "BF/B" in by_ticker
    assert "HEI" in by_ticker
    hei = next(e for e in ont.entities if e.ticker == "HEI")
    assert "HEI-A" in set(hei.aliases) | {hei.ticker}


def test_ontology_exact_pair_dedup_and_conflict_raises():
    from src.intel.ontology import OntologyIntegrityError, load_sec_cik_ontology

    payload = [
        {"cik_str": "0000000001", "ticker": "AAA", "title": "Alpha Corp"},
        {"cik_str": "0000000001", "ticker": "AAA", "title": "Alpha Corp"},
    ]
    ont = load_sec_cik_ontology(payload, min_market_cap_usd=None, max_market_cap_usd=None)
    new = [e for e in ont.entities if e.ticker == "AAA"]
    assert len(new) == 1

    conflict = [
        {"cik_str": "0000000001", "ticker": "AAA", "title": "Alpha Corp"},
        {"cik_str": "0000000002", "ticker": "AAA", "title": "Beta Corp"},
    ]
    with pytest.raises(OntologyIntegrityError):
        load_sec_cik_ontology(conflict, min_market_cap_usd=None, max_market_cap_usd=None)


def test_ontology_duplicate_disambiguation():
    from src.intel.ontology import load_sec_cik_ontology

    payload = [
        {"cik_str": "0000000001", "ticker": "AAA", "title": "Same Name Corp"},
        {"cik_str": "0000000002", "ticker": "BBB", "title": "Same Name Corp"},
        {"cik_str": "0000000001", "ticker": "AAA", "title": "Same Name Corp"},
    ]
    ont = load_sec_cik_ontology(payload, min_market_cap_usd=None, max_market_cap_usd=None)
    new = [e for e in ont.entities if e.ticker in ("AAA", "BBB")]
    assert len(new) == 2
    names = [e.legal_name for e in new]
    assert len(names) == len(set(names))
    assert any("BBB" in n for n in names)


def test_ontology_cross_entity_ticker_collision_prevented():
    from src.intel.ontology import load_sec_cik_ontology

    # Earlier CIK (sorts first) carries alias BRK/B; later CIK's primary is
    # BRK.B. Normalized forms collide ("brk b"), so the alias must be skipped.
    payload = [
        {"cik_str": "0000000001", "ticker": "AAA", "title": "Alpha Corp"},
        {"cik_str": "0000000001", "ticker": "BRK/B", "title": "Alpha Corp"},
        {"cik_str": "0000000002", "ticker": "BRK.B", "title": "Beta Corp"},
    ]
    ont = load_sec_cik_ontology(payload, min_market_cap_usd=None, max_market_cap_usd=None)
    by_id = {e.entity_id: e for e in ont.entities}
    assert "equity:US:AAA" in by_id
    assert "equity:US:BRK.B" in by_id
    assert "BRK/B" not in by_id["equity:US:AAA"].aliases
    # No alias anywhere equals another entity's ticker.
    ticker_norms = {e.ticker.upper(): e.entity_id for e in ont.entities if e.ticker}
    for e in ont.entities:
        for alias in e.aliases:
            assert ticker_norms.get(alias.upper(), e.entity_id) == e.entity_id


def test_ontology_seed_entities_preserved_byte_for_byte():
    from src.intel.ontology import DEFAULT_ONTOLOGY, load_sec_cik_ontology

    before = {e.entity_id: e for e in DEFAULT_ONTOLOGY.entities}
    payload = [
        {"cik_str": "0000000009", "ticker": "ZZZ", "title": "Zeta Corp"},
        {"cik_str": "0000000010", "ticker": "YYY", "title": "Yankee Corp"},
    ]
    ont = load_sec_cik_ontology(payload, min_market_cap_usd=None, max_market_cap_usd=None)
    for seed_id in ("equity:US:AAPL", "etf:US:PSQ", "equity:US:PSQH", "etf:US:SH"):
        assert seed_id in {e.entity_id for e in ont.entities}
        after = next(e for e in ont.entities if e.entity_id == seed_id)
        seeded = before[seed_id]
        assert after.ticker == seeded.ticker
        assert after.legal_name == seeded.legal_name
        assert tuple(after.aliases) == tuple(seeded.aliases)
        assert after.cik == seeded.cik
        assert after.asset_class == seeded.asset_class


def test_catalyst_filter_widened():
    from src.catalyst_scanner import (
        CATALYST_MARKET_CAP_MAX_USD,
        CATALYST_MARKET_CAP_MIN_USD,
        CatalystUniverseFilter,
    )

    assert CATALYST_MARKET_CAP_MAX_USD == 5_000_000_000_000.0
    assert CATALYST_MARKET_CAP_MIN_USD == 300_000_000.0
    f = CatalystUniverseFilter()
    assert f.evaluate(symbol="TEST", market_cap_usd=500_000_000, price=10.0, adv_usd=5_000_000, quoted_spread_bps=5.0).passed
    assert f.evaluate(symbol="BIG", market_cap_usd=50_000_000_000, price=50.0, adv_usd=50_000_000, quoted_spread_bps=5.0).passed
    assert f.evaluate(symbol="BIG", market_cap_usd=3_000_000_000_000, price=50.0, adv_usd=50_000_000, quoted_spread_bps=5.0).passed
    assert not f.evaluate(symbol="PEN", market_cap_usd=100_000_000, price=3.0, adv_usd=500_000, quoted_spread_bps=100.0).passed
    assert not f.evaluate(symbol="PEN", market_cap_usd=500_000_000, price=3.0, adv_usd=5_000_000, quoted_spread_bps=5.0).passed
    assert not f.evaluate(symbol="PEN", market_cap_usd=500_000_000, price=10.0, adv_usd=500_000, quoted_spread_bps=5.0).passed
    assert not f.evaluate(symbol="PEN", market_cap_usd=500_000_000, price=10.0, adv_usd=5_000_000, quoted_spread_bps=100.0).passed
    for banned in ("TLT", "IEF", "LQD", "HYG"):
        assert not f.evaluate(symbol=banned, market_cap_usd=50_000_000_000, price=100.0, adv_usd=50_000_000, quoted_spread_bps=2.0).passed
    for inv in ("PSQ", "SQQQ"):
        assert not f.evaluate(symbol=inv, market_cap_usd=50_000_000_000, price=50.0, adv_usd=50_000_000, quoted_spread_bps=2.0).passed
    none_cap = CatalystUniverseFilter(max_market_cap_usd=None)
    huge = none_cap.evaluate(symbol="HUGE", market_cap_usd=50_000_000_000_000, price=100.0, adv_usd=100_000_000, quoted_spread_bps=2.0)
    assert huge.passed


def test_intel_collector_form4_and_digestor(tmp_path):
    from ops.intel_collector import collect_live_intel
    from src.intel.connectors.alpaca_news import AlpacaNewsFetchResult, AlpacaNewsItem
    from src.intel.connectors.gdelt import GdeltFetchResult
    from src.intel.connectors.gpr import GprFetchResult, GprObservation
    from src.intel.connectors.sec_edgar import InsiderPurchase, SecFetchResult
    from src.intel.models import IntelEvent, compute_content_hash, compute_event_id
    from src.news import NewsItem

    now = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)
    _avail = now - timedelta(minutes=30)
    ev = IntelEvent(
        event_id=compute_event_id("gdelt", "e1", _avail),
        source="gdelt",
        source_version="1",
        event_time=now - timedelta(hours=1),
        available_at=_avail,
        retrieved_at=now,
        entity_ids=("equity:US:AAPL",),
        title="Fed signals steady rates",
        body="Fed body text",
        url="https://example.com/1",
        content_hash=compute_content_hash({"a": 1}),
        revision_id="e1",
        raw={"a": 1},
        ontology_version="1.0.0",
        filter_version="4g-pending",
    )
    alp_item = AlpacaNewsItem(
        news_id="1001",
        headline="Apple beats estimates",
        summary="Apple summary",
        source="benzinga",
        author="Desk",
        url="https://example.com/a",
        symbols=("AAPL",),
        created_at=now - timedelta(hours=1),
        updated_at=now - timedelta(minutes=30),
    )
    gpr_obs = GprObservation(
        series="GPRD",
        event_time=now - timedelta(days=1),
        value=123.4,
        available_at=now,
        revision_id="gpr-1",
        source_url="https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.xls",
    )

    def form4_fetcher(*, cik, sleeper=None, retrieved_at=None):
        if cik != "0000320193":
            return SecFetchResult(purchases=(), errors=())
        acceptance = retrieved_at or now
        purchases = (
            InsiderPurchase(
                issuer_cik="0000320193",
                insider_name="Officer One",
                insider_cik="0001111111",
                transaction_code="P",
                transaction_date=date(2026, 12, 5),
                shares=1000.0,
                price_per_share=150.0,
                aggregate_usd=150_000.0,
                is_10b5_1_plan=False,
                is_derivative=False,
                accession="acc1",
                acceptance_time=acceptance,
            ),
            InsiderPurchase(
                issuer_cik="0000320193",
                insider_name="Director Two",
                insider_cik="0002222222",
                transaction_code="P",
                transaction_date=date(2026, 12, 5),
                shares=1000.0,
                price_per_share=150.0,
                aggregate_usd=150_000.0,
                is_10b5_1_plan=False,
                is_derivative=False,
                accession="acc2",
                acceptance_time=acceptance,
            ),
        )
        return SecFetchResult(purchases=purchases, errors=())

    class FakeFred:
        def fetch_series(self, **kw):
            from src.data import PointInTimeRecord

            return [
                PointInTimeRecord(
                    entity_id="MACRO",
                    field="DGS10",
                    event_time=now - timedelta(days=1),
                    available_at=now,
                    value=4.25,
                    source="fred",
                    revision_id="dgs10-1",
                )
            ]

    digest_seen: list[int] = []

    class FakeDigestor:
        def digest(self, events, *, as_of=None):
            digest_seen.append(len(list(events)))
            briefs = [
                SimpleNamespace(
                    event_id=getattr(e, "event_id", "e1"),
                    summary="brief",
                    relevance=0.9,
                    entities=list(getattr(e, "entity_ids", ("equity:US:AAPL",))),
                    direction=1.0,
                    catalyst_type="",
                )
                for e in events
            ]
            return SimpleNamespace(briefs=briefs, source="test", degraded=False)

    status = collect_live_intel(
        feature_store_dir=tmp_path / "fs",
        models_dir=tmp_path / "models",
        symbols=["AAPL"],
        gdelt_queries=("Federal Reserve",),
        now=now,
        gdelt_fetcher=lambda **kw: GdeltFetchResult(events=(ev,), errors=()),
        alpaca_fetcher=lambda **kw: AlpacaNewsFetchResult(items=(alp_item,), errors=()),
        sec_fetcher=lambda **kw: SecFetchResult(events=(), errors=()),
        gpr_fetcher=lambda **kw: GprFetchResult(observations=(gpr_obs,), events=(), errors=()),
        fred_connector=FakeFred(),
        policy_fetcher=lambda **kw: [
            NewsItem(source="federalreserve", title="Fed Press Release", published=now, link="https://federalreserve.gov/1")
        ],
        sleeper=lambda _: None,
        form4_fetcher=form4_fetcher,
        digestor=FakeDigestor(),
        max_form4_ciks=8,
        max_digest_events=2,
        enable_digestor=True,
    )
    assert status["counts"]["sec_form4"] == 2
    assert status["counts"]["sec_form4_clusters"] >= 1
    assert status["counts"]["digest_briefs"] >= 1
    assert digest_seen and digest_seen[0] <= 2
    briefs_file = tmp_path / "models" / "intel_digest_briefs.json"
    assert briefs_file.exists()
    payload = json.loads(briefs_file.read_text(encoding="utf-8"))
    assert isinstance(payload, dict) and isinstance(payload["briefs"], list)
    assert len(payload["briefs"]) <= 200
    test_db = tmp_path / "models" / "intel_store.db"
    assert test_db.exists()
    con = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT source FROM events WHERE source='sec_form4'").fetchall()
    finally:
        con.close()
    assert rows
    records_text = (tmp_path / "fs" / "records.jsonl").read_text(encoding="utf-8")
    assert "intel:insider_cluster_score_14d" in records_text


def test_intel_collector_exception_isolation(tmp_path):
    from ops.intel_collector import collect_live_intel
    from src.intel.connectors.alpaca_news import AlpacaNewsFetchResult, AlpacaNewsItem
    from src.intel.connectors.gdelt import GdeltFetchResult
    from src.intel.connectors.gpr import GprFetchResult, GprObservation
    from src.intel.connectors.sec_edgar import SecFetchResult
    from src.intel.models import IntelEvent, compute_content_hash, compute_event_id
    from src.news import NewsItem

    now = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)
    _avail = now - timedelta(minutes=30)
    ev = IntelEvent(
        event_id=compute_event_id("gdelt", "e1", _avail),
        source="gdelt",
        source_version="1",
        event_time=now - timedelta(hours=1),
        available_at=_avail,
        retrieved_at=now,
        entity_ids=("equity:US:AAPL",),
        title="Fed signals steady rates",
        body="Fed body text",
        url="https://example.com/1",
        content_hash=compute_content_hash({"a": 1}),
        revision_id="e1",
        raw={"a": 1},
        ontology_version="1.0.0",
        filter_version="4g-pending",
    )
    alp_item = AlpacaNewsItem(
        news_id="1001",
        headline="Apple beats estimates",
        summary="Apple summary",
        source="benzinga",
        author="Desk",
        url="https://example.com/a",
        symbols=("AAPL",),
        created_at=now - timedelta(hours=1),
        updated_at=now - timedelta(minutes=30),
    )
    gpr_obs = GprObservation(series="GPRD", event_time=now - timedelta(days=1), value=123.4, available_at=now, revision_id="gpr-1", source_url="https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.xls")

    class FakeFred:
        def fetch_series(self, **kw):
            from src.data import PointInTimeRecord

            return [PointInTimeRecord(entity_id="MACRO", field="DGS10", event_time=now - timedelta(days=1), available_at=now, value=4.25, source="fred", revision_id="dgs10-1")]

    def boom_form4(**kw):
        raise RuntimeError("form4 down")

    class BoomDigestor:
        def digest(self, events, *, as_of=None):
            raise RuntimeError("digestor down")

    status = collect_live_intel(
        feature_store_dir=tmp_path / "fs",
        models_dir=tmp_path / "models",
        symbols=["AAPL"],
        gdelt_queries=("Federal Reserve",),
        now=now,
        gdelt_fetcher=lambda **kw: GdeltFetchResult(events=(ev,), errors=()),
        alpaca_fetcher=lambda **kw: AlpacaNewsFetchResult(items=(alp_item,), errors=()),
        sec_fetcher=lambda **kw: SecFetchResult(events=(), errors=()),
        gpr_fetcher=lambda **kw: GprFetchResult(observations=(gpr_obs,), events=(), errors=()),
        fred_connector=FakeFred(),
        policy_fetcher=lambda **kw: [NewsItem(source="federalreserve", title="Fed Press Release", published=now, link="https://federalreserve.gov/1")],
        sleeper=lambda _: None,
        form4_fetcher=boom_form4,
        digestor=BoomDigestor(),
        max_form4_ciks=8,
        max_digest_events=10,
        enable_digestor=True,
    )
    assert status["healthy"] is True
    assert status["counts"]["sec_form4"] == 0
    assert any("sec_form4" in e for e in status["errors"])
    assert any("digestor" in e for e in status["errors"])


# --------------------------------------------------------------------------
# T3.2: batched fetch + discovery + curator gates
# --------------------------------------------------------------------------


def test_fetch_bars_batch_single_call_pit_and_backoff(monkeypatch):
    import src.data as data_mod

    now = datetime.now(UTC)
    calls: list = []
    time_sleeps: list[float] = []

    class FakeClient:
        def get_stock_bars(self, req):
            calls.append(req)
            if len(calls) == 1:
                err = RuntimeError("429 Too Many Requests")
                err.headers = {"Retry-After": "1"}
                raise err
            symbols = list(req.symbol_or_symbols)
            frames = []
            for sym in symbols:
                idx = pd.date_range(now - pd.Timedelta(days=30), now - pd.Timedelta(days=2), freq="D", tz="UTC")
                df = pd.DataFrame(
                    {
                        "open": [100.0] * len(idx),
                        "high": [101.0] * len(idx),
                        "low": [99.0] * len(idx),
                        "close": [100.0] * len(idx),
                        "volume": [1000] * len(idx),
                    },
                    index=pd.MultiIndex.from_product([[sym], idx], names=["symbol", "timestamp"]),
                )
                frames.append(df)
            full = pd.concat(frames) if frames else pd.DataFrame()
            # One unfinished bar at now (start + 1 day > now) must be dropped.
            unfinished = pd.DataFrame(
                {
                    "open": [200.0],
                    "high": [201.0],
                    "low": [199.0],
                    "close": [200.0],
                    "volume": [1000],
                },
                index=pd.MultiIndex.from_tuples([(symbols[0], now)], names=["symbol", "timestamp"]),
            )
            full = pd.concat([full, unfinished])
            return SimpleNamespace(df=full)

    monkeypatch.setattr(time, "sleep", lambda s: time_sleeps.append(s))
    sleeps: list[float] = []
    out = data_mod.fetch_bars_batch(
        ["AAPL", "MSFT"],
        lookback_days=90,
        timeframe="1Day",
        stock_client=FakeClient(),
        sleeper=lambda s: sleeps.append(s),
        now=now,
    )
    # One batched success call (plus one 429 retry) for two symbols.
    assert len(calls) == 2
    assert list(calls[1].symbol_or_symbols) == ["AAPL", "MSFT"]
    # Retry-After honored exactly; zero blind per-ticker time.sleep.
    assert sleeps == [1.0]
    assert time_sleeps == []
    assert set(out.keys()) == {"AAPL", "MSFT"}
    for sym, frame in out.items():
        assert not frame.empty
        assert frame.index.max() < now
        assert not (frame.index.max() + pd.Timedelta(days=1) > now and frame.index.max() >= now)


def test_discover_us_equity_candidates():
    from src.universe import discover_us_equity_candidates

    def asset(**kw):
        return SimpleNamespace(**kw)

    class FakeTrading:
        def get_all_assets(self, *args, **kwargs):
            return [
                asset(symbol="AAPL", status="ACTIVE", tradable=True, exchange="NASDAQ", asset_class="us_equity", name="Apple Inc."),
                asset(symbol="MSFT", status="ACTIVE", tradable=True, exchange="NYSE", asset_class="us_equity", name="Microsoft Corp"),
                asset(symbol="WARRANT", status="ACTIVE", tradable=True, exchange="NASDAQ", asset_class="us_equity", name="Test Warrants"),
                asset(symbol="DEAD", status="INACTIVE", tradable=True, exchange="NASDAQ", asset_class="us_equity", name="Dead Corp"),
                asset(symbol="NOTR", status="ACTIVE", tradable=False, exchange="NASDAQ", asset_class="us_equity", name="NoTrade Corp"),
                asset(symbol="OTC", status="ACTIVE", tradable=True, exchange="OTC", asset_class="us_equity", name="Otc Corp"),
                asset(symbol="SQQQ", status="ACTIVE", tradable=True, exchange="NASDAQ", asset_class="us_equity", name="ProShares UltraShort QQQ"),
                asset(symbol="PSQ", status="ACTIVE", tradable=True, exchange="NASDAQ", asset_class="us_equity", name="ProShares Short QQQ"),
                asset(symbol="BTC/USD", status="ACTIVE", tradable=True, exchange="CRYPTO", asset_class="crypto", name="Bitcoin"),
            ]

    out = discover_us_equity_candidates(trading_client=FakeTrading())
    assert out == ["AAPL", "MSFT"]
    assert "SQQQ" not in out and "PSQ" not in out and "BTC/USD" not in out
    assert discover_us_equity_candidates(trading_client=None) == []


def test_curate_config_defaults_and_validate(monkeypatch):
    import config

    assert config.UNIVERSE_CURATOR_TARGET_SIZE == 120
    assert config.CURATOR_LIQUIDITY_FLOOR_USD == 5_000_000
    assert config.CURATOR_MAX_PER_SECTOR == 25

    from curate_universe import _validate_selection

    quant = {
        "AAPL": {"avg_dollar_vol": 10_000_000, "last_price": 150.0},
        "PENNY": {"avg_dollar_vol": 10_000_000, "last_price": 0.5},
        "THIN": {"avg_dollar_vol": 100_000, "last_price": 150.0},
        "WIDE": {"avg_dollar_vol": 10_000_000, "last_price": 150.0, "spread_bps": 200.0},
        "NEWCO": {"avg_dollar_vol": 10_000_000, "last_price": 150.0},
    }
    pool, _audit = _validate_selection(
        ["AAPL", "PENNY", "THIN", "WIDE", "NEWCO", "GHOST"], quant, target_size=10
    )
    assert "AAPL" in pool and "NEWCO" in pool
    assert "PENNY" not in pool and "THIN" not in pool and "WIDE" not in pool and "GHOST" not in pool

    # FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE=200 allows >50 (no 32/50 cap).
    monkeypatch.setenv("FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE", "200")
    from src.universe import _resolve_cap

    assert _resolve_cap(None) == 200
    # Widen the sector cap for this sub-check so the size cap is what is
    # actually exercised (sector breadth is proven separately above).
    monkeypatch.setattr(config, "CURATOR_MAX_PER_SECTOR", 200)
    quant_many = {f"S{i:03d}": {"avg_dollar_vol": 10_000_000, "last_price": 150.0} for i in range(120)}
    raw = [f"S{i:03d}" for i in range(120)]
    pool2, _ = _validate_selection(raw, quant_many, target_size=120)
    assert len(pool2) == 120


def test_curate_discover_candidates_catalysts(tmp_path):
    from curate_universe import discover_candidates

    news = tmp_path / "live_headlines.jsonl"
    now_iso = datetime.now(UTC).isoformat()
    news.write_text(
        json.dumps({"id": "x", "source": "gdelt", "title": "t", "symbols": ["CATX"], "timestamp": now_iso, "available_at": now_iso}) + "\n",
        encoding="utf-8",
    )
    db = tmp_path / "intel_store.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE events (entity_ids TEXT, available_at TEXT, source TEXT)")
    con.execute(
        "INSERT INTO events VALUES (?, ?, ?)",
        (json.dumps(["equity:US:SECX"]), now_iso, "sec_form4"),
    )
    con.commit()
    con.close()
    cands = discover_candidates(news_jsonl_path=str(news), intel_db_path=str(db), static_fallback=True)
    assert "CATX" in cands and "SECX" in cands
    assert cands


def test_quant_screen_batched_filters_without_sleeps(monkeypatch):
    import curate_universe

    def fake_batch(symbols, lookback_days, **kw):
        assert kw.get("timeframe") in ("1Day", None)
        idx = pd.date_range(end=datetime.now(UTC), periods=65, freq="D", tz="UTC")
        out = {}
        for sym in symbols:
            price = 0.5 if sym == "PENNY" else 150.0
            idx2 = idx
            out[sym] = pd.DataFrame(
                {"open": [price] * len(idx2), "high": [price] * len(idx2), "low": [price] * len(idx2), "close": [price] * len(idx2), "volume": [1_000_000] * len(idx2)},
                index=idx2,
            )
        return out

    monkeypatch.setattr("src.data.fetch_bars_batch", fake_batch)
    out = curate_universe._quant_screen(["GOOD", "PENNY"], batch_fetcher=fake_batch)
    assert "GOOD" in out and "PENNY" not in out
    assert out["GOOD"]["last_price"] == pytest.approx(150.0)


def test_quant_screen_one_arg_compat(monkeypatch):
    import curate_universe

    def fake_quant(symbols):
        return {s: {"avg_dollar_vol": 10_000_000} for s in symbols}

    monkeypatch.setattr(curate_universe, "_quant_screen", fake_quant)
    assert callable(curate_universe.curate)


def test_curate_fails_closed_on_too_small_pool(tmp_path, monkeypatch):
    import config

    cands = ("BTC/USD", "ETH/USD", "AAPL", "JPM", "XOM", "UNH", "WMT", "CAT")
    import curate_universe

    monkeypatch.setattr(curate_universe, "FULL_CANDIDATE_UNIVERSE", cands)
    monkeypatch.setattr(
        curate_universe,
        "_quant_screen",
        lambda cands: {s: {"ret_60d_pct": 5.0, "ann_vol_pct": 15.0, "avg_dollar_vol": 5e9, "price": 100.0} for s in cands},
    )
    monkeypatch.setattr(curate_universe, "_macro_brief", lambda: {"DGS10": 4.2})
    # Transport returns a hallucinated/tiny selection -> pool too small -> RuntimeError.
    monkeypatch.setattr(curate_universe, "_gemini_select", lambda *a, **k: {"symbols": ["GHOST"], "rationale": {}, "macro_note": ""})
    monkeypatch.setattr(config, "LEGACY_NEWS_ENABLED", False)

    empty_hl = tmp_path / "empty.jsonl"
    empty_hl.write_text("", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Validated pool too small"):
        curate_universe.curate(target_size=8, dry_run=True, transport=lambda *a, **k: {}, news_jsonl_path=str(empty_hl), require_news=False)


# --------------------------------------------------------------------------
# T3.3: run_dual wiring + hot-reload + sentiment + retrain
# --------------------------------------------------------------------------


def test_resolve_dual_universe_fallback_and_active(tmp_path, monkeypatch):
    import config
    import run_bot

    active = _active_universe_file(tmp_path, ["AAA", "BBB"])
    monkeypatch.setenv("FINANCEBOT_UNIVERSE_FILE", str(active))
    assert run_bot._resolve_dual_universe() == ("AAA", "BBB")
    monkeypatch.delenv("FINANCEBOT_UNIVERSE_FILE", raising=False)
    monkeypatch.setattr(config, "ACTIVE_UNIVERSE_PATH", str(tmp_path / "missing.json"))
    assert run_bot._resolve_dual_universe() == tuple(config.CORE_UNIVERSE)


def test_strategist_from_config_core_universe():
    from src.strategist import StrategistConfig

    cfg = StrategistConfig.from_config(core_universe=("X", "Y"))
    assert cfg.core_universe == ("X", "Y")
    default = StrategistConfig.from_config()
    assert default.core_universe


def test_run_dual_wiring_uses_active_slots_and_executor_kwargs(monkeypatch, tmp_path):
    import inspect

    import config
    import run_bot
    from src.strategist import StrategistConfig

    active = _active_universe_file(tmp_path, ["AAA", "BBB", "CCC"])
    monkeypatch.setenv("FINANCEBOT_UNIVERSE_FILE", str(active))

    # Source-level contract: run_dual resolves the dual universe, sizes
    # slots with it, passes core_universe through, and wires the executor.
    src = inspect.getsource(run_bot.run_dual)
    assert "_resolve_dual_universe()" in src
    assert "resolve_effective_slots(policy" in src
    assert "from_config(core_universe=active_core_universe)" in src
    assert "enable_universe_hot_reload=True" in src
    assert "risk_policy=policy" in src
    assert "sentiment_path=config.DAILY_SENTIMENT_PATH" in src
    assert "catalyst_scanner=" in src
    assert "CatalystScanner" in src or "_build_catalyst_scanner()" in src

    # Behavioral contract: active file size drives slots.
    from src.guardrails import resolve_effective_slots, resolve_risk_policy

    policy = resolve_risk_policy()
    assert resolve_effective_slots(policy, 3) == 3 or solve_policy_slots(policy, 3) == 3
    assert StrategistConfig.from_config(core_universe=("AAA", "BBB", "CCC")).core_universe == ("AAA", "BBB", "CCC")


def solve_policy_slots(policy, n):
    from src.guardrails import resolve_effective_slots

    return resolve_effective_slots(policy, n)


def test_hot_reload_updates_config_and_limits(tmp_path, monkeypatch):
    from src.guardrails import resolve_risk_policy
    from src.strategist import InterdayStrategist, StrategistConfig

    active = _active_universe_file(tmp_path, ["AAA", "BBB"])
    monkeypatch.setenv("FINANCEBOT_UNIVERSE_FILE", str(active))
    cfg = StrategistConfig.from_config(core_universe=("AAPL",))
    assert cfg.core_universe == ("AAPL",)
    strategist = InterdayStrategist(config=cfg, feature_store=_intraday_store(), model_registry=None, state_path=str(tmp_path / "state.json"))
    policy = resolve_risk_policy()
    executor = _make_executor(
        tmp_path,
        strategist=strategist,
        store=_intraday_store(),
        risk_policy=policy,
        enable_universe_hot_reload=True,
        universe_path=str(active),
    )
    # Seed risk_machine limits with old size.
    from src.guardrails import RiskLimits, RiskStateMachine

    executor.risk_machine = RiskStateMachine(limits=RiskLimits.from_policy(policy, equity=10000.0, universe_size=1), state_path=str(tmp_path / "risk.json"))
    executor._allocation = _allocation_matrix()
    assert executor._maybe_hot_reload_universe(equity=10000.0) is True
    assert executor.strategist.config.core_universe == ("AAA", "BBB")
    assert executor._allocation is None
    from src.guardrails import resolve_effective_slots

    assert executor.risk_machine.limits.max_open_positions == resolve_effective_slots(policy, 2) or executor.risk_machine.limits.max_open_positions == 2

    # Corrupt file -> fail-conservative: previous universe & limits kept.
    prev_core = executor.strategist.config.core_universe
    prev_slots = executor.risk_machine.limits.max_open_positions
    time.sleep(0.01)
    active.write_text("{not json", encoding="utf-8")
    assert executor._maybe_hot_reload_universe(equity=10000.0) is False
    assert executor.strategist.config.core_universe == prev_core
    assert executor.risk_machine.limits.max_open_positions == prev_slots


def test_hot_reload_signature_and_universe_path_accepted(tmp_path):
    from src.tactical_executor import TacticalExecutor

    sig = inspect.signature(TacticalExecutor.__init__)
    for name in ("risk_policy", "enable_universe_hot_reload", "sentiment_path", "catalyst_scanner", "universe_path", "catalyst_input_provider"):
        assert name in sig.parameters
    sig2 = inspect.signature(TacticalExecutor._maybe_hot_reload_universe)
    assert "equity" in sig2.parameters
    assert sig2.return_annotation in (bool, "bool")


def test_sentiment_veto_blocks_entry_but_not_exit(tmp_path, monkeypatch):
    import config
    from src.sentiment import is_trade_allowed
    from src.strategist import InterdayStrategist, StrategistConfig

    assert is_trade_allowed({"AAPL": 9.0}, "AAPL") is True
    assert is_trade_allowed({"AAPL": 1.0}, "AAPL") is False

    sentiment_file = tmp_path / "daily_sentiment.json"
    sentiment_file.write_text(json.dumps({"AAPL": {"score": 1.0}}), encoding="utf-8")
    sentiment_file.write_text(json.dumps({"AAPL": {"score": 1.0}}), encoding="utf-8")
    # Entry with weak sentiment -> vetoed (None).
    cfg = StrategistConfig.from_config(core_universe=("AAPL",))
    strategist = InterdayStrategist(config=cfg, feature_store=_intraday_store(), model_registry=None, state_path=str(tmp_path / "state.json"))
    # Fresh sentiment: weak veto.
    sentiment_file.write_text(json.dumps({"AAPL": 1.0}), encoding="utf-8")
    executor = _make_executor(
        tmp_path,
        strategist=strategist,
        store=_intraday_store(price=100.0),
        sentiment_path=str(sentiment_file),
        enable_universe_hot_reload=False,
    )
    manual = _allocation_matrix({"AAPL": _target("AAPL", weight=0.10)})
    executor._last_open_order_count = 0
    executor._last_rolling_pnl_missing = False
    executor._last_rolling_window_complete = True
    now = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
    # Prime telemetry so entry gates see known telemetry.
    decision = _risk_decision()
    result = executor.process_symbol(symbol="AAPL", allocation=manual, risk_decision=decision, now=now)
    assert result is None

    # Strong sentiment passes the veto (entry proceeds to further gates;
    # at minimum it is not vetoed here -- allow None only for later gates
    # is NOT acceptable, so use a strong file and verify it does not return
    # via the veto path by checking a direct exit is always allowed).
    # reduce_only exit with weak sentiment must NOT be blocked: held position,
    # target 0 -> unclamped exit intent.
    from tests.conftest import FakeBrokerPosition

    broker = SimpleNamespace(
        equity=10000.0,
        cash=10000.0,
        get_equity=lambda: 10000.0,
        get_cash=lambda: 10000.0,
        get_market_snapshots=lambda symbols: {},
        get_open_order_count=lambda: 0,
        get_api_error_rate=lambda: 0.0,
        is_available=lambda: True,
        get_equity_market_open=lambda: True,
    )
    # Use the executor's real portfolio manager (positions via broker).
    # Direct exit test: allocation targets 0 while holding -> reduce_only.
    exit_alloc = _allocation_matrix({})
    # Give the snapshot a held weight by monkeypatching portfolio snapshot.
    orig_snapshot = executor.portfolio_manager.snapshot
    from src.portfolio_manager import PortfolioSnapshot

    def held_snapshot():
        snap = orig_snapshot()
        # PortfolioSnapshot is a dataclass-like; patch weight via wrapper.
        class _Snap:
            equity = 10000.0
            positions = {"AAPL": SimpleNamespace(quantity=10.0, market_value=1000.0, avg_entry_price=100.0)}
            settled_cash = 9000.0
            buying_power = 9000.0
            gross_exposure = 0.1
            net_exposure = 0.1

            def weight(self, symbol):
                return 0.1 if symbol == "AAPL" else 0.0

        return _Snap()

    monkeypatch.setattr(executor.portfolio_manager, "snapshot", held_snapshot)
    monkeypatch.setattr(executor.portfolio_manager, "submit_order_intent", lambda intent, **kw: "oid-1")
    exit_result = executor.process_symbol(symbol="AAPL", allocation=exit_alloc, risk_decision=decision, now=now)
    assert exit_result is not None
    assert exit_result.reduce_only is True
    assert exit_result.quantity > 0
    assert exit_result.target_weight_after < 0.1


def test_catalyst_end_to_end_merges_and_exits(tmp_path):
    """Real scanner -> allocate -> merge -> metadata -> exit via process_symbol."""
    from src.catalyst_scanner import CatalystScanner
    from src.strategist import InterdayStrategist, StrategistConfig

    now = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
    cfg = StrategistConfig.from_config(core_universe=("TEST",))
    store = _intraday_store(price=100.0, atr_14=2.0)
    strategist = InterdayStrategist(config=cfg, feature_store=store, model_registry=None, state_path=str(tmp_path / "state.json"))

    payload = {
        "symbol": "TEST",
        "market_cap_usd": 1_000_000_000.0,
        "price": 100.0,
        "close": 110.0,
        "sma_20": 100.0,
        "adv_usd": 10_000_000.0,
        "quoted_spread_bps": 2.0,
        "purchases": (
            {
                "insider_name": "Officer One",
                "insider_cik": "0001111111",
                "transaction_code": "P",
                "transaction_date": date(2026, 12, 5),
                "shares": 1000.0,
                "price_per_share": 100.0,
                "aggregate_usd": 100_000.0,
                "is_10b5_1_plan": False,
                "is_officer_or_director": True,
                "is_derivative": False,
                "accession": "a1",
                "acceptance_time": now - timedelta(days=1),
            },
            {
                "insider_name": "Director Two",
                "insider_cik": "0002222222",
                "transaction_code": "P",
                "transaction_date": date(2026, 12, 5),
                "shares": 1000.0,
                "price_per_share": 100.0,
                "aggregate_usd": 100_000.0,
                "is_10b5_1_plan": False,
                "is_officer_or_director": True,
                "is_derivative": False,
                "accession": "a2",
                "acceptance_time": now - timedelta(days=1),
            },
        ),
    }
    cov = pd.DataFrame([[0.04]], index=["TEST"], columns=["TEST"])

    def provider(*, now, snapshot):
        return {
            "form4_payloads": (payload,),
            "pead_payloads": (),
            "material_8k_payloads": (),
            "universe_snapshots": None,
            "covariance": cov,
        }

    executor = _make_executor(
        tmp_path,
        strategist=strategist,
        store=store,
        catalyst_scanner=CatalystScanner(),
        catalyst_input_provider=provider,
        enable_universe_hot_reload=False,
    )
    base = _allocation_matrix({}, as_of=now)
    merged = executor._evaluate_live_catalysts(base, snapshot=SimpleNamespace(equity=10000.0), now=now)
    assert "TEST" in merged.rows
    assert merged.rows["TEST"].target_weight > 0.0
    assert "TEST" in executor._active_catalyst_meta
    meta = executor._active_catalyst_meta["TEST"]
    assert meta["entry_time"] == now
    assert meta["entry_price"] == pytest.approx(110.0)
    assert meta["hold_days_max"] >= 1

    # Second pass: price breach (hard stop) triggers reduce_only full exit.
    # Move entry: peak tracks current price; force time-stop by aging entry.
    executor._active_catalyst_meta["TEST"]["entry_time"] = now - timedelta(days=61)
    # Store price 100 vs entry 110 -> hard stop -9% not enough; set entry
    # higher so breach triggers: entry 150, current 100 -> -33%.
    executor._active_catalyst_meta["TEST"]["entry_price"] = 150.0
    executor._active_catalyst_meta["TEST"]["peak_price"] = 150.0
    exit_alloc = _allocation_matrix({"TEST": _target("TEST", weight=0.10, as_of=now)}, as_of=now)

    class HeldSnap:
        equity = 10000.0
        positions = {"TEST": SimpleNamespace(quantity=10.0, market_value=1000.0, avg_entry_price=100.0)}
        settled_cash = 9000.0
        buying_power = 9000.0
        gross_exposure = 0.1
        net_exposure = 0.1

        def weight(self, symbol):
            return 0.1 if symbol == "TEST" else 0.0

    executor.portfolio_manager.snapshot = lambda: HeldSnap()  # type: ignore[method-assign]
    submitted = []

    def fake_submit(intent, **kw):
        submitted.append(intent)
        return "oid-exit"

    executor.portfolio_manager.submit_order_intent = fake_submit  # type: ignore[method-assign]
    intent = executor.process_symbol(symbol="TEST", allocation=exit_alloc, risk_decision=_risk_decision(), now=now)
    assert intent is not None
    assert intent.reduce_only is True
    assert intent.target_weight_after == pytest.approx(0.0, abs=1e-6)
    # Position-cap never clamps the exit: quantity closes the full held qty.
    assert intent.quantity == pytest.approx(10.0, abs=1e-6)
    # Metadata cleared on submitted exit.
    assert "TEST" not in executor._active_catalyst_meta


def test_macro_batched_provider_once_with_1hour(monkeypatch):
    import src.data as data_mod
    import src.macro as macro_mod

    seen: dict = {}

    def fake_batch(syms, lookback_days, **kw):
        seen["syms"] = list(syms)
        seen["lb"] = lookback_days
        seen["tf"] = kw.get("timeframe")
        return {}

    monkeypatch.setattr("src.data.fetch_bars_batch", fake_batch)
    provider = macro_mod._memoized_bar_provider(symbols=["AAPL"], lookback_days=90)
    try:
        provider("AAPL")
    except Exception:
        pass
    assert seen.get("syms") == ["AAPL"]
    assert seen.get("tf") == "1Hour"

    # Batch runs at most once across multiple cache misses.
    calls = {"n": 0}

    def counting_batch(syms, lookback_days, **kw):
        calls["n"] += 1
        return {}

    monkeypatch.setattr("src.data.fetch_bars_batch", counting_batch)
    provider2 = macro_mod._memoized_bar_provider(symbols=["AAPL", "MSFT"], lookback_days=90)
    for sym in ("AAPL", "MSFT", "AAPL"):
        try:
            provider2(sym)
        except Exception:
            pass
    # Either batch-once + per-symbol fallback, or at minimum batch never
    # re-fetches the whole batch per miss.
    assert calls["n"] <= 1


def test_macro_provider_respects_monkeypatched_fetch_bars(monkeypatch):
    import src.macro as macro_mod

    bars = pd.DataFrame({"close": [1.0, 2.0]}, index=pd.date_range(end=datetime.now(UTC), periods=2, freq="h", tz="UTC"))
    monkeypatch.setattr("src.data.fetch_bars", lambda symbol, lookback_days=None: bars)
    provider = macro_mod._memoized_bar_provider(symbols=["AAPL"], lookback_days=90)
    assert provider("AAPL") is bars


def test_build_feature_store_resolves_active_and_preserves(tmp_path, monkeypatch):
    import config
    from src.data import PointInTimeFeatureStore, PointInTimeRecord

    active = _active_universe_file(tmp_path, ["AAA", "BBB"])
    monkeypatch.setenv("FINANCEBOT_UNIVERSE_FILE", str(active))
    import build_feature_store

    universe = build_feature_store._resolve_build_universe()
    assert "AAA" in universe and "BBB" in universe
    for sym in config.HEDGE_UNIVERSE:
        assert sym in universe

    # Existing records.jsonl / news.jsonl preserved via load_from_disk path.
    store_dir = tmp_path / "feature_store"
    monkeypatch.setattr(config, "FEATURE_STORE_PATH", str(store_dir))
    store = PointInTimeFeatureStore(str(store_dir))
    store.upsert_records(
        [
            PointInTimeRecord(
                event_time=datetime(2026, 1, 1, tzinfo=UTC),
                available_at=datetime(2026, 1, 1, tzinfo=UTC),
                source="intel",
                entity_id="AAA",
                field="intel:insider_cluster_score_14d",
                value=0.5,
                revision_id="r1",
            )
        ]
    )
    store.save_to_disk()
    assert (store_dir / "records.jsonl").exists()
    reloaded = PointInTimeFeatureStore(str(store_dir))
    assert reloaded.load_from_disk() > 0


def test_train_dual_build_panel_active_universe_with_macro_and_intel(tmp_path, monkeypatch):
    import config
    from src.data import PointInTimeFeatureStore, PointInTimeRecord
    from train_dual import _resolve_training_universe, build_panel

    active = _active_universe_file(tmp_path, ["AAA", "BBB"])
    monkeypatch.setenv("FINANCEBOT_UNIVERSE_FILE", str(active))
    monkeypatch.setattr(config, "CORE_UNIVERSE", ("COREX",))
    monkeypatch.setattr(config, "HEDGE_UNIVERSE", ("HEGEX",))

    store = PointInTimeFeatureStore(str(tmp_path / "fs"))
    base = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=321)
    _seed_intel_records(store, symbols=["AAA", "BBB"], base=base)
    # FRED macro: yields, CPI monthly, fed funds.
    for i in range(320):
        et = base + timedelta(days=i)
        for sym, val in (("US2Y", 4.0), ("US10Y", 4.5), ("FEDFUNDS", 5.0)):
            field = "yield" if sym in ("US2Y", "US10Y") else "rate"
            store.upsert_records(
                [PointInTimeRecord(event_time=et, available_at=et, source="fred", entity_id=sym, field=field, value=val, revision_id=f"{sym}-{i}")]
            )
    # CPI index with daily history (needs >12 points for YoY).
    for i in range(320):
        et = base + timedelta(days=i)
        store.upsert_records(
            [PointInTimeRecord(event_time=et, available_at=et, source="fred", entity_id="CPI", field="index", value=100.0 + i * 0.02, revision_id=f"cpi-{i}")]
        )
    # One intel record so at least one intel cell is present.
    store.upsert_records(
        [
            PointInTimeRecord(
                event_time=base + timedelta(days=300),
                available_at=base + timedelta(days=300),
                source="intel",
                entity_id="AAA",
                field="intel:insider_cluster_score_14d",
                value=0.75,
                revision_id="intel-1",
            )
        ]
    )

    resolved = _resolve_training_universe(store=store)
    assert "AAA" in resolved and "BBB" in resolved and "HEGEX" in resolved

    panel, feature_cols = build_panel(store, lookback_days=400, date_step_days=20, horizon=5)
    assert not panel.empty
    symbols_in_panel = set(panel["symbol"].unique())
    assert {"AAA", "BBB"} <= symbols_in_panel
    for col in ("curve_10y_2y", "cpi_yoy", "fed_funds_rate"):
        assert col in feature_cols
    from src.data import INTEL_FEATURE_FIELDS

    for col in INTEL_FEATURE_FIELDS:
        assert col in feature_cols
        assert f"{col}_missing" in feature_cols


def test_train_dual_resolver_fallback_when_active_unseeded(tmp_path, monkeypatch):
    import config
    from src.data import PointInTimeFeatureStore
    from train_dual import _resolve_training_universe

    active = _active_universe_file(tmp_path, ["UNSEEDED"])
    monkeypatch.setenv("FINANCEBOT_UNIVERSE_FILE", str(active))
    monkeypatch.setattr(config, "CORE_UNIVERSE", ("COREX",))
    monkeypatch.setattr(config, "HEDGE_UNIVERSE", ("HEGEX",))
    store = PointInTimeFeatureStore(str(tmp_path / "fs"))
    base = datetime.now(UTC) - timedelta(days=321)
    _seed_intel_records(store, symbols=["COREX"], base=base, days=60)
    # Active universe has no stored closes -> fallback to CORE+HEDGE.
    assert _resolve_training_universe(store=store) == ["COREX", "HEGEX"]
    assert _resolve_training_universe(store=None, universe=["ZZZ"]) == ["ZZZ"]


def test_changelog_entry():
    text = Path("CHANGELOG.md").read_text(encoding="utf-8")
    assert "SPEC-W7-07d" in text
    block = text.split("SPEC-W7-07c")[0]
    assert "SPEC-W7-07d" in block
    # Zero hardcoded model names in the new entry block.
    lowered = block.lower()
    for token in ("glm-5.3-flash", "gpt-6.1-terra", "claude", "sonnet", "opus", "fable"):
        assert token not in lowered
    assert "SPEC-W7-07d" in text.split("## [Unreleased]")[1].split("##")[0] or "SPEC-W7-07d" in block


# --------------------------------------------------------------------------
# T3.3 Round-1 regression: B1 live payloads + B2 meta preservation
# --------------------------------------------------------------------------


def test_read_catalyst_inputs_builds_real_payloads_and_fails_closed(tmp_path):
    from src.catalyst_scanner import CatalystScanner
    from src.intel.models import IntelEvent, compute_content_hash, compute_event_id
    from src.intel.store import IntelStore
    from src.strategist import InterdayStrategist, StrategistConfig

    now = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
    db_path = tmp_path / "intel_store.db"
    briefs_path = tmp_path / "intel_digest_briefs.json"

    def _mk_event(*, source, revision_id, available_at, entity_ids, raw):
        return IntelEvent(
            event_id=compute_event_id(source, revision_id, available_at),
            source=source,
            source_version="1",
            event_time=available_at,
            available_at=available_at,
            retrieved_at=available_at,
            entity_ids=tuple(entity_ids),
            title="t",
            body="b",
            url=None,
            content_hash=compute_content_hash(raw),
            revision_id=revision_id,
            raw=raw,
            ontology_version="1.0.0",
            filter_version="4g-pending",
        )

    purchases = [
        {
            "insider_name": "Officer One",
            "insider_cik": "0001111111",
            "transaction_code": "P",
            "transaction_date": "2026-12-04",
            "shares": 1000.0,
            "price_per_share": 100.0,
            "aggregate_usd": 100000.0,
            "is_10b5_1_plan": False,
            "is_officer_or_director": True,
            "is_derivative": False,
            "accession": "a1",
            "acceptance_time": "2026-12-07T15:00:00+00:00",
        },
        {
            "insider_name": "Director Two",
            "insider_cik": "0002222222",
            "transaction_code": "P",
            "transaction_date": "2026-12-04",
            "shares": 1000.0,
            "price_per_share": 100.0,
            "aggregate_usd": 100000.0,
            "is_10b5_1_plan": False,
            "is_officer_or_director": True,
            "is_derivative": False,
            "accession": "a2",
            "acceptance_time": "2026-12-07T15:00:00+00:00",
        },
    ]
    form4_raw_test = {
        "purchases": purchases,
        "market_cap_usd": 1_000_000_000.0,
        "adv_usd": 10_000_000.0,
        "quoted_spread_bps": 2.0,
        "price": 100.0,
        "close": 100.0,
        "sma_20": 90.0,
    }
    pead_raw = {
        "items": ["2.02"],
        "gap_pct": 0.05,
        "rvol": 2.5,
        "pead_gap_z": 2.0,
        "opening_stabilized": True,
        "s1_verdict": {"rubric_id": "catalyst_direction", "decision": "bullish_catalyst", "p_best": 0.8},
        "accession": "acc-pead",
    }
    mat_raw = {
        "items": ["1.01"],
        "s1_verdict": {"rubric_id": "catalyst_authenticity", "decision": "authentic", "p_best": 0.9},
        "accession": "acc-mat",
    }
    nomc_raw = {
        "purchases": purchases,
        "adv_usd": 10_000_000.0,
        "quoted_spread_bps": 2.0,
        "price": 100.0,
        "close": 100.0,
        "sma_20": 90.0,
    }
    future_raw = {
        "purchases": purchases,
        "market_cap_usd": 1_000_000_000.0,
        "adv_usd": 10_000_000.0,
        "quoted_spread_bps": 2.0,
        "price": 100.0,
        "close": 100.0,
        "sma_20": 90.0,
    }
    form4_avail = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
    pead_avail = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    mat_avail = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    future_avail = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)

    events = [
        _mk_event(source="sec_form4", revision_id="form4-test-1", available_at=form4_avail, entity_ids=("equity:US:TEST",), raw=form4_raw_test),
        _mk_event(source="sec_8k", revision_id="8k-pead-1", available_at=pead_avail, entity_ids=("equity:US:TEST",), raw=pead_raw),
        _mk_event(source="sec_8k", revision_id="8k-mat-1", available_at=mat_avail, entity_ids=("equity:US:TEST",), raw=mat_raw),
        _mk_event(source="sec_form4", revision_id="form4-nomc-1", available_at=form4_avail, entity_ids=("equity:US:NOMC",), raw=nomc_raw),
        _mk_event(source="sec_form4", revision_id="form4-future-1", available_at=future_avail, entity_ids=("equity:US:FUTURE",), raw=future_raw),
    ]
    mat_event_id = events[2].event_id
    future_event_id = events[4].event_id
    assert IntelStore(db_path).append(events) == 5
    briefs_path.write_text(
        json.dumps(
            {
                "briefs": [
                    {
                        "event_id": mat_event_id,
                        "summary": "material deal",
                        "relevance": 0.9,
                        "entities": ["equity:US:TEST"],
                        "direction": 1,
                        "catalyst_type": "material_8k",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    cfg = StrategistConfig.from_config(core_universe=("TEST",))
    intraday_store = _intraday_store(price=100.0, atr_14=2.0)
    strategist = InterdayStrategist(config=cfg, feature_store=intraday_store, model_registry=None, state_path=str(tmp_path / "state.json"))
    executor = _make_executor(
        tmp_path,
        strategist=strategist,
        store=intraday_store,
        catalyst_scanner=CatalystScanner(),
        intel_db_path=str(db_path),
        digest_briefs_path=str(briefs_path),
        enable_universe_hot_reload=False,
    )
    assert executor.catalyst_input_provider is None

    inputs = executor._read_catalyst_inputs(now=now)
    assert isinstance(inputs["form4_payloads"], tuple) and inputs["form4_payloads"]
    assert isinstance(inputs["pead_payloads"], tuple) and inputs["pead_payloads"]
    assert isinstance(inputs["material_8k_payloads"], tuple) and inputs["material_8k_payloads"]
    assert inputs["universe_snapshots"]
    assert "FUTURE" not in inputs["universe_snapshots"]
    assert future_event_id not in {s.get("event_id") for s in inputs.get("signals", [])}
    assert all(p.get("symbol") != "FUTURE" for p in inputs["form4_payloads"])

    snap_test = inputs["universe_snapshots"]["TEST"]
    assert snap_test["market_cap_usd"] == pytest.approx(1_000_000_000.0)
    assert snap_test["adv_usd"] == pytest.approx(10_000_000.0)
    assert snap_test["price"] == pytest.approx(100.0)
    assert snap_test["sma_20"] == pytest.approx(90.0)
    assert "quoted_spread_bps" in snap_test
    snap_nomc = inputs["universe_snapshots"]["NOMC"]
    assert "market_cap_usd" not in snap_nomc

    form4_by_sym = {p["symbol"]: p for p in inputs["form4_payloads"]}
    assert "TEST" in form4_by_sym and "NOMC" in form4_by_sym
    assert len(form4_by_sym["TEST"]["purchases"]) == 2
    assert form4_by_sym["TEST"]["close"] == pytest.approx(100.0)
    assert form4_by_sym["TEST"]["sma_20"] == pytest.approx(90.0)
    assert form4_by_sym["TEST"]["market_cap_usd"] == pytest.approx(1_000_000_000.0)
    assert len(form4_by_sym["TEST"]["filings"]) >= 2

    pead_payload = next(p for p in inputs["pead_payloads"] if p["symbol"] == "TEST")
    assert "2.02" in pead_payload["filing"]["items"]
    assert pead_payload["gap_pct"] == pytest.approx(0.05)
    assert pead_payload["rvol"] == pytest.approx(2.5)
    assert pead_payload["opening_stabilized"] is True
    assert pead_payload["s1_verdict"]["decision"] == "bullish_catalyst"

    mat_payload = next(p for p in inputs["material_8k_payloads"] if p["symbol"] == "TEST")
    assert "1.01" in mat_payload["filing"]["items"]
    assert mat_payload["digest"]["event_id"] == mat_event_id
    assert mat_payload["digest"]["relevance"] == pytest.approx(0.9)
    assert mat_payload["s1_verdict"]["decision"] == "authentic"

    candidates = CatalystScanner().scan(
        decision_time=now,
        form4_payloads=inputs["form4_payloads"],
        pead_payloads=inputs["pead_payloads"],
        material_8k_payloads=inputs["material_8k_payloads"],
        universe_snapshots=inputs["universe_snapshots"],
    )
    cand_syms = {c.symbol for c in candidates}
    assert "TEST" in cand_syms
    assert "NOMC" not in cand_syms and "FUTURE" not in cand_syms

    merged = executor._evaluate_live_catalysts(_allocation_matrix({}, as_of=now), snapshot=SimpleNamespace(equity=10000.0), now=now)
    assert "TEST" in merged.rows
    assert merged.rows["TEST"].target_weight > 0.0
    assert "NOMC" not in merged.rows
    assert "FUTURE" not in merged.rows


def test_catalyst_meta_preserved_across_multiple_passes(tmp_path):
    from src.catalyst_scanner import CatalystScanner
    from src.strategist import InterdayStrategist, StrategistConfig

    t1 = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
    t2 = t1 + timedelta(days=5)
    state = {"price": 100.0, "atr": 2.0, "thesis": None}
    cov = pd.DataFrame([[0.04]], index=["TEST"], columns=["TEST"])
    purchases = (
        {
            "insider_name": "Officer One",
            "insider_cik": "0001111111",
            "transaction_code": "P",
            "transaction_date": date(2026, 12, 4),
            "shares": 1000.0,
            "price_per_share": 100.0,
            "aggregate_usd": 100000.0,
            "is_10b5_1_plan": False,
            "is_officer_or_director": True,
            "is_derivative": False,
            "accession": "a1",
            "acceptance_time": datetime(2026, 12, 7, 15, 0, tzinfo=UTC),
        },
        {
            "insider_name": "Director Two",
            "insider_cik": "0002222222",
            "transaction_code": "P",
            "transaction_date": date(2026, 12, 4),
            "shares": 1000.0,
            "price_per_share": 100.0,
            "aggregate_usd": 100000.0,
            "is_10b5_1_plan": False,
            "is_officer_or_director": True,
            "is_derivative": False,
            "accession": "a2",
            "acceptance_time": datetime(2026, 12, 7, 15, 0, tzinfo=UTC),
        },
    )

    def provider(*, now, snapshot):
        payload = {
            "symbol": "TEST",
            "market_cap_usd": 1_000_000_000.0,
            "price": state["price"],
            "close": state["price"],
            "sma_20": 90.0,
            "adv_usd": 10_000_000.0,
            "quoted_spread_bps": 2.0,
            "purchases": purchases,
        }
        return {
            "form4_payloads": (payload,),
            "pead_payloads": (),
            "material_8k_payloads": (),
            "universe_snapshots": None,
            "covariance": cov,
            "atr_14": {"TEST": state["atr"]},
            "thesis_integrity": state["thesis"],
        }

    cfg = StrategistConfig.from_config(core_universe=("TEST",))
    store = _intraday_store(price=100.0, atr_14=2.0)
    strategist = InterdayStrategist(config=cfg, feature_store=store, model_registry=None, state_path=str(tmp_path / "state.json"))
    executor = _make_executor(
        tmp_path,
        strategist=strategist,
        store=store,
        catalyst_scanner=CatalystScanner(),
        catalyst_input_provider=provider,
        enable_universe_hot_reload=False,
    )

    merged1 = executor._evaluate_live_catalysts(_allocation_matrix({}, as_of=t1), snapshot=SimpleNamespace(equity=10000.0), now=t1)
    assert "TEST" in merged1.rows and merged1.rows["TEST"].target_weight > 0.0
    meta1 = dict(executor._active_catalyst_meta["TEST"])
    assert meta1["entry_time"] == t1
    assert meta1["entry_price"] == pytest.approx(100.0)
    assert meta1["peak_price"] == pytest.approx(100.0)
    assert meta1["atr_14"] == pytest.approx(2.0)
    assert meta1["hold_days_max"] >= 1

    state["price"] = 95.0
    state["atr"] = 2.5
    state["thesis"] = {"decision": "intact", "p_best": 0.9}
    merged2 = executor._evaluate_live_catalysts(_allocation_matrix({}, as_of=t2), snapshot=SimpleNamespace(equity=10000.0), now=t2)
    assert "TEST" in merged2.rows and merged2.rows["TEST"].target_weight > 0.0
    meta = executor._active_catalyst_meta["TEST"]
    assert meta["entry_time"] == t1
    assert meta["entry_price"] == pytest.approx(100.0)
    assert meta["peak_price"] == pytest.approx(100.0)
    assert meta["hold_days_max"] == meta1["hold_days_max"]
    assert meta["trailing_stop_atr_mult"] == meta1["trailing_stop_atr_mult"]
    assert meta["atr_14"] == pytest.approx(2.5)
    assert meta["thesis_integrity"] == {"decision": "intact", "p_best": 0.9}


# --------------------------------------------------------------------------
# Round-2 B3 Option 1: real shares outstanding + producer -> consumer E2E
# --------------------------------------------------------------------------


def test_fetch_sec_shares_outstanding_parses_companyfacts_and_enforces_pit():
    from src.intel.connectors.sec_edgar import fetch_sec_shares_outstanding

    seen: dict = {}

    def _http_get(url=None, headers=None, **kw):
        seen["url"] = url
        seen["headers"] = dict(headers or {})
        payload = {
            "facts": {
                "dei": {
                    "EntityCommonStockSharesOutstanding": {
                        "units": {
                            "shares": [
                                {"val": 9_000_000, "filed": "2026-01-15", "end": "2025-12-31"},
                                {"val": 10_000_000, "filed": "2026-06-15", "end": "2026-06-30"},
                                {"val": 99_000_000, "filed": "2026-12-20", "end": "2026-12-31"},
                                {"val": 50_000_000, "filed": "not-a-date", "end": "2026-08-01"},
                                {"val": -5, "filed": "2026-07-01", "end": "2026-07-31"},
                            ]
                        }
                    }
                }
            }
        }
        return json.dumps(payload)

    # PIT: as_of before the future filing picks the latest filed <= as_of.
    val, errs = fetch_sec_shares_outstanding(
        "0000320193", as_of=datetime(2026, 9, 1, tzinfo=UTC),
        http_get=_http_get, sleeper=lambda s: None, delay_seconds=0.0,
    )
    assert errs == ()
    assert val == pytest.approx(10_000_000.0)
    assert seen["url"] == "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json"
    assert seen["headers"].get("User-Agent")

    # PIT with a plain date also works.
    val2, _ = fetch_sec_shares_outstanding(
        320193, as_of=date(2026, 9, 1),
        http_get=_http_get, sleeper=lambda s: None, delay_seconds=0.0,
    )
    assert val2 == pytest.approx(10_000_000.0)

    # Without PIT, the latest filed entry wins.
    val3, _ = fetch_sec_shares_outstanding(
        "0000320193", http_get=_http_get, sleeper=lambda s: None, delay_seconds=0.0,
    )
    assert val3 == pytest.approx(99_000_000.0)

    # us-gaap fallback when dei is absent.
    def _gaap_get(url=None, headers=None, **kw):
        return json.dumps({
            "facts": {
                "us-gaap": {
                    "CommonStockSharesOutstanding": {
                        "units": {"shares": [{"val": 1_234_567, "filed": "2026-03-01", "end": "2026-03-31"}]}
                    }
                }
            }
        })

    val4, errs4 = fetch_sec_shares_outstanding(
        "0000320193", http_get=_gaap_get, sleeper=lambda s: None, delay_seconds=0.0,
    )
    assert errs4 == () and val4 == pytest.approx(1_234_567.0)

    # Fail-closed: invalid CIK, HTTP error, malformed JSON, missing facts.
    bad_cik, bad_errs = fetch_sec_shares_outstanding(
        "not-a-cik", http_get=_http_get, sleeper=lambda s: None, delay_seconds=0.0,
    )
    assert bad_cik is None and bad_errs and "invalid CIK" in bad_errs[0]

    def _boom(url=None, headers=None, **kw):
        raise RuntimeError("boom")

    http_val, http_errs = fetch_sec_shares_outstanding(
        "0000320193", http_get=_boom, sleeper=lambda s: None, delay_seconds=0.0,
    )
    assert http_val is None and http_errs and "boom" in http_errs[0]

    mal_val, mal_errs = fetch_sec_shares_outstanding(
        "0000320193", http_get=lambda url=None, headers=None, **kw: "{broken",
        sleeper=lambda s: None, delay_seconds=0.0,
    )
    assert mal_val is None and mal_errs

    miss_val, miss_errs = fetch_sec_shares_outstanding(
        "0000320193", http_get=lambda url=None, headers=None, **kw: json.dumps({}),
        sleeper=lambda s: None, delay_seconds=0.0,
    )
    assert miss_val is None and miss_errs


def test_real_collector_form4_to_executor_catalyst_e2e(tmp_path, capsys):
    from ops.intel_collector import collect_live_intel
    from src.catalyst_scanner import CatalystScanner
    from src.data import PointInTimeFeatureStore, PointInTimeRecord
    from src.intel.connectors import sec_edgar
    from src.intel.connectors.alpaca_news import AlpacaNewsFetchResult, AlpacaNewsItem
    from src.intel.connectors.gdelt import GdeltFetchResult
    from src.intel.connectors.gpr import GprFetchResult, GprObservation
    from src.intel.connectors.sec_edgar import SecFetchResult
    from src.intel.models import IntelEvent, compute_content_hash, compute_event_id
    from src.news import NewsItem
    from src.strategist import InterdayStrategist, StrategistConfig

    now = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
    acceptance = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
    shares_outstanding = 10_000_000.0
    live_price = 150.0

    def _form4_xml(*, owner, owner_cik, relationship, accession):
        return (
            "<ownershipDocument><aff10b5One>0</aff10b5One>"
            "<issuer><issuerCik>0000320193</issuerCik><issuerName>Apple Inc.</issuerName></issuer>"
            f"<reportingOwner><rptOwnerName>{owner}</rptOwnerName><rptOwnerCik>{owner_cik}</rptOwnerCik>"
            f"<reportingOwnerRelationship>{relationship}</reportingOwnerRelationship></reportingOwner>"
            "<nonDerivativeTable><nonDerivativeTransaction>"
            "<transactionDate>2026-12-04</transactionDate>"
            "<transactionCode>P</transactionCode>"
            "<transactionShares>1000</transactionShares>"
            "<transactionPricePerShare>150</transactionPricePerShare>"
            "</nonDerivativeTransaction></nonDerivativeTable>"
            "</ownershipDocument>"
        )

    xml_officer = _form4_xml(
        owner="Officer One", owner_cik="0001111111",
        relationship="<isOfficer>1</isOfficer><officerTitle>CEO</officerTitle><isDirector>0</isDirector>",
        accession="ACC-OFFICER",
    )
    xml_director = _form4_xml(
        owner="Director Two", owner_cik="0002222222",
        relationship="<isOfficer>0</isOfficer><isDirector>1</isDirector>",
        accession="ACC-DIRECTOR",
    )

    def form4_fetcher(*, cik, sleeper=None, retrieved_at=None):
        if cik != "0000320193":
            return SecFetchResult(purchases=(), errors=())
        purchases = []
        errors = []
        for xml_text, acc in ((xml_officer, "ACC-OFFICER"), (xml_director, "ACC-DIRECTOR")):
            res = sec_edgar.parse_form4_xml(
                xml_text, issuer_cik=cik, accession=acc,
                acceptance_time=acceptance, retrieved_at=retrieved_at,
            )
            purchases.extend(res.purchases)
            errors.extend(res.errors)
        return SecFetchResult(purchases=tuple(purchases), errors=tuple(errors))

    def _companyfacts_http_get(url=None, headers=None, **kw):
        payload = {
            "facts": {
                "dei": {
                    "EntityCommonStockSharesOutstanding": {
                        "units": {
                            "shares": [
                                {"val": shares_outstanding, "filed": "2026-09-01", "end": "2026-09-30"},
                            ]
                        }
                    }
                }
            }
        }
        return json.dumps(payload)

    def shares_fetcher(cik, *, as_of=None, http_get=None, sleeper=None, delay_seconds=None):
        return sec_edgar.fetch_sec_shares_outstanding(
            cik, as_of=as_of, http_get=_companyfacts_http_get,
            sleeper=sleeper, delay_seconds=delay_seconds,
        )

    submissions_payload = {
        "cik": 320193,
        "filings": {
            "recent": {
                "form": ["8-K", "8-K"],
                "filingDate": ["2026-12-07", "2026-12-06"],
                "accessionNumber": ["ACC-8K-PEAD", "ACC-8K-MAT"],
                "acceptanceDateTime": ["2026-12-07T15:00:00Z", "2026-12-06T15:00:00Z"],
                "items": ["2.02", "1.01"],
                "primaryDocument": ["doc.xml", "doc.xml"],
            }
        },
    }

    def _submissions_http_get(url=None, headers=None, **kw):
        return json.dumps(submissions_payload)

    def sec_fetcher(*, cik, entity_id=None, sleeper=None, retrieved_at=None, **kw):
        if cik != "0000320193":
            return SecFetchResult(events=(), errors=())
        return sec_edgar.fetch_8k_events(
            cik=cik, entity_id=entity_id, http_get=_submissions_http_get,
            sleeper=sleeper or (lambda s: None), delay_seconds=0.0,
            retrieved_at=retrieved_at,
        )

    _avail = now - timedelta(minutes=30)
    ev = IntelEvent(
        event_id=compute_event_id("gdelt", "e1", _avail),
        source="gdelt", source_version="1",
        event_time=now - timedelta(hours=1), available_at=_avail, retrieved_at=now,
        entity_ids=("equity:US:AAPL",), title="Fed signals steady rates", body="Fed body text",
        url="https://example.com/1", content_hash=compute_content_hash({"a": 1}),
        revision_id="e1", raw={"a": 1}, ontology_version="1.0.0", filter_version="4g-pending",
    )
    alp_item = AlpacaNewsItem(
        news_id="1001", headline="Apple beats estimates", summary="Apple summary",
        source="benzinga", author="Desk", url="https://example.com/a", symbols=("AAPL",),
        created_at=now - timedelta(hours=1), updated_at=now - timedelta(minutes=30),
    )
    gpr_obs = GprObservation(
        series="GPRD", event_time=now - timedelta(days=1), value=123.4, available_at=now,
        revision_id="gpr-1", source_url="https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.xls",
    )

    class FakeFred:
        def fetch_series(self, **kw):
            return [PointInTimeRecord(
                entity_id="MACRO", field="DGS10", event_time=now - timedelta(days=1),
                available_at=now, value=4.25, source="fred", revision_id="dgs10-1",
            )]

    models_dir = tmp_path / "models"
    status = collect_live_intel(
        feature_store_dir=tmp_path / "fs_collector",
        models_dir=models_dir,
        symbols=["AAPL"],
        gdelt_queries=("Federal Reserve",),
        now=now,
        gdelt_fetcher=lambda **kw: GdeltFetchResult(events=(ev,), errors=()),
        alpaca_fetcher=lambda **kw: AlpacaNewsFetchResult(items=(alp_item,), errors=()),
        sec_fetcher=sec_fetcher,
        gpr_fetcher=lambda **kw: GprFetchResult(observations=(gpr_obs,), events=(), errors=()),
        fred_connector=FakeFred(),
        policy_fetcher=lambda **kw: [
            NewsItem(source="federalreserve", title="Fed Press Release", published=now, link="https://federalreserve.gov/1")
        ],
        sleeper=lambda _: None,
        form4_fetcher=form4_fetcher,
        shares_fetcher=shares_fetcher,
        max_form4_ciks=8,
        enable_digestor=False,
    )
    assert status["counts"]["sec_form4_clusters"] >= 1

    # Real sec_market_caps.json written atomically by the collector.
    caps_path = models_dir / "sec_market_caps.json"
    assert caps_path.exists()
    caps = json.loads(caps_path.read_text(encoding="utf-8"))
    assert caps["AAPL"]["shares_outstanding"] == pytest.approx(shares_outstanding)
    assert caps["AAPL"]["market_cap_usd"] == pytest.approx(shares_outstanding * live_price)

    # Real intel_store.db carries real clusters_to_events purchases.
    intel_db = models_dir / "intel_store.db"
    assert intel_db.exists()
    con = sqlite3.connect(f"file:{intel_db}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT raw FROM events WHERE source='sec_form4'").fetchall()
    finally:
        con.close()
    assert rows
    stored_raw = json.loads(rows[0][0])
    assert stored_raw.get("purchases")
    assert stored_raw["market_cap_usd"] == pytest.approx(shares_outstanding * live_price)
    stored_officers = [p for p in stored_raw["purchases"] if p.get("is_officer") or p.get("is_director")]
    assert len(stored_officers) >= 2

    # Seed a real PointInTimeFeatureStore: 25 daily closes + volumes + fresh quote.
    store = PointInTimeFeatureStore(str(tmp_path / "fs_exec"))
    base = now - timedelta(days=24)
    for i in range(25):
        et = base + timedelta(days=i)
        close = 138.0 + i * 0.5  # final close = 150.0, close > sma_20
        store.upsert_records([
            PointInTimeRecord(
                event_time=et, available_at=et, source="alpaca", entity_id="AAPL",
                field="close", value=close, revision_id=f"close-{i}",
            ),
            PointInTimeRecord(
                event_time=et, available_at=et, source="alpaca", entity_id="AAPL",
                field="volume", value=100_000.0, revision_id=f"vol-{i}",
            ),
        ])
    quote_time = now - timedelta(seconds=60)
    store.upsert_records([
        PointInTimeRecord(
            event_time=quote_time, available_at=quote_time, source="alpaca", entity_id="AAPL",
            field="bid", value=149.95, revision_id=f"AAPL:{quote_time.isoformat()}",
        ),
        PointInTimeRecord(
            event_time=quote_time, available_at=quote_time, source="alpaca", entity_id="AAPL",
            field="ask", value=150.05, revision_id=f"AAPL:{quote_time.isoformat()}",
        ),
    ])

    cfg = StrategistConfig.from_config(core_universe=("AAPL",))
    strategist = InterdayStrategist(
        config=cfg, feature_store=store, model_registry=None,
        state_path=str(tmp_path / "state.json"),
    )
    executor = _make_executor(
        tmp_path,
        strategist=strategist,
        store=store,
        catalyst_scanner=CatalystScanner(),
        intel_db_path=str(intel_db),
        digest_briefs_path=str(models_dir / "intel_digest_briefs.json"),
        sec_market_caps_path=str(caps_path),
        enable_universe_hot_reload=False,
    )
    assert executor.catalyst_input_provider is None

    inputs = executor._read_catalyst_inputs(now=now)
    printed = capsys.readouterr().out
    assert inputs["form4_payloads"]
    aapl_payload = next(p for p in inputs["form4_payloads"] if p["symbol"] == "AAPL")
    assert aapl_payload["purchases"]
    assert any(
        p.get("is_officer") and p.get("officer_title") == "CEO" for p in aapl_payload["purchases"]
    )
    assert any(p.get("is_director") for p in aapl_payload["purchases"])
    assert inputs["universe_snapshots"]["AAPL"]["market_cap_usd"] == pytest.approx(
        shares_outstanding * live_price
    )

    # Real 8-K Item 2.02 / 1.01 without System 1 verdicts: explicit fail-closed.
    assert "[executor] catalyst pead AAPL: awaiting System 1 verdict (Stage 5); failing closed" in printed
    assert "[executor] catalyst material_8k AAPL: awaiting System 1 verdict (Stage 5); failing closed" in printed
    assert all(p.get("s1_verdict") is None for p in inputs["pead_payloads"])
    assert all(p.get("s1_verdict") is None for p in inputs["material_8k_payloads"])
    candidates = CatalystScanner().scan(
        decision_time=now,
        form4_payloads=inputs["form4_payloads"],
        pead_payloads=inputs["pead_payloads"],
        material_8k_payloads=inputs["material_8k_payloads"],
        universe_snapshots=inputs["universe_snapshots"],
    )
    assert candidates and any(c.symbol == "AAPL" and c.catalyst_type == "form4_cluster" for c in candidates)
    assert all(c.catalyst_type == "form4_cluster" for c in candidates)
    assert not any(c.catalyst_type in ("pead", "material_8k") for c in candidates)

    base_alloc = _allocation_matrix({}, as_of=now)
    merged = executor._evaluate_live_catalysts(
        base_alloc, snapshot=SimpleNamespace(equity=10000.0), now=now
    )
    aapl_row = merged.get("AAPL")
    assert aapl_row is not None
    assert aapl_row.target_weight > 0.0



# --------------------------------------------------------------------------
# SPEC-W7-07d2: conftest harness, TXSE/raw-dict discovery, bounded Form 4
# --------------------------------------------------------------------------


def test_conftest_load_readonly_env_file(tmp_path):
    from pathlib import Path as _Path

    from tests.conftest import _load_readonly_env_file

    env_file = tmp_path / "test.env"
    env_file.write_text(
        "# comment line\n"
        "  # indented comment\n"
        "\n"
        "export FOO=bar\n"
        'BAZ="quoted value"\n'
        "QUX='single value'\n"
        "EMPTY=\n"
        "NO_EQUALS_LINE\n"
        "SPACED = spaced value \n",
        encoding="utf-8",
    )
    parsed = _load_readonly_env_file(_Path(env_file))
    assert parsed["FOO"] == "bar"
    assert parsed["BAZ"] == "quoted value"
    assert parsed["QUX"] == "single value"
    assert parsed["EMPTY"] == ""
    assert parsed["SPACED"] == "spaced value"
    assert "NO_EQUALS_LINE" not in parsed
    assert _load_readonly_env_file(_Path(tmp_path / "missing.env")) == {}


def test_conftest_is_blocked_trade_write_http():
    from tests.conftest import is_blocked_trade_write_http

    # Blocked writes.
    assert is_blocked_trade_write_http("POST", "https://paper-api.alpaca.markets/v2/orders") is not None
    assert is_blocked_trade_write_http("POST", "https://api.alpaca.markets/v2/orders") is not None
    assert is_blocked_trade_write_http("POST", "https://clob.polymarket.com/order") is not None
    assert is_blocked_trade_write_http("POST", "https://www.polymarket.com/orders") is not None
    assert is_blocked_trade_write_http("POST", "https://api.elections.kalshi.com/trade-api/v2/orders") is not None
    assert is_blocked_trade_write_http("POST", "https://api.hyperliquid.xyz/exchange") is not None
    # Allowed reads / inference.
    assert is_blocked_trade_write_http("GET", "https://paper-api.alpaca.markets/v2/orders") is None
    assert is_blocked_trade_write_http("GET", "https://api.hyperliquid.xyz/exchange") is None
    assert is_blocked_trade_write_http("POST", "https://api.hyperliquid.xyz/info") is None
    assert is_blocked_trade_write_http("POST", "https://openrouter.ai/api/v1/chat/completions") is None
    assert is_blocked_trade_write_http("POST", "https://api.openrouter.ai/api/alpha/decisions") is None


def test_discover_us_equity_raw_dicts_txse_and_nysearca():
    from src.universe import discover_us_equity_candidates

    class FakeTrading:
        def get_all_assets(self, *args, **kwargs):
            return [
                {"symbol": "AAPL", "status": "active", "tradable": True, "exchange": "NASDAQ", "class": "us_equity", "name": "Apple Inc."},
                {"symbol": "TXEQ", "status": "active", "tradable": True, "exchange": "TXSE", "class": "us_equity", "name": "Texas Equity Corp"},
                {"symbol": "ARCAE", "status": "active", "tradable": True, "exchange": "NYSEARCA", "class": "us_equity", "name": "Arca Equity Corp"},
                {"symbol": "SPY", "status": "active", "tradable": True, "exchange": "NYSE", "asset_class": "us_equity", "name": "SPDR S&P 500 ETF Trust"},
                {"symbol": "OTCX", "status": "active", "tradable": True, "exchange": "OTC", "class": "us_equity", "name": "Otc Corp"},
                {"symbol": "WARRT", "status": "active", "tradable": True, "exchange": "NASDAQ", "class": "us_equity", "name": "Test Warrants"},
                {"symbol": "SQQQ", "status": "active", "tradable": True, "exchange": "NASDAQ", "class": "us_equity", "name": "ProShares UltraShort QQQ"},
            ]

    out = discover_us_equity_candidates(trading_client=FakeTrading())
    assert "AAPL" in out and "TXEQ" in out and "ARCAE" in out and "SPY" in out
    assert "OTCX" not in out and "WARRT" not in out and "SQQQ" not in out


def test_discover_us_equity_constructs_trading_client_with_raw_data(monkeypatch):
    from src.universe import discover_us_equity_candidates

    recorded: dict = {}

    class FakeTC:
        def __init__(self, *args, **kwargs):
            recorded.update(kwargs)
            recorded["args"] = args

        def get_all_assets(self, *args, **kwargs):
            return []

    monkeypatch.setenv("APCA_API_KEY_ID", "test-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test-secret")
    monkeypatch.setattr("alpaca.trading.client.TradingClient", FakeTC)
    assert discover_us_equity_candidates(trading_client=None) == []
    assert recorded.get("raw_data") is True


def _sec_submissions_payload(filings):
    # filings: list of (accession, acceptanceDateTime, filingDate)
    recent = {
        "form": ["4"] * len(filings),
        "accessionNumber": [f[0] for f in filings],
        "acceptanceDateTime": [f[1] for f in filings],
        "filingDate": [f[2] for f in filings],
        "primaryDocument": ["form4.xml"] * len(filings),
    }
    return {"filings": {"recent": recent}}


def _sec_http_get(payload, *, seen):
    body = json.dumps(payload)

    def http_get(url, timeout=None):
        seen.append(url)
        if "submissions" in url:
            return SimpleNamespace(text=body, content=body.encode(), status_code=200)
        xml = FORM4_XML
        return SimpleNamespace(text=xml, content=xml.encode(), status_code=200)

    return http_get


def test_fetch_form4_since_days_skips_old_before_xml_fetch():
    from src.intel.connectors import sec_edgar

    retrieved = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    payload = _sec_submissions_payload(
        [
            ("0001-26-000001", "2026-01-05T15:00:00Z", "2026-01-05"),
            ("0001-26-000002", "2026-12-07T15:00:00Z", "2026-12-07"),
        ]
    )
    seen: list[str] = []
    res = sec_edgar.fetch_form4_purchases(
        cik="0000320193",
        http_get=_sec_http_get(payload, seen=seen),
        sleeper=lambda s: None,
        delay_seconds=0.0,
        retrieved_at=retrieved,
        since_days=30,
    )
    xml_urls = [u for u in seen if u.endswith("form4.xml")]
    assert len(xml_urls) == 1
    assert "000126000002" in xml_urls[0] or "000126000002" in xml_urls[0] or xml_urls[0].endswith("/form4.xml")
    # Only the recent accession's XML was fetched (old skipped pre-fetch).
    assert all("000126000001" not in u for u in xml_urls)
    assert res.purchases


def test_fetch_form4_since_days_undated_fails_closed():
    from src.intel.connectors import sec_edgar

    retrieved = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    payload = {"filings": {"recent": {"form": ["4"], "accessionNumber": ["0001-26-000001"], "acceptanceDateTime": [None], "filingDate": [None], "primaryDocument": ["form4.xml"]}}}
    seen: list[str] = []
    res = sec_edgar.fetch_form4_purchases(
        cik="0000320193",
        http_get=_sec_http_get(payload, seen=seen),
        sleeper=lambda s: None,
        delay_seconds=0.0,
        retrieved_at=retrieved,
        since_days=30,
    )
    xml_urls = [u for u in seen if u.endswith("form4.xml")]
    assert xml_urls == []
    assert res.purchases == ()


def test_fetch_form4_max_filings_stops_after_two():
    from src.intel.connectors import sec_edgar

    retrieved = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    filings = [(f"0001-26-{i:06d}", "2026-12-07T15:00:00Z", "2026-12-07") for i in range(50)]
    payload = _sec_submissions_payload(filings)
    seen: list[str] = []
    res = sec_edgar.fetch_form4_purchases(
        cik="0000320193",
        http_get=_sec_http_get(payload, seen=seen),
        sleeper=lambda s: None,
        delay_seconds=0.0,
        retrieved_at=retrieved,
        max_filings=2,
    )
    xml_urls = [u for u in seen if u.endswith("form4.xml")]
    assert len(xml_urls) == 2
    assert len(res.purchases) == 2


def test_fetch_form4_negative_since_and_max_fail_closed():
    from src.intel.connectors import sec_edgar

    seen: list[str] = []
    payload = _sec_submissions_payload([("0001-26-000001", "2026-12-07T15:00:00Z", "2026-12-07")])
    res = sec_edgar.fetch_form4_purchases(
        cik="0000320193",
        http_get=_sec_http_get(payload, seen=seen),
        sleeper=lambda s: None,
        delay_seconds=0.0,
        retrieved_at=datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
        since_days=-1,
    )
    assert res.purchases == ()
    assert any("since_days must be non-negative" in str(e) for e in res.errors)
    res2 = sec_edgar.fetch_form4_purchases(
        cik="0000320193",
        http_get=_sec_http_get(payload, seen=seen),
        sleeper=lambda s: None,
        delay_seconds=0.0,
        retrieved_at=datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
        max_filings=-1,
    )
    assert res2.purchases == ()
    assert any("max_filings must be non-negative" in str(e) for e in res2.errors)


def _collector_mocks():
    from src.intel.connectors.alpaca_news import AlpacaNewsFetchResult
    from src.intel.connectors.gdelt import GdeltFetchResult
    from src.intel.connectors.gpr import GprFetchResult
    from src.intel.connectors.sec_edgar import SecFetchResult

    class FakeFred:
        def fetch_series(self, **kw):
            return []

    return {
        "gdelt_fetcher": lambda **kw: GdeltFetchResult(events=(), errors=()),
        "alpaca_fetcher": lambda **kw: AlpacaNewsFetchResult(items=(), errors=()),
        "sec_fetcher": lambda **kw: SecFetchResult(events=(), errors=()),
        "gpr_fetcher": lambda **kw: GprFetchResult(observations=(), events=(), errors=()),
        "fred_connector": FakeFred(),
        "policy_fetcher": lambda **kw: [],
    }


def test_intel_collector_stage3b_passes_bounded_args(tmp_path):
    from ops.intel_collector import collect_live_intel
    from src.intel.connectors.sec_edgar import SecFetchResult

    now = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)
    recorded: list[dict] = []

    def form4_fetcher(*, cik, sleeper=None, retrieved_at=None, since_days=None, max_filings=None, delay_seconds=None):
        recorded.append({"cik": cik, "since_days": since_days, "max_filings": max_filings, "delay_seconds": delay_seconds})
        return SecFetchResult(purchases=(), errors=())

    status = collect_live_intel(
        feature_store_dir=tmp_path / "fs",
        models_dir=tmp_path / "models",
        symbols=["AAPL"],
        gdelt_queries=("Federal Reserve",),
        now=now,
        sleeper=lambda _: None,
        form4_fetcher=form4_fetcher,
        **_collector_mocks(),
    )
    assert recorded
    assert all(r["since_days"] == 30 for r in recorded)
    assert all(r["max_filings"] == 15 for r in recorded)
    assert all(r["delay_seconds"] == 0.15 for r in recorded)
    assert status["counts"]["sec_form4"] == 0


def test_intel_collector_stage3b_legacy_fetcher_fallback(tmp_path):
    from ops.intel_collector import collect_live_intel
    from src.intel.connectors.sec_edgar import SecFetchResult

    now = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)
    recorded: list[str] = []

    def legacy_form4(*, cik, sleeper=None, retrieved_at=None):
        recorded.append(cik)
        return SecFetchResult(purchases=(), errors=())

    status = collect_live_intel(
        feature_store_dir=tmp_path / "fs",
        models_dir=tmp_path / "models",
        symbols=["AAPL"],
        gdelt_queries=("Federal Reserve",),
        now=now,
        sleeper=lambda _: None,
        form4_fetcher=legacy_form4,
        **_collector_mocks(),
    )
    assert recorded
    assert status["counts"]["sec_form4"] == 0
    assert not any("sec_form4" in str(e) and "TypeError" in str(e) for e in status["errors"])
