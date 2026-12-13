"""Cash-account guards: T+1 settled-funds gate + dual-executor turnover dampener.

All broker doubles are local and offline; nothing touches Alpaca.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta, timezone

import pytest

import config
from src.portfolio_manager import PortfolioManager
from src.tactical_executor import (
    OrderIntent,
    TacticalExecutor,
    apply_turnover_dampening,
)

UTC = timezone.utc


class ValidRegistry:
    """In-memory ``ModelRegistry`` double with a callable ``verify()``.

    ``TacticalExecutor`` refuses to construct without one (SPEC-W1-07), so even
    bookkeeping-only tests must supply a verified registry.
    """

    def verify(self, required_roles) -> None:
        return None


def _intent(
    *,
    symbol: str = "AAPL",
    side: str = "buy",
    qty: float = 2.0,
    price: float = 100.0,
    reduce_only: bool = False,
) -> OrderIntent:
    return OrderIntent(
        symbol=symbol,
        side=side,
        quantity=qty,
        order_style="limit" if price else "market",
        limit_price=price,
        reduce_only=reduce_only,
        target_weight_after=0.1,
        reason="test",
    )


class WithdrawableBroker:
    """Offline double exposing explicit settled-cash truth."""

    def __init__(self, withdrawable: float | None = 500.0) -> None:
        self.withdrawable = withdrawable
        self.submitted: list = []
        self._fills: list = []

    def get_withdrawable_cash(self):
        return self.withdrawable

    def submit_order_intent(self, intent, client_order_id):
        self.submitted.append((intent, client_order_id))
        return f"broker-{client_order_id}"

    def set_fills(self, fills) -> None:
        self._fills = list(fills)

    def list_recent_fills(self):
        return list(self._fills)

    def get_all_positions(self):
        return []

    def get_equity(self):
        return 1000.0

    def get_last_price(self, symbol):
        return 100.0


class CashOnlyBroker(WithdrawableBroker):
    """No withdrawable method -- PM must fall back to raw cash."""

    def __init__(self, cash: float) -> None:
        super().__init__(withdrawable=None)
        self.cash = cash
        del self.withdrawable

    def get_withdrawable_cash(self):  # removed from this double
        raise AttributeError

    def get_cash(self):
        return self.cash


class BlindBroker(WithdrawableBroker):
    """No cash information at all -- buys must fail closed."""

    def __init__(self) -> None:
        super().__init__(withdrawable=None)
        del self.withdrawable

    def get_withdrawable_cash(self):
        raise AttributeError

    def get_cash(self):
        raise AttributeError


def _pm(tmp_path, broker) -> PortfolioManager:
    return PortfolioManager(
        broker=broker,
        state_path=str(tmp_path / "ps.json"),
        orders_log_path=str(tmp_path / "orders_log.csv"),
        fills_log_path=str(tmp_path / "fills_log.csv"),
    )


def _blocked_rows(orders_log) -> list[dict]:
    with open(orders_log, newline="", encoding="utf-8") as fh:
        return [r for r in csv.DictReader(fh) if r["status"] == "blocked_settled_cash"]


# ---------------------------------------------------------------------------
# Settled-funds gate (PortfolioManager)
# ---------------------------------------------------------------------------


def test_buy_within_settled_cash_submits_and_records_commitment(tmp_path) -> None:
    broker = WithdrawableBroker(withdrawable=500.0)
    pm = _pm(tmp_path, broker)
    oid = pm.submit_order_intent(_intent(qty=2.0, price=100.0))  # $200 notional
    assert oid is not None
    assert len(broker.submitted) == 1
    # Commitment mirrored under both ids.
    assert len(pm._pending_buy_notional) == 2


def test_buy_exceeding_settled_cash_is_blocked_with_audit_row(tmp_path) -> None:
    broker = WithdrawableBroker(withdrawable=150.0)
    log = tmp_path / "orders_log.csv"
    pm = PortfolioManager(
        broker=broker,
        state_path=str(tmp_path / "ps.json"),
        orders_log_path=str(log),
        fills_log_path=str(tmp_path / "fills_log.csv"),
    )
    oid = pm.submit_order_intent(_intent(qty=2.0, price=100.0))  # $200 > $150
    assert oid is None
    assert broker.submitted == []
    rows = _blocked_rows(log)
    assert len(rows) == 1 and rows[0]["symbol"] == "AAPL"


def test_unknown_cash_fails_closed_for_buys(tmp_path) -> None:
    pm = _pm(tmp_path, BlindBroker())
    assert pm.submit_order_intent(_intent()) is None


def test_an_explicitly_unproven_settled_balance_never_falls_back_to_raw_cash(
    tmp_path,
) -> None:
    """F4 (0A-9): ``get_withdrawable_cash() -> None`` is a REFUSAL, not an empty slot.

    ``_withdrawable_cash`` iterated ``("get_withdrawable_cash", "get_cash")`` and
    treated a ``None`` answer as "source present but empty -> try the next one",
    so a broker that DEFINES the settled-cash accessor and reports ``None``
    ("settled cash is unproven") was silently priced off raw ``get_cash()``. On a
    T+1 cash account that raw balance still contains unsettled sale proceeds, so
    the buy spent money the account did not own. Only a broker that does NOT
    implement the accessor at all may fall back to raw cash.
    """
    # The broker DOES implement the settled accessor (it answers ``None``) and
    # ALSO exposes a fat raw balance: the raw figure the retired fallback spent.
    class UnprovenSettledBroker(WithdrawableBroker):
        def get_cash(self):
            return 1000.0

    broker = UnprovenSettledBroker(withdrawable=None)
    pm = _pm(tmp_path, broker)

    assert broker.get_withdrawable_cash() is None
    assert broker.get_cash() == 1000.0
    assert pm._withdrawable_cash() is None

    log = tmp_path / "orders_log.csv"
    pm = PortfolioManager(
        broker=broker,
        state_path=str(tmp_path / "ps.json"),
        orders_log_path=str(log),
        fills_log_path=str(tmp_path / "fills_log.csv"),
    )
    # $200 would fit inside the raw $1,000 -- it must still be refused.
    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is None
    assert broker.submitted == []
    rows = _blocked_rows(log)
    assert len(rows) == 1 and rows[0]["symbol"] == "AAPL"


def test_fallback_to_raw_cash_when_no_withdrawable_method(tmp_path) -> None:
    broker = CashOnlyBroker(cash=300.0)
    pm = _pm(tmp_path, broker)
    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is not None  # 200 <= 300
    assert pm.submit_order_intent(_intent(qty=4.0, price=100.0)) is None  # 400 > 300 - 200


def test_sells_are_exempt_from_the_gate(tmp_path) -> None:
    from tests.conftest import FakeBrokerPosition

    broker = BlindBroker()
    broker.get_all_positions = lambda: [
        FakeBrokerPosition(symbol="AAPL", qty=1.0, market_value=100.0)
    ]
    pm = _pm(tmp_path, broker)
    intent = _intent(side="sell", qty=1.0, price=100.0, reduce_only=True)
    assert pm.submit_order_intent(intent) is not None


def test_fill_releases_pending_commitment_so_next_buy_fits(tmp_path, make_fill) -> None:
    broker = WithdrawableBroker(withdrawable=300.0)
    pm = _pm(tmp_path, broker)

    first_id = pm.submit_order_intent(_intent(qty=2.0, price=100.0))  # commits 200
    assert first_id == "broker-" + broker.submitted[-1][1]
    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is None  # only 100 free

    # The buy fills -> commitment must release (both mirrored ids).
    broker.set_fills([make_fill(fill_id="f1", order_id=first_id, side="buy", qty=2.0)])
    pm.poll_and_apply_fills()
    assert not pm._pending_buy_notional

    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is not None


def test_gate_can_be_disabled_via_config(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config, "ENFORCE_SETTLED_CASH_GATE", False)
    pm = _pm(tmp_path, BlindBroker())
    assert pm.submit_order_intent(_intent()) is not None


# ---------------------------------------------------------------------------
# Turnover dampener (dual executor, pure function + wiring)
# ---------------------------------------------------------------------------

NOW = datetime(2026, 6, 1, 15, 0, tzinfo=UTC)


def test_reductions_never_dampened_even_inside_cooldown() -> None:
    damped, blocked = apply_turnover_dampening(
        -0.05,
        last_increase_at=NOW - timedelta(seconds=10),
        now=NOW,
        current_weight=0.10,
        factor=0.25,
        cooldown_seconds=900.0,
    )
    assert damped == -0.05 and not blocked

    short_cover, cover_blocked = apply_turnover_dampening(
        0.05,
        last_increase_at=NOW - timedelta(seconds=10),
        now=NOW,
        current_weight=-0.10,
        factor=0.25,
        cooldown_seconds=900.0,
    )
    assert short_cover == 0.05 and not cover_blocked


def test_increase_scaled_by_factor() -> None:
    damped, blocked = apply_turnover_dampening(
        0.08, last_increase_at=None, now=NOW, factor=0.25, cooldown_seconds=900.0
    )
    assert abs(damped - 0.02) < 1e-12 and not blocked


def test_increase_blocked_within_cooldown() -> None:
    damped, blocked = apply_turnover_dampening(
        0.08,
        last_increase_at=NOW - timedelta(seconds=60),
        now=NOW,
        factor=0.25,
        cooldown_seconds=900.0,
    )
    assert damped == 0.0 and blocked


def test_increase_allowed_after_cooldown_elapsed() -> None:
    damped, blocked = apply_turnover_dampening(
        0.08,
        last_increase_at=NOW - timedelta(seconds=901),
        now=NOW,
        factor=0.25,
        cooldown_seconds=900.0,
    )
    assert abs(damped - 0.02) < 1e-12 and not blocked


def test_disabled_dampener_passes_everything_through() -> None:
    damped, blocked = apply_turnover_dampening(
        0.08,
        last_increase_at=NOW - timedelta(seconds=1),
        now=NOW,
        enabled=False,
        factor=0.25,
        cooldown_seconds=900.0,
    )
    assert damped == 0.08 and not blocked


def test_reduce_only_short_cover_is_exempt_from_the_settled_cash_gate(
    tmp_path,
) -> None:
    """I4 (0A-7): a ``reduce_only`` BUY that covers a short is a REDUCTION.

    The gate tested ``side == "buy"`` alone, so a risk-ordered short cover was
    blocked whenever settled cash was 0.00 -- and a 1e-6 share (the finest lot
    ``clamp_position_size`` produces) was treated as FLAT by the dust threshold,
    making the cover unsubmittable. Both are the exact orders that must never be
    gated; the ENTRY is still refused in the same setup.
    """
    from types import SimpleNamespace

    from tests.conftest import FakeBrokerPosition

    for idx, held_qty in enumerate((-2.0, -1e-6)):
        # Each iteration gets a fresh state directory: PortfolioManager persists
        # ``pending_reduce_qty`` to disk, so reusing ``tmp_path`` would leak the
        # first case's pending reduction into the second case.
        case_dir = tmp_path / f"case_{idx}"
        case_dir.mkdir()
        broker = WithdrawableBroker(withdrawable=0.0)
        broker.get_all_positions = lambda q=held_qty: [
            FakeBrokerPosition(symbol="AAPL", qty=q, market_value=q * 100.0)
        ]
        pm = _pm(case_dir, broker)

        cover = SimpleNamespace(
            symbol="AAPL",
            side="buy",
            quantity=abs(held_qty),
            order_style="market",
            limit_price=None,
            reduce_only=True,
            target_weight_after=0.0,
            reason="short cover",
        )
        assert pm.submit_order_intent(cover) is not None, held_qty
        assert len(broker.submitted) == 1, held_qty
        assert broker.submitted[0][0].reduce_only is True

        # A real ENTRY is still blocked by the gate in the same setup: only the
        # reduction was exempted, not buying in general.
        entry = _intent(side="buy", qty=2.0, price=100.0)  # $200 > $0 settled
        assert pm.submit_order_intent(entry) is None, held_qty
        assert len(broker.submitted) == 1, held_qty


def test_executor_carries_bookkeeping_state() -> None:
    ex = TacticalExecutor(
        strategist=None,
        portfolio_manager=None,
        feature_store=None,
        risk_machine=None,
        broker=None,
        model_registry=ValidRegistry(),
    )
    assert ex._last_increase_ts == {}


# ---------------------------------------------------------------------------
# SPEC-W7-07l: deduplicated pending-buy accounting + verified open-book
# reconciliation for expired/canceled reservations
# ---------------------------------------------------------------------------


class _OpenBookBroker(WithdrawableBroker):
    """Withdrawable broker with an explicit verified open-order book."""

    def __init__(
        self,
        withdrawable: float | None = 300.0,
        *,
        open_orders=None,
        open_ok: bool = True,
        positions=None,
    ) -> None:
        super().__init__(withdrawable=withdrawable)
        self._open_orders = list(open_orders or [])
        self._open_ok = open_ok
        self._positions = list(positions or [])

    def list_open_orders(self):
        return list(self._open_orders)

    def last_open_orders_ok(self) -> bool:
        return bool(self._open_ok)

    def get_all_positions(self):
        return list(self._positions)

    def set_positions(self, positions) -> None:
        self._positions = list(positions)


def test_mirrored_pending_buy_does_not_double_count_settled_cash(tmp_path) -> None:
    """SPEC-W7-07l: one mirrored commitment reserves its notional ONCE.

    $300 settled cash -> $200 buy #1 succeeds -> $80 buy #2 MUST SUCCEED
    ($80 <= $300 - $200 = $100) -> $120 buy #3 MUST BE BLOCKED
    ($120 > $300 - $200 - $80 = $20). A naive sum over the mirrored
    _pending_buy_notional would have charged $400 after buy #1 and wrongly
    blocked buy #2.
    """
    broker = WithdrawableBroker(withdrawable=300.0)
    pm = _pm(tmp_path, broker)

    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is not None
    # Mirrored under client + broker ids, but counted once.
    assert len(pm._pending_buy_notional) == 2
    assert pm.pending_buy_notional_total() == pytest.approx(200.0)

    assert pm.submit_order_intent(_intent(qty=0.8, price=100.0)) is not None
    assert pm.pending_buy_notional_total() == pytest.approx(280.0)

    assert pm.submit_order_intent(_intent(qty=1.2, price=100.0)) is None
    # Only the two succeeded buys reached the broker.
    assert len(broker.submitted) == 2


def test_open_book_reconciliation_keeps_young_pending_buy(tmp_path) -> None:
    """SPEC-W7-07l: absent-from-verified-book but age < grace -> kept."""
    broker = _OpenBookBroker(withdrawable=300.0, open_orders=[], open_ok=True)
    pm = _pm(tmp_path, broker)

    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is not None
    assert len(pm._pending_buy_notional) == 2

    pm.reconcile_with_broker()
    assert len(pm._pending_buy_notional) == 2
    assert pm.pending_buy_notional_total() == pytest.approx(200.0)


def test_open_book_reconciliation_releases_aged_pending_buy_and_persists(
    tmp_path,
) -> None:
    """SPEC-W7-07l: absent + age >= grace + verified book -> released + saved."""
    broker = _OpenBookBroker(withdrawable=300.0, open_orders=[], open_ok=True)
    pm = _pm(tmp_path, broker)

    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is not None
    # Backdate the whole commitment past the 120s grace window (still inside
    # the 24h prune window, so only the open-book reconcile may retire it).
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
    for key in list(pm._pending_buy_notional):
        pm._pending_buy_notional[key] = {
            **pm._pending_buy_notional[key],
            "ts": old_ts,
        }
    pm._save_state()

    # While the $200 commitment still reserves cash, a second $200 buy fails.
    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is None

    pm.reconcile_with_broker()
    assert pm._pending_buy_notional == {}
    # Durable self-heal: the reconciled state reached disk.
    with open(tmp_path / "ps.json", encoding="utf-8") as fh:
        persisted = json.load(fh)
    assert persisted["pending_buy_notional"] == {}

    # With the ghost released, a subsequent buy succeeds.
    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is not None


def test_open_book_reconciliation_fails_closed_when_book_unverified(
    tmp_path,
) -> None:
    """SPEC-W7-07l: last_open_orders_ok() is False -> release NOTHING."""
    broker = _OpenBookBroker(withdrawable=300.0, open_orders=[], open_ok=False)
    pm = _pm(tmp_path, broker)

    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is not None
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
    for key in list(pm._pending_buy_notional):
        pm._pending_buy_notional[key] = {
            **pm._pending_buy_notional[key],
            "ts": old_ts,
        }

    pm.reconcile_with_broker()
    assert len(pm._pending_buy_notional) == 2
    assert pm.pending_buy_notional_total() == pytest.approx(200.0)
    # Subsequent buy still blocked by the untouched commitment.
    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is None


def test_open_book_reconciliation_fails_closed_without_completeness_signal(
    tmp_path,
) -> None:
    """SPEC-W7-07l: a broker with no completeness signal releases nothing."""

    class _NoSignalBroker(WithdrawableBroker):
        def list_open_orders(self):
            return []

    broker = _NoSignalBroker(withdrawable=300.0)
    # Ensure neither signal exists on this double.
    assert not callable(getattr(broker, "last_open_orders_ok", None))
    assert not hasattr(broker, "_last_open_orders_ok")
    pm = _pm(tmp_path, broker)

    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is not None
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
    for key in list(pm._pending_buy_notional):
        pm._pending_buy_notional[key] = {
            **pm._pending_buy_notional[key],
            "ts": old_ts,
        }

    pm.reconcile_with_broker()
    assert len(pm._pending_buy_notional) == 2


def test_ghost_pending_reductions_retired_when_absent_from_verified_open_book(
    tmp_path,
) -> None:
    """SPEC-W7-07l: ghost reduce orders retire; open/young stay reserved.

    Aged entry with ``ts`` and legacy entry without ``ts`` retire when
    absent from a verified empty open book; an entry whose ids appear in
    the book and a young (< grace) entry stay reserved; legacy qty-only
    state with no open reducing-side order also retires. Reconciled state
    is persisted to disk.
    """
    from tests.conftest import FakeBrokerPosition

    now = datetime.now(timezone.utc)
    old_ts = (now - timedelta(seconds=300)).isoformat()

    broker = _OpenBookBroker(
        withdrawable=1000.0,
        open_orders=[
            {
                "id": "open-broker",
                "client_order_id": "open-client",
                "symbol": "OPEN",
                "side": "sell",
            },
            {
                "id": "qtyopen-broker",
                "client_order_id": "qtyopen-client",
                "symbol": "QTYOPEN",
                "side": "sell",
            },
        ],
        open_ok=True,
        positions=[
            FakeBrokerPosition(symbol="OLD", qty=10.0, market_value=1000.0),
            FakeBrokerPosition(symbol="LEGACY", qty=10.0, market_value=1000.0),
            FakeBrokerPosition(symbol="OPEN", qty=10.0, market_value=1000.0),
            FakeBrokerPosition(symbol="YOUNG", qty=10.0, market_value=1000.0),
            FakeBrokerPosition(symbol="QTYONLY", qty=10.0, market_value=1000.0),
            FakeBrokerPosition(symbol="QTYOPEN", qty=10.0, market_value=1000.0),
        ],
    )
    pm = _pm(tmp_path, broker)
    pm._pending_reduce_qty = {
        "OLD": 5.0,
        "LEGACY": 4.0,
        "OPEN": 3.0,
        "YOUNG": 2.0,
        "QTYONLY": 6.0,
        "QTYOPEN": 7.0,
    }
    pm._pending_reduce_orders = {
        "old-broker": {
            "symbol": "OLD",
            "side": "sell",
            "qty": 5.0,
            "client_order_id": "old-client",
            "broker_order_id": "old-broker",
            "ts": old_ts,
        },
        "legacy-broker": {
            "symbol": "LEGACY",
            "side": "sell",
            "qty": 4.0,
            "client_order_id": "legacy-client",
            "broker_order_id": "legacy-broker",
            # No "ts": legacy persisted ghost entry from before the fix.
        },
        "open-broker": {
            "symbol": "OPEN",
            "side": "sell",
            "qty": 3.0,
            "client_order_id": "open-client",
            "broker_order_id": "open-broker",
            "ts": old_ts,
        },
        "young-broker": {
            "symbol": "YOUNG",
            "side": "sell",
            "qty": 2.0,
            "client_order_id": "young-client",
            "broker_order_id": "young-broker",
            "ts": now.isoformat(),
        },
    }
    pm._save_state()

    pm.reconcile_with_broker()

    # Aged + legacy ghosts are retired and unlocked.
    assert "old-broker" not in pm._pending_reduce_orders
    assert "legacy-broker" not in pm._pending_reduce_orders
    assert "OLD" not in pm._pending_reduce_qty
    assert "LEGACY" not in pm._pending_reduce_qty
    # Open + young stay reserved.
    assert "open-broker" in pm._pending_reduce_orders
    assert "young-broker" in pm._pending_reduce_orders
    assert pm._pending_reduce_qty["OPEN"] == pytest.approx(3.0)
    assert pm._pending_reduce_qty["YOUNG"] == pytest.approx(2.0)
    # Legacy qty-only state: QTYONLY has no open reducing order (retired),
    # QTYOPEN has an open sell order (kept).
    assert "QTYONLY" not in pm._pending_reduce_qty
    assert pm._pending_reduce_qty["QTYOPEN"] == pytest.approx(7.0)

    # Durable self-heal: the reconciled state reached disk.
    with open(tmp_path / "ps.json", encoding="utf-8") as fh:
        persisted = json.load(fh)
    persisted_orders = persisted["pending_reduce_orders"]
    persisted_qty = persisted["pending_reduce_qty"]
    assert "old-broker" not in persisted_orders
    assert "legacy-broker" not in persisted_orders
    assert "open-broker" in persisted_orders
    assert "young-broker" in persisted_orders
    assert "OLD" not in persisted_qty
    assert "LEGACY" not in persisted_qty
    assert "QTYONLY" not in persisted_qty
    assert persisted_qty["QTYOPEN"] == pytest.approx(7.0)


def test_submit_order_intent_stamps_pending_reduce_ts(tmp_path) -> None:
    """SPEC-W7-07l: newly recorded pending reductions carry an ISO ``ts``."""
    from tests.conftest import FakeBrokerPosition

    broker = WithdrawableBroker(withdrawable=1000.0)
    broker.get_all_positions = lambda: [
        FakeBrokerPosition(symbol="AAPL", qty=2.0, market_value=200.0)
    ]
    pm = _pm(tmp_path, broker)

    intent = _intent(side="sell", qty=1.0, price=100.0, reduce_only=True)
    assert pm.submit_order_intent(intent) is not None
    assert pm._pending_reduce_orders
    for entry in pm._pending_reduce_orders.values():
        assert entry.get("ts")
        # Parseable ISO timestamp (round-trips through fromisoformat).
        datetime.fromisoformat(str(entry["ts"]))


# ---------------------------------------------------------------------------
# SPEC-W7-07l reviewer hardening: OrderSide enum normalization, fail-closed
# broker-position handling, strict completeness, short-circuit, regressions
# ---------------------------------------------------------------------------


def test_order_side_enum_partial_fill_reconcile_keeps_six_shared(tmp_path) -> None:
    """F1: real Alpaca ``OrderSide.SELL`` + partial fill keeps 6.0 reserved.

    Submit a 10-share reduce-only sell, apply a 4-share partial fill (per-
    order entry popped, 6.0 left in qty-only state), then reconcile against
    a verified open book still carrying an ``OrderSide.SELL`` order: the
    remaining 6.0 must stay reserved (``str(OrderSide.SELL)`` is
    ``"OrderSide.SELL"`` on Python 3.14, so side detection must use the
    enum ``.value``).
    """
    from types import SimpleNamespace

    from alpaca.trading.enums import OrderSide

    from src.portfolio_manager import BrokerFill
    from tests.conftest import FakeBrokerPosition

    broker = _OpenBookBroker(
        withdrawable=1000.0,
        open_orders=[],
        open_ok=True,
        positions=[FakeBrokerPosition(symbol="AAPL", qty=10.0, market_value=1000.0)],
    )
    pm = _pm(tmp_path, broker)

    broker_oid = pm.submit_order_intent(
        _intent(side="sell", qty=10.0, price=100.0, reduce_only=True)
    )
    assert broker_oid is not None
    assert pm._pending_reduce_qty["AAPL"] == pytest.approx(10.0)
    assert pm._pending_reduce_orders

    # 4-share partial fill of the same order.
    pm.apply_fill(
        BrokerFill(
            fill_id="fill-partial",
            order_id=str(broker_oid),
            symbol="AAPL",
            side="sell",
            filled_qty=4.0,
            filled_price=100.0,
            filled_at=datetime.now(timezone.utc),
            fees=0.0,
        )
    )
    assert pm._pending_reduce_qty["AAPL"] == pytest.approx(6.0)
    assert pm._pending_reduce_orders == {}

    # Broker held qty is now the 6-share remainder; the sell is still open.
    broker.set_positions(
        [FakeBrokerPosition(symbol="AAPL", qty=6.0, market_value=600.0)]
    )
    broker._open_orders = [
        SimpleNamespace(
            id=str(broker_oid),
            client_order_id="aapl-client",
            symbol="AAPL",
            side=OrderSide.SELL,
        )
    ]

    pm.reconcile_with_broker()
    assert pm._pending_reduce_qty["AAPL"] == pytest.approx(6.0)


def test_short_position_qty_only_kept_with_buy_order_retired_when_empty(
    tmp_path,
) -> None:
    """F1/F2: short ``-10.0`` qty-only reduction, reducing side ``BUY``.

    Kept while a verified open book carries an ``OrderSide.BUY`` order
    (UUID ``id`` round-trips through ``str(val).strip()``), retired once
    the verified open book is empty.
    """
    import uuid
    from types import SimpleNamespace

    from alpaca.trading.enums import OrderSide

    from tests.conftest import FakeBrokerPosition

    buy_order_id = uuid.uuid4()
    broker = _OpenBookBroker(
        withdrawable=1000.0,
        open_orders=[
            SimpleNamespace(
                id=buy_order_id,
                client_order_id="short-client",
                symbol="SHORTSYM",
                side=OrderSide.BUY,
            )
        ],
        open_ok=True,
        positions=[
            FakeBrokerPosition(symbol="SHORTSYM", qty=-10.0, market_value=-1000.0)
        ],
    )
    pm = _pm(tmp_path, broker)
    pm._pending_reduce_qty = {"SHORTSYM": 10.0}
    pm._pending_reduce_orders = {}

    pm.reconcile_with_broker()
    assert pm._pending_reduce_qty["SHORTSYM"] == pytest.approx(10.0)

    broker._open_orders = []
    pm.reconcile_with_broker()
    assert "SHORTSYM" not in pm._pending_reduce_qty


def test_broker_positions_unavailable_fails_closed_with_open_sell(tmp_path) -> None:
    """F2: ``get_all_positions()`` raises -> qty-only reservation untouched.

    ``_broker_positions()`` would return ``{}`` here (indistinguishable
    from flat); the strict ``_broker_position_quantities()`` returns
    ``None`` and the reconcile must release NOTHING, even though a
    verified open ``OrderSide.SELL`` exists.
    """
    from types import SimpleNamespace

    from alpaca.trading.enums import OrderSide

    class _RaisingPositionsBroker(_OpenBookBroker):
        def get_all_positions(self):
            raise RuntimeError("positions unavailable")

    broker = _RaisingPositionsBroker(
        withdrawable=1000.0,
        open_orders=[
            SimpleNamespace(
                id="sell-broker",
                client_order_id="sell-client",
                symbol="AAPL",
                side=OrderSide.SELL,
            )
        ],
        open_ok=True,
        positions=[],
    )
    pm = _pm(tmp_path, broker)
    pm._pending_reduce_qty = {"AAPL": 6.0}
    pm._pending_reduce_orders = {}
    pm._save_state()

    pm.reconcile_with_broker()
    assert pm._pending_reduce_qty == {"AAPL": 6.0}

    # No-open-order variant: still fail closed while positions are unknown.
    broker._open_orders = []
    pm.reconcile_with_broker()
    assert pm._pending_reduce_qty == {"AAPL": 6.0}


def test_list_open_orders_none_or_raising_fails_closed(tmp_path) -> None:
    """N2: ``list_open_orders()`` returning ``None`` / raising keeps all.

    Both variants must fail closed and leave pending buys and pending
    reductions (per-order AND qty-only) completely untouched.
    """
    from tests.conftest import FakeBrokerPosition

    class _NoneOpenOrdersBroker(_OpenBookBroker):
        def list_open_orders(self):
            return None  # type: ignore[override]

    class _RaisingOpenOrdersBroker(_OpenBookBroker):
        def list_open_orders(self):
            raise RuntimeError("open book unavailable")

    for variant, dir_name in (
        (_NoneOpenOrdersBroker, "none"),
        (_RaisingOpenOrdersBroker, "raising"),
    ):
        sub = tmp_path / dir_name
        sub.mkdir()
        broker = variant(
            withdrawable=1000.0,
            open_ok=True,
            positions=[FakeBrokerPosition(symbol="AAPL", qty=10.0, market_value=1000.0)],
        )
        pm = _pm(sub, broker)
        # Aged pending buy + qty-only reduction that would otherwise retire.
        assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is not None
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
        for key in list(pm._pending_buy_notional):
            pm._pending_buy_notional[key] = {
                **pm._pending_buy_notional[key],
                "ts": old_ts,
            }
        pm._pending_reduce_qty = {"AAPL": 5.0}
        pm._pending_reduce_orders = {}

        pm.reconcile_with_broker()
        assert len(pm._pending_buy_notional) == 2
        assert pm.pending_buy_notional_total() == pytest.approx(200.0)
        assert pm._pending_reduce_qty == {"AAPL": 5.0}


def test_same_symbol_mixed_live_and_expired_orders(tmp_path) -> None:
    """Mixed state: only the expired order retires, 3.0 stays reserved.

    One live open reduce order (qty 3, ids present in the verified book
    as ``OrderSide.SELL``) plus one aged expired order (qty 4, absent,
    age >= grace) on the same symbol: reconcile retires ONLY the
    expired entry and leaves ``3.0`` reserved.
    """
    from types import SimpleNamespace

    from alpaca.trading.enums import OrderSide

    from tests.conftest import FakeBrokerPosition

    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
    broker = _OpenBookBroker(
        withdrawable=1000.0,
        open_orders=[
            SimpleNamespace(
                id="live-broker",
                client_order_id="live-client",
                symbol="AAPL",
                side=OrderSide.SELL,
            )
        ],
        open_ok=True,
        positions=[FakeBrokerPosition(symbol="AAPL", qty=10.0, market_value=1000.0)],
    )
    pm = _pm(tmp_path, broker)
    pm._pending_reduce_qty = {"AAPL": 7.0}
    pm._pending_reduce_orders = {
        "live-broker": {
            "symbol": "AAPL",
            "side": "sell",
            "qty": 3.0,
            "client_order_id": "live-client",
            "broker_order_id": "live-broker",
            "ts": old_ts,
        },
        "expired-broker": {
            "symbol": "AAPL",
            "side": "sell",
            "qty": 4.0,
            "client_order_id": "expired-client",
            "broker_order_id": "expired-broker",
            "ts": old_ts,
        },
    }

    pm.reconcile_with_broker()
    assert "live-broker" in pm._pending_reduce_orders
    assert "expired-broker" not in pm._pending_reduce_orders
    assert pm._pending_reduce_qty["AAPL"] == pytest.approx(3.0)


def test_open_book_truthy_but_not_true_fails_closed(tmp_path) -> None:
    """N1: ``last_open_orders_ok()`` returning truthy-but-not-``True`` blocks."""
    from tests.conftest import FakeBrokerPosition

    class _TruthyNotTrueBroker(_OpenBookBroker):
        def last_open_orders_ok(self):  # type: ignore[override]
            return 1  # truthy, but `is not True`

    broker = _TruthyNotTrueBroker(
        withdrawable=300.0,
        open_orders=[],
        open_ok=True,
        positions=[FakeBrokerPosition(symbol="AAPL", qty=10.0, market_value=1000.0)],
    )
    pm = _pm(tmp_path, broker)

    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is not None
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
    for key in list(pm._pending_buy_notional):
        pm._pending_buy_notional[key] = {
            **pm._pending_buy_notional[key],
            "ts": old_ts,
        }

    pm.reconcile_with_broker()
    assert len(pm._pending_buy_notional) == 2
    assert pm.pending_buy_notional_total() == pytest.approx(200.0)


def test_reconcile_short_circuits_when_nothing_pending(tmp_path) -> None:
    """N3: with nothing pending, the open book is never even fetched."""
    calls = {"count": 0}

    class _ExplodingOpenBookBroker(WithdrawableBroker):
        def list_open_orders(self):
            calls["count"] += 1
            raise AssertionError("must not be called when nothing is pending")

    broker = _ExplodingOpenBookBroker(withdrawable=300.0)
    pm = _pm(tmp_path, broker)
    assert pm._pending_buy_notional == {}
    assert pm._pending_reduce_orders == {}
    assert pm._pending_reduce_qty == {}

    pm.reconcile_with_broker()
    assert calls["count"] == 0


def test_ghost_retirement_preserves_untracked_partial_fill_remainder(
    tmp_path,
) -> None:
    """F3 S1: Order B ghost-retirement must not wipe Order A's remainder.

    Hold 10.0 AAPL; Order A 4.0 + Order B 6.0; partial fill 2.0 on A
    leaves 8.0 pending (2.0 untracked remainder from A + 6.0 tracked B).
    Agedly retire B against a verified book still carrying A as
    ``OrderSide.SELL`` -> B retired, 2.0 remainder preserved (full 8.0
    sell refused, 6.0 sell allowed). Reconciling against a verified
    EMPTY book then clears the remainder cleanly to ``{}``.
    """
    from types import SimpleNamespace

    from alpaca.trading.enums import OrderSide

    from src.portfolio_manager import BrokerFill
    from tests.conftest import FakeBrokerPosition

    broker = _OpenBookBroker(
        withdrawable=1000.0,
        open_orders=[],
        open_ok=True,
        positions=[FakeBrokerPosition(symbol="AAPL", qty=10.0, market_value=1000.0)],
    )
    pm = _pm(tmp_path, broker)

    oid_a = pm.submit_order_intent(
        _intent(side="sell", qty=4.0, price=100.0, reduce_only=True)
    )
    oid_b = pm.submit_order_intent(
        _intent(side="sell", qty=6.0, price=100.0, reduce_only=True)
    )
    assert oid_a is not None and oid_b is not None
    assert pm._pending_reduce_qty["AAPL"] == pytest.approx(10.0)
    assert str(oid_a) in pm._pending_reduce_orders
    assert str(oid_b) in pm._pending_reduce_orders

    # Partial fill of 2.0 on Order A: per-order entry popped, 8.0 left.
    pm.apply_fill(
        BrokerFill(
            fill_id="fill-a-partial",
            order_id=str(oid_a),
            symbol="AAPL",
            side="sell",
            filled_qty=2.0,
            filled_price=100.0,
            filled_at=datetime.now(timezone.utc),
            fees=0.0,
        )
    )
    assert str(oid_a) not in pm._pending_reduce_orders
    assert str(oid_b) in pm._pending_reduce_orders
    assert pm._pending_reduce_qty["AAPL"] == pytest.approx(8.0)

    # Broker held qty is now the 8-share remainder.
    broker.set_positions(
        [FakeBrokerPosition(symbol="AAPL", qty=8.0, market_value=800.0)]
    )
    # Age Order B past the grace window.
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
    entry_b = pm._pending_reduce_orders[str(oid_b)]
    pm._pending_reduce_orders[str(oid_b)] = {**entry_b, "ts": old_ts}

    # Verified open book contains ONLY still-open Order A (real enum).
    client_a = broker.submitted[0][1]
    broker._open_orders = [
        SimpleNamespace(
            id=str(oid_a),
            client_order_id=str(client_a),
            symbol="AAPL",
            side=OrderSide.SELL,
        )
    ]

    pm.reconcile_with_broker()
    assert str(oid_b) not in pm._pending_reduce_orders
    assert pm._pending_reduce_qty["AAPL"] == pytest.approx(2.0)

    # The 2.0 remainder means remaining reducible is 8.0 - 2.0 = 6.0.
    assert (
        pm.submit_order_intent(
            _intent(side="sell", qty=8.0, price=100.0, reduce_only=True)
        )
        is None
    )
    # Snapshot before the 6.0 probe so its side effects don't pollute the
    # closed-remainder control below.
    saved_qty = dict(pm._pending_reduce_qty)
    saved_orders = {k: dict(v) for k, v in pm._pending_reduce_orders.items()}
    assert (
        pm.submit_order_intent(
            _intent(side="sell", qty=6.0, price=100.0, reduce_only=True)
        )
        is not None
    )
    pm._pending_reduce_qty = saved_qty
    pm._pending_reduce_orders = saved_orders

    # Closed-remainder control: verified EMPTY book clears everything.
    broker._open_orders = []
    pm.reconcile_with_broker()
    assert pm._pending_reduce_qty == {}


def test_open_book_last_open_orders_ok_attr_truthy_fails_closed(tmp_path) -> None:
    """N1 attr branch: ``_last_open_orders_ok = 1`` without method blocks."""
    from tests.conftest import FakeBrokerPosition

    class _AttrOnlyBroker(WithdrawableBroker):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self._last_open_orders_ok = 1  # truthy, but `is not True`

        def list_open_orders(self):
            return []

        def get_all_positions(self):
            return [
                FakeBrokerPosition(symbol="AAPL", qty=10.0, market_value=1000.0)
            ]

    broker = _AttrOnlyBroker(withdrawable=300.0)
    assert not callable(getattr(broker, "last_open_orders_ok", None))
    assert getattr(broker, "_last_open_orders_ok", None) == 1
    pm = _pm(tmp_path, broker)

    assert pm.submit_order_intent(_intent(qty=2.0, price=100.0)) is not None
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
    for key in list(pm._pending_buy_notional):
        pm._pending_buy_notional[key] = {
            **pm._pending_buy_notional[key],
            "ts": old_ts,
        }

    pm.reconcile_with_broker()
    assert len(pm._pending_buy_notional) == 2
    assert pm.pending_buy_notional_total() == pytest.approx(200.0)
