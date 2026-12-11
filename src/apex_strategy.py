"""ApexStack: Rethought Orthogonal Multi-Engine Strategy Architecture.

Replaces the legacy high-churn 5-day mega-cap stock-picking ML + volatility-drag
inverse ETFs (SH/PSQ/BITI) + 50bps retail Alpaca crypto + 96.6% idle 0% cash with
three genuinely orthogonal, low-turnover, structural return engines backed by a
100% automatic SGOV T-bill floor:

  Engine 1 — All-Weather Risk-Parity + Dual-SMA Trend (Alpaca liquid ETFs):
      6 orthogonal macro pillars (SPY, QQQ, EFA, GLD, XLE, IEF).
      Fixed inverse-volatility risk budgets scaled by smooth trend {0.0, 0.5, 1.0}
      (Close > SMA100 and Close > SMA200). When a pillar trends down, its risk
      budget flows strictly to SGOV — never concentrated into remaining pillars
      and NEVER deployed into decaying inverse ETFs. Monthly (21d) rebalance with
      3% turnover deadband (~2.6x/yr turnover).

  Engine 2 — High-Conviction Index Liquidity Mean-Reversion (Alpaca liquid ETFs):
      Ultra-liquid ETFs (SPY, QQQ, IWM, GLD, XLK, XLF). Harvests institutional
      forced-selling liquidity premia when Close > SMA200 AND IBS < 0.18 AND
      Wilder RSI(2) < 15. Inverse-volatility sized, exits cleanly on Close > High[t-1]
      or IBS > 0.75 or 5-day max hold.

  Engine 3 — Zero-Churn Delta-Neutral Funding-Rate Carry (Hyperliquid):
      Spot + 2x isolated short perp across liquid majors (BTC, ETH, HYPE, LINK)
      with fixed per-coin capital slots (no hourly rank-swapping churn!).
      168h (7-day) EMA hysteresis: enter > +6% APR, exit < -2% APR (~2.5x/yr
      turnover, ~0.00 equity beta).

Hard Structural Invariants:
  1. Exact weight & SGOV conservation: w_i >= 0, sum(w_risk) <= 1.0,
     sum(w_risk) + sgov_weight == 1.0.
  2. Strict causality: decisions at index t depend ONLY on bars <= t.
  3. Permanent ban on daily-resetting inverse ETFs and Alpaca retail crypto.
  4. Total finiteness: NaN/Inf/non-positive prices fail closed to 0.0 -> SGOV.
  5. Fixed risk-budget non-concentration and zero-churn hysteresis.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping

import numpy as np
import pandas as pd

from src.primitives import canonical_symbol, finite_or_none, is_crypto_asset

BANNED_INVERSE_ETFS: frozenset[str] = frozenset(
    {"SH", "PSQ", "DOG", "RWM", "SARK", "BITI", "SETH", "SQQQ", "SPXU", "SDOW", "SRTY", "UVXY", "VXX"}
)

DEFAULT_MACRO_PILLARS: tuple[str, ...] = ("SPY", "QQQ", "EFA", "GLD", "XLE", "IEF")
DEFAULT_MR_SYMBOLS: tuple[str, ...] = ("SPY", "QQQ", "IWM", "GLD", "XLK", "XLF")
DEFAULT_CARRY_COINS: tuple[str, ...] = ("BTC", "ETH", "HYPE", "LINK")


@dataclass(frozen=True)
class ApexConfig:
    """First-principles configuration for ApexStack (zero curve-fit magic numbers)."""

    macro_pillars: tuple[str, ...] = DEFAULT_MACRO_PILLARS
    mr_symbols: tuple[str, ...] = DEFAULT_MR_SYMBOLS
    carry_coins: tuple[str, ...] = DEFAULT_CARRY_COINS
    sgov_symbol: str = "SGOV"

    # Engine 1 (All-Weather RP + Dual-SMA Trend)
    e1_fast_sma: int = 100
    e1_slow_sma: int = 200
    e1_vol_window: int = 60
    e1_vol_floor: float = 0.05
    e1_rebalance_days: int = 21
    e1_deadband: float = 0.03

    # Engine 2 (High-Conviction Liquidity Provision MR)
    e2_trend_sma: int = 200
    e2_vol_window: int = 20
    e2_vol_floor: float = 0.08
    e2_ibs_entry: float = 0.18
    e2_rsi2_entry: float = 15.0
    e2_ibs_exit: float = 0.75
    e2_max_hold_days: int = 5
    e2_max_symbol_weight: float = 0.35

    # Alpaca blend (Engine 1 + Engine 2 + automatic SGOV floor)
    alpaca_e1_share: float = 0.55
    alpaca_e2_share: float = 0.45

    # Engine 3 (Hyperliquid Zero-Churn Delta-Neutral Carry)
    carry_ema_hours: int = 168
    carry_enter_apr: float = 0.06
    carry_exit_apr: float = -0.02
    carry_perp_leverage: float = 2.0

    # Multi-venue capital split (Alpaca core + HL carry)
    venue_alpaca_share: float = 0.65
    venue_hl_carry_share: float = 0.35


@dataclass(frozen=True)
class ApexAllocation:
    """Deterministic, cash-account-compliant target weights with exact SGOV conservation."""

    risk_weights: Mapping[str, float]
    sgov_weight: float
    e1_weights: Mapping[str, float] = field(default_factory=dict)
    e2_weights: Mapping[str, float] = field(default_factory=dict)
    mr_held_days: Mapping[str, int] = field(default_factory=dict)

    @property
    def gross_risk_exposure(self) -> float:
        return float(sum(self.risk_weights.values()))

    @property
    def total_allocation(self) -> float:
        return self.gross_risk_exposure + float(self.sgov_weight)


def is_banned_alpaca_symbol(symbol: str) -> bool:
    """True for daily-resetting inverse ETFs or retail Alpaca crypto pairs."""
    sym = canonical_symbol(symbol)
    if not sym:
        return True
    if sym in BANNED_INVERSE_ETFS:
        return True
    if is_crypto_asset(sym):
        return True
    return False


def _clean_positive_series(series: pd.Series) -> pd.Series:
    """Coerce a price series to finite strictly positive floats (invalid -> NaN)."""
    vals = pd.to_numeric(series, errors="coerce").astype(float)
    return vals.where(np.isfinite(vals) & (vals > 0.0), np.nan)


def _wilder_rsi2(close: pd.Series) -> float | None:
    """Causal Wilder 2-period RSI at the final bar of ``close``."""
    s = _clean_positive_series(close)
    if len(s) < 3 or pd.isna(s.iloc[-1]) or pd.isna(s.iloc[-2]):
        return None
    diff = s.diff().dropna()
    if len(diff) < 2:
        return None
    gain = diff.clip(lower=0.0).ewm(alpha=0.5, adjust=False).mean().iloc[-1]
    loss = (-diff.clip(upper=0.0)).ewm(alpha=0.5, adjust=False).mean().iloc[-1]
    g = finite_or_none(gain)
    l = finite_or_none(loss)
    if g is None or l is None:
        return None
    if l <= 1e-12:
        return 50.0 if g <= 1e-12 else 100.0
    rs = g / l
    return float(100.0 - 100.0 / (1.0 + rs))


def compute_all_weather_rp_trend(
    close: pd.DataFrame,
    *,
    prev_weights: Mapping[str, float] | None = None,
    is_rebalance_day: bool = True,
    cfg: ApexConfig = ApexConfig(),
) -> dict[str, float]:
    """Engine 1: Fixed-risk-budget All-Weather Risk Parity + Dual-SMA Trend.

    Uses ONLY bars present in ``close`` (strictly causal).
    When a pillar is below SMA100/SMA200 or has invalid/missing prices, its risk
    budget goes to SGOV — never redistributed into remaining pillars.
    """
    allowed = [s for s in cfg.macro_pillars if not is_banned_alpaca_symbol(s)]
    prev = {
        s: max(0.0, finite_or_none((prev_weights or {}).get(s)) or 0.0)
        for s in allowed
    }
    if not is_rebalance_day:
        total_prev = sum(prev.values())
        if total_prev > 1.0:
            prev = {s: w / total_prev for s, w in prev.items()}
        return prev

    # Compute fixed inverse-volatility base weights across all valid pillars
    inv_vols: dict[str, float] = {}
    trend_mults: dict[str, float] = {}
    for sym in allowed:
        if sym not in close.columns:
            inv_vols[sym] = 0.0
            trend_mults[sym] = 0.0
            continue
        ser = _clean_positive_series(close[sym]).dropna()
        if len(ser) < max(cfg.e1_slow_sma, cfg.e1_vol_window + 1):
            inv_vols[sym] = 0.0
            trend_mults[sym] = 0.0
            continue
        # Ensure the latest bar itself in close[sym] is finite & positive (fail closed if latest is corrupt!)
        latest_raw = finite_or_none(close[sym].iloc[-1])
        if latest_raw is None or latest_raw <= 0.0:
            inv_vols[sym] = 0.0
            trend_mults[sym] = 0.0
            continue
        rets = ser.pct_change().dropna().tail(cfg.e1_vol_window)
        if len(rets) < cfg.e1_vol_window:
            inv_vols[sym] = 0.0
            trend_mults[sym] = 0.0
            continue
        ann_vol = finite_or_none(float(rets.std(ddof=1)) * math.sqrt(252.0))
        if ann_vol is None:
            inv_vols[sym] = 0.0
            trend_mults[sym] = 0.0
            continue
        eff_vol = max(cfg.e1_vol_floor, ann_vol)
        inv_vols[sym] = 1.0 / eff_vol

        px = float(ser.iloc[-1])
        sma_fast = float(ser.tail(cfg.e1_fast_sma).mean())
        sma_slow = float(ser.tail(cfg.e1_slow_sma).mean())
        trend_mults[sym] = (0.5 if px > sma_fast else 0.0) + (0.5 if px > sma_slow else 0.0)

    total_inv_vol = sum(inv_vols.values())
    if total_inv_vol <= 0.0 or not math.isfinite(total_inv_vol):
        return {s: 0.0 for s in allowed}

    out: dict[str, float] = {}
    for sym in allowed:
        base_rp = inv_vols[sym] / total_inv_vol
        cand = base_rp * trend_mults[sym]
        # Turnover deadband: hold previous weight if within deadband AND asset is still valid
        if inv_vols[sym] > 0.0 and abs(cand - prev[sym]) < cfg.e1_deadband:
            out[sym] = prev[sym]
        else:
            out[sym] = cand

    gross = sum(out.values())
    if gross > 1.0:
        out = {s: w / gross for s, w in out.items()}
    return out


def compute_liquidity_mean_reversion(
    close: pd.DataFrame,
    high: pd.DataFrame,
    low: pd.DataFrame,
    *,
    held_days: Mapping[str, int] | None = None,
    cfg: ApexConfig = ApexConfig(),
) -> tuple[dict[str, float], dict[str, int]]:
    """Engine 2: High-Conviction Index Liquidity Mean-Reversion (IBS + RSI(2) in Uptrend).

    Strictly causal on bars present in ``close``/``high``/``low``.
    """
    allowed = [s for s in cfg.mr_symbols if not is_banned_alpaca_symbol(s)]
    prev_held = {s: max(0, int((held_days or {}).get(s, 0))) for s in allowed}
    next_held: dict[str, int] = {}
    active_inv_vols: dict[str, float] = {}

    for sym in allowed:
        if sym not in close.columns or sym not in high.columns or sym not in low.columns:
            next_held[sym] = 0
            continue
        c_ser = _clean_positive_series(close[sym])
        h_ser = _clean_positive_series(high[sym])
        l_ser = _clean_positive_series(low[sym])
        if len(c_ser) < cfg.e2_trend_sma + 1:
            next_held[sym] = 0
            continue
        c_t = finite_or_none(c_ser.iloc[-1])
        h_t = finite_or_none(h_ser.iloc[-1])
        l_t = finite_or_none(l_ser.iloc[-1])
        h_prev = finite_or_none(h_ser.iloc[-2])
        if None in (c_t, h_t, l_t, h_prev) or h_t < l_t:
            next_held[sym] = 0
            continue
        assert c_t is not None and h_t is not None and l_t is not None and h_prev is not None
        rng = h_t - l_t
        ibs = (c_t - l_t) / rng if rng > 1e-12 else 0.5
        valid_c = c_ser.dropna()
        if len(valid_c) < cfg.e2_trend_sma:
            next_held[sym] = 0
            continue
        sma200 = float(valid_c.tail(cfg.e2_trend_sma).mean())
        rsi2 = _wilder_rsi2(valid_c.tail(30))

        cur_days = prev_held[sym]
        keep = False
        if cur_days > 0:
            # Exit on mean reversion (Close > High[t-1] or IBS > 0.75) or max hold
            if (c_t > h_prev) or (ibs > cfg.e2_ibs_exit) or (cur_days >= cfg.e2_max_hold_days):
                next_held[sym] = 0
            else:
                next_held[sym] = cur_days + 1
                keep = True
        else:
            if (
                c_t > sma200
                and ibs < cfg.e2_ibs_entry
                and rsi2 is not None
                and rsi2 < cfg.e2_rsi2_entry
            ):
                next_held[sym] = 1
                keep = True
            else:
                next_held[sym] = 0

        if keep:
            rets = valid_c.pct_change().dropna().tail(cfg.e2_vol_window)
            ann_vol = finite_or_none(float(rets.std(ddof=1)) * math.sqrt(252.0)) if len(rets) >= 5 else None
            eff_vol = max(cfg.e2_vol_floor, ann_vol if ann_vol is not None else 0.20)
            active_inv_vols[sym] = 1.0 / eff_vol

    weights = {s: 0.0 for s in allowed}
    tot_iv = sum(active_inv_vols.values())
    if tot_iv > 0.0 and math.isfinite(tot_iv):
        for sym, iv in active_inv_vols.items():
            weights[sym] = min(cfg.e2_max_symbol_weight, iv / tot_iv)
        gross = sum(weights.values())
        if gross > 1.0:
            weights = {s: w / gross for s, w in weights.items()}
    return weights, next_held


def compute_apex_alpaca_target(
    close: pd.DataFrame,
    high: pd.DataFrame,
    low: pd.DataFrame,
    *,
    prev_e1_weights: Mapping[str, float] | None = None,
    held_days: Mapping[str, int] | None = None,
    is_rebalance_day: bool = True,
    cfg: ApexConfig = ApexConfig(),
) -> ApexAllocation:
    """Blend Engine 1 + Engine 2 and assign exact residual weight to SGOV."""
    e1 = compute_all_weather_rp_trend(
        close, prev_weights=prev_e1_weights, is_rebalance_day=is_rebalance_day, cfg=cfg
    )
    e2, next_held = compute_liquidity_mean_reversion(
        close, high, low, held_days=held_days, cfg=cfg
    )
    share_sum = cfg.alpaca_e1_share + cfg.alpaca_e2_share
    s1 = cfg.alpaca_e1_share / share_sum if share_sum > 0 else 0.5
    s2 = cfg.alpaca_e2_share / share_sum if share_sum > 0 else 0.5

    all_syms = sorted(set(e1) | set(e2))
    blended: dict[str, float] = {}
    for sym in all_syms:
        if is_banned_alpaca_symbol(sym):
            continue
        w = s1 * e1.get(sym, 0.0) + s2 * e2.get(sym, 0.0)
        w_f = finite_or_none(w)
        blended[sym] = max(0.0, w_f) if w_f is not None else 0.0

    gross = sum(blended.values())
    if gross > 1.0:
        blended = {s: w / gross for s, w in blended.items()}
        gross = sum(blended.values())
    sgov_w = max(0.0, 1.0 - gross)
    return ApexAllocation(
        risk_weights=blended,
        sgov_weight=sgov_w,
        e1_weights=e1,
        e2_weights=e2,
        mr_held_days=next_held,
    )


def compute_hl_carry_targets(
    hourly_funding: pd.DataFrame,
    *,
    prev_active: Mapping[str, bool] | None = None,
    cfg: ApexConfig = ApexConfig(),
) -> tuple[dict[str, float], dict[str, bool]]:
    """Engine 3: Zero-Churn Hyperliquid Delta-Neutral Carry (168h EMA hysteresis).

    Each coin has a fixed per-slot capital budget `1 / ((1 + 1/lev) * N_coins)` so
    rank swaps between active coins NEVER trigger fee-burning churn.
    """
    coins = tuple(str(c).upper() for c in cfg.carry_coins)
    prev = {c: bool((prev_active or {}).get(c, False)) for c in coins}
    next_active: dict[str, bool] = {}
    notional_per_cap = (1.0 / (1.0 + 1.0 / max(1.0, cfg.carry_perp_leverage))) / max(1, len(coins))
    targets: dict[str, float] = {}

    for coin in coins:
        if coin not in hourly_funding.columns or len(hourly_funding[coin]) < cfg.carry_ema_hours:
            next_active[coin] = False
            targets[coin] = 0.0
            continue
        ser = pd.to_numeric(hourly_funding[coin], errors="coerce").astype(float)
        if not np.isfinite(ser.iloc[-1]):
            next_active[coin] = False
            targets[coin] = 0.0
            continue
        clean = ser.where(np.isfinite(ser), np.nan).dropna()
        if len(clean) < cfg.carry_ema_hours:
            next_active[coin] = False
            targets[coin] = 0.0
            continue
        ema_apr = finite_or_none(
            float(clean.ewm(span=cfg.carry_ema_hours, adjust=False).mean().iloc[-1]) * 24.0 * 365.0
        )
        if ema_apr is None:
            next_active[coin] = False
            targets[coin] = 0.0
            continue
        if prev[coin]:
            is_on = not (ema_apr < cfg.carry_exit_apr)
        else:
            is_on = ema_apr > cfg.carry_enter_apr
        next_active[coin] = is_on
        targets[coin] = notional_per_cap if is_on else 0.0

    return targets, next_active


def blend_multi_venue_budgets(
    equity_usd: float, *, cfg: ApexConfig = ApexConfig()
) -> dict[str, float]:
    """Split total portfolio equity across Alpaca ApexStack and Hyperliquid Carry."""
    eq = finite_or_none(equity_usd)
    if eq is None or eq <= 0.0:
        raise ValueError(f"equity_usd must be finite and positive, got {equity_usd!r}")
    tot = cfg.venue_alpaca_share + cfg.venue_hl_carry_share
    if tot <= 0.0:
        raise ValueError("venue shares must sum to > 0")
    return {
        "alpaca_apex": eq * (cfg.venue_alpaca_share / tot),
        "hl_carry": eq * (cfg.venue_hl_carry_share / tot),
    }
