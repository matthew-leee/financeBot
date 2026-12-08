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
