"""Shared pytest setup for local imports."""

from __future__ import annotations

import ipaddress
import shutil
import socket
import sys
from pathlib import Path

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
