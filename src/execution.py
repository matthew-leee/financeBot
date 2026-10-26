"""
The live execution loop.

Deliberately THIN and DETERMINISTIC:
  fetch bars -> features -> model prob -> action -> sentiment routing -> order.

The same feature row always yields the same probability, and the same
probability always yields the same action. No hidden state, no randomness, no
external "reasoning" call in the hot decision path -- the LLM/FinRobot layer is
consumed as a pre-computed daily report (see src/sentiment.py).

Active Pivot (Dynamic Correlation Hedging):
  * Sentiment >= threshold -> buy the target asset directly.
  * Sentiment <  threshold (or missing) on a BUY signal -> DO NOT block. Pivot
    into the inverse ETF most negatively correlated to the target and buy that
    instead. The hedge trade is logged under the INVERSE ticker so FIFO
    inventory and the dashboard stay perfectly accurate.

Ordering of safety on every pass:
  1. Circuit breaker check FIRST (may sys.exit()).
  2. Sentiment routing: direct buy vs. hedge pivot.
  3. Position/size guardrails clamp anything the signal requests.
  4. Every broker call is already try/except''d + rate-limited inside Broker.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import config
from src import guardrails
from src.broker import Broker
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
from src.universe import UniverseError, is_crypto_symbol, resolve_live_universe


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


def _execute_buy(broker: Broker, ticker: str, price: float) -> None:
    """Shared guarded-buy path for both direct and hedged buys."""
    if price <= 0:
        print(f"[loop] {ticker}: invalid price, skip buy.")
        return
    if broker.get_position_qty(ticker) > 0:
        print(f"[loop] {ticker}: already long, holding.")
        return
    if not can_open_new_position(len(broker.get_open_positions())):
        print(f"[loop] {ticker}: max open positions reached, skip buy.")
        return
    # Guardrail clamps notional to MAX_POSITION_SIZE -> qty.
    qty = clamp_position_size(config.MAX_POSITION_SIZE, price)
    if broker.submit_market_order(ticker, qty, "buy"):
        # Logged under the executed ticker (target OR inverse hedge).
        _record_order_ack(broker, ticker, "buy", price, qty)


def _pivot_to_hedge(symbol: str, broker: Broker) -> None:
    """
    Weak-sentiment BUY -> buy the most negatively correlated inverse ETF.

    Selection and pricing both go through the module-level fetch_bars so tests
    can mock the price data deterministically.
    """
    hedge = select_hedge_asset(symbol, bar_fetcher=fetch_bars)
    if hedge is None:
        print(f"[loop] {symbol}: no hedge available, declining trade.")
        return

    hedge_bars = fetch_bars(hedge, lookback_days=config.HEDGE_CORR_LOOKBACK_DAYS)
    if hedge_bars is None or hedge_bars.empty:
        print(f"[loop] {symbol}: hedge {hedge} has no price, declining trade.")
        return

    hedge_price = float(hedge_bars["close"].iloc[-1])
    print(f"[loop] {symbol}: PIVOT -> buying hedge {hedge} @ {hedge_price:.2f}.")
    _execute_buy(broker, hedge, hedge_price)


def process_symbol(
    symbol: str,
    model: LoadedModel,
    broker: Broker,
    sentiment_report: dict | None = None,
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
        if is_trade_allowed(sentiment_report, symbol):
            # Strong sentiment -> buy the target directly.
            _execute_buy(broker, symbol, price)
        else:
            # Active Pivot: weak sentiment -> hedge instead of blocking.
            print(f"[loop] {symbol}: sentiment weak, engaging Active Pivot.")
            _pivot_to_hedge(symbol, broker)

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
# The legacy process_symbol / _execute_buy / _pivot_to_hedge helpers above are
# preserved verbatim for their existing callers and unit tests. The hardened
# per-pass path below adds: single-resolution universe + risk policy, once-per-
# pass market clock + trusted broker snapshot, a projected pre-trade risk gate
# with an in-memory ledger, pass-local market-data caching, and telemetry.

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
        self.skipped: dict[str, int] = {}

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


class _Pass:
    """Everything a single loop pass needs, resolved exactly once per pass."""

    def __init__(self, *, policy, snapshot, market_open, sentiment,
                 active_target_keys, now=None, degraded: str | None = None) -> None:
        self.policy = policy
        self.snapshot = snapshot
        self.market_open = market_open
        self.sentiment = sentiment
        self.active_target_keys = active_target_keys
        self.now = now or datetime.now(timezone.utc)
        # SPEC-W1-10 gap 4: a pass whose rolling 24h breaker could not be
        # evaluated may never increase exposure.
        self.degraded = degraded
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
    """
    processing: list[str] = []
    seen: set[str] = set()
    for sym in active_targets:
        key = _norm_key(sym)
        if key not in seen:
            seen.add(key)
            processing.append(sym)
    held: list[str] = []
    for pos in getattr(snapshot, "positions", []):
        sym = getattr(pos, "symbol", None)
        if sym:
            held.append(str(sym))
    try:
        held.extend(fifo_inv.positions().keys())
    except Exception as exc:  # noqa: BLE001 -- inventory read must not crash startup
        print(f"[loop] Could not read FIFO inventory: {exc}")
    for sym in held:
        key = _norm_key(sym)
        if key not in seen:
            seen.add(key)
            processing.append(sym)
    return processing


def _hardened_buy(broker, ticker, price, pass_ctx, prob_up: float | None = None) -> None:
    """Guarded buy honoring the trusted snapshot and projected risk gate."""
    snap = pass_ctx.snapshot
    telem = pass_ctx.telemetry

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


def _hardened_pivot(symbol, broker, pass_ctx) -> None:
    """Weak-sentiment BUY -> buy the most negatively correlated inverse hedge."""
    telem = pass_ctx.telemetry

    # Tier-aware candidate filter: a hedge that cannot currently be expressed
    # (non-fractionable with 1 share > position cap) is excluded BEFORE
    # correlation ranking, so the runner-up gets selected instead of a
    # guaranteed broker rejection. Fractionability comes from the broker's
    # cached asset lookup; unknown -> not excluded (order-time guards still apply).
    exclude: set[str] = set()
    frac_fn = getattr(broker, "is_fractionable", None)
    if callable(frac_fn):
        cap = resolve_position_cap(pass_ctx.policy, pass_ctx.ledger.equity)
        for cand in config.INVERSE_SAFE_LIST:
            try:
                if frac_fn(cand) is False:
                    # Definitively non-fractionable: expressable only if one
                    # whole share fits inside the position cap.
                    bars = pass_ctx.get_bars(cand, lookback_days=config.HEDGE_CORR_LOOKBACK_DAYS)
                    price = (
                        float(bars["close"].iloc[-1])
                        if bars is not None and not getattr(bars, "empty", True)
                        else None
                    )
                    if price is None or price > cap:
                        exclude.add(cand.upper())
            except Exception:  # noqa: BLE001 -- unknown stays unknown
                continue

    hedge = select_hedge_asset(symbol, bar_fetcher=pass_ctx.get_bars, exclude=exclude)
    if hedge is None:
        telem.skip("no_hedge")
        print(f"[loop] {symbol}: no hedge available, declining trade.")
        return

    # Closed-shop guard: an equity-ETF hedge cannot fill cleanly while the
    # equity market is closed (queued fills execute at stale reference prices).
    # Defer the whole pivot to a post-open pass. Crypto-target processing is
    # allowed around the clock, but its EQUITY hedge is not.
    if "/" not in hedge and pass_ctx.market_open is not True:
        telem.skip("hedge_market_closed")
        print(
            f"[loop] {symbol}: hedge {hedge} trades on the closed equity "
            f"market; deferring pivot until open."
        )
        return

    hedge_bars = pass_ctx.get_bars(hedge, lookback_days=config.HEDGE_CORR_LOOKBACK_DAYS)
    if hedge_bars is None or hedge_bars.empty:
        telem.skip("no_hedge_price")
        print(f"[loop] {symbol}: hedge {hedge} has no price, declining trade.")
        return
    hedge_price = float(hedge_bars["close"].iloc[-1])
    print(f"[loop] {symbol}: PIVOT -> buying hedge {hedge} @ {hedge_price:.2f}.")
    submitted_before = telem.submitted
    _hardened_buy(broker, hedge, hedge_price, pass_ctx)
    if telem.submitted > submitted_before:
        # Successful pivot: record origin so unwind/rotation lifecycle applies.
        _record_pivot_pair(hedge, symbol)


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
    is_crypto = is_crypto_symbol(symbol)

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

        if is_trade_allowed(pass_ctx.sentiment, symbol):
            # Same-day DISCARD negotiation: a morning strategist discard does
            # not silence the rabbit for 24h -- but re-entry needs the
            # strategist to re-examine fresh evidence (once per day).
            if not _reentry_negotiation_ok(symbol, prob_up=prob_up, pass_ctx=pass_ctx, now=pass_ctx.now):
                telem.skip("strategist_reentry_blocked")
                return
            _hardened_buy(broker, symbol, price, pass_ctx, prob_up=prob_up)
        else:
            print(f"[loop] {symbol}: sentiment weak, engaging Active Pivot.")
            _hardened_pivot(symbol, broker, pass_ctx)
    elif action == "sell":
        _hardened_sell(broker, symbol, price, pass_ctx)
        # A completed exit releases any stale pivot-origin record.
        if str(symbol).upper() in pairs:
            _clear_hedge_pair(str(symbol).upper())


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
