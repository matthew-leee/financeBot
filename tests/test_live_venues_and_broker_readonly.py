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
    """Stage 5: bounded live run_once with routed capital allocation."""
    import math

    from src.account_sync import AccountActivitySync
    from src.accounting import AccountingLedger
    from src.capital_router import VENUE_CAPS
    from src.venues.hyperliquid_paper import HyperliquidReadOnlyCollector

    import ops.venues_paper_runner as runner

    monkeypatch.setenv("FINANCEBOT_PM_LLM_ENABLED", "false")
    monkeypatch.delenv("FINANCEBOT_VIRTUAL_EQUITY_USD", raising=False)

    # Sync the real live Alpaca paper ledger into tmp_path (read-only sync).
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
    assert "capital_allocation" in result, f"Missing capital_allocation: {sorted(result)!r}"
    allocation = result["capital_allocation"]
    assert allocation["equity_source"] == "alpaca_ledger", (
        f"Live ledger did not drive allocation: {allocation!r}"
    )
    assert float(allocation["equity_usd"]) >= runner.MIN_EQUITY_USD
    assert abs(sum(allocation["weights"].values()) - 1.0) < 1e-9, (
        f"Weights do not sum to 1.0: {allocation['weights']!r}"
    )
    for venue, total in allocation["venue_totals"].items():
        assert float(total) <= VENUE_CAPS[venue] + 1e-9, (
            f"Venue {venue} total {total!r} exceeds cap {VENUE_CAPS[venue]!r}"
        )
        assert math.isfinite(float(total))
    assert float(allocation["allocations_usd"]["hl_carry"]) > 0.0 or (
        "hl_carry" in allocation["demoted_sleeves"]
    ), f"HL carry bankroll not routed: {allocation!r}"
    assert float(allocation["allocations_usd"]["polymarket"]) > 0.0, (
        f"PM bankroll not routed: {allocation!r}"
    )

    state_doc = json.loads(
        (tmp_path / "venues_runner_state.json").read_text(encoding="utf-8")
    )
    assert state_doc["capital_allocation"] == allocation
    grad_doc = json.loads(
        (tmp_path / "graduation_inputs.json").read_text(encoding="utf-8")
    )
    assert grad_doc["capital_allocation"] == allocation
    assert grad_doc["capital_allocation"]["equity_usd"] == pytest.approx(
        float(allocation["equity_usd"])
    )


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
    """Stage 6: Polymarket CLOB prices-history (default transport) + fee-rate."""
    import math
    from datetime import timedelta

    import ops.venues_paper_runner as runner
    from src.intel.connectors.polymarket import fetch_prices_history
    from src.venues.polymarket_paper import validate_polymarket_url

    now = datetime.now(timezone.utc)
    markets, _blinds, _partitions = runner.discover_polymarket_markets(limit=10, now=now)
    assert len(markets) >= 1, f"Live PM discovery empty: {markets!r}"
    chosen_token: str | None = None
    chosen_result = None
    last_errors: tuple = ()
    for market in markets[:5]:
        token = market.yes_token_id
        assert isinstance(token, str) and token.strip(), (
            f"Bad yes_token_id: {token!r}"
        )
        res = fetch_prices_history(
            token_id=token,
            start=now - timedelta(days=3),
            end=now,
            fidelity_minutes=60,
            delay=0.0,
            sleeper=lambda _: None,
            retrieved_at=now,
        )
        if len(res.points) > 0:
            chosen_token = token
            chosen_result = res
            break
        last_errors = res.errors
    assert chosen_result is not None, (
        f"No live price history in first 5 tokens; last errors={last_errors!r}"
    )
    assert len(chosen_result.points) > 0
    assert len(chosen_result.events) == len(chosen_result.points), (
        f"events {len(chosen_result.events)} != points {len(chosen_result.points)}"
    )
    assert chosen_result.errors == (), (
        f"Price-history errors: {chosen_result.errors!r}"
    )
    for point in chosen_result.points:
        prob = float(point.probability)
        assert math.isfinite(prob) and 0.0 <= prob <= 1.0, (
            f"Non-finite probability: {point!r}"
        )

    fee_url = f"https://clob.polymarket.com/fee-rate?token_id={chosen_token}"
    validate_polymarket_url(fee_url)
    payload = runner._default_pm_transport(fee_url, 15.0)
    assert isinstance(payload, dict), f"Fee-rate payload not a mapping: {payload!r}"
    assert "base_fee" in payload, f"Fee-rate missing base_fee: {payload!r}"
    base_fee = payload["base_fee"]
    assert not isinstance(base_fee, bool), f"base_fee is bool: {base_fee!r}"
    assert isinstance(base_fee, (int, float)), (
        f"base_fee not numeric: {base_fee!r}"
    )
    assert math.isfinite(float(base_fee)) and float(base_fee) >= 0.0, (
        f"base_fee invalid: {base_fee!r}"
    )


def test_live_session6_openrouter_sentiment_and_curator_capped(
    tmp_path: Path,
) -> None:
    """Stage 6: live OpenRouter sentiment + curator under a $0.05 cap."""
    import math
    from decimal import Decimal

    import config
    import curate_universe
    import generate_sentiment
    from ops.intel_collector import collect_live_intel
    from src.llm.digestor import build_default_llm_service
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

    status = collect_live_intel(
        feature_store_dir=tmp_path / "fs",
        models_dir=tmp_path / "models",
        symbols=["AAPL", "MSFT", "NVDA", "SPY", "QQQ"],
        gdelt_queries=("Federal Reserve",),
        fred_series=("DGS10",),
    )
    assert status["healthy"] is True, f"Live collector unhealthy: {status!r}"
    headlines_path = tmp_path / "fs" / "live_headlines.jsonl"
    assert headlines_path.is_file() and headlines_path.stat().st_size > 0, (
        f"Live headlines missing: {status!r}"
    )

    svc = build_default_llm_service(
        ledger_path=tmp_path / "llm_budget_ledger.db",
        daily_budget_usd=Decimal("0.05"),
        agy_enabled=False,
    )

    sentiment = generate_sentiment.generate(
        universe=["AAPL", "SPY"],
        out_path=str(tmp_path / "daily_sentiment.json"),
        llm_service=svc,
        news_jsonl_path=str(headlines_path),
        require_news=True,
        allow_live_news_fetch=False,
    )
    assert isinstance(sentiment, dict) and len(sentiment) > 0, (
        f"Empty sentiment report: {sentiment!r}"
    )
    for sym in ("AAPL", "SPY"):
        assert sym in sentiment, (
            f"Sentiment missing {sym}: {sorted(sentiment)!r}"
        )
        entry = sentiment[sym]
        score = float(entry["score"])
        assert math.isfinite(score) and 0.0 <= score <= 10.0, (
            f"Score invalid for {sym}: {entry!r}"
        )
        assert isinstance(entry.get("summary"), str) and entry["summary"].strip(), (
            f"Empty summary for {sym}: {entry!r}"
        )
    sentiment_file = tmp_path / "daily_sentiment.json"
    assert sentiment_file.is_file(), "Sentiment file not written under tmp_path"
    file_sentiment = json.loads(sentiment_file.read_text(encoding="utf-8"))
    assert set(file_sentiment) == set(sentiment), (
        f"Sentiment file {sorted(file_sentiment)!r} != report {sorted(sentiment)!r}"
    )

    result = curate_universe.curate(
        target_size=10,
        dry_run=True,
        llm_service=svc,
        news_jsonl_path=str(headlines_path),
        require_news=True,
        candidates=[
            "AAPL",
            "MSFT",
            "NVDA",
            "SPY",
            "QQQ",
            "AMZN",
            "JPM",
            "XOM",
            "GLD",
            "UNH",
            "HD",
            "PG",
            "KO",
            "COST",
            "TLT",
        ],
    )
    pool = result["pool"]
    assert len(pool) >= 8, f"Curator pool too small: {pool!r}"
    assert "BTC/USD" in pool and "ETH/USD" in pool, (
        f"Curator pool missing crypto: {pool!r}"
    )
    rationale = result["rationale"]
    assert isinstance(rationale, dict) and len(rationale) > 0, (
        f"Empty rationale: {result!r}"
    )
    for sym, text in rationale.items():
        assert isinstance(text, str) and text.strip(), (
            f"Empty rationale for {sym}: {text!r}"
        )

    ledger = BudgetLedger(
        tmp_path / "llm_budget_ledger.db", daily_limit_usd=Decimal("0.05")
    )
    totals = ledger.day_totals(ledger.current_day())
    assert totals.call_count >= 2, f"Expected >=2 ledger calls: {totals!r}"
    assert float(totals.spent_usd) < 0.05, (
        f"Capped spend exceeded: {totals!r}"
    )
    assert float(totals.spent_usd) >= 0.0 and math.isfinite(
        float(totals.spent_usd)
    )

    api_key = (
        os.environ.get(config.LLM_API_KEY_ENV, "")
        or os.environ.get("OPENROUTER_API_KEY", "")
        or os.environ.get("OPENAI_API_KEY", "")
    ).strip()
    assert api_key, "OpenRouter API key missing from environment"
    assert api_key not in sentiment_file.read_text(encoding="utf-8"), (
        "API key leaked into sentiment file"
    )
    assert api_key not in json.dumps(sentiment), (
        "API key leaked into sentiment report"
    )
    assert api_key not in json.dumps(result), (
        "API key leaked into curator result"
    )
    ledger_bytes = (tmp_path / "llm_budget_ledger.db").read_bytes()
    assert api_key.encode() not in ledger_bytes, (
        "API key leaked into ledger bytes"
    )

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
