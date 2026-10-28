"""``SGOV`` settled-cash treasury sweep -- carry is NOT alpha (SPEC-W2-05).

Why this module exists
----------------------
Idle settled cash earns nothing, while ``SGOV`` (iShares 0-3 Month Treasury
Bond ETF) earns the front-end T-bill yield with negligible price risk. Sweeping
that cash is a *treasury* operation: it must never be confused with a trading
edge, never use margin, never touch unsettled proceeds, never size beyond a hard
fraction of equity, and never churn the position for less than one share.

The decision logic is a **pure planner**. ``plan_sweep()`` answers "given this
account snapshot, may I buy/sell SGOV, how many whole shares, at what limit
price, and why?" and returns a :class:`SweepPlan`. It submits nothing, mutates
nothing and holds no cache -- so it can be replayed, tested, and re-run
idempotently. The caller (executor) submits the plan's order through
:func:`build_sweep_order_intent`, which refuses anything that is not a LIMIT
order. Orchestration contract: call the planner AFTER the entry pass and pass
the notional of any entries submitted in that same pass as
``open_order_notional``; the reserve is what keeps the sweep from spending cash
a pending entry still needs.

The ONE side-effecting entry point is :func:`execute_sweep_after_entries`, the
shared post-entry-pass adapter used by both live engines
(``src/tactical_executor.py::run_once`` and ``src/execution.py::run``). It only
performs the broker reads the planner needs (settled cash, a FRESH timestamped
bid/ask quote, held position value) plus the caller-supplied submission
callback; it never sizes the order itself. Every read is fail-safe: a broker
double without a settled-cash source or an ``SGOV`` quote yields a ``hold`` plan
and no order, so unit test doubles keep working unchanged.

Invariants (SPEC-W2-05)
-----------------------
I1  A buy never exceeds
    ``settled_cash - operating_buffer - open_order_notional - pending_fee_reserve``.
I2  Unsettled sale proceeds are NEVER sweepable. They are excluded from the
    spendable balance (explicit argument and/or ``AccountingLedger`` query), and
    they can never *trigger* a sell either: an unsettled balance is not a cash
    shortage (it simply is not spendable yet).
I3  Carry is reported separately by ``src/accounting.py`` (``carry_pnl`` vs
    ``trading_pnl``). This module owns :class:`CarryLedger` /
    :func:`compute_carry_vs_trading_pnl` for callers that keep their own books.
I4  The plan is idempotent: once executed (cash down, position up) or while the
    order is still open (``open_order_notional`` reserve), another plan with the
    same rule holds instead of double-buying.
I5  A missing, non-finite, non-positive, halted, crossed or impossibly wide
    quote returns ``hold`` with a named reason -- it NEVER fabricates a price.
I6  EVERY sweep order is ``order_style="limit"`` priced at/near the current
    quote via the shared ``SPEC-W2-04`` cost model in ``src/edge.py``
    (``shape_limit_prices_and_costs``). No market order can be produced for
    treasury rotation. The BUY is a PASSIVE limit (inside the spread) and the
    SELL is a MARKETABLE limit (``urgency=1.0``), and both report the full cost
    decomposition (half-spread, commission, slippage, safety margin, all-in
    bps) on the plan. Carry is NOT claimed here: a treasury rotation is not an
    alpha signal, so it never fabricates an ``expected_return`` for
    ``evaluate_net_edge``. The ledger reports the carry actually earned (I3).

Exchange calendar
-----------------
Market hours are evaluated on the ``XNYS`` (NYSE) calendar with
``zoneinfo.ZoneInfo("America/New_York")`` -- never naive local time -- so the
DST transitions are handled by the timezone database and the 09:30-16:00 window
(13:00 on scheduled early closes) is always New York wall time. The calendar is
implemented locally (no third-party dependency) and covers the standard NYSE
holidays (New Year, MLK, Presidents, Good Friday, Memorial, Juneteenth,
Independence, Labor, Thanksgiving, Christmas) plus the KNOWN ad-hoc full-day
closures (national days of mourning, 9/11, Hurricane Sandy). Ad-hoc closures
cannot be derived from a formula, so they are listed explicitly in
``_NYSE_ADHOC_CLOSURES``; an unlisted one-off closure is still fail-safe here
because the only order this module can emit is a LIMIT order, which simply will
not fill on a closed exchange. Callers should still prefer the broker's own
authoritative clock (``market_open=...``) when it is available.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from typing import Any, Callable, Literal

from zoneinfo import ZoneInfo

import config as config_module
from src.edge import SymbolCostModel, shape_limit_prices_and_costs

__all__ = [
    "MARKET_TIMEZONE",
    "CarryLedger",
    "CarryPnlSplit",
    "CarryRow",
    "SweepExecution",
    "SweepOrderIntent",
    "SweepPlan",
    "build_sweep_order_intent",
    "execute_sweep_after_entries",
    "compute_carry_vs_trading_pnl",
    "is_equity_market_open",
    "is_trading_day",
    "market_session",
    "next_trading_day",
    "plan_sweep",
    "reset_sweep_idempotency_state",
    "settlement_date",
]

MARKET_TIMEZONE = ZoneInfo("America/New_York")
"""The exchange session timezone (``XNYS`` wall clock)."""


# ---------------------------------------------------------------------------
# XNYS session calendar (standard holidays, DST-safe, dependency-free)
# ---------------------------------------------------------------------------

_MARKET_OPEN = time(9, 30)
_MARKET_CLOSE = time(16, 0)
_EARLY_CLOSE = time(13, 0)

# NYSE regular-holiday weekdays: Monday=0 ... Sunday=6.
_MONDAY = 0
_THURSDAY = 3

# Ad-hoc full-day NYSE closures. These are one-off events (days of mourning,
# the 9/11 attacks, Hurricane Sandy) that no weekday/holiday formula can derive,
# so they are listed explicitly -- otherwise a 09:30-16:00 weekday window would
# report the exchange OPEN on a day it never traded (SPEC-W2-05 I5, fail closed).
# Source: NYSE historical closings list.
_NYSE_ADHOC_CLOSURES: frozenset[date] = frozenset(
    {
        date(2025, 1, 9),  # National Day of Mourning for President Carter
        date(2018, 12, 5),  # National Day of Mourning for President G.H.W. Bush
        date(2012, 10, 29),  # Hurricane Sandy
        date(2012, 10, 30),  # Hurricane Sandy
        date(2007, 1, 2),  # National Day of Mourning for President Ford
        date(2004, 6, 11),  # National Day of Mourning for President Reagan
        date(2001, 9, 11),  # September 11 attacks
        date(2001, 9, 12),
        date(2001, 9, 13),
        date(2001, 9, 14),
    }
)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The ``n``-th ``weekday`` of a month (``n >= 1``)."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """The last ``weekday`` of a month."""
    if month == 12:
        last = date(year, 12, 31)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(day: date) -> date:
    """NYSE observance: Saturday -> Friday before, Sunday -> Monday after."""
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def _easter_sunday(year: int) -> date:
    """Gregorian Easter Sunday (Anonymous Gregorian / Meeus-Jones-Butcher)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


@lru_cache(maxsize=None)
def _nyse_holidays(year: int) -> frozenset[date]:
    """Full-day NYSE closures for ``year`` (observed dates included)."""
    days = {
        _observed(date(year, 1, 1)),  # New Year's Day
        _nth_weekday(year, 1, _MONDAY, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, _MONDAY, 3),  # Washington's Birthday
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, _MONDAY),  # Memorial Day
        _observed(date(year, 6, 19)),  # Juneteenth
        _observed(date(year, 7, 4)),  # Independence Day
        _nth_weekday(year, 9, _MONDAY, 1),  # Labor Day
        _nth_weekday(year, 11, _THURSDAY, 4),  # Thanksgiving
        _observed(date(year, 12, 25)),  # Christmas
    }
    # New Year's Day of the NEXT year can be observed on Dec 31 of THIS year.
    next_new_year = _observed(date(year + 1, 1, 1))
    if next_new_year.year == year:
        days.add(next_new_year)
    return frozenset(days)


@lru_cache(maxsize=None)
def _nyse_early_closes(year: int) -> frozenset[date]:
    """Scheduled 13:00 ET early closes (never on a full closure)."""
    holidays = _nyse_holidays(year)
    days: set[date] = {_nth_weekday(year, 11, _THURSDAY, 4) + timedelta(days=1)}
    candidates = [date(year, 7, 3), date(year, 12, 24)]
    # When July 4 falls on a Saturday (as in 2026), the observed Independence
    # Day full holiday is Friday July 3 -- so the pre-holiday 13:00 ET early
    # close moves to Thursday July 2. Without this, July 2 is treated as a
    # regular 16:00 session and the sweep would price orders after the real
    # close.
    if date(year, 7, 4).weekday() == 5:
        candidates.append(date(year, 7, 2))
    for candidate in candidates:
        if candidate.weekday() < 5 and candidate not in holidays:
            days.add(candidate)
    return frozenset(days)


def is_trading_day(day: date) -> bool:
    """True when ``day`` is a regular XNYS session day (holidays excluded)."""
    if not isinstance(day, date) or isinstance(day, datetime):
        raise TypeError("day must be a datetime.date (not a datetime).")
    if day.weekday() >= 5:
        return False
    if day in _NYSE_ADHOC_CLOSURES:
        return False
    return day not in _nyse_holidays(day.year)


def market_session(day: date) -> tuple[time, time] | None:
    """``(open, close)`` New York wall-clock times, or ``None`` when closed."""
    if not is_trading_day(day):
        return None
    close = _EARLY_CLOSE if day in _nyse_early_closes(day.year) else _MARKET_CLOSE
    return (_MARKET_OPEN, close)


def _require_aware(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime.")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware, got {value!r}.")
    return value


def _is_early_close_day(day: date) -> bool:
    """True when ``day`` is a scheduled 13:00 ET early-close session.

    Diagnostic only: ``_plan_sweep_core`` now re-checks
    :func:`is_equity_market_open` on EVERY day (SPEC-W2-05), so a stale
    caller-supplied ``market_open=True`` snapshot can never authorize an order
    after a scheduled early close (or any other close) either.
    """
    if not isinstance(day, date) or isinstance(day, datetime):
        return False
    return day in _nyse_early_closes(day.year)


def is_equity_market_open(now: datetime) -> bool:
    """True when ``now`` falls inside the XNYS regular session.

    The instant is converted to ``America/New_York`` before the date/time test,
    so the same 20:59 UTC instant is 16:59 ET in summer (closed) and 15:59 ET in
    winter (open) -- DST is handled by the timezone database, not by arithmetic.
    A naive datetime is rejected: an ambiguous local clock is never guessed.
    """
    instant = _require_aware(now, "now").astimezone(MARKET_TIMEZONE)
    session = market_session(instant.date())
    if session is None:
        return False
    opened, closed = session
    return opened <= instant.time() < closed


def next_trading_day(day: date) -> date:
    """The next XNYS session day strictly after ``day``."""
    if not isinstance(day, date) or isinstance(day, datetime):
        raise TypeError("day must be a datetime.date (not a datetime).")
    candidate = day + timedelta(days=1)
    for _ in range(14):
        if is_trading_day(candidate):
            return candidate
        candidate += timedelta(days=1)
    raise ValueError(f"no trading day found within 14 days after {day.isoformat()}.")


def settlement_date(trade_date: date, *, lag: int | None = None) -> date:
    """Settlement date for an equity trade (T+1 by default).

    ``lag`` counts TRADING days (``config.SWEEP_SETTLEMENT_LAG_DAYS``), so a
    Friday sale settles Monday and a sale before a holiday settles after the
    holiday -- never on a naive weekday.
    """
    if isinstance(trade_date, datetime):
        raise TypeError("trade_date must be a datetime.date (not a datetime).")
    days = int(config_module.SWEEP_SETTLEMENT_LAG_DAYS if lag is None else lag)
    if days < 0:
        raise ValueError("settlement lag must be >= 0.")
    result = trade_date
    for _ in range(days):
        result = next_trading_day(result)
    return result


# ---------------------------------------------------------------------------
# Small numeric helpers (never let NaN/inf into a cash decision)
# ---------------------------------------------------------------------------


def _finite(value: Any) -> float | None:
    """Best-effort finite float; ``None`` for NaN/inf/text/bool/None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _cfg(cfg: Any, name: str) -> Any:
    """Read a config knob, falling back to the module value for partial doubles."""
    return getattr(cfg, name, getattr(config_module, name))


def _tick_round(price: float) -> float:
    """Floor a limit price to a tradeable tick.

    Rounding DOWN is the safe direction for both sides: a buy limit can only
    become more passive (never cross the ask by a rounding cent), and a sell
    limit stays at or below the modeled marketable price (it never becomes
    un-fillable by rounding above the bid). The order remains a LIMIT either
    way (I6); the maximum rounding loss is one cent.
    """
    decimals = 2 if price >= 1.0 else 4
    scale = 10**decimals
    return math.floor(price * scale) / scale


def _valid_limit_price(value: float | None) -> float | None:
    """Tick-round a modeled limit price, or ``None`` when it is unusable."""
    if value is None:
        return None
    price = _finite(value)
    if price is None or price <= 0.0:
        return None
    rounded = _tick_round(price)
    return rounded if rounded > 0.0 else None


# ---------------------------------------------------------------------------
# Sweep plan
# ---------------------------------------------------------------------------

SweepAction = Literal["buy", "sell", "hold"]


@dataclass(frozen=True)
class SweepPlan:
    """One idempotent treasury-sweep decision (never an executed order).

    The first block of fields is the SPEC-W2-05 contract. The trailing fields are
    additive audit data (reference price, modeled cost, excluded unsettled
    proceeds) so a report can reconstruct the decision exactly without guessing.

    ``settled_cash`` is the *effective* spendable balance the decision used
    (after excluding unsettled proceeds), not the raw broker number.
    ``notional`` is ``quantity * reference_price`` (economic size); the order
    intent reports ``quantity * limit_price`` (the cash cap actually committed).
    """

    action: SweepAction
    symbol: str = "SGOV"
    notional: float = 0.0
    quantity: int = 0
    settled_cash: float = 0.0
    operating_buffer: float = 0.0
    order_reserve: float = 0.0
    reasons: tuple[str, ...] = ()
    as_of: datetime | None = None
    limit_price: float | None = None
    order_style: Literal["limit"] = "limit"
    # -- additive audit fields ------------------------------------------------
    # SPEC-W2-05 I6: the plan publishes the shared SPEC-W2-04 cost decomposition
    # and BOTH shaped limit prices so the rotation is reconstructible without an
    # ``expected_return`` claim. No alpha is implied by any of these fields.
    reference_price: float | None = None
    buy_limit_price: float | None = None
    sell_limit_price: float | None = None
    half_spread_bps: float | None = None
    commission_bps_round_trip: float | None = None
    slippage_bps_round_trip: float | None = None
    safety_margin_bps: float | None = None
    all_in_cost_bps: float | None = None
    unsettled_proceeds: float = 0.0
    # -- internal idempotency key (never part of the published contract) ------
    # The I4 dedup key ``plan_sweep`` recorded for this BUY. The post-entry
    # adapter RELEASES it again when the submission is refused (no ``submit``
    # callback, a falsy return, or a raise): no order reached the venue, so the
    # same pass must stay retryable. Never serialized and never an order input.
    buy_signature: tuple[Any, ...] | None = field(
        default=None, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if self.action not in {"buy", "sell", "hold"}:
            raise ValueError(f"unknown sweep action: {self.action!r}.")
        if self.order_style != "limit":
            # I6: no code path may build a treasury MARKET order.
            raise ValueError("sweep orders are limit-only; order_style must be 'limit'.")
        if not isinstance(self.quantity, int) or isinstance(self.quantity, bool):
            raise ValueError("quantity must be a whole number of shares (int).")
        if self.action == "hold":
            if self.quantity != 0 or self.notional != 0.0:
                raise ValueError("a hold plan cannot carry an order quantity/notional.")
            return
        if self.quantity < 1:
            raise ValueError("a sweep order must be at least one whole share.")
        if not math.isfinite(self.notional) or self.notional <= 0.0:
            raise ValueError("a sweep order must carry a positive finite notional.")
        if (
            self.limit_price is None
            or not math.isfinite(self.limit_price)
            or self.limit_price <= 0.0
        ):
            raise ValueError("a sweep order must carry a positive finite limit price.")

    @property
    def is_order(self) -> bool:
        return self.action in {"buy", "sell"}

    def to_dict(self) -> dict[str, Any]:
        """JSON-friendly record for telemetry / the ablation report."""
        return {
            "action": self.action,
            "symbol": self.symbol,
            "notional": self.notional,
            "quantity": self.quantity,
            "settled_cash": self.settled_cash,
            "operating_buffer": self.operating_buffer,
            "order_reserve": self.order_reserve,
            "reasons": list(self.reasons),
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "limit_price": self.limit_price,
            "order_style": self.order_style,
            "reference_price": self.reference_price,
            "buy_limit_price": self.buy_limit_price,
            "sell_limit_price": self.sell_limit_price,
            "half_spread_bps": self.half_spread_bps,
            "commission_bps_round_trip": self.commission_bps_round_trip,
            "slippage_bps_round_trip": self.slippage_bps_round_trip,
            "safety_margin_bps": self.safety_margin_bps,
            "all_in_cost_bps": self.all_in_cost_bps,
            "unsettled_proceeds": self.unsettled_proceeds,
        }


def _hold_plan(
    reason: str,
    *,
    symbol: str,
    as_of: datetime | None,
    settled_cash: float = 0.0,
    operating_buffer: float = 0.0,
    order_reserve: float = 0.0,
    unsettled_proceeds: float = 0.0,
    extra_reasons: tuple[str, ...] = (),
) -> SweepPlan:
    return SweepPlan(
        action="hold",
        symbol=symbol,
        settled_cash=float(settled_cash),
        operating_buffer=float(operating_buffer),
        order_reserve=float(order_reserve),
        reasons=tuple(dict.fromkeys((reason, *extra_reasons))),
        as_of=as_of,
        unsettled_proceeds=float(unsettled_proceeds),
    )


_QUOTE_LEAD_TOLERANCE_SECONDS: float = float(
    getattr(config_module, "MAX_DATA_STALENESS_SECONDS", 900.0)
)
"""How far a broker-read quote stamp may legitimately lead the pass clock.

The adapter calls ``broker.get_quote()`` AFTER the pass started, so that
quote's own timestamp can legitimately lead ``now`` -- by a few seconds on a
small universe, or by tens of seconds when an entry pass across a rate-limited
universe (32 symbols) takes a while. A stamp within the data-staleness budget
(``MAX_DATA_STALENESS_SECONDS``, 900s by default) is the broker's read time:
the effective decision clock advances to it. A stamp further ahead is an
unprovable future-dated book. The caller's pass-start ``now`` remains the pass
idempotency key, so a longer tolerance never lets one pass buy twice.
"""

_SEEN_BUY_SIGNATURES: set[tuple[Any, ...]] = set()
"""Signatures of every BUY already planned in this process (I4).

Two ``plan_sweep()`` calls with the SAME account snapshot, quote and decision
clock describe the same treasury rotation. The first returns ``buy``; any
identical later call returns ``hold`` with ``already_swept_this_pass`` so a
caller that loses track of a submission cannot double-buy. A different pass
clock (or any different input) is a different signature, so consecutive passes
are still free to plan (and are then constrained by ``open_order_notional``).

A SET, not one slot: a single ``_LAST_BUY_SIGNATURE`` was cleared by every
intervening ``hold``, so ``buy -> hold -> buy`` on one snapshot bought twice.
The signatures survive a hold; only ``reset_sweep_idempotency_state()`` or a
planned SELL (a different rotation, which re-opens the buy question) clear it.
"""


def _forget_planned_buy(plan: SweepPlan) -> None:
    """Release the I4 BUY dedup key of a plan whose order was never submitted.

    ``plan_sweep`` records a BUY's signature the moment it returns ``buy`` so a
    caller that loses the submission cannot double-buy. A REFUSED submission is
    the opposite case -- no order reached the venue -- so the key is dropped
    again: otherwise every retry in the SAME pass is answered with
    ``already_swept_this_pass`` and the treasury can never be swept at all.
    """
    signature = plan.buy_signature
    if plan.action == "buy" and signature is not None:
        _SEEN_BUY_SIGNATURES.discard(signature)


def reset_sweep_idempotency_state() -> None:
    """Forget every planned BUY signature (tests / a fresh engine process).

    The planner keeps exactly this process-level fact and nothing else. Test
    suites that re-plan the same snapshot many times must reset it between
    cases so the dedup cannot leak across independent scenarios.
    """
    _SEEN_BUY_SIGNATURES.clear()


_UNSET: Any = object()
"""Sentinel distinguishing "sgov_price omitted" from an explicit ``None``.

An omitted price is derived from a fresh book (mid) by the post-entry adapter;
an explicit ``None`` is the caller stating there is no price, which must hold
with ``missing_price`` (SPEC-W2-05 I5) instead of being silently re-derived.
"""


#: Every alias a broker payload may use to STATE a quote age (SPEC-W2-05).
_QUOTE_AGE_FIELD_NAMES: tuple[str, ...] = ("quote_age_seconds", "age_seconds")

#: Every alias a broker payload may use to TIMESTAMP its quote (SPEC-W2-05).
#: ALL present aliases are evidence: a fresh ``timestamp`` must never launder an
#: ancient ``quote_timestamp``/``as_of`` stated on the very same payload.
_QUOTE_TIMESTAMP_FIELD_NAMES: tuple[str, ...] = (
    "quote_timestamp",
    "timestamp",
    "quote_as_of",
    "quote_ts",
    "ts",
    "as_of",
)


def _stated_quote_ages(payload: object) -> list[float] | None:
    """EVERY stated quote age on ``payload``, or ``None`` when unprovable.

    SPEC-W2-05: reading only the FIRST stated-age alias let a payload carry
    ``{"quote_age_seconds": 0, "age_seconds": 7200}`` and be charged 0s -- a
    two-hour-old book priced as brand new. Each PRESENT alias is evidence
    (``[]`` when none is stated), and a present-but-non-finite value
    (``NaN``/``inf``/text) is an unprovable freshness claim that fails the whole
    payload closed instead of being dropped as "not stated".
    """
    ages: list[float] = []
    for name in _QUOTE_AGE_FIELD_NAMES:
        raw = _quote_field(payload, name)
        if raw is None:
            continue
        age = _finite(raw)
        if age is None:
            return None
        ages.append(float(age))
    return ages


def _quote_field(payload: object, *names: str) -> Any:
    """First present field among ``names`` on a dict OR attribute payload."""
    for name in names:
        if isinstance(payload, dict):
            value = payload.get(name)
        else:
            value = getattr(payload, name, None)
        if value is not None:
            return value
    return None


def _aware_utc(value: object) -> datetime | None:
    """Parse a timestamp into aware UTC, or None (naive input is refused)."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


_WALL_CLOCK_PROBE_WINDOW_SECONDS: float = 14 * 86_400.0
"""How far a pass clock may lag wall time and still be cross-checked (I6).

A pass clock at most two weeks behind ``datetime.now(UTC)`` is a REAL pass (or
an operator replaying recent history), so every quote stamp is aged against the
wall clock too: a stamp that merely equals an hour-old --- or 25-hour-old ---
pass clock is provably old RIGHT NOW. Anything older is a historical fixture
(the unit-test corpus sits in Jan-Jul 2026), where wall time says nothing about
the book and only the pass clock can grade it.
"""


def _wall_clock_age_seconds(quoted_at: datetime, *, now: datetime) -> float | None:
    """Age of ``quoted_at`` against the WALL clock, or ``None`` when not probed.

    ``None`` means ``now`` is not a recent pass clock (a historical replay), so
    wall time carries no information about this quote and the caller must grade
    it with ``now`` alone. A negative result means the stamp is still AHEAD of
    real time: unprovable, and the caller fails closed (I5).

    A pass clock that is ITSELF ahead of wall time (inside the probe window) is
    equally unprovable: it cannot prove any book's age, so it reports a negative
    age and the caller fails closed as ``stale_quote``. Forgiving it let a probe
    60 seconds in the future stamp a book at the future ``now`` and price it 0s
    old (SPEC-W2-05 I6).
    """
    if now.tzinfo is None or now.utcoffset() is None:
        return None
    wall_now = datetime.now(timezone.utc)
    clock_skew = (wall_now - now).total_seconds()
    if abs(clock_skew) > _WALL_CLOCK_PROBE_WINDOW_SECONDS:
        return None
    if clock_skew < 0.0:
        # ``now`` is in the FUTURE of wall time: the probe is clock-skewed and
        # knows nothing provable about this book -> negative age -> stale_quote.
        return -abs(clock_skew)
    return (wall_now - quoted_at).total_seconds()


def _quote_age_seconds(
    *,
    quote_age_seconds: float | None,
    quote_timestamp: object,
    now: datetime,
) -> float | None:
    """Age of a quote in seconds, or ``None`` when it cannot be proven.

    An explicit ``quote_age_seconds`` is used as given (invalid -> ``None``). A
    timestamp contributes its own age; when both are present the LARGER age
    wins, so an old timestamp can never be masked by a flattering age field.

    A FUTURE stamp is NOT 0s old: the age is returned negative so the freshness
    check refuses it as ``stale_quote`` (SPEC-W2-04 I3). A negative age that the
    caller STATES is equally an unprovable quote and is kept as-is. No negative
    age is forgiven, however small: a 1-second "clock granularity" allowance was
    also a 1-second allowance for a genuinely future-dated book (0A-4a).

    SPEC-W2-05 I6: when ``now`` is a REAL (recent) pass clock, the stamp is also
    aged against the WALL clock and the stale leg governs. Without that leg a
    quote stamped at ``now`` looked 0s old even when ``now`` itself was an hour
    (or 25 hours) behind wall time --- an ancient book priced as fresh.
    """
    age = _finite(quote_age_seconds)
    if quote_age_seconds is not None and age is None:
        return None
    if quote_timestamp is None:
        return age
    stamp = _aware_utc(quote_timestamp)
    if stamp is None:
        return None
    ages: list[float] = [(now - stamp).total_seconds()]
    wall_age = _wall_clock_age_seconds(stamp, now=now)
    if wall_age is not None:
        ages.append(wall_age)
    if age is not None:
        ages.append(float(age))
    # Evaluate EVERY leg: a negative age on EITHER leg (a future-dated stamp, or
    # a stated negative age) makes the quote unprovable, so the most negative
    # value is returned and the freshness check refuses it. ``max`` alone let a
    # negative stated age (-30s) be masked by a fresh timestamp -- and an old
    # timestamp be credited to a flattering ``0.0`` age (SPEC-W2-04 I3).
    if any(leg < 0.0 for leg in ages):
        return min(ages)
    return max(ages)


def _quote_freshness_reason(
    *,
    quote_age_seconds: float | None,
    quote_timestamp: object,
    now: datetime,
    max_age_seconds: float,
) -> str | None:
    """``None`` when the quote is provably fresh, else ``"stale_quote"``.

    An UNDATED quote is treated exactly like a stale one: freshness is evidence
    we do not have, not an assumption we may make (I5).
    """
    age = _quote_age_seconds(
        quote_age_seconds=quote_age_seconds,
        quote_timestamp=quote_timestamp,
        now=now,
    )
    if age is None or age < 0.0:
        return "stale_quote"
    limit = _finite(max_age_seconds)
    if limit is None or age > limit:
        return "stale_quote"
    return None


def _plan_sweep_core(
    *,
    settled_cash: float,
    open_order_notional: float = 0.0,
    pending_fee_reserve: float = 0.0,
    sgov_position_value: float = 0.0,
    sgov_position_qty: int | None = None,
    pending_sell_qty: int = 0,
    equity: float,
    market_open: bool | None = None,
    now: datetime | None = None,
    sgov_price: float | None = None,
    sgov_bid: float | None = None,
    sgov_ask: float | None = None,
    quote_age_seconds: float | None = None,
    quote_timestamp: datetime | None = None,
    unsettled_proceeds: float = 0.0,
    accounting_ledger: object | None = None,
    pending_sgov_buy_notional: float | None = None,
    config: Any = config_module,
) -> SweepPlan:
    """Plan one idempotent ``SGOV`` buy/sell/hold.

    Parameters
    ----------
    settled_cash:
        Broker cash available to the sweep. Callers should pass the account's
        TOTAL cash together with ``unsettled_proceeds`` / ``accounting_ledger``
        so this function can exclude unsettled sale proceeds itself (I2). If the
        caller already passes an explicitly SETTLED balance
        (``broker.get_withdrawable_cash()``), leave the unsettled inputs at
        their defaults -- subtracting them twice can only under-buy, never
        overspend, but it is needless.
    open_order_notional / pending_fee_reserve:
        Cash already committed to open orders and to fees not yet debited. Both
        are removed from the spendable balance (I1).
    sgov_position_value:
        Current market value of the SGOV position (hard-capped at
        ``equity * SWEEP_MAX_ALLOCATION_PCT``). This is the UNREDUCED mark: an
        open SELL has not filled, so it never frees allocation headroom.
    sgov_position_qty:
        PROVEN number of SGOV shares actually held. It CAPS the shares this
        rotation may offer: ``sgov_position_value`` is a mark, and a stale mark
        can imply more shares than the account owns (a $600 mark on 5 shares at
        a $100 quote "proves" 6). ``None`` means the caller cannot prove the
        share count; a negative or non-finite value is refused with
        ``invalid_position_value`` because it cannot be a real holding.
    pending_sell_qty:
        SHARES an already-working SELL offers. They are withheld from what this
        rotation may offer again (``shortfall`` / sellable shares) but they do
        NOT lower ``sgov_position_value``: subtracting an unfilled sale from the
        cap let a fully-invested treasury ($8,000 held at the $8,000 cap with
        40 shares offered) buy 15 more shares the venue was already selling.
    equity:
        Current account equity; drives the percentage buffer and the position
        cap. Non-positive equity can never authorize a sweep.
    market_open:
        The broker's authoritative clock. ``False`` holds immediately; ``None``
        falls back to the local XNYS calendar (fail closed on holidays/weekends/
        outside 09:30-16:00 New York). ``True`` is only a SNAPSHOT: the XNYS
        session is re-checked on EVERY day (SPEC-W2-05), so a flag captured
        before a 16:00 ET close -- or a 13:00 ET early close -- cannot authorize
        an order stamped after it.
    now:
        Decision timestamp (timezone-aware). Defaults to ``utcnow``; naive input
        is refused (never guessed).
    sgov_price / sgov_bid / sgov_ask:
        Quote. ``sgov_price`` is the reference (mid) used for sizing and MUST sit
        inside the quoted book; it is REQUIRED, so ``None`` / a non-finite or
        non-positive value holds with ``missing_price`` and the planner never
        derives a mid for itself (the post-entry adapter does that only when the
        price is OMITTED). The book itself is REQUIRED too -- ``sgov_bid`` and
        ``sgov_ask`` are never synthesized around a bare price: a last trade is
        not an executable quote. ``quote_age_seconds`` / ``quote_timestamp``
        proves the book is fresh (<= ``MAX_DATA_STALENESS_SECONDS``); an
        undated quote is treated as stale. Missing price/book ->
        ``missing_price`` / ``missing_quote``; crossed/incomplete book ->
        ``invalid_quote``; a spread wider than ``MAX_SPREAD_BPS`` ->
        ``spread_above_max``; an undated/old quote -> ``stale_quote`` (I5).
    unsettled_proceeds / accounting_ledger:
        Unsettled T+1 sale proceeds. An ``AccountingLedger`` is queried through
        ``unsettled_proceeds(as_of=now)``; an unqueryable ledger fails closed
        rather than assuming the cash is settled.
    pending_sgov_buy_notional:
        The part of ``open_order_notional`` committed by unfilled treasury
        (``SGOV``) BUYS. Only that part may consume the SGOV allocation cap;
        non-treasury buys (``AAPL``/``MSFT``) commit CASH -- already charged
        through ``open_order_notional`` -- but no treasury headroom, so charging
        them to the cap starved the sleeve (Sub-task 0A-9). ``None`` means the
        caller did not decompose the reserve; the cap is then charged the FULL
        ``open_order_notional`` (Sub-task 0B-13: conservative, because the
        composition is unknown and over-reserving can only under-buy). A
        negative/non-finite value is refused with
        ``invalid_open_order_reserve`` because it is not a commitment.
    config:
        Config module (or partial test double) supplying the ``SWEEP_*`` knobs.

    Returns
    -------
    SweepPlan
        Pure decision object. ``action == "hold"`` carries the machine-readable
        reason(s); a buy/sell carries whole-share quantity, notional, the
        effective settled cash, the reserves, and a LIMIT ``limit_price``.

    Notes
    -----
    Idempotency is STATEFUL (I4): a second call with literally identical inputs
    returns the identical plan by design. The pass-level guarantee comes from
    feeding the post-decision state back in -- the executed notional lowered
    ``settled_cash`` and raised ``sgov_position_value``, or the submitted order
    is still open and its notional is passed as ``open_order_notional``. Either
    way the next plan holds instead of buying a second clip.
    """
    symbol = str(_cfg(config, "SWEEP_SYMBOL") or "SGOV").strip().upper()
    as_of = datetime.now(timezone.utc) if now is None else now

    if not isinstance(as_of, datetime) or as_of.tzinfo is None or as_of.utcoffset() is None:
        return _hold_plan("invalid_timestamp", symbol=symbol, as_of=None)

    if not bool(_cfg(config, "SWEEP_ENABLED")):
        return _hold_plan("sweep_disabled", symbol=symbol, as_of=as_of)

    # -- validated cash / equity / reserves ---------------------------------
    cash_value = _finite(settled_cash)
    if cash_value is None:
        return _hold_plan("invalid_cash", symbol=symbol, as_of=as_of)
    if cash_value < 0.0:
        # Broker reports a margin/negative balance: nothing is sweepable and
        # buying would deepen the deficit.
        return _hold_plan(
            "negative_cash", symbol=symbol, as_of=as_of, settled_cash=cash_value
        )

    equity_value = _finite(equity)
    if equity_value is None or equity_value <= 0.0:
        return _hold_plan(
            "invalid_equity",
            symbol=symbol,
            as_of=as_of,
            settled_cash=cash_value,
        )

    reserve_inputs: list[float] = []
    for value, reason in (
        (open_order_notional, "invalid_open_order_reserve"),
        (pending_fee_reserve, "invalid_fee_reserve"),
        (sgov_position_value, "invalid_position_value"),
    ):
        parsed = _finite(value)
        if parsed is None or parsed < 0.0:
            return _hold_plan(
                reason, symbol=symbol, as_of=as_of, settled_cash=cash_value
            )
        reserve_inputs.append(parsed)
    open_orders, fee_reserve, position_value = reserve_inputs

    # A proven held SHARE count may only REDUCE what the mark can offer. A
    # negative / non-finite count is not a holding and cannot authorize a sale.
    held_shares_cap: int | None = None
    if sgov_position_qty is not None:
        parsed_qty = _finite(sgov_position_qty)
        if parsed_qty is None or parsed_qty < 0.0:
            return _hold_plan(
                "invalid_position_value",
                symbol=symbol,
                as_of=as_of,
                settled_cash=cash_value,
            )
        held_shares_cap = int(math.floor(parsed_qty + 1e-9))

    pending_sell_shares_value = _finite(pending_sell_qty)
    if pending_sell_shares_value is None or pending_sell_shares_value < 0.0:
        return _hold_plan(
            "invalid_pending_sell_quantity",
            symbol=symbol,
            as_of=as_of,
            settled_cash=cash_value,
        )
    # Whole shares only: an open sale offers a share COUNT, never a fraction of
    # one inferred from a notional.
    pending_sell_shares = int(pending_sell_shares_value)

    explicit_unsettled = _finite(unsettled_proceeds)
    if explicit_unsettled is None or explicit_unsettled < 0.0:
        return _hold_plan(
            "invalid_unsettled_proceeds",
            symbol=symbol,
            as_of=as_of,
            settled_cash=cash_value,
        )

    buffer_abs = float(_cfg(config, "SWEEP_MIN_CASH_BUFFER_ABS"))
    buffer_pct = float(_cfg(config, "SWEEP_MIN_CASH_BUFFER_PCT"))
    max_allocation_pct = float(_cfg(config, "SWEEP_MAX_ALLOCATION_PCT"))
    min_notional = float(_cfg(config, "SWEEP_MIN_NOTIONAL"))
    if (
        not math.isfinite(buffer_abs)
        or buffer_abs < 0.0
        or not math.isfinite(buffer_pct)
        or buffer_pct < 0.0
        or not math.isfinite(max_allocation_pct)
        or max_allocation_pct < 0.0
        or max_allocation_pct > 1.0
        or not math.isfinite(min_notional)
        or min_notional <= 0.0
    ):
        # A broken safety envelope must never produce an order.
        return _hold_plan(
            "invalid_sweep_config",
            symbol=symbol,
            as_of=as_of,
            settled_cash=cash_value,
        )

    operating_buffer = max(buffer_abs, equity_value * buffer_pct)
    order_reserve = open_orders + fee_reserve

    # -- market hours --------------------------------------------------------
    if market_open is not None and not isinstance(market_open, bool):
        return _hold_plan(
            "invalid_market_open",
            symbol=symbol,
            as_of=as_of,
            settled_cash=cash_value,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
        )
    # SPEC-W2-05: a caller-supplied ``market_open`` is a SNAPSHOT, never truth.
    # The XNYS session is re-checked on EVERY day (not only early-close days),
    # so an order stamped at 16:01 ET -- or at a 13:00 ET early close -- can
    # never be submitted behind a stale ``True`` flag.
    if market_open is False or not is_equity_market_open(as_of):
        return _hold_plan(
            "outside_market_hours",
            symbol=symbol,
            as_of=as_of,
            settled_cash=cash_value,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
        )

    # -- unsettled proceeds (I2): never spendable ---------------------------
    # A ledger that is present but cannot answer is NOT evidence of "no
    # unsettled proceeds": settlement is unprovable, so the settled balance
    # itself is unavailable and nothing may be sized from it. The hold carries
    # ``settled_cash_unavailable`` -- the same verdict the post-entry adapter
    # reaches when the broker's ledger accessor is broken -- so a caller that
    # supplied a ledger sees "I cannot prove settlement", not "nothing is
    # unsettled".
    ledger_unsettled = 0.0
    if accounting_ledger is not None:
        query = getattr(accounting_ledger, "unsettled_proceeds", None)
        if not callable(query):
            return _hold_plan(
                "settled_cash_unavailable",
                symbol=symbol,
                as_of=as_of,
                settled_cash=cash_value,
                operating_buffer=operating_buffer,
                order_reserve=order_reserve,
                unsettled_proceeds=explicit_unsettled,
            )
        try:
            queried = query(as_of=as_of)
        except Exception:  # noqa: BLE001 -- an unverifiable balance fails closed
            return _hold_plan(
                "settled_cash_unavailable",
                symbol=symbol,
                as_of=as_of,
                settled_cash=cash_value,
                operating_buffer=operating_buffer,
                order_reserve=order_reserve,
                unsettled_proceeds=explicit_unsettled,
            )
        queried_value = _finite(queried)
        if queried_value is None or queried_value < 0.0:
            return _hold_plan(
                "settled_cash_unavailable",
                symbol=symbol,
                as_of=as_of,
                settled_cash=cash_value,
                operating_buffer=operating_buffer,
                order_reserve=order_reserve,
                unsettled_proceeds=explicit_unsettled,
            )
        ledger_unsettled = queried_value

    unsettled_total = explicit_unsettled + ledger_unsettled
    effective_settled_cash = max(0.0, cash_value - unsettled_total)
    unsettled_reason: tuple[str, ...] = (
        ("unsettled_proceeds_excluded",) if unsettled_total > 0.0 else ()
    )

    # -- quote (I5): a missing/crossed book holds, it never invents a price --
    # ``sgov_price`` is REQUIRED: it is the reference the position value and the
    # whole-share quantity are measured against, so a bare bid/ask pair is not
    # enough to size a treasury order. ``None`` (or non-finite/non-positive) is
    # ``missing_price``, never a silent mid derived here -- the post-entry
    # adapter owns that derivation (``execute_sweep_after_entries``).
    price_input = _finite(sgov_price)
    if sgov_price is None or price_input is None or price_input <= 0.0:
        return _hold_plan(
            "missing_price",
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )

    bid_input = _finite(sgov_bid)
    ask_input = _finite(sgov_ask)
    have_bid = sgov_bid is not None
    have_ask = sgov_ask is not None
    if have_bid != have_ask:
        return _hold_plan(
            "invalid_quote",
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )
    if not have_bid and not have_ask:
        # NO BOOK: a bare reference price (e.g. a last trade) is a PRICE, not a
        # tradeable quote, so it can never authorize a treasury order (I5).
        return _hold_plan(
            "missing_price" if price_input is None else "missing_quote",
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )
    if bid_input is None or ask_input is None or bid_input <= 0.0 or ask_input <= 0.0:
        return _hold_plan(
            "missing_price",
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )
    if ask_input < bid_input:
        return _hold_plan(
            "invalid_quote",
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )
    # A quote of unknown age is NOT fresher than one with an old timestamp.
    stale_reason = _quote_freshness_reason(
        quote_age_seconds=quote_age_seconds,
        quote_timestamp=quote_timestamp,
        now=as_of,
        max_age_seconds=float(_cfg(config, "MAX_DATA_STALENESS_SECONDS")),
    )
    if stale_reason is not None:
        return _hold_plan(
            stale_reason,
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )
    mid = (bid_input + ask_input) / 2.0
    if price_input is not None and not (bid_input - 1e-9 <= price_input <= ask_input + 1e-9):
        return _hold_plan(
            "invalid_quote",
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )
    # A book wider than the global hard spread budget is not a usable quote:
    # it usually means a halt, a stale feed or a broken venue snapshot. A
    # "limit near the quote" in that book is exactly the stale-price order
    # I5 forbids, so fail closed instead of resting/crossing it.
    spread_bps = (ask_input - bid_input) / mid * 10_000.0 if mid > 0.0 else float("inf")
    max_spread_bps = float(_cfg(config, "MAX_SPREAD_BPS"))
    if not math.isfinite(spread_bps) or spread_bps > max_spread_bps + 1e-9:
        return _hold_plan(
            "spread_above_max",
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )
    reference_price = price_input if price_input is not None else mid

    if not math.isfinite(reference_price) or reference_price <= 0.0:
        return _hold_plan(
            "missing_price",
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )

    # -- limit prices from the shared SPEC-W2-04 cost model (I6) -----------
    # Both sides are shaped BEFORE sizing so a buy can size against the worst
    # price it might actually pay. If it sized against a reference price near
    # the bid while the passive limit sits near the mid, the order notional
    # could exceed the cash budget (violating I1). Treasury rotation claims no
    # expected return; only the cost model's shared quote/limit shaping is used.
    if have_bid and have_ask and bid_input is not None and ask_input is not None:
        bid, ask = bid_input, ask_input
    else:  # pragma: no cover -- the book was validated above; fail closed anyway
        return _hold_plan(
            "missing_quote",
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )
    if bid <= 0.0 or ask <= 0.0:
        return _hold_plan(
            "invalid_quote",
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )

    # SPEC-W2-05 / I6: a treasury rotation is NOT an alpha signal. It uses
    # ONLY the shared SPEC-W2-04 quote/limit shaping and cost model -- never
    # ``evaluate_net_edge`` with an invented ``expected_return`` (the retired
    # ``SWEEP_EXPECTED_RETURN`` knob was a fabricated policy number pretending
    # to be a 1-day alpha claim). Both sides are shaped here, BEFORE sizing:
    #
    # * the BUY is a PASSIVE limit inside the spread (``urgency=0.0``);
    # * the SELL is a cash-raising REDUCTION priced MARKETABLE
    #   (``urgency=1.0``) so the cash actually arrives.
    #
    # The decomposition is reported on the plan, so a rotation paying a wide
    # spread is visible in the audit trail instead of being silently gated by a
    # made-up carry number.
    sweep_costs = SymbolCostModel()
    buy_shape = shape_limit_prices_and_costs(
        bid=bid,
        ask=ask,
        reference_price=reference_price,
        atr_bps=None,
        symbol=symbol,
        costs=sweep_costs,
        urgency=0.0,
    )
    sell_shape = shape_limit_prices_and_costs(
        bid=bid,
        ask=ask,
        reference_price=reference_price,
        atr_bps=None,
        symbol=symbol,
        costs=sweep_costs,
        urgency=1.0,
    )
    buy_limit_price = _valid_limit_price(buy_shape.limit_price_buy)
    sell_limit_price = _valid_limit_price(sell_shape.limit_price_sell)
    if (
        not buy_shape.usable_quote
        or not sell_shape.usable_quote
        or buy_limit_price is None
        or sell_limit_price is None
    ):
        return _hold_plan(
            "invalid_quote",
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=unsettled_reason,
        )

    # -- sizing: whole shares only, buffer/reserve/cap constrained ----------
    investable_cash = effective_settled_cash - operating_buffer - order_reserve
    max_sgov_value = equity_value * max_allocation_pct
    # A pending SGOV BUY already reserved in ``open_order_notional`` consumes
    # SGOV allocation headroom as well as cash. Counting it only against cash
    # let a second plan in the same pass size against the FULL cap and submit a
    # duplicate clip (I4): with $8,000 of headroom and $8,000 of open orders the
    # remaining cap is 0 -> ``position_cap_reached``.
    #
    # Sub-task 0A-9: ONLY an SGOV commitment may reduce the SGOV cap.
    # ``order_reserve`` also carries NON-treasury open buys (an ``AAPL`` clip)
    # which commit CASH -- ``investable_cash`` already charges them -- but do not
    # consume a single dollar of the ``SGOV`` allocation ceiling. Charging them
    # to the cap as well made a sweep look over-allocated whenever a risk entry
    # was resting, which silently starved the treasury sleeve (V2 bought 15
    # instead of 102 clips in the ablation replay).
    #
    # ``pending_sgov_buy_notional`` is the caller's explicit SGOV-only
    # commitment. Sub-task 0B-13: when it is OMITTED the composition of
    # ``order_reserve`` is UNKNOWN (the caller never decomposed the resting
    # orders into SGOV vs risk), so the planner must be CONSERVATIVE and charge
    # the whole reserve to the cap. Inferring ``0.0`` from ``cash_value <
    # equity_value`` assumed an invested account's resting buys are all risk
    # entries, which silently minted treasury headroom for an account holding a
    # large SGOV sleeve (frontier probe: SGOV $70,000 + cash $30,000 + $5,000
    # open buy on a $100,000 equity bought $8,000 instead of $5,000, i.e. an
    # $85,000 treasury commitment against an $80,000 cap). Over-reserving can
    # only UNDER-buy, which is the safe direction.
    #
    # ``position_value`` here is the FULL held mark and ``pending_sell_qty`` is
    # deliberately NOT subtracted: an open sell order has not filled, so it
    # never frees allocation headroom for a new buy.
    if pending_sgov_buy_notional is None:
        sgov_cap_reserve = order_reserve
    else:
        parsed_pending_sgov = _finite(pending_sgov_buy_notional)
        if parsed_pending_sgov is None or parsed_pending_sgov < 0.0:
            return _hold_plan(
                "invalid_open_order_reserve",
                symbol=symbol,
                as_of=as_of,
                settled_cash=effective_settled_cash,
                operating_buffer=operating_buffer,
                order_reserve=order_reserve,
                unsettled_proceeds=unsettled_total,
                extra_reasons=unsettled_reason,
            )
        # The SGOV commitment is a SUBSET of the resting reserve the caller
        # reported; it may never charge MORE than that reserve to the cap (the
        # difference, if any, is a caller bookkeeping artifact and the CASH
        # side is already covered by ``investable_cash``).
        sgov_cap_reserve = min(order_reserve, parsed_pending_sgov)
    remaining_cap = max(0.0, max_sgov_value - position_value - sgov_cap_reserve)
    buy_budget = min(max(0.0, investable_cash), remaining_cap)
    # Size at the HIGHER of reference and limit: the cash committed can never
    # exceed the budget even when the quote reference is near the bid.
    buy_sizing_price = max(reference_price, buy_limit_price)
    buy_quantity = int(math.floor((buy_budget + 1e-9) / buy_sizing_price))
    buy_notional = buy_quantity * reference_price
    buy_ok = buy_quantity >= 1 and buy_notional >= min_notional

    # I2: the sell trigger is a REAL cash shortage against buffer + reserves,
    # measured on SETTLED cash -- the SPEC-W2-05 formula
    # ``sell_notional = min(position_value, max(0, -investable_cash))``. Using
    # raw ``cash_value`` here hid a genuine settled-cash shortfall: when T+1
    # proceeds are still unsettled the spendable balance sits below the buffer
    # even though the raw balance does not, so the treasury must raise the
    # difference out of SGOV instead of tolerating an un-buffered account.
    #
    # An open SELL withholds SHARES from this rotation only. Its unfilled
    # notional is NOT deducted from ``position_value`` above: doing that made a
    # fully-invested treasury look under-allocated and minted buy headroom the
    # venue was already selling into.
    held_quantity = int(math.floor((position_value + 1e-9) / reference_price))
    if held_shares_cap is not None:
        # The MARK can imply more shares than the account owns (a stale
        # ``market_value``, or a mark that has run past the quote). The proven
        # share count is the hard ceiling on what this rotation may offer.
        held_quantity = min(held_quantity, held_shares_cap)
    free_quantity = max(0, held_quantity - pending_sell_shares)
    sellable_value = max(
        0.0, position_value - pending_sell_shares * reference_price
    )
    obligation_gap = investable_cash
    shortfall = min(sellable_value, max(0.0, -obligation_gap))
    sell_quantity = min(
        free_quantity, int(math.floor((shortfall + 1e-9) / reference_price))
    )
    # NEVER round the quantity UP to clear the minimum notional: the SPEC-W2-05
    # formula caps the sale at the shortfall, so bumping one $100 share to two
    # would sell $200 to raise a $100 shortfall. A marketable limit that
    # tick-rounds below the minimum instead HOLDS
    # (``shortfall_below_min_notional``).
    sell_notional = sell_quantity * reference_price
    sell_limit_notional = sell_quantity * sell_limit_price
    sell_ok = (
        shortfall >= min_notional
        and sell_quantity >= 1
        and sell_notional >= min_notional
        and sell_limit_notional >= min_notional
    )

    # Published on the plan so the adapter can release it on a REFUSED
    # submission (see ``_forget_planned_buy``); stays ``None`` for a SELL/HOLD.
    planned_buy_signature: tuple[Any, ...] | None = None
    if buy_ok:
        signature = (
            as_of,
            round(float(effective_settled_cash), 6),
            round(float(order_reserve), 6),
            round(float(position_value), 6),
            round(float(equity_value), 6),
            round(float(reference_price), 6),
            round(float(bid), 6),
            round(float(ask), 6),
        )
        if signature in _SEEN_BUY_SIGNATURES:
            # Same account snapshot, same book, same pass clock: this rotation
            # was already planned (and, for a caller of the adapter, already
            # submitted). Hold instead of double-buying (I4). A HOLD in between
            # does not reopen it -- it was still the same rotation.
            return _hold_plan(
                "already_swept_this_pass",
                symbol=symbol,
                as_of=as_of,
                settled_cash=effective_settled_cash,
                operating_buffer=operating_buffer,
                order_reserve=order_reserve,
                unsettled_proceeds=unsettled_total,
                extra_reasons=unsettled_reason,
            )
        _SEEN_BUY_SIGNATURES.add(signature)
        planned_buy_signature = signature
        action: SweepAction = "buy"
        quantity = buy_quantity
        notional = buy_notional
        limit_price = buy_limit_price
        reasons = ("cash_above_buffer", "within_position_cap", *unsettled_reason)
    elif sell_ok:
        # A sale is a different rotation: the buy question is open again.
        _SEEN_BUY_SIGNATURES.clear()
        action = "sell"
        quantity = sell_quantity
        notional = sell_notional
        limit_price = sell_limit_price
        reasons = ("cash_short_below_buffer", "sell_to_restore_buffer", *unsettled_reason)
    else:
        # A HOLD never clears a planned BUY signature: ``buy -> hold -> buy`` on
        # one snapshot is still ONE rotation and must not buy twice.
        hold_extra: tuple[str, ...] = ()
        # "Nothing left to sell": a flat treasury, OR every held share already
        # offered by an open sell order. Both are ``no_position``: the venue is
        # already selling the position, so a second sale would offer the same
        # shares twice.
        offered_out = pending_sell_shares > 0 and free_quantity <= 0
        nothing_to_sell = position_value <= 0.0 or offered_out
        if not nothing_to_sell and obligation_gap < 0.0 and (
            shortfall < min_notional or sell_limit_notional < min_notional
        ):
            # The cash shortage is real but cannot justify a round trip: either
            # it is smaller than the minimum, or the whole-share marketable
            # limit rounds below it (one $100 share -> a $99.99 order).
            hold_reason = "shortfall_below_min_notional"
        elif not nothing_to_sell and obligation_gap < 0.0:
            # A large-enough shortage that still cannot be sold (no whole share
            # fits the shortfall at the current reference price).
            hold_reason = "below_min_notional"
        elif nothing_to_sell and obligation_gap < 0.0:
            hold_reason = "no_position"
            if investable_cash <= 0.0:
                # Nothing to sell AND the settled balance is under the buffer:
                # report both facts instead of hiding the account's cash state.
                hold_extra = ("cash_below_buffer",)
        elif investable_cash <= 0.0:
            hold_reason = "cash_below_buffer"
        elif remaining_cap <= 0.0:
            hold_reason = "position_cap_reached"
        else:
            hold_reason = "below_min_notional"
        return _hold_plan(
            hold_reason,
            symbol=symbol,
            as_of=as_of,
            settled_cash=effective_settled_cash,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
            unsettled_proceeds=unsettled_total,
            extra_reasons=(*unsettled_reason, *hold_extra),
        )

    return SweepPlan(
        action=action,
        symbol=symbol,
        notional=round(float(notional), 6),
        quantity=int(quantity),
        settled_cash=round(float(effective_settled_cash), 6),
        operating_buffer=round(float(operating_buffer), 6),
        order_reserve=round(float(order_reserve), 6),
        reasons=reasons,
        as_of=as_of,
        limit_price=limit_price,
        order_style="limit",
        reference_price=reference_price,
        buy_limit_price=buy_limit_price,
        sell_limit_price=sell_limit_price,
        half_spread_bps=_finite(buy_shape.half_spread_bps),
        commission_bps_round_trip=_finite(buy_shape.commission_bps_round_trip),
        slippage_bps_round_trip=_finite(buy_shape.slippage_bps_round_trip),
        safety_margin_bps=_finite(buy_shape.safety_margin_bps),
        all_in_cost_bps=_finite(buy_shape.all_in_cost_bps),
        unsettled_proceeds=round(float(unsettled_total), 6),
        buy_signature=planned_buy_signature,
    )


def plan_sweep(
    *,
    settled_cash: float,
    open_order_notional: float = 0.0,
    pending_fee_reserve: float = 0.0,
    sgov_position_value: float = 0.0,
    sgov_position_qty: int | None = None,
    pending_sell_qty: int = 0,
    equity: float,
    market_open: bool | None = None,
    now: datetime | None = None,
    sgov_price: float | None = None,
    sgov_bid: float | None = None,
    sgov_ask: float | None = None,
    quote_age_seconds: float | None = None,
    quote_timestamp: datetime | None = None,
    unsettled_proceeds: float = 0.0,
    accounting_ledger: object | None = None,
    pending_sgov_buy_notional: float | None = None,
    config: Any = config_module,
) -> SweepPlan:
    """Plan one idempotent ``SGOV`` buy/sell/hold (SPEC-W2-05).

    Thin wrapper around :func:`_plan_sweep_core`; see that function for the
    parameter contract. The returned :class:`SweepPlan` carries the shared
    SPEC-W2-04 cost decomposition, but no ``expected_return`` is ever claimed:
    a treasury rotation is not an alpha signal and is never priced through
    ``evaluate_net_edge``.
    """
    return _plan_sweep_core(
        settled_cash=settled_cash,
        open_order_notional=open_order_notional,
        pending_fee_reserve=pending_fee_reserve,
        sgov_position_value=sgov_position_value,
        sgov_position_qty=sgov_position_qty,
        pending_sell_qty=pending_sell_qty,
        equity=equity,
        market_open=market_open,
        now=now,
        sgov_price=sgov_price,
        sgov_bid=sgov_bid,
        sgov_ask=sgov_ask,
        quote_age_seconds=quote_age_seconds,
        quote_timestamp=quote_timestamp,
        unsettled_proceeds=unsettled_proceeds,
        accounting_ledger=accounting_ledger,
        pending_sgov_buy_notional=pending_sgov_buy_notional,
        config=config,
    )


# ---------------------------------------------------------------------------
# Order intent (limit-only, broker-shaped, deterministic client order id)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SweepOrderIntent:
    """A broker-ready LIMIT order derived from an executed :class:`SweepPlan`.

    The shape matches the broker's ``submit_order_intent`` contract (symbol,
    side, whole-share quantity, ``order_style``, ``limit_price``) plus the
    decision audit trail (``decision_time`` / ``reference_price``) used for
    slippage truth.

    ``client_order_id`` is deterministic for a given plan so an
    idempotency-aware caller can use it to reject a duplicate submission. The
    repository's ``PortfolioManager`` currently mints its own UUID per order;
    I4 is enforced upstream by the plan itself (open-order reserve + cash
    buffer), not by the id.
    """

    @property
    def reason(self) -> str:
        """Machine-readable order reason for the portfolio-manager log."""
        return "sgov_sweep:" + ",".join(self.reasons or ("hold",))

    @property
    def decision_time(self) -> datetime | None:
        """Decision timestamp (never later than the eventual fill)."""
        return self.as_of

    @property
    def post_only(self) -> bool:
        """Equity post-only emulation is by price; no venue flag is claimed."""
        return False

    symbol: str
    side: Literal["buy", "sell"]
    quantity: int
    order_style: Literal["limit"]
    limit_price: float
    notional: float
    time_in_force: str
    source: Literal["sgov_sweep"]
    client_order_id: str
    as_of: datetime | None
    reduce_only: bool
    reference_price: float | None
    all_in_cost_bps: float | None
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "quantity": self.quantity,
            "order_style": self.order_style,
            "limit_price": self.limit_price,
            "notional": self.notional,
            "time_in_force": self.time_in_force,
            "source": self.source,
            "client_order_id": self.client_order_id,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "reduce_only": self.reduce_only,
            "reference_price": self.reference_price,
            "all_in_cost_bps": self.all_in_cost_bps,
            "reasons": list(self.reasons),
        }


def _default_client_order_id(plan: SweepPlan) -> str:
    stamp = (
        plan.as_of.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        if plan.as_of is not None
        else "na"
    )
    price = int(round(float(plan.limit_price or 0.0) * 100))
    return (
        f"sweep-{plan.symbol.lower()}-{plan.action}-{stamp}"
        f"-{plan.quantity}sh-{price}"
    )


def build_sweep_order_intent(
    plan: SweepPlan,
    *,
    client_order_id: str | None = None,
    time_in_force: str = "day",
) -> SweepOrderIntent:
    """Turn a buy/sell plan into a LIMIT order intent (raises on a hold).

    Refuses to build anything without a positive whole-share quantity and a
    positive finite limit price, and hard-codes ``order_style="limit"`` so no
    caller can turn treasury rotation into a market order (I6).
    """
    if not isinstance(plan, SweepPlan):
        raise TypeError("plan must be a SweepPlan.")
    if plan.action not in {"buy", "sell"}:
        raise ValueError(f"a {plan.action!r} plan has no order to build.")
    if plan.order_style != "limit":
        raise ValueError("sweep orders are limit-only (I6).")
    if not isinstance(plan.quantity, int) or plan.quantity < 1:
        raise ValueError("sweep order quantity must be a whole number of shares >= 1.")
    if (
        plan.limit_price is None
        or not math.isfinite(float(plan.limit_price))
        or float(plan.limit_price) <= 0.0
    ):
        raise ValueError("sweep order requires a positive finite limit price.")
    if plan.as_of is not None:
        _require_aware(plan.as_of, "plan.as_of")
    tif = str(time_in_force).strip().lower() or "day"
    if tif not in {"day", "gtc"}:
        raise ValueError(
            f"unsupported sweep time_in_force {time_in_force!r}; use 'day' or 'gtc'."
        )

    notional = float(plan.quantity) * float(plan.limit_price)
    return SweepOrderIntent(
        symbol=plan.symbol,
        side=plan.action,
        quantity=int(plan.quantity),
        order_style="limit",
        limit_price=float(plan.limit_price),
        notional=round(notional, 6),
        time_in_force=tif,
        source="sgov_sweep",
        client_order_id=client_order_id or _default_client_order_id(plan),
        as_of=plan.as_of,
        reduce_only=plan.action == "sell",
        reference_price=plan.reference_price,
        all_in_cost_bps=plan.all_in_cost_bps,
        reasons=plan.reasons,
    )


# ---------------------------------------------------------------------------
# Post-entry-pass adapter (the only side-effecting entry point)
# ---------------------------------------------------------------------------


def _symbol_key(symbol: object) -> str:
    """Comparison key for a symbol (crypto slash-insensitive, case-insensitive)."""
    return str(symbol or "").strip().upper().replace("/", "")


def _ledger_is_readable(ledger: object) -> bool:
    """True when ``ledger`` can prove settled cash (one query is callable)."""
    return any(
        callable(getattr(ledger, name, None))
        for name in ("settled_cash", "unsettled_proceeds")
    )


def _resolve_broker_accounting_ledger(broker: object) -> tuple[object | None, bool]:
    """``(ledger, ok)`` for the broker's ``AccountingLedger`` accessor.

    The ledger is the only broker-side proof of which sale proceeds are still
    UNSETTLED (I2), so its absence and its failure are different facts:

    * the broker exposes no ledger accessor AT ALL -> ``(None, True)`` (nothing
      to query; another settlement source may still prove the balance). This is
      the ordinary broker TEST DOUBLE, which has no books to be missing.
    * accessing or constructing it raises, it returns ``None``, or it returns
      an object that can answer neither ``settled_cash`` nor
      ``unsettled_proceeds`` -> ``(None, False)``. A broker that DEFINES the
      accessor is saying it owns a ledger; returning nothing is a broken
      ledger, not an empty one (the reviewer's ``BROKEN REAL GETTER`` probe),
      so settlement CANNOT be proven and the caller holds with
      ``settled_cash_unavailable`` instead of trusting a supplied balance.
    """
    try:
        ledger = getattr(broker, "accounting_ledger", None)
    except Exception:  # noqa: BLE001 -- a property that raises is unprovable
        return None, False

    if ledger is None:
        reader = getattr(broker, "get_accounting_ledger", None)
        if not callable(reader):
            return None, True
        try:
            ledger = reader()
        except Exception:  # noqa: BLE001 -- an unreadable ledger fails closed
            return None, False
        if ledger is None:
            # The accessor exists but produced nothing: unprovable settlement.
            return None, False

    if not _ledger_is_readable(ledger):
        return None, False
    return ledger, True


def _broker_accounting_ledger(broker: object) -> object | None:
    """The broker's readable ``AccountingLedger``, else None (best effort)."""
    ledger, _ok = _resolve_broker_accounting_ledger(broker)
    return ledger


def _resolve_settled_cash_evidence(
    broker: object, *, now: datetime, ledger: object | None = None
) -> tuple[float | None, bool]:
    """``(settled_cash, ok)`` -- ``ok`` False means a PRESENT source failed.

    ``(None, True)`` means no source exists at all (nothing to query, so
    nothing is known to be wrong); ``(None, False)`` means a source that IS
    present could not prove settlement and the caller must hold. The adapter
    needs that distinction when the caller supplied its own ``settled_cash``:
    a supplied balance may stand when there is nothing to check it against, but
    it may never paper over a broken settlement source.
    """
    withdrawable: float | None = None
    reader = getattr(broker, "get_withdrawable_cash", None)
    if callable(reader):
        try:
            withdrawable = _finite(reader())
        except Exception:  # noqa: BLE001 -- unavailable cash must fail closed
            return None, False
        if withdrawable is None or withdrawable < 0.0:
            return None, False

    ledger_settled: float | None = None
    if ledger is not None:
        query = getattr(ledger, "settled_cash", None)
        if callable(query):
            try:
                ledger_settled = _finite(query(as_of=now))
            except Exception:  # noqa: BLE001 -- unverifiable balance fails closed
                return None, False
            if ledger_settled is None or ledger_settled < 0.0:
                return None, False

    if withdrawable is not None and ledger_settled is not None:
        return min(withdrawable, ledger_settled), True
    if withdrawable is not None:
        return withdrawable, True
    return ledger_settled, True


def _resolve_settled_cash(
    broker: object, *, now: datetime, ledger: object | None = None
) -> float | None:
    """Provably SETTLED cash from ``broker``, or ``None`` when unproven.

    Two independent settlement sources are consulted, and the SMALLER wins
    (SPEC-W2-05 I2 -- unsettled proceeds are never sweepable):

    1. ``get_withdrawable_cash()`` -- the broker's settled/withdrawable balance.
       ``non_marginable_buying_power`` is refused there now: buying power is not
       settled cash.
    2. an ``AccountingLedger`` (``settled_cash(as_of=now)``) that proves
       settlement from the books. The caller resolves it ONCE (see
       ``_resolve_broker_accounting_ledger``) and passes it in, so a broken
       accessor is reported as "settlement unprovable" before this runs and the
       ledger is never opened twice for one pass.

    ``get_cash`` is deliberately NOT a fallback: on a T+1 cash account raw cash
    can include unsettled sale proceeds, which I2 forbids sweeping. A broker
    that only exposes raw ``cash`` therefore yields ``None`` and the caller holds
    with ``settled_cash_unavailable``.

    Fail closed when a PRESENT source is unusable: an exception, a non-finite
    value or a negative balance means settlement cannot be proven, so no sweep
    may be sized from it (the other source merely *raising the estimate* is not
    evidence that the missing numbers are fine).
    """
    value, ok = _resolve_settled_cash_evidence(broker, now=now, ledger=ledger)
    if not ok:
        return None
    return value


def _resolve_broker_sgov_quote(
    broker: object,
    symbol: str,
    *,
    now: datetime,
    max_age_seconds: float,
) -> tuple[float | None, float | None, float | None, str | None, datetime]:
    """Fresh timestamped ``(bid, ask, age_seconds, reason, as_of)`` for ``symbol``.

    ONLY a genuine ``get_quote`` payload is accepted. ``get_last_price`` is
    deliberately NOT a fallback: a last trade is undated (we cannot prove it is
    current) and has no bid/ask, so pricing a limit order off it is exactly the
    stale-price order I5 forbids. A last-trade-only or undated adapter therefore
    returns ``missing_quote``; an old quote returns ``stale_quote``; either way
    the caller holds and submits nothing.

    The age is measured against the caller's decision clock (``now``), and ANY
    negative age fails closed as ``stale_quote`` (SPEC-W2-04 I3, 0A-4a): a
    future-dated book is unprovable, and the retired 1-second "clock
    granularity" allowance also forgave a genuinely future stamp.

    Timing edge cases handled explicitly:

    * EVERY stated-age alias (``quote_age_seconds`` / ``age_seconds``) is
      evidence, never only the first one: a ``0`` next to an honest
      ``age_seconds=7200`` must not price a two-hour-old book (SPEC-W2-05).
    * EVERY timestamp alias (``quote_timestamp``, ``timestamp``,
      ``quote_as_of``, ``quote_ts``, ``ts``, ``as_of``) is evidence too, and the
      STALEST stamp governs. ``_quote_field`` used to stop at the first hit, so
      a fresh ``timestamp`` laundered an ancient ``quote_timestamp`` on the same
      payload; an unparseable/naive alias now fails the payload closed.
    * a PRESENT-but-unusable stated age (``NaN``/``inf``/text) is unprovable
      freshness -> ``stale_quote``. It is NOT coerced to ``None`` and then
      "recovered" from the timestamp, which made a NaN-age book look fresh.
    * a broker stamps the book when IT reads it, a few seconds after the
      pass-start ``now``. A timestamp up to ``_QUOTE_LEAD_TOLERANCE_SECONDS``
      ahead of ``now`` is therefore the broker's own read time, not a forged
      future stamp: the effective decision clock advances to it (the plan and
      the order are then stamped with the quote's time). Beyond that tolerance
      it stays a future-dated, unprovable book -> ``stale_quote``.
    * EVERY stamp is ALSO aged against the wall clock whenever ``now`` is a real
      (<= 14-day-old) pass clock (SPEC-W2-05 I5/I6). A probe whose ``now`` is
      an hour or 25 hours behind wall time and whose book is stamped at/near
      that ``now`` looks 0s old to the pass clock but is provably old right now
      -> ``stale_quote``.

    Returns the decision timestamp the caller must use (``as_of``): ``now``
    normally, or the quote's own stamp when it was legitimately read later.
    """
    reader = getattr(broker, "get_quote", None)
    if not callable(reader):
        return None, None, None, "missing_quote", now
    try:
        payload = reader(symbol)
    except Exception:  # noqa: BLE001 -- a missing quote holds (I5)
        return None, None, None, "missing_quote", now
    if payload is None:
        return None, None, None, "missing_quote", now

    bid = _finite(_quote_field(payload, "bid", "bid_price"))
    ask = _finite(_quote_field(payload, "ask", "ask_price"))
    if (
        bid is None
        or ask is None
        or bid <= 0.0
        or ask <= 0.0
        or ask < bid
    ):
        return None, None, None, "missing_quote", now

    # SPEC-W2-05: EVERY timestamp alias on the payload is evidence, never only
    # the first hit of ``_quote_field``. A fresh ``timestamp`` next to an
    # ancient ``quote_timestamp`` (or ``as_of``/``ts``) is a stale book with a
    # flattering alias, so every present stamp is parsed (an unparseable/naive
    # one fails the whole payload closed) and aged; the stalest leg governs.
    stamps: list[datetime] = []
    for name in _QUOTE_TIMESTAMP_FIELD_NAMES:
        raw_stamp = _quote_field(payload, name)
        if raw_stamp is None:
            continue
        quoted_at = _aware_utc(raw_stamp)
        if quoted_at is None:
            return None, None, None, "stale_quote", now
        stamps.append(quoted_at)

    # SPEC-W2-05: EVERY stated-age alias is evidence.
    stated_ages = _stated_quote_ages(payload)
    if stated_ages is None:
        # A PRESENT age that is NaN/inf/text is not "no age": it is an
        # unprovable freshness claim, and dropping it (NaN -> None) used to let
        # the timestamp below declare the very same book fresh.
        return bid, ask, None, "stale_quote", now

    as_of = now
    if not stated_ages and stamps:
        # The broker stamped the book at its own read time (a few seconds after
        # this pass began) -- but only when EVERY stamp leads ``now`` within the
        # tolerance. A stamp at/behind ``now``, or beyond it, keeps the decision
        # clock where it is so the skew stays visible (and fails closed).
        leads = [(stamp - now).total_seconds() for stamp in stamps]
        if all(0.0 < lead <= _QUOTE_LEAD_TOLERANCE_SECONDS for lead in leads):
            as_of = max(stamps)

    # EVERY present stamp AND every stated age is a leg of the ONE freshness
    # verdict, all measured at the same decision clock (each stamp leg also
    # carries the wall-clock cross-check, SPEC-W2-05 I5/I6). A leg that cannot
    # be proven (``None``) or is negative (a future-dated book, a clock-skewed
    # probe, a stated negative age) fails the payload closed; otherwise the
    # STALEST leg governs, so no flattering alias can launder an old one.
    ages: list[float] = [float(age) for age in stated_ages]
    unprovable = False
    for stamp in stamps:
        leg = _quote_age_seconds(
            quote_age_seconds=None, quote_timestamp=stamp, now=as_of
        )
        if leg is None:
            unprovable = True
            continue
        ages.append(leg)
    if unprovable or not ages:
        return bid, ask, None, "stale_quote", as_of
    if any(age < 0.0 for age in ages):
        return bid, ask, min(ages), "stale_quote", as_of
    age = max(ages)
    if age > max_age_seconds:
        return bid, ask, age, "stale_quote", as_of
    return bid, ask, age, None, as_of


def _broker_positions(broker: object) -> object | None:
    """Broker position payload, or ``None`` when it cannot be read."""
    reader = getattr(broker, "get_all_positions", None)
    if not callable(reader):
        return None
    try:
        return list(reader())
    except Exception:  # noqa: BLE001 -- unknown position value fails closed
        return None


def _position_field(position: object, name: str) -> Any:
    if isinstance(position, dict):
        return position.get(name)
    return getattr(position, name, None)


def _position_symbol(position: object, fallback: object = None) -> object:
    if isinstance(position, dict):
        return position.get("symbol", fallback)
    return getattr(position, "symbol", fallback)


def _position_notional(
    position: object, *, quote_mid: float | None = None
) -> float | None:
    """Market value of one position, or ``None`` when unknowable.

    The mark is the LARGER of the broker's ``market_value`` and
    ``quantity x price``, where the price is the LARGER of the row's own
    ``current_price`` and the fresh quoted mid. A STALE row price must never
    under-value the holding: 75 shares carrying a stale ``current_price = 50``
    at a fresh $100 quote are $7,500, never $3,750. ``avg_entry_price`` is
    deliberately NEVER used: it is a historical COST BASIS, so a holding
    bought at $50/share and now worth
    $100/share would be valued at half its real mark ($3,750 instead of $7,500
    for 75 shares) and the sweep would keep buying past the hard allocation
    cap. A stale ``market_value`` is likewise never allowed to under-value the
    row when the live share count and quote prove a bigger mark.

    A negative quantity or ``market_value`` (a short / a broker glitch) is not
    a treasury value we can count and returns ``None``; a row we cannot value
    at all also returns ``None`` so the planner HOLDS: assuming zero would let
    a sweep push treasury holdings through the cap.
    """
    market_value = _finite(_position_field(position, "market_value"))
    quantity = _finite(_position_field(position, "qty"))
    if quantity is None:
        quantity = _finite(_position_field(position, "quantity"))
    if (quantity is not None and quantity < 0.0) or (
        market_value is not None and market_value < 0.0
    ):
        return None

    current_price = _finite(_position_field(position, "current_price"))
    mid = _finite(quote_mid)
    if mid is not None and mid > 0.0:
        if current_price is None or current_price <= 0.0:
            # No usable mark on the row: the fresh quoted mid is the mark.
            current_price = mid
        else:
            # The row's price may be STALE ($50 on a holding now quoted at
            # $100). The proven quantity is marked at the HIGHER of the two, so
            # a lagging row can never mint fake allocation headroom.
            current_price = max(current_price, mid)
    elif current_price is not None and current_price <= 0.0:
        current_price = None

    quantity_value: float | None = None
    if (
        quantity is not None
        and current_price is not None
        and current_price > 0.0
    ):
        quantity_value = quantity * current_price

    if market_value is not None and quantity_value is not None:
        # A zero/stale broker mark on a real holding is not a free position:
        # the live quantity x quote is the floor of the value.
        return max(market_value, quantity_value)
    if quantity_value is not None:
        return quantity_value
    if market_value is not None:
        return market_value
    return None


def _treasury_position_value(
    positions: object, symbol: str, *, quote_mid: float | None = None
) -> float | None:
    """Market value of ``symbol`` inside ``positions`` (dict OR list payload).

    Returns ``0.0`` when the symbol is genuinely absent (a flat treasury), and
    ``None`` when a matching position cannot be valued -- the caller must then
    hold rather than assume zero. ``quote_mid`` is the fresh quoted mark: it is
    the mark of a row with no usable ``current_price``, and it is the FLOOR of
    the mark for a row whose ``current_price`` is stale.
    """
    if positions is None:
        return None
    key = _symbol_key(symbol)
    if isinstance(positions, dict):
        entries = list(positions.items())
    else:
        if isinstance(positions, (str, bytes)):
            return None
        try:
            entries = [(None, position) for position in positions]
        except TypeError:
            return None

    total = 0.0
    for dict_symbol, position in entries:
        held = _position_symbol(position, dict_symbol)
        if _symbol_key(held) != key:
            continue
        notional = _position_notional(position, quote_mid=quote_mid)
        if notional is None:
            return None
        total += notional
    return total


def _treasury_position_quantity(positions: object, symbol: str) -> float | None:
    """Held SHARE quantity of ``symbol`` inside ``positions`` (dict OR list).

    Returns ``0.0`` when the symbol is genuinely absent (a flat treasury) and
    ``None`` when a matching row cannot be turned into a proven quantity -- the
    caller must then KEEP a reservation (and HOLD) instead of inferring a fill.

    This is the fill evidence for a sweep order. A price-only move changes
    ``market_value`` without changing ``qty``, so only the SHARE count can prove
    that bought shares arrived (or that sold shares left) the book. A dollar
    mark is never divided by a price to synthesise one: only an explicit
    ``qty`` / ``quantity`` counts.
    """
    if positions is None:
        return None
    key = _symbol_key(symbol)
    if isinstance(positions, dict):
        entries = list(positions.items())
    else:
        if isinstance(positions, (str, bytes)):
            return None
        try:
            entries = [(None, position) for position in positions]
        except TypeError:
            return None

    total = 0.0
    for dict_symbol, position in entries:
        held = _position_symbol(position, dict_symbol)
        if _symbol_key(held) != key:
            continue
        quantity = _finite(_position_field(position, "qty"))
        if quantity is None:
            quantity = _finite(_position_field(position, "quantity"))
        if quantity is None:
            # A dollar mark is NOT a share count. ``market_value / price``
            # INVENTS shares from a re-marked value ($7,500 -> $8,000 at $100
            # "proves" 5 shares that never arrived and would retire a pending
            # buy; a stale $600 mark would "prove" 6 shares of a 5-share
            # holding and offer a short sale). ONLY an explicit ``qty`` /
            # ``quantity`` is fill evidence; anything else is UNKNOWN ->
            # ``None`` so no reservation is ever dropped or sold on a guess.
            return None
        total += quantity
    return total


def _order_field(order: object, name: str) -> Any:
    """One field from a broker open-order payload (dict OR SDK object)."""
    if isinstance(order, dict):
        return order.get(name)
    return getattr(order, name, None)


def _side_key(value: object) -> str:
    """Comparison key for a broker side (``OrderSide.BUY`` -> ``"buy"``)."""
    value = getattr(value, "value", value)
    return str(value or "").strip().lower()


_POSITION_QTY_EPSILON: float = 1e-6
"""Share slack when comparing a position's quantity with a submission's."""


def _last_open_orders_ok(broker: object) -> bool:
    """``False`` when ``broker`` reports a FAILED open-order read.

    A broker double that predates the flag, and a broker that never read the
    book, are treated as fine (there is nothing known to be wrong)."""
    reader = getattr(broker, "last_open_orders_ok", None)
    if callable(reader):
        try:
            return bool(reader())
        except Exception:  # noqa: BLE001 -- an unreadable flag fails closed
            return False
    return bool(getattr(broker, "_last_open_orders_ok", True))


def _read_open_orders(broker: object) -> tuple[list | None, bool]:
    """``(orders, ok)`` -- the venue's open book, or ``(None, False)``.

    ``list_open_orders()`` returns ``[]`` on failure, so the empty list alone is
    NOT evidence of an empty book: the broker's ``_last_open_orders_ok`` flag
    (or ``last_open_orders_ok()``) must confirm the read. An unreadable book
    means every open-order commitment is UNKNOWN and the sweep must hold.
    """
    reader = getattr(broker, "list_open_orders", None)
    if not callable(reader):
        return [], True
    try:
        orders = list(reader())
    except Exception:  # noqa: BLE001 -- unknown open orders must fail closed
        return None, False
    if not _last_open_orders_ok(broker):
        return None, False
    return orders, True


def _tracked_sweep_orders(raw: object) -> dict[str, dict[str, object]] | None:
    """Normalize a pending-order registry to ``{order_id: entry}``.

    Each entry carries the submitted ``notional``, the number of shares the
    clip ordered (``order_qty``) and the held quantity observed when it was
    submitted (``position_qty_at_submit``). ``None`` for either quantity means
    an older adapter / a test double stored only the notional: without a proven
    quantity NO fill can be proven, so the reserve is kept -- never dropped on
    a guess.

    ``position_value_at_submit`` is kept as AUDIT context only. It is never fill
    evidence: an unfilled clip whose mark ticks up raises the position's market
    value without a single share arriving.

    ``submitted_at`` is kept so an expired prior-session DAY clip can be
    retired (see ``_prune_filled_sweep_orders``): an unfilled DAY order cannot
    survive its session, so once the venue's open book no longer lists it on a
    LATER New York date it can never fill and must stop reserving cash.

    ``None`` means a PRESENT registry is unreadable (a bad notional), which
    must fail closed exactly like an unreadable open book.
    """
    if raw is None:
        return {}
    entries: dict[str, dict[str, object]] = {}
    if not isinstance(raw, dict):
        notional = _finite(raw)
        if notional is None or notional < 0.0:
            return None
        return {
            "": {
                "notional": notional,
                "position_value_at_submit": None,
                "position_qty_at_submit": None,
                "order_qty": None,
                "submitted_at": None,
            }
        }
    for order_id, entry in raw.items():
        if isinstance(entry, dict):
            notional = _finite(entry.get("notional"))
            mark = _finite(entry.get("position_value_at_submit"))
            qty_at_submit = _finite(entry.get("position_qty_at_submit"))
            order_qty = _finite(entry.get("order_qty"))
            submitted_at = entry.get("submitted_at")
            broker_id = entry.get("broker_order_id")
        else:
            notional = _finite(entry)
            mark = None
            qty_at_submit = None
            order_qty = None
            submitted_at = None
            broker_id = None
        if notional is None or notional < 0.0:
            return None
        entries[str(order_id)] = {
            "notional": notional,
            "position_value_at_submit": mark,
            "position_qty_at_submit": qty_at_submit,
            "order_qty": order_qty,
            "submitted_at": (
                submitted_at
                if isinstance(submitted_at, datetime) and submitted_at.tzinfo
                else None
            ),
            "broker_order_id": None if broker_id is None else str(broker_id),
        }
    return entries


def _prune_filled_sweep_orders(
    tracked: dict[str, dict[str, object]],
    *,
    side: str,
    position_qty: float | None,
    now: datetime | None = None,
    open_order_ids: set[str] | None = None,
) -> dict[str, dict[str, object]]:
    """Drop locally tracked orders the BROKER POSITION proves have filled.

    ONLY a SHARE-COUNT move can retire a local reservation:

    * a BUY filled when the held quantity rose by the ordered quantity,
    * a SELL filled when it fell by the ordered quantity.

    ``market_value`` is deliberately NOT fill evidence. When ``SGOV`` ticks up
    (e.g. ``75`` shares marked from ``$7,500`` to ``$7,545``) the position's
    market value rises with ``qty`` unchanged, and retiring the pending clip on
    that move freed the reservation for a second duplicate buy.

    Without a proven quantity at submission (an older registry) or a current
    quantity (unreadable positions) nothing can be proven filled, so the
    reservation is kept. Unrelated order ids in ``list_open_orders()`` never
    drop a local reservation either: the venue may report a different
    filter/page than the clip we submitted.

    A ``DAY`` order does not survive its session, though: a locally tracked clip
    submitted on an EARLIER New York calendar date that the venue's open book no
    longer lists was expired/cancelled at the close and can never fill, so it
    must stop reserving cash (or shares) today. That retirement needs POSITIVE
    evidence -- a readable open book (``open_order_ids`` is not ``None``) that
    does not contain the clip -- and a decision clock (``now``). A missing book
    or an absent clock proves nothing and keeps the reservation.
    """
    session_day: date | None = None
    if now is not None:
        session_day = now.astimezone(MARKET_TIMEZONE).date()
    kept: dict[str, dict[str, object]] = {}
    for order_id, entry in tracked.items():
        if session_day is not None and open_order_ids is not None:
            submitted_at = entry.get("submitted_at")
            if isinstance(submitted_at, datetime) and submitted_at.tzinfo is not None:
                submitted_day = submitted_at.astimezone(MARKET_TIMEZONE).date()
                if submitted_day < session_day:
                    ids = {str(order_id).strip()}
                    broker_id = entry.get("broker_order_id")
                    if broker_id is not None:
                        ids.add(str(broker_id).strip())
                    ids.discard("")
                    if not (ids & open_order_ids):
                        # Prior-session DAY clip, absent from today's open book:
                        # expired at a close and unfillable -> stop reserving.
                        print(
                            f"[sweep] retiring expired prior-session sweep order "
                            f"{order_id} (submitted {submitted_day.isoformat()}, "
                            f"absent from the open book on {session_day.isoformat()})"
                        )
                        continue
        if position_qty is None:
            kept[order_id] = entry
            continue
        qty_at_submit = _finite(entry.get("position_qty_at_submit"))
        order_qty = _finite(entry.get("order_qty"))
        filled = False
        if order_qty is not None and order_qty > 0.0 and qty_at_submit is not None:
            if side == "buy":
                filled = (
                    position_qty >= qty_at_submit + order_qty - _POSITION_QTY_EPSILON
                )
            else:
                filled = (
                    position_qty <= qty_at_submit - order_qty + _POSITION_QTY_EPSILON
                )
        if not filled:
            kept[order_id] = entry
    return kept


def _open_order_notional(order: object) -> float | None:
    """Positive cash a NON-treasury open BUY commits, or ``None`` if unknown.

    ``qty * limit_price`` is preferred (it is what the venue reserves); a
    payload that only carries a ``notional`` is accepted. An order with neither
    is UNQUANTIFIABLE -- a market order, a broken payload -- so the caller must
    fail closed rather than pretend it costs nothing.
    """
    quantity = _finite(_order_field(order, "qty"))
    if quantity is None:
        quantity = _finite(_order_field(order, "quantity"))
    limit_price = _finite(_order_field(order, "limit_price"))
    if quantity is not None and limit_price is not None and limit_price > 0.0:
        priced = abs(quantity) * limit_price
        if priced > 0.0:
            return priced
    notional = _finite(_order_field(order, "notional"))
    if notional is not None and notional > 0.0:
        return abs(notional)
    return None


def _order_identifiers(order: object) -> set[str]:
    """Every id an open-order payload can be matched on (client or broker)."""
    ids: set[str] = set()
    for name in ("client_order_id", "id", "order_id", "broker_order_id"):
        value = _order_field(order, name)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            ids.add(text)
    return ids


def _order_share_quantity(order: object) -> float | None:
    """PROVEN positive share count of an open order, else ``None``.

    ``qty`` / ``quantity`` / ``order_qty`` of zero, a negative value, a
    non-finite value or a missing field is UNKNOWN -- an order that cannot state
    how many shares it offers reserves nothing measurable, so the caller holds.
    """
    quantity: float | None = None
    for name in ("order_qty", "qty", "quantity"):
        quantity = _finite(_order_field(order, name))
        if quantity is not None:
            break
    if quantity is None or quantity <= 0.0:
        return None
    return abs(float(quantity))


def _reserved_buy_order_ids(
    broker: object, explicit: Iterable[str] | None
) -> frozenset[str]:
    """Order ids the CALLER's ``open_order_notional`` already counts.

    The effective reserve SUMS disjoint commitments, so it must know which
    venue orders the caller's own number already covers: a ``PortfolioManager``
    pending-buy map (keyed by client AND broker order id) mirrors exactly the
    orders it reserved. Callers pass those ids explicitly; a broker double that
    carries the same registry attribute is read too, for symmetry.

    Anything unknown is treated as NOT covered, which over-reserves (under-buys)
    rather than spending cash an open buy has already committed.
    """
    ids: set[str] = set()

    def _collect(values: object) -> None:
        if values is None:
            return
        if isinstance(values, (str, bytes)):
            text = str(values).strip()
            if text:
                ids.add(text)
            return
        try:
            iterator = list(values)
        except TypeError:
            return
        for value in iterator:
            if value is None:
                continue
            text = str(value).strip()
            if text:
                ids.add(text)

    _collect(explicit)
    tracked = getattr(broker, "_pending_buy_notional", None)
    if isinstance(tracked, dict):
        _collect(tracked.keys())
    return frozenset(ids)


@dataclass(frozen=True)
class SweepReserves:
    """Unfilled commitments that constrain one sweep pass.

    ``buy_notional`` and ``sell_notional`` are the treasury's own open clips;
    ``sell_qty`` is how many treasury SHARES those open sells already offer;
    ``venue_non_sgov_buy_notional`` is cash committed by non-treasury open buys
    (this engine, an earlier process, or an outside order) and
    ``uncounted_venue_non_sgov_buy_notional`` is the part of it whose order id is
    NOT already in the caller's reserve -- the only part that must be ADDED to
    it (adding all of it would double-reserve the caller's own orders).

    ``reserved_sgov_buy_notional`` is the treasury-BUY notional the CALLER
    already counted in ``open_order_notional`` (its ids are in
    ``reserved_buy_order_ids``). It is NOT added to the cash reserve again --
    that is the double-count this decomposition exists to prevent -- but it is
    still an SGOV commitment, so it must be charged to the SGOV allocation CAP
    (``pending_sgov_buy_notional``). Sub-task 0A-9: an ``AAPL`` buy commits cash
    only and owns no treasury headroom.

    A ``None`` field means that commitment cannot be proven (an unreadable
    registry/book, or an open order with no usable quantity/price/notional) and
    the caller must HOLD instead of assuming zero.
    """

    buy_notional: float | None
    sell_notional: float | None
    sell_qty: float | None
    venue_non_sgov_buy_notional: float | None = 0.0
    uncounted_venue_non_sgov_buy_notional: float | None = 0.0
    reserved_sgov_buy_notional: float | None = 0.0


def _pending_sweep_reserves(
    broker: object,
    symbol: str,
    *,
    position_qty: float | None = None,
    reserved_buy_order_ids: Iterable[str] | None = None,
    now: datetime | None = None,
) -> SweepReserves:
    """Unfilled commitments that constrain one sweep pass, from BOTH sources.

    The reserve is the UNION of two sources, deduplicated by
    ``client_order_id`` / ``broker_order_id`` (I1/I4):

    * the adapter's own submitted clips -- ``broker._pending_sweep_buy_notional``
      and ``broker._pending_sweep_sells`` -- so a broker double without
      ``list_open_orders`` still reserves what THIS process submitted;
    * every open order in ``broker.list_open_orders()``: the treasury's own
      BUY/SELL clips (a clip submitted by an earlier process, or by the other
      engine, is reserved too) AND every non-treasury BUY, whichever process
      placed it -- an open ``AAPL`` buy commits the same cash as an ``SGOV``
      one, so reserving only the treasury symbol let the sweep spend it.

    Buys the CALLER already reserved (their order ids are in
    ``reserved_buy_order_ids``) are counted ONCE. Non-treasury ones are reported
    in ``venue_non_sgov_buy_notional`` but NOT in
    ``uncounted_venue_non_sgov_buy_notional`` (only the uncounted part is added
    to the caller's number); a treasury BUY whose id the caller named is
    skipped entirely from ``buy_notional`` -- otherwise the clip the caller
    passed as ``open_order_notional`` would be reserved a second time from the
    venue book. That includes a LOCALLY tracked clip the caller also counted:
    it is skipped from ``buy_notional`` too, but its notional is reported in
    ``reserved_sgov_buy_notional`` so it still charges the SGOV allocation cap
    (Sub-task 0B-15).

    A locally tracked clip is retired ONLY when the broker position proves a
    SHARE-COUNT fill (see ``_prune_filled_sweep_orders``): a price move is not
    a fill, and unrelated open order ids never drop it because the venue's list
    may be filtered or paginated.

    The ONE exception is an EXPIRED prior-session DAY clip: a clip submitted on
    an earlier New York date that a READABLE open book no longer lists cannot
    fill any more, so it stops reserving cash (or shares) today. That needs the
    decision clock (``now``) AND a successful open-order read, both of which the
    caller supplies; without them the reservation is kept.

    Any ``None`` field means the commitment cannot be proven and the caller
    must HOLD, never assume zero. That includes an open SELL whose SHARE count
    is unknown: without it the sale cannot be withheld from the position, so a
    second pass would offer the same shares again.
    """
    key = _symbol_key(symbol)
    tracked_buys = _tracked_sweep_orders(
        getattr(broker, "_pending_sweep_buy_notional", None)
    )
    tracked_sells = _tracked_sweep_orders(getattr(broker, "_pending_sweep_sells", None))
    if tracked_buys is None or tracked_sells is None:
        return SweepReserves(None, None, None, None)
    # The venue book is read BEFORE pruning: an expired prior-session DAY clip
    # may only be retired against POSITIVE evidence (a readable book that no
    # longer lists it). A failed read stays UNKNOWN and never prunes.
    orders, ok = _read_open_orders(broker)
    if not ok or orders is None:
        return SweepReserves(None, None, None, None)  # UNKNOWN, not empty
    # Only a broker that ACTUALLY exposes ``list_open_orders`` proves an empty
    # book: an adapter without the reader answers ``([], True)``, which is
    # "nothing to ask", not "nothing is open" -- so it never retires a clip.
    open_order_ids: set[str] | None = None
    if hasattr(broker, "list_open_orders"):
        open_order_ids = set()
        for order in orders:
            open_order_ids |= _order_identifiers(order)
    tracked_buys = _prune_filled_sweep_orders(
        tracked_buys,
        side="buy",
        position_qty=position_qty,
        now=now,
        open_order_ids=open_order_ids,
    )
    tracked_sells = _prune_filled_sweep_orders(
        tracked_sells,
        side="sell",
        position_qty=position_qty,
        now=now,
        open_order_ids=open_order_ids,
    )

    reserved_ids = _reserved_buy_order_ids(broker, reserved_buy_order_ids)
    # A treasury BUY whose id the CALLER already counted is reserved ONCE: the
    # reconcile loop below reads the venue book, so an SGOV buy the caller
    # reported in ``open_order_notional`` would otherwise be summed from both
    # sources ($400 -> $800) and the treasury would under-buy.
    #
    # Sub-task 0B-15: that ONE reservation is charged here, not dropped. A
    # LOCALLY tracked clip is skipped from ``buy_notional`` when the caller
    # counted it, and the venue loop below skips it again (its id is in
    # ``local_ids``: "already reserved from the adapter's own record"). Without
    # the line below the clip reached NEITHER number, ``buy_notional`` pinned to
    # 0.0 and ``pending_sgov_buy_notional`` collapsed to 0.0 -- so the SGOV CAP
    # looked free and the sweep bought a SECOND identical clip ($70,000 held +
    # $5,000 resting + $5,000 new == $85,000 against an $80,000 cap). Reporting
    # it in ``reserved_sgov_buy_notional`` keeps the CASH reserve counted once
    # while still charging the allocation cap.
    total_buys = 0.0
    reserved_sgov_buys = 0.0
    for order_id, entry in tracked_buys.items():
        tracked_notional = entry["notional"] or 0.0
        if {str(order_id).strip()} & reserved_ids:
            reserved_sgov_buys += tracked_notional
            continue
        total_buys += tracked_notional
    total_sells = 0.0
    # Shares an open sale already offers. A clip recorded by an OLDER adapter
    # carries no ``order_qty``, so the share count is UNKNOWN -- and an unknown
    # share count cannot be withheld from the position, so the whole reserve is
    # unprovable and the sweep HOLDS (never a notional-based guess).
    sell_qty = 0.0
    for entry in tracked_sells.values():
        order_qty = entry.get("order_qty")
        if order_qty is None or order_qty <= 0.0:
            return SweepReserves(None, None, None, None)
        total_sells += entry["notional"] or 0.0
        sell_qty += max(0.0, order_qty)

    venue_non_sgov_buys = 0.0
    uncounted_venue_non_sgov_buys = 0.0
    local_ids = set(tracked_buys) | set(tracked_sells)
    for order in orders:
        side = _side_key(_order_field(order, "side"))
        ids = _order_identifiers(order)
        if _symbol_key(_order_field(order, "symbol")) != key:
            if side != "buy":
                continue
            non_sgov_notional = _open_order_notional(order)
            if non_sgov_notional is None:
                # An unquantifiable open buy is an UNKNOWN cash commitment.
                return SweepReserves(None, None, None, None)
            venue_non_sgov_buys += non_sgov_notional
            if ids & reserved_ids:
                # The caller's ``open_order_notional`` already counts THIS
                # order, so counting it again would reserve it twice.
                continue
            uncounted_venue_non_sgov_buys += non_sgov_notional
            continue
        if side not in {"buy", "sell"}:
            continue
        if ids & local_ids:
            continue  # already reserved from the adapter's own record
        if side == "buy" and ids & reserved_ids:
            # The caller's ``open_order_notional`` already counts THIS treasury
            # buy, so summing it again would reserve it twice (I1: count every
            # commitment exactly once). Its notional is reported SEPARATELY
            # because the SGOV allocation CAP must still be charged for it
            # (Sub-task 0A-9) -- the cap and the cash reserve are different
            # constraints over the same commitment.
            reserved_notional = _open_order_notional(order)
            if reserved_notional is None:
                return SweepReserves(None, None, None, None)  # unquantifiable
            reserved_sgov_buys += reserved_notional
            continue
        quantity = _order_share_quantity(order)
        limit_price = _finite(_order_field(order, "limit_price"))
        if quantity is None or limit_price is None or limit_price <= 0.0:
            return SweepReserves(None, None, None, None)  # unquantifiable order
        notional = quantity * limit_price
        if side == "buy":
            total_buys += notional
        else:
            total_sells += notional
            sell_qty += quantity
    return SweepReserves(
        buy_notional=total_buys,
        sell_notional=total_sells,
        sell_qty=sell_qty,
        venue_non_sgov_buy_notional=venue_non_sgov_buys,
        uncounted_venue_non_sgov_buy_notional=uncounted_venue_non_sgov_buys,
        reserved_sgov_buy_notional=reserved_sgov_buys,
    )


def _pending_sweep_buy_notional(
    broker: object,
    symbol: str,
    *,
    position_qty: float | None = None,
    reserved_buy_order_ids: Iterable[str] | None = None,
    now: datetime | None = None,
) -> float | None:
    """Cash already committed by an UNFILLED sweep BUY, else ``0.0``.

    ``None`` means a PRESENT source is unreadable: an unknown cash commitment
    must hold the sweep (fail closed), never be assumed to be zero. ``now``
    enables retiring an expired prior-session DAY clip (see
    ``_prune_filled_sweep_orders``); without it nothing is retired.
    """
    return _pending_sweep_reserves(
        broker,
        symbol,
        position_qty=position_qty,
        reserved_buy_order_ids=reserved_buy_order_ids,
        now=now,
    ).buy_notional


def _pending_sweep_sell_notional(
    broker: object,
    symbol: str,
    *,
    position_qty: float | None = None,
    reserved_buy_order_ids: Iterable[str] | None = None,
    now: datetime | None = None,
) -> float | None:
    """Market value already offered by an UNFILLED sweep SELL, else ``0.0``.

    ``None`` is an unprovable commitment and must hold the sweep.
    """
    return _pending_sweep_reserves(
        broker,
        symbol,
        position_qty=position_qty,
        reserved_buy_order_ids=reserved_buy_order_ids,
        now=now,
    ).sell_notional


def _pending_sweep_sell_quantity(
    broker: object,
    symbol: str,
    *,
    position_qty: float | None = None,
    reserved_buy_order_ids: Iterable[str] | None = None,
    now: datetime | None = None,
) -> float | None:
    """SHARES an unfilled sweep SELL already offers, else ``None``.

    Shares (not the old limit notional) are what an open sale withholds from the
    position: a 100-share sell at a $90 limit still offers 100 shares of a
    $10,000 holding, even though its notional is only $9,000.

    ``None`` means the share count cannot be proven (an older registry, or an
    open order with no usable ``qty``): the reservation is then UNKNOWN and the
    sweep holds with ``open_order_reserve_unavailable`` -- a notional-only guess
    is never substituted for the share count.
    """
    return _pending_sweep_reserves(
        broker,
        symbol,
        position_qty=position_qty,
        reserved_buy_order_ids=reserved_buy_order_ids,
        now=now,
    ).sell_qty


def _reserve_position_for_open_sells(
    position_value: float,
    *,
    position_qty: float | None,
    pending_sell_qty: float | None,
    reference_price: float | None = None,
) -> float | None:
    """Market value the planner may still OFFER after open SELLs are reserved.

    An open SELL offers SHARES, so the reservation is measured in shares at the
    current mark. Without a PROVEN share count for BOTH the sale and the held
    position the remaining offerable value is UNKNOWN (``None``) and the sweep
    holds: a notional-only guess once let pass 2 re-offer shares the venue was
    already selling (a 100-share sell at a $90 limit reserved only $9,000 of a
    $10,000 holding, leaving 10 shares looking free). An open sell whose shares
    cover the whole position leaves ZERO offerable value, however high the mark
    moves.

    The legacy notional-subtraction fallback is deliberately GONE: when the
    share count cannot be proven, under-reserving is not an option, so the
    answer is ``None`` (fail closed) rather than ``position_value - notional``.
    """
    sell_qty = _finite(pending_sell_qty)
    if sell_qty is None:
        return None
    if sell_qty <= 0.0:
        return position_value
    held = _finite(position_qty)
    if held is None or held <= 0.0:
        return None
    if sell_qty >= held - _POSITION_QTY_EPSILON:
        # The venue is already offering the WHOLE position: nothing is free to
        # sell again, however high the current mark is.
        return 0.0
    remaining_shares = max(0.0, held - sell_qty)
    remaining_value = position_value * (remaining_shares / held)
    mark = _finite(reference_price)
    if mark is not None and mark > 0.0:
        remaining_value = min(
            remaining_value, max(0.0, position_value - sell_qty * mark)
        )
    return max(0.0, remaining_value)


def _record_pending_sweep_order(
    broker: object,
    intent: SweepOrderIntent,
    *,
    position_value_at_submit: float | None = None,
    position_qty_at_submit: float | None = None,
    now: datetime | None = None,
) -> None:
    """Remember a submitted sweep order until its SHARE COUNT proves a fill.

    ``position_qty_at_submit`` and ``order_qty`` are the only fill evidence the
    adapter can check later (a bought clip proves itself when the held quantity
    rises by ``order_qty``). ``position_value_at_submit`` is recorded as audit
    context only: a mark move is not a fill.

    ``submitted_at`` records the submission's decision clock. Every sweep clip is
    a ``DAY`` order, so a later New York session that no longer lists it proves
    it expired at the close instead of filling (see
    ``_prune_filled_sweep_orders``).
    """
    attribute = (
        "_pending_sweep_buy_notional" if intent.side == "buy" else "_pending_sweep_sells"
    )
    tracked = getattr(broker, attribute, None)
    tracked_map = dict(tracked) if isinstance(tracked, dict) else {}
    tracked_map[str(intent.client_order_id)] = {
        "notional": round(float(intent.notional), 6),
        "position_value_at_submit": (
            None
            if position_value_at_submit is None
            else round(float(position_value_at_submit), 6)
        ),
        "position_qty_at_submit": (
            None
            if position_qty_at_submit is None
            else round(float(position_qty_at_submit), 6)
        ),
        "order_qty": int(intent.quantity),
        "submitted_at": now,
    }
    try:
        setattr(broker, attribute, tracked_map)
    except Exception:  # noqa: BLE001 -- immutable broker: no tracking possible
        pass


def _record_pending_sweep_buy(
    broker: object,
    intent: SweepOrderIntent,
    *,
    position_value_at_submit: float | None = None,
    position_qty_at_submit: float | None = None,
    now: datetime | None = None,
) -> None:
    """Remember a submitted sweep BUY until the position proves it filled."""
    if intent.side != "buy":
        return
    _record_pending_sweep_order(
        broker,
        intent,
        position_value_at_submit=position_value_at_submit,
        position_qty_at_submit=position_qty_at_submit,
        now=now,
    )


@dataclass(frozen=True)
class SweepExecution:
    """Outcome of one post-entry-pass sweep: the plan and any submitted order."""

    plan: SweepPlan
    intent: SweepOrderIntent | None = None
    submitted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan.to_dict(),
            "intent": self.intent.to_dict() if self.intent is not None else None,
            "submitted": self.submitted,
        }


def _submission_ambiguous(submit: Callable[..., object], broker: object) -> bool:
    """True when the submit path says its last order may be LIVE.

    ``Broker.submit_order_intent`` and ``PortfolioManager.submit_order_intent``
    CATCH the venue exception (a timeout AFTER the venue accepted the order) and
    return ``None`` instead of raising, so a falsy return alone cannot be read
    as "nothing was sent". Both record the ambiguity on themselves and expose it
    as ``_last_submit_ambiguous`` / ``last_submit_ambiguous()``; the submit
    callback is usually a BOUND METHOD, so its ``__self__`` is the object that
    holds the verdict when the caller handed us an unrelated ``broker``.
    """
    candidates = (broker, getattr(submit, "__self__", None))
    for candidate in candidates:
        if candidate is None:
            continue
        if bool(getattr(candidate, "_last_submit_ambiguous", False)):
            return True
        probe = getattr(candidate, "last_submit_ambiguous", None)
        if callable(probe):
            # An unreadable verdict fails CLOSED: not being able to say "clean
            # refusal" is not proof that nothing was sent.
            try:
                if bool(probe()):
                    return True
            except Exception:  # noqa: BLE001 -- unknown verdict is not a refusal
                return True
    return False


def execute_sweep_after_entries(
    *,
    broker: object,
    now: datetime,
    submit: Callable[[SweepOrderIntent], object],
    settled_cash: float | None = None,
    equity: float | None = None,
    positions: object | None = None,
    open_order_notional: float | None = 0.0,
    reserved_buy_order_ids: Iterable[str] | None = None,
    pending_fee_reserve: float = 0.0,
    market_open: bool | None = None,
    sgov_price: Any = _UNSET,
    sgov_bid: float | None = None,
    sgov_ask: float | None = None,
    sgov_quote_age_seconds: float | None = None,
    config: Any = config_module,
) -> SweepExecution:
    """Plan and (optionally) submit the settled-cash sweep AFTER the entry pass.

    This is the shared adapter for the dual-engine ``run_once`` pass and the
    legacy ``run`` pass. It performs the broker reads the pure planner needs and
    submits the LIMIT intent through ``submit`` -- the caller's submission
    callback (``PortfolioManager.submit_order_intent`` in the dual engine,
    ``Broker.submit_order_intent`` in the legacy engine). It is called exactly
    once per pass, after every strategy order, with ``open_order_notional``
    carrying the notional of risk-increasing orders submitted in that same pass.

    Fail-safe contract:

    * ``SWEEP_ENABLED`` false -> ``hold`` without touching the broker.
    * no provably SETTLED balance -- ``get_withdrawable_cash`` returns None and
      no ``AccountingLedger`` can prove it -- -> ``hold`` with
      ``settled_cash_unavailable``. Raw ``get_cash`` is never substituted (I2),
      because on a T+1 cash account it can include unsettled sale proceeds.
      When the broker exposes BOTH a withdrawable balance and a ledger, the
      SMALLER settled figure wins, and a present-but-unusable source fails
      closed (``settled_cash_unavailable``) rather than silently trusting the
      more optimistic one.
    * a caller-supplied ``settled_cash`` (e.g. raw broker cash) is EVIDENCE,
      not an override: ``get_withdrawable_cash()`` and the ledger are still
      queried, a present-but-unusable one holds with ``settled_cash_unavailable``
      and the resolved figure CAPS it (``min(supplied, resolved)``). A broker
      that exposes NEITHER ``get_withdrawable_cash`` NOR an
      ``AccountingLedger`` proves nothing, so a supplied balance is refused
      outright (``settled_cash_unavailable``) -- it could be raw cash holding
      unsettled T+1 proceeds (I2). Only a broker that DOES provide a settlement
      source which merely cannot resolve a figure falls back to the supplied
      balance, which the ledger then reduces by its unsettled proceeds.
    * a broker ledger accessor that RAISES (or returns an unreadable object)
      holds with ``settled_cash_unavailable`` BEFORE any cash is resolved --
      even when the caller supplied ``settled_cash`` explicitly. A broken
      ledger means settlement cannot be proven, not that nothing is unsettled.
    * unfilled sweep BUY commitments from earlier passes are reserved: the
      adapter adds its own submitted-but-unfilled notionals (plus the venue's
      open ``SGOV`` buys when ``list_open_orders()`` is available) to
      ``open_order_notional`` (I1/I4). Locally tracked buys are the UNION with
      the venue's open book and are retired ONLY when the held share QUANTITY
      proves the fill -- unrelated open order ids and price-only moves in
      ``market_value`` never drop them. A treasury BUY the CALLER already
      counted (its id is in ``reserved_buy_order_ids``) is skipped from the
      venue sum, so the same $400 clip is reserved once, not twice.
    * unfilled NON-treasury BUY commitments are reserved too: every open BUY in
      ``list_open_orders()`` for another symbol (placed by this engine, an
      earlier process, or outside the bot) commits cash. The effective reserve
      is ``caller_open_order_notional + uncounted_venue_non_sgov_buys +
      pending_sgov_buys``, where "uncounted" means the venue order's id is NOT
      in ``reserved_buy_order_ids`` (the ids the caller's own number already
      covers). Disjoint commitments are therefore SUMMED: a caller passing $400
      for a newly submitted buy plus a DIFFERENT $400 ``AAPL`` buy resting at
      the venue reserves $800, while the same order id reported twice is
      counted once ($400). Reserving only ``SGOV`` orders let the sweep spend
      cash an open ``AAPL`` buy had already committed; taking
      ``max(caller, venue)`` under-reserved exactly those two disjoint buys.
    * unfilled sweep SELL commitments withhold SHARES (``pending_sell_qty``)
      from what this rotation may offer, so a second pass holds with
      ``no_position`` instead of offering the same shares again. They never
      reduce ``sgov_position_value``: an unfilled sale is not cash and must not
      free allocation headroom for a new buy.
    * an open SELL whose SHARE count cannot be proven (a legacy registry entry,
      an order payload with no usable ``qty``) holds with
      ``open_order_reserve_unavailable``: the shares it offers are UNKNOWN, so
      neither the position nor the sale can be measured. A matching ``SGOV``
      row with NO explicit ``qty`` / ``quantity`` (only a dollar
      ``market_value``) is an UNPROVEN holding: it holds with
      ``position_value_unavailable`` before any rotation is sized, so an
      unproven row is never sold (the mark is not a share count to divide) and
      never treated as a proven quantity by the buy-side cap check.
    * an unreadable open-order source (a failed ``list_open_orders()``, e.g.
      ``Broker._last_open_orders_ok is False``) holds with
      ``open_order_reserve_unavailable`` -- a failed read is an UNKNOWN
      commitment, never an empty book.
    * the same sweep order is never submitted twice for one pass on the same
      broker: the guard is keyed on ``(symbol, caller pass clock)``, so a
      repeat call -- even one whose quote moved and would otherwise mint a
      different order -- holds with ``already_swept_this_pass`` (I4).
    * no fresh, timestamped ``get_quote`` book -> ``hold`` with
      ``missing_quote`` (last-trade-only or undated) or ``stale_quote`` (older
      than ``MAX_DATA_STALENESS_SECONDS``); a bare ``sgov_price`` is never
      wrapped in a synthetic spread (I5).
    * positions unreadable / a matching position unvaluable -> ``hold`` with
      ``position_value_unavailable`` (never assume zero, never exceed the cap).
      A position is marked at the LARGER of the broker's ``market_value`` and
      ``quantity x (current_price | quoted mid)``; ``avg_entry_price`` (a cost
      basis) is never used as a mark (75 shares bought at $50 and worth $100
      are $7,500, not $3,750), and the proven share count caps what a sale may
      offer (5 held shares at a $100 quote is at most 5 shares, never the 6 a
      stale $600 mark implies).
    * a submission exception is logged and reported as ``submitted=False``;
      treasury rotation never crashes an execution pass. A submission that
      RAISED, or whose adapter reports ``last_submit_ambiguous()`` because it
      swallowed a venue timeout, is AMBIGUOUS: the order may be live even
      though no id came back and ``list_open_orders()`` is still empty (a
      delayed venue book proves nothing), so the clip is reserved and deduped
      exactly like a confirmed submission. A CLEAN refusal (no ``submit``
      callback, or a falsy return with an empty open book and no ambiguity
      verdict) instead RELEASES the planner's BUY dedup signature, so a retry
      in the same pass is planned and dispatched instead of being answered with
      ``already_swept_this_pass``.
    * a broker-read quote that advances the decision clock PAST a session
      boundary (a pass that began 12:59:30 ET on an early-close day, priced off
      a book stamped 13:00:01 ET) holds with ``outside_market_hours``: the
      ``market_open=True`` captured at pass start is a snapshot, and it cannot
      authorize an order after the close.
    * a prior-session DAY clip that a readable open book no longer lists is
      retired instead of reserving today's cash; the planner applies the same
      session test to a stale ``market_open=True`` on an early-close day.

    The caller can supply ``settled_cash`` / ``positions`` / ``sgov_bid`` /
    ``sgov_ask`` explicitly when it already holds broker truth for this pass;
    otherwise the adapter reads them off ``broker``. Caller-supplied legs carry
    NO implicit age (F4): ``sgov_quote_age_seconds`` is passed through EXACTLY
    as given, so an omitted or explicit ``None`` / negative / over-budget age
    holds with ``stale_quote`` and submits nothing. It is never defaulted to
    ``0.0``; the broker-read path always carries its measured age.

    ``sgov_price`` follows the same "explicit means explicit" rule (I5): an
    OMITTED price is derived from the fresh book (its mid) so the broker-read
    path keeps working, while an explicit ``sgov_price=None`` is the caller
    stating there is no price and holds with ``missing_price`` -- it is never
    silently replaced by a mid the caller did not ask to trade.
    """
    # The caller's pass clock. Kept separately from the possibly-advanced
    # decision clock so the idempotency key below is stable across the few
    # seconds a broker stamp may lead this pass.
    pass_clock = now
    symbol = str(_cfg(config, "SWEEP_SYMBOL") or "SGOV").strip().upper()

    def hold(
        reason: str,
        *,
        as_of: datetime | None,
        settled_cash_value: float = 0.0,
    ) -> SweepExecution:
        """Build a hold plan (no order, nothing submitted)."""
        return SweepExecution(
            _hold_plan(
                reason, symbol=symbol, as_of=as_of, settled_cash=settled_cash_value
            )
        )

    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        return hold("invalid_timestamp", as_of=None)
    if not bool(_cfg(config, "SWEEP_ENABLED")):
        return hold("sweep_disabled", as_of=now)

    # The ledger (when the broker exposes one) proves which sale proceeds are
    # still UNSETTLED. It is resolved FIRST, before any cash:
    #
    # * an accessor that raises (or an unreadable ledger object) means
    #   settlement is unprovable, so hold with ``settled_cash_unavailable``
    #   even when the caller supplied ``settled_cash`` -- a supplied balance
    #   cannot be trusted without the ledger that says which part is settled.
    # * it is handed to the planner only for a caller-supplied balance that no
    #   present source could resolve: that number may be raw broker cash, so
    #   the plan must subtract the ledger's unsettled proceeds from it (I2). A
    #   RESOLVED balance is already net of them, and subtracting twice would
    #   silently under-sweep.
    broker_ledger, ledger_ok = _resolve_broker_accounting_ledger(broker)
    if not ledger_ok:
        return hold("settled_cash_unavailable", as_of=now)

    # A supplied balance is EVIDENCE, not an override: the broker's withdrawable
    # balance and the ledger's settled figure are STILL queried (I2). A present
    # source that fails holds -- even when ``settled_cash`` was supplied -- and
    # a source that proves LESS settled cash caps what may be swept.
    ledger: object | None = None
    resolved_cash, settlement_ok = _resolve_settled_cash_evidence(
        broker, now=now, ledger=broker_ledger
    )
    if not settlement_ok:
        return hold("settled_cash_unavailable", as_of=now)
    if settled_cash is None:
        if resolved_cash is None:
            return hold("settled_cash_unavailable", as_of=now)
        cash = resolved_cash
    else:
        supplied_cash = _finite(settled_cash)
        if resolved_cash is None and broker_ledger is None:
            # The broker exposes NEITHER ``get_withdrawable_cash`` NOR an
            # ``AccountingLedger``: nothing proves how much of a supplied
            # balance is SETTLED, and raw broker cash can include unsettled T+1
            # proceeds (I2). A caller-supplied number is never trusted alone.
            return hold("settled_cash_unavailable", as_of=now)
        if resolved_cash is None:
            # A settlement source EXISTS but could not resolve a figure (a
            # ledger that only reports unsettled proceeds). The caller's
            # balance stands -- and the planner subtracts the ledger's
            # unsettled proceeds from it (I2), because it may be RAW cash.
            cash = settled_cash
            ledger = broker_ledger
        elif supplied_cash is None:
            # Leave the supplied value for the planner to refuse
            # (negative -> ``negative_cash``, non-finite -> ``invalid_cash``).
            cash = settled_cash
        else:
            # min(supplied, resolved): the SMALLER already-settled figure wins.
            # A resolved number is net of unsettled proceeds, so the ledger is
            # NOT handed to the planner for a second subtraction (I2).
            cash = min(supplied_cash, float(resolved_cash))
    cash_for_hold = _finite(cash)
    cash_for_hold = 0.0 if cash_for_hold is None else cash_for_hold

    # -- quote (I5): fresh timestamped bid/ask, never a last trade ----------
    quote_age_seconds: float | None
    price_omitted = sgov_price is _UNSET
    if sgov_bid is None and sgov_ask is None:
        max_age_seconds = float(_cfg(config, "MAX_DATA_STALENESS_SECONDS"))
        bid, ask, age, reason, quote_as_of = _resolve_broker_sgov_quote(
            broker, symbol, now=now, max_age_seconds=max_age_seconds
        )
        if reason is not None:
            return hold(
                reason,
                as_of=now,
                settled_cash_value=cash_for_hold,
            )
        # A broker-read stamp that legitimately leads the pass clock (the
        # broker read the book after this pass began) becomes the decision
        # clock, so the plan and the order are stamped with the quote's time
        # instead of a future-dated book being refused.
        now = quote_as_of
        if now > pass_clock and not is_equity_market_open(now):
            # The quote advanced the decision clock PAST a session boundary: a
            # pass that began 12:59:30 ET on an early-close day whose book was
            # stamped 13:00:01 ET is now AFTER the 13:00 ET close. The
            # ``market_open=True`` captured at pass start is stale evidence, so
            # it cannot authorize an order priced off a post-close book.
            print(
                "[sweep] decision clock advanced past the session close "
                f"({pass_clock.isoformat()} -> {now.isoformat()}); holding"
            )
            market_open = False
        sgov_bid, sgov_ask = bid, ask
        quote_age_seconds = age
        if price_omitted:
            sgov_price = (float(bid) + float(ask)) / 2.0
    else:
        # 0A-5 / I3 + F4: caller-supplied legs carry NO implicit age. An omitted
        # or explicit ``None`` ``sgov_quote_age_seconds`` is UNKNOWN age, which
        # fails closed in the planner (``stale_quote``). Defaulting it to 0.0
        # made every forgotten argument look like the freshest possible book; a
        # negative or over-budget age is refused by the same freshness check.
        quote_age_seconds = sgov_quote_age_seconds
        if price_omitted and sgov_bid is not None and sgov_ask is not None:
            # A caller-supplied book may still omit the reference price: use the
            # book's mid. An EXPLICIT ``None`` stays ``None`` -> ``missing_price``.
            bid_value = _finite(sgov_bid)
            ask_value = _finite(sgov_ask)
            if bid_value is not None and ask_value is not None:
                sgov_price = (bid_value + ask_value) / 2.0
        elif price_omitted:
            sgov_price = None

    if positions is None:
        positions = _broker_positions(broker)
        if positions is None:
            return hold(
                "position_value_unavailable",
                as_of=now,
                settled_cash_value=cash_for_hold,
            )
    # The fresh quoted MID is the mark for a holding whose row has no usable
    # ``current_price``. ``avg_entry_price`` is NEVER a mark: a cost basis
    # halves the value of a position that has run up, which would let the sweep
    # buy straight past the hard allocation cap.
    book_bid = _finite(sgov_bid)
    book_ask = _finite(sgov_ask)
    quote_mid: float | None = None
    if (
        book_bid is not None
        and book_ask is not None
        and book_bid > 0.0
        and book_ask >= book_bid
    ):
        quote_mid = (book_bid + book_ask) / 2.0
    position_value = _treasury_position_value(positions, symbol, quote_mid=quote_mid)
    if position_value is None:
        return hold(
            "position_value_unavailable",
            as_of=now,
            settled_cash_value=cash_for_hold,
        )
    # The observed mark, held for the audit trail only: a later pass must judge
    # a fill on the SHARE COUNT, never on this number moving.
    observed_position_value = position_value
    current_position_qty = _treasury_position_quantity(positions, symbol)
    if current_position_qty is None:
        # A matching ``SGOV`` row exists but carries no explicit share count --
        # only a dollar ``market_value``. The holding is UNPROVEN: an unproven
        # row can be neither sold (a mark is not a share count) nor counted as
        # a proven quantity by the buy-side cap check.
        return hold(
            "position_value_unavailable",
            as_of=now,
            settled_cash_value=cash_for_hold,
        )

    # -- unfilled sweep orders from EARLIER passes (I1/I4) ------------------
    # A sweep BUY that has not filled still commits CASH (without the reserve,
    # two passes could each size against the full investable balance or the full
    # position cap and double-buy), and a sweep SELL that has not filled is
    # already offering SHARES (without the reserve, pass 2 would sell the same
    # shares again). Both are reserved as the UNION of the adapter's own records
    # and the venue's open book -- including NON-treasury open buys, whose cash
    # commitment is just as real. Only a proven share-count move retires a local
    # record: a price move is not a fill.
    reserves = _pending_sweep_reserves(
        broker,
        symbol,
        position_qty=current_position_qty,
        reserved_buy_order_ids=reserved_buy_order_ids,
        now=now,
    )
    if (
        reserves.buy_notional is None
        or reserves.sell_notional is None
        or reserves.sell_qty is None
        or reserves.venue_non_sgov_buy_notional is None
        or reserves.uncounted_venue_non_sgov_buy_notional is None
    ):
        return hold(
            "open_order_reserve_unavailable",
            as_of=now,
            settled_cash_value=cash_for_hold,
        )
    pending_buy_notional = reserves.buy_notional
    # Sub-task 0A-9: the SGOV CAP is charged by treasury commitments ONLY --
    # the sweep's own open SGOV buys (``buy_notional``) plus the SGOV buys the
    # caller already counted in ``open_order_notional`` (they must not be
    # reserved twice in CASH, but they are still SGOV allocation). Non-treasury
    # open buys reduce ``investable_cash`` only, never the SGOV cap.
    #
    # Sub-task 0B-13: this adapter has ALREADY inspected the venue's open
    # orders and decomposed SGOV from non-SGOV buys, so it always hands the
    # planner a CONCRETE float (>= 0.0), never ``None``. ``None`` now means "the
    # caller never decomposed the reserve" and makes the planner charge the
    # whole reserve to the cap conservatively; that verdict would be correct but
    # needlessly tight where the decomposition is known -- and ``0.0`` here is a
    # real, proven statement ("no SGOV commitment is resting"), not a guess.
    sgov_commitment = float(pending_buy_notional) + float(
        getattr(reserves, "reserved_sgov_buy_notional", 0.0) or 0.0
    )
    pending_sgov_cap_notional = sgov_commitment
    # An open SELL withholds SHARES only. ``position_value`` stays the FULL
    # unreduced mark so an unfilled sale can NEVER free allocation headroom for
    # a new buy; the planner withholds those shares from what it may sell.
    pending_sell_qty = 0
    if reserves.sell_qty > 0.0:
        # The held share count is PROVEN at this point (an unknown count held
        # above, before any rotation was sized).
        pending_sell_qty = int(math.ceil(reserves.sell_qty - 1e-9))
    if open_order_notional is None:
        # The caller already reported an unquantifiable reserve; keep the
        # planner's ``invalid_open_order_reserve`` verdict.
        effective_open_order_notional: float | None = None
    else:
        caller_reserve = _finite(open_order_notional)
        # DISJOINT commitments SUM. ``caller_reserve`` counts the orders whose
        # ids the caller named (``reserved_buy_order_ids``); every other venue
        # buy is uncounted cash. ``max`` under-reserved when they were different
        # orders ($400 caller + $400 venue = $400 instead of $800).
        uncounted_venue = (
            0.0
            if reserves.uncounted_venue_non_sgov_buy_notional is None
            else reserves.uncounted_venue_non_sgov_buy_notional
        )
        effective_open_order_notional = (
            None
            if caller_reserve is None
            else caller_reserve + uncounted_venue + pending_buy_notional
        )

    # The PROVEN held share count caps what this rotation may sell: a stale
    # ``market_value`` can imply more shares than the account owns.
    sgov_position_qty: int | None = None
    if current_position_qty is not None and current_position_qty >= 0.0:
        sgov_position_qty = int(math.floor(current_position_qty + 1e-9))

    plan = plan_sweep(
        settled_cash=cash,
        open_order_notional=effective_open_order_notional,
        pending_fee_reserve=pending_fee_reserve,
        sgov_position_value=position_value,
        sgov_position_qty=sgov_position_qty,
        pending_sell_qty=pending_sell_qty,
        equity=equity,
        market_open=market_open,
        now=now,
        sgov_price=sgov_price,
        sgov_bid=sgov_bid,
        sgov_ask=sgov_ask,
        quote_age_seconds=quote_age_seconds,
        accounting_ledger=ledger,
        # Sub-task 0A-9: only the SGOV pending buys may consume the SGOV cap;
        # ``effective_open_order_notional`` above also carries non-treasury
        # (``AAPL``/``MSFT``) buys, which commit CASH but no treasury headroom.
        pending_sgov_buy_notional=pending_sgov_cap_notional,
        config=config,
    )
    # I4: the same sweep order is never submitted twice for ONE pass on the
    # same broker. The guard is keyed on ``(symbol, pass clock)`` -- the
    # caller's pass-start ``now``, BEFORE any quote-lead adjustment -- so a
    # broker that re-stamps its quote a second later (a different deterministic
    # client order id, possibly a different size) still holds.
    seen = getattr(broker, "_submitted_sweep_client_ids", None)
    pass_key = f"{symbol}|pass|{pass_clock.isoformat()}"

    def already_swept() -> SweepExecution:
        print(
            f"[sweep] {symbol} already swept this pass; holding instead of "
            "duplicating the order"
        )
        return SweepExecution(
            _hold_plan(
                "already_swept_this_pass",
                symbol=symbol,
                as_of=now,
                settled_cash=plan.settled_cash,
                operating_buffer=plan.operating_buffer,
                order_reserve=plan.order_reserve,
                unsettled_proceeds=plan.unsettled_proceeds,
            )
        )

    if seen is not None and pass_key in seen:
        return already_swept()
    if not plan.is_order:
        return SweepExecution(plan)

    intent = build_sweep_order_intent(plan)
    if not callable(submit):
        # No order reached the venue: release the BUY rotation so a retry in
        # the SAME pass can still sweep instead of holding forever.
        _forget_planned_buy(plan)
        print(f"[sweep] {intent.side} {intent.symbol} built but no submit callback")
        return SweepExecution(plan=plan, intent=intent, submitted=False)

    if seen is not None and intent.client_order_id in seen:
        return already_swept()

    submitted = False
    # A submission that raised, or that returned ``False`` while the venue's
    # open book shows the order, is AMBIGUOUS: the order may be live even
    # though we did not get a clean acknowledgement. It must be reserved and
    # deduped exactly like a confirmed submission -- treating it as a refusal
    # would buy SGOV twice on the same cash in one pass.
    ambiguous = False
    try:
        submitted = bool(submit(intent))
    except Exception as exc:  # noqa: BLE001 -- treasury must never kill a pass
        ambiguous = True
        print(f"[sweep] submission of {intent.side} {intent.symbol} failed: {exc}")
    if not submitted and not ambiguous and _submission_ambiguous(submit, broker):
        # The submit path SWALLOWED a venue error (timeout) and returned no id.
        # That is not a refusal: the order may be live at the venue while the
        # book we can read is still empty (a delayed venue book proves nothing),
        # so the clip is reserved and deduped like a confirmed submission.
        ambiguous = True
        print(
            f"[sweep] {intent.side} {intent.symbol} submission reported no id but "
            "may be live (broker reported an ambiguous submit); reserving it"
        )
    if not submitted and not ambiguous:
        # A CLEAN refusal (``False`` without raising) is only confirmed when the
        # venue's open book can be read and does not contain our order. An
        # unreadable book, or one holding this order, means it may be live.
        open_orders, open_ok = _read_open_orders(broker)
        if not open_ok or open_orders is None:
            ambiguous = True
        else:
            candidate_ids = {intent.client_order_id}
            last_order_id = getattr(broker, "last_order_id", None)
            if callable(last_order_id):
                try:
                    last_order_id = last_order_id()
                except Exception:  # noqa: BLE001 -- unknown id fails closed
                    last_order_id = None
            if last_order_id is not None:
                last_order_id_text = str(last_order_id).strip()
                if last_order_id_text:
                    candidate_ids.add(last_order_id_text)
            for order in open_orders:
                if _order_identifiers(order) & candidate_ids:
                    ambiguous = True
                    break
    if submitted or ambiguous:
        if seen is None:
            seen = set()
            try:
                setattr(broker, "_submitted_sweep_client_ids", seen)
            except Exception:  # noqa: BLE001 -- immutable broker: no tracking
                seen = None
        if seen is not None:
            try:
                seen.add(intent.client_order_id)
                seen.add(pass_key)
            except Exception:  # noqa: BLE001 -- read-only container: no tracking
                seen = None
        _record_pending_sweep_order(
            broker,
            intent,
            position_value_at_submit=observed_position_value,
            position_qty_at_submit=current_position_qty,
            now=now,
        )
        if submitted:
            print(
                f"[sweep] {intent.side} {intent.quantity} {intent.symbol} "
                f"@ {intent.limit_price:.4f} limit (notional={intent.notional:.2f}, "
                f"reasons={','.join(intent.reasons)})"
            )
        else:
            print(
                f"[sweep] {intent.side} {intent.quantity} {intent.symbol} "
                f"@ {intent.limit_price:.4f} limit was NOT confirmed "
                "(outcome ambiguous; reserving it in case it is live)"
            )
    else:
        # A CONFIRMED local refusal: nothing was sent, so the planner's BUY
        # signature must not block the next attempt this pass.
        _forget_planned_buy(plan)
        print(
            f"[sweep] {intent.side} {intent.quantity} {intent.symbol} was NOT "
            "submitted (caller refused the order)"
        )
    return SweepExecution(plan=plan, intent=intent, submitted=submitted)


# ---------------------------------------------------------------------------
# Carry ledger: carry is reported on its own line, never as trading alpha
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CarryRow:
    """One carry cash-flow row (dividend, cash interest or realized SGOV PnL)."""

    as_of: date
    symbol: str
    kind: Literal["dividend", "interest", "realized"]
    qty: float | None = None
    price: float | None = None
    dividends: float = 0.0
    interest: float = 0.0
    realized_carry: float = 0.0
    source: Literal["sgov_sweep"] = "sgov_sweep"

    def __post_init__(self) -> None:
        if self.kind not in {"dividend", "interest", "realized"}:
            raise ValueError(f"unknown carry kind: {self.kind!r}.")
        for name, value in (
            ("dividends", self.dividends),
            ("interest", self.interest),
            ("realized_carry", self.realized_carry),
        ):
            number = _finite(value)
            if number is None:
                raise ValueError(f"{name} must be finite, got {value!r}.")
        if self.qty is not None and (_finite(self.qty) is None or self.qty < 0.0):
            raise ValueError("qty must be a finite non-negative number.")
        if self.price is not None and (_finite(self.price) is None or self.price <= 0.0):
            raise ValueError("price must be a finite positive number.")

    def to_dict(self) -> dict[str, Any]:
        """Spec-shaped row (``date/symbol/qty/price/dividends/realized_carry/...``)."""
        return {
            "date": self.as_of.isoformat(),
            "symbol": self.symbol,
            "kind": self.kind,
            "qty": self.qty,
            "price": self.price,
            "dividends": round(float(self.dividends), 10),
            "interest": round(float(self.interest), 10),
            "realized_carry": round(float(self.realized_carry), 10),
            "source": self.source,
        }


@dataclass
class CarryLedger:
    """Accumulating carry-only ledger (dividends + interest + SGOV realized PnL).

    ``carry_pnl`` here is NEVER trading PnL: :func:`compute_carry_vs_trading_pnl`
    subtracts it from the total to produce the alpha-only figure.
    """

    symbol: str = "SGOV"
    rows: list[CarryRow] = field(default_factory=list)

    def _canonical(self, symbol: str | None) -> str:
        return str(symbol or self.symbol).strip().upper()

    def record_dividend(
        self, *, as_of: date, amount: float, symbol: str | None = None, qty: float | None = None
    ) -> CarryRow:
        row = CarryRow(
            as_of=as_of,
            symbol=self._canonical(symbol),
            kind="dividend",
            qty=qty,
            dividends=float(amount),
        )
        self.rows.append(row)
        return row

    def record_interest(
        self, *, as_of: date, amount: float, symbol: str | None = "CASH"
    ) -> CarryRow:
        row = CarryRow(
            as_of=as_of,
            symbol=self._canonical(symbol),
            kind="interest",
            interest=float(amount),
        )
        self.rows.append(row)
        return row

    def record_realized(
        self,
        *,
        as_of: date,
        qty: float,
        price: float,
        realized: float,
        symbol: str | None = None,
    ) -> CarryRow:
        row = CarryRow(
            as_of=as_of,
            symbol=self._canonical(symbol),
            kind="realized",
            qty=float(qty),
            price=float(price),
            realized_carry=float(realized),
        )
        self.rows.append(row)
        return row

    @property
    def dividends(self) -> float:
        return round(sum(row.dividends for row in self.rows), 10)

    @property
    def interest(self) -> float:
        return round(sum(row.interest for row in self.rows), 10)

    @property
    def realized_carry(self) -> float:
        return round(sum(row.realized_carry for row in self.rows), 10)

    @property
    def carry_pnl(self) -> float:
        return round(self.dividends + self.interest + self.realized_carry, 10)

    def to_dict(self) -> list[dict[str, Any]]:
        return [row.to_dict() for row in self.rows]


@dataclass(frozen=True)
class CarryPnlSplit:
    """Total PnL split into carry (rate income) and trading (alpha) components."""

    total_pnl: float
    carry_pnl: float
    trading_pnl: float

    def to_dict(self) -> dict[str, float]:
        return {
            "total_pnl": self.total_pnl,
            "carry_pnl": self.carry_pnl,
            "trading_pnl": self.trading_pnl,
        }


def compute_carry_vs_trading_pnl(
    *,
    total_pnl: float,
    carry_pnl: float | None = None,
    dividends: float = 0.0,
    interest: float = 0.0,
    realized_carry: float = 0.0,
    ledger: CarryLedger | None = None,
) -> CarryPnlSplit:
    """Split ``total_pnl`` into ``trading_pnl = total_pnl - carry_pnl`` (I3).

    ``carry_pnl`` may be supplied directly (e.g. from the accounting ledger), or
    derived from ``ledger`` / the explicit ``dividends + interest +
    realized_carry`` inputs. The identity is enforced: a caller can never report
    carry as alpha without the arithmetic exposing it.
    """
    total = _finite(total_pnl)
    if total is None:
        raise ValueError(f"total_pnl must be finite, got {total_pnl!r}.")

    if carry_pnl is not None:
        carry = _finite(carry_pnl)
        if carry is None:
            raise ValueError(f"carry_pnl must be finite, got {carry_pnl!r}.")
    elif ledger is not None:
        carry = ledger.carry_pnl
    else:
        parts = [_finite(dividends), _finite(interest), _finite(realized_carry)]
        if any(part is None for part in parts):
            raise ValueError("dividends/interest/realized_carry must all be finite.")
        carry = round(float(dividends) + float(interest) + float(realized_carry), 10)

    trading = round(total - carry, 10)
    return CarryPnlSplit(total_pnl=total, carry_pnl=carry, trading_pnl=trading)
