"""
The live execution loop.

Deliberately THIN and DETERMINISTIC:
  fetch bars -> features -> model prob -> action -> sentiment routing -> order.

The same feature row always yields the same probability, and the same
probability always yields the same action. No hidden state, no randomness, no
external "reasoning" call in the hot decision path -- the LLM/FinRobot layer is
consumed as a pre-computed daily report (see src/sentiment.py).

Sentiment is a VETO, not a pivot trigger (SPEC-W2-01 / FBOT-03(a)):
  * Sentiment >= threshold -> buy the target asset directly.
  * Missing score -> neutral-pass when ``config.SENTIMENT_MISSING_IS_PASS``
    (unchanged legacy semantics).
  * Explicit score < threshold -> DECLINE. No order, no inverse ETF, no PnL
    row; telemetry emits the machine-readable ``declined_weak_sentiment``.
    The retired "Active Pivot" (auto-buy the most negatively correlated inverse
    ETF on lukewarm news) is gone: those ETFs have daily-reset decay and were
    structurally negative after costs.

Macro hedge overlay (the ONLY remaining route to an inverse ETF):
  ``_apply_macro_hedge_overlay`` requires ALL of
    1. ``config.MACRO_HEDGE_OVERLAY_ENABLED`` (env-gated, default False),
    2. a confirmed RISK_OFF macro-breakdown state (SPEC-W2-03 vocabulary:
       ``RISK_OFF_CONFIRMED`` or a stress rate regime that is confirmed
       risk-off) whose ``as_of`` is FRESH (``stale`` false, within
       ``MAX_DATA_STALENESS_SECONDS``; series within
       ``RATE_GUARD_MAX_SERIES_AGE_HOURS``),
    3. a candidate inverse ETF with correlation <= ``config.HEDGE_MAX_CORR``
       and available price data,
    4. a passing all-in net-edge hurdle computed by ``src.edge.evaluate_net_edge``
       from a fresh quote (spread + commission + slippage + safety margin); a
       caller-supplied expected/net bps without quote evidence fails closed and
       the static ``ESTIMATED_ROUND_TRIP_COST_BPS`` is never the cost basis).
  The legacy hedge helper survives only as a thin, overlay-guarded alias for
  the frozen import contract; nothing on the default path calls it.

Crypto spot execution is disabled by default (SPEC-W2-02 / FBOT-03(b)): the
retired 1-hour BTC/USD + ETH/USD market-order loop costs ~30-50 bps round trip.
Crypto prices/features are still ingested (macro risk signals) but the legacy
loop submits no crypto entry orders unless ``config.CRYPTO_SPOT_EXECUTION_ENABLED``
is explicitly enabled.

Ordering of safety on every pass:
  1. Circuit breaker check FIRST (may sys.exit()).
  2. Crypto spot posture gate (FBOT-03b).
  3. Sentiment veto routing: direct buy vs. decline vs. macro overlay.
  4. Position/size guardrails clamp anything the signal requests.
  5. Every broker call is already try/except''d + rate-limited inside Broker.
  6. SGOV settled-cash sweep LAST (SPEC-W2-05), with every open/pending BUY
     commitment -- including this pass's entries -- reserved so the treasury
     rotation can never spend cash a risk-increasing entry still needs.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import config
from src import guardrails
from src.broker import Broker
from src.edge import EdgeBreakdown, SymbolCostModel, evaluate_net_edge
from src.data import build_features, fetch_bars
from src.fifo import FIFOInventory
from src.guardrails import (
    RiskConfigurationError,
    can_open_new_position,
    check_circuit_breaker,
    clamp_position_size,
    resolve_daily_loss_threshold,
    resolve_position_cap,
    resolve_risk_policy,
)
from src.model_io import (
    LoadedModel,
    ModelArtifactError,
    load_model,
    verify_model_artifacts,
)
from src.sentiment import is_trade_allowed, load_sentiment, select_hedge_asset
from src.trade_log import append_order_ack
from src.treasury_sweep import SweepExecution, execute_sweep_after_entries
from src.universe import UniverseError, resolve_live_universe


# ---------------------------------------------------------------------------
# Crypto asset detection (SPEC-W2-02 / FBOT-03b) -- ONE canonical helper
# ---------------------------------------------------------------------------
# The broker, the portfolio manager and the legacy loop all accept different
# spellings of the same pair ("BTC/USD" as a target, "BTCUSD" as a broker
# position), so the guard must normalize instead of comparing raw strings.

# Quote currencies that may appear as a suffix on an unseparated/aliased pair.
_CRYPTO_QUOTE_CURRENCIES: tuple[str, ...] = ("USDT", "USDC", "USD")


def _crypto_bases() -> set[str]:
    """Base assets of the configured crypto pairs (``BTC/USD`` -> ``{\"BTC\"}``)."""
    bases: set[str] = set()
    for raw in getattr(config, "CRYPTO_SYMBOLS", ()) or ():
        text = str(raw).strip().upper()
        if not text:
            continue
        for separator in ("/", "-", "_"):
            if separator in text:
                text = text.split(separator, 1)[0]
                break
        bases.add(text)
    return bases


def is_crypto_asset(symbol: object) -> bool:
    """True for every spelling of a crypto pair, else False.

    Canonical detector for the FBOT-03(b) guard. Accepts the broker/target forms
    (``BTC/USD``, ``btc/usd``, ``BTCUSD``, ``ETH-USD``, ``ETHUSD``) as well as a
    bare base asset (``BTC``) by normalizing to base + quote. This is
    deliberately SYMBOL-based, never list-membership based: a crypto pair that
    an operator accidentally adds to ``EQUITY_SYMBOLS`` is still detected.

    ``config.CRYPTO_SYMBOLS`` is read at CALL time so a reloaded/monkeypatched
    symbol list takes effect without re-importing this module.
    """
    text = str(symbol or "").strip().upper()
    if not text:
        return False
    # Any pair carrying a slash is crypto (equities never contain one).
    if "/" in text:
        return True

    configured = {
        str(sym).strip().upper()
        for sym in (getattr(config, "CRYPTO_SYMBOLS", ()) or ())
    }
    if text in configured:
        return True

    bases = _crypto_bases()
    if text in bases:
        return True
    for quote in _CRYPTO_QUOTE_CURRENCIES:
        for separator in ("-", "_", ""):
            suffix = f"{separator}{quote}"
            if len(text) > len(suffix) and text.endswith(suffix):
                if text[: -len(suffix)] in bases:
                    return True
    return False


def crypto_spot_execution_enabled() -> bool:
    """True only when the retired crypto spot order path is explicitly armed."""
    return bool(getattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False))


#: Crypto symbols whose universe exclusion has already been logged (once/process).
_CRYPTO_EXCLUSION_LOGGED: set[str] = set()

#: Treasury sweep symbols whose strategy-universe exclusion was logged once.
_TREASURY_EXCLUSION_LOGGED: set[str] = set()


def _legacy_skip(symbol: str, reason: str) -> None:
    """Machine-readable skip line for the legacy per-symbol path (no telemetry)."""
    print(f"[loop] {symbol}: skip {reason}")


def decide_action(prob_up: float) -> str:
    """Pure function: probability -> {"buy","sell","hold"}. Fully deterministic."""
    if prob_up >= config.BUY_THRESHOLD:
        return "buy"
    if prob_up <= config.SELL_THRESHOLD:
        return "sell"
    return "hold"


def _record_order_ack(broker, ticker: str, side: str, reference_price: float, qty: float) -> None:
    """Write the single runtime ACK row after a broker-accepted order."""
    broker_order_id = ""
    client_order_id = ""
    order_id_fn = getattr(broker, "last_order_id", None)
    if callable(order_id_fn):
        try:
            broker_order_id = str(order_id_fn() or "")
        except Exception:  # noqa: BLE001 -- ACK logging must not kill the loop
            broker_order_id = ""
    client_id_fn = getattr(broker, "last_client_order_id", None)
    if callable(client_id_fn):
        try:
            client_order_id = str(client_id_fn() or "")
        except Exception:  # noqa: BLE001
            client_order_id = ""
    append_order_ack(
        ticker,
        side,
        reference_price,
        qty,
        client_order_id=client_order_id,
        broker_order_id=broker_order_id,
    )


def _execute_buy(broker: Broker, ticker: str, price: float) -> bool:
    """Shared guarded-buy path for both direct and hedged buys.

    Returns True only when the broker accepted an order.
    """
    if price <= 0:
        print(f"[loop] {ticker}: invalid price, skip buy.")
        return False
    if broker.get_position_qty(ticker) > 0:
        print(f"[loop] {ticker}: already long, holding.")
        return False
    if not can_open_new_position(len(broker.get_open_positions())):
        print(f"[loop] {ticker}: max open positions reached, skip buy.")
        return False
    # Guardrail clamps notional to MAX_POSITION_SIZE -> qty.
    qty = clamp_position_size(config.MAX_POSITION_SIZE, price)
    if broker.submit_market_order(ticker, qty, "buy"):
        # Logged under the executed ticker (target OR inverse hedge).
        _record_order_ack(broker, ticker, "buy", price, qty)
        return True
    return False


# ---------------------------------------------------------------------------
# Macro hedge overlay (SPEC-W2-01) -- the ONLY remaining inverse-ETF route
# ---------------------------------------------------------------------------
# The retired Active Pivot bought an inverse ETF whenever daily sentiment was
# "lukewarm". That is structurally negative after costs (daily-reset decay), so
# inverse exposure now requires a genuine macro breakdown. Every condition below
# is a hard gate; any missing/invalid input FAILS CLOSED (no hedge, no order).

#: State tokens that are, by themselves, a confirmation that the macro regime is
#: risk-off. The canonical token is ``RISK_OFF_CONFIRMED`` (SPEC-W2-03).
_OVERLAY_CONFIRMED_STATES: frozenset[str] = frozenset({"RISK_OFF_CONFIRMED"})

#: Rate-regime names (SPEC-W2-03 ``RateRegime`` vocabulary) that only authorize
#: an overlay when the macro state ALSO confirms risk-off. A stress regime alone
#: is information, not a hedge mandate.
_OVERLAY_STRESS_REGIMES: frozenset[str] = frozenset(
    {"CREDIT_STRESS", "RISING_REAL_YIELD", "BEAR_STEEPENER"}
)


@dataclass
class HedgeOverlayDecision:
    """Outcome of the macro-overlay guard (reason is machine-readable)."""

    allowed: bool
    reason: str
    hedge: str | None = None
    hedge_price: float | None = None
    expected_edge_bps: float | None = None
    all_in_cost_bps: float | None = None
    net_edge_bps: float | None = None
    submitted: bool = False


def _coerce_flag(value: object) -> bool:
    """Boolean coercion that fails CLOSED on unknown text."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "yes", "y"}:
            return True
        return False
    return bool(value)


def _macro_value(macro_state: object, *names: str):
    """First present attribute/key among ``names`` on any macro-state shape."""
    if macro_state is None:
        return None
    for name in names:
        if isinstance(macro_state, dict):
            raw = macro_state.get(name)
        else:
            raw = getattr(macro_state, name, None)
        if raw is not None:
            return raw
    return None


def _macro_numeric(macro_state: object, *names: str) -> float | None:
    """First finite float among ``names``; None when absent/invalid."""
    return _num(_macro_value(macro_state, *names))


def _fmt_bps(value: float | None) -> str:
    """Format a bps figure for logs, tolerating an evidence-free value."""
    return "n/a" if value is None else f"{value:.1f}"


def _macro_state_tokens(macro_state: object) -> tuple[str, bool]:
    """Normalize a macro state into ``(STATE_TOKEN, risk_off_confirmed)``.

    Accepts the shapes the SPEC-W2-03 rate guard and the loop will supply:
    a bare string (``"RISK_OFF_CONFIRMED"``, ``"credit_stress"``), a mapping
    (``{"state": ..., "risk_off_confirmed": true}``, optionally as JSON), or a
    dataclass-like object with ``state``/``regime`` + ``risk_off_confirmed``.
    Enums are unwrapped through ``.value``. Unknown shapes normalize to
    ``("", False)`` so the caller fails closed.
    """
    if macro_state is None:
        return "", False
    if isinstance(macro_state, str):
        return macro_state.strip().upper(), False

    raw_state = _macro_value(macro_state, "state", "regime", "macro_state")
    if hasattr(raw_state, "value"):  # Enum (RateRegime.CREDIT_STRESS -> credit_stress)
        raw_state = raw_state.value
    token = str(raw_state or "").strip().upper()

    raw_confirmed = _macro_value(
        macro_state, "risk_off_confirmed", "risk_off", "confirmed"
    )
    return token, _coerce_flag(raw_confirmed) if raw_confirmed is not None else False


def macro_state_is_confirmed_risk_off(macro_state: object) -> bool:
    """True only for a CONFIRMED risk-off macro breakdown.

    ``RISK_OFF_CONFIRMED`` is self-confirming. A stress rate regime
    (``CREDIT_STRESS`` / ``RISING_REAL_YIELD`` / ``BEAR_STEEPENER``) counts only
    together with an explicit risk-off confirmation flag, per SPEC-W2-01.
    """
    token, confirmed = _macro_state_tokens(macro_state)
    if not token:
        return False
    if token in _OVERLAY_CONFIRMED_STATES:
        return True
    if token in _OVERLAY_STRESS_REGIMES:
        return confirmed
    return False


def _resolve_macro_state(macro_state: object = None, pass_ctx: object = None):
    """Resolve the macro state from an explicit argument or the pass context."""
    if macro_state is not None:
        return macro_state
    if pass_ctx is not None:
        return getattr(pass_ctx, "macro_state", None)
    return None


# Fields an overlay quote/edge source may carry. The first source that exposes
# ANY of these is used, so a quote object, a pass context and the macro state
# itself are all accepted shapes (never a reason to synthesize missing data).
_OVERLAY_QUOTE_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bid", ("bid", "bid_price")),
    ("ask", ("ask", "ask_price")),
    ("spread_bps", ("spread_bps", "quoted_spread_bps")),
    ("reference_price", ("reference_price", "mid", "price", "last_price", "last")),
    ("quote_age_seconds", ("quote_age_seconds", "age_seconds")),
    ("quote_timestamp", ("quote_timestamp", "quote_as_of", "quote_ts")),
    ("atr_bps", ("atr_bps", "hedge_atr_bps")),
    ("horizon_days", ("horizon_days", "hedge_horizon_days")),
    ("expected_edge_bps", ("expected_edge_bps", "expected_edge")),
    ("expected_return", ("expected_return",)),
    ("net_edge_bps", ("net_edge_bps",)),
)

# A dedicated quote object may label its timestamp generically; the macro state
# itself may not (its ``as_of`` is the DECISION time, not the quote time).
_GENERIC_QUOTE_TIMESTAMP_NAMES: tuple[str, ...] = ("as_of", "timestamp", "ts")


def _evidence_read(source: object, names: tuple[str, ...]):
    """First non-None field among ``names`` on a mapping OR attribute object."""
    for name in names:
        if isinstance(source, Mapping):
            raw = source.get(name)
        else:
            raw = getattr(source, name, None)
        if raw is not None:
            return raw
    return None


def _macro_timestamp(value: object) -> datetime | None:
    """Parse a timestamp into aware UTC, or None.

    A naive timestamp is REFUSED rather than guessed: assuming UTC or local
    time could turn a stale macro state into a fresh one.
    """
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


def _overlay_max_series_age_hours() -> float:
    """Configured maximum age of the macro SERIES behind a state (SPEC-W2-03)."""
    return float(getattr(config, "RATE_GUARD_MAX_SERIES_AGE_HOURS", 72.0))


def _macro_freshness_reason(macro_state: object, now: datetime) -> str | None:
    """Machine-readable staleness reason for a macro state, or None when fresh.

    A macro breakdown is what authorizes inverse-ETF exposure, so its evidence
    must be current: an explicit ``stale`` flag, a missing/naive ``as_of`` or an
    ``as_of`` older than ``MAX_DATA_STALENESS_SECONDS`` never gets a hedge -- a
    2020 macro state must not justify a 2026 order no matter how attractive the
    claimed edge looks. Underlying series may be older than the decision, but
    only up to ``RATE_GUARD_MAX_SERIES_AGE_HOURS`` when the state reports it.
    """
    stale_flag = _macro_value(macro_state, "stale", "is_stale", "data_stale")
    if stale_flag is not None and _coerce_flag(stale_flag):
        return "macro_state_stale"

    as_of = _macro_timestamp(
        _macro_value(
            macro_state,
            "as_of",
            "macro_as_of",
            "state_as_of",
            "updated_at",
            "timestamp",
        )
    )
    if as_of is None:
        return "macro_state_missing_as_of"

    age_seconds = (now - as_of).total_seconds()
    if age_seconds < 0.0:
        age_seconds = 0.0  # clock skew: a future stamp is 0s old, never negative
    max_age = float(getattr(config, "MAX_DATA_STALENESS_SECONDS", 900))
    if age_seconds > max_age:
        return "macro_state_stale"

    series_age_hours = _macro_numeric(
        macro_state, "max_series_age_hours", "series_age_hours"
    )
    if series_age_hours is not None and series_age_hours > _overlay_max_series_age_hours():
        return "macro_state_stale"
    series_age_seconds = _macro_numeric(
        macro_state, "max_series_age_seconds", "series_age_seconds"
    )
    if (
        series_age_seconds is not None
        and series_age_seconds > _overlay_max_series_age_hours() * 3600.0
    ):
        return "macro_state_stale"
    return None


def _overlay_quote_source(
    quote: object,
    pass_ctx: object,
    macro_state: object,
) -> tuple[object | None, bool]:
    """First object carrying overlay quote/edge evidence, plus an ``explicit`` flag.

    Precedence: the explicit ``quote`` argument, then ``pass_ctx.overlay_quote``,
    then the macro state itself. ``explicit`` is True for a dedicated quote
    object (whose generic timestamp fields may be trusted) and False for the
    macro state (whose ``as_of`` is the decision stamp, not the book time).
    """
    candidates: list[tuple[object | None, bool]] = [(quote, True)]
    if pass_ctx is not None:
        candidates.append((getattr(pass_ctx, "overlay_quote", None), True))
    candidates.append((macro_state, False))

    for candidate, explicit in candidates:
        if candidate is None:
            continue
        for _field, names in _OVERLAY_QUOTE_FIELDS:
            if _evidence_read(candidate, names) is not None:
                return candidate, explicit
    return None, False


def _evidence_read_any(sources: list[object], names: tuple[str, ...]):
    """First non-None field among ``names`` across ``sources`` (in order)."""
    for source in sources:
        if source is None:
            continue
        raw = _evidence_read(source, names)
        if raw is not None:
            return raw
    return None


def _overlay_edge_breakdown(
    *,
    macro_state: object,
    pass_ctx: object,
    quote: object,
    expected_edge_bps: float | None,
    symbol: str,
    now: datetime,
) -> tuple[EdgeBreakdown | None, str | None]:
    """Evaluate the overlay's all-in net edge from real quote evidence.

    SPEC-W2-01 I4 / SPEC-W2-04: the overlay hedge must clear the SAME all-in
    hurdle as any long -- the quoted spread plus commission, ATR-scaled
    slippage, venue fee and safety margin -- via :func:`evaluate_net_edge`.
    The retired static ``ESTIMATED_ROUND_TRIP_COST_BPS`` is never used as the
    cost basis here: without a fresh quote there is no honest cost estimate, so
    the overlay fails CLOSED (``missing_quote`` / ``stale_quote``) instead of
    assuming a 20 bps round trip.

    Accepted evidence (first found wins): explicit ``bid``/``ask`` or a reported
    ``spread_bps`` around a reference/mid price, a ``quote_age_seconds`` or
    ``quote_timestamp``, a ``horizon_days`` and an expected edge in bps, a
    fraction, or a net bps claim (converted with the modelled cost).

    Returns ``(breakdown | None, reason | None)``; ``reason`` is None on a pass.
    """
    source, explicit = _overlay_quote_source(quote, pass_ctx, macro_state)
    if source is None:
        return None, "missing_quote"

    # Quote fields come from the one object that carries the book; edge inputs
    # (horizon/ATR/expected edge) may live on a different one, so they are
    # merged across every evidence object rather than silently lost.
    edge_sources: list[object] = [source]
    if quote is not None and quote is not source:
        edge_sources.append(quote)
    if macro_state is not None and macro_state is not source:
        edge_sources.append(macro_state)

    bid = _num(_evidence_read(source, ("bid", "bid_price")))
    ask = _num(_evidence_read(source, ("ask", "ask_price")))
    spread_bps = _num(_evidence_read(source, ("spread_bps", "quoted_spread_bps")))
    reference = _num(
        _evidence_read(source, ("reference_price", "mid", "price", "last_price", "last"))
    )
    atr_bps = _num(
        _evidence_read_any(edge_sources, ("atr_bps", "hedge_atr_bps"))
    )
    if atr_bps is None and pass_ctx is not None:
        atr_bps = _num(getattr(pass_ctx, "overlay_atr_bps", None))
    horizon_days = _evidence_read_any(
        edge_sources, ("horizon_days", "hedge_horizon_days")
    )
    if horizon_days is None and pass_ctx is not None:
        horizon_days = getattr(pass_ctx, "overlay_horizon_days", None)

    if bid is not None and ask is not None and bid > 0.0 and ask > 0.0:
        reference = reference if reference is not None and reference > 0.0 else (
            (bid + ask) / 2.0
        )
    elif (
        spread_bps is not None
        and spread_bps >= 0.0
        and reference is not None
        and reference > 0.0
    ):
        # A genuinely REPORTED spread plus a reference price is real cost
        # evidence. (Never a `MAX_SPREAD_BPS` penalty substituted for a quote.)
        half_spread = reference * spread_bps / 2.0 / 10_000.0
        bid, ask = reference - half_spread, reference + half_spread
    else:
        return None, "missing_quote"

    if reference is None or reference <= 0.0:
        return None, "missing_quote"

    age_seconds = _num(
        _evidence_read(source, ("quote_age_seconds", "age_seconds"))
    )
    if age_seconds is None:
        timestamp_names = ("quote_timestamp", "quote_as_of", "quote_ts")
        if explicit:
            timestamp_names += _GENERIC_QUOTE_TIMESTAMP_NAMES
        quoted_at = _macro_timestamp(_evidence_read(source, timestamp_names))
        if quoted_at is not None:
            age_seconds = max(0.0, (now - quoted_at).total_seconds())

    expected = _num(expected_edge_bps)
    if expected is None:
        expected = _num(_evidence_read_any(edge_sources, ("expected_edge_bps", "expected_edge")))
    if expected is None and pass_ctx is not None:
        expected = _num(getattr(pass_ctx, "overlay_expected_edge_bps", None))
    if expected is None:
        expected_return = _num(_evidence_read_any(edge_sources, ("expected_return",)))
        if expected_return is not None:
            expected = expected_return * 10_000.0

    claimed_net = _num(_evidence_read_any(edge_sources, ("net_edge_bps",)))
    if claimed_net is not None and claimed_net <= 0.0:
        return None, "net_edge_failed"
    if expected is None and claimed_net is not None:
        # A net-bps claim still needs the real cost to become an expected edge.
        if bid is None or ask is None:
            return None, "missing_quote"
        mid = (bid + ask) / 2.0
        modelled_spread = (ask - bid) / mid * 10_000.0 if mid > 0.0 else float("nan")
        try:
            modelled_cost = SymbolCostModel().all_in_round_trip_bps(
                spread_bps=modelled_spread, atr_bps=atr_bps, symbol=symbol
            )
        except ValueError:
            return None, "net_edge_missing"
        expected = claimed_net + modelled_cost
    if expected is None or not math.isfinite(expected):
        return None, "net_edge_missing"

    breakdown = evaluate_net_edge(
        expected_return=expected / 10_000.0,
        horizon_days=horizon_days,
        reference_price=reference,
        bid=bid,
        ask=ask,
        atr_bps=atr_bps,
        urgency=0.0,
        symbol=symbol,
        costs=SymbolCostModel(),
        quote_age_seconds=age_seconds,
    )
    if breakdown.allowed:
        return breakdown, None

    # Priority order: report WHY the real hurdle rejected the hedge.
    for reason in (
        "missing_quote",
        "crossed_quote",
        "stale_quote",
        "invalid_horizon",
        "invalid_expected_return",
        "invalid_reference_price",
        "spread_above_max",
    ):
        if reason in breakdown.reasons:
            return breakdown, reason
    return breakdown, "net_edge_failed"


def macro_overlay_preconditions(
    *,
    macro_state: object = None,
    pass_ctx: object = None,
    expected_edge_bps: float | None = None,
    quote: object = None,
    now: datetime | None = None,
    symbol: str = "",
) -> HedgeOverlayDecision:
    """Cheap gates that must pass BEFORE any hedge candidate is even considered.

    SPEC-W2-01: the overlay flag, a CONFIRMED and FRESH risk-off macro state and
    a passing all-in net-edge hurdle are preconditions -- the assembler must not
    call the (correlation-computing) hedge selector unless they hold. No data is
    fetched and no candidate is ranked here.

    The net-edge hurdle is the real SPEC-W2-04 one (see
    :func:`_overlay_edge_breakdown`); a caller-supplied ``expected_edge_bps`` or
    ``net_edge_bps`` alone is NOT sufficient evidence without a fresh quote.
    """
    if not bool(getattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", False)):
        return HedgeOverlayDecision(False, "overlay_disabled")

    state = _resolve_macro_state(macro_state, pass_ctx)
    if state is None:
        return HedgeOverlayDecision(False, "macro_state_missing")
    if not macro_state_is_confirmed_risk_off(state):
        return HedgeOverlayDecision(False, "macro_not_risk_off")

    now_utc = datetime.now(timezone.utc) if now is None else _macro_timestamp(now)
    if now_utc is None:
        return HedgeOverlayDecision(False, "invalid_timestamp")
    stale_reason = _macro_freshness_reason(state, now_utc)
    if stale_reason is not None:
        return HedgeOverlayDecision(False, stale_reason)

    breakdown, edge_reason = _overlay_edge_breakdown(
        macro_state=state,
        pass_ctx=pass_ctx,
        quote=quote,
        expected_edge_bps=expected_edge_bps,
        symbol=symbol,
        now=now_utc,
    )
    if edge_reason is not None:
        return HedgeOverlayDecision(
            False,
            edge_reason,
            expected_edge_bps=(
                None if breakdown is None else breakdown.expected_return_bps
            ),
            all_in_cost_bps=(None if breakdown is None else breakdown.all_in_cost_bps),
            net_edge_bps=(None if breakdown is None else breakdown.net_edge_bps),
        )
    assert breakdown is not None  # narrow for type checkers
    return HedgeOverlayDecision(
        True,
        "ok",
        expected_edge_bps=breakdown.expected_return_bps,
        all_in_cost_bps=breakdown.all_in_cost_bps,
        net_edge_bps=breakdown.net_edge_bps,
    )


def evaluate_macro_hedge_overlay(
    symbol: str,
    *,
    macro_state: object = None,
    pass_ctx: object = None,
    expected_edge_bps: float | None = None,
    quote: object = None,
    now: datetime | None = None,
    bar_fetcher=None,
    exclude: set[str] | None = None,
    hedge_market_open: bool = True,
) -> HedgeOverlayDecision:
    """Pure guard for inverse-ETF exposure (SPEC-W2-01 I3/I4).

    Returns an ``allowed`` decision only when ALL of these hold: the overlay flag
    is explicitly enabled, the macro state is confirmed risk-off AND fresh, the
    net edge survives the real all-in round-trip cost, ``select_hedge_asset``
    finds a candidate that clears ``config.HEDGE_MAX_CORR``, and that candidate
    has usable price data (and, for an equity ETF hedge, its market is open).
    """
    preconditions = macro_overlay_preconditions(
        macro_state=macro_state,
        pass_ctx=pass_ctx,
        expected_edge_bps=expected_edge_bps,
        quote=quote,
        now=now,
        symbol=symbol,
    )
    if not preconditions.allowed:
        return preconditions
    expected = preconditions.expected_edge_bps
    all_in = preconditions.all_in_cost_bps
    net = preconditions.net_edge_bps

    if bar_fetcher is None:
        bar_fetcher = pass_ctx.get_bars if pass_ctx is not None else fetch_bars
    # ``select_hedge_asset`` reads config.HEDGE_MAX_CORR at call time, so the
    # correlation bound is enforced by the ONE place that does the math.
    hedge = select_hedge_asset(symbol, bar_fetcher=bar_fetcher, exclude=exclude)
    if hedge is None:
        return HedgeOverlayDecision(
            False, "no_hedge", expected_edge_bps=expected,
            all_in_cost_bps=all_in, net_edge_bps=net,
        )

    # An equity-ETF hedge cannot fill while the equity market is closed (queued
    # fills execute at stale reference prices): defer, never queue blind.
    if not is_crypto_asset(hedge) and hedge_market_open is not True:
        return HedgeOverlayDecision(
            False, "hedge_market_closed", hedge=hedge,
            expected_edge_bps=expected, all_in_cost_bps=all_in, net_edge_bps=net,
        )

    hedge_bars = bar_fetcher(hedge, lookback_days=config.HEDGE_CORR_LOOKBACK_DAYS)
    if hedge_bars is None or getattr(hedge_bars, "empty", True):
        return HedgeOverlayDecision(
            False, "no_hedge_price", hedge=hedge,
            expected_edge_bps=expected, all_in_cost_bps=all_in, net_edge_bps=net,
        )
    hedge_price = float(hedge_bars["close"].iloc[-1])
    if not math.isfinite(hedge_price) or hedge_price <= 0:
        return HedgeOverlayDecision(
            False, "no_hedge_price", hedge=hedge,
            expected_edge_bps=expected, all_in_cost_bps=all_in, net_edge_bps=net,
        )

    return HedgeOverlayDecision(
        True,
        "ok",
        hedge=hedge,
        hedge_price=hedge_price,
        expected_edge_bps=expected,
        all_in_cost_bps=all_in,
        net_edge_bps=net,
    )


def _apply_macro_hedge_overlay(
    symbol: str,
    broker: Broker,
    *,
    macro_state: object = None,
    pass_ctx: object = None,
    expected_edge_bps: float | None = None,
    quote: object = None,
    now: datetime | None = None,
    bar_fetcher=None,
    exclude: set[str] | None = None,
    record_pair: bool = False,
) -> HedgeOverlayDecision:
    """Guarded inverse-ETF execution for a confirmed macro breakdown.

    This is the helper the retired pivot was replaced with (SPEC-W2-01): it is
    unreachable unless ``config.MACRO_HEDGE_OVERLAY_ENABLED`` is true AND the
    macro state is a FRESH ``RISK_OFF_CONFIRMED`` state AND the hedge
    correlation and real all-in net-edge hurdles pass. Overlay hedges go through
    the SAME buy path as a long, so the per-order cap, position cap and pre-trade
    risk gate all still apply (I4).
    """
    decision = evaluate_macro_hedge_overlay(
        symbol,
        macro_state=macro_state,
        pass_ctx=pass_ctx,
        expected_edge_bps=expected_edge_bps,
        quote=quote,
        now=now,
        bar_fetcher=bar_fetcher,
        exclude=exclude,
        hedge_market_open=(
            pass_ctx is None or getattr(pass_ctx, "market_open", None) is True
        ),
    )
    if not decision.allowed:
        return decision

    print(
        f"[loop] {symbol}: MACRO OVERLAY -> {decision.hedge} @ "
        f"{decision.hedge_price:.2f} "
        f"(expected={_fmt_bps(decision.expected_edge_bps)}bps "
        f"cost={_fmt_bps(decision.all_in_cost_bps)}bps "
        f"net={_fmt_bps(decision.net_edge_bps)}bps)."
    )
    if pass_ctx is not None:
        telem = pass_ctx.telemetry
        submitted_before = telem.submitted
        _hardened_buy(broker, decision.hedge, decision.hedge_price, pass_ctx)
        decision.submitted = telem.submitted > submitted_before
        if decision.submitted and record_pair:
            # Successful overlay: record provenance so the unwind/rotation
            # lifecycle still applies to this hedge.
            _record_pivot_pair(decision.hedge, symbol)
    else:
        decision.submitted = _execute_buy(broker, decision.hedge, decision.hedge_price)
    return decision


def _pivot_to_hedge(symbol: str, broker: Broker, *, macro_state: object = None):
    """Legacy alias for the overlay helper (SPEC-W2-01).

    The retired Active Pivot is unreachable from here: this delegates to
    ``_apply_macro_hedge_overlay``, which refuses unless the overlay flag is on,
    the macro state is confirmed risk-off and the net-edge hurdle passes. Kept
    only because ``tests/test_legacy_contract.py`` freezes the legacy surface.
    """
    return _apply_macro_hedge_overlay(symbol, broker, macro_state=macro_state)


def process_symbol(
    symbol: str,
    model: LoadedModel,
    broker: Broker,
    sentiment_report: dict | None = None,
    *,
    macro_state: object = None,
) -> None:
    """Run one deterministic decision cycle for a single symbol."""
    sentiment_report = sentiment_report if sentiment_report is not None else {}

    bars = fetch_bars(symbol, lookback_days=30)
    # SPEC-W1-13: a real (non-empty) bar read is this pass's market-data
    # heartbeat, so the watchdog has something to age on a legacy host instead
    # of reporting ``missing_market_data`` every tick.
    if bars is not None and not bars.empty:
        _record_watchdog_heartbeat(market_data_at=datetime.now(timezone.utc))
    if bars is None or bars.empty or len(bars) < 30:
        print(f"[loop] {symbol}: insufficient data, skipping.")
        return

    feats = build_features(bars).dropna()
    if feats.empty:
        print(f"[loop] {symbol}: no valid feature row, skipping.")
        return

    latest = feats.iloc[[-1]]
    prob_up = model.predict_up_proba(latest)
    action = decide_action(prob_up)
    price = float(bars["close"].iloc[-1])

    print(f"[loop] {symbol}: P(up)={prob_up:.3f} price={price:.2f} action={action}")

    if action == "buy":
        # SPEC-W2-02 / FBOT-03b: the retired 1-hour crypto spot loop must never
        # submit an entry order unless the operator explicitly re-armed it.
        # Sells stay allowed below so a pre-existing crypto position is never
        # trapped (de-risking is always free).
        if is_crypto_asset(symbol) and not crypto_spot_execution_enabled():
            _legacy_skip(symbol, "crypto_spot_disabled")
            return

        if is_trade_allowed(sentiment_report, symbol):
            # Strong sentiment -> buy the target directly.
            _execute_buy(broker, symbol, price)
        else:
            # SPEC-W2-01: weak/missing sentiment is a VETO, not a pivot.
            # The ONLY escape is the explicitly enabled macro-breakdown overlay,
            # and its preconditions are checked BEFORE any hedge is selected.
            gate = macro_overlay_preconditions(macro_state=macro_state)
            if not gate.allowed:
                print(
                    f"[loop] {symbol}: declined_weak_sentiment "
                    f"(macro_overlay={gate.reason}); no order."
                )
            else:
                decision = _apply_macro_hedge_overlay(
                    symbol, broker, macro_state=macro_state
                )
                if not decision.submitted:
                    print(
                        f"[loop] {symbol}: macro overlay hedge "
                        f"{decision.hedge} not submitted "
                        f"(macro_overlay={decision.reason})."
                    )

    elif action == "sell":
        held_qty = broker.get_position_qty(symbol)
        if held_qty <= 0:
            print(f"[loop] {symbol}: flat, nothing to sell.")
            return
        # Exit the full existing position (never short beyond what we hold).
        if broker.submit_market_order(symbol, held_qty, "sell"):
            _record_order_ack(broker, symbol, "sell", price, held_qty)


# ===========================================================================
# HARDENED LIVE LOOP (paper VPS deployment)
# ===========================================================================
# The legacy process_symbol / _execute_buy helpers above are preserved for
# their existing callers and unit tests; the legacy hedge helper is now only an
# overlay-guarded alias. The hardened per-pass path below adds: single-
# resolution universe + risk policy, once-per-pass market clock + trusted broker
# snapshot, a projected pre-trade risk gate with an in-memory ledger, pass-local
# market-data caching, and telemetry.

_LEDGER_EPS = 1e-9


# ---------------------------------------------------------------------------
# Hedge pair lifecycle (pivot-origin tracking -> unwind / rotation rules)
# ---------------------------------------------------------------------------
# A "pair" records WHICH TARGET a hedge was bought for (pivot origin). With
# that provenance on disk, two cleanup rules become possible:
#
#   UNWIND   hold-H + target-T regains a clean direct-buy
#            (P>=BUY_THRESHOLD AND sentiment pass)      -> sell H, clear pair
#   ROTATION hold-T + T buy-signal + EXPLICIT bad news -> sell T
#            (the news component of T's entry thesis broke)
#
# Entries into either leg always flow through the EXISTING paths on later
# passes (direct buy / Active Pivot), so transitions are one clean reduction
# each -- no same-pass sell/rebuy fights with the position-count gates.
# Sentiment-driven transitions are dampened to once per calendar day per
# symbol (mood-card jitter); model-driven exits stay event-driven.


def _load_hedge_pairs(
    path: str | None = None,
) -> tuple[dict[str, str], dict[str, str], set[str]]:
    """Load ({hedge: target}, {symbol: last-transition-date}, {origins}).

    ``origins`` is the persistent set of targets that were EVER pivot-expressed;
    it survives individual hedge exits so the rotation rule stays authorized.
    Fail-safe: corrupt/missing file -> fresh empty state.
    """
    import json

    path = path or config.HEDGE_PAIRS_PATH
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh) or {}
            pairs = {str(k).upper(): str(v) for k, v in raw.get("pairs", {}).items()}
            stamps = {
                str(k).upper(): str(v) for k, v in raw.get("transitions", {}).items()
            }
            origins = {str(o).upper() for o in raw.get("origins", [])}
            return pairs, stamps, origins
    except Exception as exc:  # noqa: BLE001 -- corrupt state -> start fresh
        print(f"[pairs] unreadable {path}: {exc}; starting fresh.")
    return {}, {}, set()


def _save_hedge_pairs(
    pairs: dict[str, str],
    stamps: dict[str, str],
    origins: set[str] | None = None,
    path: str | None = None,
) -> None:
    """Atomically persist pair state; failures logged, never fatal."""
    import json
    import tempfile

    path = path or config.HEDGE_PAIRS_PATH
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory or ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "pairs": pairs,
                        "transitions": stamps,
                        "origins": sorted(origins or set()),
                    },
                    fh,
                    indent=2,
                )
            os.replace(tmp, path)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    except Exception as exc:  # noqa: BLE001
        print(f"[pairs] failed to persist {path}: {exc}")


def _clear_hedge_pair(hedge: str, *, path: str | None = None) -> None:
    """Remove a consumed/stale pair entry (no-op when absent).

    Origins are intentionally KEPT: having once pivoted on a target means the
    rotation rule remains authorized for it.
    """
    pairs, stamps, origins = _load_hedge_pairs(path)
    key = str(hedge).upper()
    if key in pairs:
        del pairs[key]
        _save_hedge_pairs(pairs, stamps, origins, path)


def _target_is_clean_buy(model, target: str, pass_ctx) -> bool:
    """
    True when the PAIRED TARGET qualifies for a legitimate direct buy:
    model says BUY and today's sentiment explicitly allows it. Reuses the
    pass-local bar cache so this costs at most one extra data fetch per pass.
    """
    try:
        bars = pass_ctx.get_bars(target, lookback_days=30)
    except Exception:  # noqa: BLE001
        return False
    if bars is None or getattr(bars, "empty", True) or len(bars) < 30:
        return False
    feats = build_features(bars).dropna()
    if feats.empty:
        return False
    prob_up = model.predict_up_proba(feats.iloc[[-1]])
    if decide_action(prob_up) != "buy":
        return False
    return is_trade_allowed(pass_ctx.sentiment, target)


def _record_pivot_pair(hedge: str, target: str, *, path: str | None = None) -> None:
    pairs, stamps, origins = _load_hedge_pairs(path)
    h_key, t_key = str(hedge).upper(), str(target)
    pairs[h_key] = t_key
    origins.add(t_key.upper())
    _save_hedge_pairs(pairs, stamps, origins, path)


def _rotation_allowed(symbol: str, stamps: dict[str, str]) -> bool:
    """Once-per-calendar-day dampener for sentiment-driven transitions."""
    days = max(int(getattr(config, "PAIR_TRANSITION_DAMPENER_DAYS", 1)), 0)
    if days == 0:
        return True
    last = stamps.get(str(symbol).upper())
    if not last:
        return True
    try:
        last_date = datetime.fromisoformat(last).date()
    except ValueError:
        return True
    return last_date < datetime.now(timezone.utc).date()


def _num(value: object) -> "float | None":
    """Best-effort finite float, else None."""
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _norm_key(symbol: object) -> str:
    """Match symbols across forms: BTC/USD (target) vs BTCUSD (broker)."""
    return str(symbol).upper().replace("/", "")


def _is_treasury_symbol(symbol: object) -> bool:
    """True for the ``SGOV`` sweep symbol while the sweep is enabled.

    Treasury cash management belongs to ``src/treasury_sweep.py``: the planner
    owns both the buy and the cash-shortage sell. If the strategy universe also
    processed a held ``SGOV`` position it would treat it as an orphaned non-target
    and sell it on the next pass, churning the T-bill position. While the sweep
    is disabled the symbol is NOT excluded, so an operator can still unwind it
    through normal strategy handling.
    """
    if not bool(getattr(config, "SWEEP_ENABLED", False)):
        return False
    treasury = getattr(config, "SWEEP_SYMBOL", None)
    return bool(treasury) and _norm_key(symbol) == _norm_key(treasury)


def _order_notional(order: object) -> float:
    """Worst-case notional of a pending order (assume it fills)."""
    qty = _num(getattr(order, "qty", None))
    price = _num(getattr(order, "limit_price", None))
    if price is None:
        price = _num(getattr(order, "filled_avg_price", None))
    if qty is not None and price is not None:
        return abs(qty * price)
    notl = _num(getattr(order, "notional", None))
    if notl is not None:
        return abs(notl)
    if qty is not None:
        return abs(qty)
    return 0.0


def _open_buy_order_notional(order: object) -> float | None:
    """Cash a single open order may still spend, or ``None`` when unknowable.

    Unlike :func:`_order_notional` (used for exposure math), this NEVER falls
    back to ``abs(qty)``: a quantity without a price is not a dollar amount, and
    under-reserving settled cash would let the treasury sweep spend money an
    open buy order still needs. An unquantifiable buy returns ``None`` so the
    caller can fail the sweep closed.
    """
    if "buy" not in str(getattr(order, "side", "")).lower():
        return 0.0
    qty = _num(getattr(order, "qty", None))
    price: float | None = None
    for name in ("limit_price", "filled_avg_price", "avg_entry_price"):
        candidate = _num(getattr(order, name, None))
        if candidate is not None and candidate > 0.0:
            price = candidate
            break
    if qty is not None and qty > 0.0 and price is not None:
        return abs(qty * price)
    notional = _num(getattr(order, "notional", None))
    if notional is not None and notional > 0.0:
        return abs(notional)
    return None


def _open_buy_reserve(open_orders) -> float | None:
    """Summed cash reserve of open BUY orders, or ``None`` when not provable."""
    reserve = 0.0
    for order in open_orders or []:
        notional = _open_buy_order_notional(order)
        if notional is None:
            return None
        reserve += notional
    return reserve


class _ProjectedLedger:
    """
    Deterministic projected-risk ledger built from a single-pass broker snapshot.

    Pending exposure-increasing (buy) orders are assumed to fill; pending
    reducing (sell) orders are assumed NOT to fill -- worst-case exposure. The
    ledger is mutated after every SUCCESSFULLY submitted order so later symbols in
    the same pass cannot bypass the caps.
    """

    def __init__(self, snapshot, policy, *, degraded: str | None = None) -> None:
        self.policy = policy
        self.snapshot = snapshot
        self.degraded = degraded
        self.equity = snapshot.equity if snapshot.equity_ok else None
        self.cur_notional: dict[str, float] = {}
        self.held_qty: dict[str, float] = {}
        self.symbol_worst: dict[str, float] = {}
        self.position_keys: set[str] = set()
        self.pending_new_keys: set[str] = set()
        self.committed_new_keys: set[str] = set()
        self.pending_sell_notional: dict[str, float] = {}

        for pos in snapshot.positions:
            key = _norm_key(getattr(pos, "symbol", ""))
            if not key:
                continue
            qty = _num(getattr(pos, "qty", 0.0)) or 0.0
            market_value = _num(getattr(pos, "market_value", None))
            if market_value is None:
                avg = _num(getattr(pos, "avg_entry_price", 0.0)) or 0.0
                market_value = abs(qty) * avg
            market_value = abs(market_value)
            self.cur_notional[key] = self.cur_notional.get(key, 0.0) + market_value
            self.held_qty[key] = self.held_qty.get(key, 0.0) + qty
            self.symbol_worst[key] = self.symbol_worst.get(key, 0.0) + market_value
            if abs(qty) > _LEDGER_EPS:
                self.position_keys.add(key)

        for order in snapshot.open_orders:
            key = _norm_key(getattr(order, "symbol", ""))
            if not key:
                continue
            side = str(getattr(order, "side", "")).lower()
            if "buy" in side:
                notl = _order_notional(order)
                self.symbol_worst[key] = self.symbol_worst.get(key, 0.0) + notl
                if key not in self.position_keys:
                    self.pending_new_keys.add(key)

    def _total_worst(self) -> float:
        return sum(self.symbol_worst.values())

    def _projected_count(self) -> int:
        return len(self.position_keys | self.pending_new_keys | self.committed_new_keys)

    def is_long(self, symbol: str) -> bool:
        return self.held_qty.get(_norm_key(symbol), 0.0) > _LEDGER_EPS

    def held_quantity(self, symbol: str) -> float:
        return self.held_qty.get(_norm_key(symbol), 0.0)

    def check_buy(self, symbol: str, order_notional: float, price: "float | None"):
        """Return (ok, reason) for a projected exposure-increasing buy."""
        key = _norm_key(symbol)
        equity = self.equity
        # Last line of defence: a pass whose rolling 24h breaker could not be
        # evaluated may never increase exposure (SPEC-W1-10 gap 4).
        if self.degraded:
            return False, "degraded_breaker_pass"
        if price is None or not math.isfinite(price) or price <= 0:
            return False, "no_trusted_price"
        if order_notional <= 0:
            return False, "zero_notional"

        cap = resolve_position_cap(self.policy, equity)
        projected_symbol = self.symbol_worst.get(key, 0.0) + order_notional
        if projected_symbol > cap + 1e-6:
            return False, "symbol_position_cap"

        opens_new = key not in (
            self.position_keys | self.pending_new_keys | self.committed_new_keys
        )
        if opens_new and self._projected_count() + 1 > self.policy.max_open_positions:
            return False, "max_open_positions"

        if self.policy.max_gross_exposure_pct is not None:
            if equity is None or not math.isfinite(equity) or equity <= 0:
                return False, "gross_unknown_equity"
            projected_gross = self._total_worst() + order_notional
            if projected_gross > equity * self.policy.max_gross_exposure_pct + 1e-6:
                return False, "gross_exposure"

        return True, "ok"

    def reserve_buy(self, symbol: str, order_notional: float) -> None:
        key = _norm_key(symbol)
        opens_new = key not in (
            self.position_keys | self.pending_new_keys | self.committed_new_keys
        )
        self.symbol_worst[key] = self.symbol_worst.get(key, 0.0) + order_notional
        self.cur_notional[key] = self.cur_notional.get(key, 0.0) + order_notional
        if opens_new:
            self.committed_new_keys.add(key)

    def apply_sell(self, symbol: str, qty: float, price: float) -> None:
        """Record a pending sell without freeing exposure on an ACK alone.

        Exposure and slot headroom stay worst-case until a fresh broker snapshot
        confirms the reduction. ``_Pass`` reserves the quantity separately so
        the same units cannot be sold twice in one pass.
        """
        key = _norm_key(symbol)
        self.held_qty[key] = max(0.0, self.held_qty.get(key, 0.0) - qty)
        sell_notional = abs(qty * price)
        self.pending_sell_notional[key] = self.pending_sell_notional.get(key, 0.0) + sell_notional


class _PassTelemetry:
    """Per-pass counters emitted at the end of every loop pass."""

    def __init__(self) -> None:
        self.processed = 0
        self.submitted = 0
        # Cash committed by BUY orders accepted in THIS pass. The SGOV treasury
        # sweep reserves it as ``open_order_notional`` so it can never spend
        # cash an entry still needs (SPEC-W2-05).
        self.submitted_buy_notional = 0.0
        self.skipped: dict[str, int] = {}

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


class _Pass:
    """Everything a single loop pass needs, resolved exactly once per pass."""

    def __init__(self, *, policy, snapshot, market_open, sentiment,
                 active_target_keys, now=None, degraded: str | None = None,
                 macro_state: object = None) -> None:
        self.policy = policy
        self.snapshot = snapshot
        self.market_open = market_open
        self.sentiment = sentiment
        self.active_target_keys = active_target_keys
        self.now = now or datetime.now(timezone.utc)
        # SPEC-W2-01: the confirmed macro-breakdown state that MAY authorize an
        # inverse-ETF overlay. Resolved once per pass (SPEC-W2-03 supplies it);
        # None means "no breakdown evidence" -> the overlay fails closed.
        self.macro_state = macro_state
        # SPEC-W1-10 gap 4: a pass whose rolling 24h breaker could not be
        # evaluated may never increase exposure.
        self.degraded = degraded
        # SPEC-W2-05: the post-entry-pass treasury sweep plan (None until the
        # sweep helper runs). Holds carry the exact reason no order was placed.
        self.sweep_plan: object | None = None
        # SPEC-W1-10 / SPEC-W1-13 rolling-window telemetry for this pass. The
        # breaker overwrites both before any symbol is processed; the defaults
        # are the conservative side so a harness-built pass can never *claim* a
        # complete window it did not verify (``rolling_pnl_unknown`` = no
        # evidence yet) while still permitting the harness's own explicit flows.
        self.rolling_window_complete: bool = True
        self.rolling_pnl_unknown: bool = True
        self.ledger = _ProjectedLedger(snapshot, policy, degraded=degraded)
        self.telemetry = _PassTelemetry()
        self._bar_cache: dict[str, object] = {}
        self._pending_sell_qty: dict[str, float] = {}

    def mark_degraded(self, reason: str | None) -> None:
        """Attach a degraded reason mid-pass: deny every increasing order.

        Used by the circuit breaker, which evaluates the rolling 24h window
        immediately after the pass context exists (a fresh anchor must never
        enable new buys) but may ``sys.exit(1)`` before the pass runs.
        """
        self.degraded = reason
        self.ledger.degraded = reason

    def pending_sell_qty(self, symbol: str) -> float:
        """SELL quantity reserved by earlier decisions in this same pass."""
        return self._pending_sell_qty.get(_norm_key(symbol), 0.0)

    def reserve_sell(self, symbol: str, qty: float) -> None:
        """Reserve a reduction so a later symbol pass cannot resell it."""
        key = _norm_key(symbol)
        self._pending_sell_qty[key] = self._pending_sell_qty.get(key, 0.0) + float(qty)

    def get_bars(self, symbol: str, lookback_days: int):
        """Pass-local cache: each symbol's bars are fetched at most once per pass."""
        if symbol in self._bar_cache:
            return self._bar_cache[symbol]
        bars = fetch_bars(symbol, lookback_days=lookback_days)
        self._bar_cache[symbol] = bars
        return bars


def build_processing_universe(active_targets, snapshot, fifo_inv) -> list[str]:
    """
    active target symbols  UNION  broker-held symbols  UNION  FIFO-held symbols.

    Deduplicated by normalized key, with the active-target form preferred so a
    target's canonical symbol (e.g. BTC/USD) wins over a broker form (BTCUSD).
    Held positions/hedges remain visible for reconciliation and exit handling;
    the configured cap applies ONLY to active targets (already enforced upstream).

    SPEC-W2-02 / FBOT-03b: while ``config.CRYPTO_SPOT_EXECUTION_ENABLED`` is
    false, UNHELD crypto targets are excluded from the legacy order path, so the
    retired 1-hour market-order loop cannot run at all. HELD crypto symbols stay
    in the universe on purpose: excluding them would strand a pre-existing
    position with no exit (reductions must always remain possible).
    """
    crypto_enabled = crypto_spot_execution_enabled()

    held: list[str] = []
    for pos in getattr(snapshot, "positions", []):
        sym = getattr(pos, "symbol", None)
        if sym:
            held.append(str(sym))
    try:
        held.extend(fifo_inv.positions().keys())
    except Exception as exc:  # noqa: BLE001 -- inventory read must not crash startup
        print(f"[loop] Could not read FIFO inventory: {exc}")
    held_keys = {_norm_key(sym) for sym in held}

    processing: list[str] = []
    seen: set[str] = set()
    for sym in active_targets:
        key = _norm_key(sym)
        if key in seen:
            continue
        if _is_treasury_symbol(sym):
            if key not in _TREASURY_EXCLUSION_LOGGED:
                _TREASURY_EXCLUSION_LOGGED.add(key)
                print(
                    f"[loop] {sym}: treasury sweep symbol; excluded from the "
                    "strategy order universe (src/treasury_sweep.py owns it)."
                )
            continue
        if not crypto_enabled and is_crypto_asset(sym) and key not in held_keys:
            # Once per symbol per process: the posture is a startup fact, not a
            # per-pass log line.
            if key not in _CRYPTO_EXCLUSION_LOGGED:
                _CRYPTO_EXCLUSION_LOGGED.add(key)
                print(
                    f"[loop] {sym}: crypto spot execution disabled (FBOT-03b); "
                    "excluded from the legacy order universe."
                )
            continue
        seen.add(key)
        processing.append(sym)
    for sym in held:
        key = _norm_key(sym)
        if key in seen:
            continue
        if _is_treasury_symbol(sym):
            if key not in _TREASURY_EXCLUSION_LOGGED:
                _TREASURY_EXCLUSION_LOGGED.add(key)
                print(
                    f"[loop] {sym}: treasury sweep symbol; excluded from the "
                    "strategy order universe (src/treasury_sweep.py owns it)."
                )
            continue
        seen.add(key)
        processing.append(sym)
    return processing


def _hardened_buy(broker, ticker, price, pass_ctx, prob_up: float | None = None) -> None:
    """Guarded buy honoring the trusted snapshot and projected risk gate."""
    snap = pass_ctx.snapshot
    telem = pass_ctx.telemetry

    # SPEC-W2-02 / FBOT-03b: single choke point for every hardened ENTRY.
    # Refusing crypto here also covers the macro-overlay hedge and the Gardener
    # top-up (which submits its own order) even if a caller forgot its own gate.
    if is_crypto_asset(ticker) and not crypto_spot_execution_enabled():
        telem.skip("crypto_spot_disabled")
        print(
            f"[loop] {ticker}: crypto spot execution disabled (FBOT-03b); "
            "entry refused."
        )
        return

    if not (snap.positions_ok and snap.open_orders_ok):
        telem.skip("broker_truth_unknown")
        print(f"[loop] {ticker}: broker position/order truth unknown, blocking buy.")
        return
    if not snap.equity_ok:
        telem.skip("unknown_equity_blocks_buy")
        print(f"[loop] {ticker}: equity unknown, blocking exposure increase.")
        return
    if pass_ctx.degraded:
        telem.skip("degraded_breaker_pass")
        print(
            f"[loop] {ticker}: degraded pass ({pass_ctx.degraded}), blocking "
            f"exposure increase."
        )
        return
    if price is None or price <= 0:
        telem.skip("invalid_price")
        print(f"[loop] {ticker}: invalid price, skip buy.")
        return
    if pass_ctx.ledger.is_long(ticker):
        telem.skip("already_long")
        print(f"[loop] {ticker}: already long, holding.")
        return

    cap = resolve_position_cap(pass_ctx.policy, pass_ctx.ledger.equity)

    # Gardener sizing: conviction x mood x inverse-vol (falls back to flat cap
    # on any degenerate input; hard cap never exceeded).
    bars_for_size = pass_ctx.get_bars(ticker, lookback_days=30)
    sized = _determine_position_size(
        ticker, cap=cap, prob_up=prob_up,
        sentiment_report=pass_ctx.sentiment, bars=bars_for_size,
    )
    sized_cap = min(float(cap), float(sized["notional"]))
    print(
        f"[size] {ticker}: cap=${cap:.2f} P={prob_up} conv={sized['conviction_mult']} "
        f"mood={sized['sentiment_mult']} vol={sized['vol']} invvol={sized['invvol_mult']} "
        f"-> sized=${sized_cap:.2f}"
    )

    # Fractionability pre-check: some inverse ETFs reject fractional quantities
    # outright (Alpaca 40310000). Size in WHOLE shares for those, and skip when
    # even one share exceeds the sized budget. Unknown -> legacy fractional sizing.
    frac_fn = getattr(broker, "is_fractionable", None)
    fractionable = None
    if callable(frac_fn):
        try:
            fractionable = frac_fn(ticker)
        except Exception:  # noqa: BLE001 -- unknown stays unknown
            fractionable = None

    if fractionable is False:
        qty = float(int(sized_cap // price)) if price > 0 else 0.0
        if qty < 1:
            telem.skip("non_fractionable_too_expensive")
            print(
                f"[loop] {ticker}: non-fractionable and 1 share "
                f"({price:.2f}) exceeds sized budget ({sized_cap:.2f}); skipping buy."
            )
            return
        print(f"[loop] {ticker}: non-fractionable -> whole-share sizing ({qty:.0f} sh).")
    else:
        qty = clamp_position_size(sized_cap, price, max_notional=cap)

    order_notional = qty * price
    ok, reason = pass_ctx.ledger.check_buy(ticker, order_notional, price)
    if not ok:
        telem.skip(reason)
        print(f"[loop] {ticker}: pre-trade risk gate rejected buy ({reason}).")
        return

    if broker.submit_market_order(ticker, qty, "buy"):
        pass_ctx.ledger.reserve_buy(ticker, order_notional)
        _record_order_ack(broker, ticker, "buy", price, qty)
        telem.submitted += 1
        # SPEC-W2-05: remember this pass's cash commitment for the sweep reserve.
        telem.submitted_buy_notional += order_notional
        # Sizing notebook: decomposition of this order (stats engine).
        _log_sizing({
            "ts": datetime.now(timezone.utc).isoformat(),
            "symbol": str(ticker).upper(), "mode": "new_buy",
            "cap": sized["cap"], "prob": prob_up,
            "conviction_mult": sized["conviction_mult"],
            "sentiment_mult": sized["sentiment_mult"], "vol": sized["vol"],
            "invvol_mult": sized["invvol_mult"],
            "sized_notional": sized["notional"],
            "current_notional": 0.0,
            "taken_notional": round(order_notional, 2),
        })
        # Ever-target registry: strategist review stays authorized for this
        # symbol even after weekly pool churn drops it from active targets.
        _record_target_origin(ticker)


def _unexpressible_hedges(broker, pass_ctx) -> set[str]:
    """Candidates that cannot be expressed at the current position cap.

    Tier-aware candidate filter: a hedge that cannot currently be expressed
    (non-fractionable with 1 share > position cap) is excluded BEFORE
    correlation ranking, so the runner-up gets selected instead of a guaranteed
    broker rejection. Fractionability comes from the broker's cached asset
    lookup; unknown -> not excluded (order-time guards still apply).
    """
    exclude: set[str] = set()
    frac_fn = getattr(broker, "is_fractionable", None)
    if callable(frac_fn):
        cap = resolve_position_cap(pass_ctx.policy, pass_ctx.ledger.equity)
        for cand in config.INVERSE_SAFE_LIST:
            try:
                if frac_fn(cand) is False:
                    # Definitively non-fractionable: expressable only if one
                    # whole share fits inside the position cap.
                    bars = pass_ctx.get_bars(
                        cand, lookback_days=config.HEDGE_CORR_LOOKBACK_DAYS
                    )
                    price = (
                        float(bars["close"].iloc[-1])
                        if bars is not None and not getattr(bars, "empty", True)
                        else None
                    )
                    if price is None or price > cap:
                        exclude.add(cand.upper())
            except Exception:  # noqa: BLE001 -- unknown stays unknown
                continue
    return exclude


def _hardened_pivot(symbol, broker, pass_ctx) -> HedgeOverlayDecision:
    """Hardened wrapper around the macro-overlay guard (SPEC-W2-01).

    Renamed conceptually from the retired Active Pivot: this is NOT a reaction
    to weak sentiment. It executes an inverse hedge only when the overlay flag is
    on, the pass carries a confirmed RISK_OFF macro state, the correlation bound
    holds and the net edge clears the all-in round-trip cost. Records pair
    provenance on a successful submission so unwind/rotation still applies.
    """
    return _apply_macro_hedge_overlay(
        symbol,
        broker,
        pass_ctx=pass_ctx,
        exclude=_unexpressible_hedges(broker, pass_ctx),
        record_pair=True,
    )


def _hardened_sell(broker, symbol, price, pass_ctx) -> None:
    """Verified full exit; long-only, never opens a short."""
    snap = pass_ctx.snapshot
    telem = pass_ctx.telemetry
    if not snap.positions_ok:
        telem.skip("positions_unknown_no_sell")
        print(f"[loop] {symbol}: position truth unknown, cannot prove reduction.")
        return
    held_qty = pass_ctx.ledger.held_quantity(symbol)
    if held_qty <= 0:
        telem.skip("flat_nothing_to_sell")
        print(f"[loop] {symbol}: flat, nothing to sell.")
        return
    sell_qty = _bounded_sell_qty(pass_ctx, symbol, held_qty)
    if sell_qty <= 0:
        telem.skip("reduction_already_reserved")
        print(f"[loop] {symbol}: held quantity already fully reserved for exit.")
        return
    if broker.submit_market_order(symbol, sell_qty, "sell"):
        pass_ctx.reserve_sell(symbol, sell_qty)
        _record_order_ack(broker, symbol, "sell", price, sell_qty)
        pass_ctx.ledger.apply_sell(symbol, sell_qty, price)
        telem.submitted += 1


def _universe_file_fingerprint() -> tuple[int, int] | None:
    """(mtime_ns, size) of the active-universe file; None when absent."""
    path = os.environ.get("FINANCEBOT_UNIVERSE_FILE") or config.ACTIVE_UNIVERSE_PATH
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _maybe_refresh_universe(
    policy, active_targets: list[str], active_target_keys: set[str], state: dict
) -> tuple[object, list[str], set[str], bool]:
    """
    Mid-run universe refresh: when active_universe.json changes on disk since
    the last resolution, re-resolve targets and slots BETWEEN passes. The
    "resolved once" determinism holds *within* each pass; only the boundary
    between passes can evolve -- so Sunday curation self-applies within one
    loop pass, no restart. Fail-conservative: any refresh error keeps the old
    set (and the fingerprint is consumed so a broken file is not re-litigated
    every pass).
    """
    fp = _universe_file_fingerprint()
    if fp is None or fp == state.get("fingerprint"):
        state["fingerprint"] = fp
        return policy, active_targets, active_target_keys, False

    try:
        new_targets = resolve_live_universe()
    except UniverseError as exc:
        print(f"[universe] refresh FAILED ({exc}); keeping previous targets.")
        state["fingerprint"] = fp
        return policy, active_targets, active_target_keys, False

    new_keys = {_norm_key(sym) for sym in new_targets}
    if config.SLOTS_FOLLOW_UNIVERSE:
        import dataclasses

        policy = dataclasses.replace(policy, max_open_positions=len(new_targets))
    old_keys = set(active_target_keys)
    added = sorted(new_keys - old_keys)
    removed = sorted(old_keys - new_keys)
    print(
        f"[universe] REFRESHED -> {len(new_targets)} targets "
        f"(slots={policy.max_open_positions}) added={added} removed={removed}"
    )
    state["fingerprint"] = fp
    return policy, new_targets, new_keys, True


def _record_target_origin(symbol: str) -> None:
    """Register a symbol as ever-target on a successful direct buy, so the
    strategist can review it later even if weekly pool churn drops it."""
    try:
        pairs, stamps, origins = _load_hedge_pairs()
        key = str(symbol).upper()
        if key not in origins:
            origins.add(key)
            _save_hedge_pairs(pairs, stamps, origins)
    except Exception as exc:  # noqa: BLE001
        print(f"[pairs] origin registration failed for {symbol}: {exc}")


def _has_pending_exit(snapshot, symbol: str) -> bool:
    """True when an open SELL order already exists for this symbol."""
    if not getattr(snapshot, "open_orders_ok", False):
        return False
    want = _norm_key(symbol)
    for order in getattr(snapshot, "open_orders", []) or []:
        if (
            _norm_key(getattr(order, "symbol", "")) == want
            and str(getattr(order, "side", "")).lower().startswith("s")
        ):
            return True
    return False


def _pending_sell_qty(snapshot, symbol: str) -> float:
    """Open SELL quantity reserved for this symbol in the current snapshot."""
    if not getattr(snapshot, "open_orders_ok", False):
        return 0.0
    want = _norm_key(symbol)
    total = 0.0
    for order in getattr(snapshot, "open_orders", []) or []:
        if _norm_key(getattr(order, "symbol", "")) != want:
            continue
        if "s" not in str(getattr(order, "side", "")).lower():
            continue
        qty = _num(getattr(order, "qty", None))
        if qty is not None and qty > 0:
            total += qty
    return total


def _bounded_sell_qty(pass_ctx, symbol: str, requested: float) -> float:
    """Clamp a reduction to fresh held quantity minus already-reserved sells."""
    held = pass_ctx.ledger.held_quantity(symbol)
    reserved = _pending_sell_qty(pass_ctx.snapshot, symbol)
    reserved += pass_ctx.pending_sell_qty(symbol)
    return max(0.0, min(float(requested), held - reserved))


# ---------------------------------------------------------------------------
# On-call long-horizon strategist (stale-conviction exit consultation)
# ---------------------------------------------------------------------------
# When a held TARGET goes stale (>= STALE_EXIT_DAYS) AND conviction-dead
# (P(up) inside the dead zone), an on-call strategist performs a DEEP
# research pass -- 30-day news trajectory, FRED macro regime, long-horizon
# quant stats -- and rules KEEP or DISCARD. Deliberately NOT a daily news
# glance: the verdict must weigh the story arc and long-term potential
# against short-term boredom.
#
# Defaults: KEEP on any failure (purge is the aggressive act), one consult
# per symbol per calendar day (verdict cache), re-consulted daily while the
# position stays purge-eligible.


def _load_verdicts(path: str | None = None) -> dict[str, dict]:
    import json

    path = path or config.STRATEGIST_VERDICTS_PATH
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                return {str(k).upper(): dict(v) for k, v in (json.load(fh) or {}).items()}
    except Exception as exc:  # noqa: BLE001 -- corrupt cache -> fresh
        print(f"[strategist] unreadable verdict cache {path}: {exc}")
    return {}


def _save_verdicts(verdicts: dict[str, dict], path: str | None = None) -> None:
    import json
    import tempfile

    path = path or config.STRATEGIST_VERDICTS_PATH
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory or ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(verdicts, fh, indent=2)
            os.replace(tmp, path)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    except Exception as exc:  # noqa: BLE001
        print(f"[strategist] failed to persist verdicts: {exc}")


def _position_age_days(symbol: str, *, now: datetime | None = None) -> float | None:
    """
    Days since the most recent BUY of this symbol, from trades_log.csv (the
    legacy book of record). None when no open-origined buy exists.
    """
    import csv as _csv

    path = config.TRADES_LOG_PATH
    now = now or datetime.now(timezone.utc)
    last_buy: datetime | None = None
    try:
        if not os.path.exists(path):
            return None
        with open(path, "r", newline="", encoding="utf-8") as fh:
            for row in _csv.DictReader(fh):
                if (
                    str(row.get("ticker", "")).upper() == str(symbol).upper()
                    and str(row.get("side", "")).lower() == "buy"
                ):
                    try:
                        ts = datetime.fromisoformat(str(row.get("timestamp", "")))
                    except ValueError:
                        continue
                    if last_buy is None or ts > last_buy:
                        last_buy = ts
    except Exception as exc:  # noqa: BLE001
        print(f"[strategist] age lookup failed for {symbol}: {exc}")
        return None
    if last_buy is None:
        return None
    if last_buy.tzinfo is None:
        last_buy = last_buy.replace(tzinfo=timezone.utc)
    return (now - last_buy).total_seconds() / 86400.0


def _build_research_file(
    symbol: str,
    *,
    held_days: float,
    prob_up: float,
    sentiment_report: dict,
    now: datetime,
    http_get=None,
    fetcher=None,
    macro_connector=None,
) -> dict:
    """
    Deep-research file for strategist consults and re-entry negotiations:
    long-horizon quant stats (400d bars), FRED macro regime, and a 30-day
    dated news trajectory. Every layer degrades independently to {}.
    """
    today = now.date().isoformat()
    key = str(symbol).upper()

    long_stats: dict = {}
    try:
        fetch = fetcher or __import__("src.data", fromlist=["fetch_bars"]).fetch_bars
        bars = fetch(symbol, lookback_days=400)
        if bars is not None and not getattr(bars, "empty", True):
            close = bars["close"].astype("float64")
            for name, span in (("ret_20d", 20), ("ret_60d", 60), ("ret_126d", 126), ("ret_252d", 252)):
                if len(close) > span:
                    long_stats[name] = round(float(close.iloc[-1] / close.iloc[-1 - span] - 1.0) * 100, 2)
            daily = close.pct_change().dropna()
            if len(daily) >= 20:
                long_stats["ann_vol_pct"] = round(float(daily.tail(20).std(ddof=1) * (252 ** 0.5)) * 100, 2)
            if len(close) >= 60:
                long_stats["drawdown_60d_pct"] = round(float(close.iloc[-1] / close.tail(60).max() - 1.0) * 100, 2)
    except Exception as exc:  # noqa: BLE001
        print(f"[strategist] long stats unavailable for {symbol}: {exc}")

    news_items: list = []
    try:
        from src import news as news_mod

        news_items = news_mod.fetch_symbol_news(
            symbol,
            lookback_days=min(30, max(int(held_days) + 5, 10)),
            max_items=15,
            now=now,
            **({"http_get": http_get} if http_get else {}),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[strategist] news trajectory unavailable for {symbol}: {exc}")

    macro: dict = {}
    try:
        from src.macro import FredConnector

        macro_connector = macro_connector or FredConnector()
        recs = macro_connector.fetch_series(
            series_ids=("DGS2", "DGS10", "CPIAUCSL", "FEDFUNDS"),
            start=now - timedelta(days=400),
            end=now,
        )
        series: dict[str, list[tuple[datetime, float]]] = {}
        for r in recs:
            try:
                series.setdefault(r.entity_id, []).append((r.event_time, float(r.value)))
            except (TypeError, ValueError):
                continue
        for ent, pts in series.items():
            pts.sort()
            macro[ent] = pts[-1][1]
    except Exception as exc:  # noqa: BLE001
        macro = {"note": f"macro unavailable: {exc}"}

    return {
        "as_of": today,
        "position": {
            "symbol": key,
            "held_days": round(float(held_days), 1),
            "prob_up_today": round(float(prob_up), 3),
            "sentiment_score_today": _sentiment_score(sentiment_report, symbol),
        },
        "long_horizon_stats": long_stats,
        "macro": macro,
        "news_trajectory": [
            {"age_days": round(it.age_days(now), 1), "title": it.title}
            for it in news_items
        ],
    }


# ---------------------------------------------------------------------------
# The Gardener: continuous position sizing
# ---------------------------------------------------------------------------
# Every order and every holding is sized by merit, not flat:
#     notional = cap x conviction_mult x sentiment_mult x invvol_mult
#     clamped to [SIZE_MIN_FRACTION x cap, cap]
# Conviction: P(up) 0.58->0.60 ... 0.70+->1.00 (pivot hedges: fixed 0.75)
# Mood: card 5->0.80 ... 10->1.00, missing->0.90
# Inverse-vol: clamp(20% / realized 30d vol, 0.33, 3.00)
# The Gardener re-evaluates held positions every pass: TOP-UP undersized
# active targets, TRIM oversized ones (hedges included -- they are
# investments, not insurance), sweep crumbs after deliberate exits.
# Never throws away a whole position; never exceeds the cap; fail-safe to
# previous behavior on any degenerate input.


def _daily_vol_annualized(bars) -> float | None:
    """30d annualized vol from a bar frame's close; None when unusable."""
    try:
        import pandas as _pd

        if bars is None or getattr(bars, "empty", True):
            return None
        close = bars["close"].astype("float64")
        idx = close.index
        if isinstance(idx, _pd.DatetimeIndex):
            idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
            close = close.set_axis(idx)
            daily = close.resample("1D").last().pct_change().dropna()
        else:
            daily = close.pct_change().dropna()
        if len(daily) < 5:
            return None
        vol = float(daily.tail(30).std(ddof=1) * (252 ** 0.5))
        return vol if (vol == vol and vol > 0) else None
    except Exception:  # noqa: BLE001
        return None


def _determine_position_size(
    symbol: str,
    *,
    cap: float,
    prob_up: float | None = None,
    sentiment_report: dict | None = None,
    bars=None,
) -> dict:
    """
    Compute the sized notional for one order/holding. Pure + deterministic.
    Returns a decomposition dict; never raises -- any degenerate input falls
    back toward the flat cap (fail-safe).
    """
    mode = str(getattr(config, "SIZING_MODE", "conviction_vol"))
    result = {
        "symbol": str(symbol).upper(),
        "mode": mode,
        "cap": round(float(cap), 2),
        "conviction_mult": 1.0,
        "sentiment_mult": 1.0,
        "invvol_mult": 1.0,
        "vol": None,
        "notional": float(cap),
    }
    if mode == "flat" or not (float(cap) > 0):
        return result

    # Conviction (own P; pivot hedges carry a fixed mid conviction).
    if prob_up is None:
        conv = float(getattr(config, "SIZE_HEDGE_CONVICTION", 0.75))
    else:
        lo_p = float(getattr(config, "SIZE_CONVICTION_P_LOW", 0.58))
        hi_p = float(getattr(config, "SIZE_CONVICTION_P_HIGH", 0.70))
        frac = (float(prob_up) - lo_p) / max(hi_p - lo_p, 1e-9)
        conv = 0.60 + max(0.0, min(1.0, frac)) * 0.40
    result["conviction_mult"] = round(conv, 3)

    # Mood factor.
    score = _sentiment_score(sentiment_report or {}, symbol)
    if score is None:
        sent = float(getattr(config, "SIZE_SENTIMENT_MISSING", 0.90))
    else:
        floor = float(getattr(config, "SIZE_SENTIMENT_FLOOR", 0.80))
        sent = floor + max(0.0, min(1.0, (float(score) - 5.0) / 5.0)) * (1.0 - floor)
    result["sentiment_mult"] = round(sent, 3)

    # Inverse realized vol.
    vol = _daily_vol_annualized(bars)
    if vol is None:
        inv = 1.0
    else:
        result["vol"] = round(vol, 4)
        lo = float(getattr(config, "SIZE_VOL_MULT_LOW", 0.33))
        hi = float(getattr(config, "SIZE_VOL_MULT_HIGH", 3.0))
        ref = float(getattr(config, "SIZE_REF_VOL_ANNUAL", 0.20))
        inv = max(lo, min(hi, ref / vol))
    result["invvol_mult"] = round(inv, 3)

    notional = float(cap) * conv * sent * inv
    floor = float(cap) * float(getattr(config, "SIZE_MIN_FRACTION", 0.15))
    notional = max(floor, min(float(cap), notional))
    result["notional"] = round(notional, 2)
    return result


def _load_resize_state(path: str | None = None) -> dict:
    import json

    path = path or config.RESIZE_STATE_PATH
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh) or {}
    except Exception as exc:  # noqa: BLE001
        print(f"[gardener] unreadable resize state {path}: {exc}")
    return {"cooldown": {}, "no_action_log": {}}


def _save_resize_state(state: dict, path: str | None = None) -> None:
    import json
    import tempfile

    path = path or config.RESIZE_STATE_PATH
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory or ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2)
            os.replace(tmp, path)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    except Exception as exc:  # noqa: BLE001
        print(f"[gardener] failed to persist resize state: {exc}")


def _log_sizing(row: dict, path: str | None = None) -> None:
    """Append one decomposition row to the sizing notebook (stats engine)."""
    import csv as _csv

    path = path or config.SIZING_LOG_PATH
    columns = [
        "ts", "symbol", "mode", "cap", "prob", "conviction_mult",
        "sentiment_mult", "vol", "invvol_mult", "sized_notional",
        "current_notional", "taken_notional",
    ]
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        exists = os.path.exists(path) and os.path.getsize(path) > 0
        with open(path, "a", newline="", encoding="utf-8") as fh:
            writer = _csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
            if not exists:
                writer.writeheader()
            writer.writerow({c: row.get(c, "") for c in columns})
    except Exception as exc:  # noqa: BLE001
        print(f"[gardener] sizing log failed: {exc}")


def _strategist_consult(
    symbol: str,
    *,
    held_days: float,
    prob_up: float,
    sentiment_report: dict,
    transport=None,
    http_get=None,
    fetcher=None,
    macro_connector=None,
    now: datetime | None = None,
    verdicts_path: str | None = None,
) -> tuple[str, str]:
    """
    Deep-research verdict for one purge-eligible position: (decision, reason).

    decision ∈ {"keep", "discard"}; any failure defaults to "keep".
    Cached once per symbol per calendar day (with model confidence).
    """
    from datetime import timezone as _tz

    now = now or datetime.now(_tz.utc)
    today = now.date().isoformat()
    key = str(symbol).upper()

    verdicts = _load_verdicts(verdicts_path)
    cached = verdicts.get(key)
    if cached and str(cached.get("date")) == today:
        return str(cached.get("decision", "keep")), str(cached.get("reason", "cached"))

    research = _build_research_file(
        symbol,
        held_days=held_days,
        prob_up=prob_up,
        sentiment_report=sentiment_report,
        now=now,
        http_get=http_get,
        fetcher=fetcher,
        macro_connector=macro_connector,
    )

    system = (
        "You are the long-horizon strategist for a micro-size systematic "
        "trader. A position has gone STALE: held a long time with dead "
        "short-term momentum (that is why you are consulted). Your job is to "
        "judge LONG-TERM potential, not today's tape: weigh the 30-day news "
        "TRAJECTORY (how the story evolves), the macro regime, and the "
        "long-horizon statistics. A quiet week does not justify discarding a "
        "position with an intact long-term thesis; a deteriorating story "
        "justifies exit even if the quiet looks calm. Cite specific dated "
        "headlines or data in your reason. Respond STRICT JSON only: "
        '{"decision": "keep"|"discard", "confidence": <0-1>, "reason": '
        '"<=25 words"}.'
    )
    user = json.dumps(research)

    try:
        from curate_universe import _gemini_select

        out = _gemini_select(system, user, transport=transport)
    except Exception as exc:  # noqa: BLE001 -- fail-closed toward holding
        print(f"[strategist] consult failed for {symbol}: {exc}; defaulting KEEP.")
        decision, reason = "keep", "strategist unavailable"
        _cache_verdict(verdicts, key, today, decision, reason, verdicts_path)
        return decision, reason

    decision = str(out.get("decision", "keep")).strip().lower()
    if decision not in ("keep", "discard"):
        decision = "keep"
    reason = str(out.get("reason", ""))[:200]
    try:
        confidence = float(out.get("confidence"))
        if not (confidence == confidence and abs(confidence) != float("inf")):
            confidence = None
    except (TypeError, ValueError):
        confidence = None
    _cache_verdict(verdicts, key, today, decision, reason, verdicts_path, confidence)
    return decision, reason


def _strategist_negotiate_reentry(
    symbol: str,
    *,
    discard_verdict: dict,
    prob_up: float,
    sentiment_report: dict,
    transport=None,
    now: datetime | None = None,
) -> tuple[str, str]:
    """
    Real-time strategist negotiation: the model wants to re-enter a symbol
    the strategist DISCARDED earlier today. The strategist re-researches with
    fresh data and rules ALLOW (short-horizon evidence wins) or UPHELD
    (long-term concerns stand; entry blocked). Failure defaults to uphold.
    """
    from datetime import timezone as _tz

    now = now or datetime.now(_tz.utc)
    research = _build_research_file(
        symbol, held_days=0.0, prob_up=prob_up,
        sentiment_report=sentiment_report, now=now,
    )
    research["negotiation"] = {
        "morning_verdict": {
            "decision": discard_verdict.get("decision"),
            "confidence": discard_verdict.get("confidence"),
            "reason": discard_verdict.get("reason", ""),
        },
        "current_model_signal": {"prob_up": round(float(prob_up), 3)},
 "model_disagreement": "the model fired a BUY against your morning DISCARD; judge on fresh evidence only",
    }

    system = (
        "You are the long-horizon strategist for a micro-size systematic "
        "trader. Earlier TODAY you ruled DISCARD on this symbol (verdict "
        "included below). Since then, the short-horizon model has fired a BUY "
        "signal and wants to re-enter. Re-examine the fresh research file "
        "(news trajectory, macro, long-horizon stats): does new evidence "
        "genuinely weaken your morning concerns, or do they stand? Be "
        "conservative: only allow when the morning concerns are credibly "
        "addressed. Respond STRICT JSON only: "
        '{"decision": "allow"|"uphold", "confidence": <0-1>, "reason": '
        '"<=25 words"}.'
    )
    user = json.dumps(research)

    try:
        from curate_universe import _gemini_select

        out = _gemini_select(system, user, transport=transport)
    except Exception as exc:  # noqa: BLE001 -- fail-closed toward upholding
        print(f"[strategist] re-entry negotiation failed for {symbol}: {exc}")
        return "uphold", "strategist unavailable"

    decision = str(out.get("decision", "uphold")).strip().lower()
    if decision not in ("allow", "uphold"):
        decision = "uphold"
    reason = str(out.get("reason", ""))[:200]
    return decision, reason


def _reentry_negotiation_ok(
    symbol: str, *, prob_up: float, pass_ctx, now: datetime
) -> bool:
    """
    True when a direct BUY may proceed. When a same-day DISCARD verdict exists
    for the symbol, ONE negotiation decides for the rest of the day:
    allow -> entry proceeds; uphold -> entries blocked until tomorrow.
    No same-day discard (or feature off) -> True.
    """
    if not getattr(config, "STRATEGIST_REENTRY_NEGOTIATION", True):
        return True
    key = str(symbol).upper()
    today = now.date().isoformat()

    verdicts = _load_verdicts()
    v = verdicts.get(key)
    if not v or str(v.get("date")) != today or str(v.get("decision")) != "discard":
        return True

    re_entry = v.get("reentry") or {}
    if re_entry.get("date") == today and re_entry.get("decision") in ("allow", "uphold"):
        if re_entry["decision"] == "allow":
            return True
        print(f"[strategist] {key}: re-entry blocked (morning DISCARD upheld, cached).")
        return False

    decision, reason = _strategist_negotiate_reentry(
        symbol, discard_verdict=v, prob_up=prob_up,
        sentiment_report=pass_ctx.sentiment, now=now,
    )
    verdicts = _load_verdicts()
    entry = verdicts.setdefault(key, {})
    entry["reentry"] = {"date": today, "decision": decision, "reason": reason}
    _save_verdicts(verdicts)

    if decision == "allow":
        print(f"[strategist] {key}: re-entry ALLOWED ({reason}).")
        return True
    print(f"[strategist] {key}: re-entry UPHELD -- entry blocked ({reason}).")
    return False


def _resize_cooldown_ok(key: str, state: dict, now: datetime) -> bool:
    """Hand-off rule: no second resize of this symbol within the cooldown."""
    last = (state.get("cooldown") or {}).get(key)
    if not last:
        return True
    try:
        ts = datetime.fromisoformat(str(last))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (now - ts).total_seconds() >= float(config.RESIZE_COOLDOWN_SECONDS)
    except (TypeError, ValueError):
        return True


def _resize_mark(key: str, state: dict, now: datetime) -> None:
    state.setdefault("cooldown", {})[key] = now.isoformat()


def _resize_buy(
    broker, symbol: str, price: float, pass_ctx, notional: float, *, mode: str,
    is_fractionable: bool | None, state: dict, now: datetime,
) -> bool:
    """Gardener top-up: gate-checked buy of `notional` more of a held symbol."""
    telem = pass_ctx.telemetry
    # SPEC-W2-02 / FBOT-03b: a top-up is an ENTRY (exposure increase), so the
    # crypto spot posture applies exactly as it does to a fresh buy.
    if is_crypto_asset(symbol) and not crypto_spot_execution_enabled():
        telem.skip("crypto_spot_disabled")
        print(
            f"[gardener] {symbol}: crypto spot execution disabled (FBOT-03b); "
            "top-up refused."
        )
        return False
    if not (pass_ctx.snapshot.positions_ok and pass_ctx.snapshot.open_orders_ok):
        telem.skip("broker_truth_unknown")
        return False
    if not pass_ctx.snapshot.equity_ok:
        telem.skip("unknown_equity_blocks_buy")
        return False
    if pass_ctx.degraded:
        telem.skip("degraded_breaker_pass")
        return False
    if not (price > 0):
        telem.skip("invalid_price")
        return False

    if is_fractionable is False:
        qty = float(int(notional // price))
        if qty < 1:
            telem.skip("non_fractionable_too_expensive")
            return False
    else:
        qty = math.floor((notional / price) * 1_000_000) / 1_000_000
    if qty <= 0:
        telem.skip("zero_qty")
        return False

    add_notional = qty * price
    ok, reason = pass_ctx.ledger.check_buy(symbol, add_notional, price)
    if not ok:
        telem.skip(reason)
        print(f"[gardener] {symbol}: top-up rejected by risk gate ({reason}).")
        return False

    if broker.submit_market_order(symbol, qty, "buy"):
        pass_ctx.ledger.reserve_buy(symbol, add_notional)
        _record_order_ack(broker, symbol, "buy", price, qty)
        telem.submitted += 1
        # SPEC-W2-05: a Gardener top-up is a cash commitment too.
        telem.submitted_buy_notional += add_notional
        _resize_mark(str(symbol).upper(), state, now)
        print(f"[gardener] {symbol}: TOP-UP {qty} @ {price:.2f} (~${add_notional:.2f}).")
        return True
    return False


def _resize_sell(
    broker, symbol: str, price: float, pass_ctx, sell_qty: float, *, mode: str,
    state: dict, now: datetime,
) -> bool:
    """Gardener trim/crumb: gate-respecting partial sell of held quantity."""
    telem = pass_ctx.telemetry
    if not pass_ctx.snapshot.positions_ok:
        telem.skip("positions_unknown_no_sell")
        return False
    held = pass_ctx.ledger.held_quantity(symbol)
    sell_qty = _bounded_sell_qty(pass_ctx, symbol, sell_qty)
    if sell_qty <= 1e-4:
        return False
    if broker.submit_market_order(symbol, sell_qty, "sell"):
        pass_ctx.reserve_sell(symbol, sell_qty)
        _record_order_ack(broker, symbol, "sell", price, sell_qty)
        pass_ctx.ledger.apply_sell(symbol, sell_qty, price)
        telem.submitted += 1
        _resize_mark(str(symbol).upper(), state, now)
        print(f"[gardener] {symbol}: TRIM {sell_qty} @ {price:.2f} (mode={mode}).")
        return True
    return False


def _gardener_resize(
    symbol: str, *, prob_up: float, price: float, pass_ctx, broker, now: datetime,
    verdicts_path: str | None = None, state_path: str | None = None,
    log_path: str | None = None,
) -> None:
    """Continuous re-evaluation of ONE held non-hedge position."""
    telem = pass_ctx.telemetry
    key = str(symbol).upper()
    state = _load_resize_state(state_path)
    if not _resize_cooldown_ok(key, state, now):
        return

    cap = resolve_position_cap(pass_ctx.policy, pass_ctx.ledger.equity)
    bars = pass_ctx.get_bars(symbol, lookback_days=30)
    sized = _determine_position_size(
        symbol, cap=cap, prob_up=prob_up,
        sentiment_report=pass_ctx.sentiment, bars=bars,
    )
    held = pass_ctx.ledger.held_quantity(symbol)
    current = abs(held * price) if price > 0 else 0.0
    target = float(sized["notional"])
    is_target = key in {str(t).upper() for t in (pass_ctx.active_target_keys or set())}

    verdicts = _load_verdicts(verdicts_path)
    v = verdicts.get(key) or {}
    discarded_today = (
        str(v.get("date")) == now.date().isoformat()
        and str(v.get("decision")) == "discard"
    )

    # Crumb sweep: a deliberately exited name left unfilled dust behind.
    if discarded_today and 0 < current <= float(config.RESIZE_MIN_NOTIONAL):
        if _resize_sell(broker, symbol, price, pass_ctx, held, mode="crumb_sweep",
                        state=state, now=now):
            _log_sizing({
                "ts": now.isoformat(), "symbol": key, "mode": "crumb_sweep",
                "cap": sized["cap"], "prob": round(prob_up, 3),
                "conviction_mult": sized["conviction_mult"],
                "sentiment_mult": sized["sentiment_mult"], "vol": sized["vol"],
                "invvol_mult": sized["invvol_mult"],
                "sized_notional": target, "current_notional": round(current, 2),
                "taken_notional": round(current, 2),
            }, log_path)
            _save_resize_state(state, state_path)
        return

    band = max(float(config.RESIZE_BAND), 0.0)
    min_trade = max(float(config.RESIZE_MIN_NOTIONAL), 0.05 * target)
    delta = target - current

    if abs(delta) < min_trade or abs(delta) / max(target, 1e-9) < band:
        # Log no_action once per symbol per day (stats without spam).
        na = state.setdefault("no_action_log", {})
        if na.get(key) != now.date().isoformat():
            na[key] = now.date().isoformat()
            _save_resize_state(state, state_path)
            _log_sizing({
                "ts": now.isoformat(), "symbol": key, "mode": "no_action",
                "cap": sized["cap"], "prob": round(prob_up, 3),
                "conviction_mult": sized["conviction_mult"],
                "sentiment_mult": sized["sentiment_mult"], "vol": sized["vol"],
                "invvol_mult": sized["invvol_mult"],
                "sized_notional": target, "current_notional": round(current, 2),
                "taken_notional": 0.0,
            }, log_path)
        return

    if delta > 0:
        # TOP-UP: active pool targets only, never a same-day discarded name.
        if not is_target:
            print(f"[gardener] {key}: undersized but not an active target; no top-up.")
            return
        if discarded_today:
            print(f"[gardener] {key}: same-day DISCARD; top-up deferred.")
            return
        frac = getattr(broker, "is_fractionable", None)
        frac_state = None
        if callable(frac):
            try:
                frac_state = frac(symbol)
            except Exception:  # noqa: BLE001
                frac_state = None
        if _resize_buy(broker, symbol, price, pass_ctx, delta, mode="topup",
                       is_fractionable=frac_state, state=state, now=now):
            _log_sizing({
                "ts": now.isoformat(), "symbol": key, "mode": "topup",
                "cap": sized["cap"], "prob": round(prob_up, 3),
                "conviction_mult": sized["conviction_mult"],
                "sentiment_mult": sized["sentiment_mult"], "vol": sized["vol"],
                "invvol_mult": sized["invvol_mult"],
                "sized_notional": target, "current_notional": round(current, 2),
                "taken_notional": round(delta, 2),
            }, log_path)
            _save_resize_state(state, state_path)
    else:
        # TRIM: any held non-hedge (de-risking toward right-size).
        excess = current - target
        frac = getattr(broker, "is_fractionable", None)
        frac_state = None
        if callable(frac):
            try:
                frac_state = frac(symbol)
            except Exception:  # noqa: BLE001
                frac_state = None
        if frac_state is False:
            excess = float(int(excess // price)) * price
        if excess <= 0:
            return
        if _resize_sell(broker, symbol, price, pass_ctx, excess / price,
                        mode="trim", state=state, now=now):
            _log_sizing({
                "ts": now.isoformat(), "symbol": key, "mode": "trim",
                "cap": sized["cap"], "prob": round(prob_up, 3),
                "conviction_mult": sized["conviction_mult"],
                "sentiment_mult": sized["sentiment_mult"], "vol": sized["vol"],
                "invvol_mult": sized["invvol_mult"],
                "sized_notional": target, "current_notional": round(current, 2),
                "taken_notional": round(excess, 2),
            }, log_path)
            _save_resize_state(state, state_path)


def _sentiment_score(report: dict, symbol: str) -> float | None:
    from src.sentiment import get_score

    return get_score(report or {}, symbol)


def _cache_verdict(
    verdicts: dict[str, dict], key: str, today: str, decision: str, reason: str,
    path: str | None = None, confidence: float | None = None,
) -> None:
    entry = {"date": today, "decision": decision, "reason": reason}
    if confidence is not None:
        entry["confidence"] = round(float(confidence), 2)
    verdicts[key] = entry
    _save_verdicts(verdicts, path)
    print(f"[strategist] {key}: {decision.upper()} ({reason})")


def _stale_exit_check(
    symbol: str,
    *,
    model,
    prob_up: float,
    pass_ctx,
    broker,
    price: float,
    now: datetime,
) -> bool:
    """
    True when a stale-conviction exit was executed. Purge-eligible = held
    TARGET, age >= STALE_EXIT_DAYS, P(up) in the dead zone. Consultation is
    once per symbol per day; KEEP suppresses the exit for today.
    """
    if not (config.STALE_EXIT_DEADZONE_LOW <= prob_up <= config.STALE_EXIT_DEADZONE_HIGH):
        return False
    age = _position_age_days(symbol, now=now)
    if age is None or age < float(config.STALE_EXIT_DAYS):
        return False

    verdicts = _load_verdicts()
    cached = verdicts.get(str(symbol).upper())
    if cached and str(cached.get("date")) == now.date().isoformat():
        if str(cached.get("decision")) == "keep":
            return False
        # stale DISCARD cached today -> execute
        print(
            f"[stale-exit] {symbol}: {age:.1f}d held, dead conviction, cached "
            f"DISCARD -> releasing."
        )
        _hardened_sell(broker, symbol, price, pass_ctx)
        return True

    decision, reason = _strategist_consult(
        symbol,
        held_days=age,
        prob_up=prob_up,
        sentiment_report=pass_ctx.sentiment,
        now=now,
    )
    if decision == "discard":
        print(f"[stale-exit] {symbol}: strategist DISCARD ({reason}) -> releasing.")
        _hardened_sell(broker, symbol, price, pass_ctx)
        return True
    print(f"[stale-exit] {symbol}: strategist KEEP ({reason}) -> holding.")
    return False


def process_symbol_hardened(symbol, model, broker, pass_ctx) -> None:
    """Hardened per-symbol decision cycle for the live loop."""
    telem = pass_ctx.telemetry
    # Canonical detector (slash OR alias spellings): a broker-held "BTCUSD"
    # must be treated as crypto for the market-hours gate and the FBOT-03b guard.
    is_crypto = is_crypto_asset(symbol)

    # Market-hours gating: skip equities BEFORE any market-data request when the
    # equity market is closed or the clock is unknown. Crypto stays eligible.
    if not is_crypto and pass_ctx.market_open is not True:
        telem.skip("equity_market_closed")
        return

    bars = pass_ctx.get_bars(symbol, lookback_days=30)
    if bars is None or bars.empty or len(bars) < 30:
        telem.skip("insufficient_data")
        print(f"[loop] {symbol}: insufficient data, skipping.")
        return
    feats = build_features(bars).dropna()
    if feats.empty:
        telem.skip("no_features")
        print(f"[loop] {symbol}: no valid feature row, skipping.")
        return

    latest = feats.iloc[[-1]]
    prob_up = model.predict_up_proba(latest)
    action = decide_action(prob_up)
    price = float(bars["close"].iloc[-1])
    telem.processed += 1
    print(f"[loop] {symbol}: P(up)={prob_up:.3f} price={price:.2f} action={action}")

    is_target = _norm_key(symbol) in pass_ctx.active_target_keys
    pairs, stamps, origins = _load_hedge_pairs()

    paired_target = None
    if not is_target:
        # --- UNWIND: held paired hedge whose target is clean-buy-ready again --
        paired_target = pairs.get(str(symbol).upper())
        if (
            paired_target
            and getattr(pass_ctx.snapshot, "positions_ok", False)
            and pass_ctx.ledger.held_quantity(symbol) > 0
            and not _has_pending_exit(pass_ctx.snapshot, symbol)
            and _target_is_clean_buy(model, paired_target, pass_ctx)
        ):
            print(
                f"[pivot-unwind] {symbol}: paired target {paired_target} is a "
                f"clean direct-buy now; exiting hedge."
            )
            _hardened_sell(broker, symbol, price, pass_ctx)
            _clear_hedge_pair(str(symbol).upper())
            return

    # --- STALE-CONVICTION EXIT (any held non-hedge position) ---------------
    # Covers active targets AND pool-dropped ex-targets: when weekly curation
    # removes a held name, it becomes exit-only -- exactly the position that
    # needs a strategist verdict instead of rotting. Hedges are excluded:
    # they are governed by pair lifecycle + own signals.
    # Hedges included: under the investment philosophy they are judged on
    # their own merits (own story), alongside pair lifecycle + own signals.
    if (
        pass_ctx.ledger.is_long(symbol)
        and _stale_exit_check(
            symbol, model=model, prob_up=prob_up, pass_ctx=pass_ctx,
            broker=broker, price=price, now=pass_ctx.now,
        )
    ):
        return

    # --- GARDENER: continuous size re-evaluation ---------------------------
    # Applies to every held non-umbrella... to every HELD position (hedges
    # included: they are investments, judged on own merits). Skipped when a
    # full exit is imminent (own sell signal) -- full exits stay with the
    # existing paths.
    if (
        action != "sell"
        and str(getattr(config, "SIZING_MODE", "conviction_vol")) != "flat"
        and pass_ctx.ledger.is_long(symbol)
        and not _has_pending_exit(pass_ctx.snapshot, symbol)
    ):
        try:
            _gardener_resize(
                symbol, prob_up=prob_up, price=price, pass_ctx=pass_ctx,
                broker=broker, now=pass_ctx.now,
            )
        except Exception as exc:  # noqa: BLE001 -- gardener must never kill pass
            print(f"[gardener] error on {symbol}: {exc}")

    if action == "buy":
        if not is_target:
            # Held-but-not-target: never open/increase; only exits are permitted.
            telem.skip("non_target_no_increase")
            print(f"[loop] {symbol}: held non-target, buys blocked (exit-only).")
            return

        # --- ROTATION (holding the paired TARGET directly) -------------------
        # Buy signal persists but today's news is explicitly bad -> the news
        # leg of the entry thesis broke; release the direct leg. Re-entry as
        # the hedge happens next pass through the normal Active Pivot path.
        already_long = pass_ctx.ledger.is_long(symbol)
        was_paired_origin = (
            any(t == str(symbol) for t in pairs.values())
            or str(symbol).upper() in origins
        )
        if (
            already_long
            and was_paired_origin
            and not is_trade_allowed(pass_ctx.sentiment, symbol)
            and _rotation_allowed(symbol, stamps)
        ):
            print(
                f"[pair-rotate] {symbol}: buy signal with explicitly bad "
                f"sentiment while long -> releasing direct leg."
            )
            _hardened_sell(broker, symbol, price, pass_ctx)
            stamps[str(symbol).upper()] = datetime.now(timezone.utc).date().isoformat()
            _save_hedge_pairs(pairs, stamps, origins)
            # Same-day DISCARD verdict: blocks same-day top-up via the Gardener
            # and routes any model re-entry through re-entry negotiation.
            _v = _load_verdicts()
            _v[str(symbol).upper()] = {
                "date": pass_ctx.now.date().isoformat(),
                "decision": "discard",
                "confidence": 0.6,
                "reason": "pair-rotate: model bullish but sentiment explicitly bad",
            }
            _save_verdicts(_v)
            return

        # SPEC-W2-02 / FBOT-03b: no crypto ENTRY while the retired spot path is
        # disabled (sells below stay allowed: de-risking is always free).
        if is_crypto_asset(symbol) and not crypto_spot_execution_enabled():
            telem.skip("crypto_spot_disabled")
            print(
                f"[loop] {symbol}: crypto spot execution disabled (FBOT-03b); "
                "entry refused (no market-order churn)."
            )
            return

        if is_trade_allowed(pass_ctx.sentiment, symbol):
            # Same-day DISCARD negotiation: a morning strategist discard does
            # not silence the rabbit for 24h -- but re-entry needs the
            # strategist to re-examine fresh evidence (once per day).
            if not _reentry_negotiation_ok(symbol, prob_up=prob_up, pass_ctx=pass_ctx, now=pass_ctx.now):
                telem.skip("strategist_reentry_blocked")
                return
            _hardened_buy(broker, symbol, price, pass_ctx, prob_up=prob_up)
        else:
            # SPEC-W2-01: weak/missing sentiment is a VETO. An inverse hedge is
            # only reachable through the explicitly enabled macro overlay, and
            # its preconditions (flag + confirmed risk-off + net edge) are
            # checked BEFORE the hedge selector can run. The retired
            # unconditional pivot call is gone from this path.
            gate = macro_overlay_preconditions(pass_ctx=pass_ctx)
            if not gate.allowed:
                telem.skip(gate.reason)
                telem.skip("declined_weak_sentiment")
                print(
                    f"[loop] {symbol}: declined_weak_sentiment "
                    f"(macro_overlay={gate.reason}); no order."
                )
                return
            decision = _hardened_pivot(symbol, broker, pass_ctx)
            if decision.allowed and decision.submitted:
                return
            reason = decision.reason if not decision.allowed else "not_submitted"
            telem.skip(reason)
            telem.skip("declined_weak_sentiment")
            print(
                f"[loop] {symbol}: declined_weak_sentiment "
                f"(macro_overlay={reason}); no order."
            )
    elif action == "sell":
        _hardened_sell(broker, symbol, price, pass_ctx)
        # A completed exit releases any stale pivot-origin record.
        if str(symbol).upper() in pairs:
            _clear_hedge_pair(str(symbol).upper())


def _sweep_after_entry_pass(broker, pass_ctx) -> SweepExecution | None:
    """Run the settled-cash ``SGOV`` sweep AFTER the legacy entry pass (SPEC-W2-05).

    ``open_order_notional`` carries BOTH the pre-existing open BUY orders from the
    trusted pass snapshot and every BUY this pass submitted
    (``pass_ctx.telemetry.submitted_buy_notional``). That reserve is what stops
    the treasury sweep from spending cash a risk-increasing entry still needs.

    Fail-safe semantics:

    * sweep disabled -> no broker read at all (the adapter short-circuits).
    * degraded pass / untrusted positions / untrusted open orders / unknown
      equity -> no sweep: a treasury buy is still a buy, and an unknown open
      order commitment could hide cash an entry needs.
    * an open BUY order whose notional cannot be quantified -> no sweep (the
      reserve is unknown, never assumed zero).
    * missing settled cash or ``SGOV`` quote -> the adapter's ``hold`` plan.

    The sweep can never raise into the pass: submission errors are contained by
    the adapter and this wrapper is called inside a try/except by ``run()``.
    """
    snapshot = pass_ctx.snapshot
    if not bool(getattr(config, "SWEEP_ENABLED", False)):
        return None
    if pass_ctx.degraded:
        print(
            "[loop] sweep skipped: degraded pass ("
            f"{pass_ctx.degraded}); no treasury order."
        )
        return None
    if not (snapshot.positions_ok and snapshot.open_orders_ok):
        print(
            "[loop] sweep skipped: broker positions/open-order truth unknown; "
            "no treasury order."
        )
        return None
    if not snapshot.equity_ok or snapshot.equity is None:
        print("[loop] sweep skipped: equity unknown; no treasury order.")
        return None

    open_reserve = _open_buy_reserve(getattr(snapshot, "open_orders", None))
    if open_reserve is None:
        print(
            "[loop] sweep skipped: an open buy order has no quantifiable "
            "notional; the cash reserve cannot be proven."
        )
        return None
    reserve = float(open_reserve) + float(
        getattr(pass_ctx.telemetry, "submitted_buy_notional", 0.0)
    )

    def _submit(intent):
        # The deterministic client order id comes from the plan, so a duplicate
        # submission is recognizable at the broker (I4).
        return broker.submit_order_intent(intent, intent.client_order_id)

    execution = execute_sweep_after_entries(
        broker=broker,
        now=pass_ctx.now,
        submit=_submit,
        equity=snapshot.equity,
        positions=getattr(snapshot, "positions", None),
        open_order_notional=reserve,
        market_open=pass_ctx.market_open,
    )
    pass_ctx.sweep_plan = execution.plan
    if execution.submitted and execution.intent is not None:
        intent = execution.intent
        pass_ctx.telemetry.submitted += 1
        _record_order_ack(
            broker,
            intent.symbol,
            intent.side,
            intent.reference_price if intent.reference_price is not None else intent.limit_price,
            intent.quantity,
        )
    return execution


def _mark_pass_degraded(reason: str) -> str:
    """Return the degraded-pass reason and shout about it (fail closed).

    The reason travels on the ``_Pass`` so every exposure-increasing order in
    THAT pass is denied (SPEC-W1-10 gap 4); reducing/exit orders stay allowed so
    risk can always be cut, and the next pass re-evaluates from scratch.
    """
    text = str(reason)
    print(f"[loop] PASS DEGRADED -- {text}; blocking all new exposure this pass.")
    return text


def _iso_utc(moment: datetime) -> str:
    """ISO-8601 UTC stamp for the ops heartbeat keys (always timezone-aware)."""
    if moment.tzinfo is None or moment.utcoffset() is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def _record_watchdog_heartbeat(
    *,
    market_data_at: datetime | None = None,
    broker_truth_at: datetime | None = None,
) -> None:
    """Stamp the per-pass watchdog heartbeats in ``config.STATE_PATH``.

    SPEC-W1-13: the legacy engine writes neither ``models/portfolio_state.json``
    nor ``data/feature_store``, so the dead-man's-switch had no broker-truth or
    market-data artifact to age and warned ``missing_market_data`` on every tick
    of an otherwise healthy legacy host. Stamping ``last_broker_truth_at`` (when
    the broker snapshot is trusted) and ``last_market_data_at`` (when a bar read
    returned data) gives the watchdog a genuine per-pass signal.

    Observability must never become a trade gate or a crash path: an
    unreadable/unwritable state file is logged and skipped. A corrupt state file
    is never overwritten here -- it is preserved for forensics and the breaker's
    own fail-closed path decides what happens next.

    Single-writer assumption: one bot process per account, like the rest of
    ``bot_state.json``. The write is temp-file + fsync + ``os.replace``, so the
    watchdog can never read a torn timestamp.
    """
    if market_data_at is None and broker_truth_at is None:
        return
    try:
        state = guardrails._load_state()
    except Exception as exc:  # noqa: BLE001 -- heartbeat is best effort only
        print(f"[ops] watchdog heartbeat skipped: state file unreadable ({exc})")
        return
    payload = dict(state)
    if broker_truth_at is not None:
        payload["last_broker_truth_at"] = _iso_utc(broker_truth_at)
    if market_data_at is not None:
        payload["last_market_data_at"] = _iso_utc(market_data_at)
    try:
        guardrails._atomic_write_json(config.STATE_PATH, payload)
    except Exception as exc:  # noqa: BLE001 -- never fail a pass on telemetry
        print(
            f"[ops] watchdog heartbeat write failed for {config.STATE_PATH}: {exc}"
        )


def _build_pass_context(
    *,
    policy,
    snapshot,
    market_open,
    sentiment,
    active_target_keys,
    now: datetime | None = None,
    degraded: str | None = None,
    macro_state: object = None,
) -> "_Pass":
    """Build the once-per-pass context and stamp the ops broker-truth heartbeat.

    ``_Pass`` construction is pure (it only reads the snapshot), so it can happen
    before the circuit breaker runs -- the breaker then attaches its rolling 24h
    window telemetry (and any degraded reason) to the same object, instead of the
    pass having to be rebuilt after a possible ``sys.exit()``.

    SPEC-W1-13: a trusted snapshot (``equity_ok`` and ``positions_ok``) is this
    pass's broker-truth heartbeat for the watchdog.
    """
    moment = now or datetime.now(timezone.utc)
    if getattr(snapshot, "equity_ok", False) and getattr(snapshot, "positions_ok", False):
        _record_watchdog_heartbeat(broker_truth_at=moment)
    return _Pass(
        policy=policy,
        snapshot=snapshot,
        market_open=market_open,
        sentiment=sentiment,
        active_target_keys=active_target_keys,
        now=moment,
        degraded=degraded,
        macro_state=macro_state,
    )


def _enforce_circuit_breaker(broker, policy, snapshot, pass_ctx=None) -> str | None:
    """
    Dynamic rolling-24h circuit breaker using the persisted equity series.

    Ordering is part of the contract (SPEC-W1-10): the anchor is resolved from
    the persisted samples FIRST, the loss limit is evaluated against it -- for a
    complete *and* a partial window -- and only then is today's sample appended.
    Rotating the anchor first is what used to turn a 25h-old ``1000`` anchor into
    a fresh ``900 -> 900`` window and let the pass keep buying through a breach.

    On breach: persist the trip (trip_count + escalating quarantine + the PnL and
    limit that fired) so a ``Restart=on-failure`` boot cannot re-arm a bigger
    profile, cancel open orders (logging any failure), then exit with
    ``SystemExit(1)`` regardless of cancellation outcome (SPEC-W1-14).

    Unknown equity is NOT silently fine: the loss limit cannot be evaluated at
    all, so the pass is marked degraded (returned reason) and every
    exposure-increasing order is denied (SPEC-W1-10 gap 4). The same applies when
    the persisted anchor cannot be read or written. A pass whose 24h window is
    incomplete (including the very first pass, when no anchor exists yet) is also
    denied new exposure: a freshly created anchor is not evidence of a flat 24h.
    Reducing/exit orders are never blocked here.

    Returns the degraded reason for the caller to attach to the pass, or ``None``
    when the breaker was fully evaluated on trustworthy, complete-window inputs.
    """
    if not snapshot.equity_ok or snapshot.equity is None:
        return _mark_pass_degraded(
            "equity unknown: the rolling 24h loss limit cannot be evaluated"
        )
    equity = float(snapshot.equity)
    now = datetime.now(timezone.utc)
    try:
        anchor, window_complete = guardrails.load_equity_window(now=now)
    except (guardrails.LegacyStateFileError, OSError, ValueError, TypeError) as exc:
        return _mark_pass_degraded(
            f"rolling 24h anchor at {config.STATE_PATH} unreadable ({exc})"
        )
    if anchor is not None:
        threshold = resolve_daily_loss_threshold(policy, anchor)
        pnl = equity - float(anchor)
        if pnl <= threshold:
            print(
                f"[CIRCUIT BREAKER] 24h PnL {pnl:.2f} <= limit {threshold:.2f}. "
                "Shutting down."
            )
            # 1) The trip must be DURABLE before the process exits (invariant
            #    I1). It is written to the risk state AND the independent breaker
            #    latch; a RuntimeError here means NEITHER copy could be written
            #    (the trip is then only protected by the emergency sentinel).
            try:
                breaker = guardrails.persist_breaker_trip(pnl=pnl, limit=threshold)
                print(
                    f"[risk] breaker trip #{breaker.get('trip_count')} persisted "
                    f"to {config.RISK_STATE_PATH} and "
                    f"{config.BREAKER_STATE_PATH} "
                    f"(quarantine_until={breaker.get('quarantine_until')}, "
                    f"profile -> {breaker.get('step_down_profile')})."
                )
            except Exception as exc:  # noqa: BLE001 -- the stop order still stands
                print(
                    f"[CIRCUIT BREAKER] WARNING: breaker trip state NOT persisted "
                    f"({exc}); the next boot cannot be quarantined from disk."
                )
            # 2) Best-effort cancellation, then stop the process.
            try:
                broker.cancel_all_open_orders()
            except Exception as exc:  # noqa: BLE001 -- cancellation must not block exit
                print(f"[CIRCUIT BREAKER] cancel_all_open_orders failed: {exc}")
            sys.exit(1)

    # The limit held (or there is no anchor yet): advance the rolling series.
    try:
        guardrails.record_equity_sample(equity, now=now)
    except (guardrails.LegacyStateFileError, OSError, ValueError, TypeError) as exc:
        return _mark_pass_degraded(
            f"rolling 24h anchor at {config.STATE_PATH} unreadable/unwritable ({exc})"
        )

    if pass_ctx is not None:
        pass_ctx.rolling_window_complete = bool(window_complete)
        pass_ctx.rolling_pnl_unknown = anchor is None

    if not window_complete:
        # A partial window may still trip the breaker above, but it may not open
        # new exposure: an incomplete 24h baseline cannot prove the loss limit.
        reason = (
            "rolling 24h window incomplete (window_incomplete=true); "
            "denying new entries"
        )
        print(f"[risk] {reason}")
        return reason
    return None


def run() -> None:
    """Main hardened loop. Runs until the circuit breaker trips or the process dies."""
    print("[loop] Starting financeBot execution loop.")
    # SPEC-W2-02 I2: state the crypto spot posture ONCE, before any broker or
    # universe work, so every boot log records whether the retired 1-hour
    # BTC/USD + ETH/USD market-order path is armed.
    config.log_crypto_execution_posture()
    # Wave 2 global invariant 3: every residual retired-behaviour toggle is
    # env-gated, defaults off, and is LOUD at startup.
    if bool(getattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", False)):
        print(
            "[config] WARNING: MACRO HEDGE OVERLAY enabled -- inverse ETFs are "
            "reachable only with a confirmed RISK_OFF macro state and a passing "
            "net-edge hurdle; the Active Pivot stays retired."
        )

    # Fail fast BEFORE constructing a broker or risking capital.
    try:
        verify_model_artifacts()
    except ModelArtifactError as exc:
        print(f"[startup] ABORT -- {exc}")
        sys.exit(1)

    # Resolve the immutable risk policy exactly once (fail closed on bad config).
    # SPEC-W1-14: this ALSO enforces the durable circuit-breaker quarantine --
    # an active quarantine steps growth_live/small_live down to soak, and a
    # >= 3-trip requirement SystemExit(1)s here, i.e. before any Broker exists,
    # so a restart loop can never re-arm a larger profile.
    try:
        policy = resolve_risk_policy()
    except RiskConfigurationError as exc:
        print(f"[startup] ABORT -- invalid risk configuration: {exc}")
        sys.exit(1)

    # Observability: make the persisted breaker posture visible in every boot log
    # (the gate above already ran; this never widens permissions).
    try:
        breaker_status = guardrails.load_breaker_status()
        if breaker_status["trip_count"]:
            print(
                "[risk] breaker: "
                f"state={breaker_status['state']} "
                f"trip_count={breaker_status['trip_count']} "
                f"quarantined={breaker_status['quarantined']} "
                f"quarantine_until={breaker_status['quarantine_until']} "
                f"step_down={breaker_status['step_down_profile']} "
                f"last_pnl={breaker_status['last_pnl']} "
                f"last_limit={breaker_status['last_limit']}"
            )
    except Exception as exc:  # noqa: BLE001 -- logging must never block boot
        print(f"[risk] WARNING: could not report breaker status: {exc}")

    # Resolve the active target universe exactly once (fail closed in strict mode).
    try:
        active_targets = resolve_live_universe()
    except UniverseError as exc:
        print(f"[startup] ABORT -- universe resolution failed: {exc}")
        sys.exit(1)

    # Slots = pool size: the book can express the whole curated universe.
    if config.SLOTS_FOLLOW_UNIVERSE:
        import dataclasses

        policy = dataclasses.replace(policy, max_open_positions=len(active_targets))
        print(f"[startup] slots follow universe -> max_open_positions={len(active_targets)}")

    active_target_keys = {_norm_key(sym) for sym in active_targets}
    print(
        f"[startup] risk profile={policy.profile} active_targets={len(active_targets)}"
    )

    model = load_model()
    broker = Broker()

    uni_state: dict = {"fingerprint": _universe_file_fingerprint()}

    while True:
        pass_start = time.time()

        # Mid-run universe refresh (Sunday curation self-applies, no restart).
        policy, active_targets, active_target_keys, _refreshed = _maybe_refresh_universe(
            policy, active_targets, active_target_keys, uni_state
        )

        # Fetch ONCE per pass: market clock, trusted broker snapshot, sentiment.
        market_open = broker.get_equity_market_open()
        snapshot = broker.get_risk_snapshot()

        sentiment_report = load_sentiment()

        fifo_inv = FIFOInventory.load(config.INVENTORY_STATE_PATH)
        processing = build_processing_universe(active_targets, snapshot, fifo_inv)

        # The pass context is pure (snapshot in, ledger out), so it is built
        # BEFORE the breaker: the breaker records this pass's broker-truth
        # heartbeat and attaches the rolling 24h window telemetry (SPEC-W1-10 /
        # SPEC-W1-13) to the very pass it may then deny.
        pass_ctx = _build_pass_context(
            policy=policy,
            snapshot=snapshot,
            market_open=market_open,
            sentiment=sentiment_report,
            active_target_keys=active_target_keys,
        )

        # 1) Safety first: dynamic circuit breaker may cancel orders + sys.exit(),
        #    and returns a degraded reason when the 24h loss limit cannot be
        #    evaluated (unknown equity / unreadable anchor / incomplete window)
        #    so the pass opens no new exposure half-blind.
        degraded_reason = _enforce_circuit_breaker(broker, policy, snapshot, pass_ctx)
        if degraded_reason is not None:
            pass_ctx.mark_degraded(degraded_reason)

        # Degraded-truth handling: cannot safely submit new orders this pass.
        if not (snapshot.positions_ok and snapshot.open_orders_ok):
            print("[loop] Broker truth degraded; cancelling open orders, retrying next pass.")
            try:
                broker.cancel_all_open_orders()
            except Exception as exc:  # noqa: BLE001
                print(f"[loop] cancel_all_open_orders failed: {exc}")

        for symbol in processing:
            try:
                process_symbol_hardened(symbol, model, broker, pass_ctx)
            except Exception as exc:  # noqa: BLE001 -- one symbol must not kill loop
                pass_ctx.telemetry.skip("symbol_error")
                print(f"[loop] Unhandled error on {symbol}: {exc}")

        # SPEC-W2-05: treasury rotation runs AFTER the entry pass, with every
        # open/pending BUY commitment reserved. Treasury management must never
        # be able to fail the trading loop, so it is contained here.
        try:
            _sweep_after_entry_pass(broker, pass_ctx)
        except Exception as exc:  # noqa: BLE001 -- treasury must not kill the loop
            print(f"[loop] sweep skipped after error: {exc}")

        elapsed = time.time() - pass_start
        telem = pass_ctx.telemetry
        api_error_rate = None
        if hasattr(broker, "get_api_error_rate"):
            try:
                api_error_rate = broker.get_api_error_rate()
            except Exception:  # noqa: BLE001
                api_error_rate = None
        print(
            "[telemetry] elapsed=%.2fs targets=%d processed=%d submitted=%d "
            "market_open=%s api_error_rate=%s skipped=%s"
            % (
                elapsed,
                len(active_targets),
                telem.processed,
                telem.submitted,
                market_open,
                ("%.2f" % api_error_rate) if api_error_rate is not None else "n/a",
                dict(sorted(telem.skipped.items())),
            )
        )

        # Loop sleeping with overrun handling.
        sleep_seconds = max(0.0, config.LOOP_INTERVAL_SECONDS - elapsed)
        if elapsed > config.LOOP_INTERVAL_SECONDS:
            print(
                f"[loop] WARNING: pass took {elapsed:.2f}s > interval "
                f"{config.LOOP_INTERVAL_SECONDS:.2f}s; starting next pass without extra sleep."
            )
        time.sleep(sleep_seconds)
