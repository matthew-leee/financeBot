"""Trade and order-acknowledgement CSV writers.

``append_order_ack`` records that the broker accepted an order intent. It is
deliberately separate from fills: an ACK is not an execution and must never
mutate FIFO inventory or fabricate realized PnL.

``append_trade`` remains the legacy FIFO-derived CSV helper for existing tests,
backtests, and callers. The live runtime does not use it for ACK logging; the
authoritative accounting ledger consumes actual broker FILL/CFEE activities.
"""

from __future__ import annotations

import csv
import logging
import os
from datetime import datetime, timezone

import config
from src.fifo import FIFOInventory

logger = logging.getLogger(__name__)

# Canonical column order shared by live logging, the dashboard, and backtests.
TRADE_LOG_COLUMNS: list[str] = [
    "timestamp",
    "ticker",
    "side",
    "price",
    "size",
    "pnl",
]

ORDER_ACK_LOG_COLUMNS: list[str] = [
    "timestamp",
    "client_order_id",
    "broker_order_id",
    "ticker",
    "side",
    "reference_price",
    "size",
    "status",
    "reason",
]

# Observability for the ACK path. A failed ACK write must never kill the trading
# loop, but it must never be invisible either: a submitted order with no ACK row
# is a real audit gap, so the failure is counted here for operators/monitoring.
ACK_WRITE_FAILURE_COUNT: int = 0


def get_ack_write_failure_count() -> int:
    """Return how many order-ACK writes have failed since start-up or reset."""
    return ACK_WRITE_FAILURE_COUNT


def reset_ack_write_failure_count() -> None:
    """Zero the ACK failure counter (tests / operator acknowledgement)."""
    global ACK_WRITE_FAILURE_COUNT
    ACK_WRITE_FAILURE_COUNT = 0


def append_order_ack(
    ticker: str,
    side: str,
    reference_price: float,
    size: float,
    *,
    client_order_id: str = "",
    broker_order_id: str = "",
    status: str = "accepted",
    reason: str = "",
    timestamp: str | None = None,
    path: str | None = None,
) -> bool:
    """Append one broker order acknowledgement without touching FIFO state.

    ``reference_price`` is the decision/arrival reference only. It is not a
    fill price; realized PnL belongs exclusively to the authoritative ledger.
    """
    path = path or config.ORDER_ACK_LOG_PATH
    timestamp = timestamp or datetime.now(timezone.utc).isoformat()

    try:
        file_exists = os.path.exists(path) and os.path.getsize(path) > 0
        with open(path, "a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=ORDER_ACK_LOG_COLUMNS)
            if not file_exists:
                writer.writeheader()
            writer.writerow(
                {
                    "timestamp": timestamp,
                    "client_order_id": client_order_id,
                    "broker_order_id": broker_order_id,
                    "ticker": ticker,
                    "side": side.lower(),
                    "reference_price": round(float(reference_price), 6),
                    "size": round(float(size), 6),
                    "status": status,
                    "reason": reason,
                }
            )
        return True
    except Exception as exc:  # noqa: BLE001 -- logging must not kill the loop
        # I4: surface the audit gap (counter + WARN) instead of failing silently.
        global ACK_WRITE_FAILURE_COUNT
        ACK_WRITE_FAILURE_COUNT += 1
        print(f"[trade_log] WARN: Failed to append order ack for {ticker}: {exc}")
        # Format the raw values only: re-casting here could raise a second time
        # and defeat the "never raises into the trading loop" contract (I4).
        logger.warning(
            "Failed to append order ack for %s (side=%s size=%s ref=%r): %s",
            ticker,
            side,
            size,
            reference_price,
            exc,
        )
        return False


def _inventory_path(path: str | None = None) -> str:
    """Inventory path is injectable for tests, config-backed for live runs."""
    return path or config.INVENTORY_STATE_PATH


def _calculate_fifo_pnl(
    ticker: str,
    side: str,
    price: float,
    size: float,
    inventory_path: str | None = None,
) -> float:
    """
    Apply the trade to persisted FIFO inventory and return realized PnL.

    BUY rows always record zero realized PnL. SELL rows consume oldest lots and
    return the exact FIFO realized PnL. State is saved after every valid trade so
    restarts preserve cost basis.
    """
    inventory = FIFOInventory.load(_inventory_path(inventory_path))
    normalized_side = side.lower()

    if normalized_side == "buy":
        inventory.add_buy(ticker, size, price)
        realized_pnl = 0.0
    elif normalized_side == "sell":
        realized_pnl = inventory.add_sell(ticker, size, price)
    else:
        # Unknown sides should never happen; log zero and avoid mutating state.
        print(f"[trade_log] Unknown side '{side}' for {ticker}; FIFO not updated.")
        return 0.0

    inventory.save(_inventory_path(inventory_path))
    return round(realized_pnl, 6)


def append_trade(
    ticker: str,
    side: str,
    price: float,
    size: float,
    pnl: float | None = None,
    timestamp: str | None = None,
    path: str | None = None,
    inventory_path: str | None = None,
) -> float:
    """
    Append one trade row to the CSV, writing a header if the file is new.

    The `pnl` argument is kept for backward compatibility but intentionally
    ignored for BUY/SELL rows. Recorded PnL is always FIFO-derived here.
    Returns the realized PnL that was written (0 on logging failure).
    """
    path = path or config.TRADES_LOG_PATH
    timestamp = timestamp or datetime.now(timezone.utc).isoformat()

    try:
        realized_pnl = _calculate_fifo_pnl(ticker, side, price, size, inventory_path)
        file_exists = os.path.exists(path) and os.path.getsize(path) > 0
        with open(path, "a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=TRADE_LOG_COLUMNS)
            if not file_exists:
                writer.writeheader()
            writer.writerow(
                {
                    "timestamp": timestamp,
                    "ticker": ticker,
                    "side": side.lower(),
                    "price": round(float(price), 6),
                    "size": round(float(size), 6),
                    "pnl": round(float(realized_pnl), 6),
                }
            )
        return realized_pnl
    except Exception as exc:  # noqa: BLE001 -- logging must not kill the loop
        print(f"[trade_log] Failed to append trade for {ticker}: {exc}")
        return 0.0
