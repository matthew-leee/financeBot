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
    """This live suite must contain zero broker/venue write calls (AST guard)."""
    source = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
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

    _Visitor().visit(tree)
    assert not violations, f"Live suite contains order-write calls: {violations}"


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
    """Stage 4: PM 150-market discovery, live CLOB book, NegRisk, settlement."""
    import dataclasses
    import math
    from datetime import timedelta

    from src.intel.recorder import BookSnapshot
    from src.venues.polymarket_paper import PolymarketPaperEngine
    from src.venues.pm_velocity_engine import learn_kappa_from_resolved

    import ops.venues_paper_runner as runner
    from src.venues.polymarket_paper import parse_gamma_market_resolution

    now = datetime.now(timezone.utc)
    markets, blinds, _partitions = runner.discover_polymarket_markets(
        limit=150, now=now
    )
    assert len(markets) >= 100, f"Expected >=100 PM markets, got {len(markets)}"
    assert len(blinds) == len(markets), (
        f"blind map {len(blinds)} != markets {len(markets)}"
    )
    # MarketMeta must carry zero price/odds fields (blind seam purity).
    _forbidden = {
        "price",
        "odds",
        "outcomeprices",
        "outcome_prices",
        "best_ask",
        "best_bid",
        "mid_price",
        "vwap",
        "last_price",
        "market_prob",
    }
    for market in markets:
        field_names = {field.name for field in dataclasses.fields(market)}
        assert not (field_names & _forbidden), (
            f"MarketMeta leaks price/odds fields: {field_names & _forbidden}"
        )
        state_keys = set(vars(market).keys())
        assert not any(
            "price" in key.lower() or "odds" in key.lower() for key in state_keys
        ), f"MarketMeta state leaks price/odds: {state_keys}"

    # Live CLOB book for one of the first 10 discovered markets.
    token_ids = {market.market_id: market.yes_token_id for market in markets}
    fetcher = runner.PolymarketReadOnlyBookFetcher(token_ids=token_ids)
    book: BookSnapshot | None = None
    book_market_id = ""
    last_book_error: Exception | None = None
    for market in markets[:10]:
        try:
            candidate = fetcher.fetch_book(
                market_id=market.market_id,
                token_id=market.yes_token_id,
                received_at=now,
            )
        except Exception as exc:  # noqa: BLE001 - try next market
            last_book_error = exc
            continue
        book = candidate
        book_market_id = market.market_id
        break
    assert book is not None, f"No live PM book in first 10: {last_book_error!r}"
    assert book.venue == "polymarket"
    assert book.market_id == book_market_id
    assert len(book.bids) + len(book.asks) > 0, "PM book has no visible depth"
    if book.bids and book.asks:
        assert book.bids[0][0] < book.asks[0][0], "PM book is crossed"

    # NegRisk helpers must run cleanly on live active Gamma markets.
    gamma_url = runner._polymarket_gamma_url(100, offset=0)
    gamma_payload = runner._default_gamma_transport(gamma_url, 15.0)
    gamma_candidates = runner._extract_gamma_candidates(gamma_payload)
    assert len(gamma_candidates) > 0, "Live Gamma page empty"
    neg_risk_count = 0
    checked = 0
    for raw in gamma_candidates:
        if not isinstance(raw, dict):
            continue
        checked += 1
        exhaustive = runner._is_exhaustive_negrisk(raw)
        other_leg = runner._is_gamma_other_leg(raw, str(raw.get("id", "")))
        assert isinstance(exhaustive, bool), f"exhaustive not bool: {exhaustive!r}"
        assert isinstance(other_leg, bool), f"other_leg not bool: {other_leg!r}"
        if raw.get("negRisk") is True:
            neg_risk_count += 1
    assert checked > 0, "No live Gamma mappings to check"
    assert neg_risk_count >= 1, "Expected >=1 live negRisk market on Gamma page"

    # Real well-settled closed Gamma markets: batch poll + throwaway
    # settlement. Prefer volumeNum order (past CDN propagation delay) so
    # the single-market endpoint has already flipped closed=True; fall
    # back to updatedAt order if volumeNum yields no settled candidates.
    candidate_ids: list[str] = []
    candidate_map: dict[str, object] = {}

    def _collect_resolved(url: str) -> None:
        payload = runner._default_gamma_transport(url, 15.0)
        candidates = runner._extract_gamma_candidates(payload)
        assert len(candidates) > 0, f"Live closed Gamma page empty for {url}"
        for raw in candidates:
            if len(candidate_ids) >= 8:
                break
            parsed = parse_gamma_market_resolution(raw)
            if parsed is None:
                continue
            outcome, _resolved_ts = parsed
            if outcome not in (0, 1):
                continue
            try:
                meta = runner._sanitize_blind_market_payload(raw)
            except (ValueError, TypeError):
                continue
            if meta.market_id in candidate_map:
                continue
            candidate_map[meta.market_id] = meta
            candidate_ids.append(meta.market_id)

    _collect_resolved(
        "https://gamma-api.polymarket.com/markets"
        "?closed=true&order=volumeNum&ascending=false&limit=20"
    )
    if not candidate_ids:
        _collect_resolved(
            "https://gamma-api.polymarket.com/markets"
            "?closed=true&order=updatedAt&ascending=false&limit=20"
        )
    assert len(candidate_ids) > 0, "No decisively resolved closed candidates"
    polled = runner.poll_resolved_polymarket_positions(
        candidate_ids, transport=runner._default_gamma_transport
    )
    if len(polled) == 0:
        # Single-market CDN may still lag on every volumeNum candidate;
        # retry once with updatedAt-ordered candidates.
        _collect_resolved(
            "https://gamma-api.polymarket.com/markets"
            "?closed=true&order=updatedAt&ascending=false&limit=20"
        )
        polled = runner.poll_resolved_polymarket_positions(
            candidate_ids, transport=runner._default_gamma_transport
        )
    assert len(polled) >= 1, (
        f"poll_resolved confirmed none of {candidate_ids!r}: {polled!r}"
    )
    resolved_mid, (resolved_outcome, resolved_at) = next(iter(polled.items()))
    assert resolved_outcome in (0, 1), (
        f"polled outcome invalid: {resolved_outcome!r}"
    )
    resolved_market = candidate_map[resolved_mid]
    engine = PolymarketPaperEngine(
        blind_log_path=tmp_path / "polymarket_blind_log.jsonl",
        scoring_db_path=tmp_path / "scoring.db",
        positions_db_path=tmp_path / "polymarket_positions.db",
    )
    try:
        engine.estimate_blind(
            resolved_market,
            probability=0.90,
            lower_bound=0.80,
            rationale="live session4 verification blind estimate",
            evidence_event_ids=[],
            model_or_rule="live-session4-test",
            decided_at=now - timedelta(hours=1),
        )
        synthetic_book = BookSnapshot(
            venue="polymarket",
            market_id=resolved_mid,
            exchange_ts=now,
            received_at=now,
            bids=((0.35, 1000.0),),
            asks=((0.40, 1000.0),),
            checksum=f"live-session4:{resolved_mid}",
            raw_hash=f"live-session4:{resolved_mid}",
        )
        positions = engine.on_book(
            synthetic_book,
            now=now,
            equity_usd=10000.0,
            requested_notional_usd=20.0,
            intel_cost_usd=0.0,
        )
        assert len(positions) == 1, f"Expected 1 throwaway position, got {len(positions)}"
        scores = engine.on_resolution(
            resolved_mid, resolved_outcome, resolved_at=resolved_at or now
        )
        assert len(scores) >= 1, f"Expected >=1 score, got {len(scores)}"
        assert engine.scoring_ledger.count() == 1, (
            f"scoring count {engine.scoring_ledger.count()} != 1"
        )
        kappa = learn_kappa_from_resolved(engine.scoring_ledger.all_scores())
        assert isinstance(kappa, float), f"kappa not float: {kappa!r}"
        assert math.isfinite(kappa) and 0.0 <= kappa <= 1.0, (
            f"kappa out of range: {kappa!r}"
        )
    finally:
        engine.close()
    assert (tmp_path / "scoring.db").is_file()


def test_live_session4_kalshi_broad_discovery_orderbook_candlesticks_and_matcher() -> None:
    """Stage 4: Kalshi 150-market discovery, book, candlesticks, matcher."""
    import math
    from datetime import timedelta

    from src.venues.kalshi_paper import KalshiPaperCollector

    import ops.venues_paper_runner as runner

    now = datetime.now(timezone.utc)
    k_meta = runner.discover_kalshi_markets_with_meta(limit=150, now=now)
    assert len(k_meta) >= 50, f"Expected >=50 Kalshi markets, got {len(k_meta)}"
    for entry in k_meta:
        ticker = entry.get("ticker")
        title = entry.get("title")
        close_time = entry.get("close_time")
        assert isinstance(ticker, str) and ticker.strip(), f"Bad ticker: {ticker!r}"
        assert isinstance(title, str) and title.strip(), (
            f"Bad title for {ticker!r}: {title!r}"
        )
        assert isinstance(close_time, datetime), (
            f"close_time not datetime for {ticker!r}: {close_time!r}"
        )
        assert close_time.tzinfo is not None and close_time.utcoffset() is not None, (
            f"close_time not UTC-aware for {ticker!r}: {close_time!r}"
        )

    collector = KalshiPaperCollector()
    book = None
    book_ticker = ""
    last_book_error: Exception | None = None
    for entry in k_meta[:10]:
        ticker = str(entry["ticker"])
        try:
            candidate = collector.fetch_orderbook_snapshot(ticker, received_at=now)
        except Exception as exc:  # noqa: BLE001 - try next ticker
            last_book_error = exc
            continue
        book = candidate
        book_ticker = ticker
        break
    assert book is not None, f"No live Kalshi book in first 10: {last_book_error!r}"
    assert book.venue == "kalshi", f"Kalshi book venue {book.venue!r}"
    assert book.market_id == book_ticker
    assert len(book.bids) + len(book.asks) > 0, "Kalshi book has no visible depth"
    if book.bids and book.asks:
        assert book.bids[0][0] < book.asks[0][0], "Kalshi book is crossed"

    candles_payload = None
    last_candle_error: Exception | None = None
    candles_ticker = ""
    for entry in k_meta[:5]:
        ticker = str(entry["ticker"])
        series = entry.get("series_ticker") or ticker.split("-", 1)[0]
        try:
            candidate = collector.get_candlesticks(
                ticker,
                series_ticker=series,
                start_ts=int((now - timedelta(days=7)).timestamp()),
                end_ts=int(now.timestamp()),
                period_interval=1440,
            )
        except Exception as exc:  # noqa: BLE001 - try next ticker
            last_candle_error = exc
            continue
        if isinstance(candidate, dict) and "candlesticks" in candidate:
            candles_payload = candidate
            candles_ticker = ticker
            break
        last_candle_error = ValueError(f"missing candlesticks key: {candidate!r}")
    assert candles_payload is not None, (
        f"No live Kalshi candlesticks in first 5: {last_candle_error!r} "
        f"ticker={candles_ticker!r}"
    )
    assert "candlesticks" in candles_payload
    assert isinstance(candles_payload["candlesticks"], list), (
        f"candlesticks not list for {candles_ticker!r}"
    )

    pm_markets, _blinds, _partitions = runner.discover_polymarket_markets(
        limit=20, now=now
    )
    assert len(pm_markets) >= 1, "Live PM discovery for matcher empty"
    candidates = runner.match_polymarket_kalshi_candidates(pm_markets, k_meta, now=now)
    assert isinstance(candidates, tuple), f"candidates not tuple: {type(candidates)!r}"
    assert len(candidates) >= 1, "Live matcher returned zero candidates"
    for item in candidates:
        assert isinstance(item, dict), f"candidate not dict: {item!r}"
        assert "pm_market_id" in item and "kalshi_ticker" in item, (
            f"candidate missing ids: {item!r}"
        )
        assert isinstance(item["pm_market_id"], str) and item["pm_market_id"].strip()
        assert isinstance(item["kalshi_ticker"], str) and item["kalshi_ticker"].strip()
        assert math.isfinite(float(item["score"])), f"Bad score: {item!r}"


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

    summary = runner.run_hl_cycle(
        models_dir=tmp_path, coins=("BTC", "ETH", "DOGE")
    )
    assert summary["status"] == "ok", f"run_hl_cycle failed: {summary!r}"
    assert summary["snapshots"] == 3, f"snapshots {summary['snapshots']} != 3"
    assert summary["funding_points"] > 0, "funding_points not positive"
    assert summary["tsmom_checked"] == 3, (
        f"tsmom_checked {summary['tsmom_checked']} != 3"
    )
    assert (tmp_path / "hl_paper.db").is_file()
    conn = sqlite3.connect(str(tmp_path / "hl_paper.db"))
    try:
        instant = conn.execute(
            "SELECT COUNT(*) FROM hl_shadow_episodes "
            "WHERE entry_ts IS NOT NULL AND exit_ts IS NOT NULL "
            "AND entry_ts = exit_ts"
        ).fetchone()
    finally:
        conn.close()
    assert instant is not None and int(instant[0]) == 0, (
        f"Fabricated instant shadow episodes: {instant!r}"
    )


def test_live_session4_end_to_end_runner_cycle_and_engine3_live_ledger_export(
    tmp_path: Path, monkeypatch
) -> None:
    """Stage 4: bounded live run_once + Engine 3 Alpaca ledger export."""
    import math

    from src.account_sync import AccountActivitySync
    from src.accounting import AccountingLedger
    from src.venues.hyperliquid_paper import HyperliquidReadOnlyCollector

    import ops.venues_paper_runner as runner

    monkeypatch.setenv("FINANCEBOT_PM_LLM_ENABLED", "false")

    class _ThreeCoinCollector(HyperliquidReadOnlyCollector):
        def discover_liquid_coins(self, min_oi_usd=5_000_000.0):
            real = super().discover_liquid_coins(min_oi_usd=min_oi_usd)
            assert len(real) >= 3, f"Real HL discovery <3: {real!r}"
            return tuple(real[:3])

    result = runner.run_once(
        models_dir=tmp_path,
        max_pm_markets=3,
        max_kalshi_markets=3,
        hl_collector=_ThreeCoinCollector(),
    )
    assert result["hl"]["status"] == "ok", f"run_once HL failed: {result!r}"
    assert result["pm"]["status"] == "ok", f"run_once PM failed: {result!r}"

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
    document = runner.export_graduation_inputs(models_dir=tmp_path, now=now)
    engine3 = document["engines"]["3"]
    ledger_ro = AccountingLedger.open_readonly(ledger_path)
    try:
        evidence = ledger_ro.trading_evidence(now=now)
        expected_pnl = float(evidence.trading_pnl)
    finally:
        ledger_ro.close()
    assert isinstance(engine3["live_paper_round_trips"], int)
    assert math.isfinite(float(engine3["net_pnl_usd"])), (
        f"net_pnl not finite: {engine3!r}"
    )
    assert float(engine3["net_pnl_usd"]) == pytest.approx(expected_pnl), (
        f"Engine3 pnl {engine3['net_pnl_usd']!r} != ledger {expected_pnl!r}"
    )
    slippage = engine3["slippage_bps"]
    assert slippage is None or math.isfinite(float(slippage)), (
        f"slippage invalid: {slippage!r}"
    )
    assert (tmp_path / "graduation_inputs.json").is_file()
    assert (tmp_path / "venues_runner_state.json").is_file()


def test_live_session4_pm_ai_forecaster_and_rule_auditor_capped(
    tmp_path: Path, monkeypatch
) -> None:
    """Stage 4: capped live OpenRouter forecaster + auditor ($0.05 ledger)."""
    import math
    from decimal import Decimal

    import config
    from src.llm.ledger import BudgetLedger
    from src.venues.pm_arb_scanner import RuleEquivalenceReceipt

    import ops.venues_paper_runner as runner

    monkeypatch.setenv("FINANCEBOT_PM_LLM_ENABLED", "true")
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_USD", Decimal("0.05"))
    (tmp_path / "empty_news.jsonl").write_text("", encoding="utf-8")
    now = datetime.now(timezone.utc)

    pm_markets, _blinds, _partitions = runner.discover_polymarket_markets(
        limit=1, now=now
    )
    assert len(pm_markets) == 1, f"Expected 1 PM market, got {len(pm_markets)}"
    pm_market = pm_markets[0]
    kalshi_meta = runner.discover_kalshi_markets_with_meta(limit=1, now=now)
    assert len(kalshi_meta) == 1, f"Expected 1 Kalshi meta, got {len(kalshi_meta)}"
    kalshi_meta_0 = kalshi_meta[0]

    estimator = runner.build_live_pm_blind_estimator(
        models_dir=tmp_path,
        now=now,
        news_jsonl_path=tmp_path / "empty_news.jsonl",
    )
    assert estimator is not None, "build_live_pm_blind_estimator returned None"
    prob, half_width, model_tag = estimator(pm_market)
    assert 0.0 < float(prob) < 1.0, f"prob out of range: {prob!r}"
    assert float(half_width) > 0.0, f"half_width not positive: {half_width!r}"
    assert model_tag != runner.BLIND_PRIOR_MODEL, (
        f"Estimator degraded to blind prior: {model_tag!r}"
    )
    estimates_cache = tmp_path / "pm_ai_estimates_cache.json"
    assert estimates_cache.is_file(), "pm_ai_estimates_cache.json missing"
    cache_document = json.loads(estimates_cache.read_text(encoding="utf-8"))
    assert pm_market.market_id in cache_document, (
        f"Cache missing {pm_market.market_id!r}: {list(cache_document)!r}"
    )
    entry = cache_document[pm_market.market_id]
    cost_usd = float(entry["cost_usd"])
    assert math.isfinite(cost_usd) and cost_usd >= 0.0, (
        f"cost_usd invalid: {entry!r}"
    )

    auditor = runner.build_live_pm_rule_auditor(models_dir=tmp_path, now=now)
    assert auditor is not None, "build_live_pm_rule_auditor returned None"
    receipt = auditor(pm_market, kalshi_meta_0)
    assert isinstance(receipt, RuleEquivalenceReceipt), (
        f"auditor receipt type {type(receipt)!r}: {receipt!r}"
    )
    assert receipt.market_a_id == pm_market.market_id
    assert receipt.market_b_id == str(kalshi_meta_0["ticker"])
    auditor_cache = tmp_path / "pm_rule_auditor_cache.json"
    assert auditor_cache.is_file(), "pm_rule_auditor_cache.json missing"
    auditor_document = json.loads(auditor_cache.read_text(encoding="utf-8"))
    assert f"{pm_market.market_id}|{kalshi_meta_0['ticker']}" in auditor_document

    ledger_check = BudgetLedger(
        tmp_path / "llm_budget_ledger.db", daily_limit_usd=Decimal("0.05")
    )
    totals_before = ledger_check.day_totals(ledger_check.current_day())
    receipt2 = auditor(pm_market, kalshi_meta_0)
    assert isinstance(receipt2, RuleEquivalenceReceipt)
    assert receipt2.market_a_id == pm_market.market_id
    assert receipt2.market_b_id == str(kalshi_meta_0["ticker"])
    totals_after = ledger_check.day_totals(ledger_check.current_day())
    assert totals_after.call_count == totals_before.call_count, (
        f"Second auditor call spent again: {totals_before} -> {totals_after}"
    )
    assert totals_after.spent_usd == totals_before.spent_usd

    assert (tmp_path / "llm_budget_ledger.db").is_file()
    final_totals = ledger_check.day_totals(ledger_check.current_day())
    assert float(final_totals.spent_usd) < 0.05, (
        f"Capped spend exceeded: {final_totals.spent_usd!r}"
    )
    assert float(final_totals.spent_usd) >= 0.0
    assert math.isfinite(float(final_totals.spent_usd))
