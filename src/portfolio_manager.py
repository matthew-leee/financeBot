"""
Portfolio Manager -- broker truth, fills, FIFO inventory, and reconciliation.

This module is the ONLY live writer of orders, fills, and inventory state in the
dual-horizon engine. Its defining rule: live PnL and FIFO lots are derived from
actual BrokerFill events, never from requested order size or a stale bar close.
That fixes four legacy bugs at once:

  * FIFO based on requested size instead of actual fill.
  * Trade log using stale bar close instead of the true execution price.
  * No partial-fill handling.
  * No broker/internal reconciliation, slippage, or fee accounting.

Fills are applied exactly once (idempotent by fill_id) so a broker that replays
recent fills can never double-count inventory or PnL.
"""

from __future__ import annotations

import csv
import json
import math
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

import config
from src.broker import BrokerTruthOk, BrokerUnavailableError
from src.fifo import FIFOInventory
from src.primitives import atomic_write_json, canonical_symbol, finite_or_none
from src.trade_log import TRADE_LOG_COLUMNS


class PortfolioStateCorruptError(RuntimeError):
    """Raised when persisted portfolio_state.json exists but cannot be parsed."""

_FLAT_EPS = 1e-12

_DUST_THRESHOLD = 1e-6

_MISSING_WITHDRAWABLE = object()

def _cash_amount(value: object) -> float | None:
    """A finite broker cash figure as float, else None (unknown, fail closed)."""
    return finite_or_none(value)

def _canonical_symbol(symbol: object) -> str:
    """Canonicalize symbol via shared primitive."""
    return canonical_symbol(symbol)

ORDERS_LOG_COLUMNS: list[str] = [
    "submitted_at",
    "client_order_id",
    "broker_order_id",
    "symbol",
    "side",
    "requested_qty",
    "order_type",
    "limit_price",
    "reduce_only",
    "reason",
    "status",
]

FILLS_LOG_COLUMNS: list[str] = [
    "filled_at",
    "fill_id",
    "broker_order_id",
    "symbol",
    "side",
    "actual_qty",
    "actual_price",
    "fees",
    "realized_pnl",
    "arrival_price",
    "slippage_bps",
    "liquidity_flag",
    "decision_time",
    "reference_price",
    "fill_time",
    "fill_price",
]

@dataclass(frozen=True)
class BrokerFill:
    """Actual broker execution event.

    ``decision_time`` / ``reference_price`` are optional: a real broker fill has
    neither, and the portfolio manager resolves both from the order it submitted.
    A replay fill model can set them directly so the fills log still carries the
    decision that produced it.
    """

    fill_id: str
    order_id: str
    symbol: str
    side: Literal["buy", "sell"]
    filled_qty: float
    filled_price: float
    filled_at: datetime
    fees: float
    liquidity_flag: str | None = None
    decision_time: datetime | None = None
    reference_price: float | None = None

@dataclass(frozen=True)
class BrokerPosition:
    """Broker-reported position."""

    symbol: str
    quantity: float
    market_value: float
    avg_entry_price: float
    unrealized_pnl: float

@dataclass(frozen=True)
class PortfolioSnapshot:
    """Reconciled portfolio state."""

    as_of: datetime
    equity: float
    cash: float
    positions: dict[str, BrokerPosition]
    internal_weights: dict[str, float]
    gross_exposure: float
    net_exposure: float
    realized_pnl: float
    unrealized_pnl: float

    def weight(self, symbol: str) -> float:
        """Return market_value / equity for symbol, or 0 if flat."""
        pos = self.positions.get(_canonical_symbol(symbol)) or self.positions.get(symbol)
        if pos is None or self.equity <= 0:
            return 0.0
        return pos.market_value / self.equity

    @property
    def risk_internal_weights(self) -> dict[str, float]:
        """Weights of risky positions only (excludes active cash-equivalent treasury sweep)."""
        from src.primitives import is_treasury_sweep_symbol

        return {
            sym: w
            for sym, w in self.internal_weights.items()
            if not is_treasury_sweep_symbol(sym)
        }

    @property
    def risk_gross_exposure(self) -> float:
        """Gross exposure of risky positions only (excludes active treasury sweep)."""
        return float(sum(abs(w) for w in self.risk_internal_weights.values()))

    @property
    def risk_net_exposure(self) -> float:
        """Net exposure of risky positions only (excludes active treasury sweep)."""
        return float(sum(self.risk_internal_weights.values()))

    @property
    def risk_largest_symbol_weight(self) -> float:
        """Largest single-symbol absolute weight among risky positions only."""
        rw = self.risk_internal_weights
        return float(max((abs(w) for w in rw.values()), default=0.0))

@dataclass(frozen=True)
class ReconciliationDiff:
    """Difference between broker truth and internal FIFO state."""

    symbol: str
    broker_qty: float
    internal_qty: float
    qty_diff: float
    broker_avg_price: float | None
    internal_avg_price: float | None
    severity: Literal["none", "minor", "major"]

def _to_utc(ts: datetime | None) -> datetime:
    """Coerce a timestamp to aware UTC (``None`` -> now, ISO string accepted).

    Broker payloads (and the fills/orders CSV mirrors of them) carry timestamps
    as ISO strings as often as datetimes, so a string is parsed instead of
    raising ``AttributeError``; an unparseable one falls back to ``now`` exactly
    like a missing one.
    """
    if ts is None:
        return datetime.now(timezone.utc)
    if isinstance(ts, str):
        parsed = _parse_optional_ts(ts)
        return parsed if parsed is not None else datetime.now(timezone.utc)
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)

def _get(obj: object, name: str, default=None):
    """Read attribute or dict key from a broker payload."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)

def _num_or_none(value: object) -> float | None:
    """Best-effort finite float (None/NaN/text -> None)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None

def _finite_positive_float(value: object) -> float | None:
    """Positive finite float (``None``/NaN/inf/<=0/text -> None)."""
    number = _num_or_none(value)
    return number if number is not None and number > 0.0 else None

def _parse_optional_ts(value: object) -> datetime | None:
    """Parse an optional ISO string / datetime into aware UTC, or None.

    A fill payload may carry its decision timestamp as an ISO string (the fills
    log format) or as a datetime (an in-memory ``BrokerFill``). Anything that
    cannot be proven to be a timestamp is ``None`` -- the decision clock is then
    unknown, never guessed.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return _to_utc(value)
    if isinstance(value, str) and value.strip():
        try:
            return _to_utc(
                datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            )
        except ValueError:
            return None
    return None

def _norm_symbol(symbol: object) -> str:
    """Key for per-symbol bookkeeping (crypto pairs canonicalized)."""
    return _canonical_symbol(symbol)

class PortfolioManager:
    """Owns order lifecycle, fill processing, FIFO inventory, and reconciliation."""

    def __init__(
        self,
        *,
        broker: object,
        fifo_inventory: FIFOInventory | None = None,
        state_path: str | None = None,
        orders_log_path: str | None = None,
        fills_log_path: str | None = None,
        trades_log_path: str | None = None,
    ) -> None:
        self.broker = broker
        self.fifo = fifo_inventory or FIFOInventory()
        self.state_path = state_path or config.PORTFOLIO_STATE_PATH
        self.orders_log_path = orders_log_path or config.ORDERS_LOG_PATH
        self.fills_log_path = fills_log_path or config.FILLS_LOG_PATH
        self.trades_log_path = trades_log_path or config.TRADES_LOG_PATH

        self.processed_fill_ids: set[str] = set()
        self.realized_pnl: float = 0.0
        self._order_ref_price: dict[str, float] = {}
        self._order_decision_time: dict[str, str] = {}
        self.causality_violations: int = 0
        self._pending_buy_notional: dict[str, dict] = {}
        self._pending_reduce_qty: dict[str, float] = {}
        self._pending_reduce_orders: dict[str, dict] = {}
        self._broker_position_qty_seen: dict[str, float] = {}
        self._last_submit_ambiguous: bool = False
        self._load_state()

    def submit_order_intent(self, intent: object) -> str | None:
        """Submit an order intent to the broker and log it."""
        self._last_submit_ambiguous = False
        quantity = finite_or_none(_get(intent, "quantity", 0.0))
        if quantity is None or quantity <= 0.0:
            print("[pm] Refusing order intent with non-finite or non-positive quantity.")
            return None

        symbol = _get(intent, "symbol")
        side = _get(intent, "side")
        reduce_only = bool(_get(intent, "reduce_only", False))
        norm_sym = _norm_symbol(symbol)

        if reduce_only:
            self._sync_pending_reductions()
            broker_qty = self._broker_position_qty(symbol)
            if abs(broker_qty) <= _FLAT_EPS:
                print(f"[pm] reduce_only order for flat {symbol}; skipping.")
                return None
            closes_position = (side == "sell" and broker_qty > 0.0) or (
                side == "buy" and broker_qty < 0.0
            )
            if not closes_position:
                print(
                    f"[pm] Refusing reduce_only {side} {symbol}: held qty="
                    f"{broker_qty:g} is not a position this side would reduce."
                )
                return None
            already_reserved = float(self._pending_reduce_qty.get(norm_sym, 0.0))
            remaining_reducible = max(0.0, abs(broker_qty) - already_reserved)
            if quantity > remaining_reducible + 1e-9:
                print(
                    f"[pm] Refusing reduce_only {side} {quantity:g} {symbol}: "
                    f"exceeds remaining reducible quantity "
                    f"{remaining_reducible:g} (held {abs(broker_qty):g}, "
                    f"already reserved by pending reductions "
                    f"{already_reserved:g})."
                )
                return None

        existing_cid = str(_get(intent, "client_order_id", "") or "").strip()
        client_order_id = existing_cid if existing_cid else str(uuid.uuid4())

        if side == "buy" and not reduce_only and config.ENFORCE_SETTLED_CASH_GATE:
            ok, available = self._settled_cash_allows(quantity, intent)
            if not ok:
                avail_txt = f"{available:.2f}" if available is not None else "UNKNOWN"
                print(
                    f"[pm] BLOCKED buy {quantity} {symbol}: exceeds settled cash "
                    f"(available={avail_txt})."
                )
                self._append_row(
                    self.orders_log_path,
                    ORDERS_LOG_COLUMNS,
                    {
                        "submitted_at": _to_utc(None).isoformat(),
                        "client_order_id": client_order_id,
                        "broker_order_id": "",
                        "symbol": symbol,
                        "side": side,
                        "requested_qty": round(quantity, 6),
                        "order_type": _get(intent, "order_style", "market"),
                        "limit_price": _get(intent, "limit_price")
                        if _get(intent, "limit_price") is not None
                        else "",
                        "reduce_only": reduce_only,
                        "reason": _get(intent, "reason", ""),
                        "status": "blocked_settled_cash",
                    },
                )
                return None

        order_style = _get(intent, "order_style", "market")
        limit_price = _get(intent, "limit_price")
        reason = _get(intent, "reason", "")

        broker_order_id = self._broker_submit(intent, client_order_id)
        status = "submitted" if broker_order_id else "rejected"

        pending_buy_live = bool(broker_order_id) or self._last_submit_ambiguous
        if pending_buy_live and side == "buy":
            self._record_pending_buy(
                client_order_id, broker_order_id or client_order_id, quantity, intent
            )
        if pending_buy_live and reduce_only:
            self._pending_reduce_qty[norm_sym] = (
                float(self._pending_reduce_qty.get(norm_sym, 0.0)) + abs(quantity)
            )
            order_key = str(broker_order_id or client_order_id)
            self._pending_reduce_orders[order_key] = {
                "symbol": norm_sym,
                "side": str(side).lower(),
                "qty": float(quantity),
                "client_order_id": client_order_id,
                "broker_order_id": str(broker_order_id or ""),
                "ts": _to_utc(None).isoformat(),
            }

        intent_ref = _num_or_none(_get(intent, "reference_price"))
        ref_price = (
            intent_ref
            if intent_ref and intent_ref > 0
            else (limit_price if limit_price else self._reference_price(symbol))
        )
        decision_time = _to_utc(_get(intent, "decision_time"))
        if broker_order_id and ref_price:
            self._order_ref_price[str(broker_order_id)] = float(ref_price)
            self._order_ref_price[client_order_id] = float(ref_price)
        if broker_order_id:
            stamp = decision_time.isoformat()
            self._order_decision_time[str(broker_order_id)] = stamp
            self._order_decision_time[client_order_id] = stamp

        self._append_row(
            self.orders_log_path,
            ORDERS_LOG_COLUMNS,
            {
                "submitted_at": _to_utc(None).isoformat(),
                "client_order_id": client_order_id,
                "broker_order_id": broker_order_id or "",
                "symbol": symbol,
                "side": side,
                "requested_qty": round(quantity, 6),
                "order_type": order_style,
                "limit_price": limit_price if limit_price is not None else "",
                "reduce_only": reduce_only,
                "reason": reason,
                "status": status,
            },
        )
        self._save_state()
        return broker_order_id

    def _broker_position_quantities(self) -> dict[str, float] | None:
        """Signed broker quantity per symbol, or ``None`` when unknown.

        Distinct from :meth:`_broker_positions` on purpose: that helper swallows
        a broker failure and returns an EMPTY mapping, which is indistinguishable
        from a genuinely flat account. Reservation bookkeeping must not read a
        failed read as "everything is closed", so it uses this strict variant.
        """
        fn = getattr(self.broker, "get_all_positions", None)
        if not callable(fn):
            return None
        try:
            raw_positions = list(fn())
        except Exception as exc:  # noqa: BLE001 -- unknown truth, keep reserves
            print(f"[pm] Failed to fetch broker positions: {exc}")
            return None
        ok_fn = getattr(self.broker, "last_positions_ok", None)
        if callable(ok_fn) and ok_fn() is False:
            return None
        quantities: dict[str, float] = {}
        for raw in raw_positions:
            if isinstance(raw, BrokerPosition):
                symbol = _canonical_symbol(raw.symbol)
                qty = float(raw.quantity)
            else:
                symbol = _canonical_symbol(_get(raw, "symbol"))
                qty = float(_get(raw, "qty") or _get(raw, "quantity") or 0.0)
            quantities[symbol] = qty
        return quantities

    def _sync_pending_reductions(self) -> None:
        """Release reservations that broker truth shows are already consumed.

        A pending ``reduce_only`` order reserves part of the held position so a
        duplicate full-size reduction is refused (I1). Once the broker reports
        the position SHRANK past the last snapshot, that size has left the
        account: the reservation it was holding is released so the remaining
        position stays closable. Reservations never grow here, and an unknown
        broker read leaves them untouched (fail closed on the de-risk side is
        the safe direction: it can only refuse an order, never open exposure).
        """
        quantities = self._broker_position_quantities()
        if quantities is None:
            return
        for sym in list(self._pending_reduce_qty):
            now_abs = abs(quantities.get(sym, 0.0))
            signed_previous = self._broker_position_qty_seen.get(sym)
            previous = None if signed_previous is None else abs(signed_previous)
            if now_abs <= _FLAT_EPS:
                self._forget_pending_reduction(sym)
                continue
            reserved = float(self._pending_reduce_qty[sym])
            if previous is not None and now_abs < previous - 1e-12:
                consumed = previous - now_abs
                reserved -= consumed
            reserved = min(reserved, now_abs)
            if reserved <= 1e-9:
                self._forget_pending_reduction(sym)
            else:
                self._pending_reduce_qty[sym] = reserved
        self._broker_position_qty_seen = {
            sym: float(qty) for sym, qty in quantities.items()
        }

    def _forget_pending_reduction(self, norm_sym: str) -> None:
        """Drop the reservation AND its per-order entries for ``norm_sym``."""
        self._pending_reduce_qty.pop(norm_sym, None)
        for key in [
            key
            for key, entry in self._pending_reduce_orders.items()
            if _norm_symbol(entry.get("symbol")) == norm_sym
        ]:
            self._pending_reduce_orders.pop(key, None)

    def _pending_reduction_key(self, norm_sym: str, order_id: str) -> str | None:
        """The tracked pending-reduction entry ``order_id`` names, or None."""
        if not order_id:
            return None
        for key, entry in self._pending_reduce_orders.items():
            if _norm_symbol(entry.get("symbol")) != norm_sym:
                continue
            if order_id in {
                str(key),
                str(entry.get("client_order_id") or ""),
                str(entry.get("broker_order_id") or ""),
            }:
                return str(key)
        return None

    def _has_pending_reduction_orders(self, norm_sym: str) -> bool:
        """Is there per-order evidence for a pending reduction of ``norm_sym``?"""
        return any(
            _norm_symbol(entry.get("symbol")) == norm_sym
            for entry in self._pending_reduce_orders.values()
        )

    def _consume_pending_reduction(
        self, symbol: str, quantity: float, *, order_id: str = "", side: str = ""
    ) -> None:
        """Consume ``quantity`` of the reservation held for ``symbol`` (I1/I4).

        A fill is the event that spends a reservation -- but only the fill of
        the ORDER that reserved the shares. An unrelated ``buy`` on a long
        position used to spend a pending ``sell`` reduction's reservation, which
        released those shares for a second full-size sell (the exact oversell
        I1/I4 forbids). A fill therefore consumes only when:

        * its ``order_id`` names a tracked pending reduction for this symbol, or
        * there is NO per-order evidence for the symbol (a legacy/restored
          reservation) and its side is this position's REDUCING side
          (long -> sell, short -> buy).

        The broker-truth baseline is moved by the same amount so the later
        snapshot comparison in :meth:`_sync_pending_reductions` does not charge
        this fill twice.
        """
        norm_sym = _norm_symbol(symbol)
        reserved = float(self._pending_reduce_qty.get(norm_sym, 0.0))
        if reserved <= 0.0:
            self._forget_pending_reduction(norm_sym)
            return
        order_key = str(order_id or "")
        matched_key = self._pending_reduction_key(norm_sym, order_key)
        if matched_key is None:
            if self._has_pending_reduction_orders(norm_sym):
                return
            held_qty = self._broker_position_qty_seen.get(norm_sym)
            reducing_side = (
                "sell" if held_qty is not None and held_qty > 0.0
                else "buy" if held_qty is not None and held_qty < 0.0
                else ""
            )
            if str(side or "").lower() != reducing_side:
                return
        else:
            self._pending_reduce_orders.pop(matched_key, None)
        filled = abs(float(quantity))
        remaining = reserved - filled
        if remaining <= 1e-9:
            self._forget_pending_reduction(norm_sym)
        else:
            self._pending_reduce_qty[norm_sym] = remaining
        baseline = self._broker_position_qty_seen.get(norm_sym)
        if baseline is not None and baseline > 0.0:
            self._broker_position_qty_seen[norm_sym] = max(0.0, baseline - filled)
        elif baseline is not None and baseline < 0.0:
            self._broker_position_qty_seen[norm_sym] = min(0.0, baseline + filled)

    def _withdrawable_cash(self) -> float | None:
        """Withdrawable/settled cash from the broker, or None when unknown.

        SPEC-W2-05 I2 / Sub-task 0A-9: ``get_withdrawable_cash`` is the ONLY
        settled-funds source. A broker that DEFINES it and answers ``None`` is
        stating "settled cash is unproven" -- that is a refusal, not a source
        that happens to be empty, so raw ``get_cash()`` must NOT be substituted
        (on a T+1 cash account raw cash includes unsettled sale proceeds, and
        spending it is exactly the overdraft this gate exists to prevent).

        The legacy ``get_cash()`` fallback survives ONLY for a broker double
        that does not implement ``get_withdrawable_cash`` at all (``MockBroker``
        and friends). A double that simulates "method absent" by raising
        ``AttributeError`` from the method counts as absent for that reason; any
        OTHER exception from a present accessor is an unproven settlement
        source and fails closed.
        """
        fn = getattr(self.broker, "get_withdrawable_cash", None)
        if callable(fn):
            try:
                settled = fn()
            except AttributeError:
                settled = _MISSING_WITHDRAWABLE
            except Exception:  # noqa: BLE001 -- unproven settlement -> fail closed
                return None
            if settled is not _MISSING_WITHDRAWABLE:
                return _cash_amount(settled)

        cash_fn = getattr(self.broker, "get_cash", None)
        if callable(cash_fn):
            try:
                return _cash_amount(cash_fn())
            except Exception:  # noqa: BLE001 -- unknown cash
                return None
        return None

    def _settled_cash_allows(self, quantity: float, intent: object) -> tuple[bool, float | None]:
        """
        True when this BUY fits inside settled cash minus pending commitments.

        Notional uses the limit price when present; otherwise the last known
        reference price; otherwise the hard MAX_POSITION_SIZE cap as a worst
        case. Unknown funds fail closed (buy blocked, sells unaffected).
        """
        symbol = _get(intent, "symbol")
        limit_price = _get(intent, "limit_price")
        price: float | None = None
        if limit_price is not None:
            try:
                p = float(limit_price)
                price = p if p > 0 else None
            except (TypeError, ValueError):
                price = None
        if price is None:
            price = self._reference_price(symbol)
        if price:
            notional = quantity * price
        else:
            notional = config.MAX_POSITION_SIZE

        available = self._withdrawable_cash()
        if available is None:
            return False, None  # fail closed

        pending = self.pending_buy_notional_total()
        return (notional <= available - pending + config.SETTLED_CASH_EPSILON), available

    def _record_pending_buy(
        self, client_order_id: str, broker_order_id: str, quantity: float, intent: object
    ) -> None:
        """Commit this buy's notional against settled cash until it fills."""
        symbol = _get(intent, "symbol")
        limit_price = _get(intent, "limit_price")
        price = None
        if limit_price is not None:
            try:
                p = float(limit_price)
                price = p if p > 0 else None
            except (TypeError, ValueError):
                price = None
        if price is None:
            price = self._reference_price(symbol)
        notional = quantity * price if price else config.MAX_POSITION_SIZE

        entry = {
            "commitment_id": str(client_order_id),
            "notional": round(float(notional), 6),
            "remaining_qty": float(quantity),
            "unit_price": float(price) if price else (float(notional) / float(quantity) if quantity > 0 else 0.0),
            "ts": _to_utc(None).isoformat(),
            "symbol": _canonical_symbol(symbol),
        }
        self._pending_buy_notional[str(client_order_id)] = dict(entry)
        if broker_order_id:
            self._pending_buy_notional[str(broker_order_id)] = dict(entry)

    def _release_pending_buy(
        self,
        order_id: str,
        *,
        filled_qty: float | None = None,
        filled_price: float | None = None,
    ) -> None:
        """Decrement (partial fill) or fully release the buy commitment for ``order_id``."""
        entry = self._pending_buy_notional.get(str(order_id))
        if entry is None:
            return
        cid = entry.get("commitment_id")
        sig = (entry.get("symbol"), entry.get("notional"), entry.get("ts"))
        matching_keys = [
            key
            for key, other in list(self._pending_buy_notional.items())
            if (cid is not None and other.get("commitment_id") == cid)
            or (cid is None and (other.get("symbol"), other.get("notional"), other.get("ts")) == sig)
        ]

        fq = finite_or_none(filled_qty)
        if fq is not None and fq > 0.0 and entry.get("remaining_qty") is not None:
            rem_qty = max(0.0, float(entry["remaining_qty"]) - fq)
            unit_px = finite_or_none(entry.get("unit_price")) or finite_or_none(filled_price) or 0.0
            if rem_qty > 1e-9:
                rem_notional = round(
                    max(0.0, float(entry.get("notional", 0.0)) - fq * unit_px), 6
                )
                if rem_notional > 1e-6:
                    for key in matching_keys:
                        self._pending_buy_notional[key]["remaining_qty"] = rem_qty
                        self._pending_buy_notional[key]["notional"] = rem_notional
                    return

        for key in matching_keys:
            self._pending_buy_notional.pop(key, None)

    def pending_buy_notional_total(
        self, *, exclude_symbols: object = ()
    ) -> float:
        """Total notional of UNFILLED buy commitments (deduplicated by commitment_id)."""
        self._prune_pending_buys()
        excluded = {_canonical_symbol(symbol) for symbol in (exclude_symbols or ())}
        seen: set[object] = set()
        total = 0.0
        for entry in self._pending_buy_notional.values():
            if _canonical_symbol(entry.get("symbol") or "") in excluded:
                continue
            dedup_key = (
                ("cid", entry["commitment_id"])
                if entry.get("commitment_id")
                else ("sig", entry.get("symbol"), entry.get("notional"), entry.get("ts"))
            )
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            val = finite_or_none(entry.get("notional", 0.0))
            if val is not None and val > 0.0:
                total += val
        return round(total, 6)

    def _prune_pending_buys(self) -> int:
        """
        Drop stale commitments (unparseable or older than the max age).

        NOTE: mirrored entries (same commitment under client AND broker id)
        are intentional and must survive this prune -- _release_pending_buy
        needs whichever id the fill reports.
        """
        now = _to_utc(None)
        max_age = timedelta(seconds=int(config.PENDING_BUY_MAX_AGE_SECONDS))
        stale = []
        for key, entry in self._pending_buy_notional.items():
            try:
                ts = datetime.fromisoformat(str(entry.get("ts")))
                if _to_utc(ts) < now - max_age:
                    stale.append(key)
            except (TypeError, ValueError):
                stale.append(key)  # unparseable -> treat as stale
        for key in stale:
            del self._pending_buy_notional[key]
        return len(stale)

    def poll_and_apply_fills(self) -> list[BrokerFill]:
        """Poll the broker for new fills and apply each exactly once."""
        try:
            raw_fills = list(self.broker.list_recent_fills())
        except Exception as exc:  # noqa: BLE001 -- polling must not kill the loop
            print(f"[pm] Failed to list recent fills: {exc}")
            return []

        fills = [self.normalize_broker_fill(raw) for raw in raw_fills]
        fills.sort(key=lambda fill: (_to_utc(fill.filled_at), fill.fill_id))

        applied: list[BrokerFill] = []
        for fill in fills:
            if fill.fill_id in self.processed_fill_ids:
                continue  # idempotency: never double-count a replayed fill
            self.apply_fill(fill)
            self.processed_fill_ids.add(fill.fill_id)
            if fill.side == "buy":
                self._release_pending_buy(
                    fill.order_id,
                    filled_qty=fill.filled_qty,
                    filled_price=fill.filled_price,
                )
            applied.append(fill)

        if applied:
            self._save_state()
        return applied

    def normalize_broker_fill(self, raw: object) -> BrokerFill:
        """Coerce a raw broker fill payload into a BrokerFill."""
        return self._normalize_fill(raw)

    def _normalize_fill(self, raw: object) -> BrokerFill:
        """Normalize a fill payload, PRESERVING its decision audit fields.

        ``decision_time`` / ``reference_price`` are part of the fill contract
        (SPEC-W2-04 / SPEC-W2-06 I1): a fill model (replay) sets them directly so
        the fills log can attribute slippage to the decision that produced the
        fill. Dropping them during normalization silently blanked the audit trail
        whenever the fill did not arrive through ``submit_order_intent`` -- i.e.
        exactly the fills with no prior order record to fall back on.
        """
        if isinstance(raw, BrokerFill):
            return BrokerFill(
                fill_id=raw.fill_id,
                order_id=raw.order_id,
                symbol=_canonical_symbol(raw.symbol),
                side=raw.side,
                filled_qty=raw.filled_qty,
                filled_price=raw.filled_price,
                filled_at=raw.filled_at,
                fees=raw.fees,
                liquidity_flag=raw.liquidity_flag,
                decision_time=_parse_optional_ts(raw.decision_time),
                reference_price=_finite_positive_float(raw.reference_price),
            )
        side = str(_get(raw, "side", "buy")).lower()
        return BrokerFill(
            fill_id=str(_get(raw, "fill_id") or _get(raw, "id")),
            order_id=str(_get(raw, "order_id") or _get(raw, "broker_order_id") or ""),
            symbol=_canonical_symbol(_get(raw, "symbol")),
            side="buy" if side == "buy" else "sell",
            filled_qty=float(_get(raw, "filled_qty") or _get(raw, "qty") or 0.0),
            filled_price=float(_get(raw, "filled_price") or _get(raw, "price") or 0.0),
            filled_at=_to_utc(_get(raw, "filled_at") or _get(raw, "timestamp")),
            fees=float(_get(raw, "fees") or 0.0),
            liquidity_flag=_get(raw, "liquidity_flag"),
            decision_time=_parse_optional_ts(_get(raw, "decision_time")),
            reference_price=_finite_positive_float(
                _get(raw, "reference_price") or _get(raw, "arrival_price")
            ),
        )

    def apply_fill(self, fill: BrokerFill) -> float:
        """Apply an actual fill to FIFO, write the fill + trade logs, return PnL.

        Two append-only artifacts are written from ONE authoritative event:

        * ``fills_log.csv`` (``FILLS_LOG_COLUMNS``) -- the raw fill truth
          including fees, slippage and liquidity flag;
        * ``trades_log.csv`` (``TRADE_LOG_COLUMNS``) -- the human/dashboard
          trade history. PnL is the FIFO realized amount already computed
          here, so the fill path owns its own PnL instead of an external
          caller having to replay the fill through ``append_trade()``.
        """
        if fill.side == "buy":
            self.fifo.add_buy(fill.symbol, fill.filled_qty, fill.filled_price)
            realized_pnl = -fill.fees
        else:
            gross = self.fifo.add_sell(fill.symbol, fill.filled_qty, fill.filled_price)
            realized_pnl = gross - fill.fees

        self._consume_pending_reduction(
            fill.symbol,
            fill.filled_qty,
            order_id=str(getattr(fill, "order_id", "") or ""),
            side=str(getattr(fill, "side", "") or ""),
        )

        fill_reference = _finite_positive_float(fill.reference_price)
        arrival_price = self._order_ref_price.get(fill.order_id)
        if arrival_price is None or float(arrival_price) <= 0.0:
            arrival_price = fill_reference
        slippage_bps: float | str = ""
        if arrival_price and arrival_price > 0:
            if fill.side == "buy":
                slippage = fill.filled_price - arrival_price
            else:
                slippage = arrival_price - fill.filled_price
            slippage_bps = slippage / arrival_price * 10000.0

        fill_time = _to_utc(fill.filled_at)
        decision_at = _parse_optional_ts(self._order_decision_time.get(fill.order_id))
        if decision_at is None:
            decision_at = _parse_optional_ts(fill.decision_time)
        if decision_at is not None and not fill_time > decision_at:
            self.causality_violations += 1
            print(
                f"[pm] NON-CAUSAL FILL {fill.symbol}: fill_time="
                f"{fill_time.isoformat()} <= decision_time="
                f"{decision_at.isoformat()} (SPEC-W2-06 I1)"
            )

        self.realized_pnl += realized_pnl
        self._append_row(
            self.fills_log_path,
            FILLS_LOG_COLUMNS,
            {
                "filled_at": _to_utc(fill.filled_at).isoformat(),
                "fill_id": fill.fill_id,
                "broker_order_id": fill.order_id,
                "symbol": fill.symbol,
                "side": fill.side,
                "actual_qty": round(fill.filled_qty, 6),
                "actual_price": round(fill.filled_price, 6),
                "fees": round(fill.fees, 6),
                "realized_pnl": round(realized_pnl, 6),
                "arrival_price": round(arrival_price, 6) if arrival_price else "",
                "slippage_bps": (
                    round(slippage_bps, 4)
                    if isinstance(slippage_bps, float)
                    else ""
                ),
                "liquidity_flag": fill.liquidity_flag or "",
                "decision_time": decision_at.isoformat() if decision_at else "",
                "reference_price": (
                    round(float(arrival_price), 6) if arrival_price else ""
                ),
                "fill_time": fill_time.isoformat(),
                "fill_price": round(fill.filled_price, 6),
            },
        )
        self._append_row(
            self.trades_log_path,
            TRADE_LOG_COLUMNS,
            {
                "timestamp": _to_utc(fill.filled_at).isoformat(),
                "ticker": fill.symbol,
                "side": fill.side,
                "price": round(fill.filled_price, 6),
                "size": round(fill.filled_qty, 6),
                "pnl": round(realized_pnl, 6),
            },
        )
        return realized_pnl

    def _reconcile_pending_orders_with_broker_open_book(
        self, broker_quantities: dict[str, float] | None = None
    ) -> bool:
        """Retire pending buys / reductions absent from the verified open book.

        Fail closed: only run when the broker exposes ``list_open_orders``
        AND explicitly confirms a complete read (``last_open_orders_ok()`` or
        ``_last_open_orders_ok``). Any error, incomplete read, or missing
        completeness signal releases NOTHING. Young commitments younger than
        ``PENDING_ORDER_OPEN_BOOK_GRACE_SECONDS`` are kept (SPEC-W2-05 I1
        venue indexing lag / ambiguous-submit protection).

        ``broker_quantities`` is the strict signed-position mapping from
        :meth:`_broker_position_quantities` (``None`` when the position read
        failed / is unknown, DISTINGUISHED from a confirmed flat ``{}``).
        When ``None``, legacy qty-only reductions are NEVER released and
        surviving per-order qty is NEVER clamped (fail closed).
        """
        if (
            not self._pending_buy_notional
            and not self._pending_reduce_orders
            and not self._pending_reduce_qty
        ):
            return False
        if not callable(getattr(self.broker, "list_open_orders", None)):
            return False
        try:
            raw_open = self.broker.list_open_orders()
        except Exception:  # noqa: BLE001 -- fail closed, release nothing
            return False
        if raw_open is None:
            return False
        try:
            if callable(getattr(self.broker, "last_open_orders_ok", None)):
                if self.broker.last_open_orders_ok() is not True:  # type: ignore[operator]
                    return False
            elif hasattr(self.broker, "_last_open_orders_ok"):
                if getattr(self.broker, "_last_open_orders_ok", None) is not True:  # type: ignore[operator]
                    return False
            else:
                return False
        except Exception:  # noqa: BLE001 -- fail closed
            return False
        try:
            open_orders = list(raw_open)
        except Exception:  # noqa: BLE001 -- fail closed
            return False
        return self._reconcile_pending_orders_list(
            open_orders, broker_quantities=broker_quantities
        )

    def _reconcile_pending_orders_list(
        self,
        open_orders: list,
        *,
        broker_quantities: dict[str, float] | None = None,
    ) -> bool:
        """Core pending-order reconciliation against a verified open-order list."""
        open_order_ids: set[str] = set()
        open_reduce_symbols: dict[str, set[str]] = {}
        for order in open_orders:
            for field in ("id", "client_order_id"):
                try:
                    value = _get(order, field)
                except Exception:  # noqa: BLE001 -- skip unusable order
                    value = None
                if value is None:
                    continue
                text = str(value).strip()
                if text:
                    open_order_ids.add(text)
            try:
                order_symbol = _norm_symbol(_get(order, "symbol"))
                side_raw = _get(order, "side")
                side_text = str(getattr(side_raw, "value", side_raw) or "").strip().lower()
            except Exception:  # noqa: BLE001 -- skip unusable order
                continue
            if order_symbol and side_text in ("buy", "sell"):
                open_reduce_symbols.setdefault(order_symbol, set()).add(side_text)

        try:
            grace_seconds = int(
                getattr(config, "PENDING_ORDER_OPEN_BOOK_GRACE_SECONDS", 120)
            )
        except (TypeError, ValueError):
            grace_seconds = 120
        now = _to_utc(None)
        grace = timedelta(seconds=max(0, grace_seconds))

        changed = False

        buy_groups: dict[tuple, list[str]] = {}
        for key, entry in list(self._pending_buy_notional.items()):
            sig = (
                entry.get("symbol"),
                entry.get("notional"),
                entry.get("ts"),
            )
            buy_groups.setdefault(sig, []).append(str(key))
        for sig, keys in buy_groups.items():
            if any(key in open_order_ids for key in keys):
                continue
            representative = self._pending_buy_notional.get(keys[0], {})
            ts_value = representative.get("ts")
            parsed_ts = _parse_optional_ts(ts_value)
            if parsed_ts is not None and (now - _to_utc(parsed_ts)) < grace:
                continue
            for key in keys:
                self._pending_buy_notional.pop(key, None)
            print(
                f"[pm] reconciled closed pending buy "
                f"(symbol={sig[0]}, notional={sig[1]}, keys={','.join(keys)})"
            )
            changed = True

        pre_tracked: dict[str, float] = {}
        for e in self._pending_reduce_orders.values():
            try:
                pre_tracked[_norm_symbol(e.get("symbol"))] = pre_tracked.get(
                    _norm_symbol(e.get("symbol")), 0.0
                ) + abs(float(e.get("qty", 0.0)))
            except (TypeError, ValueError):
                continue
        recomputed_syms: set[str] = set()
        ghost_reduce_count = 0
        for order_key, entry in list(self._pending_reduce_orders.items()):
            ids = {
                str(order_key),
                str(entry.get("client_order_id") or ""),
                str(entry.get("broker_order_id") or ""),
            } - {""}
            if ids & open_order_ids:
                continue
            ts_value = entry.get("ts")
            if ts_value is not None and str(ts_value).strip() != "":
                parsed_ts = _parse_optional_ts(ts_value)
                if parsed_ts is not None and (now - _to_utc(parsed_ts)) < grace:
                    continue
            self._pending_reduce_orders.pop(order_key, None)
            recomputed_syms.add(_norm_symbol(entry.get("symbol")))
            ghost_reduce_count += 1
            changed = True

        for sym in sorted(recomputed_syms):
            reserved_before = float(self._pending_reduce_qty.get(sym, 0.0))
            untracked_remainder = max(0.0, reserved_before - pre_tracked.get(sym, 0.0))
            surviving_tracked = 0.0
            for e in self._pending_reduce_orders.values():
                if _norm_symbol(e.get("symbol")) != sym:
                    continue
                try:
                    surviving_tracked += abs(float(e.get("qty", 0.0)))
                except (TypeError, ValueError):
                    continue
            surviving = surviving_tracked + untracked_remainder
            if broker_quantities is not None and sym in broker_quantities:
                try:
                    held = abs(float(broker_quantities[sym]))
                except (TypeError, ValueError):
                    held = None
                if held is not None:
                    surviving = min(surviving, held)
            if surviving <= 1e-9:
                self._pending_reduce_qty.pop(sym, None)
            else:
                self._pending_reduce_qty[sym] = surviving

        for sym in list(self._pending_reduce_qty):
            has_entries = any(
                _norm_symbol(e.get("symbol")) == sym
                for e in self._pending_reduce_orders.values()
            )
            if has_entries:
                continue
            if broker_quantities is None:
                continue
            if sym not in broker_quantities:
                held_qty: float | None = 0.0
            else:
                try:
                    held_qty = float(broker_quantities[sym])
                except (TypeError, ValueError):
                    held_qty = None
            if held_qty is None:
                continue
            open_sides = open_reduce_symbols.get(sym, set())
            if abs(held_qty) <= _FLAT_EPS:
                if not open_sides:
                    self._pending_reduce_qty.pop(sym, None)
                    changed = True
                continue
            reducing_side = "sell" if held_qty > 0.0 else "buy"
            if reducing_side not in open_sides:
                self._pending_reduce_qty.pop(sym, None)
                changed = True

        if ghost_reduce_count:
            print(
                f"[pm] reconciled ghost pending reductions "
                f"(retired={ghost_reduce_count}, symbols={','.join(sorted(recomputed_syms))})"
            )

        return changed

    def _reconcile_positions_and_diffs(
        self,
        broker_positions: dict[str, BrokerPosition],
        *,
        open_orders_override: list | None = None,
    ) -> list[ReconciliationDiff]:
        """Reconcile pending orders and compare verified broker positions to FIFO."""
        broker_quantities = {sym: float(pos.quantity) for sym, pos in broker_positions.items()}
        pending_qty_before = dict(self._pending_reduce_qty)
        pending_orders_before = {
            k: dict(v) for k, v in self._pending_reduce_orders.items()
        }
        for sym in list(self._pending_reduce_qty):
            now_abs = abs(broker_quantities.get(sym, 0.0))
            signed_previous = self._broker_position_qty_seen.get(sym)
            previous = None if signed_previous is None else abs(signed_previous)
            if now_abs <= _FLAT_EPS:
                self._forget_pending_reduction(sym)
                continue
            reserved = float(self._pending_reduce_qty[sym])
            if previous is not None and now_abs < previous - 1e-12:
                reserved -= previous - now_abs
            reserved = min(reserved, now_abs)
            if reserved <= 1e-9:
                self._forget_pending_reduction(sym)
            else:
                self._pending_reduce_qty[sym] = reserved
        self._broker_position_qty_seen = {
            sym: float(qty) for sym, qty in broker_quantities.items()
        }
        sync_changed = (
            self._pending_reduce_qty != pending_qty_before
            or self._pending_reduce_orders != pending_orders_before
        )
        reconciled_changed = (
            self._reconcile_pending_orders_with_open_orders(
                open_orders_override, broker_quantities=broker_quantities
            )
            if open_orders_override is not None
            else self._reconcile_pending_orders_with_broker_open_book(
                broker_quantities=broker_quantities
            )
        )
        if sync_changed or reconciled_changed:
            self._save_state()

        internal = self.fifo.positions()
        all_symbols = set(broker_positions) | set(internal)
        minor_threshold = max(config.MAX_RECONCILIATION_QTY_DIFF, _DUST_THRESHOLD)

        diffs: list[ReconciliationDiff] = []
        for symbol in sorted(all_symbols):
            bpos = broker_positions.get(symbol)
            broker_qty = float(bpos.quantity) if bpos else 0.0
            internal_qty = float(internal.get(symbol, {}).get("open_qty", 0.0))
            qty_diff = broker_qty - internal_qty
            abs_diff = abs(qty_diff)

            if abs_diff <= _DUST_THRESHOLD:
                severity: Literal["none", "minor", "major"] = "none"
            elif abs_diff <= minor_threshold:
                severity = "minor"
            else:
                severity = "major"

            diffs.append(
                ReconciliationDiff(
                    symbol=symbol,
                    broker_qty=broker_qty,
                    internal_qty=internal_qty,
                    qty_diff=qty_diff,
                    broker_avg_price=(float(bpos.avg_entry_price) if bpos else None),
                    internal_avg_price=(
                        float(internal.get(symbol, {}).get("avg_price", 0.0))
                        if symbol in internal
                        else None
                    ),
                    severity=severity,
                )
            )

        majors = [d for d in diffs if d.severity == "major"]
        if majors:
            print(
                f"[pm] MAJOR reconciliation break on: "
                f"{', '.join(d.symbol for d in majors)}"
            )
        return diffs

    def _reconcile_pending_orders_with_open_orders(
        self, raw_open: list, *, broker_quantities: dict[str, float] | None = None
    ) -> bool:
        """Reconcile pending buys / reductions against a pre-fetched verified open book."""
        if (
            not self._pending_buy_notional
            and not self._pending_reduce_orders
            and not self._pending_reduce_qty
        ):
            return False
        return self._reconcile_pending_orders_list(
            list(raw_open), broker_quantities=broker_quantities
        )

    def reconcile_with_broker(self) -> list[ReconciliationDiff]:
        """Compare broker positions to internal FIFO positions.

        Fails closed when broker positions cannot be proven (returns ``[]``
        without wiping pending orders or emitting false MAJOR breaks).
        """
        broker_positions = self._broker_positions_strict()
        if broker_positions is None:
            print(
                "[pm] broker positions unavailable; skipping reconciliation "
                "(preserving FIFO & pending orders)."
            )
            return []
        return self._reconcile_positions_and_diffs(broker_positions)

    def major_break_count(self, diffs: list[ReconciliationDiff]) -> int:
        return sum(1 for d in diffs if d.severity == "major")

    def _build_snapshot(
        self,
        *,
        positions: dict[str, BrokerPosition],
        equity: float,
        cash: float,
        as_of: datetime | None = None,
    ) -> PortfolioSnapshot:
        gross = sum(abs(p.market_value) for p in positions.values())
        net = sum(p.market_value for p in positions.values())
        unrealized = sum(p.unrealized_pnl for p in positions.values())
        internal_weights = {
            sym: (p.market_value / equity if equity else 0.0)
            for sym, p in positions.items()
        }
        return PortfolioSnapshot(
            as_of=_to_utc(as_of),
            equity=float(equity),
            cash=float(cash),
            positions=positions,
            internal_weights=internal_weights,
            gross_exposure=(gross / equity if equity else 0.0),
            net_exposure=(net / equity if equity else 0.0),
            realized_pnl=self.realized_pnl,
            unrealized_pnl=float(unrealized),
        )

    def snapshot(self) -> PortfolioSnapshot:
        """Return a broker-truth portfolio snapshot; raise BrokerUnavailableError if unproven."""
        positions = self._broker_positions_strict()
        if positions is None:
            raise BrokerUnavailableError("broker positions unavailable")
        equity = self._broker_equity()
        account_ok_fn = getattr(self.broker, "last_account_ok", None)
        if callable(account_ok_fn) and account_ok_fn() is False:
            raise BrokerUnavailableError("broker account unavailable")
        cash = self._broker_cash()
        if callable(account_ok_fn) and account_ok_fn() is False:
            raise BrokerUnavailableError("broker account unavailable")
        if equity is None:
            if cash is not None:
                equity = float(cash) + sum(p.market_value for p in positions.values())
            elif positions:
                equity = sum(p.market_value for p in positions.values())
            else:
                raise BrokerUnavailableError("broker equity unavailable")
        if not math.isfinite(float(equity)) or float(equity) <= 0.0:
            raise BrokerUnavailableError(f"broker equity non-positive or non-finite: {equity!r}")
        if cash is None:
            cash = float(equity) - sum(p.market_value for p in positions.values())
        return self._build_snapshot(positions=positions, equity=float(equity), cash=float(cash))

    def ingest_truth_bundle(
        self, bundle: BrokerTruthOk
    ) -> tuple[list[BrokerFill], list[ReconciliationDiff], PortfolioSnapshot]:
        """Atomically apply fills, reconcile, and build snapshot from one verified BrokerTruthOk."""
        fills = [self.normalize_broker_fill(raw) for raw in bundle.recent_fills]
        fills.sort(key=lambda fill: (_to_utc(fill.filled_at), fill.fill_id))
        applied: list[BrokerFill] = []
        for fill in fills:
            if fill.fill_id in self.processed_fill_ids:
                continue
            self.apply_fill(fill)
            self.processed_fill_ids.add(fill.fill_id)
            if fill.side == "buy":
                self._release_pending_buy(
                    fill.order_id,
                    filled_qty=fill.filled_qty,
                    filled_price=fill.filled_price,
                )
            applied.append(fill)
        if applied:
            self._save_state()

        positions = self._parse_broker_positions(bundle.positions)
        diffs = self._reconcile_positions_and_diffs(
            positions, open_orders_override=list(bundle.open_orders)
        )
        snap = self._build_snapshot(
            positions=positions,
            equity=float(bundle.equity),
            cash=float(bundle.cash),
            as_of=bundle.fetched_at,
        )
        return applied, diffs, snap

    def current_position_symbols(self) -> set[str]:
        """Symbols with a nonzero broker position.

        Uses ``_FLAT_EPS`` (not the reconciliation dust threshold) so a `1e-6`
        share position -- the finest lot ``clamp_position_size`` produces -- is
        still processed and can be closed (SPEC-W2-04 I4).
        """
        return {
            sym
            for sym, p in self._broker_positions().items()
            if abs(p.quantity) > _FLAT_EPS
        }

    def internal_fifo_symbols(self) -> set[str]:
        """Symbols with nonzero FIFO inventory."""
        return {
            sym
            for sym, info in self.fifo.positions().items()
            if abs(info.get("open_qty", 0.0)) > _DUST_THRESHOLD
        }

    def last_submit_ambiguous(self) -> bool:
        """True when the last submitted intent may have left an order LIVE.

        A timeout on the venue call is not a refusal: the order may have been
        accepted and only the acknowledgement lost. Callers that reserve cash
        against submitted orders (the treasury sweep) must keep the reservation
        when this is ``True`` even though no broker order id came back, and even
        when ``list_open_orders()`` is still empty (a delayed venue book proves
        nothing).
        """
        return bool(getattr(self, "_last_submit_ambiguous", False))

    def _mark_submit_ambiguous(self) -> None:
        """Record that the current submission may be LIVE, locally and on the broker."""
        self._last_submit_ambiguous = True
        try:
            setattr(self.broker, "_last_submit_ambiguous", True)
        except Exception:  # noqa: BLE001 -- immutable broker: the local flag stands
            pass

    def _broker_reports_ambiguous_submission(self) -> bool:
        """True when the broker adapter says its last submission may be LIVE.

        ``Broker.submit_order_intent`` CATCHES the venue exception and returns
        ``None``, which looks exactly like a clean local refusal. The adapter
        records the ambiguity itself, and reading that verdict is the only way
        this layer can tell "nothing was sent" from "a timeout may have left an
        order working".
        """
        if bool(getattr(self.broker, "_last_submit_ambiguous", False)):
            return True
        probe = getattr(self.broker, "last_submit_ambiguous", None)
        if not callable(probe):
            return False
        return bool(probe())

    def _broker_submit(self, intent: object, client_order_id: str) -> str | None:
        try:
            if hasattr(self.broker, "submit_order_intent"):
                try:
                    result = self.broker.submit_order_intent(intent, client_order_id)
                except Exception:  # noqa: BLE001 -- a raise may mean the venue GOT it
                    self._mark_submit_ambiguous()
                    raise
            elif hasattr(self.broker, "submit_order"):
                result = self.broker.submit_order(intent)
            else:
                if str(_get(intent, "order_style", "")).lower() == "limit":
                    print(
                        "[pm] Broker exposes no limit-order API; refusing to "
                        f"downgrade the limit intent for {_get(intent, 'symbol')} "
                        "to a market order."
                    )
                    return None
                ok = self.broker.submit_market_order(
                    _get(intent, "symbol"),
                    float(_get(intent, "quantity", 0.0)),
                    str(_get(intent, "side")),
                )
                result = client_order_id if ok else None
            if result is None or result is False:
                if self._broker_reports_ambiguous_submission():
                    self._last_submit_ambiguous = True
                return None
            if result is True:
                return client_order_id
            return str(_get(result, "id", result))
        except Exception as exc:  # noqa: BLE001 -- broker errors degrade gracefully
            print(f"[pm] Order submission failed: {exc}")
            return None

    def _parse_broker_positions(self, raw_positions: object) -> dict[str, BrokerPosition]:
        out: dict[str, BrokerPosition] = {}
        for raw in raw_positions or ():
            if isinstance(raw, BrokerPosition):
                symbol = _canonical_symbol(raw.symbol)
                out[symbol] = BrokerPosition(
                    symbol=symbol,
                    quantity=raw.quantity,
                    market_value=raw.market_value,
                    avg_entry_price=raw.avg_entry_price,
                    unrealized_pnl=raw.unrealized_pnl,
                )
                continue
            symbol = _canonical_symbol(_get(raw, "symbol"))
            qty = float(_get(raw, "qty") or _get(raw, "quantity") or 0.0)
            market_value = float(
                _get(raw, "market_value")
                if _get(raw, "market_value") is not None
                else qty * float(_get(raw, "current_price") or 0.0)
            )
            out[symbol] = BrokerPosition(
                symbol=symbol,
                quantity=qty,
                market_value=market_value,
                avg_entry_price=float(_get(raw, "avg_entry_price") or 0.0),
                unrealized_pnl=float(_get(raw, "unrealized_pl") or _get(raw, "unrealized_pnl") or 0.0),
            )
        return out

    def _broker_positions_strict(self) -> dict[str, BrokerPosition] | None:
        """Fetch and parse broker positions, returning None on any broker error."""
        try:
            raw_positions = list(self.broker.get_all_positions())
        except Exception as exc:  # noqa: BLE001
            print(f"[pm] Failed to fetch broker positions: {exc}")
            return None
        ok_fn = getattr(self.broker, "last_positions_ok", None)
        if callable(ok_fn) and ok_fn() is False:
            return None
        return self._parse_broker_positions(raw_positions)

    def _broker_positions(self) -> dict[str, BrokerPosition]:
        positions = self._broker_positions_strict()
        return positions if positions is not None else {}

    def _broker_position_qty(self, symbol: str) -> float:
        positions = self._broker_positions()
        pos = positions.get(_canonical_symbol(symbol)) or positions.get(symbol)
        return float(pos.quantity) if pos else 0.0

    def _broker_equity(self) -> float | None:
        for name in ("get_equity", "equity"):
            fn = getattr(self.broker, name, None)
            if callable(fn):
                try:
                    val = fn()
                    return float(val) if val is not None else None
                except Exception:  # noqa: BLE001
                    return None
        return None

    def _broker_cash(self) -> float | None:
        fn = getattr(self.broker, "get_cash", None)
        if callable(fn):
            try:
                val = fn()
                return float(val) if val is not None else None
            except Exception:  # noqa: BLE001
                return None
        return None

    def _reference_price(self, symbol: str) -> float | None:
        fn = getattr(self.broker, "get_last_price", None)
        if callable(fn):
            try:
                return float(fn(symbol))
            except Exception:  # noqa: BLE001
                return None
        positions = self._broker_positions()
        pos = positions.get(_canonical_symbol(symbol)) or positions.get(symbol)
        if pos and pos.quantity:
            return pos.market_value / pos.quantity
        return None

    def _append_row(self, path: str, columns: list[str], row: dict) -> None:
        try:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            file_exists = os.path.exists(path) and os.path.getsize(path) > 0
            with open(path, "a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=columns)
                if not file_exists:
                    writer.writeheader()
                writer.writerow(row)
        except Exception as exc:  # noqa: BLE001 -- logging must not kill the loop
            print(f"[pm] Failed to append log row to {path}: {exc}")

    def _load_state(self) -> None:
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            if os.path.getsize(self.state_path) == 0:
                return
        except OSError as exc:
            raise PortfolioStateCorruptError(
                f"Cannot stat portfolio state {self.state_path}: {exc}"
            ) from exc
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                raise ValueError(f"expected JSON object, got {type(data).__name__}")
            self.processed_fill_ids = set(data.get("processed_fill_ids", []))
            self.realized_pnl = float(data.get("realized_pnl", 0.0))
            self._order_ref_price = {
                k: float(v) for k, v in data.get("order_ref_price", {}).items()
            }
            self._order_decision_time = {
                str(k): str(v)
                for k, v in data.get("order_decision_time", {}).items()
            }
            self.causality_violations = int(data.get("causality_violations", 0))
            self._pending_buy_notional = {
                str(k): dict(v) for k, v in data.get("pending_buy_notional", {}).items()
            }
            self._pending_reduce_qty = {
                _norm_symbol(k): float(v)
                for k, v in data.get("pending_reduce_qty", {}).items()
            }
            self._pending_reduce_orders = {
                str(k): dict(v)
                for k, v in data.get("pending_reduce_orders", {}).items()
            }
            if "fifo" in data:
                self.fifo = FIFOInventory.from_dict(data["fifo"])
        except Exception as exc:
            raise PortfolioStateCorruptError(
                f"Corrupt portfolio state at {self.state_path}: {type(exc).__name__}: {exc}"
            ) from exc

    def _save_state(self) -> None:
        try:
            atomic_write_json(
                self.state_path,
                {
                    "processed_fill_ids": sorted(self.processed_fill_ids),
                    "realized_pnl": self.realized_pnl,
                    "order_ref_price": self._order_ref_price,
                    "order_decision_time": self._order_decision_time,
                    "causality_violations": self.causality_violations,
                    "pending_buy_notional": self._pending_buy_notional,
                    "pending_reduce_qty": self._pending_reduce_qty,
                    "pending_reduce_orders": self._pending_reduce_orders,
                    "fifo": self.fifo.to_dict(),
                },
                indent=2,
            )
        except Exception as exc:  # noqa: BLE001 -- persistence must not crash run
            print(f"[pm] Failed to persist portfolio state: {exc}")
