"""Shared pytest setup for local imports."""

from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ===========================================================================
# Dual-Horizon Engine test fixtures (Phase 0)
# ===========================================================================
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest


@pytest.fixture
def utc_now() -> datetime:
    return datetime(2026, 6, 1, tzinfo=timezone.utc)


@pytest.fixture
def shuffled_panel() -> pd.DataFrame:
    """Multi-symbol panel with a 5-day forward label, rows shuffled.

    Used to prove that panel folds split by calendar time (not row order) and
    are deterministic regardless of input ordering.
    """
    rng = np.random.default_rng(7)
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    symbols = ["AAA", "BBB", "CCC"]
    horizon = 5
    rows = []
    n_days = 60
    for d in range(n_days):
        ts = start + timedelta(days=d)
        for sym in symbols:
            rows.append(
                {
                    "timestamp": ts,
                    "symbol": sym,
                    "label_end_time": ts + timedelta(days=horizon),
                    "feat_a": float(rng.normal()),
                    "feat_b": float(rng.normal()),
                    "target": float(rng.normal()),
                }
            )
    panel = pd.DataFrame(rows)
    return panel.sample(frac=1.0, random_state=123).reset_index(drop=True)


@dataclass
class FakeBrokerPosition:
    symbol: str
    qty: float
    market_value: float
    avg_entry_price: float = 0.0
    unrealized_pnl: float = 0.0


class MockBroker:
    """Deterministic, offline broker double. Never touches a real API."""

    def __init__(
        self,
        *,
        equity: float = 1000.0,
        cash: float = 1000.0,
        positions: list[FakeBrokerPosition] | None = None,
        fills: list | None = None,
        last_prices: dict | None = None,
    ) -> None:
        self.equity = equity
        self.cash = cash
        self._positions = positions or []
        self._fills = fills or []
        self._last_prices = last_prices or {}
        self.submitted: list = []
        self.cancel_all_called = 0

    def submit_order_intent(self, intent, client_order_id):
        self.submitted.append((intent, client_order_id))
        return f"broker-{client_order_id}"

    def list_recent_fills(self):
        return list(self._fills)

    def set_fills(self, fills: list) -> None:
        self._fills = list(fills)

    def get_all_positions(self):
        return list(self._positions)

    def set_positions(self, positions: list) -> None:
        self._positions = list(positions)

    def get_equity(self):
        return self.equity

    def get_cash(self):
        return self.cash

    def get_last_price(self, symbol):
        return self._last_prices.get(symbol, 100.0)

    def cancel_all_open_orders(self):
        self.cancel_all_called += 1


@pytest.fixture
def mock_broker() -> MockBroker:
    return MockBroker()


@pytest.fixture
def make_fill():
    """Factory building BrokerFill objects for fill-processing tests."""
    from src.portfolio_manager import BrokerFill

    def _make(
        *,
        fill_id: str,
        order_id: str = "o1",
        symbol: str = "AAPL",
        side: str = "buy",
        qty: float = 1.0,
        price: float = 100.0,
        fees: float = 0.0,
        at: datetime | None = None,
    ) -> "BrokerFill":
        return BrokerFill(
            fill_id=fill_id,
            order_id=order_id,
            symbol=symbol,
            side=side,
            filled_qty=qty,
            filled_price=price,
            filled_at=at or datetime(2026, 6, 1, tzinfo=timezone.utc),
            fees=fees,
            liquidity_flag=None,
        )

    return _make


# ===========================================================================
# Test isolation: every test gets fresh runtime state/log paths, dummy
# credentials, and a process-level guard against nonlocal sockets. Tests that
# intentionally set their own paths still override these (last wins).
# ===========================================================================
_RUNTIME_PATHS = (
    ("ACTIVE_UNIVERSE_PATH", "active_universe.json", True),
    ("DAILY_SENTIMENT_PATH", "daily_sentiment.json", True),
    ("HISTORICAL_SENTIMENT_PATH", "historical_sentiment.csv", True),
    ("BACKTEST_RESULTS_PATH", "backtest_results.csv", False),
    ("STATE_PATH", "bot_state.json", False),
    ("INVENTORY_STATE_PATH", "inventory_state.json", False),
    ("TRADES_LOG_PATH", "trades_log.csv", False),
    ("HEDGE_PAIRS_PATH", "hedge_pairs.json", False),
    ("STRATEGIST_VERDICTS_PATH", "strategist_verdicts.json", False),
    ("RESIZE_STATE_PATH", "resize_state.json", False),
    ("SIZING_LOG_PATH", "sizing_log.csv", False),
    ("FEATURE_STORE_PATH", "feature_store", False),
    ("MODEL_REGISTRY_DIR", "model_registry", False),
    ("ALLOCATION_MATRIX_PATH", "allocation_matrix.json", False),
    ("ORDERS_LOG_PATH", "orders_log.csv", False),
    ("FILLS_LOG_PATH", "fills_log.csv", False),
    ("PORTFOLIO_STATE_PATH", "portfolio_state.json", False),
    ("RISK_STATE_PATH", "risk_state.json", False),
    ("ACCOUNT_LEDGER_PATH", "account_ledger.db", False),
    ("LLM_LEDGER_PATH", "llm_budget_ledger.db", False),
    ("SYSTEM1_LEDGER_PATH", "system1_budget_ledger.db", False),
    ("ORDER_ACK_PATH", "order_acks.jsonl", False),
    ("ORDER_ACK_LOG_PATH", "order_acks_log.csv", False),
    ("ORDER_ACKS_PATH", "order_acks.jsonl", False),
    ("ACK_PATH", "order_acks.jsonl", False),
    ("ACK_LOG_PATH", "order_acks.jsonl", False),
)


def _copy_preserved_fixture(source: Path, destination: Path) -> None:
    if not source.exists():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, destination, dirs_exist_ok=True)
    else:
        shutil.copy2(source, destination)


@pytest.fixture(autouse=True)
def _isolated_runtime_state(tmp_path, monkeypatch):
    import config

    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir(parents=True, exist_ok=True)
    for name, relative, copy_existing in _RUNTIME_PATHS:
        if not hasattr(config, name):
            continue
        destination = runtime_root / relative
        if copy_existing:
            source = Path(getattr(config, name))
            if not source.is_absolute():
                source = PROJECT_ROOT / source
            _copy_preserved_fixture(source, destination)
        monkeypatch.setattr(config, name, str(destination))

    # Legacy-semantics tests run flat; the sizing suite opts into conviction_vol.
    monkeypatch.setattr(config, "SIZING_MODE", "flat")


def pytest_configure(config) -> None:
    config.addinivalue_line(
        "markers",
        "live_data: read-only live-internet data/news verification test (never submits orders).",
    )


_DEFAULT_LIVE_ENV_FILE = Path("/etc/financebot.env")
_READONLY_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_ALPACA_TRADING_HOSTS = frozenset({"paper-api.alpaca.markets", "api.alpaca.markets"})
_HYPERLIQUID_HOSTS = frozenset({"api.hyperliquid.xyz", "api.hyperliquid-testnet.xyz"})
_BLOCKED_TRADING_CLIENT_METHODS = (
    "submit_order",
    "replace_order_by_id",
    "cancel_orders",
    "cancel_order_by_id",
    "close_position",
    "close_all_positions",
    "exercise_options_position",
)
_BLOCKED_BROKER_METHODS = (
    "submit_market_order",
    "submit_order_intent",
    "cancel_all_open_orders",
)


def _load_readonly_env_file(env_path: Path = _DEFAULT_LIVE_ENV_FILE) -> dict[str, str]:
    """Parse KEY=VALUE lines from an env file strictly read-only (never logs secrets)."""
    try:
        if not env_path.is_file():
            return {}
        raw_text = env_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    parsed: dict[str, str] = {}
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        parsed[key] = val
    return parsed


def is_blocked_trade_write_http(method: str | None, url: str | None) -> str | None:
    """Return a refusal reason if (method, url) is a broker/venue write endpoint."""
    verb = str(method or "GET").strip().upper()
    if verb in _READONLY_HTTP_METHODS:
        return None
    if not url:
        return None
    parsed = urlparse(str(url))
    host = (parsed.hostname or "").strip().lower()
    path = (parsed.path or "").strip().lower()
    if not host:
        return None
    if host in _ALPACA_TRADING_HOSTS or (
        host.endswith(".alpaca.markets") and ("/orders" in path or "/positions" in path)
    ):
        return f"Alpaca write request blocked in live_data tests ({verb} {host}{path})"
    if host == "clob.polymarket.com" or (
        host.endswith(".polymarket.com")
        and any(tok in path for tok in ("/order", "/orders", "/cancel", "/trade"))
    ):
        return f"Polymarket write request blocked in live_data tests ({verb} {host}{path})"
    if host == "kalshi.com" or host.endswith(".kalshi.com"):
        return f"Kalshi write request blocked in live_data tests ({verb} {host}{path})"
    if host in _HYPERLIQUID_HOSTS and path.rstrip("/") != "/info":
        return f"Hyperliquid non-/info write blocked in live_data tests ({verb} {host}{path})"
    return None


@pytest.fixture(autouse=True)
def _hydrate_live_data_env(request, monkeypatch):
    """Auto-load missing credentials read-only from /etc/financebot.env for live_data tests."""
    if request.node.get_closest_marker("live_data") is None:
        return
    for key, value in _load_readonly_env_file().items():
        if not os.environ.get(key):
            monkeypatch.setenv(key, value)


@pytest.fixture(autouse=True)
def _block_live_trade_writes(request, monkeypatch):
    """Physically block broker/venue order or position writes during live_data tests."""
    if request.node.get_closest_marker("live_data") is None:
        return

    monkeypatch.setenv("FINANCEBOT_PAPER", "true")
    try:
        import config

        monkeypatch.setattr(config, "PAPER", True, raising=False)
    except Exception:
        pass

    # 1. HTTP layer: requests.Session.request and requests.Session.send
    try:
        import requests

        real_session_request = requests.Session.request
        real_session_send = requests.Session.send

        def guarded_session_request(self, method, url, *args, **kwargs):
            reason = is_blocked_trade_write_http(method, url)
            if reason is not None:
                raise RuntimeError(reason)
            return real_session_request(self, method, url, *args, **kwargs)

        def guarded_session_send(self, prepared_request, *args, **kwargs):
            reason = is_blocked_trade_write_http(
                getattr(prepared_request, "method", None),
                getattr(prepared_request, "url", None),
            )
            if reason is not None:
                raise RuntimeError(reason)
            return real_session_send(self, prepared_request, *args, **kwargs)

        monkeypatch.setattr(requests.Session, "request", guarded_session_request)
        monkeypatch.setattr(requests.Session, "send", guarded_session_send)
    except Exception:
        pass

    # 2. HTTP layer: urllib.request.urlopen
    try:
        import urllib.request

        real_urlopen = urllib.request.urlopen

        def guarded_urlopen(url_or_req, data=None, *args, **kwargs):
            if isinstance(url_or_req, urllib.request.Request):
                target_url = url_or_req.full_url
                verb = url_or_req.get_method()
            else:
                target_url = str(url_or_req)
                verb = "POST" if data is not None else "GET"
            reason = is_blocked_trade_write_http(verb, target_url)
            if reason is not None:
                raise RuntimeError(reason)
            return real_urlopen(url_or_req, data, *args, **kwargs)

        monkeypatch.setattr(urllib.request, "urlopen", guarded_urlopen)
    except Exception:
        pass

    # 3. HTTP layer: httpx (if installed; send() sees fully resolved absolute URLs)
    try:
        import httpx

        real_httpx_send = httpx.Client.send

        def guarded_httpx_send(self, request_obj, *args, **kwargs):
            reason = is_blocked_trade_write_http(
                getattr(request_obj, "method", None),
                str(getattr(request_obj, "url", "")),
            )
            if reason is not None:
                raise RuntimeError(reason)
            return real_httpx_send(self, request_obj, *args, **kwargs)

        monkeypatch.setattr(httpx.Client, "send", guarded_httpx_send)

        real_async_httpx_send = httpx.AsyncClient.send

        async def guarded_async_httpx_send(self, request_obj, *args, **kwargs):
            reason = is_blocked_trade_write_http(
                getattr(request_obj, "method", None),
                str(getattr(request_obj, "url", "")),
            )
            if reason is not None:
                raise RuntimeError(reason)
            return await real_async_httpx_send(self, request_obj, *args, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "send", guarded_async_httpx_send)
    except Exception:
        pass

    # 4. SDK layer: alpaca.trading.client.TradingClient write methods
    try:
        from alpaca.trading.client import TradingClient

        for method_name in _BLOCKED_TRADING_CLIENT_METHODS:
            if hasattr(TradingClient, method_name):
                def _deny_tc(*args, _name=method_name, **kwargs):
                    raise RuntimeError(f"TradingClient.{_name} blocked in live_data tests")

                monkeypatch.setattr(TradingClient, method_name, _deny_tc)
    except Exception:
        pass

    # 5. Broker layer: src.broker.Broker write methods
    try:
        from src.broker import Broker

        for method_name in _BLOCKED_BROKER_METHODS:
            if hasattr(Broker, method_name):
                def _deny_broker(*args, _name=method_name, **kwargs):
                    raise RuntimeError(f"Broker.{_name} blocked in live_data tests")

                monkeypatch.setattr(Broker, method_name, _deny_broker)
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _dummy_test_credentials(request, monkeypatch):
    if request.node.get_closest_marker("live_data") is not None:
        return
    import config

    monkeypatch.setenv("APCA_API_KEY_ID", "test-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test-secret")
    for env_name in (
        getattr(config, "FRED_API_KEY_ENV", "FRED_API_KEY"),
        getattr(config, "BLS_API_KEY_ENV", "BLS_API_KEY"),
        getattr(config, "SEC_USER_AGENT_EMAIL_ENV", "SEC_CONTACT_EMAIL"),
        getattr(config, "LLM_API_KEY_ENV", "OPENAI_API_KEY"),
    ):
        monkeypatch.setenv(env_name, "test-dummy-key")


def _is_loopback_host(host: object) -> bool:
    if not isinstance(host, str):
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def _block_nonlocal_sockets(request, monkeypatch):
    if request.node.get_closest_marker("live_data") is not None:
        return
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_create_connection = socket.create_connection
    real_sendto = socket.socket.sendto
    real_sendmsg = socket.socket.sendmsg

    def _check_remote(address):
        if isinstance(address, tuple) and address and not _is_loopback_host(address[0]):
            raise RuntimeError(f"nonlocal network access blocked in tests: {address!r}")

    def guarded_connect(sock, address):
        if sock.family != socket.AF_UNIX:
            _check_remote(address)
        return real_connect(sock, address)

    def guarded_connect_ex(sock, address):
        if sock.family != socket.AF_UNIX:
            _check_remote(address)
        return real_connect_ex(sock, address)

    def guarded_create_connection(address, *args, **kwargs):
        _check_remote(address)
        return real_create_connection(address, *args, **kwargs)

    def guarded_sendto(sock, data, *args, **kwargs):
        address = args[-1] if args else kwargs.get("address")
        if address is not None:
            _check_remote(address)
        return real_sendto(sock, data, *args, **kwargs)

    def guarded_sendmsg(sock, buffers, *args, **kwargs):
        address = kwargs.get("address")
        if address is None and len(args) >= 3:
            address = args[2]
        if address is not None:
            _check_remote(address)
        return real_sendmsg(sock, buffers, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket.socket, "sendto", guarded_sendto)
    monkeypatch.setattr(socket.socket, "sendmsg", guarded_sendmsg)
