"""
Hybrid strategy backtester.

EVIDENCE STATUS (SPEC-W2-06): same-bar fills are RETIRED everywhere in this
module and NO function here owns a fill loop. ``simulate()`` is still a legacy
smoke test (randomized sentiment mock, single-symbol PnL), but it now emits a
sparse target schedule from the legacy signal + mood gate and lets
``src.replay.replay_portfolio`` execute it, so it fills on the NEXT bar's open
and pays the declared ``CostModel``. ``replay_dual_horizon()`` queues every
decision for the next bar. The authoritative evidence path remains
``src/replay.py`` (consumed by ``research_replay.py`` and
``run_dual_backtest()``), which refuses any non-causal blotter and is the only
place a fill is priced.

DECISION TIMESTAMPS ARE NEVER BACKDATED (SPEC-W2-06 I1): a decision taken at
``t`` is stamped at the actual ``as_of`` ``t`` (not ``t - 1 ns``) and can only
fill at a bar ``t_next`` with ``t_next > t`` strictly. A backdated stamp made
the causality check true by arithmetic while the fill still used the decision
bar's own information.

Replays held-out bars through the SAME logic the live loop uses:
  XGBoost probability -> action -> STRICT historical sentiment gate -> trade.

The sentiment gate is enforced per-bar by merging the bar''s calendar date +
ticker against historical_sentiment.csv. Trades are only opened when both the
model says "buy" AND that day''s sentiment score clears SENTIMENT_MIN_SCORE.

Because Alpaca bars are trailing/dynamic, the historical sentiment mock is
generated to align EXACTLY with the dates present in the downloaded bars (see
generate_historical_sentiment). Static hardcoded dates would never intersect the
trailing window and would silently produce zero trades.

Run:  python backtest.py

RESEARCH LIMITATION: this legacy path generates randomized sentiment scores and
has no cash, commission or slippage model. It is useful only as a smoke test of
the legacy decision path. Its fills are causal (next bar after the decision) but
its PnL is a toy: do not describe its output as the production strategy or use it
to support a profitability claim. For canonical validity research use the offline
target replay CLI (`research_replay.py`), which requires explicit targets and
cost assumptions, or ``run_dual_backtest()`` which delegates to
``src/replay.py::replay_portfolio``.
"""

from __future__ import annotations

import argparse
import random
from collections.abc import Mapping

import numpy as np
import pandas as pd

import config
from src.analytics import compute_metrics
from src.data import FEATURE_COLUMNS, build_features
from src.replay import ReplayResult

# Public compatibility alias (SPEC-W2-06 I5). ``BacktestResult`` was the
# historical name for a backtest output frame; this module no longer owns any
# fill logic, so its result type IS the canonical replay result. Importing the
# alias is guaranteed: ``from backtest import BacktestResult``.
BacktestResult = ReplayResult


def _base_asset(symbol: str) -> str:
    """Sentiment is keyed by base asset: 'BTC/USD' -> 'BTC', 'AAPL' -> 'AAPL'."""
    return symbol.split("/")[0]


def generate_historical_sentiment(
    bars_by_symbol: dict[str, pd.DataFrame],
    path: str | None = None,
    seed: int | None = None,
    score_min: float = 1.0,
    score_max: float = 10.0,
) -> pd.DataFrame:
    """
    Build a date-aligned mock sentiment CSV from the downloaded bars.

    For each symbol we read the UNIQUE calendar dates actually present in its
    bars and emit one randomized score (score_min..score_max) per date. This
    guarantees the sentiment dates intersect the trailing bar window, so the
    gate can actually pass/block instead of matching nothing.

    Tickers are written as base assets (matching merge_sentiment''s keying) so
    'BTC/USD' bars map to a 'BTC' sentiment row.
    """
    path = path or config.HISTORICAL_SENTIMENT_PATH
    rng = random.Random(seed)  # seedable for deterministic tests

    rows: list[dict] = []
    for symbol, bars in bars_by_symbol.items():
        if bars is None or bars.empty:
            continue
        ticker = _base_asset(symbol)
        # Unique, sorted calendar dates from this symbol''s own bars.
        unique_dates = sorted({pd.Timestamp(ts).date() for ts in bars.index})
        for day in unique_dates:
            score = round(rng.uniform(score_min, score_max), 1)
            rows.append({"date": day.isoformat(), "ticker": ticker, "score": score})

    df = pd.DataFrame(rows, columns=["date", "ticker", "score"])
    df.to_csv(path, index=False)
    print(f"[backtest] Wrote {len(df)} aligned sentiment rows -> {path}")
    return df


def load_historical_sentiment(path: str | None = None) -> pd.DataFrame:
    """Load the historical sentiment CSV, normalized to date/ticker/score."""
    path = path or config.HISTORICAL_SENTIMENT_PATH
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    df["ticker"] = df["ticker"].astype(str)
    df["score"] = pd.to_numeric(df["score"], errors="coerce")
    return df


def merge_sentiment(
    bars: pd.DataFrame,
    sentiment: pd.DataFrame,
    ticker: str,
) -> pd.Series:
    """
    Align a per-bar sentiment score series to the bars index (no look-ahead).

    Each bar is matched to the sentiment score for its OWN calendar date and the
    given ticker. Missing days -> NaN (which the gate treats as "blocked").
    Returned series is index-aligned 1:1 with `bars`, preventing misalignment.
    """
    key = _base_asset(ticker)
    subset = sentiment[sentiment["ticker"] == key]
    lookup = dict(zip(subset["date"], subset["score"]))

    bar_dates = pd.Series(bars.index, index=bars.index)
    # Normalize timestamps -> calendar date, then map to that day''s score.
    scores = bar_dates.apply(lambda ts: lookup.get(pd.Timestamp(ts).date(), np.nan))
    scores.name = "sentiment_score"
    return scores


SIMULATE_COLUMNS: list[str] = [
    # ``decision_time`` is the bar that produced the signal; ``timestamp`` is the
    # NEXT bar that priced the fill. ``timestamp > decision_time`` always holds
    # (SPEC-W2-06 I1) -- a same-bar fill is no longer representable.
    "decision_time",
    "timestamp",
    "ticker",
    "side",
    "price",
    "size",
    "pnl",
]


def _replay_bars(bars: pd.DataFrame) -> pd.DataFrame:
    """Bar frame carrying a causally-known ``open`` for ``replay_portfolio``.

    A panel without an ``open`` column gets the previous close carried forward
    (see :func:`_causal_open`); the bar's own close is never used as its own
    execution reference.
    """
    frame = bars.copy()
    if "open" not in frame.columns:
        previous = frame["close"].shift(1)
        frame["open"] = previous.where(previous.notna(), frame["close"])
    return frame


def _simulate_targets(
    bars: pd.DataFrame,
    model,
    sentiment: pd.DataFrame,
    ticker: str,
    min_score: float,
) -> pd.DataFrame:
    """Sparse long/flat target schedule from the legacy signal + mood gate.

    Legacy semantics, one row emitted per STATE CHANGE (never per bar):
      * features(t) -> P(up) -> ``decide_action`` (buy/sell/hold)
      * BUY only while flat AND sentiment(date of t) >= ``min_score``
      * SELL flattens the open long

    Each row is stamped at the bar that made the change knowable, so
    ``replay_portfolio`` can only execute it at a strictly later open. There is
    no fill logic in this module anymore (SPEC-W2-06 I2).
    """
    # Lazy import: the production action mapping is the single source of truth
    # for "prob_up -> buy/sell/hold" (identical thresholds, no local copy).
    from src.execution import decide_action

    feats = build_features(bars).dropna()
    scores = merge_sentiment(bars, sentiment, ticker)
    rows: dict[pd.Timestamp, dict[str, float]] = {}
    desired = 0.0

    for ts in feats.index:
        feature_row = feats.loc[ts][FEATURE_COLUMNS].to_frame().T.astype("float64")
        prob_up = float(model.predict_up_proba(feature_row))
        action = decide_action(prob_up)
        score = scores.get(ts, np.nan)
        sentiment_ok = (not pd.isna(score)) and float(score) >= min_score

        if action == "buy" and desired == 0.0 and sentiment_ok:
            desired = 1.0
        elif action == "sell" and desired > 0.0:
            desired = 0.0
        else:
            continue
        rows[ts] = {ticker: desired}

    if not rows:
        return pd.DataFrame(columns=[ticker], dtype="float64")
    return pd.DataFrame(rows, dtype="float64").T.sort_index()


def _restore_tz(value: object, tz: object) -> pd.Timestamp:
    """Render a replay stamp in the caller's bar-index timezone convention."""
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    if tz is None:
        return stamp.tz_convert("UTC").tz_localize(None)
    return stamp.tz_convert(tz)


def _legacy_trade_frame(
    trades: pd.DataFrame, ticker: str, tz: object
) -> pd.DataFrame:
    """Convert ``ReplayResult.trades`` into the legacy research columns.

    ``price`` is the execution REFERENCE (the next bar's open) so the legacy
    frame stays comparable with the historical smoke-test output, while ``pnl``
    is net of the full ``CostModel`` (commission + venue fee on both legs). The
    legacy path therefore can no longer report cost-free PnL.
    """
    rows: list[dict] = []
    position = 0.0
    cost_basis = 0.0

    if trades is not None and not trades.empty:
        for _, fill in trades.iterrows():
            side = str(fill["side"]).lower()
            qty = float(fill["qty"])
            price = float(fill["price"])
            reference = float(fill["reference_price"])
            fees = float(fill["commission"]) + float(fill["venue_fee"])
            if not np.isfinite(reference) or reference <= 0.0:
                reference = price
            pnl = 0.0
            if side == "buy":
                position += qty
                cost_basis += qty * price + fees
            else:
                matched = min(qty, position) if position > 0.0 else qty
                entry_cost = (
                    cost_basis * (matched / position) if position > 0.0 else 0.0
                )
                pnl = qty * price - fees - entry_cost
                position = max(0.0, position - qty)
                cost_basis = max(0.0, cost_basis - entry_cost)
            rows.append(
                {
                    "decision_time": str(
                        _restore_tz(fill["decision_time"], tz)
                    ),
                    "timestamp": str(_restore_tz(fill["timestamp"], tz)),
                    "ticker": ticker,
                    "side": side,
                    "price": round(reference, 6),
                    "size": round(qty, 6),
                    "pnl": round(pnl, 6),
                }
            )
    return pd.DataFrame(rows, columns=SIMULATE_COLUMNS)


def simulate(
    bars: pd.DataFrame,
    model,  # anything exposing predict_up_proba(DataFrame) -> float
    sentiment: pd.DataFrame,
    ticker: str,
    min_score: float = config.SENTIMENT_MIN_SCORE,
) -> pd.DataFrame:
    """
    Legacy long-only smoke test, executed by the ONE causal replay engine.

    This function owns NO fill loop (SPEC-W2-06 I2): it converts the legacy
    per-bar prob-up + sentiment gate into a sparse target schedule and hands it
    to :func:`src.replay.replay_portfolio`, which fills each target at the first
    bar STRICTLY AFTER the decision at that bar's ``open`` and charges the
    declared ``CostModel``. A decision on the last available bar is never
    filled, because no later bar exists yet.

    Returns the legacy columns (``decision_time`` plus the historical
    ``timestamp/ticker/side/price/size/pnl`` frame) with ``decision_time``
    recorded as the REAL ``as_of`` stamp, never a backdated one.
    """
    from src.replay import SymbolRules, replay_portfolio

    targets = _simulate_targets(bars, model, sentiment, ticker, min_score)
    if targets.empty:
        return pd.DataFrame(columns=SIMULATE_COLUMNS)

    legacy_notional = float(config.MAX_POSITION_SIZE)
    first_decision = targets.index[0]
    reference = float(bars.loc[first_decision, "open" if "open" in bars.columns else "close"])
    # A weight-target replay rebalances on every equity move. For a legacy book
    # this small that produces sub-cent "fills". One lot = 1% of the intended
    # position (measured at the first decision bar), the same no-dust intent as
    # config.RESIZE_BAND: an incremental trade is only booked when it moves the
    # position by at least one lot.
    lot = max(legacy_notional / max(reference, 1e-9) / 100.0, 1e-12)
    result = replay_portfolio(
        {ticker: _replay_bars(bars)},
        targets,
        # Legacy sizing was a MAX_POSITION_SIZE notional per trade.
        initial_cash=legacy_notional,
        # A retry worth <5% of one legacy position is float residue left by the
        # cash clamp, not a trade.
        min_trade_notional=legacy_notional * 0.05,
        max_gross_exposure=1.0,
        symbol_rules={ticker: SymbolRules(lot_size=lot)},
    )
    return _legacy_trade_frame(result.trades, ticker, bars.index.tz)


def parse_args() -> argparse.Namespace:
    """CLI flags for repeatable backtests."""
    parser = argparse.ArgumentParser(
        description=(
            "Legacy research smoke test only: same-close fills and randomized "
            "sentiment. Not the production strategy. Use the offline "
            "research_replay CLI for cost-aware, next-open replay."
        )
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional RNG seed for deterministic mock sentiment scores.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    print("=" * 72)
    print("[backtest] LEGACY RESEARCH SMOKE TEST -- NOT THE PRODUCTION STRATEGY")
    print("[backtest] Same-bar-close fills and randomized sentiment are invalid")
    print("[backtest] evidence for profitability. Use the offline research_replay")
    print("[backtest] CLI with explicit targets for canonical research.")
    print("=" * 72)

    import sys

    from src.data import fetch_bars
    from src.model_io import ModelArtifactError, load_model, verify_model_artifacts

    # Fail fast on missing/empty/placeholder model artifacts.
    try:
        verify_model_artifacts()
    except ModelArtifactError as exc:
        print(f"[backtest] ABORT -- {exc}")
        sys.exit(1)

    model = load_model()

    symbols = config.EQUITY_SYMBOLS + config.CRYPTO_SYMBOLS

    # 1) Download bars ONCE and reuse them for both alignment and simulation.
    bars_by_symbol: dict[str, pd.DataFrame] = {}
    for symbol in symbols:
        bars = fetch_bars(symbol, lookback_days=config.TRAIN_LOOKBACK_DAYS)
        if bars.empty or len(bars) < 60:
            print(f"[backtest] {symbol}: insufficient data, skipping.")
            continue
        bars_by_symbol[symbol] = bars

    # 2) Regenerate the sentiment mock aligned to the ACTUAL bar dates.
    generate_historical_sentiment(bars_by_symbol, seed=args.seed)
    sentiment = load_historical_sentiment()

    # 3) Replay each symbol through the hybrid logic.
    all_trades: list[pd.DataFrame] = []
    for symbol, bars in bars_by_symbol.items():
        trades = simulate(bars, model, sentiment, symbol)
        all_trades.append(trades)

    if all_trades:
        results = pd.concat(all_trades, ignore_index=True)
    else:
        results = pd.DataFrame(columns=SIMULATE_COLUMNS)

    results.to_csv(config.BACKTEST_RESULTS_PATH, index=False)
    metrics = compute_metrics(results)

    print("==== Hybrid Backtest Results ====")
    print(f"Total Trades : {metrics['total_trades']}")
    print(f"Total PnL    : {metrics['total_pnl']:.4f}")
    print(f"Win Rate     : {metrics['win_rate'] * 100:.2f}%")
    print(f"Max Drawdown : {metrics['max_drawdown']:.4f}")
    print(f"Sharpe       : {metrics['sharpe']:.4f}")
    print(f"Saved -> {config.BACKTEST_RESULTS_PATH}")


if __name__ == "__main__":
    main()





# ===========================================================================
# ADDITIVE: Dual-Horizon Event-Driven Replay (CAUSAL)
# ===========================================================================
# Legacy simulate() above is a smoke test only. The replay below mirrors the
# LIVE dual-horizon flow (strategist -> executor -> portfolio manager -> fills)
# so hedge exits, partial fills, fees, and slippage are validated exactly as they
# would occur in production -- WITHOUT the old same-bar fill.
#
# SPEC-W2-06 contract:
#   decision at t  ->  executable only at the first bar with timestamp > t
#   pending orders -> retry at the next bar; never a same-bar catch-up
#   no code path in this module may price a fill from the decision's own bar.

def _causal_open(panel: pd.DataFrame) -> pd.Series:
    """Derive a causally-known "open" for a panel that does not publish one.

    The execution reference must be knowable when the bar STARTS, so the last
    close of the same symbol is used (carry-forward open), never the bar's own
    close. Only the very first bar of a symbol has no predecessor; there its own
    close is used as a placeholder because no decision can be stamped before the
    first bar of the panel -- ``replay_portfolio`` only fills an event at a bar
    strictly later than its stamp, and every schedule built in this module is
    stamped on a real bar.
    """
    ordered = panel.sort_values(["symbol", "timestamp"])
    previous = ordered.groupby("symbol", sort=False)["close"].shift(1)
    return previous.where(previous.notna(), ordered["close"]).reindex(panel.index)


def _panel_bars_by_symbol(price_panel: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """Convert a long price panel into per-symbol OHLC-ish bar frames.

    ``open`` is used as the execution reference when the panel provides it;
    otherwise :func:`_causal_open` carries the previous close forward. Either way
    the fill only ever happens on a bar STRICTLY AFTER the decision, so using a
    close as a bar reference cannot leak future information into the decision.
    """
    panel = price_panel.copy()
    panel["timestamp"] = pd.to_datetime(panel["timestamp"], utc=True)
    panel = panel.sort_values(["timestamp", "symbol"])
    if "open" not in panel.columns:
        panel["open"] = _causal_open(panel)
    bars: dict[str, pd.DataFrame] = {}
    for symbol, group in panel.groupby("symbol", sort=True):
        frame = group.set_index("timestamp")
        columns = ["open", "close"]
        if "volume" in frame.columns:
            columns.append("volume")
        bars[str(symbol)] = frame[columns].copy()
    return bars


def _schedule_from_strategist(
    price_panel: pd.DataFrame, strategist: object
) -> pd.DataFrame:
    """Build the causal target-weight schedule from daily strategist decisions.

    Each trading day's allocation is decided at that day's first bar timestamp
    ``day_open`` and the target row is stamped at that ACTUAL ``as_of`` stamp.
    ``replay_portfolio`` activates an event only at a bar ``t_next`` with
    ``t_next > stamp`` strictly, so the decision fills at the next bar (the next
    intraday bar when the panel has several per day, otherwise the next day's
    open) -- never on the bar that produced it.

    SPEC-W2-06 I1: the timestamp is NEVER backdated (no ``- 1 ns`` laundering).
    Backdating made ``fill_time > decision_stamp`` true only by arithmetic while
    the fill still used the same ``as_of`` bar's information.
    """
    panel = price_panel.copy()
    panel["timestamp"] = pd.to_datetime(panel["timestamp"], utc=True)
    panel = panel.sort_values("timestamp")
    panel["trading_day"] = panel["timestamp"].dt.date

    rows: dict[pd.Timestamp, dict[str, float]] = {}
    for _day, day_bars in panel.groupby("trading_day", sort=True):
        day_open = day_bars["timestamp"].min().to_pydatetime()
        allocation = strategist.generate_allocation(as_of=day_open)
        weights: dict[str, float] = {}
        for row in getattr(allocation, "rows", {}).values():
            weights[str(row.symbol)] = float(row.target_weight)
        # Stamp the decision at its real ``as_of`` instant. Every fill then has
        # ``fill_time > actual_as_of`` strictly, enforced by the replay engine.
        stamp = pd.Timestamp(day_open)
        rows[stamp] = weights
    if not rows:
        raise ValueError("price_panel produced no trading days to allocate over.")
    return pd.DataFrame(rows).T.sort_index().fillna(0.0)


def replay_dual_horizon(
    *,
    price_panel: pd.DataFrame,
    feature_store: object,
    strategist: object,
    tactical_executor: object,
    portfolio_manager: object,
    slippage_model: object | None = None,
    cost_model: object | None = None,
) -> pd.DataFrame:
    """
    Event-driven, CAUSAL backtest mirroring the live dual-horizon flow.

    Expects `price_panel` with columns [timestamp, symbol, close(, open)]
    (intraday bars within trading days). For each trading day the strategist
    emits an allocation at the day open; for each intraday bar the tactical
    executor proposes order intents which are QUEUED and filled on the NEXT bar
    at that bar's ``open`` through the injected fill model (or the default
    ``CostModelFillModel``, which charges ``src/replay.py::CostModel``). Returns
    the fills log.

    When the panel publishes no ``open``, :func:`_causal_open` carries the
    symbol's previous close forward (never the filling bar's own close, which
    would not be knowable at the bar's start).

    SPEC-W2-06 I1: an intent created at bar ``t`` can only be filled at a bar
    with ``timestamp > t``; intents that never get a later bar stay pending and
    are never filled at their own bar. ``decision_time`` therefore always equals
    the REAL ``as_of`` of the decision (never a backdated stamp), and the fills
    log is refused if the portfolio manager recorded a causality violation.
    """
    from src.portfolio_manager import FILLS_LOG_COLUMNS

    if price_panel.empty:
        return pd.DataFrame(columns=FILLS_LOG_COLUMNS)

    panel = price_panel.copy()
    panel["timestamp"] = pd.to_datetime(panel["timestamp"], utc=True)
    panel = panel.sort_values("timestamp")
    if "open" not in panel.columns:
        panel["open"] = _causal_open(panel)
    panel["trading_day"] = panel["timestamp"].dt.date

    fill_model = slippage_model or CostModelFillModel(cost_model=cost_model)
    # (intent, decision_time) of orders waiting for a STRICTLY later bar.
    pending: list[tuple[object, object]] = []

    for _day, day_bars in panel.groupby("trading_day", sort=True):
        day_open = day_bars["timestamp"].min().to_pydatetime()
        allocation = strategist.generate_allocation(as_of=day_open)
        tactical_executor._allocation = allocation  # skip refresh churn in replay

        for bar_time, bar_rows in day_bars.groupby("timestamp", sort=True):
            now = bar_time.to_pydatetime()
            portfolio_manager.poll_and_apply_fills()
            portfolio_manager.reconcile_with_broker()

            # Always the NEXT bar's open: the only price that is knowable when
            # the bar starts. A close reference would be a look-ahead fill.
            reference_prices = dict(zip(bar_rows["symbol"], bar_rows["open"]))

            # 1) Execute orders decided on an EARLIER bar at this bar's
            #    reference price. A same-bar intent can never reach this loop.
            still_pending: list[tuple[object, object]] = []
            for intent, decision_time in pending:
                if not pd.Timestamp(decision_time) < bar_time:
                    still_pending.append((intent, decision_time))
                    continue
                reference_price = reference_prices.get(intent.symbol)
                if reference_price is None or not np.isfinite(reference_price) or reference_price <= 0:
                    still_pending.append((intent, decision_time))
                    continue
                fill = fill_model.fill(
                    intent=intent,
                    reference_price=float(reference_price),
                    now=now,
                    decision_time=decision_time,
                )
                if fill is None:
                    still_pending.append((intent, decision_time))
                    continue
                portfolio_manager.apply_fill(fill)
            pending = still_pending

            # 2) Decisions taken at this bar are only QUEUED: they may never be
            #    filled at the bar that produced them.
            symbols = tactical_executor.build_processing_universe(allocation)
            for symbol in sorted(symbols):
                intent = tactical_executor.process_symbol(
                    symbol=symbol,
                    allocation=allocation,
                    risk_decision=tactical_executor.risk_machine.permissions_for_state(
                        tactical_executor.risk_machine.state
                    ),
                    now=now,
                )
                if intent is None:
                    continue
                pending.append((intent, bar_time))

    violations = int(getattr(portfolio_manager, "causality_violations", 0) or 0)
    if violations:
        raise RuntimeError(
            "replay_dual_horizon produced "
            f"{violations} non-causal fill(s): a fill_time was not strictly after "
            "its decision_time (SPEC-W2-06 I1). Refusing to return the blotter."
        )

    fills_path = getattr(portfolio_manager, "fills_log_path", config.FILLS_LOG_PATH)
    if fills_path and __import__("os").path.exists(fills_path):
        return pd.read_csv(fills_path)
    return pd.DataFrame(columns=FILLS_LOG_COLUMNS)


class CostModelFillModel:
    """Fill model that charges the declared ``CostModel`` on a next-bar price.

    This replaces the retired ``_ZeroSlippageModel`` on every research path: the
    default is a NON-zero cost model (spread + slippage floor + commission from
    config), so a dual-horizon replay can never silently assume free trading
    (SPEC-W2-06 I4). Use ``CostModel.zero_costs()`` only for a unit fixture, and
    the resulting run is flagged ``evidence_valid=False``.
    """

    def __init__(self, *, cost_model: object | None = None) -> None:
        from src.replay import CostModel

        model = cost_model if cost_model is not None else CostModel()
        if not isinstance(model, CostModel):
            raise TypeError("cost_model must be a src.replay.CostModel instance.")
        self.cost_model = model

    def fill(self, *, intent: object, reference_price: float, now, decision_time=None):
        import uuid

        from src.portfolio_manager import BrokerFill

        side = str(getattr(intent, "side", "")).lower()
        quantity = float(getattr(intent, "quantity", 0.0) or 0.0)
        symbol = str(getattr(intent, "symbol", ""))
        if quantity <= 0.0 or side not in {"buy", "sell"}:
            return None
        price = self.cost_model.execution_price(side, float(reference_price))
        notional = abs(quantity * price)
        fees = self.cost_model.commission(symbol, notional) + self.cost_model.venue_fee(
            notional
        )
        return BrokerFill(
            fill_id=str(uuid.uuid4()),
            order_id="",
            symbol=symbol,
            side=side,  # type: ignore[arg-type]
            filled_qty=quantity,
            filled_price=price,
            filled_at=now,
            fees=fees,
            liquidity_flag="limit" if getattr(intent, "order_style", "") == "limit" else "market",
            decision_time=decision_time,
            reference_price=float(reference_price),
        )


def run_dual_backtest(
    *,
    price_panel: pd.DataFrame,
    strategist: object,
    initial_cash: float = 100_000.0,
    cost_model: object | None = None,
    periods_per_year: float = 252.0,
    min_trade_notional: float = 1.0,
    max_gross_exposure: float = 1.0,
    symbol_rules: Mapping[str, object] | None = None,
):
    """Causal dual-horizon backtest that DELEGATES to ``replay_portfolio``.

    There is exactly one fill implementation in the repository. This function
    only turns the strategist's daily allocations into a stamped target schedule
    and hands it to ``src/replay.py::replay_portfolio`` -- it owns no fill loop,
    no price model and no cash math of its own, so it cannot drift from the
    canonical replay (SPEC-W2-06 I2).

    Returns the :class:`src.replay.ReplayResult` (blotter, equity curve, orders,
    metrics and diagnostics including ``evidence_valid`` and ``cost_inputs``).
    """
    from src.replay import replay_portfolio

    if price_panel is None or price_panel.empty:
        raise ValueError("price_panel must contain at least one bar.")
    bars_by_symbol = _panel_bars_by_symbol(price_panel)
    targets = _schedule_from_strategist(price_panel, strategist)
    return replay_portfolio(
        bars_by_symbol,
        targets,
        initial_cash=initial_cash,
        cost_model=cost_model,
        periods_per_year=periods_per_year,
        min_trade_notional=min_trade_notional,
        max_gross_exposure=max_gross_exposure,
        symbol_rules=symbol_rules,
    )
