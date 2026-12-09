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
from src.fifo import FIFOInventory
from src.trade_log import TRADE_LOG_COLUMNS

#: Quantity below which a broker position is treated as FLAT for risk decisions.
#:
#: Kept separate from ``_DUST_THRESHOLD`` on purpose (SPEC-W2-04 I4): the dust
#: threshold is a *reconciliation* tolerance, while flatness must not swallow the
#: finest lot ``clamp_position_size`` can produce. A ``1e-6`` share position is a
#: real position -- it must stay closable by a ``reduce_only`` order -- so the
#: flat test only treats genuine floating-point residue as zero.
_FLAT_EPS = 1e-12

_DUST_THRESHOLD = 1e-6

#: Sentinel for "the broker double models an ABSENT ``get_withdrawable_cash`` by
#: raising ``AttributeError``" -- distinct from the broker ANSWERING ``None``
#: (which means settled cash is unproven and must fail closed).
_MISSING_WITHDRAWABLE = object()


def _cash_amount(value: object) -> float | None:
    """A broker cash figure as ``float``, else ``None`` (unknown, fail closed)."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _canonical_symbol(symbol: object) -> str:
    """Canonicalize known crypto pairs only; leave equity tickers untouched."""
    text = str(symbol or "").strip().upper()
    if "/" in text:
        return text
    crypto_bases = set(config.CRYPTO_SYMBOLS) | {
        str(sym).split("/", 1)[0].upper() for sym in config.CRYPTO_SYMBOLS
    }
    for quote in ("USD", "USDT", "USDC"):
        separator = len(text) - len(quote)
        if separator > 0 and text.endswith(quote) and text[:separator] in crypto_bases:
            return f"{text[:separator]}/{quote}"
    return text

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
    # SPEC-W2-04 / SPEC-W2-06: the causal audit trail. ``decision_time`` is the
    # stamped decision (from the order intent) and ``fill_time`` is when the
    # broker actually filled; ``reference_price`` is the quote the decision was
    # priced against. ``fill_time > decision_time`` must hold for any honest
    # execution path, and the pair is what makes slippage attribution truthful.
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
        pos = self.positions.get(symbol)
        if pos is None or self.equity <= 0:
            return 0.0
        return pos.market_value / self.equity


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
        # Fill-derived trade rows (``TRADE_LOG_COLUMNS``). Written by
        # apply_fill() from ACTUAL broker fills -- never from a submitted
        # order/ACK, and never through src.trade_log.append_trade(), which
        # would consult (and mutate) a separate FIFO inventory file.
        self.trades_log_path = trades_log_path or config.TRADES_LOG_PATH

        self.processed_fill_ids: set[str] = set()
        self.realized_pnl: float = 0.0
        # order_id -> arrival/reference price for slippage attribution.
        self._order_ref_price: dict[str, float] = {}
        # order_id -> ISO decision timestamp stamped by the executor. Persisted
        # beside the reference price so a restart still attributes a fill to the
        # decision that produced it (SPEC-W2-04 / SPEC-W2-06 I1).
        self._order_decision_time: dict[str, str] = {}
        # Count of fills that arrived at/ before their decision timestamp. Live
        # broker clock skew is possible, so this is RECORDED (and logged) rather
        # than raised here; the causal replay path raises (src/replay.py).
        self.causality_violations: int = 0
        # id -> {"notional": float, "ts": iso} for UNFILLED buy commitments.
        # Settled-cash accounting subtracts these so two buys in one pass can
        # not both claim the same dollars. Keyed by client AND broker ids.
        self._pending_buy_notional: dict[str, dict] = {}
        # symbol -> quantity already COMMITTED to unfilled ``reduce_only``
        # orders (SPEC-W2-04 I1/I4). Without this, two full-size reductions
        # against the same unchanged broker position were both accepted: the
        # second one would oversell the position (opening a new opposite
        # exposure) precisely when it claimed to be de-risking.
        self._pending_reduce_qty: dict[str, float] = {}
        # order key (broker id, else client id) -> the pending reduction order
        # that reserved shares. A fill may only spend a reservation when it IS
        # one of these orders: without per-order evidence an unrelated fill for
        # the same symbol silently consumed a de-risk reservation (SPEC-W2-04
        # I1/I4). Persisted beside ``_pending_reduce_qty`` so a restart keeps
        # both halves of the reservation.
        self._pending_reduce_orders: dict[str, dict] = {}
        # symbol -> SIGNED broker qty at the last broker-truth refresh (a short
        # is negative), so a position that has already SHRUNK releases its
        # reservations instead of blocking a legitimate remaining reduction
        # forever -- and so a fill's side can be told apart from the position's
        # reducing side (SPEC-W2-04 I1/I4).
        self._broker_position_qty_seen: dict[str, float] = {}
        # Whether the most recent ``submit_order_intent`` is AMBIGUOUS: the
        # broker raised (a timeout AFTER the venue may have accepted the order)
        # or swallowed one and returned no id, so an order may be LIVE. ``None``
        # alone cannot say that, and the treasury sweep reserves cash on the
        # difference (SPEC-W2-05 I1/I4). Reset at the top of every submission.
        self._last_submit_ambiguous: bool = False
        self._load_state()

    # -- order submission ----------------------------------------------------

    def submit_order_intent(self, intent: object) -> str | None:
        """Submit an order intent to the broker and log it."""
        # Every refusal below happens before ``self._broker_submit``: nothing
        # reached the venue, so this submission is not ambiguous.
        self._last_submit_ambiguous = False
        quantity = float(_get(intent, "quantity", 0.0))
        if quantity <= 0:
            print("[pm] Refusing order intent with non-positive quantity.")
            return None

        symbol = _get(intent, "symbol")
        side = _get(intent, "side")
        reduce_only = bool(_get(intent, "reduce_only", False))
        norm_sym = _norm_symbol(symbol)

        if reduce_only:
            # Broker truth first: a position that has already shrunk releases the
            # reservation its (now filled) reduction was holding.
            self._sync_pending_reductions()
            broker_qty = self._broker_position_qty(symbol)
            if abs(broker_qty) <= _FLAT_EPS:
                print(f"[pm] reduce_only order for flat {symbol}; skipping.")
                return None
            # SPEC-W2-04 I2: a "reduction" must actually CLOSE the held position.
            # Selling without a long (or buying without a short) would OPEN the
            # opposite exposure while claiming to be reduce-only -- the exact
            # order a risk machine waves through ungated. It must also never
            # exceed the held quantity, or the surplus opens a new short/long.
            closes_position = (side == "sell" and broker_qty > 0.0) or (
                side == "buy" and broker_qty < 0.0
            )
            if not closes_position:
                print(
                    f"[pm] Refusing reduce_only {side} {symbol}: held qty="
                    f"{broker_qty:g} is not a position this side would reduce."
                )
                return None
            # SPEC-W2-04 I1: the reducible size is the held quantity MINUS what
            # unfilled reductions already reserve. Two full-size reduce_only
            # orders against one unchanged position would otherwise both pass --
            # and the second would open a new opposite position.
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

        # Preserve a caller-supplied ``client_order_id`` (a sweep intent mints a
        # deterministic one): minting a fresh UUID here would silently break the
        # caller's idempotency/reconciliation key, so the same intent submitted
        # twice would look like two different orders to the venue.
        existing_cid = str(_get(intent, "client_order_id", "") or "").strip()
        client_order_id = existing_cid if existing_cid else str(uuid.uuid4())

        # T+1 settled-funds gate (cash accounts): a BUY may never commit more
        # than withdrawable (settled) cash minus unfilled buy commitments.
        # Sells/reductions are always exempt -- de-risking is never blocked.
        # SPEC-W2-04 I4: a ``reduce_only`` BUY that covers a short is a REDUCTION
        # (it shrinks |exposure|), so the entry gate must never see it: with
        # settled cash at 0.00 a forced short cover would otherwise be blocked by
        # a gate that only ever applies to entries.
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

        # SPEC-W2-05 I1: an AMBIGUOUS submission (venue timeout, or an adapter
        # that swallowed one and returned no id) may be LIVE, so its cash must
        # stay committed exactly like an acknowledged buy. Recording only on a
        # broker id released the reservation and let the treasury sweep spend
        # the dollars a working entry still needed. A ``reduce_only`` BUY that
        # covers a short also commits cash, so it records the same commitment
        # BEFORE the sweep reads pending notional.
        pending_buy_live = bool(broker_order_id) or self._last_submit_ambiguous
        if pending_buy_live and side == "buy":
            self._record_pending_buy(
                client_order_id, broker_order_id or client_order_id, quantity, intent
            )
        if pending_buy_live and reduce_only:
            # Reserve the size this order claims so a second reduce_only order
            # cannot spend the same shares again (SPEC-W2-04 I1). An AMBIGUOUS
            # reduction reserves too: the shares may already be sold, and an
            # unacknowledged order is not a refused one.
            self._pending_reduce_qty[norm_sym] = (
                float(self._pending_reduce_qty.get(norm_sym, 0.0)) + abs(quantity)
            )
            # ... and record WHICH order holds it, so a later unrelated fill of
            # the same symbol can never spend this reservation.
            order_key = str(broker_order_id or client_order_id)
            self._pending_reduce_orders[order_key] = {
                "symbol": norm_sym,
                "side": str(side).lower(),
                "qty": float(quantity),
                "client_order_id": client_order_id,
                "broker_order_id": str(broker_order_id or ""),
                "ts": _to_utc(None).isoformat(),
            }

        # Remember the decision quote for later slippage math. The DECISION
        # reference price (the mid the order was shaped around) wins over the
        # limit price: measuring slippage against our own limit would hide the
        # very move we are trying to measure. Falls back to the limit price and
        # then to the broker's last price, as before.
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

    # -- pending reduction reservations (SPEC-W2-04 I1/I4) -------------------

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
                # Nothing left to reduce: the reservation has done its job.
                self._forget_pending_reduction(sym)
                continue
            reserved = float(self._pending_reduce_qty[sym])
            if previous is not None and now_abs < previous - 1e-12:
                consumed = previous - now_abs
                reserved -= consumed
            # Never reserve more than the position can still reduce.
            reserved = min(reserved, now_abs)
            if reserved <= 1e-9:
                self._forget_pending_reduction(sym)
            else:
                self._pending_reduce_qty[sym] = reserved
        # SIGNED broker quantity per symbol (a short is negative): the sign is
        # what tells a reduction's fill apart from an entry's fill.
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
            # Nothing reserved for this symbol: no reservation bookkeeping at
            # all (an entry's baseline is refreshed by the next sync).
            self._forget_pending_reduction(norm_sym)
            return
        order_key = str(order_id or "")
        matched_key = self._pending_reduction_key(norm_sym, order_key)
        if matched_key is None:
            if self._has_pending_reduction_orders(norm_sym):
                # Per-order evidence exists and this fill is not one of those
                # orders: never let it spend the reservation.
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
            # This fill IS the order that reserved the shares: retire its entry.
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
            # Covering a short moves the SIGNED position UP toward zero.
            self._broker_position_qty_seen[norm_sym] = min(0.0, baseline + filled)

    # -- settled-funds accounting (T+1 cash accounts) ------------------------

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
                # A double that models "no such method" by raising
                # ``AttributeError`` is treated as ABSENT (legacy fallback).
                settled = _MISSING_WITHDRAWABLE
            except Exception:  # noqa: BLE001 -- unproven settlement -> fail closed
                return None
            if settled is not _MISSING_WITHDRAWABLE:
                # ``None`` = "I have the accessor and settled cash is unproven":
                # fail closed, never fall back to raw cash.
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
            # No trusted price -> assume the worst legal clip so an unknown
            # price can never sneak past the gate.
            notional = config.MAX_POSITION_SIZE

        available = self._withdrawable_cash()
        if available is None:
            return False, None  # fail closed

        # Deduplicated settled-cash accounting: _record_pending_buy() mirrors
        # each commitment under both client_order_id and broker_order_id, so
        # a naive sum over _pending_buy_notional.values() would double-count
        # every order. pending_buy_notional_total() dedupes by
        # (symbol, notional, ts) and prunes stale commitments first.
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
            "notional": round(float(notional), 6),
            "ts": _to_utc(None).isoformat(),
            "symbol": symbol,
        }
        self._pending_buy_notional[str(client_order_id)] = dict(entry)
        if broker_order_id:
            self._pending_buy_notional[str(broker_order_id)] = dict(entry)

    def _release_pending_buy(self, order_id: str) -> None:
        """
        Release the commitment behind `order_id`.

        Entries are mirrored under BOTH the client and broker order ids, so
        releasing one key sweeps every entry sharing its exact commitment
        signature -- otherwise the ghost mirror keeps reserving settled cash.
        """
        entry = self._pending_buy_notional.pop(str(order_id), None)
        if entry is None:
            return
        sig = (entry.get("symbol"), entry.get("notional"), entry.get("ts"))
        for key in list(self._pending_buy_notional.keys()):
            other = self._pending_buy_notional[key]
            if (other.get("symbol"), other.get("notional"), other.get("ts")) == sig:
                del self._pending_buy_notional[key]

    def pending_buy_notional_total(
        self, *, exclude_symbols: object = ()
    ) -> float:
        """Total notional of UNFILLED buy commitments (deduplicated).

        Every commitment is mirrored under BOTH its client and broker order id,
        so summing ``_pending_buy_notional`` naively double-counts it; this
        dedupes by the exact commitment signature (symbol, notional, timestamp).
        Stale commitments are pruned first. ``exclude_symbols`` lets a caller
        skip symbols whose pending cash another component already reserves (the
        treasury sweep tracks its own unfilled ``SGOV`` buys).
        """
        self._prune_pending_buys()
        excluded = {
            str(symbol or "").strip().upper() for symbol in (exclude_symbols or ())
        }
        seen: set[tuple] = set()
        total = 0.0
        for entry in self._pending_buy_notional.values():
            if str(entry.get("symbol") or "").strip().upper() in excluded:
                continue
            signature = (
                entry.get("symbol"),
                entry.get("notional"),
                entry.get("ts"),
            )
            if signature in seen:
                continue
            seen.add(signature)
            try:
                total += float(entry.get("notional", 0.0))
            except (TypeError, ValueError):
                continue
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

    # -- fill processing -----------------------------------------------------

    def poll_and_apply_fills(self) -> list[BrokerFill]:
        """Poll the broker for new fills and apply each exactly once."""
        try:
            raw_fills = list(self.broker.list_recent_fills())
        except Exception as exc:  # noqa: BLE001 -- polling must not kill the loop
            print(f"[pm] Failed to list recent fills: {exc}")
            return []

        fills = [self.normalize_broker_fill(raw) for raw in raw_fills]
        # Alpaca activities arrive newest-first. FIFO must process oldest-first
        # so realized PnL uses the correct lot order even across a poll batch.
        fills.sort(key=lambda fill: (_to_utc(fill.filled_at), fill.fill_id))

        applied: list[BrokerFill] = []
        for fill in fills:
            if fill.fill_id in self.processed_fill_ids:
                continue  # idempotency: never double-count a replayed fill
            self.apply_fill(fill)
            self.processed_fill_ids.add(fill.fill_id)
            # A filled buy no longer pends against settled cash.
            if fill.side == "buy":
                self._release_pending_buy(fill.order_id)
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
            # A fill model may label the decision price ``arrival_price`` (the
            # fills-log column); both spellings are the same evidence.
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

        # A fill spends whatever a pending ``reduce_only`` order reserved for
        # this symbol, so the remaining position stays closable (I1/I4). Only
        # the ORDER that reserved the shares may spend them: an unrelated fill
        # (a new ``buy`` on a long) must never release a pending sell's shares.
        self._consume_pending_reduction(
            fill.symbol,
            fill.filled_qty,
            order_id=str(getattr(fill, "order_id", "") or ""),
            side=str(getattr(fill, "side", "") or ""),
        )

        # Slippage vs. the order arrival/reference price (never a stale bar).
        # The price recorded when the order was submitted wins (it is the quote
        # our own decision actually saw); a fill that carries its own reference
        # price is the fallback for every fill with NO prior order record -- a
        # replay fill model, a restart, or an order this manager never submitted
        # (SPEC-W2-04 I1: the audit trail must survive those too).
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

        # Causal ordering (SPEC-W2-06 I1). A fill at or before its decision was
        # priced on information the decision could not have had; record it loudly
        # instead of publishing a silently impossible execution.
        fill_time = _to_utc(fill.filled_at)
        decision_at = _parse_optional_ts(self._order_decision_time.get(fill.order_id))
        if decision_at is None:
            # No (usable) order record: the fill's own decision stamp is the only
            # evidence, and a corrupt one stays blank rather than guessed.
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
        # The trade row is a fill artifact: priced from the ACTUAL fill and
        # carrying the FIFO PnL computed above. Written directly (not via
        # append_trade()) because that helper re-derives PnL from a separate
        # FIFO inventory file and would double-count this fill there.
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

    # -- reconciliation ------------------------------------------------------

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
        # Verify completeness explicitly (after the fetch: Broker sets the
        # flag during list_open_orders()). Strict `is True`: a merely
        # truthy value is not a completeness confirmation.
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
                # F1: real Alpaca ``OrderSide`` is ``str, Enum`` -- on
                # Python 3.14 ``str(OrderSide.SELL)`` is ``"OrderSide.SELL"``,
                # so the enum ``.value`` must be extracted explicitly.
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

        # --- Pending buys: group mirrored keys by commitment signature. ---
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
            # Unparseable OR at/older than the grace window and absent from
            # the verified open book: the order expired / cancelled.
            for key in keys:
                self._pending_buy_notional.pop(key, None)
            print(
                f"[pm] reconciled closed pending buy "
                f"(symbol={sig[0]}, notional={sig[1]}, keys={','.join(keys)})"
            )
            changed = True

        # --- Pending reductions: retire ghost per-order entries. ---
        # F3: snapshot tracked qty BEFORE retiring ghosts, so an untracked
        # partial-fill remainder (reserved qty with no per-order entry) is
        # preserved instead of being wiped when other orders retire.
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
                # Valid but aged OR unparseable -> fall through to retire.
            # Missing/empty "ts" (legacy persisted ghost), unparseable, or
            # at/older than the grace window -> retire.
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
            # Clamp ONLY against a confirmed broker position read; an
            # unavailable read (None) must never clamp surviving to 0.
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

        # Legacy qty-only reservations: no per-order entries left.
        for sym in list(self._pending_reduce_qty):
            has_entries = any(
                _norm_symbol(e.get("symbol")) == sym
                for e in self._pending_reduce_orders.values()
            )
            if has_entries:
                continue
            # F2 fail closed: an unknown position read (None) releases
            # NOTHING for qty-only entries -- never read it as "flat".
            if broker_quantities is None:
                continue
            # ``broker_quantities`` is a CONFIRMED dict here: a symbol
            # absent from it is genuinely flat (0.0), not unknown.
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
                # Flat confirmed: ``_sync_pending_reductions`` owns flat
                # release; only retire when the verified open book has NO
                # order at all for this symbol.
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

    def reconcile_with_broker(self) -> list[ReconciliationDiff]:
        """Compare broker positions to internal FIFO positions."""
        broker_positions = self._broker_positions()
        # Broker positions are being refreshed: release reduce_only reservations
        # whose size has already left the account (SPEC-W2-04 I1).
        pending_qty_before = dict(self._pending_reduce_qty)
        pending_orders_before = {
            k: dict(v) for k, v in self._pending_reduce_orders.items()
        }
        self._sync_pending_reductions()
        sync_changed = (
            self._pending_reduce_qty != pending_qty_before
            or self._pending_reduce_orders != pending_orders_before
        )
        # Strict quantities (None on failed read) -- NOT ``broker_positions``
        # (which swallows failures into ``{}`` == indistinguishable from flat).
        broker_quantities = self._broker_position_quantities()
        reconciled_changed = self._reconcile_pending_orders_with_broker_open_book(
            broker_quantities=broker_quantities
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
            # Never fabricate FIFO lots silently -- surface the break loudly.
            print(
                f"[pm] MAJOR reconciliation break on: "
                f"{', '.join(d.symbol for d in majors)}"
            )
        return diffs

    def major_break_count(self, diffs: list[ReconciliationDiff]) -> int:
        return sum(1 for d in diffs if d.severity == "major")

    # -- snapshot ------------------------------------------------------------

    def snapshot(self) -> PortfolioSnapshot:
        """Return a broker-truth portfolio snapshot."""
        positions = self._broker_positions()
        equity = self._broker_equity()
        if equity is None:
            # Missing broker equity while positions exist is a risk event; fall
            # back to summed market value so downstream weights stay sane.
            equity = sum(p.market_value for p in positions.values())
        cash = self._broker_cash()
        if cash is None:
            cash = equity - sum(p.market_value for p in positions.values())

        gross = sum(abs(p.market_value) for p in positions.values())
        net = sum(p.market_value for p in positions.values())
        unrealized = sum(p.unrealized_pnl for p in positions.values())
        internal_weights = {
            sym: (p.market_value / equity if equity else 0.0)
            for sym, p in positions.items()
        }

        return PortfolioSnapshot(
            as_of=_to_utc(None),
            equity=float(equity),
            cash=float(cash),
            positions=positions,
            internal_weights=internal_weights,
            gross_exposure=(gross / equity if equity else 0.0),
            net_exposure=(net / equity if equity else 0.0),
            realized_pnl=self.realized_pnl,
            unrealized_pnl=float(unrealized),
        )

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

    # -- broker adapters (defensive/getattr-based) ---------------------------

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
                    # A timeout is not a refusal: the venue may have accepted the
                    # order and lost the acknowledgement. Mark it ambiguous here
                    # (and on the broker) before the generic handler logs it, so
                    # the caller reserves the clip instead of assuming nothing
                    # was sent.
                    self._mark_submit_ambiguous()
                    raise
            elif hasattr(self.broker, "submit_order"):
                result = self.broker.submit_order(intent)
            else:
                # A broker that can only place MARKET orders must never receive a
                # LIMIT intent: that would silently convert a price-bounded entry
                # into an unbounded one (SPEC-W2-04).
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
                    # The broker swallowed a venue error and reported no id: the
                    # order may be LIVE, so never report this as a refusal.
                    self._last_submit_ambiguous = True
                return None
            if result is True:
                return client_order_id
            return str(_get(result, "id", result))
        except Exception as exc:  # noqa: BLE001 -- broker errors degrade gracefully
            print(f"[pm] Order submission failed: {exc}")
            return None

    def _broker_positions(self) -> dict[str, BrokerPosition]:
        try:
            raw_positions = list(self.broker.get_all_positions())
        except Exception as exc:  # noqa: BLE001
            print(f"[pm] Failed to fetch broker positions: {exc}")
            return {}
        out: dict[str, BrokerPosition] = {}
        for raw in raw_positions:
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

    def _broker_position_qty(self, symbol: str) -> float:
        pos = self._broker_positions().get(symbol)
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
        pos = self._broker_positions().get(symbol)
        if pos and pos.quantity:
            return pos.market_value / pos.quantity
        return None

    # -- persistence ---------------------------------------------------------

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
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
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
            # SPEC-W2-04 I1/I4: a pending ``reduce_only`` order still holds its
            # shares across a restart. Restoring only the quantity released
            # every reservation on the next process start, so a second full-size
            # reduction could oversell the position.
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
        except Exception:  # noqa: BLE001 -- corrupt state -> start conservative
            pass

    def _save_state(self) -> None:
        try:
            directory = os.path.dirname(self.state_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self.state_path, "w", encoding="utf-8") as fh:
                json.dump(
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
                    fh,
                    indent=2,
                )
        except Exception as exc:  # noqa: BLE001 -- persistence must not crash run
            print(f"[pm] Failed to persist portfolio state: {exc}")
