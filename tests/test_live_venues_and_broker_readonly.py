"""Mandatory REAL-INTERNET live venues & broker read-only suite (SPEC-W7-07d2).

Hits REAL live read-only endpoints (Alpaca paper account/data, SEC EDGAR,
SEC company tickers) and the local dashboard health probe. NEVER submits,
cancels, replaces, or closes any order or position; NEVER writes production
files (throwaway SQLite ledgers live under ``tmp_path`` only).

Run with:
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python \\
      -m pytest tests/test_live_news_pipeline.py \\
      tests/test_live_venues_and_broker_readonly.py -p no:cacheprovider -v
"""

from __future__ import annotations

import ast
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests

pytestmark = pytest.mark.live_data

# Calls that would move real/paper money. The dedicated write-blocker test
# below is the ONLY place allowed to reference these (to prove they raise).
_BANNED_ORDER_CALLS = frozenset(
    {
        "submit_order",
        "submit_order_intent",
        "submit_market_order",
        "cancel_order",
        "cancel_orders",
        "cancel_all_open_orders",
        "close_position",
        "close_all_positions",
        "replace_order_by_id",
    }
)
_WRITE_BLOCKER_TEST = "test_conftest_live_trade_write_blocker_physically_blocks_writes"


def test_static_ast_zero_order_writes_in_live_suite() -> None:
    """Both live suites must contain zero broker/venue write calls (AST guard)."""
    files = [
        Path(__file__),
        Path(__file__).with_name("test_live_news_pipeline.py"),
    ]
    violations: list[str] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self._current_function: str | None = None

        def visit_FunctionDef(self, node):  # noqa: N802
            previous = self._current_function
            self._current_function = node.name
            self.generic_visit(node)
            self._current_function = previous

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):  # noqa: N802
            func = node.func
            name: str | None = None
            if isinstance(func, ast.Attribute):
                name = func.attr
            elif isinstance(func, ast.Name):
                name = func.id
            if name in _BANNED_ORDER_CALLS and self._current_function not in {
                _WRITE_BLOCKER_TEST,
                "test_static_ast_zero_order_writes_in_live_suite",
            }:
                violations.append(
                    f"{name} called in {self._current_function} at line {node.lineno}"
                )
            self.generic_visit(node)

    for live_file in files:
        assert live_file.is_file(), f"Live suite file missing: {live_file}"
        source = live_file.read_text(encoding="utf-8")
        tree = ast.parse(source)
        before = list(violations)
        _Visitor().visit(tree)
        # Prefix this file's new violations with its name for readability.
        if len(violations) > len(before):
            for index in range(len(before), len(violations)):
                violations[index] = f"{live_file.name}: {violations[index]}"
    assert not violations, f"Live suites contain order-write calls: {violations}"


def test_conftest_live_trade_write_blocker_physically_blocks_writes() -> None:
    """Under ``live_data`` the conftest write-blocker must raise RuntimeError."""
    with pytest.raises(RuntimeError):
        requests.post("https://paper-api.alpaca.markets/v2/orders", json={})
    with pytest.raises(RuntimeError):
        requests.post("https://clob.polymarket.com/order", json={})
    with pytest.raises(RuntimeError):
        requests.post("https://api.hyperliquid.xyz/exchange", json={})
    with pytest.raises(RuntimeError):
        requests.post(
            "https://api.elections.kalshi.com/trade-api/v2/portfolio/orders",
            json={},
        )

    from src.broker import Broker

    broker = Broker()
    with pytest.raises(RuntimeError):
        broker.submit_order_intent(None, "live-blocker-probe")  # noqa: F821
    with pytest.raises(RuntimeError):
        broker.submit_market_order("AAPL", 1, "buy")
    with pytest.raises(RuntimeError):
        broker.cancel_all_open_orders()

    from alpaca.trading.client import TradingClient

    client = TradingClient(
        api_key=os.environ["APCA_API_KEY_ID"],
        secret_key=os.environ["APCA_API_SECRET_KEY"],
        paper=True,
    )
    with pytest.raises(RuntimeError):
        client.submit_order(None)  # noqa: F821


def test_live_session1_alpaca_paper_account_and_owner_risk_policy() -> None:
    """Session 1: live Alpaca paper account read-only + owner risk policy."""
    from src.broker import Broker
    from src.guardrails import resolve_effective_slots, resolve_risk_policy

    broker = Broker()
    equity = broker.get_equity()
    assert equity is not None and float(equity) > 0, f"Paper equity not positive: {equity!r}"
    assert isinstance(broker.is_cash_account(), bool)
    account_id = broker.get_account_id()
    assert isinstance(account_id, str) and account_id.strip(), f"Bad account id: {account_id!r}"

    policy = resolve_risk_policy()
    assert resolve_effective_slots(policy, 120) == 120


def test_live_session2_alpaca_activity_sync_and_watchdog_probes(tmp_path: Path) -> None:
    """Session 2: activity sync to throwaway ledger + scoped path + watchdog."""
    from ops.watchdog import probe_dashboard_health
    from src.account_sync import AccountActivitySync, discover_scoped_ledger_path
    from src.accounting import AccountingLedger

    sync = AccountActivitySync.from_env(paper=True, min_delay_seconds=0.1)
    scope = sync.resolve_scope_without_ledger()
    ledger_path = tmp_path / "ledger.db"
    ledger = AccountingLedger(
        ledger_path,
        scope,
        sync.account_cash(),
        datetime.now(timezone.utc),
        empty_start_confirmed=True,
    )
    sync.attach_ledger(ledger)
    result = sync.sync_once(page_size=100)
    assert result.complete is True
    assert result.pages >= 1, f"Expected >=1 page, got {result.pages}"
    assert result.activities >= 0
    assert ledger_path.exists()

    # Scoped ledger discovery on a temp models dir.
    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    scoped = models_dir / "account_ledger.paper-acct-test-1.db"
    scoped.touch()
    found = discover_scoped_ledger_path(str(models_dir / "account_ledger.db"), paper=True)
    assert found == str(scoped)

    # Dashboard health probe: structured result, must be reachable & healthy.
    ok, status, body = probe_dashboard_health()
    assert isinstance(ok, bool)
    assert status is None or isinstance(status, int)
    assert isinstance(body, str)
    assert status == 200 and ok is True, f"Dashboard probe: ok={ok} status={status} body={body!r}"


def test_live_session3_alpaca_us_equity_discovery_survives_txse() -> None:
    """Session 3a: real ``/v2/assets`` discovery survives TXSE/NYSEARCA."""
    from src.universe import discover_us_equity_candidates

    symbols = discover_us_equity_candidates()
    assert len(symbols) >= 1000, f"Expected >=1000 US equities, got {len(symbols)}"
    assert "AAPL" in symbols
    assert "MSFT" in symbols
    assert "SPY" in symbols
    assert "SH" not in symbols
    assert "SQQQ" not in symbols


def test_live_session3_alpaca_batched_bars_fetch() -> None:
    """Session 3b: batched multi-symbol daily bars from the real data API."""
    from src.data import fetch_bars_batch

    wanted = ["AAPL", "MSFT", "NVDA", "SPY", "QQQ"]
    bars = fetch_bars_batch(wanted, lookback_days=90, timeframe="1Day", sleeper=lambda _: None)
    assert set(bars.keys()) == set(wanted), f"Missing symbols: {set(wanted) - set(bars.keys())}"
    for sym in wanted:
        frame = bars[sym]
        assert not frame.empty, f"No bars for {sym}"
        assert "close" in frame.columns
        assert bool((frame["close"] > 0).all()), f"Non-positive close for {sym}"
        assert float(frame["close"].iloc[-1]) > 0


def test_live_session3_sec_form4_bounded_and_shares_and_full_ontology() -> None:
    """Session 3c: bounded Form 4, shares outstanding, full SEC ontology."""
    from src.intel.connectors.sec_edgar import (
        SecFetchResult,
        fetch_form4_purchases,
        fetch_sec_shares_outstanding,
    )
    from src.intel.ontology import Ontology, load_sec_cik_ontology

    now = datetime.now(timezone.utc)
    started = time.monotonic()
    res = fetch_form4_purchases(
        cik="0000320193",
        since_days=30,
        max_filings=5,
        delay_seconds=0.15,
        retrieved_at=now,
    )
    elapsed = time.monotonic() - started
    assert isinstance(res, SecFetchResult)
    assert elapsed < 120, f"Form 4 fetch hung: {elapsed:.1f}s"
    assert not any("submissions" in str(e).lower() for e in res.errors), (
        f"Fatal submissions errors: {res.errors}"
    )

    shares, share_errors = fetch_sec_shares_outstanding(
        "0000320193", as_of=now, delay_seconds=0.0
    )
    assert shares is not None and float(shares) > 1_000_000_000, (
        f"AAPL shares unexpected: {shares!r} errors={share_errors}"
    )
    assert share_errors == (), f"Shares errors: {share_errors}"

    # Full SEC company_tickers.json load (real internet, read-only GET).
    from src.intel.connectors.sec_edgar import SecEdgarConnector

    headers = {"User-Agent": SecEdgarConnector()._user_agent()}
    resp = requests.get(
        "https://www.sec.gov/files/company_tickers.json", headers=headers, timeout=60
    )
    assert resp.status_code == 200, f"company_tickers HTTP {resp.status_code}"
    payload = resp.json()
    assert isinstance(payload, dict) and payload, "Empty company_tickers payload"

    ontology = load_sec_cik_ontology(
        payload,
        base_ontology=Ontology(entities=()),
        min_market_cap_usd=None,
        max_market_cap_usd=None,
    )
    assert len(ontology.entities) >= 5000, (
        f"Expected >=5000 entities, got {len(ontology.entities)}"
    )
    aapl_entities = [e for e in ontology.entities if e.ticker == "AAPL"]
    assert aapl_entities, "AAPL missing from loaded ontology"
    assert any(str(e.cik) == "0000320193" for e in aapl_entities), (
        f"AAPL CIK mapping wrong: {[(e.ticker, e.cik) for e in aapl_entities]}"
    )
    # Raw SEC source must agree (defense in depth against silent truncation).
    raw = json.dumps(payload)
    assert "AAPL" in raw and "320193" in raw


def test_live_session4_polymarket_broad_discovery_book_negrisk_and_resolution(
    tmp_path: Path,
) -> None:
    """Stage 4: PM broad discovery, live CLOB book, settlement, and kappa learning."""
    import dataclasses
    import math
    import urllib.request
    from datetime import timedelta

    import ops.venues_paper_runner as runner
    from src.intel.recorder import BookSnapshot
    from src.primitives import parse_utc_iso
    from src.venues.pm_velocity_engine import learn_kappa_from_resolved
    from src.venues.polymarket_paper import (
        MarketMeta,
        PolymarketPaperEngine,
        parse_gamma_market_resolution,
        poll_resolved_polymarket_positions,
        validate_polymarket_url,
    )

    now = datetime.now(timezone.utc)
    markets = runner._discover_pm_markets(limit=50)
    assert len(markets) >= 10, f"Expected >=10 PM markets, got {len(markets)}"
    valid_close_times = 0
    for mkt in markets:
        assert isinstance(mkt.get("market_id"), str) and mkt["market_id"].strip()
        assert isinstance(mkt.get("token_id"), str) and mkt["token_id"].strip()
        assert isinstance(mkt.get("question"), str) and mkt["question"].strip()
        assert not any(
            "price" in str(k).lower() or "odds" in str(k).lower() for k in mkt
        ), f"Discovery payload leaks price/odds: {list(mkt)!r}"
        if parse_utc_iso(mkt.get("close_time")) is not None:
            valid_close_times += 1
    assert valid_close_times >= 1, "No valid close_time found across discovered PM markets"

    fetcher = runner.PolymarketReadOnlyBookFetcher()
    book: BookSnapshot | None = None
    book_market_id = ""
    last_book_error: Exception | None = None
    for mkt in markets[:10]:
        try:
            candidate = fetcher.fetch_book(
                mkt["token_id"], market_id=mkt["market_id"], now=now
            )
        except Exception as exc:  # noqa: BLE001
            last_book_error = exc
            continue
        book = candidate
        book_market_id = mkt["market_id"]
        break
    assert book is not None, f"No live PM book in first 10: {last_book_error!r}"
    assert book.venue == "polymarket"
    assert book.market_id == book_market_id
    assert len(book.bids) + len(book.asks) > 0, "PM book has no visible depth"
    if book.bids and book.asks:
        assert book.bids[0][0] < book.asks[0][0], "PM book is crossed"

    def _gamma_json_get(url: str, timeout: float = 15.0):
        validate_polymarket_url(url)
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "financeBot-venues/2.0", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    candidate_ids: list[str] = []
    candidate_raw: dict[str, dict] = {}
    for order_col in ("volumeNum", "updatedAt"):
        closed_url = (
            "https://gamma-api.polymarket.com/markets"
            f"?closed=true&order={order_col}&ascending=false&limit=20"
        )
        rows = _gamma_json_get(closed_url, 15.0)
        assert isinstance(rows, list) and len(rows) > 0
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            parsed = parse_gamma_market_resolution(raw)
            if parsed is None or parsed[0] not in (0, 1):
                continue
            mid = str(raw.get("id") or "").strip()
            if not mid or mid in candidate_raw:
                continue
            candidate_raw[mid] = raw
            candidate_ids.append(mid)
            if len(candidate_ids) >= 8:
                break
        if candidate_ids:
            break
    assert len(candidate_ids) > 0, "No decisively resolved closed candidates"

    polled = poll_resolved_polymarket_positions(
        candidate_ids, transport=_gamma_json_get
    )
    assert len(polled) >= 1, f"poll_resolved confirmed none of {candidate_ids!r}"
    resolved_mid, (resolved_outcome, resolved_at) = next(iter(polled.items()))
    assert resolved_outcome in (0, 1)

    resolved_raw = candidate_raw[resolved_mid]
    resolved_meta = MarketMeta(
        market_id=resolved_mid,
        question=str(resolved_raw.get("question") or resolved_mid),
        resolution_rules=str(resolved_raw.get("description") or "Standard Polymarket resolution."),
        close_time=now + timedelta(days=30),
        cluster_id=str(resolved_raw.get("category") or "other"),
        yes_token_id=f"tok:{resolved_mid}",
        category=str(resolved_raw.get("category") or "other"),
    )
    for field_info in dataclasses.fields(resolved_meta):
        assert "price" not in field_info.name and "odds" not in field_info.name

    engine = PolymarketPaperEngine(
        blind_log_path=tmp_path / "polymarket_blind_log.jsonl",
        scoring_db_path=tmp_path / "scoring.db",
        positions_db_path=tmp_path / "polymarket_positions.db",
    )
    try:
        engine.estimate_blind(
            resolved_meta,
            probability=0.90,
            lower_bound=0.80,
            rationale="live session4 verification blind estimate",
            evidence_event_ids=(),
            model_or_rule="live-session4-test",
            decided_at=now - timedelta(hours=1),
        )
        synthetic_book = BookSnapshot(
            venue="polymarket",
            market_id=resolved_mid,
            exchange_ts=now,
            received_at=now,
            bids=((0.35, 5000.0),),
            asks=((0.40, 5000.0),),
            checksum=f"live-session4:{resolved_mid}",
            raw_hash=f"live-session4:{resolved_mid}",
        )
        positions = engine.on_book(
            synthetic_book,
            now=now,
            equity_usd=10_000.0,
            requested_notional_usd=400.0,
            intel_cost_usd=0.0,
        )
        assert len(positions) == 1, f"Expected 1 throwaway position, got {len(positions)}"
        scores = engine.on_resolution(
            resolved_mid, resolved_outcome, resolved_at=resolved_at or now
        )
        assert len(scores) >= 1
        assert engine.scoring_ledger.count() == 1
        kappa = learn_kappa_from_resolved(engine.scoring_ledger.all_scores())
        assert isinstance(kappa, float) and math.isfinite(kappa) and 0.0 <= kappa <= 1.0
    finally:
        engine.close()
    assert (tmp_path / "scoring.db").is_file()


def test_live_session4_kalshi_broad_discovery_orderbook_candlesticks_and_matcher() -> None:
    """Stage 4: Kalshi open discovery, orderbook, candlesticks, and NegRisk/parity scanners."""
    from datetime import timedelta

    from src.venues.kalshi_paper import KalshiPaperCollector
    from src.venues.pm_arb_scanner import (
        PartitionLeg,
        evaluate_cross_venue_parity,
        scan_negrisk_partition,
    )

    now = datetime.now(timezone.utc)
    collector = KalshiPaperCollector()
    payload = collector.get_json(
        collector._url("/trade-api/v2/markets", {"status": "open", "limit": 100})
    )
    k_markets = payload.get("markets") or []
    assert len(k_markets) >= 20, f"Expected >=20 open Kalshi markets, got {len(k_markets)}"
    for entry in k_markets[:20]:
        assert isinstance(entry.get("ticker"), str) and entry["ticker"].strip()
        assert isinstance(entry.get("title"), str) and entry["title"].strip()

    book = None
    book_ticker = ""
    last_book_error: Exception | None = None
    for entry in k_markets[:30]:
        ticker = str(entry["ticker"])
        try:
            candidate = collector.fetch_orderbook_snapshot(ticker, received_at=now)
        except Exception as exc:  # noqa: BLE001
            last_book_error = exc
            continue
        if len(candidate.bids) + len(candidate.asks) > 0:
            book = candidate
            book_ticker = ticker
            break
    assert book is not None, f"No non-empty live Kalshi book in first 30: {last_book_error!r}"
    assert book.venue == "kalshi"
    assert book.market_id == book_ticker
    if book.bids and book.asks:
        assert book.bids[0][0] < book.asks[0][0], "Kalshi book is crossed"

    candles_payload = None
    last_candle_error: Exception | None = None
    candles_ticker = ""
    for entry in k_markets[:10]:
        ticker = str(entry["ticker"])
        series = str(entry.get("event_ticker") or ticker.split("-", 1)[0]).split("-", 1)[0]
        try:
            candidate = collector.get_candlesticks(
                ticker,
                series_ticker=series,
                start_ts=int((now - timedelta(days=7)).timestamp()),
                end_ts=int(now.timestamp()),
                period_interval=1440,
            )
        except Exception as exc:  # noqa: BLE001
            last_candle_error = exc
            continue
        if isinstance(candidate, dict) and "candlesticks" in candidate:
            candles_payload = candidate
            candles_ticker = ticker
            break
        last_candle_error = ValueError(f"missing candlesticks key: {candidate!r}")
    assert candles_payload is not None, (
        f"No live Kalshi candlesticks in first 10: {last_candle_error!r} "
        f"ticker={candles_ticker!r}"
    )
    assert isinstance(candles_payload["candlesticks"], list)

    legs = (
        PartitionLeg(market_id="m1", vwap_ask=0.40),
        PartitionLeg(market_id="m2", vwap_ask=0.45, is_other=True),
    )
    negrisk = scan_negrisk_partition(
        legs,
        t_days=1.0,
        exhaustive=True,
    )
    assert negrisk is not None and negrisk.edge_ratio > 0.0
    parity = evaluate_cross_venue_parity(
        vwap_a=0.45,
        fee_a=0.0,
        vwap_b=0.46,
        fee_b=0.0,
        contracts=10.0,
        t_days=2.0,
        receipt=None,
        market_a_id="pm-1",
        market_b_id=book_ticker,
    )
    assert parity is None


def test_live_session4_hyperliquid_discovery_spots_candles_and_hl_cycle(
    tmp_path: Path,
) -> None:
    """Stage 4: HL $5M+ discovery, spot, funding, candles, full 2A/2B/2C."""
    import math
    import sqlite3

    from src.venues.hl_offensive_engine import build_tsmom_context_from_candles
    from src.venues.hyperliquid_paper import (
        HyperliquidReadOnlyCollector,
        funding_ema_24h_apr,
        funding_ema_72h_apr,
    )

    import ops.venues_paper_runner as runner

    now = datetime.now(timezone.utc)
    collector = HyperliquidReadOnlyCollector()
    coins = collector.discover_liquid_coins(min_oi_usd=5_000_000.0)
    assert len(coins) >= 20, f"Expected >=20 HL coins, got {len(coins)}"
    for major in ("BTC", "ETH", "SOL", "HYPE"):
        assert major in coins, f"{major} missing from liquid coins {coins!r}"

    spots = collector.fetch_spot_market_prices()
    for major, floor in (("BTC", 1000.0), ("ETH", 100.0), ("SOL", 1.0), ("HYPE", 0.1)):
        assert major in spots, f"Spot price missing for {major}"
        price = float(spots[major])
        assert math.isfinite(price) and price > floor, (
            f"Spot price unrealistic for {major}: {price!r}"
        )

    snapshots = collector.fetch_snapshots(symbols=("BTC", "ETH"))
    assert len(snapshots) == 2, f"Expected 2 snapshots, got {len(snapshots)}"
    for snapshot in snapshots:
        assert float(snapshot.mark_price) > 0.0, (
            f"mark_price not positive for {snapshot.symbol}"
        )
        assert math.isfinite(float(snapshot.funding_apr)), (
            f"funding_apr not finite for {snapshot.symbol}"
        )
        if snapshot.book.bids and snapshot.book.asks:
            assert snapshot.book.bids[0][0] < snapshot.book.asks[0][0], (
                f"{snapshot.symbol} book is crossed"
            )

    end_ms = int(now.timestamp() * 1000)
    funding_points = collector.fetch_funding_history(
        "BTC", start_ms=end_ms - 80 * 3600_000, end_ms=end_ms
    )
    assert len(funding_points) > 0, "Live BTC funding history empty"
    ema_24h = funding_ema_24h_apr(funding_points)
    ema_72h = funding_ema_72h_apr(funding_points)
    assert ema_24h is not None and math.isfinite(float(ema_24h)), (
        f"funding_ema_24h invalid: {ema_24h!r}"
    )
    assert ema_72h is not None and math.isfinite(float(ema_72h)), (
        f"funding_ema_72h invalid: {ema_72h!r}"
    )

    candles = collector.fetch_candles(
        "BTC", interval="1d", start_ms=end_ms - 100 * 24 * 3600_000, end_ms=end_ms
    )
    assert len(candles) >= 61, f"Expected >=61 BTC candles, got {len(candles)}"
    context = build_tsmom_context_from_candles(candles)
    assert context is not None, "build_tsmom_context_from_candles returned None"
    assert float(context["atr_bps"]) > 0.0, f"atr_bps invalid: {context!r}"
    assert math.isfinite(float(context["r_20"])), "r_20 not finite"
    assert math.isfinite(float(context["r_60"])), "r_60 not finite"
    assert float(context["sigma_ann"]) > 0.0, "sigma_ann not positive"
    assert len(context["bars"]) > 0, "tsmom bars empty"

    # SPEC-W7-07k: FULL discovered universe through per-coin isolated fetch.
    # >=95% of ALL live discovered coins must return valid snapshots with
    # zero batch abort, and every mixed-case wire coin must succeed on
    # l2Book, fundingHistory, and candleSnapshot with verbatim wire names.
    full_snapshots, full_errors = collector.fetch_snapshots_isolated(symbols=coins)
    assert len(full_snapshots) + len(full_errors) == len(coins), (
        f"isolated coverage {len(full_snapshots)}+{len(full_errors)} != {len(coins)}"
    )
    success_rate = (len(full_snapshots) / len(coins)) if coins else 0.0
    assert success_rate >= 0.95, (
        f"Isolated success {len(full_snapshots)}/{len(coins)}={success_rate:.3f} < 0.95; "
        f"errors={full_errors!r}"
    )
    assert set(s.symbol for s in full_snapshots) <= set(coins)
    healthy_symbols = {s.symbol for s in full_snapshots}
    mixed_case_coins = [c for c in coins if c != c.upper()]
    for mixed_coin in mixed_case_coins:
        assert mixed_coin in healthy_symbols, (
            f"Mixed-case coin {mixed_coin!r} missing from isolated success; "
            f"errors={full_errors!r}"
        )
        mixed_funding = collector.fetch_funding_history(
            mixed_coin, start_ms=end_ms - 80 * 3600_000, end_ms=end_ms
        )
        assert len(mixed_funding) > 0, f"Live {mixed_coin} funding history empty"
        assert all(p.coin == mixed_coin for p in mixed_funding), (
            f"Funding coin mangled for {mixed_coin!r}"
        )
        mixed_candles = collector.fetch_candles(
            mixed_coin,
            interval="1d",
            start_ms=end_ms - 10 * 24 * 3600_000,
            end_ms=end_ms,
        )
        assert len(mixed_candles) > 0, f"Live {mixed_coin} candles empty"

    from src.venues.hl_offensive_engine import HlOffensivePaperEngine

    hl_engine = HlOffensivePaperEngine(
        state_path=tmp_path / "hl_paper.db",
        hl_capital_usd=3000.0,
    )
    hl_state = runner._fresh_state()
    try:
        summary = runner.run_hl_cycle(
            state=hl_state,
            hl_engine=hl_engine,
            collector=collector,
            routed_carry_usd=1500.0,
            routed_tsmom_usd=1500.0,
            now=now,
        )
    finally:
        hl_engine.close()
    assert summary["snapshots"] >= 3, f"snapshots {summary['snapshots']} < 3"
    assert (tmp_path / "hl_paper.db").is_file()


def test_live_session4_end_to_end_runner_cycle_and_engine3_live_ledger_export(
    tmp_path: Path, monkeypatch
) -> None:
    """Stage 4: bounded live run_once + Engine 3 Alpaca ledger export & tournament."""
    import math

    import ops.offensive_tournament as offensive_tournament
    import ops.venues_paper_runner as runner
    from src.account_sync import AccountActivitySync
    from src.accounting import AccountingLedger

    monkeypatch.setenv("FINANCEBOT_PM_LLM_ENABLED", "false")
    orig_discover = runner._discover_pm_markets
    monkeypatch.setattr(
        runner,
        "_discover_pm_markets",
        lambda limit=5, **kw: orig_discover(limit=min(int(limit), 5), **kw),
    )

    result = runner.run_once(models_dir=tmp_path, equity_usd=10_000.0)
    assert result["cycles"] == 1, f"run_once cycles failed: {result!r}"
    assert result["hl"]["snapshots"] >= 1, f"run_once HL empty: {result!r}"
    assert (tmp_path / "venues_runner_state.json").is_file()
    assert (tmp_path / "hl_paper.db").is_file()
    assert (tmp_path / "scoring.db").is_file()
    assert (tmp_path / "polymarket_positions.db").is_file()

    sync = AccountActivitySync.from_env(paper=True, min_delay_seconds=0.1)
    scope = sync.resolve_scope_without_ledger()
    ledger_path = tmp_path / f"account_ledger.paper-{scope.account_id}.db"
    ledger = AccountingLedger(
        ledger_path,
        scope,
        sync.account_cash(),
        datetime.now(timezone.utc),
        empty_start_confirmed=True,
    )
    sync.attach_ledger(ledger)
    sync_result = sync.sync_once(page_size=100)
    assert sync_result.complete is True
    assert ledger_path.exists()

    now = datetime.now(timezone.utc)
    ledger_ro = AccountingLedger.open_readonly(ledger_path)
    try:
        evidence = ledger_ro.trading_evidence(now=now)
        expected_pnl = float(evidence.trading_pnl)
    finally:
        ledger_ro.close()
    assert math.isfinite(expected_pnl)

    scorecard = offensive_tournament.build_scorecard(tmp_path, now=now)
    assert scorecard.engines["3"]["status"] == "ok"
    corrupt_count = sum(1 for l in scorecard.ledgers if l.status == "corrupt")
    assert corrupt_count == 0, f"Corrupt ledgers in scorecard: {scorecard.ledgers!r}"


def test_live_session4_pm_ai_forecaster_and_rule_auditor_capped(
    tmp_path: Path, monkeypatch
) -> None:
    """Stage 4: capped live OpenRouter forecaster + auditor ($0.05 ledger)."""
    import math
    from decimal import Decimal

    import config
    import ops.venues_paper_runner as runner
    from src.llm.digestor import build_default_llm_service
    from src.llm.ledger import BudgetLedger
    from src.llm.prompts import build_pm_forecaster_prompt, build_pm_rule_auditor_prompt
    from src.venues.kalshi_paper import KalshiPaperCollector
    from src.venues.pm_arb_scanner import RuleEquivalenceReceipt

    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_USD", Decimal("0.05"))
    BudgetLedger(tmp_path / "llm_budget_ledger.db", daily_limit_usd=Decimal("0.05")).close()
    now = datetime.now(timezone.utc)

    pm_markets = runner._discover_pm_markets(limit=5)
    assert len(pm_markets) >= 1, f"Expected >=1 PM market, got {len(pm_markets)}"
    pm_mkt = pm_markets[0]
    kalshi_payload = KalshiPaperCollector().get_json(
        KalshiPaperCollector()._url("/trade-api/v2/markets", {"status": "open", "limit": 5})
    )
    k_markets = kalshi_payload.get("markets") or []
    assert len(k_markets) >= 1, "Expected >=1 open Kalshi market"
    k_mkt = k_markets[0]

    svc = build_default_llm_service(
        ledger_path=tmp_path / "llm_budget_ledger.db",
        daily_budget_usd=Decimal("0.05"),
        agy_enabled=False,
    )
    f_prompt = build_pm_forecaster_prompt(
        pm_mkt["question"],
        "Live read-only verification context from public Polymarket metadata.",
        as_of=now,
    )
    f_res = svc.call(
        "pm_forecaster",
        f_prompt,
        deterministic_fallback=lambda: {"p_yes": 0.5, "rationale": "fallback"},
    )
    assert f_res.ok is True and isinstance(f_res.data, dict)
    assert f_res.source != "deterministic", f"Forecaster degraded: {f_res!r}"
    p_yes = float(f_res.data["p_yes"])
    assert math.isfinite(p_yes) and 0.0 <= p_yes <= 1.0

    a_prompt = build_pm_rule_auditor_prompt(
        {
            "question": pm_mkt["question"],
            "close_time": str(pm_mkt.get("close_time") or "unspecified"),
        },
        {
            "title": str(k_mkt.get("title") or k_mkt["ticker"]),
            "close_time": str(k_mkt.get("close_time") or "unspecified"),
        },
        as_of=now,
    )
    a_res = svc.call(
        "pm_rule_auditor",
        a_prompt,
        deterministic_fallback=lambda: {
            "equivalent": False,
            "source_match": False,
            "deadline_match": False,
            "threshold_match": False,
            "rationale": "fallback",
        },
    )
    assert a_res.ok is True and isinstance(a_res.data, dict)
    assert a_res.source != "deterministic", f"Auditor degraded: {a_res!r}"
    receipt = RuleEquivalenceReceipt.from_auditor_output(
        a_res.data,
        market_a_id=pm_mkt["market_id"],
        market_b_id=str(k_mkt["ticker"]),
    )
    assert isinstance(receipt, RuleEquivalenceReceipt)

    ledger_check = BudgetLedger(
        tmp_path / "llm_budget_ledger.db", daily_limit_usd=Decimal("0.05")
    )
    try:
        final_totals = ledger_check.day_totals(ledger_check.current_day())
        assert final_totals.call_count >= 2
        assert 0.0 <= float(final_totals.spent_usd) < 0.05
    finally:
        ledger_check.close()


# ---------------------------------------------------------------------------
# Session 5 (SPEC-W7-07f): System 1, catalyst verdicts, capital router, AGY
# ---------------------------------------------------------------------------


def test_live_session5_system1_decisions_api_ledger_and_killswitch(
    tmp_path: Path,
) -> None:
    """Stage 5: live SystemOneClient decisions + $0.05 ledger + kill switch."""
    import math
    from decimal import Decimal

    from src.system1.client import (
        SystemOneClient,
        resolve_openrouter_api_key,
    )
    from src.system1.kill_switch import SystemOneKillSwitch
    from src.system1.ledger import SystemOneBudgetLedger
    from src.system1.rubrics import build_rubric_request

    now = datetime.now(timezone.utc)
    ledger_path = tmp_path / "system1_budget_ledger.db"
    ledger = SystemOneBudgetLedger(ledger_path, daily_limit_usd=Decimal("0.05"))
    kill = SystemOneKillSwitch(
        kill_file_path=tmp_path / "system1_kill",
        ledger=ledger,
        enabled=True,
        env_kill_switch=False,
    )
    assert kill.is_engaged() is False, "Kill switch engaged before live call"
    client = SystemOneClient(ledger=ledger, kill_switch=kill)
    request = build_rubric_request(
        "catalyst_direction",
        {
            "symbol": "AAPL",
            "event_id": "live-session5-probe",
            "source_url": "https://www.sec.gov/",
            "event_time": now.isoformat(),
            "available_at": now.isoformat(),
            "title": "Live read-only probe",
            "body": "Earnings-related 8-K evidence for direction classification.",
            "items": ["2.02"],
        },
    )
    response = client.decide(request)
    assert response.choice in ("bullish_catalyst", "bearish_catalyst", "abstain"), (
        f"Live choice invalid: {response.choice!r}"
    )
    assert set(response.choice_probabilities) == set(request.choices), (
        f"Probability keys mismatch: {response.choice_probabilities!r}"
    )
    for value in response.choice_probabilities.values():
        assert math.isfinite(float(value)) and 0.0 <= float(value) <= 1.0, (
            f"Non-finite probability: {value!r}"
        )
    assert abs(sum(response.choice_probabilities.values()) - 1.0) <= 0.02, (
        f"Probabilities do not sum to ~1.0: {response.choice_probabilities!r}"
    )
    assert response.usage.input_tokens >= 0 and response.usage.output_tokens >= 0
    totals = ledger.day_totals()
    assert totals.call_count >= 1, f"No ledger call recorded: {totals!r}"
    assert float(totals.spent_usd) < 0.05, f"Capped spend exceeded: {totals!r}"
    assert float(totals.spent_usd) >= 0.0
    assert ledger_path.is_file()
    assert kill.is_engaged() is False, "Kill switch tripped on a valid live response"
    # Zero secret leakage: the resolved key must not appear in the
    # response payload or in the ledger bytes.
    api_key = resolve_openrouter_api_key()
    assert api_key and api_key not in str(response.raw)
    assert api_key not in str(response)
    assert api_key.encode() not in ledger_path.read_bytes()


def test_live_session5_tactical_executor_system1_gate_and_catalysts_readonly(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Stage 5: production gate + live Alpaca snapshots + live SEC 8-K verdicts."""
    import math
    import sqlite3
    from decimal import Decimal
    from types import SimpleNamespace

    import pandas as pd

    import config
    import run_bot
    from src.broker import Broker
    from src.data import FeatureSnapshot
    from src.intel.connectors.sec_edgar import fetch_8k_events
    from src.system1.calibration import ReliabilityCalibrator
    from src.system1.triggers import TriggerController

    now = datetime.now(timezone.utc)

    # Real live read-only Alpaca market snapshots (zero orders).
    broker = Broker()
    snapshots = broker.get_market_snapshots(["AAPL"])
    assert "AAPL" in snapshots, f"No live AAPL snapshot: {snapshots!r}"
    aapl_snap = snapshots["AAPL"]
    minute_bar = aapl_snap.get("minute_bar") or {}
    live_price = float(minute_bar.get("close") or 0.0)
    assert math.isfinite(live_price) and live_price > 0.0, (
        f"Live AAPL price invalid: {aapl_snap!r}"
    )
    quote = aapl_snap.get("quote") or {}
    if quote:
        assert float(quote["bid"]) > 0.0 and float(quote["ask"]) >= float(quote["bid"])

    # Real live SEC EDGAR material 8-K filings (read-only GET).
    sec_result = fetch_8k_events(
        cik="0000320193",
        entity_id="equity:US:AAPL",
        delay_seconds=0.15,
        retrieved_at=now,
    )
    assert len(sec_result.events) >= 1, (
        f"No live SEC 8-K events: errors={sec_result.errors!r}"
    )
    relevant = [
        event
        for event in sec_result.events
        if set(event.raw.get("items", ())) & {"2.02", "1.01", "2.01", "5.02"}
    ]
    assert len(relevant) >= 1, (
        f"No live PEAD/material 8-K among {len(sec_result.events)} events"
    )
    relevant = sorted(relevant, key=lambda e: e.available_at, reverse=True)[:2]
    for event in relevant:
        assert event.source == "sec_8k"
        assert event.available_at <= now
        assert event.url and event.url.startswith("https://www.sec.gov/")

    # Persist the real filings into a throwaway intel DB under tmp_path.
    intel_db = tmp_path / "intel_store.db"
    con = sqlite3.connect(str(intel_db))
    con.execute(
        "CREATE TABLE events (event_id TEXT, source TEXT, event_time TEXT, "
        "available_at TEXT, entity_ids TEXT, title TEXT, body TEXT, raw TEXT, url TEXT)"
    )
    for event in relevant:
        con.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)",
            (
                event.event_id,
                event.source,
                event.event_time.isoformat(),
                event.available_at.isoformat(),
                json.dumps(list(event.entity_ids)),
                event.title,
                event.body,
                json.dumps(dict(event.raw)),
                event.url,
            ),
        )
    con.commit()
    con.close()

    # Real production gate via run_bot.build_system1_gate ($0.05 tmp ledger).
    monkeypatch.setattr(config, "SYSTEM1_ENABLED", True, raising=False)
    ledger_path = tmp_path / "system1_budget_ledger.db"
    gate = run_bot.build_system1_gate(
        enabled=True,
        ledger_path=str(ledger_path),
        kill_file_path=str(tmp_path / "system1_kill"),
        daily_budget_usd=Decimal("0.05"),
    )
    assert gate is not None, "build_system1_gate returned None on live credentials"
    assert isinstance(gate.triggers_provider, TriggerController)
    assert isinstance(gate.calibrator, ReliabilityCalibrator)
    assert str(ledger_path).startswith(str(tmp_path))
    # Disabled factory creates nothing.
    disabled_ledger = tmp_path / "disabled_ledger.db"
    assert run_bot.build_system1_gate(
        enabled=False, ledger_path=str(disabled_ledger)
    ) is None
    assert not disabled_ledger.exists()

    class _LivePriceStore:
        def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
            rows = {
                sym: {
                    "last_price": live_price,
                    "price_age_seconds": 0.0,
                    "bid": float(quote.get("bid", live_price * 0.9995)) if quote else live_price * 0.9995,
                    "ask": float(quote.get("ask", live_price * 1.0005)) if quote else live_price * 1.0005,
                    "quote_age_seconds": 0.0,
                    "spread_bps": 5.0,
                    "vwap_distance": 0.0,
                    "order_flow_imbalance": 0.0,
                    "volume_percentile": 0.5,
                    "atr_14": 2.0,
                }
                for sym in symbols
            }
            return FeatureSnapshot(
                frame=pd.DataFrame.from_dict(rows, orient="index"),
                as_of=as_of,
                horizon="intraday",
                lineage={},
            )

    class _ValidRegistry:
        def verify(self, required_roles):
            return None

    from src.fifo import FIFOInventory
    from src.guardrails import RiskLimits, RiskStateMachine
    from src.portfolio_manager import PortfolioManager
    from src.tactical_executor import TacticalExecutor
    from tests.conftest import MockBroker

    mock_broker = MockBroker(equity=10000.0, cash=10000.0)
    executor = TacticalExecutor(
        strategist=SimpleNamespace(config=SimpleNamespace(core_universe=("AAPL",))),
        portfolio_manager=PortfolioManager(
            broker=mock_broker,
            fifo_inventory=FIFOInventory(),
            state_path=str(tmp_path / "pstate.json"),
            orders_log_path=str(tmp_path / "orders.csv"),
            fills_log_path=str(tmp_path / "fills.csv"),
        ),
        feature_store=_LivePriceStore(),
        risk_machine=RiskStateMachine(
            limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
        ),
        broker=mock_broker,
        model_registry=_ValidRegistry(),
        equity_curve_path=str(tmp_path / "equity_curve.jsonl"),
        system1_gate=gate,
        intel_db_path=str(intel_db),
        digest_briefs_path=str(tmp_path / "briefs.json"),
        sec_market_caps_path=str(tmp_path / "caps.json"),
    )
    inputs = executor._read_catalyst_inputs(now=now)
    printed = capsys.readouterr().out
    payloads = list(inputs["pead_payloads"]) + list(inputs["material_8k_payloads"])
    assert len(payloads) >= 1, f"No live catalyst payloads: {inputs!r}"
    assert any(p.get("s1_verdict") is not None for p in payloads), (
        f"No live System 1 verdict attached: {payloads!r} printed={printed!r}"
    )
    assert "system1 verdict rubric=" in printed, f"No verdict log: {printed!r}"
    for payload in payloads:
        verdict = payload.get("s1_verdict")
        if verdict is None:
            continue
        assert math.isfinite(float(verdict.p_best)) and 0.0 <= float(verdict.p_best) <= 1.0
    ledger_totals = gate.client._ledger.day_totals()
    assert ledger_totals.call_count >= 1
    assert float(ledger_totals.spent_usd) < 0.05, (
        f"Capped spend exceeded: {ledger_totals!r}"
    )

    # Halted kill switch: zero new model calls, abstain verdict.
    calls_before = ledger_totals.call_count
    gate.kill_switch.engage("live-session5-halt-test")
    halted = gate.evaluate_catalyst(
        rubric_id="catalyst_direction",
        state={"symbol": "AAPL", "event_id": "halted-probe"},
        event_id="halted-probe",
        now=now,
    )
    assert halted.action == "abstain" and halted.reason == "kill_switch"
    assert gate.client._ledger.day_totals().call_count == calls_before

    # Disabled executor: fail-closed logs, no verdicts, zero extra calls.
    executor_off = TacticalExecutor(
        strategist=SimpleNamespace(config=SimpleNamespace(core_universe=("AAPL",))),
        portfolio_manager=PortfolioManager(
            broker=mock_broker,
            fifo_inventory=FIFOInventory(),
            state_path=str(tmp_path / "pstate2.json"),
            orders_log_path=str(tmp_path / "orders2.csv"),
            fills_log_path=str(tmp_path / "fills2.csv"),
        ),
        feature_store=_LivePriceStore(),
        risk_machine=RiskStateMachine(
            limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk2.json")
        ),
        broker=mock_broker,
        model_registry=_ValidRegistry(),
        equity_curve_path=str(tmp_path / "equity_curve2.jsonl"),
        system1_gate=None,
        intel_db_path=str(intel_db),
        digest_briefs_path=str(tmp_path / "briefs.json"),
        sec_market_caps_path=str(tmp_path / "caps.json"),
    )
    inputs_off = executor_off._read_catalyst_inputs(now=now)
    printed_off = capsys.readouterr().out
    assert all(
        p.get("s1_verdict") is None
        for p in list(inputs_off["pead_payloads"]) + list(inputs_off["material_8k_payloads"])
    )
    assert "System 1 disabled or unavailable; failing closed" in printed_off


def test_live_session5_capital_router_wired_in_venues_runner(
    tmp_path: Path, monkeypatch
) -> None:
    """Stage 5: live Alpaca truth + capital router allocation driving bounded run_once."""
    import math

    import ops.venues_paper_runner as runner
    from src.broker import Broker, BrokerTruthOk
    from src.capital_router import (
        SLEEVE_HL_CARRY,
        SLEEVE_POLYMARKET,
        VENUE_CAPS,
        allocate_capital,
        venue_totals,
    )

    bundle = Broker().fetch_truth_bundle()
    assert isinstance(bundle, BrokerTruthOk), f"Alpaca truth failed: {bundle!r}"
    assert bundle.equity > 1000.0

    alloc = allocate_capital(bundle.equity, alpaca_graduated=False)
    assert abs(sum(alloc.weights.values()) - 1.0) < 1e-9
    for venue, total in venue_totals(alloc.weights).items():
        assert float(total) <= VENUE_CAPS[venue] + 1e-9
        assert math.isfinite(float(total))
    assert float(alloc.allocations_usd[SLEEVE_HL_CARRY]) > 0.0
    assert float(alloc.allocations_usd[SLEEVE_POLYMARKET]) > 0.0

    orig_discover = runner._discover_pm_markets
    monkeypatch.setattr(
        runner,
        "_discover_pm_markets",
        lambda limit=3, **kw: orig_discover(limit=min(int(limit), 3), **kw),
    )
    result = runner.run_once(models_dir=tmp_path, equity_usd=bundle.equity)
    assert result["cycles"] == 1
    assert result["hl"]["snapshots"] >= 1
    assert (tmp_path / "venues_runner_state.json").is_file()


def test_live_session5_agy_client_permission_fastcheck(
    tmp_path: Path, monkeypatch
) -> None:
    """Stage 5: AgyClient fails fast on missing/non-executable binary."""
    import os
    import shutil
    import subprocess

    from src.llm.agy_client import AgyClient
    from src.llm.models import AgyClientError, ChatRequest

    def _request() -> ChatRequest:
        return ChatRequest(
            model_id="agy/gemini-4-carbon-high",
            messages=(
                {"role": "system", "content": "stable prefix"},
                {"role": "user", "content": "volatile data"},
            ),
            max_tokens=256,
            temperature=0.0,
            response_format={"type": "json_object"},
            json_schema={"type": "object"},
            logprobs=False,
            cache_control=(0,),
            idempotency_key="live-session5-agy",
            reasoning_effort=None,
            timeout_seconds=90.0,
        )

    def _boom(*args, **kwargs):
        raise AssertionError("subprocess.run must not be spawned for a bad binary")

    monkeypatch.setattr(subprocess, "run", _boom)

    # Missing explicit path: fail fast, zero subprocess spawn.
    missing = AgyClient(agy_bin=str(tmp_path / "agy-missing"))
    with pytest.raises(AgyClientError) as excinfo:
        missing.chat(_request())
    assert "agy binary not found" in str(excinfo.value)
    assert excinfo.value.retryable is True

    # Non-executable file: fail fast via os.access, zero subprocess spawn.
    noexec = tmp_path / "agy-noexec"
    noexec.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    noexec.chmod(0o644)
    assert os.path.isfile(str(noexec)) and not os.access(str(noexec), os.X_OK)
    client_noexec = AgyClient(agy_bin=str(noexec))
    with pytest.raises(AgyClientError) as excinfo2:
        client_noexec.chat(_request())
    assert "agy binary not executable" in str(excinfo2.value)

    # Bare missing command name: shutil.which fast-check.
    bare = AgyClient(agy_bin="agy-definitely-missing-session5-xyz")
    with pytest.raises(AgyClientError) as excinfo3:
        bare.chat(_request())
    assert "agy binary not found" in str(excinfo3.value)

    # Real executable on PATH resolves cleanly (no subprocess spawned here).
    real_agy = shutil.which("agy")
    assert real_agy is not None, "Real agy binary not on PATH for live fast-check"
    assert os.path.isfile(real_agy) and os.access(real_agy, os.X_OK)
    default_client = AgyClient(agy_bin="agy")
    assert default_client._resolve_and_check_executable() == real_agy

    # Real 0o755 executable script under tmp_path: end-to-end round-trip
    # with the real subprocess.run (fail-fast block above already proved
    # no spawn for bad binaries).
    monkeypatch.undo()
    script = tmp_path / "agy-real-script"
    script.write_text(
        '#!/bin/sh\nprintf "%s" \'{"result": {"live_probe": true}}\'\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    assert os.path.isfile(str(script)) and os.access(str(script), os.X_OK)
    real_client = AgyClient(agy_bin=str(script), timeout_seconds=30)
    response = real_client.chat(_request())
    assert json.loads(response.content) == {"live_probe": True}


# ---------------------------------------------------------------------------
# Session 6 (SPEC-W7-07g): Polymarket history/fee, OpenRouter, Rule #10
# ---------------------------------------------------------------------------


def test_live_session6_polymarket_prices_history_and_fee_rate() -> None:
    """Stage 6: Polymarket CLOB book, fee-rate, tick-size & prices-history contract."""
    import math
    import urllib.error
    import urllib.request

    import ops.venues_paper_runner as runner
    from src.venues.polymarket_paper import validate_polymarket_url

    def _clob_get_json(url: str, timeout: float = 15.0):
        validate_polymarket_url(url)
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "financeBot-venues/2.0", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    markets = runner._discover_pm_markets(limit=10)
    assert len(markets) >= 1, f"Live PM discovery empty: {markets!r}"
    chosen_token: str | None = None
    book_payload: dict | None = None
    for mkt in markets[:8]:
        token = mkt["token_id"]
        assert isinstance(token, str) and token.strip()
        try:
            cand = _clob_get_json(
                f"https://clob.polymarket.com/book?token_id={token}", 15.0
            )
        except urllib.error.HTTPError:
            continue
        if isinstance(cand, dict) and ((cand.get("bids") or []) or (cand.get("asks") or [])):
            chosen_token = token
            book_payload = cand
            break
    assert chosen_token is not None and book_payload is not None, "No live PM CLOB book found"
    for side in ("bids", "asks"):
        for lvl in book_payload.get(side) or []:
            px = float(lvl["price"])
            sz = float(lvl["size"])
            assert math.isfinite(px) and 0.0 < px < 1.0
            assert math.isfinite(sz) and sz > 0.0

    fee_url = f"https://clob.polymarket.com/fee-rate?token_id={chosen_token}"
    fee_payload = _clob_get_json(fee_url, 15.0)
    assert isinstance(fee_payload, dict) and "base_fee" in fee_payload
    base_fee = fee_payload["base_fee"]
    assert not isinstance(base_fee, bool) and isinstance(base_fee, (int, float))
    assert math.isfinite(float(base_fee)) and float(base_fee) >= 0.0

    tick_url = f"https://clob.polymarket.com/tick-size?token_id={chosen_token}"
    tick_payload = _clob_get_json(tick_url, 15.0)
    assert isinstance(tick_payload, dict) and "minimum_tick_size" in tick_payload
    min_tick = float(tick_payload["minimum_tick_size"])
    assert math.isfinite(min_tick) and 0.0 < min_tick < 1.0

    hist_url = (
        f"https://clob.polymarket.com/prices-history?market={chosen_token}"
        "&interval=1w&fidelity=60"
    )
    try:
        hist_payload = _clob_get_json(hist_url, 15.0)
    except urllib.error.HTTPError as exc:
        assert exc.code == 410, f"Unexpected CLOB prices-history HTTP status: {exc}"
    else:
        for point in hist_payload.get("history") or []:
            prob = float(point["p"])
            assert math.isfinite(prob) and 0.0 <= prob <= 1.0


def test_live_session6_openrouter_sentiment_and_curator_capped(
    tmp_path: Path, monkeypatch
) -> None:
    """Stage 6: live OpenRouter sentiment + curator under a $0.05 cap."""
    import math
    from decimal import Decimal

    import config
    import curate_universe
    import generate_sentiment
    from ops.intel_collector import collect_live_intel
    from src.llm.ledger import BudgetLedger

    repo_root = Path(__file__).resolve().parents[1]
    prod_files = (
        repo_root / "daily_sentiment.json",
        repo_root / "active_universe.json",
        repo_root / "models" / "universe_rationale.json",
    )
    prod_before = {
        path: (path.read_bytes() if path.is_file() else None) for path in prod_files
    }

    ledger_path = tmp_path / "llm_budget_ledger.db"
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_USD", Decimal("0.05"))
    BudgetLedger(ledger_path, daily_limit_usd=Decimal("0.05")).close()

    status = collect_live_intel(
        feature_store_dir=tmp_path / "fs",
        models_dir=tmp_path / "models",
        symbols=["AAPL", "MSFT", "NVDA", "SPY", "QQQ"],
        deadline_seconds=90.0,
    )
    assert status["healthy"] is True, f"Live collector unhealthy: {status!r}"
    headlines_path = tmp_path / "models" / "live_headlines.jsonl"
    assert headlines_path.is_file() and headlines_path.stat().st_size > 0, (
        f"Live headlines missing: {status!r}"
    )

    sentiment_file = tmp_path / "daily_sentiment.json"
    sentiment = generate_sentiment.generate_daily_sentiment(
        symbols=["AAPL", "SPY"],
        headlines_path=headlines_path,
        output_path=sentiment_file,
        ledger_path=ledger_path,
        dry_run=False,
    )
    assert isinstance(sentiment, dict) and "AAPL" in sentiment and "SPY" in sentiment
    for sym in ("AAPL", "SPY"):
        entry = sentiment[sym]
        score = float(entry["score"])
        assert math.isfinite(score) and 1.0 <= score <= 10.0
        assert isinstance(entry.get("reason"), str) and entry["reason"].strip()
    assert sentiment_file.is_file()

    universe_file = tmp_path / "active_universe.json"
    result = curate_universe.curate_universe(
        size=10,
        candidates=[
            "AAPL", "MSFT", "NVDA", "SPY", "QQQ", "AMZN", "JPM", "XOM",
            "GLD", "UNH", "HD", "PG", "KO", "BTC/USD", "ETH/USD",
        ],
        headlines_path=headlines_path,
        output_path=universe_file,
        ledger_path=ledger_path,
        dry_run=False,
    )
    symbols_out = result["symbols"]
    assert len(symbols_out) >= 6, f"Curator symbols too few: {symbols_out!r}"
    assert universe_file.is_file()

    ledger = BudgetLedger(ledger_path, daily_limit_usd=Decimal("0.05"))
    try:
        totals = ledger.day_totals(ledger.current_day())
        assert totals.call_count >= 1, f"Expected >=1 live ledger call: {totals!r}"
        assert result["source"] in {"openrouter", "agy", "deterministic"}, (
            f"Unexpected curator source: {result!r}"
        )
        assert 0.0 < float(totals.spent_usd) < 0.05, f"Spend out of bounds: {totals!r}"
    finally:
        ledger.close()

    api_key = (
        os.environ.get(config.LLM_API_KEY_ENV, "")
        or os.environ.get("OPENROUTER_API_KEY", "")
        or os.environ.get("OPENAI_API_KEY", "")
    ).strip()
    assert api_key, "OpenRouter API key missing from environment"
    assert api_key not in sentiment_file.read_text(encoding="utf-8")
    assert api_key not in json.dumps(sentiment)
    assert api_key not in json.dumps(result)
    assert api_key.encode() not in ledger_path.read_bytes()

    for path, before in prod_before.items():
        after = path.read_bytes() if path.is_file() else None
        assert after == before, f"Production file mutated: {path}"


def test_live_session6_rule10_wiring_dual_latch_and_systemd_readonly() -> None:
    """Stage 6: Rule #10 wiring, Dual-Latch DISARMED, systemd verify, no leaks."""
    import subprocess

    import config
    from src.venues.live import verify_live_arm

    assert config.PAPER is True, "Live suites must run with FINANCEBOT_PAPER=true"

    armed_env = [
        key
        for key, value in os.environ.items()
        if key.startswith("FINANCEBOT_LIVE_") and key.endswith("_ARMED") and value == "true"
    ]
    assert armed_env == [], f"Active live latches: {armed_env!r}"
    for venue in ("POLYMARKET", "KALSHI", "HYPERLIQUID", "ALPACA"):
        assert os.environ.get(f"FINANCEBOT_LIVE_{venue}_ARMED") != "true", (
            f"Live latch armed: FINANCEBOT_LIVE_{venue}_ARMED"
        )

    pairs = (
        ("1A", "polymarket"),
        ("1B", "polymarket"),
        ("1A", "kalshi"),
        ("2A", "hyperliquid"),
        ("2B", "hyperliquid"),
        ("2C", "hyperliquid"),
        ("3", "alpaca"),
    )
    for engine_id, venue in pairs:
        verdict = verify_live_arm(engine_id, venue)
        assert verdict.armed is False, (
            f"Live arm unexpectedly armed for {engine_id}/{venue}: {verdict!r}"
        )

    repo_root = Path(__file__).resolve().parents[1]
    deploy_dir = repo_root / "deploy"
    units = sorted(str(path) for path in deploy_dir.glob("*.service")) + sorted(
        str(path) for path in deploy_dir.glob("*.timer")
    )
    assert units, "No deploy units found for systemd-analyze verify"
    proc = subprocess.run(
        ["systemd-analyze", "verify", *units],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, (
        f"systemd-analyze verify failed: rc={proc.returncode} "
        f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )

    def _unit(name: str) -> str:
        text = (deploy_dir / name).read_text(encoding="utf-8")
        assert text, f"Deploy unit empty: {name}"
        return text

    bot_unit = _unit("financebot.service")
    assert "/opt/financebot/run_bot.py" in bot_unit and "--engine dual" in bot_unit, (
        "financebot.service must invoke run_bot.py --engine dual"
    )
    assert "OnFailure=financebot-alert@%n.service" in bot_unit
    assert "FINANCEBOT_PAPER=true" in bot_unit, (
        "financebot.service must document FINANCEBOT_PAPER=true"
    )

    venues_unit = _unit("financebot-venues-runner.service")
    assert "/opt/financebot/ops/venues_paper_runner.py" in venues_unit and "--loop" in venues_unit
    assert "Environment=FINANCEBOT_PAPER=true" in venues_unit

    intel_unit = _unit("financebot-intel.service")
    assert "/opt/financebot/ops/intel_collector.py" in intel_unit and "--once" in intel_unit

    watchdog_unit = _unit("financebot-watchdog.service")
    assert "/opt/financebot/ops/watchdog.py" in watchdog_unit and "--once" in watchdog_unit
    assert "FINANCEBOT_WATCHDOG_CHECK_VENUES=true" in watchdog_unit
    assert "FINANCEBOT_WATCHDOG_CHECK_NEWS=true" in watchdog_unit
    assert "FINANCEBOT_WATCHDOG_CHECK_DASHBOARD=true" in watchdog_unit

    dashboard_unit = _unit("financebot-dashboard.service")
    assert "dashboard_v16.py" in dashboard_unit
    assert "ProtectSystem=strict" in dashboard_unit

    for unit_name in ("financebot-curate.service", "financebot-sentiment.service"):
        unit_text = _unit(unit_name)
        assert "OnFailure=financebot-alert@%n.service" in unit_text, unit_name

    leaked = list(repo_root.glob("*.db"))
    assert leaked == [], f"Leaked *.db files in repo root: {leaked!r}"


@pytest.mark.live_data
def test_live_session6_tier_a_primary_and_fallback_estimate_drift_no_halt(
    tmp_path: Path,
) -> None:
    """Stage 6: Tier-A primary estimate drift does not halt Intel.

    A deliberately tiny pre-call reservation forces the real live
    ESTIMATE_DRIFT path (actual > stored_reserved while new_spent stays
    under the throwaway $0.05 cap); the live Tier-A fallback must still
    be callable on the same ledger afterwards. Only a real daily-cap
    breach may trip HALT_INTEL. Zero orders; all DBs under tmp_path.
    """
    from decimal import Decimal

    import config
    from src.llm.client import OpenRouterClient
    from src.llm.ledger import BudgetLedger, DegradationMode, estimate_max_cost_usd
    from src.llm.models import ChatRequest
    from src.llm.router import Router

    route = Router().route_for("digestor")
    primary_spec = route.primary
    fallback_spec = route.fallbacks[0]
    assert primary_spec.provider == "openrouter"
    assert fallback_spec.provider == "openrouter"
    assert primary_spec.tier == "A" and fallback_spec.tier == "A"
    assert primary_spec.model_id != fallback_spec.model_id

    ledger_path = tmp_path / "llm_budget_ledger.db"
    ledger = BudgetLedger(ledger_path, daily_limit_usd=Decimal("0.05"))
    day = ledger.current_day()
    client = OpenRouterClient()

    def _request(spec, call_key: str) -> ChatRequest:
        return ChatRequest(
            model_id=spec.model_id,
            messages=(
                {"role": "system", "content": "You output JSON only."},
                {
                    "role": "user",
                    "content": 'Return exactly {"ok": true} with no other text.',
                },
            ),
            max_tokens=128,
            temperature=0.0,
            response_format={"type": "json_object"},
            json_schema={"type": "object"},
            logprobs=False,
            cache_control=(),
            idempotency_key=f"live-session6-drift-{call_key}",
            reasoning_effort=None,
            timeout_seconds=90.0,
        )

    # Primary: tiny reservation exercises the real ESTIMATE_DRIFT path.
    primary_reservation = ledger.reserve(
        call_id="live-session6-primary",
        role="digestor",
        model_id=primary_spec.model_id,
        max_cost_usd=Decimal("0.000001"),
    )
    # OpenRouterClient.chat returns only on HTTP 200 (non-200 raises),
    # so a returned response with valid JSON content proves HTTP 200.
    primary_response = client.chat(
        _request(primary_spec, "primary"),
        allowed_model_aliases=primary_spec.canonical_aliases,
    )
    assert isinstance(primary_response.content, str)
    parsed_primary = json.loads(primary_response.content)
    assert isinstance(parsed_primary, dict), (
        f"Primary response not valid JSON object: {primary_response.content!r}"
    )
    reconciled1 = ledger.reconcile(
        primary_reservation, usage=primary_response.usage, model=primary_spec
    )
    assert reconciled1.estimate_drift is True, (
        f"Expected estimate drift, got: {reconciled1!r}"
    )
    assert reconciled1.overrun is False, f"Drift must not overrun: {reconciled1!r}"
    assert reconciled1.cost_usd > Decimal("0"), (
        f"Expected positive booked cost: {reconciled1!r}"
    )
    assert ledger.get_mode(day) is DegradationMode.NORMAL

    # Fallback on the SAME ledger: proves the fallback is not locked out
    # after the primary's estimate drift. Reserve a realistic max so the
    # live call reconciles cleanly inside the $0.05 cap.
    fallback_request = _request(fallback_spec, "fallback")
    fallback_max = estimate_max_cost_usd(
        list(fallback_request.messages), 128, fallback_spec
    )
    fallback_reservation = ledger.reserve(
        call_id="live-session6-fallback",
        role="digestor",
        model_id=fallback_spec.model_id,
        max_cost_usd=fallback_max,
    )
    fallback_response = client.chat(
        fallback_request,
        allowed_model_aliases=fallback_spec.canonical_aliases,
    )
    assert isinstance(fallback_response.content, str)
    parsed_fallback = json.loads(fallback_response.content)
    assert isinstance(parsed_fallback, dict), (
        f"Fallback response not valid JSON object: {fallback_response.content!r}"
    )
    reconciled2 = ledger.reconcile(
        fallback_reservation, usage=fallback_response.usage, model=fallback_spec
    )
    assert reconciled2.overrun is False, (
        f"Fallback must not overrun: {reconciled2!r}"
    )
    assert ledger.get_mode(day) is DegradationMode.NORMAL

    totals = ledger.day_totals(day)
    assert totals.call_count == 2, f"Expected 2 ledger calls: {totals!r}"
    assert Decimal("0") < totals.spent_usd < Decimal("0.05"), (
        f"Spend out of bounds: {totals!r}"
    )

    api_key = (
        os.environ.get(config.LLM_API_KEY_ENV, "")
        or os.environ.get("OPENROUTER_API_KEY", "")
        or os.environ.get("OPENAI_API_KEY", "")
    ).strip()
    assert api_key, "OpenRouter API key missing from environment"
    ledger_bytes = ledger_path.read_bytes()
    assert api_key.encode() not in ledger_bytes, (
        "API key leaked into ledger bytes"
    )
