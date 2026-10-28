"""SPEC-W1-04 -- F4: order ACK contract (submission is not a fill).

Invariants under test:

* I1  An order ACK row carries exactly ``ORDER_ACK_LOG_COLUMNS`` in order and
      never a ``pnl`` field -- PnL is not derivable from the ACK file.
* I2  A submitted-but-unfilled order creates **no** ``trades_log.csv`` row.
* I3  A fill produces a ``trades_log.csv`` row with ``TRADE_LOG_COLUMNS`` and a
      PnL derived from actual fill prices (never from the ACK reference price).
* I4  An ACK write failure is logged (WARN), counted, and swallowed -- it must
      never raise into the trading loop.
* I5  Every test writes to ``tmp_path`` only, never into the repository root.

Scope note for ``test_fill_path_writes_trade_row_not_ack``: the live fill path
(``PortfolioManager.apply_fill``) owns BOTH fill artifacts -- ``fills_log.csv``
(raw fill truth) and ``trades_log.csv`` (``TRADE_LOG_COLUMNS``, with the FIFO
realized PnL it just computed) -- plus the authoritative accounting ledger. The
test therefore drives real ``BrokerFill`` events through ``PortfolioManager``
ONLY: no manual ``append_trade`` replay, which would prove a *different* code
path than the one the runtime uses (and would mutate a separate FIFO inventory
file).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import config
from src import execution
from src.fifo import FIFOInventory
from src.portfolio_manager import (
    FILLS_LOG_COLUMNS,
    BrokerFill,
    PortfolioManager,
)
from src.trade_log import (
    ORDER_ACK_LOG_COLUMNS,
    TRADE_LOG_COLUMNS,
    append_order_ack,
    get_ack_write_failure_count,
    reset_ack_write_failure_count,
)


@pytest.fixture(autouse=True)
def _reset_ack_counter():
    """The counter is process-global; isolate it per test."""
    reset_ack_write_failure_count()
    yield
    reset_ack_write_failure_count()


# ---------------------------------------------------------------------------
# Deterministic doubles + helpers (no network, no live broker)
# ---------------------------------------------------------------------------


class _FakeModel:
    """Deterministic model double carrying the SPEC-W2-04 entry evidence."""

    def __init__(
        self,
        prob_up: float,
        expected_return: float = 0.02,  # 200 bps over one day
        horizon_days: int = 1,
    ) -> None:
        self.prob_up = prob_up
        self.expected_return = expected_return
        self.horizon_days = horizon_days

    def predict_up_proba(self, features_row: pd.DataFrame) -> float:
        assert len(features_row) == 1
        return self.prob_up


class _FakeBroker:
    """Broker double whose acceptance is controllable (True / False / None)."""

    def __init__(self, *, accept: bool = True, held_qty: float = 0.0) -> None:
        self.accept = accept
        self.held_qty = held_qty
        self.orders: list[tuple[str, float, str]] = []
        self.intents: list = []

    def get_position_qty(self, symbol: str) -> float:
        return self.held_qty

    def get_open_positions(self) -> list:
        return []

    def get_quote(self, symbol: str) -> dict:
        """Fresh 2 bps book around $100 (SPEC-W2-04 I3)."""
        return {"bid": 99.99, "ask": 100.01, "timestamp": datetime.now(timezone.utc)}

    def submit_order_intent(self, intent, client_order_id: str):
        """SPEC-W2-04 I2: entries are LIMIT orders with a finite price."""
        assert intent.order_style == "limit"
        assert intent.limit_price is not None and intent.limit_price > 0
        self.intents.append(intent)
        self.orders.append((intent.symbol, intent.quantity, intent.side))
        return "fake-order-id" if self.accept is True else None

    def submit_market_order(self, symbol: str, qty: float, side: str) -> bool:
        self.orders.append((symbol, qty, side))
        return self.accept


def _bars(n: int = 40) -> pd.DataFrame:
    """Deterministic OHLCV frame with enough history for warm-up features."""
    rng = np.random.default_rng(11)
    index = pd.date_range(
        datetime(2026, 1, 1, tzinfo=timezone.utc), periods=n, freq="D"
    )
    close = pd.Series(100.0 * np.cumprod(1.0 + rng.normal(0.0, 0.01, n)), index=index)
    return pd.DataFrame(
        {
            "open": close.shift(1).fillna(close.iloc[0]),
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": [1000 + (i % 7) * 25 for i in range(n)],
        },
        index=index,
    )


def _isolate(monkeypatch, tmp_path):
    """Point every runtime log path at tmp_path and stub the bar feed."""
    ack_path = tmp_path / "order_acks_log.csv"
    trades_path = tmp_path / "trades_log.csv"
    monkeypatch.setattr(config, "ORDER_ACK_LOG_PATH", str(ack_path))
    monkeypatch.setattr(config, "TRADES_LOG_PATH", str(trades_path))
    monkeypatch.setattr(config, "INVENTORY_STATE_PATH", str(tmp_path / "inventory.json"))
    frames = {symbol: _bars() for symbol in ("AAPL", "PSQ", "SH", "SARK", "BITI")}

    def _fetch(symbol, lookback_days):  # noqa: ANN001 - mirrors fetch_bars
        return frames.get(symbol, pd.DataFrame())

    monkeypatch.setattr(execution, "fetch_bars", _fetch)
    return ack_path, trades_path


def _strong_buy_model() -> _FakeModel:
    return _FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)


# ---------------------------------------------------------------------------
# I1: the ACK schema can never carry PnL
# ---------------------------------------------------------------------------


def test_order_ack_never_contains_pnl(tmp_path) -> None:
    assert "pnl" not in ORDER_ACK_LOG_COLUMNS

    path = tmp_path / "order_acks_log.csv"
    written = append_order_ack(
        "AAPL",
        "buy",
        100.0,
        1.0,
        client_order_id="client-1",
        broker_order_id="broker-1",
        path=str(path),
    )
    assert written is True

    # Header is byte-exact: the file's schema is the contract, not a superset.
    header = path.read_text(encoding="utf-8").splitlines()[0].split(",")
    assert header == ORDER_ACK_LOG_COLUMNS
    assert "pnl" not in header

    frame = pd.read_csv(path)
    assert list(frame.columns) == ORDER_ACK_LOG_COLUMNS
    assert not [column for column in frame.columns if "pnl" in column.lower()]
    # Nothing in the raw payload either -- so PnL is not derivable from the file.
    assert "pnl" not in path.read_text(encoding="utf-8").lower()

    row = frame.iloc[0]
    assert row["ticker"] == "AAPL"
    assert row["side"] == "buy"
    assert row["status"] == "accepted"
    # The ACK carries a reference price, explicitly not a fill price.
    assert float(row["reference_price"]) == pytest.approx(100.0)
    assert float(row["size"]) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# I3: the fill path writes a trade row (fill PnL) and never an ACK
# ---------------------------------------------------------------------------


def test_fill_path_writes_trade_row_not_ack(tmp_path) -> None:
    trades_path = tmp_path / "trades_log.csv"
    ack_path = tmp_path / "order_acks_log.csv"
    fills_path = tmp_path / "fills_log.csv"
    filled_at = datetime(2026, 6, 1, 14, 30, tzinfo=timezone.utc)

    manager = PortfolioManager(
        broker=object(),
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "portfolio_state.json"),
        orders_log_path=str(tmp_path / "orders_log.csv"),
        fills_log_path=str(fills_path),
        trades_log_path=str(trades_path),
    )

    buy = BrokerFill(
        fill_id="fill-buy",
        order_id="order-1",
        symbol="AAPL",
        side="buy",
        filled_qty=10.0,
        filled_price=100.0,
        filled_at=filled_at,
        fees=0.0,
    )
    sell = BrokerFill(
        fill_id="fill-sell",
        order_id="order-2",
        symbol="AAPL",
        side="sell",
        filled_qty=4.0,
        filled_price=110.0,
        filled_at=filled_at,
        fees=0.0,
    )

    assert manager.apply_fill(buy) == pytest.approx(0.0)
    assert manager.apply_fill(sell) == pytest.approx(40.0)  # (110 - 100) * 4

    # PortfolioManager records the broker fill truth (no PnL fabrication here).
    fills = pd.read_csv(fills_path)
    assert list(fills.columns) == FILLS_LOG_COLUMNS
    assert fills["actual_price"].tolist() == [100.0, 110.0]

    # The trade rows were produced by apply_fill() ITSELF (no append_trade
    # replay): priced from ACTUAL fills, PnL from the FIFO computation inside
    # the fill path.
    assert trades_path.exists()
    assert trades_path.read_text(encoding="utf-8").splitlines()[0].split(",") == (
        TRADE_LOG_COLUMNS
    )

    logged = pd.read_csv(trades_path)
    assert list(logged.columns) == TRADE_LOG_COLUMNS
    assert logged["ticker"].tolist() == ["AAPL", "AAPL"]
    assert logged["side"].tolist() == ["buy", "sell"]
    assert logged["price"].tolist() == [100.0, 110.0]
    assert logged["size"].tolist() == [10.0, 4.0]
    assert logged["pnl"].tolist() == [0.0, 40.0]
    assert logged["timestamp"].tolist() == [filled_at.isoformat()] * 2
    assert "pnl" in logged.columns  # the fill schema DOES carry PnL

    # Applying a fill must never write an order ACK.
    assert not ack_path.exists()


# ---------------------------------------------------------------------------
# I4: an unwritable ACK path warns + counts but never raises
# ---------------------------------------------------------------------------


def test_ack_write_failure_is_logged_not_raised(monkeypatch, tmp_path, caplog, capsys) -> None:
    ack_path, trades_path = _isolate(monkeypatch, tmp_path)
    # A DIRECTORY where the CSV should be -> opening it raises (OSError family).
    blocked = tmp_path / "order_acks_log.csv"
    blocked.mkdir()
    monkeypatch.setattr(config, "ORDER_ACK_LOG_PATH", str(blocked))

    broker = _FakeBroker(accept=True)
    assert get_ack_write_failure_count() == 0

    with caplog.at_level(logging.WARNING, logger="src.trade_log"):
        # Must return normally: a log failure can never kill the trading loop.
        result = execution.process_symbol(
            "AAPL", _strong_buy_model(), broker, {"AAPL": {"score": 7.0}}
        )
    assert result is None

    # The broker DID accept the order; only the audit row could not be written.
    assert len(broker.orders) == 1
    assert broker.orders[0][0] == "AAPL"
    assert get_ack_write_failure_count() == 1

    stdout = capsys.readouterr().out
    assert "[trade_log] WARN: Failed to append order ack for AAPL" in stdout

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings, "expected a WARN log record for the failed ACK write"
    assert any("Failed to append order ack for AAPL" in record.getMessage() for record in warnings)

    # Failed ACK means no submission truth recorded -- and still no fill row.
    assert ack_path.is_dir()
    assert not trades_path.exists()

    # Direct call contract: returns False (never raises) and counts again.
    assert append_order_ack("MSFT", "buy", 10.0, 1.0, path=str(blocked)) is False
    assert get_ack_write_failure_count() == 2


def test_ack_failure_handler_never_raises_on_bad_arguments(tmp_path) -> None:
    """I4 hardening: the failure path must not re-raise while formatting.

    Bad caller input (non-string side, non-numeric price/size) fails *inside*
    the write, so the handler must log the raw values instead of re-casting
    them -- otherwise a second exception would escape into the trading loop.
    """
    blocked = tmp_path / "order_acks_log.csv"
    blocked.mkdir()

    assert get_ack_write_failure_count() == 0
    written = append_order_ack(
        "AAPL",
        None,  # type: ignore[arg-type] -- adversarial caller input
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        path=str(blocked),
    )
    assert written is False
    assert get_ack_write_failure_count() == 1


# ---------------------------------------------------------------------------
# Negative: a broker rejection is neither an ACK nor a fill
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rejection", [False, None])
def test_rejected_order_writes_no_ack_and_no_trade(monkeypatch, tmp_path, rejection) -> None:
    ack_path, trades_path = _isolate(monkeypatch, tmp_path)
    broker = _FakeBroker(accept=rejection)

    execution.process_symbol("AAPL", _strong_buy_model(), broker, {"AAPL": {"score": 7.0}})

    # The order was attempted...
    assert len(broker.orders) == 1
    assert broker.orders[0][0] == "AAPL"
    # ...but an ACK only means "broker accepted", so nothing may be recorded.
    assert not ack_path.exists()
    assert not trades_path.exists()
    assert get_ack_write_failure_count() == 0


# ---------------------------------------------------------------------------
# Negative: append-only means duplicate client_order_ids are never deduped
# ---------------------------------------------------------------------------


def test_duplicate_client_order_id_retains_both_ack_rows(tmp_path) -> None:
    path = tmp_path / "order_acks_log.csv"

    assert append_order_ack(
        "AAPL",
        "buy",
        100.0,
        1.0,
        client_order_id="dup-client-id",
        broker_order_id="broker-a",
        path=str(path),
    ) is True
    # Same client id, later retry/duplicate submission.
    assert append_order_ack(
        "AAPL",
        "buy",
        100.5,
        1.0,
        client_order_id="dup-client-id",
        broker_order_id="broker-b",
        path=str(path),
    )

    rows = pd.read_csv(path)
    assert list(rows.columns) == ORDER_ACK_LOG_COLUMNS
    assert len(rows) == 2  # append-only audit trail, never deduped
    assert rows["client_order_id"].tolist() == ["dup-client-id", "dup-client-id"]
    assert rows["broker_order_id"].tolist() == ["broker-a", "broker-b"]
    assert rows["status"].tolist() == ["accepted", "accepted"]
    assert "pnl" not in rows.columns
