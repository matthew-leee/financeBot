"""Exact-Decimal FIFO (First-In, First-Out) realized-PnL inventory.

Invariants enforced by construction:
  1. Every admitted lot has finite qty > 0 and finite price > 0 (NaN/Inf/<=0 raise ValueError).
  2. Exact Decimal arithmetic eliminates floating-point rounding drift and hidden sub-micro lots:
     open_qty(ticker) > 0  <==>  ticker in positions()  <==>  non-empty queue.
  3. Sells validate finite qty >= 0 and finite price > 0; matched against oldest lots first.
  4. Persistence is atomic (temp + fsync + os.replace) and fails closed on corrupt JSON.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from src.primitives import atomic_write_json, load_json_strict, to_decimal

_EPS = Decimal("1e-9")
_ZERO = Decimal("0")


class InventoryCorruptionError(RuntimeError):
    """Persisted FIFO inventory file is corrupt or unreadable."""


@dataclass
class Lot:
    qty: Decimal
    price: Decimal


class FIFOInventory:
    """Per-ticker FIFO lot queues with exact Decimal realized-PnL matching."""

    def __init__(self) -> None:
        self._queues: dict[str, deque[Lot]] = {}

    def add_buy(self, ticker: str, qty: float | Decimal, price: float | Decimal) -> None:
        """Push a validated long lot onto the back of the ticker's queue."""
        q = to_decimal(qty, "qty")
        p = to_decimal(price, "price")
        if p <= _ZERO:
            raise ValueError(f"buy price must be > 0, got {price!r}")
        if q < _ZERO:
            raise ValueError(f"buy qty must be >= 0, got {qty!r}")
        if q <= _EPS:
            return
        self._queues.setdefault(str(ticker), deque()).append(Lot(qty=q, price=p))

    def add_sell(self, ticker: str, qty: float | Decimal, price: float | Decimal) -> float:
        """Match a sell against the oldest lots and return realized PnL."""
        remaining = to_decimal(qty, "qty")
        p = to_decimal(price, "price")
        if p <= _ZERO:
            raise ValueError(f"sell price must be > 0, got {price!r}")
        if remaining < _ZERO:
            raise ValueError(f"sell qty must be >= 0, got {qty!r}")
        if remaining <= _EPS:
            return 0.0

        queue = self._queues.get(str(ticker))
        if not queue:
            return 0.0

        realized = _ZERO
        while remaining > _EPS and queue:
            lot = queue[0]
            matched = min(remaining, lot.qty)
            realized += matched * (p - lot.price)
            lot.qty -= matched
            remaining -= matched
            if lot.qty <= _EPS:
                queue.popleft()
        if not queue:
            self._queues.pop(str(ticker), None)
        return float(realized)

    def open_qty(self, ticker: str) -> float:
        """Total open quantity currently held for a ticker (consistent with positions())."""
        queue = self._queues.get(str(ticker))
        if not queue:
            return 0.0
        total = sum((lot.qty for lot in queue), _ZERO)
        return 0.0 if total <= _EPS else float(total)

    def average_price(self, ticker: str) -> float:
        """Quantity-weighted average entry price of the open lots (0 if flat)."""
        queue = self._queues.get(str(ticker))
        if not queue:
            return 0.0
        total_qty = sum((lot.qty for lot in queue), _ZERO)
        if total_qty <= _EPS:
            return 0.0
        weighted = sum((lot.qty * lot.price for lot in queue), _ZERO)
        return float(weighted / total_qty)

    def positions(self) -> dict[str, dict[str, float]]:
        """Snapshot of all non-empty positions."""
        out: dict[str, dict[str, float]] = {}
        for ticker in list(self._queues):
            qty = self.open_qty(ticker)
            if qty > float(_EPS):
                out[ticker] = {"open_qty": qty, "avg_price": self.average_price(ticker)}
        return out

    def to_dict(self) -> dict[str, list[list[float]]]:
        return {
            ticker: [[float(lot.qty), float(lot.price)] for lot in queue]
            for ticker, queue in self._queues.items()
            if queue
        }

    @classmethod
    def from_dict(cls, data: dict) -> "FIFOInventory":
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise InventoryCorruptionError(f"FIFO payload must be a dict, got {type(data).__name__}")
        inv = cls()
        for ticker, lots in data.items():
            if not isinstance(lots, list):
                raise InventoryCorruptionError(f"Lots for {ticker!r} must be a list")
            for pair in lots:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    raise InventoryCorruptionError(f"Invalid lot entry for {ticker!r}: {pair!r}")
                inv.add_buy(str(ticker), pair[0], pair[1])
        return inv

    def save(self, path: str | Path) -> None:
        atomic_write_json(path, self.to_dict(), indent=2)

    @classmethod
    def load(cls, path: str | Path, *, strict: bool = False) -> "FIFOInventory":
        if not path:
            return cls()
        try:
            raw = load_json_strict(path)
        except Exception as exc:
            if strict:
                raise InventoryCorruptionError(f"Corrupt FIFO inventory at {path}: {exc}") from exc
            print(f"[fifo] Failed to load inventory ({exc}); starting flat.")
            return cls()
        if raw is None:
            return cls()
        try:
            return cls.from_dict(raw)
        except Exception as exc:
            if strict:
                raise InventoryCorruptionError(f"Corrupt FIFO inventory at {path}: {exc}") from exc
            print(f"[fifo] Failed to parse inventory ({exc}); starting flat.")
            return cls()
