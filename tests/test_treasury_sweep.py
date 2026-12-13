"""Active SGOV settled-cash treasury sweep tests (calendar, fail-closed reserves, quote resolution)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from src.accounting import AccountScope, AccountingLedger
from src.treasury_sweep import (
    SweepPlan,
    build_sweep_order_intent,
    execute_sweep_after_entries,
    is_equity_market_open,
    is_trading_day,
    market_session,
    next_trading_day,
    plan_sweep,
    settlement_date,
)

NOW_OPEN = datetime(2026, 6, 1, 14, 30, tzinfo=timezone.utc)  # 10:30 ET Monday


def _valid_ledger(tmp_path: Path, name: str = "ledger.db") -> AccountingLedger:
    return AccountingLedger(
        tmp_path / name,
        AccountScope("paper", "acct-test"),
        Decimal("10000"),
        NOW_OPEN - timedelta(days=30),
        empty_start_confirmed=True,
    )


def test_nyse_calendar_holidays_early_closes_and_settlement():
    assert is_trading_day(date(2026, 1, 5)) is True
    assert is_trading_day(date(2026, 1, 10)) is False  # Saturday
    assert is_trading_day(date(2026, 1, 1)) is False  # New Year
    assert is_trading_day(date(2026, 1, 19)) is False  # MLK
    assert is_trading_day(date(2026, 4, 3)) is False  # Good Friday
    assert is_trading_day(date(2026, 7, 3)) is False  # Independence Day observed
    assert is_trading_day(date(2026, 11, 26)) is False  # Thanksgiving
    assert is_trading_day(date(2026, 12, 25)) is False  # Christmas

    open_t, close_t = market_session(date(2026, 1, 5))  # type: ignore[misc]
    assert (open_t.hour, open_t.minute) == (9, 30)
    assert (close_t.hour, close_t.minute) == (16, 0)
    early_open, early_close = market_session(date(2026, 11, 27))  # type: ignore[misc]
    assert (early_open.hour, early_close.hour) == (9, 13)
    assert market_session(date(2026, 12, 25)) is None

    assert next_trading_day(date(2026, 1, 9)) == date(2026, 1, 12)
    assert settlement_date(date(2026, 4, 2)) == date(2026, 4, 6)
    assert is_equity_market_open(NOW_OPEN) is True
    assert is_equity_market_open(datetime(2026, 6, 1, 21, 0, tzinfo=timezone.utc)) is False


def test_plan_sweep_buys_idle_cash_sells_shortfall_and_respects_caps(monkeypatch):
    monkeypatch.setattr(config, "SWEEP_MIN_CASH_BUFFER_ABS", 500.0)
    monkeypatch.setattr(config, "SWEEP_MIN_NOTIONAL", 100.0)
    monkeypatch.setattr(config, "SWEEP_MAX_ALLOCATION_PCT", 0.80)

    # Investable cash = 1000 - 500 = 500; ask = 100.01 -> floor(500 / 100.01) = 4 whole shares ($400.04)
    buy_plan = plan_sweep(
        settled_cash=1_000.0,
        open_order_notional=0.0,
        equity=1_000.0,
        sgov_position_value=0.0,
        sgov_price=100.0,
        sgov_bid=99.99,
        sgov_ask=100.01,
        quote_age_seconds=1.0,
        market_open=True,
        now=NOW_OPEN,
    )
    assert buy_plan.action == "buy"
    assert buy_plan.quantity == 4
    assert buy_plan.limit_price == pytest.approx(100.01)
    assert buy_plan.notional == pytest.approx(400.04)
    intent = build_sweep_order_intent(buy_plan)
    assert intent.order_style == "limit" and intent.reduce_only is False

    # Position cap 80% of 10k = 8k headroom -> with 7.8k held, only 200 left -> 1 share at 100.01
    capped = plan_sweep(
        settled_cash=5_000.0,
        open_order_notional=0.0,
        equity=10_000.0,
        sgov_position_value=7_800.0,
        sgov_price=100.0,
        sgov_bid=99.99,
        sgov_ask=100.01,
        quote_age_seconds=1.0,
        market_open=True,
        now=NOW_OPEN,
    )
    assert capped.action == "buy" and capped.quantity == 1

    # Cash deficit sells SGOV limit >= bid
    sell_plan = plan_sweep(
        settled_cash=100.0,
        open_order_notional=0.0,
        equity=1_000.0,
        sgov_position_value=2_000.0,
        sgov_price=100.0,
        sgov_bid=99.99,
        sgov_ask=100.01,
        quote_age_seconds=1.0,
        market_open=True,
        now=NOW_OPEN,
    )
    assert sell_plan.action == "sell"
    assert sell_plan.quantity == 5
    sell_intent = build_sweep_order_intent(sell_plan)
    assert sell_intent.reduce_only is True and sell_intent.limit_price == pytest.approx(99.99)


def test_plan_sweep_holds_on_closed_market_bad_quotes_and_wide_spread():
    closed = plan_sweep(
        settled_cash=5_000.0, open_order_notional=0.0, equity=5_000.0,
        sgov_position_value=0.0, sgov_price=100.0, sgov_bid=99.99, sgov_ask=100.01,
        quote_age_seconds=1.0, market_open=False, now=NOW_OPEN,
    )
    assert closed.action == "hold" and "market_closed" in closed.reasons

    crossed = plan_sweep(
        settled_cash=5_000.0, open_order_notional=0.0, equity=5_000.0,
        sgov_position_value=0.0, sgov_price=100.0, sgov_bid=100.05, sgov_ask=100.00,
        quote_age_seconds=1.0, market_open=True, now=NOW_OPEN,
    )
    assert crossed.action == "hold" and "missing_or_crossed_quote" in crossed.reasons

    wide = plan_sweep(
        settled_cash=5_000.0, open_order_notional=0.0, equity=5_000.0,
        sgov_position_value=0.0, sgov_price=100.0, sgov_bid=99.0, sgov_ask=101.0,
        quote_age_seconds=1.0, market_open=True, now=NOW_OPEN,
    )
    assert wide.action == "hold" and "spread_too_wide" in wide.reasons

    stale = plan_sweep(
        settled_cash=5_000.0, open_order_notional=0.0, equity=5_000.0,
        sgov_position_value=0.0, sgov_price=100.0, sgov_bid=99.99, sgov_ask=100.01,
        quote_age_seconds=3_600.0, market_open=True, now=NOW_OPEN,
    )
    assert stale.action == "hold" and "stale_quote" in stale.reasons


def test_execute_sweep_fails_closed_on_broken_ledger_cash_or_open_orders(tmp_path: Path):
    class _BrokenLedgerBroker:
        def get_accounting_ledger(self):
            raise RuntimeError("sqlite broken")

        def get_withdrawable_cash(self):
            return 10_000.0

        def list_open_orders(self):
            return []

    ex1 = execute_sweep_after_entries(
        broker=_BrokenLedgerBroker(),
        now=NOW_OPEN,
        submit=lambda _i: "oid",
        settled_cash=10_000.0,
        equity=10_000.0,
        positions={},
        market_open=True,
        sgov_price=100.0,
        sgov_bid=99.99,
        sgov_ask=100.01,
        sgov_quote_age_seconds=1.0,
    )
    assert ex1.plan.action == "hold" and ex1.plan.reasons == ("settled_cash_unavailable",)
    assert ex1.submitted is False

    ledger = _valid_ledger(tmp_path)

    class _BrokenOpenOrdersBroker:
        def get_accounting_ledger(self):
            return ledger

        def get_withdrawable_cash(self):
            return 10_000.0

        def list_open_orders(self):
            raise RuntimeError("503 open orders")

        def last_open_orders_ok(self):
            return False

    ex2 = execute_sweep_after_entries(
        broker=_BrokenOpenOrdersBroker(),
        now=NOW_OPEN,
        submit=lambda _i: "oid",
        settled_cash=10_000.0,
        equity=10_000.0,
        positions={},
        market_open=True,
        sgov_price=100.0,
        sgov_bid=99.99,
        sgov_ask=100.01,
        sgov_quote_age_seconds=1.0,
    )
    assert ex2.plan.action == "hold" and ex2.plan.reasons == ("open_order_reserve_unavailable",)

    class _BrokenCashBroker:
        def get_accounting_ledger(self):
            return ledger

        def get_withdrawable_cash(self):
            raise RuntimeError("503 account")

        def list_open_orders(self):
            return []

        def last_open_orders_ok(self):
            return True

    ex3 = execute_sweep_after_entries(
        broker=_BrokenCashBroker(),
        now=NOW_OPEN,
        submit=lambda _i: "oid",
        settled_cash=10_000.0,
        equity=10_000.0,
        positions={},
        market_open=True,
        sgov_price=100.0,
        sgov_bid=99.99,
        sgov_ask=100.01,
        sgov_quote_age_seconds=1.0,
    )
    assert ex3.plan.action == "hold" and ex3.plan.reasons == ("settled_cash_unavailable",)
    ledger.close()
