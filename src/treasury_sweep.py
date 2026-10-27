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
I6  Every sweep order is ``order_style="limit"`` priced at/near the current
    quote using the shared ``SPEC-W2-04`` cost model in ``src/edge.py``. No
    market order can be produced for treasury rotation.

Exchange calendar
-----------------
Market hours are evaluated on the ``XNYS`` (NYSE) calendar with
``zoneinfo.ZoneInfo("America/New_York")`` -- never naive local time -- so the
DST transitions are handled by the timezone database and the 09:30-16:00 window
(13:00 on scheduled early closes) is always New York wall time. The calendar is
implemented locally (no third-party dependency) and covers the standard NYSE
holidays (New Year, MLK, Presidents, Good Friday, Memorial, Juneteenth,
Independence, Labor, Thanksgiving, Christmas). Ad-hoc full-day closures (e.g.
national days of mourning) are not modelled; that is fail-safe here because the
only order this module can emit is a LIMIT order, which simply will not fill on
a closed exchange. Callers should still prefer the broker's own authoritative
clock (``market_open=...``) when it is available.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from typing import Any, Callable, Literal

from zoneinfo import ZoneInfo

import config as config_module
from src.edge import SymbolCostModel, evaluate_net_edge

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
    for candidate in (date(year, 7, 3), date(year, 12, 24)):
        if candidate.weekday() < 5 and candidate not in holidays:
            days.add(candidate)
    return frozenset(days)


def is_trading_day(day: date) -> bool:
    """True when ``day`` is a regular XNYS session day (holidays excluded)."""
    if not isinstance(day, date) or isinstance(day, datetime):
        raise TypeError("day must be a datetime.date (not a datetime).")
    if day.weekday() >= 5:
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
    reference_price: float | None = None
    all_in_cost_bps: float | None = None
    unsettled_proceeds: float = 0.0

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
    Future stamps (clock skew) are 0s old, never negative.
    """
    age = _finite(quote_age_seconds)
    if quote_age_seconds is not None and age is None:
        return None
    if quote_timestamp is not None:
        stamp = _aware_utc(quote_timestamp)
        if stamp is None:
            return None
        stamp_age = max(0.0, (now - stamp).total_seconds())
        age = stamp_age if age is None else max(age, stamp_age)
    return age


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
    if age is None:
        return "stale_quote"
    limit = _finite(max_age_seconds)
    if limit is None or age > limit:
        return "stale_quote"
    return None


def plan_sweep(
    *,
    settled_cash: float,
    open_order_notional: float = 0.0,
    pending_fee_reserve: float = 0.0,
    sgov_position_value: float = 0.0,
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
        ``equity * SWEEP_MAX_ALLOCATION_PCT``).
    equity:
        Current account equity; drives the percentage buffer and the position
        cap. Non-positive equity can never authorize a sweep.
    market_open:
        The broker's authoritative clock. ``False`` holds immediately; ``None``
        falls back to the local XNYS calendar (fail closed on holidays/weekends/
        outside 09:30-16:00 New York).
    now:
        Decision timestamp (timezone-aware). Defaults to ``utcnow``; naive input
        is refused (never guessed).
    sgov_price / sgov_bid / sgov_ask:
        Quote. ``sgov_price`` is the reference (mid) used for sizing and MUST sit
        inside the quoted book. The book itself is REQUIRED -- ``sgov_bid`` and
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
    if market_open is False or (market_open is None and not is_equity_market_open(as_of)):
        return _hold_plan(
            "outside_market_hours",
            symbol=symbol,
            as_of=as_of,
            settled_cash=cash_value,
            operating_buffer=operating_buffer,
            order_reserve=order_reserve,
        )

    # -- unsettled proceeds (I2): never spendable ---------------------------
    ledger_unsettled = 0.0
    if accounting_ledger is not None:
        query = getattr(accounting_ledger, "unsettled_proceeds", None)
        if not callable(query):
            return _hold_plan(
                "unsettled_proceeds_unavailable",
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
                "unsettled_proceeds_unavailable",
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
                "unsettled_proceeds_unavailable",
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
    price_input = _finite(sgov_price)
    if sgov_price is not None and (price_input is None or price_input <= 0.0):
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

    costs = SymbolCostModel()
    # Passive limit for idle-cash buys; marketable (still LIMIT) for cash-raising
    # sells. Both calls return every cost component for audit.
    buy_breakdown = evaluate_net_edge(
        expected_return=0.0,
        horizon_days=1,
        reference_price=reference_price,
        bid=bid,
        ask=ask,
        atr_bps=None,
        urgency=0.0,
        symbol=symbol,
        costs=costs,
    )
    sell_breakdown = evaluate_net_edge(
        expected_return=0.0,
        horizon_days=1,
        reference_price=reference_price,
        bid=bid,
        ask=ask,
        atr_bps=None,
        urgency=1.0,
        symbol=symbol,
        costs=costs,
    )
    buy_limit_price = _valid_limit_price(buy_breakdown.limit_price_buy)
    sell_limit_price = _valid_limit_price(sell_breakdown.limit_price_sell)
    if buy_limit_price is None or sell_limit_price is None:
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
    remaining_cap = max(0.0, max_sgov_value - position_value)
    buy_budget = min(max(0.0, investable_cash), remaining_cap)
    # Size at the HIGHER of reference and limit: the cash committed can never
    # exceed the budget even when the quote reference is near the bid.
    buy_sizing_price = max(reference_price, buy_limit_price)
    buy_quantity = int(math.floor((buy_budget + 1e-9) / buy_sizing_price))
    buy_notional = buy_quantity * reference_price
    buy_ok = buy_quantity >= 1 and buy_notional >= min_notional

    # I2: the sell trigger is a REAL cash shortage against buffer + reserves,
    # measured on settled cash. Unsettled proceeds make cash unspendable; they
    # do not create a shortage, so they never force a sale.
    obligation_gap = cash_value - operating_buffer - order_reserve
    shortfall = min(position_value, max(0.0, -obligation_gap))
    held_quantity = int(math.floor((position_value + 1e-9) / reference_price))
    sell_quantity = min(
        held_quantity, int(math.floor((shortfall + 1e-9) / reference_price))
    )
    sell_notional = sell_quantity * reference_price
    sell_ok = (
        shortfall >= min_notional
        and sell_quantity >= 1
        and sell_notional >= min_notional
    )

    if buy_ok:
        action: SweepAction = "buy"
        quantity = buy_quantity
        notional = buy_notional
        limit_price = buy_limit_price
        reasons = ("cash_above_buffer", "within_position_cap", *unsettled_reason)
    elif sell_ok:
        action = "sell"
        quantity = sell_quantity
        notional = sell_notional
        limit_price = sell_limit_price
        reasons = ("cash_short_below_buffer", "sell_to_restore_buffer", *unsettled_reason)
    else:
        if position_value > 0.0 and obligation_gap < 0.0 and shortfall < min_notional:
            # The cash shortage is real but too small to justify a round trip.
            hold_reason = "shortfall_below_min_notional"
        elif position_value <= 0.0 and obligation_gap < 0.0:
            hold_reason = "no_position"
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
            extra_reasons=unsettled_reason,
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
        all_in_cost_bps=buy_breakdown.all_in_cost_bps,
        unsettled_proceeds=round(float(unsettled_total), 6),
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


def _broker_accounting_ledger(broker: object) -> object | None:
    """The broker's ``AccountingLedger`` when it exposes one, else None."""
    ledger = getattr(broker, "accounting_ledger", None)
    if ledger is not None:
        return ledger
    reader = getattr(broker, "get_accounting_ledger", None)
    if not callable(reader):
        return None
    try:
        return reader()
    except Exception:  # noqa: BLE001 -- an unreadable ledger fails closed
        return None


def _resolve_settled_cash(broker: object, *, now: datetime) -> float | None:
    """Provably SETTLED cash from ``broker``, or ``None`` when unproven.

    Preference: ``get_withdrawable_cash()`` (the settled/withdrawable balance),
    then an ``AccountingLedger`` (``settled_cash(as_of=now)``) that proves
    settlement from the books. ``get_cash`` is deliberately NOT a fallback: on a
    T+1 cash account raw cash can include unsettled sale proceeds, which I2
    forbids sweeping. A broker that only exposes raw ``cash`` therefore yields
    ``None`` and the caller holds with ``settled_cash_unavailable``.
    """
    reader = getattr(broker, "get_withdrawable_cash", None)
    if callable(reader):
        try:
            settled = _finite(reader())
        except Exception:  # noqa: BLE001 -- unavailable cash must fail closed
            settled = None
        if settled is not None:
            return settled

    ledger = _broker_accounting_ledger(broker)
    if ledger is None:
        return None
    query = getattr(ledger, "settled_cash", None)
    if not callable(query):
        return None
    try:
        return _finite(query(as_of=now))
    except Exception:  # noqa: BLE001 -- an unverifiable balance fails closed
        return None


def _resolve_broker_sgov_quote(
    broker: object,
    symbol: str,
    *,
    now: datetime,
    max_age_seconds: float,
) -> tuple[float | None, float | None, float | None, str | None]:
    """Fresh timestamped ``(bid, ask, age_seconds, reason)`` for ``symbol``.

    ONLY a genuine ``get_quote`` payload is accepted. ``get_last_price`` is
    deliberately NOT a fallback: a last trade is undated (we cannot prove it is
    current) and has no bid/ask, so pricing a limit order off it is exactly the
    stale-price order I5 forbids. A last-trade-only or undated adapter therefore
    returns ``missing_quote``; an old quote returns ``stale_quote``; either way
    the caller holds and submits nothing.
    """
    reader = getattr(broker, "get_quote", None)
    if not callable(reader):
        return None, None, None, "missing_quote"
    try:
        payload = reader(symbol)
    except Exception:  # noqa: BLE001 -- a missing quote holds (I5)
        return None, None, None, "missing_quote"
    if payload is None:
        return None, None, None, "missing_quote"

    bid = _finite(_quote_field(payload, "bid", "bid_price"))
    ask = _finite(_quote_field(payload, "ask", "ask_price"))
    if (
        bid is None
        or ask is None
        or bid <= 0.0
        or ask <= 0.0
        or ask < bid
    ):
        return None, None, None, "missing_quote"

    age = _quote_age_seconds(
        quote_age_seconds=_finite(
            _quote_field(payload, "quote_age_seconds", "age_seconds")
        ),
        quote_timestamp=_quote_field(
            payload, "quote_timestamp", "timestamp", "quote_as_of", "ts", "as_of"
        ),
        now=now,
    )
    if age is None or age > max_age_seconds:
        return bid, ask, age, "stale_quote"
    return bid, ask, age, None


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


def _position_notional(position: object) -> float | None:
    """Absolute market value of one position, or ``None`` when unknowable.

    ``market_value`` is preferred (it is what the broker marked); otherwise a
    quantity x (current|entry) price fallback is used. A position we cannot
    value returns ``None`` so the planner HOLDS: assuming zero would let a sweep
    push treasury holdings through the hard allocation cap.
    """
    market_value = _finite(_position_field(position, "market_value"))
    quantity = _finite(_position_field(position, "qty"))
    if quantity is None:
        quantity = _finite(_position_field(position, "quantity"))
    # A non-zero quantity marked at exactly zero is an UNUSABLE mark (e.g. a
    # broker payload with no current price), not a free position. Fall through
    # to qty * price so the hard allocation cap still has a real number.
    if market_value is not None and not (
        market_value == 0.0 and quantity is not None and abs(quantity) > 0.0
    ):
        return abs(market_value)
    price: float | None = None
    for name in ("current_price", "avg_entry_price", "average_entry_price"):
        candidate = _finite(_position_field(position, name))
        if candidate is not None and candidate > 0.0:
            price = candidate
            break
    if quantity is None or price is None:
        return None
    return abs(quantity * price)


def _treasury_position_value(positions: object, symbol: str) -> float | None:
    """Market value of ``symbol`` inside ``positions`` (dict OR list payload).

    Returns ``0.0`` when the symbol is genuinely absent (a flat treasury), and
    ``None`` when a matching position cannot be valued -- the caller must then
    hold rather than assume zero.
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
        notional = _position_notional(position)
        if notional is None:
            return None
        total += notional
    return total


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


def execute_sweep_after_entries(
    *,
    broker: object,
    now: datetime,
    submit: Callable[[SweepOrderIntent], object],
    settled_cash: float | None = None,
    equity: float | None = None,
    positions: object | None = None,
    open_order_notional: float | None = 0.0,
    pending_fee_reserve: float = 0.0,
    market_open: bool | None = None,
    sgov_price: float | None = None,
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
    * no fresh, timestamped ``get_quote`` book -> ``hold`` with
      ``missing_quote`` (last-trade-only or undated) or ``stale_quote`` (older
      than ``MAX_DATA_STALENESS_SECONDS``); a bare ``sgov_price`` is never
      wrapped in a synthetic spread (I5).
    * positions unreadable / a matching position unvaluable -> ``hold`` with
      ``position_value_unavailable`` (never assume zero, never exceed the cap).
    * a submission exception is logged and reported as ``submitted=False``;
      treasury rotation never crashes an execution pass.

    The caller can supply ``settled_cash`` / ``positions`` / ``sgov_bid`` /
    ``sgov_ask`` explicitly when it already holds broker truth for this pass;
    otherwise the adapter reads them off ``broker``. When the book is supplied
    explicitly, ``sgov_quote_age_seconds`` defaults to 0.0 (this pass's book);
    the broker-read path always carries its measured age.
    """
    symbol = str(_cfg(config, "SWEEP_SYMBOL") or "SGOV").strip().upper()
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        return SweepExecution(
            _hold_plan("invalid_timestamp", symbol=symbol, as_of=None)
        )
    if not bool(_cfg(config, "SWEEP_ENABLED")):
        return SweepExecution(_hold_plan("sweep_disabled", symbol=symbol, as_of=now))

    if settled_cash is None:
        cash = _resolve_settled_cash(broker, now=now)
        if cash is None:
            return SweepExecution(
                _hold_plan("settled_cash_unavailable", symbol=symbol, as_of=now)
            )
    else:
        # The planner validates the value (negative -> negative_cash,
        # non-finite -> invalid_cash); never second-guess it here.
        cash = settled_cash
    cash_for_hold = _finite(cash)
    cash_for_hold = 0.0 if cash_for_hold is None else cash_for_hold

    # -- quote (I5): fresh timestamped bid/ask, never a last trade ----------
    quote_age_seconds: float | None = None
    if sgov_bid is None and sgov_ask is None:
        max_age_seconds = float(_cfg(config, "MAX_DATA_STALENESS_SECONDS"))
        bid, ask, age, reason = _resolve_broker_sgov_quote(
            broker, symbol, now=now, max_age_seconds=max_age_seconds
        )
        if reason is not None:
            return SweepExecution(
                _hold_plan(
                    reason,
                    symbol=symbol,
                    as_of=now,
                    settled_cash=cash_for_hold,
                )
            )
        sgov_bid, sgov_ask = bid, ask
        quote_age_seconds = age
    else:
        quote_age_seconds = (
            0.0 if sgov_quote_age_seconds is None else sgov_quote_age_seconds
        )

    if positions is None:
        positions = _broker_positions(broker)
        if positions is None:
            return SweepExecution(
                _hold_plan(
                    "position_value_unavailable",
                    symbol=symbol,
                    as_of=now,
                    settled_cash=cash_for_hold,
                )
            )
    position_value = _treasury_position_value(positions, symbol)
    if position_value is None:
        return SweepExecution(
            _hold_plan(
                "position_value_unavailable",
                symbol=symbol,
                as_of=now,
                settled_cash=cash_for_hold,
            )
        )

    plan = plan_sweep(
        settled_cash=cash,
        open_order_notional=open_order_notional,
        pending_fee_reserve=pending_fee_reserve,
        sgov_position_value=position_value,
        equity=equity,
        market_open=market_open,
        now=now,
        sgov_price=sgov_price,
        sgov_bid=sgov_bid,
        sgov_ask=sgov_ask,
        quote_age_seconds=quote_age_seconds,
        config=config,
    )
    if not plan.is_order:
        return SweepExecution(plan)

    intent = build_sweep_order_intent(plan)
    if not callable(submit):
        print(f"[sweep] {intent.side} {intent.symbol} built but no submit callback")
        return SweepExecution(plan=plan, intent=intent, submitted=False)
    submitted = False
    try:
        submitted = bool(submit(intent))
    except Exception as exc:  # noqa: BLE001 -- treasury must never kill a pass
        print(f"[sweep] submission of {intent.side} {intent.symbol} failed: {exc}")
    if submitted:
        print(
            f"[sweep] {intent.side} {intent.quantity} {intent.symbol} "
            f"@ {intent.limit_price:.4f} limit (notional={intent.notional:.2f}, "
            f"reasons={','.join(intent.reasons)})"
        )
    else:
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
