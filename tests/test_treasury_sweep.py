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
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

import config
from src import execution
from src.accounting import AccountScope, AccountingLedger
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
    settlement_date,
)
# The dual-engine and legacy-loop test doubles are shared project fixtures: the
# wiring tests below drive the REAL executors, not a re-implementation of them.
from tests.test_run_loop import _StopLoop, _correlation_universe, _wire_loop
from tests.test_tactical_executor import _TelemetryBroker, _executor, _target

# Monday 2026-01-05, 15:00 UTC == 10:00 ET (regular session).
NOW_OPEN = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)
EQUITY = 10_000.0
PRICE = 100.0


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

    before = plan_sweep(
        settled_cash=float(ledger.balances()["cash"]),  # raw cash incl. proceeds
        equity=EQUITY,
        market_open=True,
        now=trade_day,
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
        settled_cash=float(ledger.settled_cash(as_of=trade_day)),
        equity=EQUITY,
        market_open=True,
        now=trade_day,
        **quoted(),
    )
    assert direct.action == "hold"
    assert direct.settled_cash == 0.0

    # Unsettled cash can never *trigger* a sell either: it is not spendable,
    # but the account is not short of cash for buffer/reserve purposes.
    with_position = plan_sweep(
        settled_cash=1_000.0,
        unsettled_proceeds=1_000.0,
        sgov_position_value=5_000.0,
        equity=EQUITY,
        market_open=True,
        now=NOW_OPEN,
        **quoted(),
    )
    assert with_position.action == "hold"
    assert with_position.reasons[0] == "cash_below_buffer"

    # Next trading day (Wednesday) the proceeds are settled and sweepable.
    after = plan_sweep(
        settled_cash=float(ledger.balances()["cash"]),
        equity=EQUITY,
        market_open=True,
        now=datetime(2026, 1, 7, 14, 0, tzinfo=timezone.utc),
        accounting_ledger=ledger,
        **quoted(),
    )
    assert after.action == "buy"
    assert after.settled_cash == 1_100.0
    assert after.quantity == 6  # (1100 - 500) / 100
    ledger.close()


def test_unqueryable_ledger_fails_closed() -> None:
    plan = sweep(accounting_ledger=object())
    assert plan.action == "hold"
    assert plan.reasons[0] == "unsettled_proceeds_unavailable"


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

    # Clock skew: a stamp slightly in the future is 0s old, never negative.
    skewed = sweep(
        quote_age_seconds=None,
        quote_timestamp=NOW_OPEN + timedelta(seconds=30),
    )
    assert skewed.action == "buy"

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
    # order can never commit more cash than the budget allows (I1).
    modest = sweep(
        settled_cash=1_599.0,
        sgov_price=99.90,
        sgov_bid=99.90,
        sgov_ask=100.10,
    )
    assert modest.action == "buy"
    budget = 1_599.0 - 500.0  # 1,099
    assert modest.quantity == 10  # floor(1099 / 99.98), not floor(1099 / 99.90)
    assert modest.limit_price == 99.98
    assert modest.quantity * modest.limit_price <= budget + 1e-9
    assert modest.notional <= budget + 1e-9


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

    unvaluable = execute_sweep_after_entries(
        broker=_Broker(),
        now=NOW_OPEN,
        submit=_submit,
        equity=EQUITY,
        positions=[_Position(symbol="SGOV", qty=5, market_value=0.0)],
        market_open=True,
    )
    assert unvaluable.plan.action == "hold"
    assert unvaluable.plan.reasons == ("position_value_unavailable",)
    assert unvaluable.intent is None and unvaluable.submitted is False
    assert len(submitted) == 1  # no extra order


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
    )
    # Warm the allocation: ``run_once`` ages the allocation inside risk metrics
    # BEFORE its refresh step, so a cold executor would (correctly) freeze
    # entries for this pass on data staleness and the ordering test would have
    # no entry to prove.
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
    """The legacy loop also sweeps last, passing this pass's entry notional."""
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
    broker.get_quote = lambda symbol: {
        "bid": 99.99,
        "ask": 100.01,
        "timestamp": datetime.now(timezone.utc),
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
    assert captured["open_order_notional"] == pytest.approx(entry_price * entry_qty)
    assert captured["market_open"] is True
    assert captured["positions"] == []
