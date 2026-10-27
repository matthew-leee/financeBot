"""
FinRobot daily report filter + macro-overlay hedge selection.

This module is read-only and defensive. It loads a daily sentiment report
(produced out-of-band by FinRobot/an LLM) and provides two things:

  1. is_trade_allowed(): does a symbol clear the daily sentiment threshold?
  2. select_hedge_asset(): which inverse ETF is most negatively correlated to
     the target over a trailing window (Dynamic Correlation Hedging).

SPEC-W2-01 / FBOT-03(a) semantics: sentiment is a VETO, never a pivot trigger.
A weak/missing score makes the execution loop DECLINE the trade (no order, no
PnL row). The retired "Active Pivot" -- buying an inverse ETF whenever sentiment
was lukewarm -- is gone; those ETFs have daily-reset decay and were structurally
negative after costs.

select_hedge_asset() therefore has exactly ONE caller shape: the explicit macro
hedge overlay in ``src/execution.py`` (``_apply_macro_hedge_overlay``), reachable
only with ``config.MACRO_HEDGE_OVERLAY_ENABLED`` plus a confirmed RISK_OFF macro
state, a correlation bound and a passing net-edge hurdle. It still fails safe: if
no candidate clears the correlation bound it returns None and the caller declines.
"""

from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd

import config


def load_sentiment(path: str | None = None) -> dict:
    """Load the daily sentiment JSON. Returns an empty dict on any failure.

    SPEC-W2-01: an explicit weak score is a VETO, never a signal to rotate
    capital into an inverse ETF (see :func:`select_hedge_asset` for the only
    remaining -- macro-overlay-gated -- hedge route).
    """
    path = path or config.DAILY_SENTIMENT_PATH
    if not os.path.exists(path):
        print(
            f"[sentiment] No report at {path}; missing-score semantics apply "
            f"(SENTIMENT_MISSING_IS_PASS={config.SENTIMENT_MISSING_IS_PASS})."
        )
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            print("[sentiment] Report is not a JSON object; ignoring.")
            return {}
        return data
    except Exception as exc:  # noqa: BLE001 -- never crash the loop on a bad report
        print(f"[sentiment] Failed to parse {path}: {exc}")
        return {}


def get_score(report: dict, symbol: str) -> float | None:
    """
    Extract the numeric sentiment score for a symbol from a loaded report.

    Sentiment is keyed by the equity ticker (e.g. "SPY"). Crypto pairs like
    "BTC/USD" fall back to their base asset. Returns None if unavailable.
    """
    key = symbol.split("/")[0]
    entry = report.get(key) or report.get(symbol)
    if entry is None:
        return None

    # Accept either {"SPY": 7.2} or {"SPY": {"score": 7.2, ...}}.
    if isinstance(entry, dict):
        raw = entry.get("score")
    else:
        raw = entry

    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def is_trade_allowed(
    report: dict,
    symbol: str,
    min_score: float = config.SENTIMENT_MIN_SCORE,
) -> bool:
    """
    True if the symbol clears the daily sentiment threshold.

    Missing/invalid scores follow ``config.SENTIMENT_MISSING_IS_PASS``:
      * True (default) -> NEUTRAL-PASS: trade the target normally, so a
        partial daily report does not silence the whole allowed universe.
      * False -> treat a missing score as weak (the caller then declines it).

    An EXPLICIT score below min_score ALWAYS vetoes regardless of the flag --
    only absence is neutral, never bad news. The caller declines the trade; it
    never pivots into a hedge (SPEC-W2-01).
    """
    score = get_score(report, symbol)
    if score is None:
        return bool(getattr(config, "SENTIMENT_MISSING_IS_PASS", False))
    return score >= min_score


# ---------------------------------------------------------------------------
# Dynamic Correlation Hedging
# ---------------------------------------------------------------------------

def daily_returns(bars: pd.DataFrame) -> pd.Series:
    """
    Trailing daily returns from a bar frame''s close.

    Resamples to calendar-day closes first so hourly and daily feeds align on a
    common index before correlation. Empty/short input -> empty series.
    """
    if bars is None or bars.empty or "close" not in bars.columns:
        return pd.Series(dtype="float64")
    close = bars["close"].copy()
    try:
        # Collapse intraday bars to one close per day (no-op for daily data).
        close = close.resample("1D").last().dropna()
    except (TypeError, ValueError):
        # Non-datetime index -> use as-is (already one point per period).
        pass
    return close.pct_change().dropna()


def select_hedge_asset(
    target_symbol: str,
    safe_list: list[str] | None = None,
    bar_fetcher=None,
    lookback_days: int | None = None,
    exclude: set[str] | None = None,
    max_corr: float | None = None,
) -> str | None:
    """
    Pick the inverse ETF most negatively correlated to the target.

    Fetches trailing daily returns for the target and each candidate in
    safe_list, computes the Pearson correlation on the overlapping dates, and
    returns the ETF with the STRONGEST (most negative) correlation.

    Candidates whose correlation is >= ``max_corr`` are REJECTED. The default
    (``None``) reads ``config.HEDGE_MAX_CORR`` at CALL time (0.0 -> strictly
    negative), so an env/monkeypatch change takes effect without reimporting.
    A hedge that moves with the target is not a hedge, and selecting the
    least-positive name can silently double exposure instead of offsetting it.
    Raise the bound only with evidence that a positively-correlated name still
    reduces portfolio variance.

    ``exclude`` skips candidates that cannot currently be expressed (e.g.
    non-fractionable assets below the whole-share threshold at the active
    profile) so the runner-up is selected instead of a guaranteed broker
    rejection. Exclusion is tier-aware by construction: a name excluded at
    $5 clips becomes eligible again at larger caps without config changes.

    Returns None if no candidate yields a computable correlation -- the caller
    then declines the trade instead of hedging blindly.

    SPEC-W2-01: NOT called on the sentiment path. Its single caller is the
    explicit macro hedge overlay in ``src/execution.py``, which additionally
    requires ``config.MACRO_HEDGE_OVERLAY_ENABLED``, a confirmed RISK_OFF macro
    state and a passing all-in net-edge hurdle.
    """
    safe_list = safe_list if safe_list is not None else config.INVERSE_SAFE_LIST
    lookback_days = lookback_days or config.HEDGE_CORR_LOOKBACK_DAYS
    # Resolve at call time so runtime config overrides are honoured.
    max_corr = config.HEDGE_MAX_CORR if max_corr is None else max_corr
    excluded = {s.upper() for s in (exclude or set())}

    if bar_fetcher is None:
        from src.data import fetch_bars as bar_fetcher  # lazy import, testable

    target_bars = bar_fetcher(target_symbol, lookback_days=lookback_days)
    target_ret = daily_returns(target_bars)
    if target_ret.empty:
        print(f"[hedge] No target returns for {target_symbol}; cannot hedge.")
        return None

    best_symbol: str | None = None
    best_corr = np.inf  # we minimize correlation (most negative wins)

    for etf in safe_list:
        if etf == target_symbol:
            continue
        if etf.upper() in excluded:
            print(f"[hedge] {etf}: excluded from selection (not expressible).")
            continue
        etf_ret = daily_returns(bar_fetcher(etf, lookback_days=lookback_days))
        if etf_ret.empty:
            continue

        aligned = pd.concat([target_ret, etf_ret], axis=1, join="inner").dropna()
        if len(aligned) < 2:
            continue

        # A zero-variance leg has undefined correlation; skip it cleanly instead
        # of letting numpy emit a divide-by-zero RuntimeWarning.
        if aligned.iloc[:, 0].std() == 0 or aligned.iloc[:, 1].std() == 0:
            continue

        corr = aligned.iloc[:, 0].corr(aligned.iloc[:, 1])
        if corr is None or pd.isna(corr):
            continue

        # A hedge must actually DIVERSIFY. Picking the least-correlated candidate
        # without this bound silently buys the best-correlated (positive) name
        # when no inverse is available, doubling the exposure it was meant to
        # offset. Fail closed instead: no qualifying inverse -> no hedge.
        # `>=` keeps the default (max_corr == 0.0) STRICTLY negative: a candidate
        # that is merely uncorrelated is not an inverse hedge.
        if corr >= max_corr:
            print(
                f"[hedge] {etf}: corr={corr:.3f} does not clear "
                f"the max_corr={max_corr:.3f} bound; rejected."
            )
            continue

        if corr < best_corr:
            best_corr = corr
            best_symbol = etf

    if best_symbol is not None:
        print(f"[hedge] {target_symbol} -> {best_symbol} (corr={best_corr:.3f}).")
    else:
        print(f"[hedge] No hedge candidate found for {target_symbol}.")
    return best_symbol
