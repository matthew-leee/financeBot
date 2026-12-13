"""Pure, deterministic SGOV idle-cash treasury sweep (SPEC-W2-05).

Rebuilt from first principles (replacing 3,532 LOC of mutable shadow state):
  1. Pure planner: ``plan_sweep()`` has ZERO global mutable state and ZERO
     wall-clock ``datetime.now()`` calls when ``now`` is injected.
  2. Invariant I1 (settled cash only): buys use only proven settled cash minus
     operating buffer and open buy reservations; never exceeds SWEEP_MAX_ALLOCATION_PCT.
  3. Invariant I2 (no T+1 liquidation death spiral): unsettled equity sale proceeds
     are excluded from buyable cash AND NEVER trigger an SGOV sell (selling a T+1 ETF
     cannot cure a Day-T settled cash deficit).
  4. Single reservation source: open buy orders (including open SGOV buys) are counted
     once against both settled cash and the 80% SGOV allocation cap.
  5. Exact NYSE trading-day calendar (holidays, early closes, T+1 settlement_date).
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Callable, Iterable, Literal
from zoneinfo import ZoneInfo

import config
from src.edge import SymbolCostModel, shape_limit_prices_and_costs
from src.primitives import canonical_symbol, finite_or_none, quantize_equity_limit_price, to_utc

MARKET_TIMEZONE = ZoneInfo("America/New_York")
MARKET_OPEN_TIME = time(9, 30)
MARKET_CLOSE_TIME = time(16, 0)
EARLY_CLOSE_TIME = time(13, 0)

SweepAction = Literal["buy", "sell", "hold"]
_UNSET = object()


# ---------------------------------------------------------------------------
# Exact NYSE calendar & T+1 settlement dates
# ---------------------------------------------------------------------------


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm for Easter Sunday."""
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


def _observed(d: date) -> date:
    if d.weekday() == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (month == 12), (month % 12) + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def nyse_holidays(year: int) -> frozenset[date]:
    """Full-day NYSE market closures for ``year``."""
    holidays = {
        _observed(date(year, 1, 1)),               # New Year's Day
        _nth_weekday(year, 1, 0, 3),               # MLK Jr. Day
        _nth_weekday(year, 2, 0, 3),               # Presidents' Day
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),                 # Memorial Day
        _observed(date(year, 7, 4)),               # Independence Day
        _nth_weekday(year, 9, 0, 1),               # Labor Day
        _nth_weekday(year, 11, 3, 4),              # Thanksgiving
        _observed(date(year, 12, 25)),             # Christmas
    }
    if year >= 2022:
        holidays.add(_observed(date(year, 6, 19)))  # Juneteenth
    # Next year's Jan 1 observed on Dec 31 of this year if Jan 1 is Saturday.
    dec31_obs = _observed(date(year + 1, 1, 1))
    if dec31_obs.year == year:
        holidays.add(dec31_obs)
    return frozenset(holidays)


def nyse_early_closes(year: int) -> frozenset[date]:
    """NYSE 13:00 ET early-close sessions for ``year``."""
    holidays = nyse_holidays(year)
    early: set[date] = set()
    # Day after Thanksgiving (Friday)
    early.add(_nth_weekday(year, 11, 3, 4) + timedelta(days=1))
    # Day before Independence Day (July 3 if weekday & not holiday;
    # if July 4 is Saturday, July 3 is the observed holiday and July 2 is the early close).
    july4 = date(year, 7, 4)
    july3 = date(year, 7, 3)
    if july3.weekday() < 5 and july3 not in holidays:
        early.add(july3)
    elif july4.weekday() == 5:
        early.add(date(year, 7, 2))
    # Christmas Eve (Dec 24 if weekday & not holiday)
    dec24 = date(year, 12, 24)
    if dec24.weekday() < 5 and dec24 not in holidays:
        early.add(dec24)
    return frozenset(early)


def is_nyse_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in nyse_holidays(day.year)


def market_session(day: date) -> tuple[time, time] | None:
    """Return ``(open_et, close_et)`` for ``day``, or ``None`` if closed."""
    if not is_nyse_trading_day(day):
        return None
    close = EARLY_CLOSE_TIME if day in nyse_early_closes(day.year) else MARKET_CLOSE_TIME
    return (MARKET_OPEN_TIME, close)


def is_equity_market_open(now: datetime) -> bool:
    """True when ``now`` falls inside regular NYSE trading hours."""
    et = to_utc(now).astimezone(MARKET_TIMEZONE)
    sess = market_session(et.date())
    if sess is None:
        return False
    open_t, close_t = sess
    return open_t <= et.time() < close_t


def settlement_date(trade_date: date, *, lag: int | None = None) -> date:
    """Advance ``trade_date`` by ``lag`` NYSE trading days (default T+1)."""
    steps = int(getattr(config, "SETTLEMENT_DAYS", 1) if lag is None else lag)
    if steps < 0:
        raise ValueError(f"settlement lag must be >= 0, got {steps}")
    cur = trade_date
    remaining = steps
    while remaining > 0:
        cur += timedelta(days=1)
        if is_nyse_trading_day(cur):
            remaining -= 1
    return cur


def is_trading_day(day: date) -> bool:
    """Public alias for ``is_nyse_trading_day``."""
    return is_nyse_trading_day(day)


def next_trading_day(day: date) -> date:
    """Next NYSE trading day after ``day``."""
    return settlement_date(day, lag=1)


# ---------------------------------------------------------------------------
# Plan & Intent data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SweepPlan:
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
    reference_price: float | None = None
    buy_limit_price: float | None = None
    sell_limit_price: float | None = None
    half_spread_bps: float | None = None
    commission_bps_round_trip: float | None = None
    slippage_bps_round_trip: float | None = None
    safety_margin_bps: float | None = None
    all_in_cost_bps: float | None = None
    unsettled_proceeds: float = 0.0
    buy_signature: tuple[Any, ...] | None = None


@dataclass(frozen=True)
class SweepOrderIntent:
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


@dataclass(frozen=True)
class SweepExecution:
    plan: SweepPlan
    intent: SweepOrderIntent | None
    submitted: bool
    order_id: str | None = None
    ambiguous: bool = False


def build_sweep_order_intent(
    plan: SweepPlan,
    *,
    time_in_force: str = "day",
) -> SweepOrderIntent:
    """Convert an actionable ``SweepPlan`` into a ``SweepOrderIntent`` (fail-closed)."""
    if plan.action == "hold" or plan.quantity <= 0 or plan.limit_price is None:
        raise ValueError(
            f"Cannot build SweepOrderIntent for non-actionable plan: action={plan.action!r}, qty={plan.quantity}"
        )
    tif = str(time_in_force or "").strip().lower()
    if tif != "day":
        raise ValueError(f"Sweep orders require day time_in_force, got {time_in_force!r}")
    as_of = plan.as_of or datetime.now(timezone.utc)
    cid = _deterministic_client_order_id(plan.symbol, plan.action, plan.quantity, as_of)
    return SweepOrderIntent(
        symbol=plan.symbol,
        side=plan.action,
        quantity=plan.quantity,
        order_style="limit",
        limit_price=float(plan.limit_price),
        notional=float(plan.notional),
        time_in_force=tif,
        source="sgov_sweep",
        client_order_id=cid,
        as_of=plan.as_of,
        reduce_only=(plan.action == "sell"),
        reference_price=plan.reference_price,
        all_in_cost_bps=plan.all_in_cost_bps,
        reasons=plan.reasons,
    )


def reset_sweep_idempotency_state() -> None:
    """No-op compatibility hook: planner is now 100% pure and stateless."""
    return None


def _cfg(cfg: Any, name: str, default: Any) -> Any:
    return getattr(cfg, name, default)


def _cfg_first(cfg: Any, names: tuple[str, ...], default: Any) -> Any:
    for name in names:
        if hasattr(cfg, name):
            return getattr(cfg, name)
    return default


def _deterministic_client_order_id(symbol: str, side: str, qty: int, now: datetime) -> str:
    bucket = to_utc(now).strftime("%Y%m%d%H%M")
    digest = hashlib.sha256(f"sgov_sweep:{symbol}:{side}:{qty}:{bucket}".encode()).hexdigest()[:16]
    return f"sweep-{symbol.lower()}-{side}-{bucket}-{digest}"


# ---------------------------------------------------------------------------
# Pure stateless sweep planner
# ---------------------------------------------------------------------------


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
    config: Any = config,
) -> SweepPlan:
    """Pure, deterministic SGOV idle-cash sweep planner (no global mutation, no wall clock)."""
    symbol = canonical_symbol(_cfg(config, "SWEEP_SYMBOL", "SGOV")) or "SGOV"
    as_of = to_utc(now) if now is not None else datetime.now(timezone.utc)

    def _hold(*reasons: str, **extra: Any) -> SweepPlan:
        return SweepPlan(
            action="hold",
            symbol=symbol,
            settled_cash=extra.get("settled_cash", 0.0),
            operating_buffer=extra.get("operating_buffer", 0.0),
            order_reserve=extra.get("order_reserve", 0.0),
            reasons=tuple(reasons),
            as_of=as_of,
            reference_price=extra.get("reference_price"),
            unsettled_proceeds=extra.get("unsettled_proceeds", 0.0),
        )

    if not bool(_cfg(config, "SWEEP_ENABLED", False)):
        return _hold("sweep_disabled")

    eq = finite_or_none(equity)
    sc = finite_or_none(settled_cash)
    oor = finite_or_none(open_order_notional)
    pfr = finite_or_none(pending_fee_reserve)
    pos_val = finite_or_none(sgov_position_value)
    unsettled = finite_or_none(unsettled_proceeds)
    pend_sgov_buy = finite_or_none(pending_sgov_buy_notional) or 0.0

    if eq is None or eq <= 0.0:
        return _hold("invalid_equity")
    if sc is None or sc < 0.0:
        return _hold("settled_cash_unavailable")
    if oor is None or oor < 0.0 or pfr is None or pfr < 0.0:
        return _hold("invalid_order_reserve")
    if pos_val is None or pos_val < 0.0:
        return _hold("invalid_sgov_position")
    if unsettled is None or unsettled < 0.0:
        return _hold("invalid_unsettled_proceeds")
    if pend_sgov_buy < 0.0:
        return _hold("invalid_pending_sgov_buy")

    # Market open check (deterministic from `as_of` if market_open not explicitly passed)
    is_open = bool(market_open) if market_open is not None else is_equity_market_open(as_of)
    if not is_open:
        return _hold("market_closed", settled_cash=sc, unsettled_proceeds=unsettled)

    # Opening / closing buffer check when using real session schedule
    if market_open is None:
        et = as_of.astimezone(MARKET_TIMEZONE)
        sess = market_session(et.date())
        if sess is not None:
            open_buf = int(_cfg(config, "SWEEP_MARKET_OPEN_BUFFER_MINUTES", 5))
            close_buf = int(_cfg(config, "SWEEP_MARKET_CLOSE_BUFFER_MINUTES", 5))
            open_dt = datetime.combine(et.date(), sess[0], tzinfo=MARKET_TIMEZONE) + timedelta(minutes=open_buf)
            close_dt = datetime.combine(et.date(), sess[1], tzinfo=MARKET_TIMEZONE) - timedelta(minutes=close_buf)
            if not (open_dt <= et <= close_dt):
                return _hold("outside_sweep_window", settled_cash=sc, unsettled_proceeds=unsettled)

    # Quote freshness & shape (fail closed on missing/crossed/stale quote; NEVER use wall clock!)
    bid = finite_or_none(sgov_bid)
    ask = finite_or_none(sgov_ask)
    ref = finite_or_none(sgov_price)
    if bid is None or ask is None or bid <= 0.0 or ask <= 0.0 or ask < bid:
        return _hold("missing_or_crossed_quote", settled_cash=sc, unsettled_proceeds=unsettled)

    age = finite_or_none(quote_age_seconds)
    if age is None and quote_timestamp is not None:
        age = (as_of - to_utc(quote_timestamp)).total_seconds()
    max_age = float(_cfg(config, "MAX_DATA_STALENESS_SECONDS", 900.0))
    if age is None or age < 0.0 or age > max_age:
        return _hold("stale_quote", settled_cash=sc, unsettled_proceeds=unsettled)

    shape = shape_limit_prices_and_costs(
        bid=bid,
        ask=ask,
        reference_price=ref if (ref is not None and ref > 0.0) else (bid + ask) / 2.0,
        atr_bps=None,
        symbol=symbol,
        costs=SymbolCostModel(),
        urgency=0.0,
    )
    if not shape.usable_quote or shape.mid is None or shape.mid <= 0.0:
        return _hold("unusable_quote", settled_cash=sc, unsettled_proceeds=unsettled)

    max_spread = float(_cfg(config, "MAX_SPREAD_BPS", 25.0))
    if shape.spread_bps > max_spread + 1e-9:
        return _hold("spread_too_wide", settled_cash=sc, unsettled_proceeds=unsettled)

    buffer_abs = float(
        _cfg_first(config, ("SWEEP_MIN_CASH_BUFFER_ABS", "SWEEP_CASH_BUFFER_USD"), 100.0)
    )
    buffer_pct = float(
        _cfg_first(config, ("SWEEP_MIN_CASH_BUFFER_PCT", "SWEEP_CASH_BUFFER_PCT"), 0.05)
    )
    operating_buffer = max(buffer_abs, eq * buffer_pct)
    min_order_usd = float(
        _cfg_first(config, ("SWEEP_MIN_NOTIONAL", "SWEEP_MIN_ORDER_USD"), 100.0)
    )
    max_alloc_pct = float(_cfg(config, "SWEEP_MAX_ALLOCATION_PCT", 0.80))

    total_reserve = oor + pfr
    # Settled cash available for NEW SGOV buys (excludes unsettled proceeds, buffer, open reserves).
    investable_cash = sc - operating_buffer - total_reserve

    # INV-13 (Invariant I2): Unsettled T+1 proceeds NEVER trigger an SGOV sell!
    # Selling SGOV (a T+1 equity ETF) only creates MORE T+1 unsettled proceeds and
    # cannot increase today's settled cash. Only a genuine TOTAL cash deficit
    # (settled + unsettled < operating_buffer + total_reserve) warrants raising cash.
    total_cash_for_obligations = sc + unsettled
    obligation_deficit = (operating_buffer + total_reserve) - total_cash_for_obligations

    if obligation_deficit >= min_order_usd and pos_val > 0.0:
        raw_sell = shape.marketable_limit_price_sell or shape.limit_price_sell or bid
        sell_price = quantize_equity_limit_price(raw_sell, "sell", symbol=symbol) if raw_sell and raw_sell > 0.0 else 0.0
        if sell_price <= 0.0:
            return _hold("invalid_sell_price", settled_cash=sc, operating_buffer=operating_buffer, order_reserve=total_reserve)
        held_qty = (
            int(sgov_position_qty)
            if sgov_position_qty is not None
            else int(math.floor(pos_val / sell_price))
        )
        available_sell_qty = max(0, held_qty - max(0, int(pending_sell_qty)))
        needed_qty = int(math.ceil(obligation_deficit / sell_price))
        qty = min(available_sell_qty, needed_qty)
        if qty > 0 and qty * sell_price >= min_order_usd:
            return SweepPlan(
                action="sell",
                symbol=symbol,
                notional=round(qty * sell_price, 6),
                quantity=qty,
                settled_cash=sc,
                operating_buffer=operating_buffer,
                order_reserve=total_reserve,
                reasons=("cash_short_below_buffer", "sell_to_restore_buffer"),
                as_of=as_of,
                limit_price=sell_price,
                order_style="limit",
                reference_price=shape.mid,
                buy_limit_price=shape.passive_limit_price_buy,
                sell_limit_price=sell_price,
                half_spread_bps=shape.half_spread_bps,
                commission_bps_round_trip=shape.commission_bps_round_trip,
                slippage_bps_round_trip=shape.slippage_bps_round_trip,
                safety_margin_bps=shape.safety_margin_bps,
                all_in_cost_bps=shape.all_in_cost_bps,
                unsettled_proceeds=unsettled,
            )

    # BUY path: only invest proven settled excess, capped by SWEEP_MAX_ALLOCATION_PCT
    # counting BOTH held SGOV AND pending SGOV buy notional!
    max_sgov_value = eq * max_alloc_pct
    committed_sgov = pos_val + pend_sgov_buy
    cap_headroom = max(0.0, max_sgov_value - committed_sgov)
    buy_budget = min(max(0.0, investable_cash), cap_headroom)
    # On ultra-tight T-bill ETF spreads (<= 3 bps, i.e. 1-3 cents on $100), cross the ask
    # with a marketable limit so idle cash immediately earns ~4.5% (~1.2 bps/day) instead of
    # sitting unfilled below the bid; always quantize to SEC Rule 612 $0.01 ticks!
    if shape.spread_bps <= 3.0 and ask > 0.0:
        raw_buy = ask
    else:
        raw_buy = shape.passive_limit_price_buy or shape.limit_price_buy or bid
    buy_price = quantize_equity_limit_price(raw_buy, "buy", symbol=symbol) if raw_buy and raw_buy > 0.0 else 0.0
    if buy_budget < min_order_usd or buy_price <= 0.0:
        reason = "sgov_cap_reached" if cap_headroom < min_order_usd else "below_min_order"
        return _hold(
            reason,
            settled_cash=sc,
            operating_buffer=operating_buffer,
            order_reserve=total_reserve,
            reference_price=shape.mid,
            unsettled_proceeds=unsettled,
        )

    sizing_price = max(buy_price, ask)
    qty = int(math.floor(buy_budget / sizing_price))
    notional = round(qty * buy_price, 6)
    if qty <= 0 or notional < min_order_usd:
        return _hold(
            "below_min_whole_share_order",
            settled_cash=sc,
            operating_buffer=operating_buffer,
            order_reserve=total_reserve,
            reference_price=shape.mid,
            unsettled_proceeds=unsettled,
        )

    return SweepPlan(
        action="buy",
        symbol=symbol,
        notional=notional,
        quantity=qty,
        settled_cash=sc,
        operating_buffer=operating_buffer,
        order_reserve=total_reserve,
        reasons=("sweep_idle_settled_cash",),
        as_of=as_of,
        limit_price=buy_price,
        order_style="limit",
        reference_price=shape.mid,
        buy_limit_price=buy_price,
        sell_limit_price=shape.marketable_limit_price_sell,
        half_spread_bps=shape.half_spread_bps,
        commission_bps_round_trip=shape.commission_bps_round_trip,
        slippage_bps_round_trip=shape.slippage_bps_round_trip,
        safety_margin_bps=shape.safety_margin_bps,
        all_in_cost_bps=shape.all_in_cost_bps,
        unsettled_proceeds=unsettled,
    )


_QUOTE_TS_ALIASES: tuple[str, ...] = (
    "timestamp",
    "quote_timestamp",
    "quote_as_of",
    "quote_ts",
    "as_of",
    "ts",
)
_QUOTE_AGE_ALIASES: tuple[str, ...] = ("quote_age_seconds", "age_seconds")


def _parse_strict_utc_ts(value: object) -> datetime | None:
    """Parse an aware UTC timestamp; naive datetimes and unparseable values fail closed."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _quote_attr(q: object, name: str) -> object:
    return q.get(name) if isinstance(q, dict) else getattr(q, name, None)


def _resolve_broker_sgov_quote(
    broker: object,
    symbol: str,
    *,
    now: datetime,
    max_age_seconds: float,
) -> tuple[float | None, float | None, float | None, str | None, datetime | None]:
    """Resolve SGOV quote + worst timestamp/age across all aliases (SPEC-W2-05 I5)."""
    as_of = to_utc(now)
    quote_fn = getattr(broker, "get_quote", None) or getattr(broker, "get_latest_quote", None)
    if not callable(quote_fn):
        return None, None, None, "missing_quote", None
    try:
        q = quote_fn(symbol)
    except Exception:
        return None, None, None, "missing_quote", None
    if q is None:
        return None, None, None, "missing_quote", None

    bid = finite_or_none(_quote_attr(q, "bid") if _quote_attr(q, "bid") is not None else _quote_attr(q, "bid_price"))
    ask = finite_or_none(_quote_attr(q, "ask") if _quote_attr(q, "ask") is not None else _quote_attr(q, "ask_price"))
    if bid is None or ask is None or bid <= 0.0 or ask <= 0.0:
        return bid, ask, None, "missing_quote", None
    if ask < bid:
        return bid, ask, None, "crossed_quote", None

    stamps: list[datetime] = []
    for name in _QUOTE_TS_ALIASES:
        raw_ts = _quote_attr(q, name)
        if raw_ts is None:
            continue
        parsed = _parse_strict_utc_ts(raw_ts)
        if parsed is None:
            return bid, ask, None, "stale_quote", None
        stamps.append(parsed)

    worst_ts: datetime | None = None
    ts_age: float | None = None
    if stamps:
        future = [s for s in stamps if s > as_of]
        worst_ts = max(future) if future else min(stamps)
        ts_age = (as_of - worst_ts).total_seconds()

    stated_ages: list[float] = []
    for name in _QUOTE_AGE_ALIASES:
        raw_age = _quote_attr(q, name)
        if raw_age is None:
            continue
        age_val = finite_or_none(raw_age)
        if age_val is None:
            return bid, ask, None, "stale_quote", worst_ts
        stated_ages.append(age_val)

    stated_age: float | None = None
    if stated_ages:
        negatives = [a for a in stated_ages if a < 0.0]
        stated_age = min(negatives) if negatives else max(stated_ages)

    candidates = [a for a in (ts_age, stated_age) if a is not None]
    if not candidates:
        return bid, ask, None, "stale_quote", worst_ts
    neg_cands = [a for a in candidates if a < 0.0]
    effective_age = min(neg_cands) if neg_cands else max(candidates)
    if effective_age < 0.0 or effective_age > float(max_age_seconds):
        return bid, ask, effective_age, "stale_quote", worst_ts
    return bid, ask, effective_age, None, worst_ts


def _open_order_reserves_from_broker(
    broker: object,
    *,
    sweep_symbol: str,
    reserved_ids: set[str],
) -> tuple[float, float, int] | None:
    """Read open venue orders once; return (extra_buy_notional, pending_sgov_buy_notional, pending_sgov_sell_qty).

    Returns ``None`` on any failed or incomplete open-order read so callers fail
    closed instead of treating an error as an empty open book (SPEC-W2-05 I1).
    """
    extra_buy = 0.0
    sgov_buy = 0.0
    sgov_sell_qty = 0
    lister = getattr(broker, "list_open_orders", None)
    if not callable(lister):
        return 0.0, 0.0, 0
    try:
        orders = lister()
    except Exception:
        return None
    if orders is None:
        return None
    ok_fn = getattr(broker, "last_open_orders_ok", None)
    if callable(ok_fn):
        if ok_fn() is not True:
            return None
    elif hasattr(broker, "_last_open_orders_ok") and getattr(broker, "_last_open_orders_ok") is not True:
        return None
    for order in orders:
        if isinstance(order, dict):
            sym = canonical_symbol(order.get("symbol", ""))
            side = str(order.get("side", "")).lower()
            qty = finite_or_none(order.get("qty")) or 0.0
            filled = finite_or_none(order.get("filled_qty")) or 0.0
            px = finite_or_none(order.get("limit_price")) or finite_or_none(order.get("price")) or 0.0
            oid = str(order.get("id", "") or "")
            cid = str(order.get("client_order_id", "") or "")
        else:
            sym = canonical_symbol(getattr(order, "symbol", ""))
            side = str(getattr(order, "side", "")).lower()
            qty = finite_or_none(getattr(order, "qty", 0.0)) or 0.0
            filled = finite_or_none(getattr(order, "filled_qty", 0.0)) or 0.0
            px = finite_or_none(getattr(order, "limit_price", None)) or 0.0
            oid = str(getattr(order, "id", "") or "")
            cid = str(getattr(order, "client_order_id", "") or "")
        rem = max(0.0, qty - filled)
        if rem <= 0.0:
            continue
        notional = rem * px if px > 0.0 else 0.0
        already_counted = bool((oid and oid in reserved_ids) or (cid and cid in reserved_ids))
        if side == "buy":
            if sym == sweep_symbol:
                sgov_buy += notional
            if not already_counted:
                extra_buy += notional
        elif side == "sell" and sym == sweep_symbol:
            sgov_sell_qty += int(math.ceil(rem))
    return extra_buy, sgov_buy, sgov_sell_qty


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
    config: Any = config,
) -> SweepExecution:
    """Resolve broker state, plan the SGOV sweep cleanly, and submit if actionable."""
    symbol = canonical_symbol(_cfg(config, "SWEEP_SYMBOL", "SGOV")) or "SGOV"
    as_of = to_utc(now)

    # Mandatory fill-truth ledger proof whenever broker exposes get_accounting_ledger()
    # (even when settled_cash is caller-supplied: SPEC-W2-05 I2 BROKEN REAL GETTER).
    unsettled_from_ledger = 0.0
    ledger_getter = getattr(broker, "get_accounting_ledger", None)
    if callable(ledger_getter):
        try:
            ledger = ledger_getter()
        except Exception:
            plan = SweepPlan(action="hold", symbol=symbol, reasons=("settled_cash_unavailable",), as_of=as_of)
            return SweepExecution(plan=plan, intent=None, submitted=False)
        if ledger is None:
            plan = SweepPlan(action="hold", symbol=symbol, reasons=("settled_cash_unavailable",), as_of=as_of)
            return SweepExecution(plan=plan, intent=None, submitted=False)
        unsettled_fn = getattr(ledger, "unsettled_proceeds", None)
        if callable(unsettled_fn):
            try:
                u_val = finite_or_none(unsettled_fn())
            except Exception:
                u_val = None
            if u_val is None or u_val < 0.0:
                plan = SweepPlan(action="hold", symbol=symbol, reasons=("settled_cash_unavailable",), as_of=as_of)
                return SweepExecution(plan=plan, intent=None, submitted=False)
            unsettled_from_ledger = u_val

    # Resolve equity & settled cash fail-closed
    eq = finite_or_none(equity)
    if eq is None and hasattr(broker, "get_equity"):
        try:
            eq = finite_or_none(broker.get_equity())  # type: ignore[attr-defined]
        except Exception:
            plan = SweepPlan(action="hold", symbol=symbol, reasons=("settled_cash_unavailable",), as_of=as_of)
            return SweepExecution(plan=plan, intent=None, submitted=False)

    sc = finite_or_none(settled_cash)
    withdrawable_getter = getattr(broker, "get_withdrawable_cash", None)
    if callable(withdrawable_getter):
        try:
            broker_sc = finite_or_none(withdrawable_getter())
        except Exception:
            plan = SweepPlan(action="hold", symbol=symbol, reasons=("settled_cash_unavailable",), as_of=as_of)
            return SweepExecution(plan=plan, intent=None, submitted=False)
        if broker_sc is None:
            plan = SweepPlan(action="hold", symbol=symbol, reasons=("settled_cash_unavailable",), as_of=as_of)
            return SweepExecution(plan=plan, intent=None, submitted=False)
        sc = broker_sc if sc is None else min(sc, broker_sc)

    # Resolve SGOV held position
    sgov_val = 0.0
    sgov_qty = 0
    if isinstance(positions, dict):
        pos_map = positions
    elif hasattr(broker, "get_all_positions"):
        try:
            pos_map = broker.get_all_positions()  # type: ignore[attr-defined]
        except Exception:
            plan = SweepPlan(action="hold", symbol=symbol, settled_cash=sc or 0.0, reasons=("positions_unavailable",), as_of=as_of)
            return SweepExecution(plan=plan, intent=None, submitted=False)
    else:
        pos_map = {}
    if isinstance(pos_map, dict):
        for k, v in pos_map.items():
            if canonical_symbol(k) == symbol:
                sgov_qty = int(math.floor(finite_or_none(getattr(v, "quantity", 0.0)) or 0.0))
                sgov_val = finite_or_none(getattr(v, "market_value", 0.0)) or 0.0
                break

    # Resolve quote via strict alias-aware resolver when not caller-supplied
    bid, ask, age = sgov_bid, sgov_ask, sgov_quote_age_seconds
    ref = None if sgov_price is _UNSET else finite_or_none(sgov_price)
    if bid is None or ask is None:
        max_age = float(_cfg(config, "MAX_DATA_STALENESS_SECONDS", 900.0))
        q_bid, q_ask, q_age, q_reason, _q_ts = _resolve_broker_sgov_quote(
            broker, symbol, now=as_of, max_age_seconds=max_age
        )
        bid = bid if bid is not None else q_bid
        ask = ask if ask is not None else q_ask
        age = age if age is not None else q_age
        if q_reason is not None:
            plan = SweepPlan(
                action="hold",
                symbol=symbol,
                settled_cash=sc if sc is not None else 0.0,
                reasons=(q_reason,),
                as_of=as_of,
            )
            return SweepExecution(plan=plan, intent=None, submitted=False)

    reserved_set = {str(x) for x in (reserved_buy_order_ids or ()) if x}
    reserves = _open_order_reserves_from_broker(
        broker, sweep_symbol=symbol, reserved_ids=reserved_set
    )
    if reserves is None:
        plan = SweepPlan(
            action="hold",
            symbol=symbol,
            settled_cash=sc if sc is not None else 0.0,
            reasons=("open_order_reserve_unavailable",),
            as_of=as_of,
        )
        return SweepExecution(plan=plan, intent=None, submitted=False)
    extra_buy, pending_sgov_buy, pending_sgov_sell = reserves
    base_reserve = finite_or_none(open_order_notional)
    if base_reserve is None:
        plan = SweepPlan(action="hold", symbol=symbol, reasons=("unknown_open_order_notional",), as_of=as_of)
        return SweepExecution(plan=plan, intent=None, submitted=False)

    # Include any pending SGOV buy in cash reserve if caller excluded SGOV from open_order_notional!
    effective_reserve = base_reserve + extra_buy
    plan = plan_sweep(
        settled_cash=sc if sc is not None else float("nan"),
        open_order_notional=effective_reserve,
        pending_fee_reserve=pending_fee_reserve,
        sgov_position_value=sgov_val,
        sgov_position_qty=sgov_qty,
        pending_sell_qty=pending_sgov_sell,
        equity=eq if eq is not None else float("nan"),
        market_open=market_open,
        now=as_of,
        sgov_price=ref,
        sgov_bid=bid,
        sgov_ask=ask,
        quote_age_seconds=age,
        unsettled_proceeds=unsettled_from_ledger,
        pending_sgov_buy_notional=pending_sgov_buy,
        config=config,
    )
    if plan.action == "hold" or plan.quantity <= 0 or plan.limit_price is None:
        print(
            f"[sweep] {symbol} hold: settled_cash={sc} reserve={effective_reserve:.2f} "
            f"sgov_val={sgov_val:.2f} bid={bid} ask={ask} age={age} reasons={plan.reasons}"
        )
        return SweepExecution(plan=plan, intent=None, submitted=False)

    cid = _deterministic_client_order_id(symbol, plan.action, plan.quantity, as_of)
    intent = SweepOrderIntent(
        symbol=symbol,
        side=plan.action,
        quantity=plan.quantity,
        order_style="limit",
        limit_price=plan.limit_price,
        notional=plan.notional,
        time_in_force="day",
        source="sgov_sweep",
        client_order_id=cid,
        as_of=as_of,
        reduce_only=(plan.action == "sell"),
        reference_price=plan.reference_price,
        all_in_cost_bps=plan.all_in_cost_bps,
        reasons=plan.reasons,
    )
    try:
        res = submit(intent)
    except Exception as exc:
        print(f"[sweep] {symbol} {plan.action} qty={plan.quantity} submit error: {exc}")
        return SweepExecution(plan=plan, intent=intent, submitted=False, order_id=None, ambiguous=True)
    oid = str(res) if res else None
    print(
        f"[sweep] {symbol} {plan.action} qty={plan.quantity} limit={plan.limit_price:.4f} "
        f"notional=${plan.notional:,.2f} order_id={oid} reasons={plan.reasons}"
    )
    return SweepExecution(plan=plan, intent=intent, submitted=bool(oid), order_id=oid, ambiguous=(oid is None))
