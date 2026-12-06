"""Acceptance tests for the ``SGOV`` settled-cash sweep (SPEC-W2-05 / FBOT-03(e)).

The sweep is a TREASURY operation, not a strategy entry. These tests pin the
contract that makes it safe:

* it only spends idle SETTLED cash above the operating buffer and the
  open-order/fee reserves (I1),
* unsettled T+1 proceeds are never spendable and never force a sale (I2),
* carry (dividends + interest + realized ``SGOV`` PnL) is reported on its own
  line and excluded from trading/promotion PnL (I3),
* the plan is idempotent and never double-buys (I4),
* a missing/halted/crossed quote holds instead of inventing a price (I5),
* every order is a LIMIT order priced through the shared cost model (I6).

Market hours are exercised through the XNYS calendar in
``America/New_York``, including DST transitions, holidays and early closes.
"""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

import config
from src import execution, treasury_sweep
from src.accounting import AccountScope, AccountingLedger
from src.data import PointInTimeRecord
from src.edge import SymbolCostModel, shape_limit_prices_and_costs
from src.fifo import FIFOInventory
from src.portfolio_manager import PortfolioManager
from src.strategist import AllocationMatrix
from src.treasury_sweep import (
    CarryLedger,
    SweepPlan,
    build_sweep_order_intent,
    compute_carry_vs_trading_pnl,
    execute_sweep_after_entries,
    is_equity_market_open,
    is_trading_day,
    market_session,
    next_trading_day,
    plan_sweep,
    reset_sweep_idempotency_state,
    settlement_date,
)
# The dual-engine and legacy-loop test doubles are shared project fixtures: the
# wiring tests below drive the REAL executors, not a re-implementation of them.
from tests.test_run_loop import _StopLoop, _correlation_universe, _wire_loop
from tests.test_tactical_executor import (
    _TelemetryBroker,
    _alloc,
    _executor,
    _target,
    _write_curve,
)

# Monday 2026-01-05, 15:00 UTC == 10:00 ET (regular session).
NOW_OPEN = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)
EQUITY = 10_000.0
PRICE = 100.0


@pytest.fixture(autouse=True)
def _reset_sweep_planner_state():
    """Isolate the planner's one process-level fact (I4 identical-plan dedup).

    ``plan_sweep`` remembers the last planned BUY signature so two identical
    plans in the same pass cannot both return ``buy``. Tests re-plan the same
    account snapshot constantly, so reset it around every case.
    """
    reset_sweep_idempotency_state()
    yield
    reset_sweep_idempotency_state()


def quoted(price: float = PRICE) -> dict:
    """A fresh 2 bps book around ``price`` (bid/ask + age evidence).

    ``plan_sweep`` requires a REAL book: a bare ``sgov_price`` is a price, not
    an executable quote, so tests that expect an order must supply both legs
    and prove the quote is fresh (SPEC-W2-05 I5).
    """
    return {
        "sgov_price": price,
        "sgov_bid": round(price * 0.9999, 4),
        "sgov_ask": round(price * 1.0001, 4),
        "quote_age_seconds": 0.0,
    }


def sweep(**overrides):
    """Plan against a healthy default account; override one dimension per test."""
    raw_price = overrides.get("sgov_price", PRICE)
    try:
        numeric = float(raw_price)
    except (TypeError, ValueError):
        numeric = float("nan")
    book = (
        quoted(numeric)
        if numeric is not None and math.isfinite(numeric) and numeric > 0.0
        else {
            "sgov_price": raw_price,
            "sgov_bid": None,
            "sgov_ask": None,
            "quote_age_seconds": 0.0,
        }
    )
    params = {
        "settled_cash": 1_000.0,
        "equity": EQUITY,
        "market_open": True,
        "now": NOW_OPEN,
        **book,
    }
    params.update(overrides)
    return plan_sweep(**params)


# ---------------------------------------------------------------------------
# Ledger fixtures (accounting truth, not a CSV)
# ---------------------------------------------------------------------------


def activity(activity_id: str, activity_type: str, **values):
    payload = {"id": activity_id, "type": activity_type}
    payload.update(values)
    return payload


def fill(
    activity_id: str,
    *,
    symbol: str = "AAPL",
    side: str = "buy",
    qty: str = "1",
    price: str = "10",
    at: str = "2026-01-05T15:00:00Z",
    **extra,
):
    return activity(
        activity_id,
        "FILL",
        symbol=symbol,
        side=side,
        qty=qty,
        price=price,
        transaction_time=at,
        **extra,
    )


def make_ledger(tmp_path, *, opening: str = "10000", name: str = "ledger.db"):
    ledger = AccountingLedger(
        tmp_path / name,
        AccountScope("paper", "sweep-acct"),
        Decimal(opening),
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        empty_start_confirmed=True,
    )
    return ledger


# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------


def test_sweep_config_defaults_are_present_and_safe() -> None:
    assert config.SWEEP_SYMBOL == "SGOV"
    assert config.SWEEP_ENABLED is True
    assert config.SWEEP_MIN_CASH_BUFFER_ABS == 100.0
    assert config.SWEEP_MIN_CASH_BUFFER_PCT == 0.05
    assert config.SWEEP_MAX_ALLOCATION_PCT == 0.80
    assert config.SWEEP_MIN_NOTIONAL == 100.0
    assert config.SWEEP_SETTLEMENT_LAG_DAYS == 1


# ---------------------------------------------------------------------------
# 1. Buffer, reserves, caps and whole shares
# ---------------------------------------------------------------------------


def test_sweeps_only_cash_above_buffer() -> None:
    # equity 10k -> 5% buffer = 500 (larger than the 100 absolute floor).
    plan = sweep(settled_cash=1_000.0)

    assert plan.action == "buy"
    assert plan.operating_buffer == 500.0
    assert plan.settled_cash == 1_000.0
    assert plan.quantity == 5
    assert plan.notional == 500.0
    assert plan.notional == plan.quantity * PRICE
    assert "cash_above_buffer" in plan.reasons
    assert plan.limit_price is not None and plan.limit_price <= PRICE

    # Nothing above the buffer? Nothing to sweep.
    hold = sweep(settled_cash=500.0)
    assert hold.action == "hold"
    assert hold.reasons[0] == "cash_below_buffer"

    # The absolute floor wins for a tiny account (5% of 1000 = 50 < 100).
    tiny = sweep(settled_cash=500.0, equity=1_000.0)
    assert tiny.operating_buffer == 100.0
    assert tiny.notional == 400.0


def test_respects_open_order_reserve() -> None:
    plan = sweep(
        settled_cash=1_000.0,
        open_order_notional=300.0,
        pending_fee_reserve=50.0,
    )

    # 1000 - 500 buffer - 300 open orders - 50 fee reserve = 150 -> 1 share.
    assert plan.action == "buy"
    assert plan.order_reserve == 350.0
    assert plan.quantity == 1
    assert plan.notional == 100.0

    # Reserves that consume all investable cash => hold, never an over-commit.
    blocked = sweep(
        settled_cash=1_000.0,
        open_order_notional=400.0,
        pending_fee_reserve=100.0,
    )
    assert blocked.action == "hold"
    assert blocked.reasons[0] == "cash_below_buffer"


def test_no_fractional_shares() -> None:
    plan = sweep(settled_cash=1_050.0)  # 550 investable / 100 = 5.5 shares

    assert plan.action == "buy"
    assert plan.quantity == 5
    assert isinstance(plan.quantity, int)
    assert plan.quantity == int(plan.quantity)
    assert plan.notional == 500.0

    odd_price = sweep(settled_cash=1_050.0, sgov_price=37.33)
    assert odd_price.quantity == 14  # floor(550 / 37.33)
    assert odd_price.notional == pytest.approx(14 * 37.33)


def test_cap_and_min_notional() -> None:
    # Hard position cap = 80% of equity = 8,000.
    capped = sweep(settled_cash=20_000.0, sgov_position_value=7_000.0)
    assert capped.action == "buy"
    assert capped.quantity == 10  # headroom 1,000 / 100
    assert capped.notional == 1_000.0

    # Headroom below one whole share => no churn.
    at_cap = sweep(settled_cash=20_000.0, sgov_position_value=7_950.0)
    assert at_cap.action == "hold"
    assert at_cap.notional == 0.0

    # Investable cash below SWEEP_MIN_NOTIONAL => hold.
    small = sweep(settled_cash=550.0)
    assert small.action == "hold"
    assert small.reasons[0] == "below_min_notional"
    assert small.limit_price is None


# ---------------------------------------------------------------------------
# 2. Unsettled proceeds (Invariant I2)
# ---------------------------------------------------------------------------


def test_unsettled_cash_not_swept(tmp_path) -> None:
    # Explicit argument: 600 of the 1,000 is unsettled T+1 proceeds.
    explicit = sweep(settled_cash=1_000.0, unsettled_proceeds=600.0)
    assert explicit.action == "hold"
    assert explicit.settled_cash == 400.0
    assert explicit.unsettled_proceeds == 600.0
    assert "unsettled_proceeds_excluded" in explicit.reasons

    # Ledger-injected: a Tuesday equity sale has not settled until Wednesday.
    ledger = make_ledger(tmp_path, opening="1000")
    ledger.ingest_activities(
        [
            fill("aapl-buy", qty="10", price="100", at="2026-01-06T15:00:00Z"),
            fill(
                "aapl-sell",
                side="sell",
                qty="10",
                price="110",
                at="2026-01-06T20:00:00Z",
            ),
        ]
    )
    trade_day = datetime(2026, 1, 6, 21, 0, tzinfo=timezone.utc)  # 16:00 ET
    assert ledger.unsettled_proceeds(as_of=trade_day) == Decimal("1100")
    assert ledger.settled_cash(as_of=trade_day) == Decimal("0")

    # SPEC-W2-05: the planner re-checks the XNYS session on EVERY day, so a
    # decision stamped AT the 16:00 ET bell holds with ``outside_market_hours``
    # before settlement is even considered. Evaluate the same account state
    # inside the session (15:30 ET, after the 15:00 ET sale) instead.
    session_now = trade_day - timedelta(minutes=30)
    before = plan_sweep(
        settled_cash=float(ledger.balances()["cash"]),  # raw cash incl. proceeds
        equity=EQUITY,
        market_open=True,
        now=session_now,
        accounting_ledger=ledger,
        **quoted(),
    )
    assert before.action == "hold"
    assert before.settled_cash == 0.0
    assert before.unsettled_proceeds == 1_100.0
    assert before.notional == 0.0

    # The alternative (documented) path: pass the already-settled balance and
    # do NOT pass the ledger, so the proceeds are not subtracted twice.
    direct = plan_sweep(
        settled_cash=float(ledger.settled_cash(as_of=session_now)),
        equity=EQUITY,
        market_open=True,
        now=session_now,
        **quoted(),
    )
    assert direct.action == "hold"
    assert direct.settled_cash == 0.0

    # SPEC-W2-05 I2: the sell trigger is measured on SETTLED cash
    # (``sell_notional = min(position_value, max(0, -investable_cash))``). With
    # $1,000 of raw cash and $1,000 still unsettled the SPENDABLE balance is
    # zero, i.e. $500 below the $500 buffer: a real shortfall the treasury must
    # close out of SGOV. Using raw ``cash_value`` here hid the shortage.
    with_position = plan_sweep(
        settled_cash=1_000.0,
        unsettled_proceeds=1_000.0,
        sgov_position_value=5_000.0,
        equity=EQUITY,
        market_open=True,
        now=NOW_OPEN,
        **quoted(),
    )
    assert with_position.action == "sell"
    assert with_position.quantity == 5  # $500 shortfall / $100 per share
    assert with_position.notional == 500.0
    assert with_position.settled_cash == 0.0
    assert "unsettled_proceeds_excluded" in with_position.reasons
    assert "cash_short_below_buffer" in with_position.reasons

    # With no SGOV position to raise the cash from, the same shortage can only
    # HOLD -- and it reports BOTH facts: nothing to sell and cash below buffer.
    no_position = plan_sweep(
        settled_cash=1_000.0,
        unsettled_proceeds=1_000.0,
        sgov_position_value=0.0,
        equity=EQUITY,
        market_open=True,
        now=NOW_OPEN,
        **quoted(),
    )
    assert no_position.action == "hold"
    assert no_position.notional == 0.0
    assert "cash_below_buffer" in no_position.reasons

    # Next trading day (Wednesday) the proceeds are settled and sweepable.
    after = plan_sweep(
        settled_cash=float(ledger.balances()["cash"]),
        equity=EQUITY,
        market_open=True,
        now=datetime(2026, 1, 7, 15, 0, tzinfo=timezone.utc),  # 10:00 ET
        accounting_ledger=ledger,
        **quoted(),
    )
    assert after.action == "buy"
    assert after.settled_cash == 1_100.0
    assert after.quantity == 6  # (1100 - 500) / 100
    ledger.close()


def test_unqueryable_ledger_fails_closed() -> None:
    """A ledger that cannot answer means settlement is UNPROVABLE (I2).

    "Ledger present but broken" is not "no unsettled proceeds": the settled
    balance itself is unavailable, so the plan holds with
    ``settled_cash_unavailable`` for every failure shape -- no query method, a
    raising query, and a non-finite or negative answer.
    """

    class _Raising:
        def unsettled_proceeds(self, *, as_of):
            raise RuntimeError("ledger unreadable")

    class _NaN:
        def unsettled_proceeds(self, *, as_of):
            return float("nan")

    class _Negative:
        def unsettled_proceeds(self, *, as_of):
            return -1.0

    for broken in (object(), _Raising(), _NaN(), _Negative()):
        plan = sweep(accounting_ledger=broken)
        assert plan.action == "hold", broken
        assert plan.reasons[0] == "settled_cash_unavailable", broken
        assert plan.notional == 0.0
        assert plan.limit_price is None


def test_settlement_uses_new_york_trade_date_not_utc(tmp_path) -> None:
    """A 00:30 UTC fill is still the PREVIOUS NY trading day (T+1 must see it)."""
    ledger = make_ledger(tmp_path, opening="1000")
    ledger.ingest_activities(
        [
            fill("b", qty="1", price="100", at="2026-01-06T15:00:00Z"),
            # 2026-01-07 00:30 UTC == 2026-01-06 19:30 ET: trade date Jan 6.
            fill("s", side="sell", qty="1", price="110", at="2026-01-07T00:30:00Z"),
        ]
    )
    # It is STILL Jan 6 in New York, so the Jan 7 settlement day has not begun.
    assert ledger.unsettled_proceeds(
        as_of=datetime(2026, 1, 7, 0, 35, tzinfo=timezone.utc)
    ) == Decimal("110")
    # 09:00 ET on the settlement day: proceeds are spendable.
    assert ledger.unsettled_proceeds(
        as_of=datetime(2026, 1, 7, 14, 0, tzinfo=timezone.utc)
    ) == Decimal("0")

    # A Friday-evening ET sale crosses into Saturday UTC but settles Monday.
    ledger.ingest_activities(
        [fill("s2", side="sell", qty="1", price="110", at="2026-01-10T00:30:00Z")]
    )
    assert ledger.unsettled_proceeds(
        as_of=datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
    ) == Decimal("110")
    assert ledger.unsettled_proceeds(
        as_of=datetime(2026, 1, 12, 15, 0, tzinfo=timezone.utc)
    ) == Decimal("0")
    ledger.close()


# ---------------------------------------------------------------------------
# 3. Market hours / timezone / DST / exchange calendar
# ---------------------------------------------------------------------------


def test_no_sweep_outside_market_hours() -> None:
    saturday = datetime(2026, 1, 10, 17, 0, tzinfo=timezone.utc)  # 12:00 ET
    assert sweep(market_open=None, now=saturday).reasons == ("outside_market_hours",)

    # Broker says closed even if the local calendar would say open.
    assert sweep(market_open=False).reasons == ("outside_market_hours",)

    # Pre-open and at-the-close are both outside the regular session.
    pre_open = datetime(2026, 1, 5, 14, 29, tzinfo=timezone.utc)  # 09:29 ET
    at_open = datetime(2026, 1, 5, 14, 30, tzinfo=timezone.utc)  # 09:30 ET
    at_close = datetime(2026, 1, 5, 21, 0, tzinfo=timezone.utc)  # 16:00 ET
    assert sweep(market_open=None, now=pre_open).reasons == ("outside_market_hours",)
    assert sweep(market_open=None, now=at_open).action == "buy"
    assert sweep(market_open=None, now=at_close).reasons == ("outside_market_hours",)

    # Good Friday (2026-04-03) is a full NYSE closure even on a weekday.
    good_friday = datetime(2026, 4, 3, 15, 0, tzinfo=timezone.utc)
    assert sweep(market_open=None, now=good_friday).reasons == ("outside_market_hours",)

    # Day after Thanksgiving 2026-11-27 is a scheduled 13:00 ET early close.
    before_early_close = datetime(2026, 11, 27, 17, 59, tzinfo=timezone.utc)
    at_early_close = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
    assert sweep(market_open=None, now=before_early_close).action == "buy"
    assert (
        sweep(market_open=None, now=at_early_close).reasons
        == ("outside_market_hours",)
    )


def test_july_2_2026_is_a_13_00_et_early_close_when_july_4_falls_on_saturday() -> None:
    """July 4 2026 is a Saturday, so July 3 is the observed full holiday.

    The pre-holiday 13:00 ET early close therefore moves to Thursday July 2.
    At 14:00 ET (18:00 UTC) the exchange is CLOSED; at 12:30 ET (16:30 UTC) it
    is still OPEN. Treating July 2 as a regular 16:00 session would price orders
    after the real close (SPEC-W2-05 I5).
    """
    assert date(2026, 7, 4).weekday() == 5  # Saturday
    assert is_trading_day(date(2026, 7, 3)) is False  # observed holiday

    # 14:00 ET == 18:00 UTC on 2026-07-02 (EDT, UTC-4).
    after_early_close = datetime(2026, 7, 2, 18, 0, tzinfo=timezone.utc)
    assert is_equity_market_open(after_early_close) is False

    # 12:30 ET == 16:30 UTC.
    before_early_close = datetime(2026, 7, 2, 16, 30, tzinfo=timezone.utc)
    assert is_equity_market_open(before_early_close) is True

    open_time, close_time = market_session(date(2026, 7, 2))  # type: ignore[misc]
    assert (open_time.hour, close_time.hour) == (9, 13)

    # ``plan_sweep`` holds after the early close and rotates before it.
    closed_plan = plan_sweep(
        settled_cash=1_000.0,
        equity=EQUITY,
        now=after_early_close,
        sgov_price=100.0,
        sgov_bid=99.99,
        sgov_ask=100.01,
        quote_age_seconds=0.0,
        quote_timestamp=after_early_close,
    )
    assert closed_plan.action == "hold"
    assert closed_plan.reasons == ("outside_market_hours",)

    reset_sweep_idempotency_state()
    open_plan = plan_sweep(
        settled_cash=1_000.0,
        equity=EQUITY,
        now=before_early_close,
        sgov_price=100.0,
        sgov_bid=99.99,
        sgov_ask=100.01,
        quote_age_seconds=0.0,
        quote_timestamp=before_early_close,
    )
    assert open_plan.action == "buy"


def test_market_hours_respect_dst_and_reject_naive_clock() -> None:
    # Winter (EST, UTC-5): 15:59 ET == 20:59 UTC is open; 16:00 ET closed.
    winter_late = datetime(2026, 3, 6, 20, 59, tzinfo=timezone.utc)
    winter_close = datetime(2026, 3, 6, 21, 0, tzinfo=timezone.utc)
    assert is_equity_market_open(winter_late) is True
    assert is_equity_market_open(winter_close) is False

    # Summer (EDT, UTC-4) after the 2026-03-08 DST switch: 09:30 ET == 13:30 UTC.
    summer_pre_open = datetime(2026, 3, 9, 13, 29, tzinfo=timezone.utc)
    summer_open = datetime(2026, 3, 9, 13, 30, tzinfo=timezone.utc)
    summer_late = datetime(2026, 3, 9, 19, 59, tzinfo=timezone.utc)
    summer_close = datetime(2026, 3, 9, 20, 0, tzinfo=timezone.utc)
    assert is_equity_market_open(summer_pre_open) is False
    assert is_equity_market_open(summer_open) is True
    assert is_equity_market_open(summer_late) is True
    assert is_equity_market_open(summer_close) is False

    # 19:59 UTC is 15:59 ET in summer but 14:59 ET in winter: both open, but the
    # same instant on the early-close day is outside -- no naive 16:00 math.
    assert is_equity_market_open(datetime(2026, 3, 2, 20, 59, tzinfo=timezone.utc))

    # A naive datetime is never guessed.
    with pytest.raises(ValueError, match="timezone-aware"):
        is_equity_market_open(datetime(2026, 1, 5, 15, 0))
    naive_plan = sweep(now=datetime(2026, 1, 5, 15, 0))
    assert naive_plan.action == "hold"
    assert naive_plan.reasons[0] == "invalid_timestamp"


def test_exchange_calendar_holidays_and_settlement_t_plus_one() -> None:
    assert is_trading_day(date(2026, 1, 5)) is True  # Monday
    assert is_trading_day(date(2026, 1, 10)) is False  # Saturday
    assert is_trading_day(date(2026, 1, 1)) is False  # New Year's Day
    assert is_trading_day(date(2026, 1, 19)) is False  # MLK
    assert is_trading_day(date(2026, 4, 3)) is False  # Good Friday
    assert is_trading_day(date(2026, 7, 3)) is False  # Independence Day observed
    assert is_trading_day(date(2026, 11, 26)) is False  # Thanksgiving
    assert is_trading_day(date(2026, 12, 25)) is False  # Christmas

    open_time, close_time = market_session(date(2026, 1, 5))  # type: ignore[misc]
    assert (open_time.hour, open_time.minute) == (9, 30)
    assert (close_time.hour, close_time.minute) == (16, 0)
    early_open, early_close = market_session(date(2026, 11, 27))  # type: ignore[misc]
    assert (early_open.hour, early_close.hour) == (9, 13)
    assert market_session(date(2026, 12, 25)) is None

    # T+1 counts TRADING days: Friday -> Monday, and across Good Friday.
    assert next_trading_day(date(2026, 1, 9)) == date(2026, 1, 12)
    assert next_trading_day(date(2026, 12, 24)) == date(2026, 12, 28)
    assert settlement_date(date(2026, 1, 9)) == date(2026, 1, 12)
    assert settlement_date(date(2026, 4, 2)) == date(2026, 4, 6)


# ---------------------------------------------------------------------------
# 4. Sell path
# ---------------------------------------------------------------------------


def test_sell_only_when_cash_short() -> None:
    plan = sweep(settled_cash=100.0, sgov_position_value=2_000.0)

    # Cash is 400 short of the 500 buffer -> sell 4 whole shares.
    assert plan.action == "sell"
    assert plan.quantity == 4
    assert plan.notional == 400.0
    assert "cash_short_below_buffer" in plan.reasons
    assert plan.limit_price is not None and plan.limit_price >= PRICE - 0.02

    # Plenty of cash: buy, never sell.
    assert sweep(settled_cash=10_000.0, sgov_position_value=2_000.0).action == "buy"

    # A shortfall below the minimum notional is churn: hold.
    tiny_shortfall = sweep(settled_cash=450.0, sgov_position_value=2_000.0)
    assert tiny_shortfall.action == "hold"
    assert tiny_shortfall.reasons[0] == "shortfall_below_min_notional"

    # Cash short but nothing to sell.
    no_position = sweep(settled_cash=100.0, sgov_position_value=0.0)
    assert no_position.action == "hold"
    assert no_position.reasons[0] == "no_position"


# ---------------------------------------------------------------------------
# 5. Idempotency (Invariant I4)
# ---------------------------------------------------------------------------


def test_idempotent_no_double_buy() -> None:
    first = sweep(settled_cash=1_000.0)
    assert first.action == "buy" and first.quantity == 5

    # While the first order is still open, its notional is reserved: no second
    # buy can commit the same cash twice in the same pass.
    while_open = sweep(
        settled_cash=1_000.0,
        open_order_notional=first.notional,
    )
    assert while_open.action == "hold"

    # After execution the account state moved (cash down, position up): the
    # plan holds instead of buying a second clip.
    after_execution = sweep(
        settled_cash=1_000.0 - first.notional,
        sgov_position_value=first.notional,
    )
    assert after_execution.action == "hold"
    assert after_execution.notional == 0.0

    # The same plan always yields the same deterministic client order id, so a
    # duplicate submission is rejected rather than becoming a second buy.
    intent_a = build_sweep_order_intent(first)
    intent_b = build_sweep_order_intent(first)
    assert intent_a.client_order_id == intent_b.client_order_id


# ---------------------------------------------------------------------------
# 6. Missing / halted / crossed quote (Invariant I5)
# ---------------------------------------------------------------------------


def test_missing_price_holds() -> None:
    for price in (None, 0.0, -100.0, float("nan"), float("inf")):
        plan = sweep(sgov_price=price)
        assert plan.action == "hold", price
        assert plan.reasons[0] == "missing_price", price
        assert plan.limit_price is None
        assert plan.notional == 0.0

    # No price and no book at all.
    no_quote = sweep(sgov_price=None, sgov_bid=None, sgov_ask=None)
    assert no_quote.action == "hold"
    assert no_quote.reasons[0] == "missing_price"


def test_price_without_a_book_holds() -> None:
    """A bare ``sgov_price`` is a PRICE, not an executable quote (I5).

    The retired planner wrapped it in a synthetic ``DEFAULT_SPREAD_BPS`` book,
    which turned a last-trade-only feed into a submittable LIMIT order.
    """
    plan = sweep(sgov_price=PRICE, sgov_bid=None, sgov_ask=None)

    assert plan.action == "hold"
    assert plan.reasons == ("missing_quote",)
    assert plan.limit_price is None
    assert plan.notional == 0.0


def test_undated_quote_holds() -> None:
    """Freshness is evidence: a quote with no age is treated as stale."""
    plan = sweep(quote_age_seconds=None)

    assert plan.action == "hold"
    assert plan.reasons == ("stale_quote",)
    assert plan.limit_price is None


def test_stale_quote_holds() -> None:
    plan = sweep(quote_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS) + 1.0)

    assert plan.action == "hold"
    assert plan.reasons == ("stale_quote",)
    assert plan.limit_price is None


def test_quote_at_the_staleness_limit_is_still_fresh() -> None:
    plan = sweep(quote_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS))

    assert plan.action == "buy"


def test_quote_timestamp_is_the_freshness_evidence() -> None:
    stale = sweep(
        quote_age_seconds=None,
        quote_timestamp=NOW_OPEN
        - timedelta(seconds=config.MAX_DATA_STALENESS_SECONDS + 5),
    )
    assert stale.action == "hold"
    assert stale.reasons == ("stale_quote",)

    fresh = sweep(
        quote_age_seconds=None,
        quote_timestamp=NOW_OPEN - timedelta(seconds=5),
    )
    assert fresh.action == "buy"

    # SPEC-W2-04 I3: a stamp in the FUTURE is not "0s old" -- it is an
    # unprovable quote, so it fails closed exactly like a stale one. Clamping
    # the negative age made a forged/future stamp look like the freshest book.
    skewed = sweep(
        quote_age_seconds=None,
        quote_timestamp=NOW_OPEN + timedelta(seconds=30),
    )
    assert skewed.action == "hold"
    assert skewed.reasons == ("stale_quote",)

    # 0A-4a: no sub-second forgiveness either. A stamp half a second ahead of
    # the decision clock is still unprovable, not "0s old".
    barely_future = sweep(
        quote_age_seconds=None,
        quote_timestamp=NOW_OPEN + timedelta(milliseconds=500),
    )
    assert barely_future.action == "hold"
    assert barely_future.reasons == ("stale_quote",)

    # The LARGER of the two ages wins: a fresh age field cannot mask an old
    # timestamp, and vice versa.
    masked = sweep(
        quote_age_seconds=0.0,
        quote_timestamp=NOW_OPEN
        - timedelta(seconds=config.MAX_DATA_STALENESS_SECONDS + 5),
    )
    assert masked.action == "hold"
    assert masked.reasons == ("stale_quote",)

    naive = sweep(quote_age_seconds=None, quote_timestamp=datetime(2026, 1, 5, 15, 0))
    assert naive.action == "hold"
    assert naive.reasons == ("stale_quote",)

    # 0A-5 / I3: BOTH legs are evaluated, and either one being unprovable vetoes
    # the pair. A negative (future-dated / forged) stated age can never be
    # rescued by a fresh timestamp -- ``max(-30, 5)`` used to say "5s old".
    negative_age = sweep(
        quote_age_seconds=-30.0,
        quote_timestamp=NOW_OPEN - timedelta(seconds=5),
    )
    assert negative_age.action == "hold"
    assert negative_age.reasons == ("stale_quote",)

    # ... and the reverse: a flattering 0.0 age cannot launder a future stamp.
    future_with_zero_age = sweep(
        quote_age_seconds=0.0,
        quote_timestamp=NOW_OPEN + timedelta(seconds=30),
    )
    assert future_with_zero_age.action == "hold"
    assert future_with_zero_age.reasons == ("stale_quote",)

    # Both legs fresh: the WORST of the two still wins, and the plan rotates.
    # (Reset the planner's identical-plan signature: this deliberately re-plans
    # the SAME snapshot + book as ``fresh`` above to isolate freshness logic.)
    reset_sweep_idempotency_state()
    both_fresh = sweep(
        quote_age_seconds=1.0,
        quote_timestamp=NOW_OPEN - timedelta(seconds=5),
    )
    assert both_fresh.action == "buy"


def test_halted_and_crossed_quotes_hold() -> None:
    # Halted / zeroed book.
    halted = sweep(sgov_price=None, sgov_bid=0.0, sgov_ask=0.0)
    assert halted.action == "hold"
    assert halted.reasons[0] == "missing_price"

    # Crossed book: ask < bid.
    crossed = sweep(sgov_price=PRICE, sgov_bid=100.02, sgov_ask=100.00)
    assert crossed.action == "hold"
    assert crossed.reasons[0] == "invalid_quote"
    assert crossed.limit_price is None

    # Half a book cannot shape a limit safely (the helper fills both legs).
    half = sweep(sgov_price=PRICE, sgov_bid=99.99, sgov_ask=None)
    assert half.action == "hold"
    assert half.reasons[0] == "invalid_quote"

    # A reference price outside the quoted book is inconsistent data.
    outside = sweep(sgov_price=101.0, sgov_bid=99.99, sgov_ask=100.01)
    assert outside.action == "hold"
    assert outside.reasons[0] == "invalid_quote"


def test_wide_or_broken_book_is_not_a_usable_quote() -> None:
    # A 2,000 bps spread is a halt/stale feed, not a sweepable quote.
    wide = sweep(sgov_price=100.0, sgov_bid=90.0, sgov_ask=110.0)
    assert wide.action == "hold"
    assert wide.reasons[0] == "spread_above_max"

    # A sane but not-tight book is fine, and the buy is sized against the
    # LIMIT it would actually pay -- not the lower reference price -- so the
    # order can never commit more cash than the budget allows (I1). A 4 bps
    # book costs 4 (spread) + 4 (slippage floor, both ways) + 5 (safety margin)
    # = 13 bps all-in: REPORTED on the plan (SPEC-W2-05 I6), never gated by a
    # fabricated alpha claim.
    modest = sweep(
        settled_cash=1_599.0,
        sgov_price=99.98,
        sgov_bid=99.98,
        sgov_ask=100.02,
    )
    assert modest.action == "buy"
    budget = 1_599.0 - 500.0  # 1,099
    assert modest.quantity == 10  # floor(1099 / 99.98), not floor(1099 / 99.90)
    assert modest.limit_price == 99.98
    assert modest.quantity * modest.limit_price <= budget + 1e-9
    assert modest.notional <= budget + 1e-9


def test_sweep_never_fabricates_an_expected_return() -> None:
    """SPEC-W2-05: carry != alpha, so the planner claims NO ``expected_return``.

    The retired ``SWEEP_EXPECTED_RETURN`` / ``SWEEP_HORIZON_DAYS`` pair made an
    idle-cash treasury rotation pretend to be a one-day alpha trade and priced
    it through ``evaluate_net_edge``. Both knobs are gone, ``src.treasury_sweep``
    no longer imports (or bounds) the net-edge verdict, and ``plan_sweep``
    therefore cannot invent a return: sizing follows the SPEC-W2-05 formulas.
    """
    assert not hasattr(config, "SWEEP_EXPECTED_RETURN")
    assert not hasattr(config, "SWEEP_HORIZON_DAYS")
    assert not hasattr(treasury_sweep, "evaluate_net_edge")
    assert not hasattr(treasury_sweep, "_sweep_horizon_days")

    plan = sweep(settled_cash=1_599.0)
    assert plan.action == "buy"
    # SPEC-W2-05 formula: 1599 - max(100, 5% * 10_000 = 500) = 1099 investable.
    assert plan.quantity == 10
    assert plan.reasons == ("cash_above_buffer", "within_position_cap")
    assert "net_edge_failed" not in plan.reasons


def test_sweep_plan_reports_the_shared_cost_decomposition() -> None:
    """I6: the plan publishes the shared SPEC-W2-04 cost model's numbers."""
    plan = sweep(
        settled_cash=1_599.0,
        sgov_price=100.0,
        sgov_bid=99.98,
        sgov_ask=100.02,
        quote_age_seconds=0.0,
    )
    assert plan.action == "buy"
    shape = shape_limit_prices_and_costs(
        bid=99.98,
        ask=100.02,
        reference_price=100.0,
        atr_bps=None,
        symbol="SGOV",
        costs=SymbolCostModel(),
        urgency=0.0,
    )
    assert plan.half_spread_bps == pytest.approx(shape.half_spread_bps)
    assert plan.commission_bps_round_trip == pytest.approx(
        shape.commission_bps_round_trip
    )
    assert plan.slippage_bps_round_trip == pytest.approx(
        shape.slippage_bps_round_trip
    )
    assert plan.safety_margin_bps == pytest.approx(shape.safety_margin_bps)
    assert plan.all_in_cost_bps == pytest.approx(shape.all_in_cost_bps)

    # The decomposition is the SHARED formula, not a treasury-specific guess:
    # 4 bps spread + 2 x 2 bps slippage floor + 5 bps safety margin = 13 bps.
    assert plan.half_spread_bps == pytest.approx(2.0)
    assert plan.slippage_bps_round_trip == pytest.approx(4.0)
    assert plan.safety_margin_bps == pytest.approx(5.0)
    assert plan.all_in_cost_bps == pytest.approx(13.0)

    # Both shaped limits are on the plan; the BUY is the PASSIVE one, inside
    # the spread (a buy limit never crosses the ask).
    assert plan.buy_limit_price == pytest.approx(99.98)
    assert plan.sell_limit_price is not None
    assert plan.sell_limit_price >= 99.98
    assert plan.limit_price == plan.buy_limit_price
    assert plan.to_dict()["all_in_cost_bps"] == pytest.approx(13.0)

    # Nothing on the audit record implies alpha: no return / hurdle fields.
    payload = plan.to_dict()
    assert "expected_return_bps" not in payload
    assert "net_edge_bps" not in payload


def test_a_wide_book_is_priced_not_gated_by_a_fake_carry() -> None:
    """The only quote-quality gate is the global spread cap; cost is REPORTED.

    A treasury rotation earns the front-end yield, not an alpha edge, so it has
    no ``expected_return`` to clear a hurdle with (I6 asks for a limit at/near
    the quote, not a net-edge pass). The DEFAULT ``MAX_SPREAD_BPS`` (25 bps)
    still refuses a 60 bps book before any sizing. With that cap widened for
    this test the rotation proceeds and the plan exposes the 69 bps all-in cost
    (60 spread + 4 slippage floor + 5 safety), so the expense is visible rather
    than hidden behind a fabricated carry gate.
    """
    gated = sweep(
        settled_cash=1_599.0, sgov_price=99.70, sgov_bid=99.70, sgov_ask=100.30
    )
    assert gated.action == "hold"
    assert gated.reasons[0] == "spread_above_max"
    assert gated.all_in_cost_bps is None

    widened = sweep(
        settled_cash=1_599.0,
        sgov_price=99.70,
        sgov_bid=99.70,
        sgov_ask=100.30,
        config=SimpleNamespace(MAX_SPREAD_BPS=200.0),
    )
    assert widened.action == "buy"
    assert widened.all_in_cost_bps is not None
    assert widened.all_in_cost_bps == pytest.approx(69.0)
    assert "net_edge_failed" not in widened.reasons
    assert widened.limit_price is not None
    assert widened.limit_price < 100.30  # never crossing the ask


def test_a_malformed_quote_timestamp_is_not_laundered_by_a_zero_age() -> None:
    """0A-6 / I3: a present-but-unparseable stamp fails closed even at 0s.

    ``quote_age_seconds=0.0`` used to be read on its own, so an ``"invalid"``
    (or naive-datetime) timestamp was ignored and the freshest possible book
    was assumed. A stated stamp that cannot be proven is UNPROVABLE evidence:
    the plan holds with ``stale_quote`` and submits nothing.
    """
    for bad in ("invalid", datetime(2026, 1, 5, 15, 0)):
        plan = sweep(quote_age_seconds=0.0, quote_timestamp=bad)
        assert plan.action == "hold", bad
        assert plan.reasons == ("stale_quote",), bad
        assert plan.limit_price is None


def test_a_missing_quote_holds_without_inventing_an_edge_verdict() -> None:
    """A quote refusal is a HOLD with a reason, not a padded edge breakdown."""
    plan = sweep(sgov_price=PRICE, sgov_bid=None, sgov_ask=None)

    assert plan.action == "hold"
    assert plan.reasons == ("missing_quote",)
    assert plan.limit_price is None
    assert plan.all_in_cost_bps is None


def test_sweep_holds_when_the_safety_envelope_config_is_broken() -> None:
    """A non-positive minimum notional is a broken config, not a reachable bar."""
    broken = sweep(config=SimpleNamespace(SWEEP_MIN_NOTIONAL=0.0))
    assert broken.action == "hold"
    assert broken.reasons[0] == "invalid_sweep_config"


def test_negative_cash_is_reported_not_swept() -> None:
    plan = sweep(settled_cash=-25.0, sgov_position_value=500.0)

    assert plan.action == "hold"
    assert plan.reasons == ("negative_cash",)
    assert plan.notional == 0.0
    assert plan.limit_price is None


def test_disabled_sweep_holds() -> None:
    plan = sweep(config=SimpleNamespace(SWEEP_ENABLED=False))
    assert plan.action == "hold"
    assert plan.reasons[0] == "sweep_disabled"


def test_leveraged_allocation_config_is_refused() -> None:
    plan = sweep(config=SimpleNamespace(SWEEP_MAX_ALLOCATION_PCT=1.5))
    assert plan.action == "hold"
    assert plan.reasons[0] == "invalid_sweep_config"


# ---------------------------------------------------------------------------
# 7. Carry vs trading PnL (Invariant I3)
# ---------------------------------------------------------------------------


def test_carry_reported_separately(tmp_path) -> None:
    ledger = make_ledger(tmp_path, opening="1000")
    ledger.ingest_activities(
        [
            fill("sgov-buy", symbol="SGOV", qty="5", price="100", at="2026-01-05T15:00:00Z"),
            fill(
                "sgov-sell",
                symbol="SGOV",
                side="sell",
                qty="5",
                price="101",
                at="2026-01-06T15:00:00Z",
            ),
            activity(
                "sgov-div",
                "DIV",
                symbol="SGOV",
                amount="2.5",
                transaction_time="2026-01-07T15:00:00Z",
            ),
            fill("aapl-buy", symbol="AAPL", qty="1", price="10", at="2026-01-08T15:00:00Z"),
            fill(
                "aapl-sell",
                symbol="AAPL",
                side="sell",
                qty="1",
                price="20",
                at="2026-01-09T15:00:00Z",
            ),
        ]
    )

    balances = ledger.balances()
    # SGOV: +5 realized, +2.50 dividend = 7.50 carry. AAPL: +10 trading.
    assert balances["carry_pnl"] == Decimal("7.5")
    assert balances["trading_pnl"] == Decimal("10")
    assert balances["total_pnl"] == Decimal("17.5")
    assert balances["trading_pnl"] == balances["total_pnl"] - balances["carry_pnl"]
    assert ledger.carry_pnl() == Decimal("7.5")
    assert ledger.trading_pnl() == Decimal("10")

    evidence = ledger.trading_evidence()
    assert evidence.realized_pnl == Decimal("10")  # carry EXCLUDED
    assert evidence.trading_pnl == Decimal("10")
    assert evidence.carry_pnl == Decimal("7.5")
    assert evidence.total_pnl == Decimal("17.5")
    assert evidence.fill_count == 2  # AAPL only
    assert evidence.carry_fill_count == 2  # SGOV buy + sell
    assert evidence.realized_pnl == evidence.total_pnl - evidence.carry_pnl

    rows = ledger.carry_ledger()
    assert {row["kind"] for row in rows} == {"realized", "dividend"}
    assert all(row["source"] == "sgov_sweep" for row in rows)
    row_total = sum(
        row["dividends"] + row["interest"] + row["realized_carry"] for row in rows
    )
    assert row_total == balances["carry_pnl"]

    split = compute_carry_vs_trading_pnl(
        total_pnl=float(balances["total_pnl"]),
        carry_pnl=float(balances["carry_pnl"]),
    )
    assert split.carry_pnl == 7.5
    assert split.trading_pnl == 10.0
    ledger.close()

    # A ledger holding ONLY sweep activity can never satisfy a promotion gate:
    # carry is not a trading fill and not trading PnL.
    sweep_only = make_ledger(tmp_path, opening="1000", name="sweep_only.db")
    sweep_only.ingest_activities(
        [
            fill("b", symbol="SGOV", qty="5", price="100", at="2026-01-05T15:00:00Z"),
            fill(
                "s",
                symbol="SGOV",
                side="sell",
                qty="5",
                price="101",
                at="2026-01-06T15:00:00Z",
            ),
            activity(
                "d",
                "DIV",
                symbol="SGOV",
                amount="2.5",
                transaction_time="2026-01-07T15:00:00Z",
            ),
        ]
    )
    only = sweep_only.trading_evidence(min_trades=1)
    assert only.fill_count == 0
    assert only.carry_fill_count == 2
    assert only.realized_pnl == Decimal("0")
    assert only.carry_pnl == Decimal("7.5")
    assert "no_fills" in only.reconciliation_gaps
    sweep_only.close()


def test_carry_ledger_helper_keeps_carry_out_of_trading() -> None:
    carry = CarryLedger()
    carry.record_dividend(as_of=date(2026, 1, 7), amount=2.5)
    carry.record_interest(as_of=date(2026, 1, 8), amount=0.25)
    carry.record_realized(
        as_of=date(2026, 1, 6), qty=5, price=101, realized=5.0
    )

    assert carry.dividends == 2.5
    assert carry.interest == 0.25
    assert carry.realized_carry == 5.0
    assert carry.carry_pnl == 7.75
    assert carry.to_dict()[0]["source"] == "sgov_sweep"

    split = compute_carry_vs_trading_pnl(total_pnl=20.0, ledger=carry)
    assert split.carry_pnl == 7.75
    assert split.trading_pnl == 12.25
    assert split.total_pnl == split.trading_pnl + split.carry_pnl

    derived = compute_carry_vs_trading_pnl(
        total_pnl=20.0, dividends=2.5, interest=0.25, realized_carry=5.0
    )
    assert derived == split


def test_dividend_and_split_activity_do_not_create_fake_carry(tmp_path) -> None:
    ledger = make_ledger(tmp_path, opening="1000")
    ledger.ingest_activities(
        [
            activity(
                "div",
                "DIV",
                symbol="SGOV",
                amount="3",
                transaction_time="2026-01-07T15:00:00Z",
            ),
            activity(
                "split",
                "SPLIT",
                symbol="SGOV",
                qty="2",
                transaction_time="2026-01-08T15:00:00Z",
            ),
        ]
    )

    balances = ledger.balances()
    # The dividend is a real cash inflow and therefore real carry. A split is a
    # corporate action (no cash): it must not invent carry PnL.
    assert balances["cash"] == Decimal("1003")
    assert balances["cash"] - balances["opening_cash"] == balances["total_pnl"]
    assert balances["dividends"] == Decimal("3")
    assert balances["carry_pnl"] == Decimal("3")
    assert balances["trading_pnl"] == Decimal("0")
    assert balances["total_pnl"] == Decimal("3")
    assert [row["kind"] for row in ledger.carry_ledger()] == ["dividend"]
    assert ledger.unreconciled_activities()[0]["activity_type"] == "SPLIT"

    # Idempotent re-ingestion of the dividend cannot double-count carry.
    result = ledger.ingest_activities(
        [
            activity(
                "div",
                "DIV",
                symbol="SGOV",
                amount="3",
                transaction_time="2026-01-07T15:00:00Z",
            )
        ]
    )
    assert result.duplicates == 1
    assert ledger.carry_pnl() == Decimal("3")
    ledger.close()


# ---------------------------------------------------------------------------
# 8. Limit-order-only (Invariant I6)
# ---------------------------------------------------------------------------


def test_sweep_orders_are_limit_only() -> None:
    buy = sweep()
    assert buy.order_style == "limit"
    buy_intent = build_sweep_order_intent(buy)
    assert buy_intent.order_style == "limit"
    assert buy_intent.side == "buy"
    assert buy_intent.source == "sgov_sweep"
    assert buy_intent.quantity == 5
    assert buy_intent.limit_price == buy.limit_price
    assert buy_intent.reduce_only is False
    assert buy_intent.all_in_cost_bps is not None and buy_intent.all_in_cost_bps > 0
    assert buy_intent.decision_time == NOW_OPEN
    assert buy_intent.reason.startswith("sgov_sweep:")

    sell = sweep(settled_cash=100.0, sgov_position_value=2_000.0)
    assert sell.order_style == "limit"
    sell_intent = build_sweep_order_intent(sell)
    assert sell_intent.side == "sell"
    assert sell_intent.order_style == "limit"
    assert sell_intent.reduce_only is True

    # Only a bounded TIF is accepted; a sweep must never rest indefinitely by
    # accident (and an unknown value is refused, never guessed).
    with pytest.raises(ValueError, match="time_in_force"):
        build_sweep_order_intent(buy, time_in_force="ioc")

    # A hold plan has no order to build.
    with pytest.raises(ValueError, match="no order"):
        build_sweep_order_intent(sweep(settled_cash=100.0))

    # A market-order plan cannot even be constructed.
    with pytest.raises(ValueError, match="limit-only"):
        SweepPlan(
            action="buy",
            quantity=1,
            notional=100.0,
            limit_price=100.0,
            order_style="market",  # type: ignore[arg-type]
        )

    # Limit prices stay inside/at the live book.
    quoted_buy = sweep(sgov_price=100.0, sgov_bid=99.99, sgov_ask=100.01)
    assert quoted_buy.limit_price is not None
    assert quoted_buy.limit_price <= 100.01
    quoted_sell = sweep(
        settled_cash=100.0,
        sgov_position_value=2_000.0,
        sgov_price=100.0,
        sgov_bid=99.99,
        sgov_ask=100.01,
    )
    assert quoted_sell.limit_price is not None
    assert quoted_sell.limit_price >= 99.99


# ---------------------------------------------------------------------------
# 9. Post-entry-pass orchestration (SPEC-W2-05: sweep AFTER entries, reserve)
# ---------------------------------------------------------------------------

# Monday 2026-06-01 14:00 UTC == 10:00 America/New_York (regular session).
SWEEP_SESSION_NOW = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)


def _fresh_equity_record(at: datetime) -> PointInTimeRecord:
    """A fresh equity PIT bar for the run_once wiring tests.

    SPEC-W7-01 reviewer B1: only EQUITY bars age the entry gate now. These tests
    used to warm the allocation instead; an allocation is no longer a
    substitute for a market-data bar, so the store must carry one.
    """
    return PointInTimeRecord(
        event_time=at,
        available_at=at,
        source="alpaca",
        entity_id="AAA",
        field="close",
        value=100.0,
        revision_id=f"alpaca:AAA:{at.isoformat()}",
    )


class _SweepBroker(_TelemetryBroker):
    """Telemetry-capable broker double + settlement and timestamped-quote APIs."""

    def __init__(
        self,
        *,
        settled_cash: float = 800.0,
        sgov_price: float = 100.0,
        quote_at: datetime | None = None,
    ) -> None:
        super().__init__()
        self.settled_cash = settled_cash
        self.sgov_price = sgov_price
        self.quote_at = quote_at or SWEEP_SESSION_NOW

    def get_withdrawable_cash(self):
        return self.settled_cash

    def get_quote(self, symbol):
        if str(symbol).upper() != config.SWEEP_SYMBOL:
            return None
        half = self.sgov_price * 0.9999
        return {
            "bid": round(half, 4),
            "ask": round(self.sgov_price * 1.0001, 4),
            "timestamp": self.quote_at,
        }


def test_post_entry_adapter_holds_without_settled_cash_or_quote() -> None:
    """Fail-safe: existing broker doubles (no settled-cash/quote API) no-op."""
    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    # No get_withdrawable_cash -> hold, never a fallback to broker.get_cash
    # (which can include unsettled T+1 proceeds, I2).
    no_cash = execute_sweep_after_entries(
        broker=SimpleNamespace(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert no_cash.plan.action == "hold"
    assert no_cash.plan.reasons == ("settled_cash_unavailable",)
    assert no_cash.intent is None and no_cash.submitted is False
    assert submitted == []

    class _CashOnlyBroker:
        def get_withdrawable_cash(self):
            return 1_000.0

    # Settled cash exists but no SGOV quote -> hold (I5), never a market order.
    no_quote = execute_sweep_after_entries(
        broker=_CashOnlyBroker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert no_quote.plan.action == "hold"
    assert no_quote.plan.reasons == ("missing_quote",)
    assert no_quote.intent is None and no_quote.submitted is False
    assert submitted == []


def test_post_entry_adapter_never_uses_raw_cash_or_a_last_trade() -> None:
    """SPEC-W2-05: raw cash and last-trade-only quotes both HOLD.

    * A broker that exposes only ``get_cash`` (no withdrawable balance and no
      accounting ledger) cannot prove settlement -> ``settled_cash_unavailable``,
      even though the raw balance is positive.
    * A broker that exposes only ``get_last_price`` (an undated last trade) has
      no bid/ask -> ``missing_quote``; the adapter must not submit the
      ``BUY 5 SGOV @ 99.98`` order the reviewer's probe produced.
    * A quote with a real book but an OLD timestamp -> ``stale_quote``.
    """
    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    class _RawCashOnlyBroker:
        def get_cash(self):
            return 1_000.0

        def get_last_price(self, symbol):
            return PRICE

    raw_cash = execute_sweep_after_entries(
        broker=_RawCashOnlyBroker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert raw_cash.plan.action == "hold"
    assert raw_cash.plan.reasons == ("settled_cash_unavailable",)
    assert raw_cash.intent is None and raw_cash.submitted is False

    class _LastTradeOnlyBroker:
        def get_withdrawable_cash(self):
            return 1_000.0

        def get_last_price(self, symbol):
            return PRICE

    last_trade = execute_sweep_after_entries(
        broker=_LastTradeOnlyBroker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert last_trade.plan.action == "hold"
    assert last_trade.plan.reasons == ("missing_quote",)
    assert last_trade.intent is None and last_trade.submitted is False

    class _StaleQuoteBroker:
        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {
                "bid": 99.99,
                "ask": 100.01,
                "timestamp": NOW_OPEN
                - timedelta(seconds=config.MAX_DATA_STALENESS_SECONDS + 30),
            }

    stale = execute_sweep_after_entries(
        broker=_StaleQuoteBroker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert stale.plan.action == "hold"
    assert stale.plan.reasons == ("stale_quote",)
    assert stale.intent is None and stale.submitted is False

    class _UndatedQuoteBroker:
        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01}

    undated = execute_sweep_after_entries(
        broker=_UndatedQuoteBroker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert undated.plan.action == "hold"
    assert undated.plan.reasons == ("stale_quote",)

    assert submitted == []  # nothing was ever submitted


def test_post_entry_adapter_accepts_an_accounting_ledger_as_settlement_proof() -> None:
    """``cash - unsettled_proceeds`` from the books is a valid settled source."""
    submitted: list[object] = []

    class _Ledger:
        def settled_cash(self, *, as_of):
            assert as_of == NOW_OPEN
            return 1_000.0

    class _Broker:
        accounting_ledger = _Ledger()

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    execution = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=EQUITY,
        positions=[],
        market_open=True,
    )

    assert execution.plan.action == "buy"
    assert execution.plan.settled_cash == 1_000.0
    assert execution.submitted is True
    assert len(submitted) == 1


def test_post_entry_adapter_values_positions_and_fails_closed_when_unvaluable() -> None:
    """A held SGOV position counts against the cap; an unvaluable one holds."""
    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    class _Broker:
        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    class _Position:
        def __init__(self, **fields):
            self.__dict__.update(fields)

    held = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        # A broker mark of zero on a real quantity is not a free position: the
        # 5 x 100 fallback still consumes 500 of the 80% allocation cap.
        positions=[_Position(symbol="SGOV", qty=5, market_value=0.0, avg_entry_price=PRICE)],
        market_open=True,
    )
    assert held.plan.action == "buy"
    assert held.plan.quantity == 5  # 1000 cash - 500 buffer = 500 investable
    assert held.submitted is True and len(submitted) == 1

    # A row with NEITHER a share count NOR a mark is unvaluable. Its entry price
    # is a cost basis, not a mark, so it can never stand in for one.
    unvaluable = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[_Position(symbol="SGOV", avg_entry_price=PRICE)],
        market_open=True,
    )
    assert unvaluable.plan.action == "hold"
    assert unvaluable.plan.reasons == ("position_value_unavailable",)
    assert unvaluable.intent is None and unvaluable.submitted is False
    assert len(submitted) == 1  # no extra order


def test_post_entry_adapter_requires_an_explicit_age_for_caller_supplied_quotes() -> (
    None
):
    """F4 / I3: a caller-supplied book carries NO implicit age.

    ``sgov_bid`` / ``sgov_ask`` supplied by the caller used to be paired with a
    silent ``quote_age_seconds = 0.0`` default, so every forgotten argument
    looked like the freshest possible book. The age is now passed through
    EXACTLY as given: omitted, ``None``, negative and over-budget ages all hold
    with ``stale_quote`` and submit nothing; only a provably fresh age rotates.
    """
    submitted: list[object] = []
    broker_quote_calls: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    class _Broker:
        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):  # pragma: no cover - must NOT be reached
            broker_quote_calls.append(symbol)
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    def _adapter(**overrides):
        return execute_sweep_after_entries(
            broker=_Broker(),
            now=NOW_OPEN,
            submit=_submit,
            equity=EQUITY,
            positions=[],
            market_open=True,
            sgov_bid=99.99,
            sgov_ask=100.01,
            **overrides,
        )

    # (1) age omitted entirely -> UNKNOWN age, never 0.0.
    omitted = _adapter()
    assert omitted.plan.action == "hold"
    assert omitted.plan.reasons == ("stale_quote",)
    assert omitted.intent is None and omitted.submitted is False

    # (2) explicit ``None`` is the same unknown age.
    explicit_none = _adapter(sgov_quote_age_seconds=None)
    assert explicit_none.plan.action == "hold"
    assert explicit_none.plan.reasons == ("stale_quote",)
    assert explicit_none.intent is None and explicit_none.submitted is False

    # (3) a NEGATIVE age is a future-dated (or forged) book: unprovable.
    for negative in (-30.0, -0.5):
        future = _adapter(sgov_quote_age_seconds=negative)
        assert future.plan.action == "hold", negative
        assert future.plan.reasons == ("stale_quote",), negative
        assert future.intent is None and future.submitted is False

    # (4) an age beyond the staleness budget is stale, not fresh.
    stale = _adapter(
        sgov_quote_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS) + 1.0
    )
    assert stale.plan.action == "hold"
    assert stale.plan.reasons == ("stale_quote",)
    assert stale.intent is None and stale.submitted is False

    # Nothing above read the broker's own quote: the caller supplied the book.
    assert broker_quote_calls == []
    assert submitted == []

    # (5) a PROVABLY fresh age rotates the cash.
    fresh = _adapter(sgov_quote_age_seconds=5.0)
    assert fresh.plan.action == "buy"
    assert fresh.plan.reasons[0] == "cash_above_buffer"
    assert fresh.submitted is True
    assert len(submitted) == 1
    intent = submitted[0]
    assert intent.side == "buy"
    assert intent.quantity == fresh.plan.quantity
    assert intent.limit_price == fresh.plan.limit_price


def test_post_entry_adapter_sweeps_settled_cash_not_buying_power() -> None:
    """F5 / I2: buying power is not settled cash and never sizes a sweep."""
    submitted: list[object] = []

    class _Broker:
        """$1,000 cash, $600 unsettled sale proceeds, $1,000 buying power."""

        def get_withdrawable_cash(self):
            # The settled figure a correct broker reports for that account.
            return 400.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    execution = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=1_000.0,
        positions=[],
        market_open=True,
    )

    # equity 1,000 -> buffer max(100, 5%) = 100 -> 300 investable -> 3 shares.
    assert execution.plan.action == "buy"
    assert execution.plan.settled_cash == 400.0
    assert execution.plan.quantity == 3
    assert len(submitted) == 1
    assert submitted[0].notional <= 400.0 - 100.0 + 1e-9


def test_post_entry_adapter_uses_the_smaller_settlement_source() -> None:
    """F5: withdrawable AND ledger are consulted; the SMALLER settled wins."""
    submitted: list[object] = []

    class _Ledger:
        def settled_cash(self, *, as_of):
            assert as_of == NOW_OPEN
            return 400.0

        def unsettled_proceeds(self, *, as_of):
            return Decimal("600")

    class _Broker:
        accounting_ledger = _Ledger()

        def get_withdrawable_cash(self):
            return 1_000.0  # over-optimistic withdrawable figure

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    execution = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=1_000.0,
        positions=[],
        market_open=True,
    )

    # min(1,000 withdrawable, 400 ledger settled) = 400, and the ledger is NOT
    # subtracted a second time (which would have held at zero).
    assert execution.plan.action == "buy"
    assert execution.plan.settled_cash == 400.0
    assert execution.plan.quantity == 3


def test_post_entry_adapter_fails_closed_on_a_broken_settlement_source() -> None:
    """F5: a present-but-unusable settlement source can never be assumed fine."""

    class _GoodLedger:
        def settled_cash(self, *, as_of):
            return 1_000.0

    class _RaisingWithdrawable:
        accounting_ledger = _GoodLedger()

        def get_withdrawable_cash(self):
            raise RuntimeError("account endpoint down")

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    raising = execute_sweep_after_entries(
        broker=_RaisingWithdrawable(),
        now=NOW_OPEN,
        submit=lambda intent: "broker-id",
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert raising.plan.action == "hold"
    assert raising.plan.reasons == ("settled_cash_unavailable",)
    assert raising.intent is None and raising.submitted is False

    class _BrokenLedger:
        def settled_cash(self, *, as_of):
            raise RuntimeError("ledger unreadable")

    class _GoodWithdrawable:
        accounting_ledger = _BrokenLedger()

        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    broken = execute_sweep_after_entries(
        broker=_GoodWithdrawable(),
        now=NOW_OPEN,
        submit=lambda intent: "broker-id",
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert broken.plan.action == "hold"
    assert broken.plan.reasons == ("settled_cash_unavailable",)
    assert broken.intent is None and broken.submitted is False


def test_post_entry_adapter_nets_ledger_unsettled_against_supplied_cash() -> None:
    """F5 / I2: even an EXPLICIT balance is reduced by unsettled proceeds."""
    submitted: list[object] = []

    class _Ledger:
        def unsettled_proceeds(self, *, as_of):
            assert as_of == NOW_OPEN
            return Decimal("600")

    class _Broker:
        accounting_ledger = _Ledger()

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    raw_cash = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        settled_cash=1_000.0,  # caller-supplied RAW broker cash
        equity=1_000.0,
        positions=[],
        market_open=True,
    )
    assert raw_cash.plan.action == "buy"
    assert raw_cash.plan.unsettled_proceeds == 600.0
    assert raw_cash.plan.settled_cash == 400.0
    assert raw_cash.plan.quantity == 3
    assert len(submitted) == 1

    # With NEITHER ``get_withdrawable_cash`` NOR an ``AccountingLedger`` the
    # broker proves nothing about settlement, so a supplied balance is refused
    # outright: it may be raw cash holding unsettled T+1 proceeds (I2).
    class _NoLedgerBroker:
        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    plain = execute_sweep_after_entries(
        broker=_NoLedgerBroker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        settled_cash=1_000.0,
        equity=1_000.0,
        positions=[],
        market_open=True,
    )
    assert plain.plan.action == "hold"
    assert plain.plan.reasons == ("settled_cash_unavailable",)
    assert plain.plan.quantity == 0 and plain.plan.notional == 0.0
    assert plain.intent is None and plain.submitted is False
    assert len(submitted) == 1  # only the ledger-proven $400 buy above


def test_sweep_runs_after_entries_and_reserves_their_cash(tmp_path) -> None:
    """The dual engine sweeps AFTER the entry pass, with the entry reserved.

    Without the reserve the sweep would size against the full investable cash
    (7 shares); with this pass's entry reserved it may only buy 6, leaving the
    entry's dollars untouched -- and the entry reaches the broker FIRST.
    """
    assert is_equity_market_open(SWEEP_SESSION_NOW)

    matrix = AllocationMatrix(
        as_of=SWEEP_SESSION_NOW,
        rows={"AAA": _target("AAA", 0.1, as_of=SWEEP_SESSION_NOW)},
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )
    broker = _SweepBroker(settled_cash=800.0)
    broker.equity = 1_000.0
    broker.set_positions([])
    executor, _pm, _risk = _executor(
        tmp_path,
        broker,
        matrix,
        {"AAA": 100.0, config.SWEEP_SYMBOL: 100.0},
        # SPEC-W7-01 reviewer B1: a fresh EQUITY bar (not the allocation) is
        # what keeps the entry gate open for this pass.
        records=[_fresh_equity_record(SWEEP_SESSION_NOW)],
    )
    executor.refresh_allocation_if_due(now=SWEEP_SESSION_NOW)

    returned = executor.run_once(now=SWEEP_SESSION_NOW)

    symbols = [intent.symbol for intent, _cid in broker.submitted]
    assert symbols[0] == "AAA"
    assert symbols[-1] == config.SWEEP_SYMBOL
    assert [intent.symbol for intent in returned] == symbols
    entry_intent, _entry_cid = broker.submitted[0]
    sweep_intent, _sweep_cid = broker.submitted[-1]
    assert entry_intent.side == "buy" and entry_intent.quantity > 0
    assert sweep_intent.source == "sgov_sweep"
    assert sweep_intent.order_style == "limit"
    assert sweep_intent.symbol == config.SWEEP_SYMBOL

    plan = executor.last_sweep_plan
    assert plan is not None and plan.action == "buy"
    entry_notional = float(entry_intent.quantity) * float(entry_intent.limit_price)
    assert entry_notional > 0.0
    # The reserve is exactly this pass's risk-increasing order notional.
    assert plan.order_reserve == pytest.approx(entry_notional)
    # Explicitly show the reserve changed the sizing: an unreserved plan with
    # the same account state would buy at least one more share.
    unreserved = plan_sweep(
        settled_cash=plan.settled_cash,
        equity=1_000.0,
        market_open=True,
        now=SWEEP_SESSION_NOW,
        **quoted(),
    )
    assert unreserved.action == "buy"
    assert plan.quantity < unreserved.quantity
    # I1: the sweep never commits cash the entry still needs.
    sweep_cash = plan.quantity * float(plan.limit_price or 0.0)
    assert sweep_cash <= plan.settled_cash - plan.operating_buffer - plan.order_reserve + 1e-9
    assert sweep_cash + entry_notional <= plan.settled_cash - plan.operating_buffer + 1e-9
    # The treasury position is not routed back through the strategy universe
    # (that would sell it on the next pass and churn the sweep).
    assert config.SWEEP_SYMBOL not in executor.build_processing_universe(matrix)


def test_sweep_holds_instead_of_spending_a_tight_entry_reserve(tmp_path) -> None:
    """With cash only for the entry, the sweep holds -- the entry is not starved."""
    tight = tmp_path / "tight"
    tight.mkdir()
    matrix = AllocationMatrix(
        as_of=SWEEP_SESSION_NOW,
        rows={"AAA": _target("AAA", 0.1, as_of=SWEEP_SESSION_NOW)},
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )
    # 6 dollars above the 100 operating buffer: just enough for the ~5 dollar
    # entry, not enough for a 100 dollar SGOV share after reserving it.
    broker = _SweepBroker(settled_cash=106.0)
    broker.equity = 1_000.0
    broker.set_positions([])
    executor, _pm, _risk = _executor(
        tight,
        broker,
        matrix,
        {"AAA": 100.0, config.SWEEP_SYMBOL: 100.0},
        records=[_fresh_equity_record(SWEEP_SESSION_NOW)],
    )
    executor.refresh_allocation_if_due(now=SWEEP_SESSION_NOW)

    executor.run_once(now=SWEEP_SESSION_NOW)

    # The risk-increasing entry was submitted; the treasury sweep stood down.
    assert [intent.symbol for intent, _cid in broker.submitted] == ["AAA"]
    assert broker.submitted[0][0].side == "buy"
    plan = executor.last_sweep_plan
    assert plan is not None and plan.action == "hold"
    # Not enough left for one whole share after the entry is reserved.
    assert plan.reasons[0] in {"below_min_notional", "cash_below_buffer"}
    entry_intent, _ = broker.submitted[0]
    entry_notional = float(entry_intent.quantity) * float(entry_intent.limit_price)
    # The plan saw the entry's commitment and still could not justify one share.
    assert plan.order_reserve == pytest.approx(entry_notional)
    assert plan.settled_cash - plan.operating_buffer - plan.order_reserve < PRICE


def test_legacy_sweep_runs_after_entry_pass_with_the_entry_reserved(
    monkeypatch, tmp_path
) -> None:
    """The legacy loop also sweeps last, passing this pass's entry notional.

    SPEC-W2-05: the planner re-checks the XNYS session on EVERY day, and the
    legacy pass clock is real wall time (``PassContext.now`` defaults to
    ``datetime.now(UTC)``). This test is about the ENTRY RESERVE travelling into
    the sweep, not the session gate -- which has its own tests -- so the session
    check is pinned open and the suite does not fail after 16:00 ET.
    """
    monkeypatch.setattr(treasury_sweep, "is_equity_market_open", lambda as_of: True)
    captured: dict[str, object] = {}
    real_adapter = execution.execute_sweep_after_entries

    def _capture(**kwargs):
        captured.update(kwargs)
        return real_adapter(**kwargs)

    acknowledgements: list[tuple[str, str, float, float]] = []
    real_ack = execution._record_order_ack

    def _record_ack(broker, ticker, side, reference_price, qty):
        acknowledgements.append(
            (str(ticker).upper(), str(side), float(reference_price), float(qty))
        )
        return real_ack(broker, ticker, side, reference_price, qty)

    broker = _wire_loop(
        monkeypatch,
        tmp_path,
        sentiment={"AAPL": {"score": 8.0}},  # strong -> direct buy
        universe=_correlation_universe(),
        prob_up=config.BUY_THRESHOLD + 0.05,
    )
    # Give the stub broker the production settled-cash + quote API and record
    # the sweep order in the same list as the legacy entry orders.
    broker.settled_cash = 100_000.0
    broker.get_withdrawable_cash = lambda: broker.settled_cash
    # Stamped slightly BEFORE the pass clock: a future-dated book is refused
    # outright now (SPEC-W2-04 I3 / 0A-4a), so a double that stamped its own
    # read time would race the decision clock it is compared against.
    broker.get_quote = lambda symbol: {
        "bid": 99.99,
        "ask": 100.01,
        "timestamp": datetime.now(timezone.utc) - timedelta(seconds=2),
    }

    def _submit(intent, client_order_id):
        broker.orders.append((intent.symbol, intent.quantity, intent.side))
        return f"broker-{client_order_id}"

    broker.submit_order_intent = _submit
    monkeypatch.setattr(execution, "_record_order_ack", _record_ack)
    monkeypatch.setattr(execution, "execute_sweep_after_entries", _capture)

    with pytest.raises(_StopLoop):
        execution.run()

    # Entry pass first, treasury sweep last.
    assert [order[0] for order in broker.orders] == ["AAPL", config.SWEEP_SYMBOL]
    assert broker.orders[0][2] == "buy"
    assert broker.orders[-1][2] == "buy"
    # The sweep adapter was handed this pass's entry notional as the reserve.
    entry_ticker, entry_side, entry_price, entry_qty = acknowledgements[0]
    assert (entry_ticker, entry_side) == ("AAPL", "buy")
    # SPEC-W2-04 I2: the reserve is the FULL limit notional the entry may pay
    # (``qty * max(reference_price, limit_price)``), never only the
    # reference-price notional -- the difference is cash the sweep must not
    # spend on SGOV while a marketable limit is still working at the venue.
    reserved_entry = float(captured["open_order_notional"])
    assert reserved_entry > entry_price * entry_qty
    # ... and it is bounded by the quoted ask the limit was shaped from.
    assert reserved_entry <= entry_qty * 100.01
    assert captured["market_open"] is True
    assert captured["positions"] == []


# ---------------------------------------------------------------------------
# 10. Reviewer follow-ups on SPEC-W2-05 (sub-task 0B-2: I4, I2/F5, sell min, I5)
# ---------------------------------------------------------------------------


def test_a_pending_buy_reserves_the_position_cap_not_just_cash() -> None:
    """I4: an open order consumes SGOV ALLOCATION HEADROOM as well as cash.

    $20,000 cash and a $10,000 equity hard-caps SGOV at $8,000, so the first
    pass buys 80 whole shares. Reserving that $8,000 only against cash let a
    second plan in the same pass size against the FULL cap and submit a
    duplicate $8,000 clip. The reserve now reduces ``remaining_cap`` too.
    """
    first = sweep(settled_cash=20_000.0)
    assert first.action == "buy"
    assert first.quantity == 80  # 8,000 cap / 100
    assert first.notional == 8_000.0
    assert first.reasons == ("cash_above_buffer", "within_position_cap")

    second = sweep(settled_cash=20_000.0, open_order_notional=8_000.0)
    assert second.action == "hold"
    assert second.reasons[0] == "position_cap_reached"
    assert second.notional == 0.0
    assert second.limit_price is None
    assert second.order_reserve == 8_000.0


def test_an_undecomposed_open_order_reserve_never_mints_sgov_cap_headroom() -> None:
    """SPEC-W2-05 / Sub-task 0B-13: an UNKNOWN reserve composition is conservative.

    Frontier probe: an invested account holding $70,000 of SGOV with $30,000 of
    settled cash on $100,000 of equity and a $5,000 resting BUY. The SGOV cap is
    80% of equity ($80,000), so $70,000 held + $5,000 resting leaves only $5,000
    of headroom -- 50 shares, and $70,000 + $5,000 + $5,000 == the cap exactly.

    Before 0B-13 the planner inferred ``0.0`` of SGOV cap reserve whenever
    ``cash_value < equity_value`` (assuming every resting buy in an invested
    account is a risk entry), which sized against the FULL $10,000 of cap
    headroom and bought 100 shares -- an $85,000 commitment against an $80,000
    cap. ``pending_sgov_buy_notional=None`` means the caller never decomposed
    the reserve, so the WHOLE reserve is charged to the cap; over-reserving can
    only under-buy, whereas under-reserving breaks the hard allocation cap.
    """
    account = {
        "settled_cash": 30_000.0,
        "equity": 100_000.0,
        "sgov_position_value": 70_000.0,
        "open_order_notional": 5_000.0,
    }
    max_sgov_value = account["equity"] * config.SWEEP_MAX_ALLOCATION_PCT
    assert max_sgov_value == 80_000.0

    # (a) composition omitted -> the full reserve is charged to the cap.
    omitted = sweep(**account)
    assert omitted.action == "buy"
    assert omitted.quantity == 50
    assert omitted.notional == 5_000.0
    # $70,000 held + $5,000 resting + $5,000 new == $80,000, never $85,000.
    assert (
        account["sgov_position_value"]
        + account["open_order_notional"]
        + omitted.notional
        == max_sgov_value
    )

    # (b) the SGOV share of the reserve stated explicitly sizes the same clip.
    reset_sweep_idempotency_state()
    stated = sweep(**account, pending_sgov_buy_notional=5_000.0)
    assert stated.action == "buy"
    assert stated.quantity == omitted.quantity == 50
    assert stated.notional == omitted.notional == 5_000.0
    assert (
        account["sgov_position_value"]
        + account["open_order_notional"]
        + stated.notional
        == max_sgov_value
    )

    # (c) a reserve that is not a commitment is refused outright, never treated
    # as free treasury headroom.
    for bogus in (-1.0, float("nan"), float("inf")):
        reset_sweep_idempotency_state()
        refused = sweep(**account, pending_sgov_buy_notional=bogus)
        assert refused.action == "hold"
        assert refused.reasons[0] == "invalid_open_order_reserve"
        assert refused.notional == 0.0


def test_post_entry_adapter_never_submits_the_same_sweep_twice() -> None:
    """I4: a duplicate adapter call on the same broker holds, never re-buys."""
    submitted: list[object] = []

    class _Broker:
        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    broker = _Broker()

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    first = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert first.plan.action == "buy"
    assert first.submitted is True
    assert len(submitted) == 1

    duplicate = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert duplicate.plan.action == "hold"
    assert duplicate.plan.reasons == ("already_swept_this_pass",)
    assert duplicate.intent is None and duplicate.submitted is False
    assert duplicate.plan.notional == 0.0
    assert len(submitted) == 1  # exactly ONE buy reached the broker

    # A REFUSED submission is not recorded on the broker: a fresh pass may
    # still submit. (The planner ALSO dedupes an identical plan signature, so
    # reset that process-level state to isolate the adapter's own tracking.)
    reset_sweep_idempotency_state()
    refused_broker = _Broker()
    refused = execute_sweep_after_entries(
        broker=refused_broker,
        now=NOW_OPEN,
        submit=lambda intent: None,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert refused.plan.action == "buy"
    assert refused.submitted is False
    assert getattr(refused_broker, "_submitted_sweep_client_ids", None) is None
    reset_sweep_idempotency_state()
    retried = execute_sweep_after_entries(
        broker=refused_broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert retried.plan.action == "buy"
    assert retried.submitted is True
    assert len(submitted) == 2  # the first (refused) plus the retry


def test_post_entry_adapter_holds_when_the_ledger_getter_fails_even_with_supplied_cash() -> (
    None
):
    """F5 / I2: an unusable ledger accessor proves NOTHING -- not even with cash.

    A caller-supplied ``settled_cash`` cannot rescue an unreadable ledger: the
    ledger is what says which part of that balance is still unsettled, so
    settlement is unprovable and the sweep holds with
    ``settled_cash_unavailable`` instead of spending money it cannot verify.
    """
    submitted: list[object] = []

    class _RaisingGetterBroker:
        def get_accounting_ledger(self):
            raise RuntimeError("ledger db locked")

        def get_withdrawable_cash(self):
            return 5_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    class _UnreadableGetterBroker:
        def get_accounting_ledger(self):
            return object()  # neither settled_cash() nor unsettled_proceeds()

        def get_withdrawable_cash(self):
            return 5_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    for broker in (_RaisingGetterBroker(), _UnreadableGetterBroker()):
        for supplied in ({}, {"settled_cash": 1_000.0}):
            execution = execute_sweep_after_entries(
                broker=broker,
                now=NOW_OPEN,
                submit=lambda intent: submitted.append(intent) or "broker-id",
                equity=EQUITY,
                positions=[],
                market_open=True,
                **supplied,
            )
            assert execution.plan.action == "hold", (broker, supplied)
            assert execution.plan.reasons == ("settled_cash_unavailable",), supplied
            assert execution.intent is None and execution.submitted is False
    assert submitted == []


def test_a_sell_never_exceeds_the_cash_shortfall_to_clear_the_minimum() -> None:
    """Probe 3 / SELL SHORTFALL: a $100 shortfall never becomes a $200 sale.

    Cash $400 against the $500 buffer is a $100 shortfall = exactly one share.
    One share at the marketable ``$99.99`` limit is a $99.99 order, just under
    ``SWEEP_MIN_NOTIONAL``. Rounding the quantity UP to two shares would sell
    twice the cash the account is missing, violating
    ``sell_notional = min(position_value, max(0, -investable_cash))``, so the
    planner HOLDS instead. Only a genuine $200 shortfall sells two shares.
    """
    book = {
        "sgov_price": 100.0,
        "sgov_bid": 99.99,
        "sgov_ask": 100.01,
        "quote_age_seconds": 0.0,
    }
    plan = plan_sweep(
        settled_cash=400.0,
        sgov_position_value=5_000.0,
        equity=EQUITY,
        market_open=True,
        now=NOW_OPEN,
        **book,
    )
    assert plan.action == "hold"
    assert plan.reasons[0] == "shortfall_below_min_notional"
    assert plan.notional == 0.0  # NEVER 200: no over-selling for a $100 gap
    assert plan.limit_price is None
    with pytest.raises(ValueError, match="no order"):
        build_sweep_order_intent(plan)

    # A $200 shortfall is a real two-share sale (cash $300 vs the $500 buffer).
    genuine = plan_sweep(
        settled_cash=300.0,
        sgov_position_value=5_000.0,
        equity=EQUITY,
        market_open=True,
        now=NOW_OPEN,
        **book,
    )
    assert genuine.action == "sell"
    assert genuine.quantity == 2
    assert genuine.notional == pytest.approx(200.0)
    assert genuine.limit_price == pytest.approx(99.99)  # the marketable limit
    assert genuine.quantity * genuine.limit_price >= config.SWEEP_MIN_NOTIONAL
    intent = build_sweep_order_intent(genuine)
    assert intent.notional == pytest.approx(2 * 99.99)
    assert intent.notional >= config.SWEEP_MIN_NOTIONAL

    # A single held share cannot be sold twice: hold, never a $99.99 order.
    single = plan_sweep(
        settled_cash=400.0,
        sgov_position_value=100.0,
        equity=EQUITY,
        market_open=True,
        now=NOW_OPEN,
        **book,
    )
    assert single.action == "hold"
    assert single.reasons[0] == "shortfall_below_min_notional"
    assert single.notional == 0.0
    assert single.limit_price is None
    with pytest.raises(ValueError, match="no order"):
        build_sweep_order_intent(single)


def test_a_broker_ledger_getter_that_returns_none_fails_closed() -> None:
    """Probe 1 / BROKEN REAL GETTER: ``None`` is not "nothing is unsettled".

    A broker that DEFINES ``get_accounting_ledger`` owns a ledger. Returning
    ``None`` (a missing/corrupt database) means settlement is unprovable, so a
    caller-supplied balance can never bypass unsettled-proceeds exclusion:
    both the resolved and the supplied paths hold with
    ``settled_cash_unavailable``.
    """
    submitted: list[object] = []

    class _NoneGetterBroker:
        def get_accounting_ledger(self):
            return None

        def get_withdrawable_cash(self):
            return 5_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    for supplied in ({}, {"settled_cash": 1_000.0}):
        execution = execute_sweep_after_entries(
            broker=_NoneGetterBroker(),
            now=NOW_OPEN,
            submit=lambda intent: submitted.append(intent) or "broker-id",
            equity=EQUITY,
            positions=[],
            market_open=True,
            **supplied,
        )
        assert execution.plan.action == "hold", supplied
        assert execution.plan.reasons == ("settled_cash_unavailable",), supplied
        assert execution.intent is None and execution.submitted is False
    assert submitted == []


def test_identical_plans_buy_once_per_pass() -> None:
    """Probe 2a / IDENTICAL PLANS: ``buy 5`` then ``hold``, never ``buy 5`` twice.

    Two plans with the SAME snapshot, book and pass clock describe the same
    rotation. The first returns the buy; an identical second call returns
    ``already_swept_this_pass`` (a different pass clock is a different plan and
    is constrained by ``open_order_notional`` instead).
    """
    first = sweep(settled_cash=1_000.0)
    assert first.action == "buy" and first.quantity == 5

    duplicate = sweep(settled_cash=1_000.0)
    assert duplicate.action == "hold"
    assert duplicate.reasons == ("already_swept_this_pass",)
    assert duplicate.notional == 0.0 and duplicate.limit_price is None

    # A later pass is a NEW plan: the planner itself does not suppress it.
    later = sweep(settled_cash=1_000.0, now=NOW_OPEN + timedelta(minutes=1))
    assert later.action == "buy"


def test_the_same_pass_never_submits_twice_even_when_the_quote_moves() -> None:
    """Probe 2b / SAME PASS ORDERS: one submission per ``(symbol, pass clock)``.

    Keying the duplicate guard on the order shape let a moved quote mint a
    different (size, limit) order for the SAME pass and submit a second clip.
    The guard is now the caller's pass-start clock, so the second call holds --
    even though its quote, and therefore its order, changed.
    """
    submitted: list[object] = []

    class _Broker:
        def __init__(self) -> None:
            self.price = 100.0

        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {
                "bid": round(self.price * 0.9999, 4),
                "ask": round(self.price * 1.0001, 4),
                "timestamp": NOW_OPEN,
            }

    broker = _Broker()

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    first = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert first.plan.action == "buy" and first.submitted is True
    assert len(submitted) == 1

    broker.price = 95.0  # the book moved within the same pass
    second = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert second.plan.action == "hold"
    assert second.plan.reasons == ("already_swept_this_pass",)
    assert second.intent is None and second.submitted is False
    assert len(submitted) == 1  # exactly ONE clip for the pass


def test_an_unfilled_sweep_buy_reserves_the_cap_on_the_next_pass() -> None:
    """Probe 2e: an unfilled SGOV buy keeps reserving across passes.

    $2,000 cash against a $7,500 SGOV holding and an $8,000 cap leaves $500 of
    headroom -> buy 5 shares. The order does not fill, so the NEXT pass sees the
    same cash and position; without reserving the pending clip it would buy 5
    more and reach $8,500. Either source must reserve it: the adapter's own
    submitted-notional record, or the venue's open-order book.
    """
    positions = [{"symbol": config.SWEEP_SYMBOL, "qty": 75, "market_value": 7_500.0}]

    def _book(price: float = 100.0) -> dict:
        return {
            "bid": round(price * 0.9999, 4),
            "ask": round(price * 1.0001, 4),
            "quote_age_seconds": 0.0,
        }

    submitted: list[object] = []

    class _Broker:
        def get_withdrawable_cash(self):
            return 2_000.0

        def get_quote(self, symbol):
            return _book()

    broker = _Broker()

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    first = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=positions,
        market_open=True,
    )
    assert first.plan.action == "buy"
    assert first.plan.quantity == 5 and first.plan.notional == pytest.approx(500.0)
    assert len(submitted) == 1

    second = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN + timedelta(seconds=30),
        submit=_submit,
        equity=EQUITY,
        positions=positions,  # still unfilled: cash and holding unchanged
        market_open=True,
    )
    assert second.plan.action == "hold"
    # $500 of cap headroom minus the reserved clip leaves < one whole share.
    assert second.plan.reasons[0] in {"position_cap_reached", "below_min_notional"}
    # The reserve is the SUBMITTED order notional (quantity x limit price).
    assert first.intent is not None
    assert second.plan.order_reserve == pytest.approx(first.intent.notional)
    assert second.plan.quantity == 0 and second.plan.notional == 0.0
    assert second.intent is None and second.submitted is False
    assert len(submitted) == 1
    # Never exceed the hard cap: 7,500 held + the pending clip stays <= 8,000.
    assert 7_500.0 + second.plan.order_reserve <= EQUITY * config.SWEEP_MAX_ALLOCATION_PCT

    # A process that RESTARTED has no adapter record; the venue's open book must
    # reserve the same clip instead.
    class _OpenBookBroker:
        def get_withdrawable_cash(self):
            return 2_000.0

        def get_quote(self, symbol):
            return _book()

        def list_open_orders(self):
            return [
                {
                    "id": "broker-open-1",
                    "client_order_id": "sweep-open-1",
                    "symbol": config.SWEEP_SYMBOL,
                    "side": "buy",
                    "qty": 5,
                    "limit_price": 100.0,
                }
            ]

    restarted = execute_sweep_after_entries(
        broker=_OpenBookBroker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=positions,
        market_open=True,
    )
    assert restarted.plan.action == "hold"
    assert restarted.plan.reasons[0] == "position_cap_reached"
    assert restarted.plan.order_reserve == pytest.approx(500.0)
    assert restarted.intent is None and restarted.submitted is False
    assert len(submitted) == 1  # the restart submitted nothing new


def test_adhoc_exchange_closures_are_not_trading_days() -> None:
    """2025-01-09 was a full NYSE closure (President Carter's day of mourning)."""
    assert is_trading_day(date(2025, 1, 9)) is False
    assert market_session(date(2025, 1, 9)) is None

    # 10:00 ET on that Thursday is OUTSIDE the session, not a tradeable open.
    closure = datetime(2025, 1, 9, 15, 0, tzinfo=timezone.utc)
    assert is_equity_market_open(closure) is False
    assert sweep(market_open=None, now=closure).reasons == ("outside_market_hours",)

    # The neighbouring sessions are unaffected ...
    assert is_trading_day(date(2025, 1, 8)) is True
    assert is_trading_day(date(2025, 1, 10)) is True
    # ... and settlement counts TRADING days, so T+1 skips the closure.
    assert next_trading_day(date(2025, 1, 8)) == date(2025, 1, 10)
    assert settlement_date(date(2025, 1, 8)) == date(2025, 1, 10)


def test_a_non_finite_broker_quote_age_holds() -> None:
    """A PRESENT-but-unusable age is unprovable, never a fall-back to the stamp.

    ``NaN``/``inf``/text used to be coerced to ``None``, which then let a
    perfectly fresh timestamp declare the very same book fresh. The stated age
    is evidence: if it cannot be read, the book cannot be aged -> ``stale_quote``.
    """
    submitted: list[object] = []

    class _Broker:
        def __init__(self, age):
            self.age = age

        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {
                "bid": 99.99,
                "ask": 100.01,
                "quote_age_seconds": self.age,
                "timestamp": NOW_OPEN,  # fresh stamp: must NOT launder the NaN
            }

    for bad_age in (float("nan"), float("inf"), "bad"):
        execution = execute_sweep_after_entries(
            broker=_Broker(bad_age),
            now=NOW_OPEN,
            submit=lambda intent: submitted.append(intent) or "broker-id",
            equity=EQUITY,
            positions=[],
            market_open=True,
        )
        assert execution.plan.action == "hold", bad_age
        assert execution.plan.reasons == ("stale_quote",), bad_age
        assert execution.intent is None and execution.submitted is False
    assert submitted == []


def test_a_broker_quote_stamped_after_pass_start_is_not_future_dated() -> None:
    """A broker reads the book a few seconds AFTER the pass clock was captured.

    Rejecting every future stamp refused a perfectly fresh broker quote. A stamp
    up to the documented lead tolerance is the broker's own read time: the
    effective decision clock advances to it (age 0s). A stamp beyond the
    tolerance is still an unprovable future-dated book.
    """
    submitted: list[object] = []
    tolerance = treasury_sweep._QUOTE_LEAD_TOLERANCE_SECONDS
    quoted_at = NOW_OPEN + timedelta(seconds=2)

    class _Broker:
        def __init__(self, stamp):
            self.stamp = stamp

        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": self.stamp}

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    fresh = execute_sweep_after_entries(
        broker=_Broker(quoted_at),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert fresh.plan.action == "buy"
    assert fresh.plan.quantity == 5
    # The plan and the order are stamped with the QUOTE's time, so nothing in
    # the audit trail claims a decision made before its evidence existed.
    assert fresh.plan.as_of == quoted_at
    assert fresh.intent is not None
    assert fresh.intent.decision_time == quoted_at
    assert fresh.submitted is True
    assert len(submitted) == 1

    future = execute_sweep_after_entries(
        broker=_Broker(NOW_OPEN + timedelta(seconds=tolerance + 1.0)),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert future.plan.action == "hold"
    assert future.plan.reasons == ("stale_quote",)
    assert future.intent is None and future.submitted is False


def test_plan_sweep_requires_a_price_but_the_adapter_derives_an_omitted_one() -> None:
    """I5: a bare book is not a price, and an EXPLICIT ``None`` is honoured.

    ``plan_sweep`` needs the reference price it sizes and values against, so
    ``sgov_price=None`` holds with ``missing_price`` even when a valid book is
    supplied. The post-entry adapter derives the mid only when the caller
    OMITTED the price; an explicit ``None`` means "there is no price".
    """
    plan = plan_sweep(
        settled_cash=1_000.0,
        equity=EQUITY,
        market_open=True,
        now=NOW_OPEN,
        sgov_price=None,
        sgov_bid=99.99,
        sgov_ask=100.01,
        quote_age_seconds=0.0,
    )
    assert plan.action == "hold"
    assert plan.reasons == ("missing_price",)
    assert plan.limit_price is None and plan.notional == 0.0

    class _Broker:
        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    derived = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=lambda intent: "broker-id",
        equity=EQUITY,
        positions=[],
        market_open=True,
        sgov_bid=99.99,
        sgov_ask=100.01,
        sgov_quote_age_seconds=0.0,
    )
    assert derived.plan.action == "buy"
    assert derived.plan.reference_price == pytest.approx(100.0)
    assert derived.plan.quantity == 5

    explicit_none = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=lambda intent: "broker-id",
        equity=EQUITY,
        positions=[],
        market_open=True,
        sgov_price=None,
        sgov_bid=99.99,
        sgov_ask=100.01,
        sgov_quote_age_seconds=0.0,
    )
    assert explicit_none.plan.action == "hold"
    assert explicit_none.plan.reasons == ("missing_price",)
    assert explicit_none.intent is None and explicit_none.submitted is False


# ---------------------------------------------------------------------------
# 10. Remaining SPEC-W2-05 edge cases (Sub-task 0B-4)
#
# Four ways a sweep could still double-trade or spend money it cannot prove:
#   1. the venue's open-order book omits the clip we submitted (a filter/page),
#   2. a failed ``list_open_orders()`` looks like an EMPTY book,
#   3. a caller-supplied ``settled_cash`` overrides smaller settled evidence,
#   4. an unfilled SELL is not reserved and pass 2 offers the same shares again.
# ---------------------------------------------------------------------------


def test_an_unrelated_open_order_never_drops_a_tracked_sweep_buy_reservation() -> (
    None
):
    """I1/I4: unrelated open order ids must NOT free a tracked pending buy.

    $2,000 cash, a $7,500 SGOV holding and an $8,000 cap leave $500 of headroom:
    pass 1 buys 5 shares. The clip does not fill, and the venue's open-order
    book reports only UNRELATED ids (the page/filter does not include our clip).
    Pass 2 must still reserve the local clip and hold. Pruning every tracked buy
    whose id was absent from ``list_open_orders()`` let pass 2 buy 5 more
    shares ($8,500 > the $8,000 cap).
    """
    positions = [{"symbol": config.SWEEP_SYMBOL, "qty": 75, "market_value": 7_500.0}]
    submitted: list[object] = []

    class _Broker:
        def get_withdrawable_cash(self):
            return 2_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "quote_age_seconds": 0.0}

        def list_open_orders(self):
            # UNRELATED order ids: another symbol, another process, other side.
            # Only SELLS here: a non-treasury open BUY legitimately reserves
            # cash now (its own regression test below), which would mask the
            # id-vs-reservation question this case isolates.
            return [
                {
                    "id": "unrelated-1",
                    "client_order_id": "someone-elses-1",
                    "symbol": "AAA",
                    "side": "sell",
                    "qty": 10,
                    "limit_price": 50.0,
                },
                {
                    "id": "unrelated-2",
                    "client_order_id": "someone-elses-2",
                    "symbol": "BBB",
                    "side": "sell",
                    "qty": 10,
                    "limit_price": 25.0,
                },
            ]

    broker = _Broker()

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    first = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=positions,
        market_open=True,
    )
    assert first.plan.action == "buy"
    assert first.plan.quantity == 5
    assert first.submitted is True and first.intent is not None
    tracked = getattr(broker, "_pending_sweep_buy_notional", None)
    assert isinstance(tracked, dict)
    assert list(tracked) == [first.intent.client_order_id]
    assert tracked[first.intent.client_order_id][
        "position_value_at_submit"
    ] == pytest.approx(7_500.0)

    second = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN + timedelta(seconds=30),
        submit=_submit,
        equity=EQUITY,
        positions=positions,  # still unfilled: cash and holding unchanged
        market_open=True,
    )
    assert second.plan.action == "hold"
    # $500 of cap headroom minus the reserved clip leaves < one whole share.
    assert second.plan.reasons[0] in {"position_cap_reached", "below_min_notional"}
    # The pending clip still reserves its full notional ($500), NOT zero.
    assert second.plan.order_reserve == pytest.approx(first.intent.notional)
    assert second.plan.order_reserve > 0.0
    assert second.plan.quantity == 0 and second.plan.notional == 0.0
    assert second.intent is None and second.submitted is False
    assert len(submitted) == 1  # exactly ONE buy reached the broker

    # The local record survived the unrelated open-order ids ...
    tracked = getattr(broker, "_pending_sweep_buy_notional", None)
    assert isinstance(tracked, dict) and list(tracked) == [first.intent.client_order_id]
    assert tracked[first.intent.client_order_id]["order_qty"] == 5
    assert tracked[first.intent.client_order_id][
        "position_qty_at_submit"
    ] == pytest.approx(75.0)
    assert treasury_sweep._pending_sweep_buy_notional(
        broker, config.SWEEP_SYMBOL, position_qty=75.0
    ) == pytest.approx(first.intent.notional)

    # ... and ONLY a SHARE-COUNT move retires it (the fill is then visible in the
    # broker position, so the cash is no longer committed to the clip). The
    # ordered 5 shares arrive: 75 -> 80.
    assert (
        treasury_sweep._pending_sweep_buy_notional(
            broker, config.SWEEP_SYMBOL, position_qty=80.0
        )
        == 0.0
    )


def test_an_intervening_hold_does_not_reopen_an_identical_buy() -> None:
    """I4: the plan-level "already swept" memory survives an intervening hold.

    A single ``_LAST_BUY_SIGNATURE`` slot was cleared by ANY hold, so
    ``plan_sweep(buy); plan_sweep(hold); plan_sweep(buy)`` on one snapshot
    bought twice. The signatures are a SET: only a reset or a planned SELL (a
    different rotation) clears them.
    """
    first = sweep(settled_cash=1_000.0)
    assert first.action == "buy" and first.quantity == 5

    # A DIFFERENT snapshot that holds (cash under the buffer). Its hold runs
    # through the planner branch that used to clear the last buy signature.
    held = sweep(settled_cash=500.0)
    assert held.action == "hold"
    assert held.reasons == ("cash_below_buffer",)

    again = sweep(settled_cash=1_000.0)
    assert again.action == "hold"
    assert again.reasons == ("already_swept_this_pass",)
    assert again.notional == 0.0 and again.limit_price is None

    # A SELL is a different rotation and re-opens the buy question.
    sold = sweep(settled_cash=100.0, sgov_position_value=2_000.0)
    assert sold.action == "sell"
    reopened = sweep(settled_cash=1_000.0)
    assert reopened.action == "buy"

    # An explicit reset also forgets the signature (a fresh engine process).
    reset_sweep_idempotency_state()
    assert sweep(settled_cash=1_000.0).action == "buy"


def test_a_failed_open_order_read_holds_the_sweep_instead_of_assuming_an_empty_book() -> (
    None
):
    """I1: a failed ``list_open_orders()`` is UNKNOWN, never an empty book.

    ``Broker.list_open_orders`` swallows a network error into ``[]`` and reports
    it through ``_last_open_orders_ok`` / ``last_open_orders_ok()``. Treating
    that empty list as truth let the sweep spend cash that a pending buy (from
    an earlier process or the other engine) had already committed.
    """
    submitted: list[object] = []

    class _FlagOnlyBroker:
        """Only the private flag (the real ``Broker``'s wire format)."""

        _last_open_orders_ok = False

        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "quote_age_seconds": 0.0}

        def list_open_orders(self):
            return []  # a wrapped failure is indistinguishable from an empty book

    class _AccessorBroker(_FlagOnlyBroker):
        """``last_open_orders_ok()`` takes precedence when it is callable."""

        def last_open_orders_ok(self):
            return self._last_open_orders_ok

    for failed_broker in (_FlagOnlyBroker(), _AccessorBroker()):
        failed = execute_sweep_after_entries(
            broker=failed_broker,
            now=NOW_OPEN,
            submit=lambda intent: submitted.append(intent) or "broker-id",
            equity=EQUITY,
            positions=[],
            market_open=True,
        )
        assert failed.plan.action == "hold", type(failed_broker).__name__
        assert failed.plan.reasons == ("open_order_reserve_unavailable",)
        assert failed.plan.notional == 0.0 and failed.plan.limit_price is None
        assert failed.intent is None and failed.submitted is False
    assert submitted == []

    class _RecoveredBroker(_AccessorBroker):
        _last_open_orders_ok = True

    recovered = execute_sweep_after_entries(
        broker=_RecoveredBroker(),
        now=NOW_OPEN + timedelta(seconds=30),
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert recovered.plan.action == "buy"
    assert recovered.submitted is True and len(submitted) == 1


def test_supplied_settled_cash_is_capped_by_broker_and_ledger_evidence() -> None:
    """I2: a caller-supplied balance is EVIDENCE, not an override.

    With ``settled_cash=1,000`` supplied but ``get_withdrawable_cash()`` AND
    ``ledger.settled_cash()`` proving only $100 settled, the sweep must size
    against $100 (under the $500 buffer) and hold -- it bought 5 shares before.
    A present-but-unusable source still holds with ``settled_cash_unavailable``
    even when cash was supplied.
    """
    submitted: list[object] = []

    class _Ledger:
        def settled_cash(self, *, as_of):
            assert as_of == NOW_OPEN
            return 100.0

    class _CappedBroker:
        accounting_ledger = _Ledger()

        def get_withdrawable_cash(self):
            return 100.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    capped = execute_sweep_after_entries(
        broker=_CappedBroker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        settled_cash=1_000.0,  # optimistic caller-supplied balance
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert capped.plan.action == "hold"
    assert capped.plan.settled_cash == 100.0  # min(1,000, 100, 100)
    assert "cash_below_buffer" in capped.plan.reasons
    assert capped.plan.quantity == 0 and capped.plan.notional == 0.0
    assert capped.intent is None and capped.submitted is False

    class _BrokenWithdrawableBroker:
        def get_withdrawable_cash(self):
            raise RuntimeError("account endpoint down")

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": NOW_OPEN}

    broken = execute_sweep_after_entries(
        broker=_BrokenWithdrawableBroker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        settled_cash=1_000.0,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert broken.plan.action == "hold"
    assert broken.plan.reasons == ("settled_cash_unavailable",)
    assert broken.intent is None and broken.submitted is False
    assert submitted == []


def test_an_unfilled_sweep_sell_reserves_the_shares_it_already_offers() -> None:
    """I4: a pending SELL is already offering the shares -- pass 2 must hold.

    Cash $100 against the $500 buffer is a $400 shortfall on a $200 (2-share)
    SGOV holding, so pass 1 sells both shares. While the order is open the
    broker position still reads $200; without a sell reserve pass 2 submitted
    the SAME 2-share sale again. The reserve reduces the plan's position to
    zero -> ``no_position``.
    """
    positions = [{"symbol": config.SWEEP_SYMBOL, "qty": 2, "market_value": 200.0}]
    submitted: list[object] = []

    class _Broker:
        def get_withdrawable_cash(self):
            return 100.0

        def get_quote(self, symbol):
            # A zero-spread but usable book: the marketable sell limit is $100,
            # so the 2-share sale commits exactly the $200 of position value.
            return {"bid": 100.0, "ask": 100.0, "quote_age_seconds": 0.0}

        def list_open_orders(self):
            return []

    broker = _Broker()

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    first = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=positions,
        market_open=True,
    )
    assert first.plan.action == "sell"
    assert first.plan.quantity == 2
    assert first.submitted is True and first.intent is not None
    assert first.intent.notional == pytest.approx(200.0)
    tracked = getattr(broker, "_pending_sweep_sells", None)
    assert isinstance(tracked, dict)
    assert list(tracked) == [first.intent.client_order_id]
    assert tracked[first.intent.client_order_id][
        "position_value_at_submit"
    ] == pytest.approx(200.0)

    second = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN + timedelta(seconds=30),
        submit=_submit,
        equity=EQUITY,
        positions=positions,  # still unfilled: the position still reads $200
        market_open=True,
    )
    assert second.plan.action == "hold"
    assert second.plan.reasons[0] == "no_position"
    assert second.plan.quantity == 0 and second.plan.notional == 0.0
    assert second.intent is None and second.submitted is False
    assert len(submitted) == 1  # exactly ONE 2-share sale reached the broker

    # A process that RESTARTED has no local record; the venue's open SGOV SELL
    # must reserve the same shares instead of selling them a second time.
    class _RestartedBroker(_Broker):
        def list_open_orders(self):
            return [
                {
                    "id": "broker-sell-1",
                    "client_order_id": "sweep-sell-1",
                    "symbol": config.SWEEP_SYMBOL,
                    "side": "sell",
                    "qty": 2,
                    "limit_price": 100.0,
                }
            ]

    restarted = execute_sweep_after_entries(
        broker=_RestartedBroker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=positions,
        market_open=True,
    )
    assert restarted.plan.action == "hold"
    assert restarted.plan.reasons[0] == "no_position"
    assert restarted.intent is None and restarted.submitted is False
    assert len(submitted) == 1


# ---------------------------------------------------------------------------
# 11. Sub-task 0B-5: quantity-based fill evidence, share-based sell reserves
#     and venue buy orders the local registry never saw.
#
# Three remaining ways the sweep could double-trade or overspend:
#   1. a pending BUY retired by a PRICE move (``market_value`` rose, ``qty``
#      unchanged) instead of by the bought SHARES arriving,
#   2. an open SELL reserved at its old LIMIT notional instead of its SHARES,
#      leaving the rest of the position looking free to sell again,
#   3. a non-treasury open BUY ignored because it was not in the local registry.
# ---------------------------------------------------------------------------


def _sgov_book(price: float) -> dict:
    """A fresh 2 bps book around ``price`` for the broker-read quote path."""
    return {
        "bid": round(price * 0.9999, 4),
        "ask": round(price * 1.0001, 4),
        "quote_age_seconds": 0.0,
    }


def test_a_price_only_move_never_retires_a_pending_sweep_buy() -> None:
    """I1/I4: only the bought SHARES can retire a pending SGOV buy.

    $2,000 cash, 75 SGOV shares at $7,500 and an $8,000 cap leave $500 of
    headroom -> pass 1 buys 5 shares. The clip does not fill and SGOV ticks up
    to $100.60, so the SAME 75 shares are now marked at $7,545 while ``qty``
    stays 75. Retiring the pending buy on that market-value move freed the
    reservation and pass 2 bought 5 more shares of a clip still working at the
    venue. Frame evidence: a fill needs ``qty`` to rise by the ordered 5.
    """
    positions = [{"symbol": config.SWEEP_SYMBOL, "qty": 75, "market_value": 7_500.0}]
    repriced = [{"symbol": config.SWEEP_SYMBOL, "qty": 75, "market_value": 7_545.0}]
    submitted: list[object] = []

    class _Broker:
        price = 100.0

        def get_withdrawable_cash(self):
            return 2_000.0

        def get_quote(self, symbol):
            return _sgov_book(self.price)

        def list_open_orders(self):
            # The venue's page/filter shows only an UNRELATED order id.
            return [
                {
                    "id": "unrelated-1",
                    "client_order_id": "someone-elses-1",
                    "symbol": "AAA",
                    "side": "sell",
                    "qty": 10,
                    "limit_price": 50.0,
                }
            ]

    broker = _Broker()

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    first = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=positions,
        market_open=True,
    )
    assert first.plan.action == "buy" and first.plan.quantity == 5
    assert first.submitted is True and first.intent is not None
    tracked = getattr(broker, "_pending_sweep_buy_notional", None)
    assert isinstance(tracked, dict)
    entry = tracked[first.intent.client_order_id]
    assert entry["order_qty"] == 5
    assert entry["position_qty_at_submit"] == pytest.approx(75.0)
    # The submission mark is audit context only (never fill evidence).
    assert entry["position_value_at_submit"] == pytest.approx(7_500.0)

    # The quote ticks up between passes as well; only the SHARE count decides.
    broker.price = 100.6
    second = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN + timedelta(seconds=30),
        submit=_submit,
        equity=EQUITY,
        positions=repriced,  # price-only move: 75 shares re-marked at $7,545
        market_open=True,
    )
    assert second.plan.action == "hold"
    assert second.plan.reasons[0] in {"position_cap_reached", "below_min_notional"}
    # The clip still reserves its full submitted notional, NOT zero.
    assert second.plan.order_reserve == pytest.approx(first.intent.notional)
    assert second.plan.quantity == 0 and second.plan.notional == 0.0
    assert second.intent is None and second.submitted is False
    assert len(submitted) == 1  # exactly ONE 5-share buy reached the broker

    # The price move is not a fill for the reserve either.
    assert treasury_sweep._pending_sweep_buy_notional(
        broker, config.SWEEP_SYMBOL, position_qty=75.0
    ) == pytest.approx(first.intent.notional)
    # An UNPROVEN quantity keeps the reservation too (fail closed).
    assert treasury_sweep._pending_sweep_buy_notional(
        broker, config.SWEEP_SYMBOL
    ) == pytest.approx(first.intent.notional)
    # Only the ordered shares actually arriving (75 -> 80) retires it.
    assert (
        treasury_sweep._pending_sweep_buy_notional(
            broker, config.SWEEP_SYMBOL, position_qty=80.0
        )
        == 0.0
    )

    # The dual engine hands the adapter ``BrokerPosition`` objects (``quantity``,
    # no ``qty``) keyed by symbol: the share count must survive that shape too.
    from src.portfolio_manager import BrokerPosition

    snapshot_positions = {
        config.SWEEP_SYMBOL: BrokerPosition(
            symbol=config.SWEEP_SYMBOL,
            quantity=75.0,
            market_value=7_545.0,
            avg_entry_price=100.0,
            unrealized_pnl=45.0,
        )
    }
    assert treasury_sweep._treasury_position_quantity(
        snapshot_positions, config.SWEEP_SYMBOL
    ) == pytest.approx(75.0)
    # A dollar mark is NOT a share count: only an explicit ``qty`` /
    # ``quantity`` proves one, so a mark-only row is UNKNOWN (None).
    assert (
        treasury_sweep._treasury_position_quantity(
            [
                {
                    "symbol": config.SWEEP_SYMBOL,
                    "market_value": 7_545.0,
                    "current_price": 100.6,
                }
            ],
            config.SWEEP_SYMBOL,
        )
        is None
    )
    # An unprovable row / an unreadable payload is UNKNOWN (None), never 0.0.
    assert (
        treasury_sweep._treasury_position_quantity(
            [{"symbol": config.SWEEP_SYMBOL}], config.SWEEP_SYMBOL
        )
        is None
    )
    assert treasury_sweep._treasury_position_quantity(None, config.SWEEP_SYMBOL) is None
    assert treasury_sweep._treasury_position_quantity([], config.SWEEP_SYMBOL) == 0.0


def test_an_open_sell_reserves_its_shares_not_its_old_limit_notional() -> None:
    """I4: an open 100-share sell reserves 100 SHARES, not its $9,000 notional.

    A $10,000 SGOV mark (100 shares at $100) with zero settled cash is a $505
    shortfall against the 5%-of-equity buffer, so a sale is justified. But a
    100-share sell already working at a $90 limit was reserved at 100 x $90 =
    $9,000, leaving $1,000 of the holding looking free -- pass 2 then sold ~5
    more shares behind the order. The share-based reserve leaves ZERO shares to
    offer (``no_position``).
    """
    positions = [{"symbol": config.SWEEP_SYMBOL, "qty": 100, "market_value": 10_000.0}]
    submitted: list[object] = []

    class _Broker:
        def __init__(self, open_orders: list) -> None:
            self._open_orders = open_orders

        def get_withdrawable_cash(self):
            return 0.0

        def get_quote(self, symbol):
            return _sgov_book(100.0)

        def list_open_orders(self):
            return list(self._open_orders)

    open_sell = {
        "id": "broker-sell-1",
        "client_order_id": "outside-sell-1",
        "symbol": config.SWEEP_SYMBOL,
        "side": "sell",
        "qty": 100,
        "limit_price": 90.0,
    }
    broker = _Broker([open_sell])

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    reserved = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=10_100.0,
        positions=positions,
        market_open=True,
    )
    assert reserved.plan.action == "hold"
    assert reserved.plan.reasons[0] == "no_position"
    assert reserved.plan.quantity == 0 and reserved.plan.notional == 0.0
    assert reserved.intent is None and reserved.submitted is False
    assert submitted == []  # ZERO additional shares offered

    # The reservation is measured in SHARES (deduplicated across sources).
    assert treasury_sweep._pending_sweep_sell_quantity(
        broker, config.SWEEP_SYMBOL, position_qty=100.0
    ) == pytest.approx(100.0)
    assert treasury_sweep._reserve_position_for_open_sells(
        10_000.0,
        position_qty=100.0,
        pending_sell_qty=100.0,
        reference_price=100.0,
    ) == pytest.approx(0.0)
    # Rounding dust on the position does not reopen a fully-offered holding.
    assert treasury_sweep._reserve_position_for_open_sells(
        10_000.0,
        position_qty=100.0,
        pending_sell_qty=100.0 - 1e-9,
        reference_price=100.0,
    ) == pytest.approx(0.0)
    # An UNKNOWN share count fails CLOSED: the legacy notional subtraction is
    # gone, so there is no "free" value to guess from the old limit notional.
    assert (
        treasury_sweep._reserve_position_for_open_sells(
            10_000.0,
            position_qty=None,
            pending_sell_qty=None,
            reference_price=100.0,
        )
        is None
    )

    # A pending/open SELL without a usable share quantity HOLDS the sweep.
    class _UnknownSellQtyBroker(_Broker):
        def list_open_orders(self):
            return [
                {
                    "id": "broker-sell-unknown",
                    "client_order_id": "outside-sell-unknown",
                    "symbol": config.SWEEP_SYMBOL,
                    "side": "sell",
                    "limit_price": 90.0,  # no qty/quantity/order_qty
                }
            ]

    unknown_qty = execute_sweep_after_entries(
        broker=_UnknownSellQtyBroker([]),
        now=NOW_OPEN,
        submit=_submit,
        equity=10_100.0,
        positions=positions,
        market_open=True,
    )
    assert unknown_qty.plan.action == "hold"
    assert unknown_qty.plan.reasons == ("open_order_reserve_unavailable",)
    assert unknown_qty.intent is None and unknown_qty.submitted is False

    # Control: with NO open sale the same account really is short, so the hold
    # above is the reservation doing its job -- not an unusable fixture.
    unlocked = execute_sweep_after_entries(
        broker=_Broker([]),
        now=NOW_OPEN,
        submit=_submit,
        equity=10_100.0,
        positions=positions,
        market_open=True,
    )
    assert unlocked.plan.action == "sell"
    assert unlocked.plan.quantity >= 1
    assert unlocked.submitted is True and len(submitted) == 1


def test_a_venue_buy_order_missing_from_the_local_registry_reserves_its_cash() -> None:
    """I1: an open NON-treasury buy commits cash the sweep must not spend.

    A $400 AAPL buy is working at the venue but ``PortfolioManager``'s local
    registry is empty, so the caller passes ``open_order_notional=0.0``. Ignoring
    every non-SGOV order reserved nothing and the sweep spent that $400. The
    effective reserve is now ``max(caller, venue_non_sgov_buys) + sgov_buys``.
    """
    submitted: list[object] = []

    class _Broker:
        def get_withdrawable_cash(self):
            return 1_500.0

        def get_quote(self, symbol):
            return _sgov_book(100.0)

        def list_open_orders(self):
            return [
                {
                    "id": "broker-aapl-1",
                    "client_order_id": "outside-aapl-1",
                    "symbol": "AAPL",
                    "side": "buy",
                    "qty": 4,
                    "limit_price": 100.0,
                }
            ]

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    reserved = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        open_order_notional=0.0,  # the local registry knows nothing
        market_open=True,
    )
    assert reserved.plan.action == "buy"
    assert reserved.plan.order_reserve == pytest.approx(400.0)
    assert reserved.submitted is True and len(submitted) == 1
    # The reserve demonstrably changed the sizing.
    unreserved = plan_sweep(
        settled_cash=1_500.0,
        equity=EQUITY,
        market_open=True,
        now=NOW_OPEN,
        **quoted(),
    )
    assert unreserved.action == "buy"
    assert reserved.plan.quantity < unreserved.quantity
    swept_cash = reserved.plan.quantity * float(reserved.plan.limit_price or 0.0)
    assert (
        swept_cash + 400.0
        <= reserved.plan.settled_cash - reserved.plan.operating_buffer + 1e-9
    )

    # Disjoint commitments SUM: the caller's $900 plus the venue's different
    # $400 AAPL buy reserves $1,300 (the old ``max`` reserved only $900).
    larger = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=EQUITY,
        positions=[],
        open_order_notional=900.0,
        market_open=True,
    )
    assert larger.plan.order_reserve == pytest.approx(1_300.0)

    # An open buy with no quantifiable price or notional is UNKNOWN -> hold.
    class _UnquantifiableBroker(_Broker):
        def list_open_orders(self):
            return [
                {
                    "id": "broker-market-1",
                    "symbol": "AAPL",
                    "side": "buy",  # a market order: no committed price
                    "qty": 4,
                }
            ]

    blocked = execute_sweep_after_entries(
        broker=_UnquantifiableBroker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=EQUITY,
        positions=[],
        open_order_notional=0.0,
        market_open=True,
    )
    assert blocked.plan.action == "hold"
    assert blocked.plan.reasons == ("open_order_reserve_unavailable",)
    assert blocked.intent is None and blocked.submitted is False
    # Only the FIRST sized buy above reached the broker: the larger disjoint
    # reserve ($900 + $400 = $1,300) leaves no investable cash to sweep.
    assert len(submitted) == 1


def test_the_executor_reserves_a_venue_buy_the_local_registry_never_saw(
    tmp_path,
) -> None:
    """I1: ``TacticalExecutor.run_once`` reserves a venue buy it never recorded.

    The dual engine derives ``open_order_notional`` from this pass's entries plus
    ``PortfolioManager``'s durable map. With an EMPTY map and no entries, that
    number is ``0.0`` -- so a $400 AAPL buy resting at the venue (placed outside
    the bot, or aged out of the map) was invisible and the sweep spent its cash.
    """
    assert is_equity_market_open(SWEEP_SESSION_NOW)

    class _VenueBuyBroker(_SweepBroker):
        """A telemetry-capable broker with an outside AAPL buy on the book."""

        def list_open_orders(self):
            return [
                {
                    "id": "broker-aapl-1",
                    "client_order_id": "outside-aapl-1",
                    "symbol": "AAPL",
                    "side": "buy",
                    "qty": 4,
                    "limit_price": 100.0,
                }
            ]

    broker = _VenueBuyBroker(settled_cash=1_500.0)
    broker.equity = EQUITY
    broker.set_positions([])
    matrix = AllocationMatrix(
        as_of=SWEEP_SESSION_NOW,
        rows={},
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )
    executor, pm, _risk = _executor(
        tmp_path,
        broker,
        matrix,
        {config.SWEEP_SYMBOL: 100.0},
    )
    assert pm.pending_buy_notional_total(exclude_symbols=(config.SWEEP_SYMBOL,)) == 0.0
    executor.refresh_allocation_if_due(now=SWEEP_SESSION_NOW)

    returned = executor.run_once(now=SWEEP_SESSION_NOW)

    plan = executor.last_sweep_plan
    assert plan is not None and plan.action == "buy"
    assert plan.order_reserve == pytest.approx(400.0)
    unreserved = plan_sweep(
        settled_cash=plan.settled_cash,
        equity=EQUITY,
        market_open=True,
        now=SWEEP_SESSION_NOW,
        **quoted(),
    )
    assert unreserved.action == "buy"
    assert plan.quantity < unreserved.quantity
    sweep_cash = plan.quantity * float(plan.limit_price or 0.0)
    assert sweep_cash + 400.0 <= plan.settled_cash - plan.operating_buffer + 1e-9
    # Only the treasury rotation reached the broker; the $400 stays committed.
    assert [getattr(intent, "symbol", None) for intent in returned] == [
        config.SWEEP_SYMBOL
    ]
    assert [intent.symbol for intent, _cid in broker.submitted] == [
        config.SWEEP_SYMBOL
    ]
    submitted_sweep = broker.submitted[0][0]
    assert submitted_sweep.source == "sgov_sweep"
    assert (
        submitted_sweep.notional + 400.0
        <= plan.settled_cash - plan.operating_buffer + 1e-9
    )


# ---------------------------------------------------------------------------
# 12. Sub-task 0B-6: disjoint buy commitments, share-only sell reserves and
#     fail-closed unknown quantities.
# ---------------------------------------------------------------------------


def _sweep_book_broker(orders: list, *, cash: float = 1_500.0):
    """A minimal sweep broker double returning ``orders`` as its open book."""

    class _BookBroker:
        def __init__(self) -> None:
            self._open_orders = list(orders)

        def get_withdrawable_cash(self):
            return cash

        def get_quote(self, symbol):
            return _sgov_book(100.0)

        def list_open_orders(self):
            return list(self._open_orders)

    return _BookBroker()


def test_disjoint_buy_commitments_are_summed_and_identical_orders_counted_once() -> (
    None
):
    """Fix 1: disjoint buy commitments SUM; identical order ids count ONCE.

    A caller passing ``open_order_notional=400.0`` for a newly submitted buy and
    a venue ``AAPL`` buy with a DIFFERENT id are two disjoint commitments: the
    reserve must be $800. The old ``max(caller, venue)`` reserved only $400 and
    spent the other order's cash. When the venue order's id IS in
    ``reserved_buy_order_ids`` the caller's number already counts it, so the
    reserve stays $400.
    """
    venue_buy = [
        {
            "id": "broker-aapl-1",
            "client_order_id": "outside-aapl-1",
            "symbol": "AAPL",
            "side": "buy",
            "qty": 4,
            "limit_price": 100.0,
        }
    ]
    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    disjoint = execute_sweep_after_entries(
        broker=_sweep_book_broker(venue_buy),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        open_order_notional=400.0,
        market_open=True,
    )
    assert disjoint.plan.action == "buy"
    assert disjoint.plan.order_reserve == pytest.approx(800.0)
    swept_cash = disjoint.plan.quantity * float(disjoint.plan.limit_price or 0.0)
    assert (
        swept_cash + 800.0
        <= disjoint.plan.settled_cash - disjoint.plan.operating_buffer + 1e-9
    )

    deduped = execute_sweep_after_entries(
        broker=_sweep_book_broker(venue_buy),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        open_order_notional=400.0,
        reserved_buy_order_ids={"broker-aapl-1"},
        market_open=True,
    )
    assert deduped.plan.action == "buy"
    assert deduped.plan.order_reserve == pytest.approx(400.0)
    deduped_cash = deduped.plan.quantity * float(deduped.plan.limit_price or 0.0)
    assert (
        deduped_cash + 400.0
        <= deduped.plan.settled_cash - deduped.plan.operating_buffer + 1e-9
    )


def test_an_open_sell_never_frees_buy_headroom_at_the_position_cap() -> None:
    """Fix 2: $8,000 held at the $8,000 cap with 40 shares offered still holds.

    Subtracting the open sale's 40 shares ($4,000) from ``position_value`` made a
    fully-invested treasury look under-allocated and bought ~15 more shares the
    venue was already selling. The unreduced mark keeps ``remaining_cap`` at 0,
    so both the adapter and the pure planner hold with ``position_cap_reached``.
    """
    positions = [{"symbol": config.SWEEP_SYMBOL, "qty": 80, "market_value": 8_000.0}]
    open_sell = {
        "id": "broker-sell-40",
        "client_order_id": "outside-sell-40",
        "symbol": config.SWEEP_SYMBOL,
        "side": "sell",
        "qty": 40,
        "limit_price": 99.0,
    }
    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    held = execute_sweep_after_entries(
        broker=_sweep_book_broker([open_sell], cash=2_000.0),
        now=NOW_OPEN,
        submit=_submit,
        equity=10_000.0,
        positions=positions,
        market_open=True,
    )
    assert held.plan.action == "hold"
    assert held.plan.reasons[0] == "position_cap_reached"
    assert held.plan.quantity == 0 and held.plan.notional == 0.0
    assert held.intent is None and held.submitted is False
    assert submitted == []  # ZERO shares bought behind the open sale

    planned = plan_sweep(
        settled_cash=2_000.0,
        equity=10_000.0,
        sgov_position_value=8_000.0,
        pending_sell_qty=40,
        market_open=True,
        now=NOW_OPEN,
        **quoted(),
    )
    assert planned.action == "hold"
    assert planned.reasons[0] == "position_cap_reached"
    assert planned.quantity == 0 and planned.notional == 0.0


def test_an_unvaluable_position_row_never_retires_a_pending_sweep_buy() -> None:
    """Fix 3: no share count means UNKNOWN -- a mark move is not a fill.

    ``market_value`` rising from $7,500 to $8,000 with an ``avg_entry_price`` of
    $100 (and no ``qty``/``current_price``) proves NO new shares arrived.
    ``_treasury_position_quantity`` returns ``None`` and the 5-share pending buy
    keeps its full reservation.
    """
    positions = [{"symbol": config.SWEEP_SYMBOL, "qty": 75, "market_value": 7_500.0}]
    repriced = [
        {
            "symbol": config.SWEEP_SYMBOL,
            "market_value": 8_000.0,
            "avg_entry_price": 100.0,
        }
    ]
    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    broker = _sweep_book_broker([], cash=2_000.0)
    first = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=positions,
        market_open=True,
    )
    assert first.plan.action == "buy" and first.plan.quantity == 5
    assert first.submitted is True and first.intent is not None
    tracked = getattr(broker, "_pending_sweep_buy_notional", None)
    assert isinstance(tracked, dict) and len(tracked) == 1

    # The row carries no share count and no CURRENT price: UNKNOWN, never 80.
    assert (
        treasury_sweep._treasury_position_quantity(
            repriced, config.SWEEP_SYMBOL
        )
        is None
    )

    second = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN + timedelta(seconds=30),
        submit=_submit,
        equity=EQUITY,
        positions=repriced,
        market_open=True,
    )
    assert second.plan.action == "hold"
    # 0B-8: a matching row with NO proven share count holds outright, before
    # any rotation (or reserve arithmetic) is sized -- the unproven row can be
    # neither sold nor counted as a proven quantity.
    assert second.plan.reasons == ("position_value_unavailable",)
    assert second.plan.quantity == 0 and second.plan.notional == 0.0
    assert second.intent is None and second.submitted is False
    # The mark move retires NOTHING: the pending 5-share clip keeps its full
    # submitted notional.
    assert treasury_sweep._pending_sweep_buy_notional(
        broker, config.SWEEP_SYMBOL
    ) == pytest.approx(first.intent.notional)
    assert len(submitted) == 1

    # With the share count provable again (the mark rose $500, no new shares
    # arrived) the 5-share clip still reserves its notional instead of the
    # price move retiring it.
    provable_again = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN + timedelta(seconds=60),
        submit=_submit,
        equity=EQUITY,
        positions=[
            {
                "symbol": config.SWEEP_SYMBOL,
                "qty": 75,
                "market_value": 8_000.0,
            }
        ],
        market_open=True,
    )
    assert provable_again.plan.action == "hold"
    assert provable_again.plan.reasons[0] == "position_cap_reached"
    assert provable_again.plan.order_reserve == pytest.approx(
        first.intent.notional
    )
    assert len(submitted) == 1


def test_a_pending_or_open_sell_without_a_share_count_fails_closed() -> None:
    """Fix 4: an unknown sell SHARE count holds with a named reason.

    A locally tracked sell without ``order_qty`` (a legacy registry) and an open
    venue SGOV sell without ``qty`` both leave the shares it offers UNKNOWN. The
    adapter must hold with ``open_order_reserve_unavailable`` instead of
    subtracting a notional guess from the position.
    """
    positions = [{"symbol": config.SWEEP_SYMBOL, "qty": 2, "market_value": 200.0}]
    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    legacy_broker = _sweep_book_broker([], cash=100.0)
    legacy_broker._pending_sweep_sells = {
        "legacy-sell-1": {
            "notional": 200.0,
            "position_value_at_submit": 200.0,
            "position_qty_at_submit": 2.0,
        }
    }
    legacy = execute_sweep_after_entries(
        broker=legacy_broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=10_100.0,
        positions=positions,
        market_open=True,
    )
    assert legacy.plan.action == "hold"
    assert legacy.plan.reasons == ("open_order_reserve_unavailable",)
    assert legacy.intent is None and legacy.submitted is False

    venue_broker = _sweep_book_broker(
        [
            {
                "id": "broker-sell-unknown",
                "client_order_id": "outside-sell-unknown",
                "symbol": config.SWEEP_SYMBOL,
                "side": "sell",
                "limit_price": 100.0,
            }
        ],
        cash=100.0,
    )
    venue = execute_sweep_after_entries(
        broker=venue_broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=10_100.0,
        positions=positions,
        market_open=True,
    )
    assert venue.plan.action == "hold"
    assert venue.plan.reasons == ("open_order_reserve_unavailable",)
    assert venue.intent is None and venue.submitted is False
    assert submitted == []


# ---------------------------------------------------------------------------
# 13. Sub-task 0B-7: live-mark valuation, held-share sell cap, settlement
#     proof for a supplied balance and treasury-buy reserve deduplication.
# ---------------------------------------------------------------------------


def test_a_sgov_holding_is_valued_at_the_live_mark_not_the_entry_price() -> None:
    """Fix 1: ``avg_entry_price`` is a cost basis, never a mark.

    75 SGOV shares bought at $50 and quoted at $100 are worth $7,500, so under
    an $8,000 cap (80% of a $10,000 account) only $500 of headroom is left and
    the sweep may buy at most 5 shares. Valuing the row at its entry price
    ($3,750) -- or trusting a stale $3,750 ``market_value`` -- minted $4,250 of
    fake headroom and bought 15+ shares through the cap.
    """
    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    class _Broker:
        def get_withdrawable_cash(self):
            return 8_000.0

        def get_quote(self, symbol):
            return _sgov_book(100.0)

        def list_open_orders(self):
            return []

    entry_priced = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=10_000.0,
        positions=[
            {
                "symbol": config.SWEEP_SYMBOL,
                "qty": 75,
                "avg_entry_price": 50.0,  # historical cost: NOT the mark
            }
        ],
        market_open=True,
    )
    assert entry_priced.plan.action == "buy"
    assert entry_priced.plan.quantity == 5  # $500 of remaining cap at $100
    assert entry_priced.plan.order_reserve == 0.0
    assert entry_priced.submitted is True

    # The same holding with a STALE $3,750 broker mark is still worth $7,500.
    stale_mark = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN + timedelta(minutes=1),
        submit=_submit,
        equity=10_000.0,
        positions=[
            {
                "symbol": config.SWEEP_SYMBOL,
                "qty": 75,
                "market_value": 3_750.0,  # the pre-run-up mark
                "avg_entry_price": 50.0,
            }
        ],
        market_open=True,
    )
    assert stale_mark.plan.action == "buy"
    assert stale_mark.plan.quantity == 5
    assert len(submitted) == 2

    # The helper itself: qty x fresh quote, and NEVER avg_entry_price.
    assert treasury_sweep._treasury_position_value(
        [{"symbol": config.SWEEP_SYMBOL, "qty": 75, "avg_entry_price": 50.0}],
        config.SWEEP_SYMBOL,
        quote_mid=100.0,
    ) == pytest.approx(7_500.0)
    assert (
        treasury_sweep._treasury_position_value(
            [{"symbol": config.SWEEP_SYMBOL, "qty": 75, "avg_entry_price": 50.0}],
            config.SWEEP_SYMBOL,
        )
        is None  # no mark and no quote mid -> unvaluable, never the cost basis
    )
    # A short/glitched row can never be valued as a treasury holding.
    assert (
        treasury_sweep._treasury_position_value(
            [{"symbol": config.SWEEP_SYMBOL, "qty": -75, "market_value": -7_500.0}],
            config.SWEEP_SYMBOL,
            quote_mid=100.0,
        )
        is None
    )


def test_a_stale_market_value_never_offers_more_shares_than_are_held() -> None:
    """Fix 2: the proven share count caps the sale, not the mark's implication.

    5 SGOV shares marked at a stale $600 with a $100 quote \"imply\" 6 shares at
    the current price. Selling 6 is a short position the account does not have,
    so the held share count caps the rotation at 5 -- and the pure planner
    refuses an unprovable (negative) count instead of guessing.
    """
    positions = [
        {"symbol": config.SWEEP_SYMBOL, "qty": 5, "market_value": 600.0}
    ]
    submitted: list[object] = []

    class _Broker:
        def get_withdrawable_cash(self):
            return 0.0  # a $600 shortfall against the 5%-of-$12,000 buffer

        def get_quote(self, symbol):
            return _sgov_book(100.0)

        def list_open_orders(self):
            return []

    capped = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=12_000.0,
        positions=positions,
        market_open=True,
    )
    assert capped.plan.action == "sell"
    assert capped.plan.quantity == 5  # never the 6 the $600 mark implies
    assert capped.intent is not None and capped.submitted is True
    assert capped.intent.quantity == 5
    assert len(submitted) == 1

    # The pure planner honours the same cap, and holds on an unprovable count.
    planned = plan_sweep(
        settled_cash=0.0,
        equity=12_000.0,
        sgov_position_value=600.0,
        sgov_position_qty=5,
        market_open=True,
        now=NOW_OPEN,
        **quoted(),
    )
    assert planned.action == "sell"
    assert planned.quantity == 5

    uncapped = plan_sweep(
        settled_cash=0.0,
        equity=12_000.0,
        sgov_position_value=600.0,
        market_open=True,
        now=NOW_OPEN,
        **quoted(),
    )
    assert uncapped.action == "sell"
    assert uncapped.quantity == 6  # the bug this cap exists to prevent

    for bad in (-1, float("nan"), float("inf")):
        refused = plan_sweep(
            settled_cash=0.0,
            equity=12_000.0,
            sgov_position_value=600.0,
            sgov_position_qty=bad,
            market_open=True,
            now=NOW_OPEN,
            **quoted(),
        )
        assert refused.action == "hold", bad
        assert refused.reasons == ("invalid_position_value",), bad
        assert refused.quantity == 0 and refused.notional == 0.0


def test_a_supplied_settled_cash_is_refused_without_broker_settlement_proof() -> (
    None
):
    """Fix 3: a supplied balance alone is never evidence of SETTLED cash.

    ``execute_sweep_after_entries(..., settled_cash=1,500)`` on a broker that
    exposes NEITHER ``get_withdrawable_cash`` NOR an ``accounting_ledger`` must
    hold with ``settled_cash_unavailable``: the number could be raw cash holding
    unsettled T+1 proceeds, and the earlier behaviour bought SGOV with it.
    """
    submitted: list[object] = []

    class _NoProofBroker:
        def get_quote(self, symbol):
            return _sgov_book(100.0)

        def list_open_orders(self):
            return []

    refused = execute_sweep_after_entries(
        broker=_NoProofBroker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        settled_cash=1_500.0,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert refused.plan.action == "hold"
    assert refused.plan.reasons == ("settled_cash_unavailable",)
    assert refused.plan.quantity == 0 and refused.plan.notional == 0.0
    assert refused.intent is None and refused.submitted is False
    assert submitted == []

    # A broker WITH a settlement source still honours the supplied balance
    # (capped by what it proves) -- the refusal above is about missing proof.
    class _ProvenBroker(_NoProofBroker):
        def get_withdrawable_cash(self):
            return 1_500.0

    proven = execute_sweep_after_entries(
        broker=_ProvenBroker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        settled_cash=1_500.0,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert proven.plan.action == "buy"
    assert proven.plan.settled_cash == 1_500.0
    assert len(submitted) == 1


def test_a_snapshot_buy_order_is_reserved_once_against_the_venue_book() -> None:
    """Fix 4: a $400 SGOV buy counted by the CALLER is not reserved twice.

    ``open_order_notional=400.0`` plus the same order reported by
    ``broker.list_open_orders()`` is ONE commitment: reserving both summed $800
    and under-bought the treasury. ``reserved_buy_order_ids`` names the ids the
    caller already counted, and ``_sweep_after_entry_pass`` hands over every
    open BUY id from the trusted pass snapshot for exactly this reason.
    """
    venue_buy = {
        "id": "broker-sgov-1",
        "order_id": "broker-sgov-1",
        "client_order_id": "sweep-buy-1",
        "symbol": config.SWEEP_SYMBOL,
        "side": "buy",
        "qty": 4,
        "limit_price": 100.0,
    }
    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    double_counted = execute_sweep_after_entries(
        broker=_sweep_book_broker([venue_buy], cash=1_500.0),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        open_order_notional=400.0,
        market_open=True,
    )
    assert double_counted.plan.order_reserve == pytest.approx(800.0)

    once = execute_sweep_after_entries(
        broker=_sweep_book_broker([venue_buy], cash=1_500.0),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        open_order_notional=400.0,
        reserved_buy_order_ids={"sweep-buy-1"},
        market_open=True,
    )
    assert once.plan.action == "buy"
    assert once.plan.order_reserve == pytest.approx(400.0)
    assert once.plan.quantity > double_counted.plan.quantity

    # ``_sweep_after_entry_pass`` supplies those ids from the pass snapshot, so
    # an SGOV buy the snapshot already reserved is not added again by the
    # sweep's own venue read.
    order = SimpleNamespace(
        id="broker-sgov-1",
        order_id="broker-sgov-1",
        client_order_id="sweep-buy-1",
        symbol=config.SWEEP_SYMBOL,
        side="buy",
        qty=4,
        limit_price=100.0,
        notional=None,
        filled_avg_price=None,
        avg_entry_price=None,
    )

    class _SnapshotBroker:
        def get_withdrawable_cash(self):
            return 1_500.0

        def get_quote(self, symbol):
            return _sgov_book(100.0)

        def list_open_orders(self):
            return [dict(venue_buy)]  # the SAME clip, reported again

        def submit_order_intent(self, intent, client_order_id):
            submitted.append(intent)
            return "broker-id"

    pass_ctx = SimpleNamespace(
        snapshot=SimpleNamespace(
            equity=1_500.0,
            positions=[],
            open_orders=[order],
            equity_ok=True,
            positions_ok=True,
            open_orders_ok=True,
        ),
        degraded=None,
        now=NOW_OPEN,
        market_open=True,
        telemetry=SimpleNamespace(submitted=0, submitted_buy_notional=0.0),
        sweep_plan=None,
    )
    execution_block = execution._sweep_after_entry_pass(_SnapshotBroker(), pass_ctx)
    assert execution_block is not None
    plan = execution_block.plan
    assert plan.action == "buy"
    assert plan.order_reserve == pytest.approx(400.0)  # once, not $800
    # One $400 reserve leaves 1,500 - 100 buffer - 400 = 1,000 investable, and
    # the 80% cap allows 1,200 - 400 = 800: 8 whole shares at $100. Counting the
    # same clip twice ($800) would have bought 4.
    assert plan.quantity == 8


def test_a_locally_tracked_sgov_buy_the_caller_counted_still_charges_the_cap() -> (
    None
):
    """Sub-task 0B-15: a clip counted ONCE must still charge the SGOV cap.

    $70,000 of SGOV (700 shares at $100) against a $100,000 equity leaves
    $80,000 * 80% - $70,000 == $10,000 of headroom, and $30,000 of settled cash
    is plenty to fund it. A $5,000 (50-share) SGOV buy is BOTH locally tracked
    in ``broker._pending_sweep_buy_notional`` AND reported by the caller
    (``open_order_notional=5_000.0`` with its id in
    ``reserved_buy_order_ids``), so the venue's open book lists it too.

    The dedup skipped that clip from the CASH reserve (correct: the caller's
    number already counts it) and the venue loop skipped it again because its
    id is in ``local_ids`` -- leaving ``reserved_sgov_buy_notional`` at 0.0.
    The SGOV cap then looked entirely free and the sweep bought a SECOND
    50-share clip: $85,000 of treasury commitment against an $80,000 cap.
    """
    venue_buy = {
        "id": "broker-sgov-1",
        "order_id": "broker-sgov-1",
        "client_order_id": "sweep-buy-1",
        "symbol": config.SWEEP_SYMBOL,
        "side": "buy",
        "qty": 50,
        "limit_price": 100.0,
    }
    positions = [
        {"symbol": config.SWEEP_SYMBOL, "qty": 700, "market_value": 70_000.0}
    ]
    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    broker = _sweep_book_broker([venue_buy], cash=30_000.0)
    # The adapter's OWN record of the same clip: 50 shares worth $5,000.
    broker._pending_sweep_buy_notional = {
        "sweep-buy-1": {
            "notional": 5_000.0,
            "position_value_at_submit": 70_000.0,
            "position_qty_at_submit": 700.0,
            "order_qty": 50,
            "submitted_at": NOW_OPEN,
        }
    }

    execution = execute_sweep_after_entries(
        broker=broker,
        now=NOW_OPEN,
        submit=_submit,
        equity=100_000.0,
        positions=positions,
        open_order_notional=5_000.0,
        reserved_buy_order_ids={"sweep-buy-1"},
        market_open=True,
    )
    plan = execution.plan
    # The clip is reserved ONCE in CASH (the caller already counted it) ...
    assert plan.order_reserve == pytest.approx(5_000.0)
    assert plan.action == "buy"
    assert plan.quantity == 50, (
        "the resting $5,000 clip must consume the SGOV cap, not look free"
    )
    assert plan.notional == pytest.approx(5_000.0)
    # ... and the $80,000 cap is never exceeded: $70,000 held + $5,000 resting
    # + $5,000 new == $80,000. Without the fix the cap was charged $0 and the
    # sweep bought 100 shares ($85,000 of commitment).
    committed = 70_000.0 + 5_000.0 + float(plan.notional or 0.0)
    assert committed <= 80_000.0 + 1e-9
    assert plan.quantity != 100
    assert len(submitted) == 1
    assert getattr(submitted[0], "quantity", None) == 50


# ---------------------------------------------------------------------------
# 14. Sub-task 0B-8: fresh-quote marks, proven quantities, retryable refusals.
# ---------------------------------------------------------------------------


def test_a_stale_current_price_never_under_values_a_quoted_holding() -> None:
    """Fix 1: the mark is ``qty x max(current_price, fresh quote mid)``.

    75 SGOV shares carrying a stale ``current_price = 50.0`` against a fresh
    $100.00 quote are worth $7,500. Marking them at the stale row price
    ($3,750) minted $4,250 of fake headroom under the $8,000 cap and bought 42
    shares through it; the proven value allows at most 5.
    """
    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    class _Broker:
        def get_withdrawable_cash(self):
            return 8_000.0

        def get_quote(self, symbol):
            return _sgov_book(100.0)

        def list_open_orders(self):
            return []

    stale = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=10_000.0,
        positions=[
            {
                "symbol": config.SWEEP_SYMBOL,
                "qty": 75,
                "current_price": 50.0,  # stale row mark: NOT the live price
            }
        ],
        market_open=True,
    )
    assert stale.plan.action == "buy"
    assert stale.plan.quantity == 5  # $500 of remaining cap at $100
    assert stale.plan.quantity != 42  # the size the stale $50 mark minted
    assert stale.submitted is True and len(submitted) == 1

    # The helper itself marks the row at the FRESH quote, never the row price.
    assert treasury_sweep._treasury_position_value(
        [{"symbol": config.SWEEP_SYMBOL, "qty": 75, "current_price": 50.0}],
        config.SWEEP_SYMBOL,
        quote_mid=100.0,
    ) == pytest.approx(7_500.0)
    # The larger of the two marks wins in BOTH directions: a row price above the
    # quote is not silently marked down either.
    assert treasury_sweep._treasury_position_value(
        [{"symbol": config.SWEEP_SYMBOL, "qty": 75, "current_price": 120.0}],
        config.SWEEP_SYMBOL,
        quote_mid=100.0,
    ) == pytest.approx(9_000.0)


def test_a_market_value_without_a_share_count_holds_instead_of_selling() -> None:
    """Fix 2: a dollar mark is not a proven share count.

    A ``$600`` SGOV row and a $100 quote \"imply\" 6 shares, but the row proves
    none -- selling them would open a short the account may not own. The
    adapter holds with ``position_value_unavailable`` before sizing anything.
    """
    submitted: list[object] = []

    class _Broker:
        def get_withdrawable_cash(self):
            return 0.0  # a $600 shortfall against the 5%-of-$12,000 buffer

        def get_quote(self, symbol):
            return _sgov_book(100.0)

        def list_open_orders(self):
            return []

    unproven = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=12_000.0,
        positions=[{"symbol": config.SWEEP_SYMBOL, "market_value": 600.0}],
        market_open=True,
    )
    assert unproven.plan.action == "hold"
    assert unproven.plan.reasons == ("position_value_unavailable",)
    assert unproven.plan.quantity == 0 and unproven.plan.notional == 0.0
    assert unproven.intent is None and unproven.submitted is False
    assert submitted == []  # never the 6 shares the mark would invent

    # Dividing the mark by a price is NOT fill evidence: the helper returns
    # UNKNOWN for a mark-only row, never an inferred quantity.
    assert (
        treasury_sweep._treasury_position_quantity(
            [
                {
                    "symbol": config.SWEEP_SYMBOL,
                    "market_value": 600.0,
                    "current_price": 100.0,
                }
            ],
            config.SWEEP_SYMBOL,
        )
        is None
    )

    # A row WITH an explicit share count proves the holding and still sells, so
    # the hold above is about the missing count, not a broken sell path.
    proven = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=12_000.0,
        positions=[{"symbol": config.SWEEP_SYMBOL, "qty": 6, "market_value": 600.0}],
        market_open=True,
    )
    assert proven.plan.action == "sell"
    assert proven.plan.quantity == 6
    assert proven.submitted is True and len(submitted) == 1


def test_a_refused_submission_leaves_the_same_pass_retryable() -> None:
    """Clean refusals release the dedup key; ambiguous outcomes stay reserved.

    ``plan_sweep`` records a pass's BUY signature the moment it returns ``buy``.
    A submission the caller CLEANLY refused (``submit`` returning ``False`` with
    an empty venue book, or no callback at all) never reached the venue, so the
    signature must be discarded: otherwise every retry in the SAME pass is
    answered with ``already_swept_this_pass`` and the idle cash is never swept.
    A submission that RAISED (timeout) or returned ``False`` while the venue's
    book shows the order is AMBIGUOUS -- it may be live -- so it must block a
    second buy in the same pass, even if the quote timestamp moves.
    """

    class _Broker:
        def __init__(self, *, open_orders=None, quote_stamp=None):
            self._open_orders = open_orders or []
            self.quote_stamp = quote_stamp

        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            book = _sgov_book(100.0)
            if self.quote_stamp is not None:
                # A dated quote carries its stamp, not a stated age: the lead
                # tolerance must advance the decision clock to the stamp.
                book.pop("quote_age_seconds", None)
                book["timestamp"] = self.quote_stamp
            return book

        def list_open_orders(self):
            return list(self._open_orders)

    def _run(submit, broker=None):
        return execute_sweep_after_entries(
            broker=broker or _Broker(),
            now=NOW_OPEN,
            submit=submit,
            equity=EQUITY,
            positions=[],
            market_open=True,
        )

    submitted: list[object] = []

    def _accept(intent):
        submitted.append(intent)
        return "broker-id"

    # 1. ``submit`` CLEANLY REFUSES the order (a falsy return, empty book).
    refused = _run(lambda intent: False)
    assert refused.plan.action == "buy" and refused.plan.quantity == 5
    assert refused.intent is not None and refused.submitted is False
    retried = _run(_accept)
    assert retried.plan.action == "buy"
    assert retried.plan.quantity == 5  # the SAME rotation, not a dedup hold
    assert retried.submitted is True
    assert len(submitted) == 1

    # 2. There is no ``submit`` callback at all (``submit=None``).
    reset_sweep_idempotency_state()
    missing = _run(None)
    assert missing.plan.action == "buy" and missing.plan.quantity == 5
    assert missing.intent is not None and missing.submitted is False
    retried_without_callback = _run(_accept)
    assert retried_without_callback.plan.action == "buy"
    assert retried_without_callback.submitted is True
    assert len(submitted) == 2

    # 3. ``submit`` RAISES (e.g. a network timeout AFTER the venue may have
    #    accepted the order): AMBIGUOUS -- it may be live -- so a second buy in
    #    the SAME pass is blocked even when the quote timestamp moves.
    reset_sweep_idempotency_state()

    def _boom(intent):
        raise TimeoutError("venue timeout")

    ambiguous_broker = _Broker(quote_stamp=NOW_OPEN + timedelta(seconds=2))
    raised = _run(_boom, broker=ambiguous_broker)
    assert raised.plan.action == "buy"
    assert raised.intent is not None and raised.submitted is False

    # The quote stamp moves 3 seconds further ahead; the pass clock does not.
    ambiguous_broker.quote_stamp = NOW_OPEN + timedelta(seconds=5)
    retried_after_raise = _run(_accept, broker=ambiguous_broker)
    assert retried_after_raise.plan.action == "hold"
    assert retried_after_raise.plan.reasons == ("already_swept_this_pass",)
    assert retried_after_raise.submitted is False
    assert len(submitted) == 2  # the ambiguous order was never "accepted"

    # 4. ``submit`` returns ``False`` CLEANLY but the venue's open book shows
    #    the order: also AMBIGUOUS, so the same pass cannot buy twice.
    reset_sweep_idempotency_state()
    false_broker = _Broker(quote_stamp=NOW_OPEN + timedelta(seconds=2))

    def _refuse_but_order_is_open(intent):
        false_broker._open_orders = [
            {
                "id": "venue-order-1",
                "client_order_id": intent.client_order_id,
                "symbol": intent.symbol,
                "side": intent.side,
                "qty": intent.quantity,
                "limit_price": intent.limit_price,
            }
        ]
        return False

    refused_but_live = _run(_refuse_but_order_is_open, broker=false_broker)
    assert refused_but_live.plan.action == "buy"
    assert refused_but_live.intent is not None
    assert refused_but_live.submitted is False

    false_broker.quote_stamp = NOW_OPEN + timedelta(seconds=5)
    retried_after_false = _run(_accept, broker=false_broker)
    assert retried_after_false.plan.action == "hold"
    assert retried_after_false.plan.reasons == ("already_swept_this_pass",)
    assert retried_after_false.submitted is False
    assert len(submitted) == 2

    # 5. A SUBMITTED buy still dedups within the pass: the release only covers
    #    a submission that was cleanly refused.
    reset_sweep_idempotency_state()
    broker = _Broker()
    first = _run(_accept, broker=broker)
    assert first.plan.action == "buy" and first.submitted is True
    duplicate = _run(_accept, broker=broker)
    assert duplicate.plan.action == "hold"
    assert duplicate.plan.reasons == ("already_swept_this_pass",)
    assert duplicate.submitted is False
    assert len(submitted) == 3  # one clip per submitted pass


def test_a_broker_quote_leading_the_pass_by_31_seconds_is_accepted() -> None:
    """A 31s pass is normal across a rate-limited 32-symbol universe.

    The quote-lead tolerance is the data-staleness budget
    (``MAX_DATA_STALENESS_SECONDS``, 900s), so a broker quote stamped 31 seconds
    after the pass clock is the broker's own read time: the decision clock
    advances to it and the rotation proceeds instead of holding with
    ``stale_quote``. The caller's pass-start ``now`` remains the idempotency
    key, so a second identical pass still cannot double-buy.
    """
    submitted: list[object] = []

    class _Broker:
        def __init__(self, stamp):
            self.stamp = stamp

        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": self.stamp}

        def list_open_orders(self):
            return []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    stamped_at = NOW_OPEN + timedelta(seconds=31)
    execution = execute_sweep_after_entries(
        broker=_Broker(stamped_at),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert execution.plan.action == "buy"
    assert execution.plan.quantity == 5
    # The plan and the order are stamped with the QUOTE's time, so the audit
    # trail never claims a decision made before its evidence existed.
    assert execution.plan.as_of == stamped_at
    assert execution.intent is not None
    assert execution.intent.decision_time == stamped_at
    assert execution.submitted is True
    assert len(submitted) == 1


def test_portfolio_manager_preserves_a_sweep_client_order_id(tmp_path) -> None:
    """A deterministic sweep ``client_order_id`` survives order submission.

    ``SweepOrderIntent.client_order_id`` is the reconciliation key a caller uses
    to detect a duplicate or a lost acknowledgement. ``PortfolioManager`` used
    to mint a fresh UUID on every submission, so the venue never saw the id the
    sweep planner issued. It must preserve a caller-supplied id and only mint a
    UUID when the intent has none.
    """

    class _Broker:
        def __init__(self):
            self.submitted: list[tuple[object, str]] = []

        def submit_order_intent(self, intent, client_order_id):
            self.submitted.append((intent, client_order_id))
            return "broker-order-id"

        def get_withdrawable_cash(self):
            return 10_000.0

        def get_all_positions(self):
            return []

    broker = _Broker()
    pm = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "portfolio_state.json"),
        orders_log_path=str(tmp_path / "orders_log.csv"),
        fills_log_path=str(tmp_path / "fills_log.csv"),
    )

    def _intent(*, client_order_id=None) -> SimpleNamespace:
        payload = {
            "symbol": "SGOV",
            "side": "buy",
            "quantity": 5,
            "order_style": "limit",
            "limit_price": 100.0,
            "reduce_only": False,
            "reference_price": 100.0,
            "decision_time": NOW_OPEN,
            "reason": "sgov_sweep:test",
        }
        if client_order_id is not None:
            payload["client_order_id"] = client_order_id
        return SimpleNamespace(**payload)

    # A caller-supplied id is preserved verbatim.
    supplied = _intent(client_order_id="sweep-pass-20260105")
    assert pm.submit_order_intent(supplied) == "broker-order-id"
    assert broker.submitted == [(supplied, "sweep-pass-20260105")]

    # An intent WITHOUT an id still gets a freshly minted UUID.
    broker.submitted.clear()
    anonymous = _intent()
    assert pm.submit_order_intent(anonymous) == "broker-order-id"
    assert len(broker.submitted) == 1
    _, generated_cid = broker.submitted[0]
    assert generated_cid
    assert generated_cid != "sweep-pass-20260105"


# ---------------------------------------------------------------------------
# 0B-10: a swallowed venue timeout is NOT a refusal, a quote is only fresh
# against BOTH clocks, a pass cannot cross a close, and an expired prior-session
# DAY clip stops reserving today's cash.
# ---------------------------------------------------------------------------


def test_a_broker_timeout_marks_the_submission_ambiguous_and_blocks_a_second_buy(
    monkeypatch, tmp_path
) -> None:
    """``Broker.submit_order_intent`` timeout end-to-end: reserve, never re-buy.

    A timeout AFTER the venue accepted the order is the worst case for the
    sweep: the broker swallows the exception and returns ``None`` (exactly like
    a clean local refusal) and ``list_open_orders()`` is still empty because the
    venue book lags. Reading that as "nothing was sent" released the BUY dedup
    key and let a second pass in the SAME session buy the same cash again.

    Both real adapters must instead report the ambiguity
    (``last_submit_ambiguous()``), and the sweep must reserve the clip and hold:
    ``Broker.submit_order_intent`` (this case) and
    ``PortfolioManager.submit_order_intent`` (the next one).
    """
    from tests.test_broker import (
        FakeQuote,
        FakeStockHistoricalDataClient,
        FakeTradingClient,
        _broker,
        _point_config_at_a_valid_ledger,
    )

    broker = _broker(monkeypatch)
    # A real Broker always has a ledger accessor: without readable books the
    # sweep would hold on settlement before it ever reached the submission.
    _point_config_at_a_valid_ledger(monkeypatch, tmp_path)
    FakeTradingClient.account_payload = SimpleNamespace(
        cash="1000.00", unsettled_funds="0.00"
    )
    # The venue accepted nothing we can read back: submit raises a timeout and
    # the open book is (still) empty.
    FakeTradingClient.fail_on = {"submit"}
    FakeTradingClient.orders_payload = []

    now = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)  # 10:00 ET
    FakeStockHistoricalDataClient.quote_payload = FakeQuote(
        bid_price="99.99",
        ask_price="100.01",
        timestamp=(now + timedelta(seconds=2)).isoformat(),
    )

    def _submit(intent):
        # The sweep calls ``submit(intent)``; the real adapter takes the
        # deterministic client order id as its second argument.
        return broker.submit_order_intent(intent, intent.client_order_id)

    first = execute_sweep_after_entries(
        broker=broker,
        now=now,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert first.plan.action == "buy" and first.plan.quantity == 5
    assert first.intent is not None
    # The venue call raised: no id, but the order may be LIVE.
    assert first.submitted is False
    assert broker.last_submit_ambiguous() is True
    assert broker.list_open_orders() == []
    # ... and the clip is reserved anyway, so a second pass cannot re-buy.
    assert first.plan.order_reserve == 0.0  # planning reserve, not the outcome
    assert treasury_sweep._pending_sweep_buy_notional(
        broker, config.SWEEP_SYMBOL, position_qty=0.0, now=now
    ) == pytest.approx(first.intent.notional)

    # The quote timestamp MOVES forward; the pass clock does not.
    FakeStockHistoricalDataClient.quote_payload = FakeQuote(
        bid_price="99.99",
        ask_price="100.01",
        timestamp=(now + timedelta(seconds=5)).isoformat(),
    )
    second = execute_sweep_after_entries(
        broker=broker,
        now=now,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert second.plan.action == "hold"
    assert second.plan.reasons == ("already_swept_this_pass",)
    assert second.submitted is False


def test_a_portfolio_manager_timeout_marks_the_submission_ambiguous(tmp_path) -> None:
    """``PortfolioManager.submit_order_intent`` timeout end-to-end: same contract.

    The portfolio manager is the DUAL-ENGINE submit callback. Its broker raises
    a timeout, and its own ``_broker_submit`` swallows it into ``None``. The
    sweep must still see the ambiguity -- the callback is a BOUND METHOD, so the
    verdict lives on ``submit.__self__`` -- reserve the clip, and refuse to buy
    again in the same session even though the quote timestamp moved.
    """

    class _TimingOutBroker:
        def __init__(self):
            self.quote_stamp = datetime(2026, 6, 1, 14, 0, 2, tzinfo=timezone.utc)
            self.attempts = 0

        def submit_order_intent(self, intent, client_order_id):
            self.attempts += 1
            raise TimeoutError("venue timeout after acceptance")

        def get_withdrawable_cash(self):
            return 1_000.0

        def get_all_positions(self):
            return []

        def list_open_orders(self):
            return []

        def get_quote(self, symbol):
            return {
                "bid": 99.99,
                "ask": 100.01,
                "timestamp": self.quote_stamp,
            }

    broker = _TimingOutBroker()
    pm = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "portfolio_state.json"),
        orders_log_path=str(tmp_path / "orders_log.csv"),
        fills_log_path=str(tmp_path / "fills_log.csv"),
    )
    now = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)

    first = execute_sweep_after_entries(
        broker=broker,
        now=now,
        submit=pm.submit_order_intent,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert first.plan.action == "buy" and first.plan.quantity == 5
    assert first.submitted is False
    # The raise was swallowed into ``None``, but both layers say it is ambiguous.
    assert pm.last_submit_ambiguous() is True
    assert broker._last_submit_ambiguous is True
    assert broker.attempts == 1
    assert broker.list_open_orders() == []

    broker.quote_stamp = datetime(2026, 6, 1, 14, 0, 5, tzinfo=timezone.utc)
    second = execute_sweep_after_entries(
        broker=broker,
        now=now,
        submit=pm.submit_order_intent,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert second.plan.action == "hold"
    assert second.plan.reasons == ("already_swept_this_pass",)
    assert second.submitted is False
    assert broker.attempts == 1  # the ambiguous clip was never re-submitted


def test_a_quote_that_only_leads_a_stale_pass_clock_is_stale_against_wall_time() -> (
    None
):
    """I5: a quote is fresh against the WALL clock, not just the pass clock.

    A pass that started an hour ago (a hung entry pass, a retried tick) whose
    broker read stamps the book ``now + 31s`` looks like a legitimate 31-second
    lead to the pass clock -- but that book is 3,569 seconds old right now. The
    lead tolerance must not launder an hour-old quote into a fresh one.
    """
    submitted: list[object] = []
    wall_now = datetime.now(timezone.utc)
    pass_start = wall_now - timedelta(seconds=3_600)
    quote_stamp = pass_start + timedelta(seconds=31)  # == wall_now - 3,569s
    assert pass_start < quote_stamp
    assert (wall_now - quote_stamp).total_seconds() > config.MAX_DATA_STALENESS_SECONDS

    class _Broker:
        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": quote_stamp}

        def list_open_orders(self):
            return []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    execution = execute_sweep_after_entries(
        broker=_Broker(),
        now=pass_start,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert execution.plan.action == "hold"
    assert execution.plan.reasons == ("stale_quote",)
    assert execution.intent is None and execution.submitted is False
    assert submitted == []


def test_a_pass_cannot_cross_a_13_00_et_early_close_with_a_stale_market_open() -> None:
    """A ``market_open=True`` snapshot cannot authorize an order after the close.

    2026-07-02 is a 13:00 ET early close (July 4 falls on a Saturday). A pass
    that began 12:59:30 ET with ``market_open=True`` legitimately read a book
    31 seconds later -- but that book is stamped 13:00:01 ET, AFTER the close.
    The advanced decision clock must re-check the session and hold, and the pure
    planner must refuse the same stale flag on its own.
    """
    pass_start = datetime(2026, 7, 2, 12, 59, 30, tzinfo=treasury_sweep.MARKET_TIMEZONE)
    quote_stamp = datetime(
        2026, 7, 2, 13, 0, 1, tzinfo=treasury_sweep.MARKET_TIMEZONE
    )
    # Preconditions: the pass began inside the session, the quote did not.
    assert is_equity_market_open(pass_start) is True
    assert is_equity_market_open(quote_stamp) is False
    assert market_session(pass_start.date()) == (time(9, 30), time(13, 0))

    submitted: list[object] = []

    class _Broker:
        def get_withdrawable_cash(self):
            return 1_000.0

        def get_quote(self, symbol):
            return {"bid": 99.99, "ask": 100.01, "timestamp": quote_stamp}

        def list_open_orders(self):
            return []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    execution = execute_sweep_after_entries(
        broker=_Broker(),
        now=pass_start,
        submit=_submit,
        equity=EQUITY,
        positions=[],
        market_open=True,  # captured before the close, stale by the time we price
    )
    assert execution.plan.action == "hold"
    assert execution.plan.reasons == ("outside_market_hours",)
    assert execution.intent is None and execution.submitted is False
    assert submitted == []

    # The pure planner refuses the same stale flag without any adapter help.
    direct = plan_sweep(
        settled_cash=1_000.0,
        equity=EQUITY,
        market_open=True,
        now=quote_stamp,
        **quoted(PRICE),
    )
    assert direct.action == "hold"
    assert direct.reasons == ("outside_market_hours",)

    # A pre-close decision on the SAME day is still a legal rotation.
    pre_close = plan_sweep(
        settled_cash=1_000.0,
        equity=EQUITY,
        market_open=True,
        now=pass_start,
        **quoted(PRICE),
    )
    assert pre_close.action == "buy"


def test_an_expired_prior_session_day_buy_stops_reserving_todays_cash() -> None:
    """A DAY clip from an earlier session cannot fill, so it cannot reserve cash.

    D1 (2026-07-01, 11:00 ET) submitted a 4-share BUY that never filled. On D2
    (2026-07-02) the venue's open book no longer lists it: a DAY order expired at
    the close, so the $400 it reserved is free again. Retiring it must need
    POSITIVE evidence though -- a readable open book that does not contain it --
    so the same registry still reserves while the clip is listed, and while it
    was submitted on the SAME New York date.
    """
    d1 = datetime(2026, 7, 1, 15, 0, tzinfo=timezone.utc)  # 11:00 ET on D1
    d2 = datetime(2026, 7, 2, 14, 0, tzinfo=timezone.utc)  # 10:00 ET on D2
    assert d1.astimezone(treasury_sweep.MARKET_TIMEZONE).date() < d2.astimezone(
        treasury_sweep.MARKET_TIMEZONE
    ).date()

    def _broker(*, open_orders, submitted_at):
        class _Broker:
            def __init__(self):
                self._pending_sweep_buy_notional = {
                    "sweep-d1-pass": {
                        "notional": 400.0,
                        "position_value_at_submit": 0.0,
                        "position_qty_at_submit": 0.0,
                        "order_qty": 4,
                        "submitted_at": submitted_at,
                    }
                }
                self._open_orders = open_orders

            def get_withdrawable_cash(self):
                return 1_000.0

            def list_open_orders(self):
                return list(self._open_orders)

        return _Broker()

    def _run(broker):
        return execute_sweep_after_entries(
            broker=broker,
            now=d2,
            submit=lambda intent: "broker-id",
            equity=EQUITY,
            positions=[],
            market_open=True,
            # The adapter spells the caller-supplied book differently from the
            # planner, and an explicit age is required (F4): no implicit 0s.
            sgov_price=PRICE,
            sgov_bid=quoted(PRICE)["sgov_bid"],
            sgov_ask=quoted(PRICE)["sgov_ask"],
            sgov_quote_age_seconds=0.0,
        )

    # 1. D1 clip, absent from D2's open book -> pruned, D2 sweeps in full.
    reset_sweep_idempotency_state()
    expired = _run(_broker(open_orders=[], submitted_at=d1))
    assert expired.plan.action == "buy"
    assert expired.plan.quantity == 5  # $500 investable, nothing reserved
    assert expired.plan.order_reserve == 0.0
    assert expired.submitted is True

    # 2. The SAME D1 clip still listed at the venue -> still reserves $400.
    reset_sweep_idempotency_state()
    still_open = _run(
        _broker(
            open_orders=[
                {
                    "id": "venue-d1-order",
                    "client_order_id": "sweep-d1-pass",
                    "symbol": config.SWEEP_SYMBOL,
                    "side": "buy",
                    "qty": 4,
                    "limit_price": 100.0,
                }
            ],
            submitted_at=d1,
        )
    )
    assert still_open.plan.action == "buy"
    assert still_open.plan.quantity == 1  # only the remaining $100 is sweepable
    assert still_open.plan.order_reserve == 400.0

    # 3. A clip submitted TODAY and absent from the book is NOT retired: only a
    #    prior SESSION proves a DAY order expired.
    reset_sweep_idempotency_state()
    same_day = _run(_broker(open_orders=[], submitted_at=d2))
    assert same_day.plan.action == "buy"
    assert same_day.plan.quantity == 1
    assert same_day.plan.order_reserve == 400.0


# ---------------------------------------------------------------------------
# 11. Sub-task 0B-11 (SPEC-W2-05): stated-age aliases, ambiguous strategy buys,
#     wall-clock freshness and the session re-check on EVERY day
# ---------------------------------------------------------------------------


class _QuoteBroker:
    """Minimal settlement + timestamped-quote double (SPEC-W2-05 I1/I5)."""

    def __init__(self, quote: dict | None = None, *, settled_cash: float = 1_000.0):
        self._quote = quote
        self._settled_cash = settled_cash

    def get_withdrawable_cash(self) -> float:
        return self._settled_cash

    def get_quote(self, symbol: str):
        return self._quote

    def get_all_positions(self) -> list:
        return []

    def list_open_orders(self) -> list:
        return []


def test_resolve_broker_sgov_quote_charges_every_stated_age_alias() -> None:
    """SPEC-W2-05: ``{"quote_age_seconds": 0, "age_seconds": 7200}`` is stale.

    ``_quote_field`` stopped at the FIRST stated-age alias, so a broker payload
    that stated a flattering ``0`` next to an honest ``age_seconds=7200`` was
    priced as brand new. Every present alias is evidence; the stalest governs,
    a negative leg vetoes the payload, and a present-but-non-finite alias is
    unprovable (``stale_quote``), never "not stated".
    """
    now = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)  # 10:00 ET

    _bid, _ask, age, reason, _as_of = treasury_sweep._resolve_broker_sgov_quote(
        _QuoteBroker({"bid": 99.99, "ask": 100.01, "quote_age_seconds": 0, "age_seconds": 7200}),
        config.SWEEP_SYMBOL,
        now=now,
        max_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS),
    )
    assert reason == "stale_quote"
    assert age == pytest.approx(7200.0)

    # Alias order is irrelevant: the honest leg wins either way.
    _b, _a, age, reason, _as_of = treasury_sweep._resolve_broker_sgov_quote(
        _QuoteBroker({"bid": 99.99, "ask": 100.01, "age_seconds": 7200, "quote_age_seconds": 0}),
        config.SWEEP_SYMBOL,
        now=now,
        max_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS),
    )
    assert reason == "stale_quote" and age == pytest.approx(7200.0)

    # A negative leg vetoes the payload; a NaN leg is unprovable.
    _b, _a, age, reason, _as_of = treasury_sweep._resolve_broker_sgov_quote(
        _QuoteBroker({"bid": 99.99, "ask": 100.01, "quote_age_seconds": -5, "age_seconds": 1}),
        config.SWEEP_SYMBOL,
        now=now,
        max_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS),
    )
    assert reason == "stale_quote" and age is not None and age < 0.0
    assert (
        treasury_sweep._resolve_broker_sgov_quote(
            _QuoteBroker(
                {"bid": 99.99, "ask": 100.01, "quote_age_seconds": 0, "age_seconds": float("nan")}
            ),
            config.SWEEP_SYMBOL,
            now=now,
            max_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS),
        )[3]
        == "stale_quote"
    )

    # BOTH aliases fresh stays fresh: this is not a blanket refusal.
    _b, _a, age, reason, _as_of = treasury_sweep._resolve_broker_sgov_quote(
        _QuoteBroker({"bid": 99.99, "ask": 100.01, "quote_age_seconds": 0, "age_seconds": 1}),
        config.SWEEP_SYMBOL,
        now=now,
        max_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS),
    )
    assert reason is None and age == pytest.approx(1.0)


def test_a_contradictory_stated_age_alias_holds_the_sweep() -> None:
    """SPEC-W2-05 end-to-end: the sweep holds with ``stale_quote``, no order."""
    submitted: list[object] = []
    broker = _QuoteBroker(
        {
            "bid": 99.99,
            "ask": 100.01,
            "quote_age_seconds": 0,
            "age_seconds": 7200,
        }
    )
    execution = execute_sweep_after_entries(
        broker=broker,
        now=datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc),
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert execution.plan.action == "hold"
    assert execution.plan.reasons == ("stale_quote",)
    assert execution.intent is None and execution.submitted is False
    assert submitted == []


def test_effective_quote_age_charges_every_stated_alias() -> None:
    """SPEC-W2-05: the tactical feature row's stated-age aliases are ALL read."""
    from src.tactical_executor import _effective_quote_age_seconds

    assert _effective_quote_age_seconds(
        {"quote_age_seconds": 0.0, "age_seconds": 7200.0}, 0.0
    ) == pytest.approx(7200.0)
    assert _effective_quote_age_seconds(
        {"age_seconds": 7200.0, "quote_age_seconds": 0.0}, 0.0
    ) == pytest.approx(7200.0)
    # The STALEST leg of every stated alias AND the price age governs.
    assert _effective_quote_age_seconds(
        {"quote_age_seconds": 0.0, "age_seconds": 30.0}, 120.0
    ) == pytest.approx(120.0)
    # A negative stated leg still fails closed.
    negative = _effective_quote_age_seconds(
        {"quote_age_seconds": -5.0, "age_seconds": 7200.0}, 0.0
    )
    assert negative is not None and negative < 0.0
    # A present-but-non-finite alias is unprovable, never "not stated".
    assert (
        _effective_quote_age_seconds(
            {"quote_age_seconds": 0.0, "age_seconds": float("nan")}, 0.0
        )
        is None
    )
    # Neither alias stated is still an UNKNOWN age.
    assert _effective_quote_age_seconds({"bid": 99.99, "ask": 100.01}, 0.0) is None


class _AmbiguousStrategyBuyBroker(_TelemetryBroker):
    """Venue double whose strategy BUY times out AFTER a possible acceptance.

    ``PortfolioManager._broker_submit`` catches the raise, marks the submission
    AMBIGUOUS and reports no broker order id -- exactly like a real adapter, and
    exactly what used to release the cash reservation.
    """

    def __init__(self) -> None:
        super().__init__(equity=1_000.0, cash=1_000.0, positions=[])
        self.attempts: list[str] = []

    def submit_order_intent(self, intent, client_order_id):
        self.attempts.append(str(getattr(intent, "symbol", "")))
        raise TimeoutError("venue timeout after acceptance")

    def get_withdrawable_cash(self) -> float:
        return 1_000.0

    def get_quote(self, symbol: str) -> dict:
        return {"bid": 99.99, "ask": 100.01, "quote_age_seconds": 0.0}

    def list_open_orders(self) -> list:
        return []


class _RefusingEntryBroker(_AmbiguousStrategyBuyBroker):
    """Venue double that CLEANLY refuses the strategy buy (nothing was sent)."""

    def submit_order_intent(self, intent, client_order_id):
        self.attempts.append(str(getattr(intent, "symbol", "")))
        return None


def _run_entry_pass_with_ambiguous_buy(root, *, ambiguous: bool):
    """One REAL ``run_once`` pass whose ``AAPL`` strategy buy times out."""
    run_now = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)  # Monday, 10:00 ET
    assert is_equity_market_open(run_now)
    root.mkdir(parents=True, exist_ok=True)
    broker = (
        _AmbiguousStrategyBuyBroker()
        if ambiguous
        else _RefusingEntryBroker()
    )
    matrix = AllocationMatrix(
        as_of=run_now,
        rows={"AAPL": _target("AAPL", 0.1, as_of=run_now)},
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )
    executor, pm, _risk = _executor(
        root,
        broker,
        matrix,
        {"AAPL": 100.0},
        prime_telemetry=False,
        # SPEC-W7-01 reviewer B1: the entry gate is aged by the equity bar.
        records=[_fresh_equity_record(run_now)],
    )
    # A complete 24h window for the REAL pass: anchor exactly 24h before it.
    _write_curve(executor.equity_curve_path, [(run_now - timedelta(hours=24), 1_000.0)])
    # Warm the allocation: ``run_once`` ages it inside risk metrics BEFORE its
    # refresh step, so a cold executor would freeze entries on data staleness
    # and this pass would have no entry to prove (same as the ordering test).
    executor.refresh_allocation_if_due(now=run_now)
    submitted = executor.run_once(now=run_now)
    return broker, pm, executor, submitted


def test_an_ambiguous_strategy_buy_reserves_its_notional_for_the_sweep(
    tmp_path,
) -> None:
    """SPEC-W2-05 I1: a timed-out ``AAPL`` buy still reserves the SGOV sweep's cash.

    ``process_symbol`` returns ``None`` when the venue times out, so the intent
    never reached ``submitted`` and was not in the pre-pass pending-buy read --
    the sweep then planned a full-size rotation over cash a possibly-LIVE entry
    still needed. The portfolio manager's durable map now records the ambiguous
    clip, and the sweep re-reads it AFTER the symbol loop.

    A clean (non-ambiguous) refusal is the control: it commits nothing, so its
    sweep starts from strictly more SETTLED cash. Both passes are CAP-bound here
    ($1,000 equity * 80% == $800 == 8 shares), and SPEC-W2-05 / Sub-task 0A-9
    says only a TREASURY commitment may consume that cap -- an ``AAPL`` clip
    consumes cash, not SGOV headroom -- so the withholding is proven on the cash
    side (``settled_cash - operating_buffer - order_reserve``), not by a smaller
    order.
    """
    broker, pm, executor, submitted = _run_entry_pass_with_ambiguous_buy(
        tmp_path / "ambiguous", ambiguous=True
    )

    # The strategy buy was attempted and failed AMBIGUOUSLY.
    assert broker.attempts[0] == "AAPL"  # the strategy entry, then the sweep
    assert pm.last_submit_ambiguous() is True
    assert [intent for intent in submitted if intent.symbol == "AAPL"] == []

    # ... yet its cash is still committed, deduplicated and symbol-tagged.
    reserved = pm._pending_buy_notional
    assert reserved, "the ambiguous strategy buy was not recorded as pending"
    assert "AAPL" in {entry["symbol"] for entry in reserved.values()}
    committed = pm.pending_buy_notional_total(
        exclude_symbols=(config.SWEEP_SYMBOL,)
    )
    assert committed > 0.0

    # ... and the SGOV sweep reserved exactly that cash as open-order notional.
    plan = executor._last_sweep_plan
    assert plan is not None
    assert plan.action == "buy"
    assert plan.order_reserve == pytest.approx(committed)

    # CONTROL: the identical pass with a clean refusal reserves nothing.
    clean_broker, clean_pm, clean_executor, _clean_submitted = (
        _run_entry_pass_with_ambiguous_buy(tmp_path / "clean", ambiguous=False)
    )
    assert clean_broker.attempts[0] == "AAPL"
    assert clean_pm.last_submit_ambiguous() is False
    assert clean_pm.pending_buy_notional_total(
        exclude_symbols=(config.SWEEP_SYMBOL,)
    ) == 0.0
    clean_plan = clean_executor._last_sweep_plan
    assert clean_plan is not None and clean_plan.action == "buy"
    assert clean_plan.order_reserve == 0.0
    # The ambiguous entry's dollars are genuinely withheld from the rotation's
    # SPENDABLE CASH base ...
    ambiguous_spendable = plan.settled_cash - plan.operating_buffer - plan.order_reserve
    clean_spendable = (
        clean_plan.settled_cash - clean_plan.operating_buffer - clean_plan.order_reserve
    )
    assert plan.order_reserve == pytest.approx(committed)
    assert ambiguous_spendable == pytest.approx(clean_spendable - committed)
    assert ambiguous_spendable < clean_spendable
    # ... but a non-treasury (``AAPL``) clip does NOT consume SGOV headroom
    # (Sub-task 0A-9), and ``execute_sweep_after_entries`` now proves the SGOV
    # share of the reserve as a concrete ``0.0`` instead of leaving the planner
    # to guess (Sub-task 0B-13). Both passes are cap-bound, so both rotate the
    # full 8-share clip: charging the ``AAPL`` reserve to the cap as well would
    # starve the sleeve by a share for no allocation reason.
    assert plan.quantity == clean_plan.quantity == 8
    assert plan.notional == clean_plan.notional == 800.0


def test_a_quote_stamped_at_an_hour_old_pass_clock_is_stale_against_wall_time() -> (
    None
):
    """SPEC-W2-05 I5/I6: the pass clock being an hour old proves nothing about now.

    A probe whose ``now`` is an hour behind wall time and whose book is stamped
    AT that ``now`` looks 0s old to the pass clock -- but that book is 3,600
    seconds old right now. The wall-clock cross-check must catch it.
    """
    wall_now = datetime.now(timezone.utc)
    pass_start = wall_now - timedelta(seconds=3_600)
    quote_stamp = pass_start  # == now: the lead branch never ran
    assert (wall_now - quote_stamp).total_seconds() > config.MAX_DATA_STALENESS_SECONDS

    submitted: list[object] = []
    execution = execute_sweep_after_entries(
        broker=_QuoteBroker(
            {"bid": 99.99, "ask": 100.01, "timestamp": quote_stamp}
        ),
        now=pass_start,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert execution.plan.action == "hold"
    assert execution.plan.reasons == ("stale_quote",)
    assert execution.intent is None and execution.submitted is False
    assert submitted == []


def test_a_quote_that_only_leads_a_25h_old_pass_clock_is_stale_against_wall_time() -> (
    None
):
    """SPEC-W2-05 I6: a 31s lead inside a 25-hour-old pass clock is still stale.

    The lead tolerance advances the decision clock to the broker's read time, so
    ``now + 31s`` graded 0s old against a ``now`` that is 25 hours behind wall
    time. Outside the retired 24h guard, nothing cross-checked the wall clock
    and a day-old book priced a fresh sweep.
    """
    wall_now = datetime.now(timezone.utc)
    pass_start = wall_now - timedelta(hours=25)
    quote_stamp = pass_start + timedelta(seconds=31)
    assert quote_stamp > pass_start  # a legitimate broker-lead shape
    assert treasury_sweep._QUOTE_LEAD_TOLERANCE_SECONDS >= 31.0
    assert (wall_now - quote_stamp).total_seconds() > config.MAX_DATA_STALENESS_SECONDS

    submitted: list[object] = []
    execution = execute_sweep_after_entries(
        broker=_QuoteBroker(
            {"bid": 99.99, "ask": 100.01, "timestamp": quote_stamp}
        ),
        now=pass_start,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert execution.plan.action == "hold"
    assert execution.plan.reasons == ("stale_quote",)
    assert execution.intent is None and execution.submitted is False
    assert submitted == []


def test_resolve_broker_sgov_quote_charges_every_timestamp_alias() -> None:
    """SPEC-W2-05: a fresh ``timestamp`` must not launder an ancient alias.

    ``_quote_field`` stopped at the FIRST timestamp alias, so a payload carrying
    a fresh ``timestamp`` next to a ten-day-old ``quote_timestamp`` (or
    ``quote_as_of`` / ``quote_ts`` / ``ts`` / ``as_of``) was priced as fresh. Every
    present alias is evidence, the STALEST one governs, and a present-but-
    unprovable alias fails the whole payload closed (``bid``/``ask`` withheld).
    """
    now = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)  # 10:00 ET
    fresh = now - timedelta(seconds=1)
    ancient = now - timedelta(days=10)
    max_age = float(config.MAX_DATA_STALENESS_SECONDS)

    for alias in ("quote_timestamp", "quote_as_of", "quote_ts", "ts", "as_of"):
        payload = {"bid": 99.99, "ask": 100.01, "timestamp": fresh, alias: ancient}
        _bid, _ask, age, reason, _as_of = treasury_sweep._resolve_broker_sgov_quote(
            _QuoteBroker(payload), config.SWEEP_SYMBOL, now=now, max_age_seconds=max_age
        )
        assert reason == "stale_quote", alias
        assert age == pytest.approx(10 * 86_400.0)

    # A present-but-unprovable stamp is UNPROVABLE, not "no stamp": the fresh
    # alias beside it cannot rescue the book.
    for bad in ("not-a-timestamp", datetime(2026, 6, 1, 14, 0), ""):
        payload = {
            "bid": 99.99,
            "ask": 100.01,
            "timestamp": fresh,
            "quote_timestamp": bad,
        }
        assert treasury_sweep._resolve_broker_sgov_quote(
            _QuoteBroker(payload), config.SWEEP_SYMBOL, now=now, max_age_seconds=max_age
        ) == (None, None, None, "stale_quote", now)

    # BOTH stamps fresh stays fresh: this is not a blanket refusal.
    _b, _a, age, reason, _as_of = treasury_sweep._resolve_broker_sgov_quote(
        _QuoteBroker({"bid": 99.99, "ask": 100.01, "timestamp": fresh, "quote_ts": fresh}),
        config.SWEEP_SYMBOL,
        now=now,
        max_age_seconds=max_age,
    )
    assert reason is None and age == pytest.approx(1.0)


def test_a_pass_clock_sixty_seconds_in_the_future_cannot_price_a_book() -> None:
    """SPEC-W2-05 I6: a clock-skewed probe is not evidence of freshness.

    ``_wall_clock_age_seconds`` only probed while ``now`` was AT OR BEHIND wall
    time, so a pass clock 60 seconds in the FUTURE escaped the wall-clock
    cross-check entirely: a book stamped at that future ``now`` graded 0s old
    and bought SGOV. The probe now reports a negative age, which fails closed.
    """
    wall_now = datetime.now(timezone.utc)
    future_clock = wall_now + timedelta(seconds=60)
    max_age = float(config.MAX_DATA_STALENESS_SECONDS)
    # The pass clock IS the quote's own stamp: only the wall-clock cross-check
    # can tell that this "0s old" book is stamped in the future.
    payload = {"bid": 99.99, "ask": 100.01, "quote_timestamp": future_clock}

    _bid, _ask, age, reason, _as_of = treasury_sweep._resolve_broker_sgov_quote(
        _QuoteBroker(dict(payload)),
        config.SWEEP_SYMBOL,
        now=future_clock,
        max_age_seconds=max_age,
    )
    assert reason == "stale_quote"
    assert age is not None and age < 0.0

    # ... and the end-to-end sweep holds instead of buying SGOV.
    submitted: list[object] = []
    execution = execute_sweep_after_entries(
        broker=_QuoteBroker(dict(payload)),
        now=future_clock,
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=EQUITY,
        positions=[],
        market_open=True,
    )
    assert execution.plan.action == "hold"
    assert execution.plan.reasons == ("stale_quote",)
    assert execution.intent is None and execution.submitted is False
    assert submitted == []

    # CONTROL: the same book graded by a pass clock at wall time is fresh.
    stamp = datetime.now(timezone.utc) - timedelta(seconds=1)
    control = treasury_sweep._resolve_broker_sgov_quote(
        _QuoteBroker({"bid": 99.99, "ask": 100.01, "quote_timestamp": stamp}),
        config.SWEEP_SYMBOL,
        now=datetime.now(timezone.utc),
        max_age_seconds=max_age,
    )
    assert control[3] is None


@pytest.mark.parametrize(
    "after_close",
    [
        # Winter (EST, UTC-5): 16:01 ET == 21:01 UTC on a Monday.
        datetime(2026, 1, 5, 21, 1, tzinfo=timezone.utc),
        # Summer (EDT, UTC-4): 16:01 ET == 20:01 UTC on a Monday.
        datetime(2026, 6, 1, 20, 1, tzinfo=timezone.utc),
    ],
)
def test_a_normal_day_after_the_close_holds_despite_market_open_true(
    after_close,
) -> None:
    """SPEC-W2-05: the XNYS session is re-checked on EVERY day, not just early closes.

    A ``market_open=True`` snapshot taken before the bell would otherwise
    authorize a treasury order stamped a minute after the 16:00 ET close. Only
    SCHEDULED early closes used to be re-checked, so a normal day's stale flag
    bought SGOV outside the session.
    """
    assert is_equity_market_open(after_close) is False
    # The SAME day one minute earlier is inside the session (the re-check is not
    # a blanket refusal).
    assert is_equity_market_open(after_close - timedelta(minutes=2)) is True

    plan = plan_sweep(
        settled_cash=1_000.0,
        equity=EQUITY,
        market_open=True,  # stale snapshot: taken before the bell
        now=after_close,
        **quoted(),
    )
    assert plan.action == "hold"
    assert plan.reasons == ("outside_market_hours",)

    # The pure-calendar path (no caller flag) reaches the same verdict.
    assert sweep(market_open=None, now=after_close).reasons == (
        "outside_market_hours",
    )
