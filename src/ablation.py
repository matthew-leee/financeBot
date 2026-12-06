"""Four-way paired ablation harness for FBOT-07 (SPEC-W2-08).

What this module is
-------------------
A *research accounting* harness, not a live trading strategy. It builds (or
loads) one identical bar panel, derives a causal target-weight schedule for each
variant from bars that were already closed, and runs every variant through
:func:`src.replay.replay_portfolio`. The replay is the only execution engine:
decisions are knowable at a bar timestamp and fills happen at a strictly later
bar open, with the complete :class:`src.replay.CostModel` charged on every fill.

The four variants
-----------------
``V0`` Baseline Legacy
    Active Pivot (weak sentiment -> inverse ETF), crypto spot churn, ungated
    duration/credit bond exposure, market orders.
``V1`` Legacy minus bleed
    Pivot retired (weak sentiment is a veto, not a pivot), crypto spot retired,
    the real :mod:`src.rate_guard` gate on duration/credit ETFs. Market orders
    remain, matching the end state of ``SPEC-W2-01..05``.
``V2`` Dual-Horizon Quant
    V1 plus a slower risk-adjusted trend engine, an all-in net-edge hurdle, a
    conservative limit-order entry policy, and the SGOV treasury sweep. Limit
    orders are modelled *conservatively*: the same ``CostModel`` spread and
    slippage are still charged (no passive fill improvement is credited), and
    the carry ledger is reported separately and excluded from trading alpha.
``V3`` Dual-Horizon + Intel + System 1 + SGOV
    ``unavailable`` in Wave 2. The report always says so explicitly; no metric
    is fabricated when the Wave 3-5 signal stack is absent.

Evidence rules implemented here
-------------------------------
* One ``CostModel`` INSTANCE is used for every variant (SPEC-W2-07 I3). A
  result that somehow used a different instance raises before a report exists.
* Every variant must have the same data window and symbol set (SPEC-W2-08 I1).
* ``trade_count >= config.MIN_TRADES_FOR_CLAIM`` is required before a
  significance claim; below that the report says ``insufficient_evidence``.
* Bootstrap resamples are seeded, deterministic, and use non-overlapping
  date blocks (5 trading days by default). Paired comparisons resample the
  SAME date blocks for both variants.
* The fixture deliberately contains a delisted symbol and a helper for missing
  symbols. They are reported by name, never silently dropped (survivorship).
* ``carry_pnl`` is a separate ledger line and is never added to trading
  expectancy (Wave 2 invariant 4).

This module never writes a report itself outside the caller-supplied root;
:func:`research_ablation.main` restricts that root to
``config.ABLATION_ARTIFACTS_DIR`` (SPEC-W2-08 I5).
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import subprocess
import tempfile
import zlib
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

import config
from src.analytics import sharpe_from_returns
from src.rate_guard import RateGuardState, evaluate_rate_guard, rate_guard_thresholds_dict
from src.replay import (
    CostModel,
    ReplayResult,
    SymbolRules,
    portfolio_metrics,
    replay_portfolio,
)

__all__ = [
    "AblationError",
    "AblationInvariantError",
    "VARIANT_IDS",
    "VARIANTS",
    "VariantSpec",
    "VariantResult",
    "Fixture",
    "build_default_cost_model",
    "build_fixture",
    "build_variant_targets",
    "run_variant",
    "run_ablation",
    "block_bootstrap_ci_95",
    "paired_block_bootstrap",
    "non_overlapping_returns",
    "write_report",
    "render_markdown",
    "wave3_5_artifact_status",
    "git_commit_info",
    "DEFAULT_WINDOW",
    "DEFAULT_SEED",
]

PROJECT_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_WINDOW: tuple[str, str] = ("2024-01-01", "2025-12-31")
DEFAULT_SEED: int = 20240101
FIXTURE_WARMUP_START: str = "2023-09-01"
BOOTSTRAP_WINDOW_DAYS: int = 5

VARIANT_IDS: tuple[str, ...] = ("V0", "V1", "V2", "V3")

EQUITY_TREND_SYMBOLS: tuple[str, ...] = ("AAPL", "MSFT", "SPY", "QQQ")
BOND_SYMBOLS: tuple[str, ...] = ("TLT", "IEF", "LQD", "HYG")
INVERSE_SYMBOLS: tuple[str, ...] = ("PSQ", "SH", "BITI")
CRYPTO_SYMBOLS: tuple[str, ...] = ("BTC/USD", "ETH/USD")
CASH_SYMBOLS: tuple[str, ...] = ("SGOV",)
DELISTED_SYMBOLS: tuple[str, ...] = ("SIVB",)

DEFAULT_SYMBOLS: tuple[str, ...] = (
    *EQUITY_TREND_SYMBOLS,
    *BOND_SYMBOLS,
    *INVERSE_SYMBOLS,
    *CRYPTO_SYMBOLS,
    *CASH_SYMBOLS,
    *DELISTED_SYMBOLS,
)

# Where Wave 3-5 deliverables are expected. Their presence is a *necessary*
# marker for V3; it is not sufficient (there is no V3 signal runner in Wave 2).
_WAVE_ARTIFACTS: dict[str, tuple[str, ...]] = {
    "wave3": (
        "artifacts/research/RD-01-news-quality.md",
        "artifacts/research/RD-08-adversarial.md",
    ),
    "wave4": (
        "artifacts/research/RD-07-model-bakeoff.md",
        "artifacts/research/RD-05-intel-llm.md",
    ),
    "wave5": (
        "artifacts/research/RD-04-system1-edge.md",
        "artifacts/research/RD-06-system1-models.md",
        "artifacts/research/systemone-protocol.md",
    ),
}


class AblationError(RuntimeError):
    """Base class for harness failures (bad window, fixture, report)."""


class AblationInvariantError(AblationError):
    """An evidence invariant (same window / symbols / CostModel) was violated."""


# ---------------------------------------------------------------------------
# Variant definitions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VariantSpec:
    """Declarative settings for one ablation arm.

    ``settings`` is the JSON-serialisable contract recorded in the report.
    V0 and V1 use the SAME signal generator (:func:`build_legacy_targets`) and
    differ only in the three ``active_pivot`` / ``crypto_spot_execution`` /
    ``rate_guard`` settings; ``bleed_switches`` exposes those three as booleans
    so a test can compare them exactly rather than parsing prose.
    """

    variant_id: str
    label: str
    description: str
    settings: dict[str, Any]
    active_pivot: bool
    crypto_spot: bool
    rate_guard: bool
    dual_engine: bool
    net_edge_hurdle: bool
    limit_orders: bool
    sgov_sweep: bool
    signal_stack: bool = False

    @property
    def bleed_switches(self) -> "BleedSwitches | None":
        """The declared Wave 2 bleed switches (legacy arms only)."""
        return VARIANT_BLEED_SWITCHES.get(self.variant_id)

    def report(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "variant_id": self.variant_id,
            "label": self.label,
            "description": self.description,
            "settings": dict(self.settings),
        }
        switches = self.bleed_switches
        if switches is not None:
            payload["bleed_switches"] = switches.report()
        return payload


VARIANTS: dict[str, VariantSpec] = {
    "V0": VariantSpec(
        variant_id="V0",
        label="Baseline Legacy",
        description=(
            "Today's legacy loop semantics: Active Pivot on weak sentiment, "
            "1h/daily crypto spot churn, ungated bond ETF duration, market orders."
        ),
        settings={
            "active_pivot": "on (select_hedge_asset pivot on weak sentiment)",
            "crypto_spot_execution": "on (BTC/USD, ETH/USD eligible)",
            "rate_guard": "off (ungated duration/credit)",
            "execution": "market orders (legacy)",
            "dual_engine": "off",
            "net_edge_hurdle": "off",
            "limit_orders": "off",
            "sgov_sweep": "off",
            "signal_generator": (
                "shared src.ablation.build_legacy_targets "
                "(decide_action + _determine_position_size)"
            ),
            "decision_cadence": "daily decision grid (identical cadence in V0/V1)",
            "target_weight_cap": "config.MAX_SYMBOL_WEIGHT (0.15 per symbol)",
            "no_trade_band": "config.RESIZE_BAND (25% relative)",
        },
        active_pivot=True,
        crypto_spot=True,
        rate_guard=False,
        dual_engine=False,
        net_edge_hurdle=False,
        limit_orders=False,
        sgov_sweep=False,
    ),
    "V1": VariantSpec(
        variant_id="V1",
        label="Legacy minus bleed",
        description=(
            "End state of SPEC-W2-01..05: weak sentiment is a veto (no pivot), "
            "crypto spot execution is retired, and the macro rate guard gates "
            "duration/credit ETFs. Market orders remain."
        ),
        settings={
            "active_pivot": "off (declined_weak_sentiment -> 0 weight)",
            "crypto_spot_execution": "off (is_crypto_asset skipped -> 0 weight)",
            "rate_guard": "on (evaluate_rate_guard + apply_rate_guard)",
            "execution": "market orders (legacy)",
            "dual_engine": "off",
            "net_edge_hurdle": "off",
            "limit_orders": "off",
            "sgov_sweep": "off",
            "signal_generator": (
                "shared src.ablation.build_legacy_targets "
                "(decide_action + _determine_position_size)"
            ),
            "decision_cadence": "daily decision grid (identical cadence in V0/V1)",
            "target_weight_cap": "config.MAX_SYMBOL_WEIGHT (0.15 per symbol)",
            "no_trade_band": "config.RESIZE_BAND (25% relative)",
        },
        active_pivot=False,
        crypto_spot=False,
        rate_guard=True,
        dual_engine=False,
        net_edge_hurdle=False,
        limit_orders=False,
        sgov_sweep=False,
    ),
    "V2": VariantSpec(
        variant_id="V2",
        label="Dual-Horizon Quant",
        description=(
            "V1 plus a slower risk-adjusted trend engine, an all-in net-edge "
            "hurdle, conservative passive/limit entry policy, and the SGOV "
            "settled-cash sweep (carry reported separately)."
        ),
        settings={
            "active_pivot": "off",
            "crypto_spot_execution": "off",
            "rate_guard": "on",
            "execution": "limit orders (conservative: full CostModel still charged)",
            "production_stack": (
                "InterdayStrategist.generate_allocation + evaluate_rate_guard/"
                "apply_rate_guard + compute_tactical_signal + evaluate_net_edge + "
                "plan_sweep (real PointInTimeFeatureStore)"
            ),
            "dual_engine": "on (strategist horizon 20d + tactical 5d confirmation)",
            "net_edge_hurdle": "on (CostModel round trip + safety margin)",
            "limit_orders": "on (no passive price-improvement credit)",
            "sgov_sweep": "on (carry excluded from trading alpha)",
            "decision_cadence": "daily tactical check; 20-day forced rebalance",
        },
        active_pivot=False,
        crypto_spot=False,
        rate_guard=True,
        dual_engine=True,
        net_edge_hurdle=True,
        limit_orders=True,
        sgov_sweep=True,
    ),
    "V3": VariantSpec(
        variant_id="V3",
        label="Dual-Horizon + Intel + System 1 + SGOV",
        description=(
            "V2 plus the Wave 3-5 signal stack (intel engine, router, System 1). "
            "UNAVAILABLE in Wave 2: the stack and its artifacts do not exist yet."
        ),
        settings={
            "active_pivot": "off",
            "crypto_spot_execution": "off",
            "rate_guard": "on",
            "execution": "limit orders",
            "dual_engine": "on",
            "net_edge_hurdle": "on",
            "limit_orders": "on",
            "sgov_sweep": "on",
            "signal_stack": "Wave 3-5 (unavailable)",
            "decision_cadence": "not run",
        },
        active_pivot=False,
        crypto_spot=False,
        rate_guard=True,
        dual_engine=True,
        net_edge_hurdle=True,
        limit_orders=True,
        sgov_sweep=True,
        signal_stack=True,
    ),
}


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def _utc(value: str | date | datetime | pd.Timestamp) -> pd.Timestamp:
    """Normalise a date/timestamp to a tz-aware UTC pandas Timestamp."""
    if isinstance(value, pd.Timestamp):
        stamp = value
    else:
        stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        return stamp.tz_localize("UTC")
    return stamp.tz_convert("UTC")


def parse_window(window: str | Sequence[str] | None) -> tuple[str, str]:
    """Parse ``START:END`` (or a 2-sequence) and validate ordering."""
    if window is None:
        start, end = DEFAULT_WINDOW
    elif isinstance(window, str):
        if ":" not in window:
            raise AblationError(f"window must be START:END, got {window!r}.")
        start, end = window.split(":", 1)
    else:
        values = list(window)
        if len(values) != 2:
            raise AblationError(f"window must contain exactly two dates, got {values!r}.")
        start, end = str(values[0]), str(values[1])
    try:
        start_ts = _utc(start.strip())
        end_ts = _utc(end.strip())
    except (ValueError, TypeError) as exc:
        raise AblationError(f"invalid window {start!r}:{end!r}: {exc}") from exc
    if end_ts <= start_ts:
        raise AblationError(f"window end {end_ts.date()} must be after start {start_ts.date()}.")
    return start_ts.strftime("%Y-%m-%d"), end_ts.strftime("%Y-%m-%d")


def _canonical_symbols(symbols: Iterable[str] | None) -> tuple[str, ...]:
    if symbols is None:
        return tuple(DEFAULT_SYMBOLS)
    if isinstance(symbols, str):
        symbols = [part.strip() for part in symbols.split(",") if part.strip()]
    result: list[str] = []
    for symbol in symbols:
        text = str(symbol).strip()
        if text and text not in result:
            result.append(text)
    return tuple(result)


def _symbol_crc(symbol: str) -> int:
    return zlib.crc32(symbol.encode("utf-8")) & 0xFFFFFFFF


def _rng_for(seed: int, symbol: str) -> np.random.Generator:
    """Per-symbol deterministic RNG independent of iteration order."""
    return np.random.default_rng([int(seed), _symbol_crc(symbol)])


def _demeaned(rng: np.random.Generator, n: int) -> np.ndarray:
    """Zero-mean Gaussian noise.

    A raw 609-draw normal at a fixed seed can easily have a -0.06 mean, which
    would silently turn a 10%/yr drift into a 95% crash and make the fixture's
    regime an accident of the seed. De-meaning keeps the DECLARED drift in
    control while retaining a realistic path and volatility.
    """
    values = rng.standard_normal(n)
    return values - float(values.mean())


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _json_safe(value: Any) -> Any:
    """Recursively make a value strict-JSON serialisable (NaN/inf -> null)."""
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        value = float(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    if value is pd.NaT:
        return None
    return value


def _round(value: Any, digits: int = 10) -> float | None:
    number = _safe_float(value, default=float("nan"))
    if not math.isfinite(number):
        return None
    return round(number, digits)


# ---------------------------------------------------------------------------
# Deterministic offline fixture
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MacroRecord:
    """Minimal PIT record accepted by :func:`src.rate_guard.evaluate_rate_guard`."""

    entity_id: str
    field: str
    event_time: datetime
    available_at: datetime
    value: float
    revision_id: str = "ablation-fixture-v1"


@dataclass
class Fixture:
    """One identical bar panel plus the provenance needed by every variant."""

    bars: dict[str, pd.DataFrame]
    requested_symbols: tuple[str, ...]
    symbols: tuple[str, ...]
    missing_symbols: tuple[str, ...]
    delisted_symbols: tuple[dict[str, Any], ...]
    macro_records: tuple[MacroRecord, ...]
    window: tuple[str, str]
    seed: int
    source: str
    notes: tuple[str, ...] = field(default_factory=tuple)
    macro: dict[str, pd.Series] = field(default_factory=dict)
    # Memoised real-rate-guard states; evaluation is pure per (records, as_of).
    guard_cache: dict[pd.Timestamp, RateGuardState] = field(default_factory=dict)

    def report(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "window": {"start": self.window[0], "end": self.window[1]},
            "requested_symbols": list(self.requested_symbols),
            "symbols": list(self.symbols),
            "missing_symbols": list(self.missing_symbols),
            "delisted_symbols": [dict(item) for item in self.delisted_symbols],
            "notes": list(self.notes),
            "seed": self.seed,
        }


def _stress_pulses(index: pd.DatetimeIndex) -> np.ndarray:
    """Bipolar macro shocks: a drop followed by a partial rebound.

    The shape matters for the ablation. A weak-sentiment pivot is triggered
    *after* the drop and therefore buys inverse ETFs into the rebound -- the
    exact historical failure mode (daily-reset decay + buying after the move).
    """
    pulse = np.zeros(len(index), dtype=float)
    episodes = (
        ("2024-04-15", -0.022, 0.014, -0.006),
        ("2024-08-05", -0.028, 0.016, -0.008),
        ("2025-03-10", -0.020, 0.012, -0.005),
        ("2025-09-22", -0.025, 0.015, -0.007),
    )
    positions = {stamp: i for i, stamp in enumerate(index.strftime("%Y-%m-%d"))}
    for stamp, day0, day1, day2 in episodes:
        position = positions.get(stamp)
        if position is None:
            continue
        for offset, value in enumerate((day0, day1, day2)):
            if position + offset < len(pulse):
                pulse[position + offset] += value
    return pulse


def _make_macro(
    calendar: pd.DatetimeIndex,
    *,
    seed: int,
) -> tuple[tuple[MacroRecord, ...], dict[str, pd.Series]]:
    """Deterministic rising-yield / credit-stress macro fixture.

    Values are deliberately smooth plus seeded noise so the real rate guard
    classifies regimes without depending on wall-clock or vendor data. Records
    exist for every calendar day (including weekends) so a 72h staleness budget
    is not tripped merely by a weekend.
    """
    rng = np.random.default_rng([int(seed), 9901])
    n = len(calendar)
    t = np.arange(n, dtype=float) / 365.25
    noise = rng.normal(0.0, 0.012, n)

    dgs10 = 4.05 + 0.62 * t + 0.18 * np.sin(2.0 * np.pi * t / 0.85) + noise
    dgs2 = 4.62 - 0.08 * t + 0.11 * np.sin(2.0 * np.pi * t / 1.10 + 0.4) + noise * 0.5
    dfii10 = 1.82 + 0.48 * t + 0.12 * np.sin(2.0 * np.pi * t / 0.95 + 0.7) + noise * 0.7

    # Two credit-spread blow-outs; the second exceeds the 600 bps absolute
    # level, so both the "level" and "+50 bps change" rules are exercised.
    hy = (
        3.55
        + 0.42 * t
        + 1.85 * np.exp(-((t - 0.55) / 0.085) ** 2)
        + 2.10 * np.exp(-((t - 1.38) / 0.075) ** 2)
        + rng.normal(0.0, 0.035, n)
    )
    hy = np.clip(hy, 2.5, 8.5)
    dgs10 = np.clip(dgs10, 2.0, 7.5)
    dgs2 = np.clip(dgs2, 2.0, 7.5)
    dfii10 = np.clip(dfii10, 0.5, 4.0)

    records: list[MacroRecord] = []
    for position, stamp in enumerate(calendar):
        event = datetime.combine(stamp.date(), time(13, 0), tzinfo=timezone.utc)
        for entity, field_name, value in (
            ("DGS10", "yield", float(dgs10[position])),
            ("DGS2", "yield", float(dgs2[position])),
            ("DFII10", "real_yield", float(dfii10[position])),
            ("BAMLH0A0HYM2", "spread_pct", float(hy[position])),
        ):
            records.append(
                MacroRecord(
                    entity_id=entity,
                    field=field_name,
                    event_time=event,
                    available_at=event,
                    value=round(value, 6),
                )
            )

    series = {
        "DGS10": pd.Series(dgs10, index=calendar),
        "DGS2": pd.Series(dgs2, index=calendar),
        "DFII10": pd.Series(dfii10, index=calendar),
        "HY_OAS_PCT": pd.Series(hy, index=calendar),
    }
    return tuple(records), series


def _business_index(start: str, end: str) -> pd.DatetimeIndex:
    index = pd.bdate_range(start=start, end=end, tz="UTC")
    if index.empty:
        raise AblationError(f"no business days between {start} and {end}.")
    # Session label: the daily close. Fills happen at the NEXT label's open.
    return index + pd.Timedelta(hours=20)


def _price_from_returns(returns: np.ndarray, start_price: float) -> np.ndarray:
    clipped = np.clip(np.asarray(returns, dtype=float), -0.90, 0.60)
    return float(start_price) * np.exp(np.cumsum(np.log1p(clipped)))


def _bars_from_prices(
    index: pd.DatetimeIndex,
    close: np.ndarray,
    *,
    seed: int,
    symbol: str,
    base_volume: float,
) -> pd.DataFrame:
    rng = _rng_for(seed, f"open:{symbol}")
    gaps = rng.normal(0.0, 0.0012, len(index))
    open_prices = np.empty(len(index), dtype=float)
    open_prices[0] = close[0] * (1.0 + gaps[0])
    open_prices[1:] = close[:-1] * (1.0 + gaps[1:])
    open_prices = np.maximum(open_prices, 0.01)
    volume = base_volume * np.exp(rng.normal(0.0, 0.35, len(index)))
    return pd.DataFrame(
        {
            "open": open_prices,
            "close": np.maximum(close, 0.01),
            "volume": np.maximum(volume, 1.0),
        },
        index=index,
    )


def build_fixture(
    *,
    window: str | Sequence[str] | None = None,
    symbols: Iterable[str] | None = None,
    seed: int = DEFAULT_SEED,
) -> Fixture:
    """Build the deterministic multi-symbol fixture used by the ablation CLI.

    The panel covers equities, duration/credit bond ETFs during a rising-yield
    and credit-stress macro path, inverse ETFs with daily-reset decay, crypto
    with legacy churn, SGOV cash carry, and a deliberately delisted symbol
    (``SIVB``) that is reported rather than silently dropped.
    """
    start, end = parse_window(window)
    requested = _canonical_symbols(symbols)
    if not requested:
        raise AblationError("symbols must contain at least one symbol.")

    full_index = _business_index(FIXTURE_WARMUP_START, end)
    window_start = _utc(start)
    window_mask = (full_index >= window_start) & (
        full_index <= _utc(end) + pd.Timedelta(hours=23, minutes=59)
    )
    if not window_mask.any():
        raise AblationError(f"fixture window {start}:{end} has no business days.")

    calendar = pd.date_range(
        start=_utc(FIXTURE_WARMUP_START) - pd.Timedelta(days=70),
        end=_utc(end) + pd.Timedelta(days=2),
        freq="D",
        tz="UTC",
    )
    macro_records, macro_series = _make_macro(calendar, seed=seed)

    n = len(full_index)
    pulse = _stress_pulses(full_index)
    t = np.arange(n, dtype=float)

    market_rng = np.random.default_rng([int(seed), 1001])
    market = (
        0.00034
        + 0.00092 * _demeaned(market_rng, n)
        + 0.00075 * np.sin(2.0 * np.pi * t / 140.0)
        + pulse
    )
    growth = 0.00020 + 0.00115 * _demeaned(np.random.default_rng([int(seed), 1002]), n)
    bond_shock = (
        -0.00025
        + 0.00058 * _demeaned(np.random.default_rng([int(seed), 1003]), n)
        + 0.55 * pulse
    )
    credit_shock = (
        -0.00010
        + 0.00072 * _demeaned(np.random.default_rng([int(seed), 1004]), n)
        + 0.85 * pulse
    )
    crypto_factor = (
        0.00020
        + 0.045 * _demeaned(np.random.default_rng([int(seed), 1005]), n)
    )

    generated: dict[str, np.ndarray] = {}
    equity_returns: dict[str, np.ndarray] = {}
    for symbol, beta, growth_beta, vol in (
        ("SPY", 1.00, 0.15, 0.0022),
        ("QQQ", 1.10, 0.55, 0.0028),
        ("AAPL", 0.95, 0.60, 0.0034),
        ("MSFT", 0.90, 0.55, 0.0029),
    ):
        rng = _rng_for(seed, f"idio:{symbol}")
        ret = beta * market + growth_beta * growth + vol * _demeaned(rng, n)
        equity_returns[symbol] = ret
        generated[symbol] = ret

    # Duration/credit: negative drift with episodic yield/credit shocks. The
    # rate guard blocks these during hostile regimes; V0 does not.
    for symbol, duration, credit_beta, base in (
        ("TLT", 1.00, 0.10, -0.00052),
        ("IEF", 0.55, 0.08, -0.00028),
        ("LQD", 0.35, 0.75, -0.00022),
        ("HYG", 0.20, 1.20, -0.00030),
    ):
        rng = _rng_for(seed, f"bond:{symbol}")
        ret = (
            base
            + duration * bond_shock
            + credit_beta * credit_shock
            + 0.0012 * _demeaned(rng, n)
        )
        generated[symbol] = ret

    # Inverse ETFs: -1x daily reset plus explicit expense/financing decay and
    # the unavoidable variance drag (for -1x, approximately -sigma_daily^2).
    for symbol, underlying, expense_annual in (
        ("PSQ", "QQQ", 0.0095),
        ("SH", "SPY", 0.0089),
        ("BITI", "BTC/USD", 0.0095),
    ):
        if underlying in equity_returns:
            underlying_ret = equity_returns[underlying]
            daily_vol = float(np.std(underlying_ret, ddof=1))
        else:
            # BTC/USD is generated below; derive it deterministically here so
            # the inverse path uses the SAME crypto series.
            btc = _crypto_path_returns(seed, n, crypto_factor)
            underlying_ret = btc
            daily_vol = float(np.std(underlying_ret, ddof=1))
        decay = expense_annual / 252.0 + 0.00002
        generated[symbol] = -underlying_ret - decay - daily_vol**2

    # Crypto: positive drift, large daily vol; legacy V0 churns it daily.
    btc_returns = _crypto_path_returns(seed, n, crypto_factor)
    eth_rng = _rng_for(seed, "crypto:ETH/USD")
    eth_returns = (
        0.00075
        + 0.80 * btc_returns
        + 0.022 * _demeaned(eth_rng, n)
    )
    generated["BTC/USD"] = btc_returns
    generated["ETH/USD"] = eth_returns

    # SGOV: short T-bill carry, almost no price risk. The carry ledgers uses its
    # realized daily returns; it is never part of trading alpha.
    sgov_rng = _rng_for(seed, "cash:SGOV")
    generated["SGOV"] = 0.05 / 252.0 + 0.000015 * _demeaned(sgov_rng, n)

    # A deliberately delisted symbol. Bars stop in mid-2024; the report names
    # it instead of silently dropping it (survivorship honesty).
    sivb_rng = _rng_for(seed, "delisted:SIVB")
    sivb_returns = (
        -0.0026
        + 0.018 * _demeaned(sivb_rng, n)
        + 0.35 * pulse
    )
    delist_mask = full_index <= _utc("2024-06-28") + pd.Timedelta(hours=23, minutes=59)
    generated["SIVB"] = sivb_returns

    start_prices: dict[str, float] = {
        "AAPL": 185.0,
        "MSFT": 370.0,
        "SPY": 475.0,
        "QQQ": 405.0,
        "TLT": 98.0,
        "IEF": 92.0,
        "LQD": 108.0,
        "HYG": 77.0,
        "PSQ": 9.0,
        "SH": 13.5,
        "BITI": 12.0,
        "BTC/USD": 42_000.0,
        "ETH/USD": 2_300.0,
        "SGOV": 100.0,
        "SIVB": 250.0,
    }
    base_volume: dict[str, float] = {
        "AAPL": 55_000_000.0,
        "MSFT": 25_000_000.0,
        "SPY": 80_000_000.0,
        "QQQ": 45_000_000.0,
        "TLT": 40_000_000.0,
        "IEF": 8_000_000.0,
        "LQD": 20_000_000.0,
        "HYG": 35_000_000.0,
        "PSQ": 3_000_000.0,
        "SH": 8_000_000.0,
        "BITI": 1_500_000.0,
        "BTC/USD": 20_000.0,
        "ETH/USD": 250_000.0,
        "SGOV": 12_000_000.0,
        "SIVB": 2_000_000.0,
    }

    bars: dict[str, pd.DataFrame] = {}
    missing: list[str] = []
    delisted: list[dict[str, Any]] = []
    for symbol in requested:
        if symbol not in generated:
            missing.append(symbol)
            continue
        prices = _price_from_returns(generated[symbol], start_prices[symbol])
        frame = _bars_from_prices(
            full_index,
            prices,
            seed=seed,
            symbol=symbol,
            base_volume=base_volume[symbol],
        )
        if symbol == "SIVB":
            frame = frame.loc[delist_mask]
            delisted.append(
                {
                    "symbol": symbol,
                    "last_bar": frame.index[-1].isoformat() if not frame.empty else None,
                    "reason": "delisted in fixture (bars stop mid-window)",
                }
            )
        if frame.empty:
            missing.append(symbol)
            continue
        bars[symbol] = frame

    if not bars:
        raise AblationError("fixture produced no usable bars for the requested symbols.")

    notes = [
        "Deterministic synthetic fixture: no vendor data, no network, no wall clock in prices.",
        "Equity/bond/crypto bars are daily (one session label per business day); the legacy "
        "1-hour crypto churn is represented by daily flip decisions, which is conservative "
        "because each flip still pays the full crypto commission/spread/slippage.",
        "Balance-sheet rates/credit series drive the real src.rate_guard; records exist on "
        "every calendar day so a weekend does not trip the 72h staleness budget.",
        "Inverse ETFs (PSQ/SH/BITI) include daily-reset variance drag and expense decay.",
        "SGOV is present for the V2 treasury sweep; its carry is reported separately and "
        "excluded from trading alpha.",
        "SIVB is deliberately delisted mid-window and is reported, never silently dropped.",
    ]

    return Fixture(
        bars=bars,
        requested_symbols=requested,
        symbols=tuple(sorted(bars)),
        missing_symbols=tuple(missing),
        delisted_symbols=tuple(delisted),
        macro_records=macro_records,
        macro=macro_series,
        window=(start, end),
        seed=int(seed),
        source="deterministic_offline_fixture",
        notes=tuple(notes),
    )


def _crypto_path_returns(seed: int, n: int, factor: np.ndarray) -> np.ndarray:
    rng = _rng_for(seed, "crypto:BTC/USD")
    # Positive but modest trend and large daily noise: a long-only hero has no
    # reliable 1-day edge and pays ~38 bps round trip (15 bps/side crypto
    # commission + spread + slippage), so V0's forced daily churn loses after
    # costs while a buy-and-hold could still be positive.
    return 0.00120 + factor + 0.018 * _demeaned(rng, n)


# ---------------------------------------------------------------------------
# Causal strategy adapters (target-weight schedules)
# ---------------------------------------------------------------------------


def _close_panel(bars: Mapping[str, pd.DataFrame]) -> pd.DataFrame:
    return pd.DataFrame({symbol: frame["close"] for symbol, frame in bars.items()}).sort_index()


def _sentiment_score(
    index: pd.DatetimeIndex,
    spy_close: pd.Series,
    hy_oas_bps: pd.Series,
) -> pd.Series:
    """Deterministic mood-card analogue used by the legacy/pivot semantics.

    The real bot consumes ``daily_sentiment.json``; the fixture must not read a
    file or call an LLM. This formula is intentionally simple and causal: it
    only uses closes and macro observations at/before the decision timestamp.
    """
    mom5 = spy_close.pct_change(5, fill_method=None)
    drawdown20 = spy_close / spy_close.rolling(20, min_periods=5).max() - 1.0
    hy_change20 = hy_oas_bps.diff(20)
    stress = ((hy_oas_bps >= 600.0) | (hy_change20 >= 50.0)).astype(float)
    raw = (
        6.25
        + 9.0 * mom5.fillna(0.0)
        - 28.0 * np.maximum(0.0, -drawdown20.fillna(0.0))
        - 1.4 * stress
    )
    return raw.clip(0.0, 10.0).reindex(index)


def _rate_guard_states(
    fixture: Fixture,
    decision_dates: pd.DatetimeIndex,
) -> dict[pd.Timestamp, RateGuardState]:
    """Evaluate the real rate guard once per decision date (memoised)."""
    for stamp in decision_dates:
        if stamp not in fixture.guard_cache:
            fixture.guard_cache[stamp] = evaluate_rate_guard(
                fixture.macro_records,
                as_of=stamp.to_pydatetime(),
            )
    return {stamp: fixture.guard_cache[stamp] for stamp in decision_dates}


def _decision_dates(index: pd.DatetimeIndex, window: tuple[str, str], cadence: int) -> pd.DatetimeIndex:
    start_ts = _utc(window[0])
    end_ts = _utc(window[1]) + pd.Timedelta(hours=23, minutes=59)
    in_window = index[(index >= start_ts) & (index <= end_ts)]
    if cadence <= 1:
        return in_window
    return in_window[::cadence]


def _row_from_weights(weights: Mapping[str, float], symbols: Sequence[str]) -> pd.Series:
    return pd.Series({symbol: float(weights.get(symbol, 0.0)) for symbol in symbols}, dtype=float)


def _drifted_weights(
    previous: Mapping[str, float],
    previous_date: pd.Timestamp | None,
    current_date: pd.Timestamp,
    close: pd.DataFrame,
) -> dict[str, float]:
    """Drift yesterday's target weights by realized returns (cash = rest).

    The replay rebalances to an absolute target at every decision event. If the
    target builder kept emitting the same fixed fractions, price drift alone
    would trigger a tiny buy/sell in every held symbol every week -- economically
    meaningless dust that also makes a $0.004 "trade" dominate the mean of
    ``net_pnl / entry_notional`` ratios. Emitting the DRIFTED weight for names we
    do not want to trade means the replay's desired quantity matches the current
    holding, so only genuine signal changes trade.
    """
    if not previous:
        return {}
    if previous_date is None or current_date <= previous_date:
        return {symbol: float(weight) for symbol, weight in previous.items()}
    held = {symbol: float(weight) for symbol, weight in previous.items() if weight > 0.0}
    if not held:
        return {}
    portfolio_return = 0.0
    symbol_returns: dict[str, float] = {}
    for symbol, weight in held.items():
        if symbol not in close.columns:
            symbol_returns[symbol] = 0.0
            continue
        try:
            start = float(close.at[previous_date, symbol])
            end = float(close.at[current_date, symbol])
        except (KeyError, TypeError, ValueError):
            symbol_returns[symbol] = 0.0
            continue
        if not (math.isfinite(start) and math.isfinite(end) and start > 0.0):
            symbol_returns[symbol] = 0.0
            continue
        symbol_returns[symbol] = end / start - 1.0
        portfolio_return += weight * symbol_returns[symbol]
    denominator = 1.0 + portfolio_return
    if denominator <= 1e-9:
        return {symbol: float(weight) for symbol, weight in held.items()}
    return {
        symbol: weight * (1.0 + symbol_returns.get(symbol, 0.0)) / denominator
        for symbol, weight in held.items()
    }


def _merge_with_no_trade_band(
    desired: Mapping[str, float],
    drifted: Mapping[str, float],
    *,
    band: float,
    max_gross: float = 0.95,
) -> dict[str, float]:
    """Merge a desired target with drifted holdings using a relative band.

    A name already held is left at its drifted weight while
    ``|desired - drifted| / max(desired, eps) <= band``. This is the live
    ``RESIZE_BAND`` policy (25% by default) and prevents dust-sized rebalances
    when nothing has actually changed. Exits (desired = 0) are always executed;
    new entries are sized explicitly. If gross would exceed ``max_gross`` the
    changed/new sleeves are scaled first (not the untouched drifted names).
    """
    if band < 0.0:
        raise ValueError("band must be >= 0.")
    merged: dict[str, float] = {}
    changed: set[str] = set()
    symbols = set(desired) | set(drifted)
    for symbol in symbols:
        want = max(0.0, float(desired.get(symbol, 0.0)))
        have = max(0.0, float(drifted.get(symbol, 0.0)))
        if want <= 0.0:
            merged[symbol] = 0.0
            if have > 0.0:
                changed.add(symbol)
            continue
        if have <= 0.0:
            merged[symbol] = want
            changed.add(symbol)
            continue
        relative = abs(want - have) / max(want, 1e-12)
        if relative <= band:
            merged[symbol] = have
        else:
            merged[symbol] = want
            changed.add(symbol)
    gross = sum(merged.values())
    if gross > max_gross and gross > 0.0:
        changed_gross = sum(merged[symbol] for symbol in changed)
        excess = gross - max_gross
        if changed_gross > 0.0 and excess <= changed_gross:
            scale = (changed_gross - excess) / changed_gross
            for symbol in changed:
                merged[symbol] *= scale
        else:
            scale = max_gross / gross
            merged = {symbol: value * scale for symbol, value in merged.items()}
    return {symbol: value for symbol, value in merged.items() if value > 1e-12}


# ---------------------------------------------------------------------------
# The V0/V1 paired-ablation contract
# ---------------------------------------------------------------------------
# SPEC-W2-08 / FBOT-07: a paired ablation only means something if the two arms
# differ by the DECLARED change and nothing else. V0 and V1 therefore share ONE
# signal/weight generator (:func:`build_legacy_targets`) and ONE parameter set
# (:data:`LEGACY_SIGNAL_PARAMETERS`). The only inputs that may differ are the
# three :class:`BleedSwitches` retired by SPEC-W2-01..05.


@dataclass(frozen=True)
class LegacySignalParameters:
    """The single legacy signal/sizing contract used by BOTH V0 and V1.

    Every value here is identical in both arms -- same lookback, same decision
    cadence, same per-symbol weight cap, same no-trade band, same probability
    mapping. If V1 changed any of these the paired difference would no longer
    isolate the three declared bleed switches (FBOT-07).
    """

    # Signal: risk-adjusted momentum over a fixed lookback -> P(up).
    lookback_days: int = 20
    probability_scale: float = 1.0
    # Portfolio: production per-symbol cap and the production RESIZE_BAND, so
    # neither arm churns dust and both pay for exactly the same rebalances.
    target_weight_cap: float = float(config.MAX_SYMBOL_WEIGHT)
    no_trade_band: float = float(config.RESIZE_BAND)
    max_gross_exposure: float = 0.95
    rebalance_cadence: int = 1
    # Sizing inputs handed to the production `_determine_position_size`.
    sizing_bars: int = 60
    # Active-Pivot hedge selection (V0 only, but parameterised identically).
    hedge_target_symbol: str = "SPY"
    hedge_correlation_lookback_days: int = 60
    hedge_safe_list: tuple[str, ...] = tuple(INVERSE_SYMBOLS)

    def report(self) -> dict[str, Any]:
        return {
            "lookback_days": int(self.lookback_days),
            "probability_scale": float(self.probability_scale),
            "target_weight_cap": float(self.target_weight_cap),
            "no_trade_band": float(self.no_trade_band),
            "max_gross_exposure": float(self.max_gross_exposure),
            "rebalance_cadence": int(self.rebalance_cadence),
            "sizing_bars": int(self.sizing_bars),
            "hedge_target_symbol": self.hedge_target_symbol,
            "hedge_correlation_lookback_days": int(
                self.hedge_correlation_lookback_days
            ),
            "hedge_safe_list": list(self.hedge_safe_list),
            "signal_function": (
                "src.execution.decide_action(prob_up) + "
                "src.execution._determine_position_size"
            ),
            "generator": "src.ablation.build_legacy_targets",
        }


LEGACY_SIGNAL_PARAMETERS = LegacySignalParameters()
"""One frozen parameter set, imported by BOTH legacy arms."""


@dataclass(frozen=True)
class BleedSwitches:
    """The three Wave 2 bleeds retired between V0 and V1.

    ``active_pivot_enabled``
        V0: a weak sentiment score on a BUY routes the capital into
        ``select_hedge_asset`` (PSQ/SH/BITI). V1: weak sentiment is a veto and
        the target is 0 (``declined_weak_sentiment``).
    ``crypto_spot_enabled``
        V0: ``BTC/USD`` and ``ETH/USD`` are eligible. V1: ``is_crypto_asset``
        symbols are skipped and carry weight 0.
    ``rate_guard_enabled``
        V0: ``TLT/IEF/LQD/HYG`` are ungated. V1: ``evaluate_rate_guard`` +
        ``apply_rate_guard`` zero them in RISING_REAL_YIELD / BEAR_STEEPENER /
        CREDIT_STRESS.
    """

    active_pivot_enabled: bool
    crypto_spot_enabled: bool
    rate_guard_enabled: bool

    def report(self) -> dict[str, Any]:
        return {
            "active_pivot_enabled": bool(self.active_pivot_enabled),
            "crypto_spot_enabled": bool(self.crypto_spot_enabled),
            "rate_guard_enabled": bool(self.rate_guard_enabled),
        }


VARIANT_BLEED_SWITCHES: dict[str, BleedSwitches] = {
    "V0": BleedSwitches(
        active_pivot_enabled=True,
        crypto_spot_enabled=True,
        rate_guard_enabled=False,
    ),
    "V1": BleedSwitches(
        active_pivot_enabled=False,
        crypto_spot_enabled=False,
        rate_guard_enabled=True,
    ),
}


@dataclass
class AblationInvocationLedger:
    """Proof of which PRODUCTION components a variant actually invoked.

    The ablation report must be auditable without reading the code: this ledger
    counts every production entry point the target builder called (strategist,
    rate guard, net-edge hurdle, sweep planner, tactical signal, legacy decision
    and sizing functions, hedge selector). ``tools``/tests assert on it so a
    future refactor cannot quietly replace a production call with a local proxy.
    """

    variant_id: str
    strategist_calls: int = 0
    strategist_rows: int = 0
    strategist_regimes: dict[str, int] = field(default_factory=dict)
    expected_return_sources: dict[str, int] = field(default_factory=dict)
    rate_guard_calls: int = 0
    rate_guard_blocked_symbols: int = 0
    rate_guard_regimes: dict[str, int] = field(default_factory=dict)
    apply_rate_guard_calls: int = 0
    net_edge_calls: int = 0
    net_edge_allowed: int = 0
    net_edge_blocked: int = 0
    net_edge_block_reasons: dict[str, int] = field(default_factory=dict)
    tactical_signal_calls: int = 0
    sweep_calls: int = 0
    sweep_actions: dict[str, int] = field(default_factory=dict)
    sweep_planned_notional_usd: float = 0.0
    decide_action_calls: int = 0
    position_size_calls: int = 0
    hedge_selection_calls: int = 0
    hedge_selections: list[dict[str, Any]] = field(default_factory=list)

    def note(self, name: str, amount: int = 1) -> None:
        setattr(self, name, int(getattr(self, name)) + int(amount))

    def note_hedge(self, *, as_of: pd.Timestamp, symbol: str | None) -> None:
        self.hedge_selection_calls += 1
        if symbol:
            self.hedge_selections.append(
                {"as_of": as_of.isoformat(), "symbol": symbol}
            )

    def note_regime(self, regime: str) -> None:
        self.rate_guard_regimes[regime] = self.rate_guard_regimes.get(regime, 0) + 1

    def note_strategist_regime(self, regime: str) -> None:
        self.strategist_regimes[regime] = self.strategist_regimes.get(regime, 0) + 1

    def note_expected_return_source(self, source: str) -> None:
        self.expected_return_sources[source] = (
            self.expected_return_sources.get(source, 0) + 1
        )

    def note_net_edge(self, reasons: Iterable[str], *, allowed: bool) -> None:
        self.net_edge_calls += 1
        if allowed:
            self.net_edge_allowed += 1
            return
        self.net_edge_blocked += 1
        for reason in reasons:
            self.net_edge_block_reasons[reason] = (
                self.net_edge_block_reasons.get(reason, 0) + 1
            )

    def note_sweep(self, *, action: str, notional: float) -> None:
        self.sweep_calls += 1
        self.sweep_actions[action] = self.sweep_actions.get(action, 0) + 1
        if math.isfinite(notional) and notional > 0.0:
            self.sweep_planned_notional_usd += float(notional)

    def report(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "results": "read-only counters of production calls made while building targets",
            "strategist_generate_allocation_calls": self.strategist_calls,
            "strategist_rows": self.strategist_rows,
            "strategist_regimes": dict(sorted(self.strategist_regimes.items())),
            "expected_return_sources": dict(
                sorted(self.expected_return_sources.items())
            ),
            "evaluate_rate_guard_calls": self.rate_guard_calls,
            "apply_rate_guard_calls": self.apply_rate_guard_calls,
            "rate_guard_blocked_symbols": self.rate_guard_blocked_symbols,
            "rate_guard_regimes": dict(sorted(self.rate_guard_regimes.items())),
            "evaluate_net_edge_calls": self.net_edge_calls,
            "evaluate_net_edge_allowed": self.net_edge_allowed,
            "evaluate_net_edge_blocked": self.net_edge_blocked,
            "evaluate_net_edge_block_reasons": dict(
                sorted(self.net_edge_block_reasons.items())
            ),
            "compute_tactical_signal_calls": self.tactical_signal_calls,
            "plan_sweep_calls": self.sweep_calls,
            "plan_sweep_actions": dict(sorted(self.sweep_actions.items())),
            "plan_sweep_planned_notional_usd": round(
                self.sweep_planned_notional_usd, 6
            ),
            "decide_action_calls": self.decide_action_calls,
            "determine_position_size_calls": self.position_size_calls,
            "select_hedge_asset_calls": self.hedge_selection_calls,
            "hedge_selections": list(self.hedge_selections),
        }


# ---------------------------------------------------------------------------
# Legacy arm (V0/V1): ONE generator, three switches
# ---------------------------------------------------------------------------


def _sentiment_report(score: float) -> dict[str, float]:
    """Daily mood report in the shape ``src.sentiment.get_score`` consumes."""
    if not math.isfinite(score):
        return {}
    return {"SPY": float(score)}


def _trailing_bars(
    bars: pd.DataFrame, stamp: pd.Timestamp, limit: int
) -> pd.DataFrame:
    """Only bars that were already closed at ``stamp`` (no look-ahead)."""
    if bars is None or bars.empty or limit <= 0:
        return pd.DataFrame()
    frame = bars.loc[:stamp]
    return frame.iloc[-limit:] if len(frame) > limit else frame


def _legacy_prob_up(
    close: pd.DataFrame, stamp: pd.Timestamp, symbol: str, params: LegacySignalParameters
) -> float:
    """Deterministic legacy P(up): risk-adjusted momentum -> logistic."""
    if symbol not in close.columns:
        return float("nan")
    series = close[symbol].loc[:stamp].dropna()
    if len(series) < params.lookback_days + 2:
        return float("nan")
    window = series.iloc[-(params.lookback_days + 1):]
    total_return = float(window.iloc[-1] / window.iloc[0] - 1.0)
    daily = window.pct_change().dropna()
    if daily.empty:
        return float("nan")
    daily_vol = float(daily.std(ddof=1))
    if not (math.isfinite(total_return) and math.isfinite(daily_vol)) or daily_vol <= 0.0:
        return float("nan")
    horizon_vol = daily_vol * math.sqrt(float(params.lookback_days))
    z = params.probability_scale * total_return / max(horizon_vol, 1e-9)
    # Logistic map keeps P(up) inside (0, 1) for the production thresholds.
    return float(1.0 / (1.0 + math.exp(-z)))


def _sized_weight(
    sized: Mapping[str, Any], *, cap: float
) -> float:
    """Convert a production notional sizing into a portfolio weight."""
    notional = _safe_float(sized.get("notional"), default=float("nan"))
    if not math.isfinite(notional) or notional <= 0.0 or cap <= 0.0:
        return 0.0
    return float(cap) * min(1.0, notional / float(cap))


def build_legacy_targets(
    fixture: Fixture,
    *,
    switches: BleedSwitches,
    ledger: AblationInvocationLedger | None = None,
) -> pd.DataFrame:
    """Build the legacy target schedule for ONE combination of bleed switches.

    This is the ONLY legacy signal/weight generator. V0 calls it with
    :data:`VARIANT_BLEED_SWITCHES` ``["V0"]`` and V1 with ``["V1"]``; passing the
    same switches produces a byte-identical schedule.

    The decision path is the production legacy path:
      * ``src.execution.decide_action(prob_up)`` for buy/sell/hold,
      * ``src.execution._determine_position_size`` for the sized notional
        (conviction x mood x inverse-vol, bounded by the per-symbol cap),
      * ``src.sentiment.select_hedge_asset`` for the Active-Pivot hedge (V0 only),
      * :mod:`src.rate_guard` for the duration/credit gate (V1 only).

    Every row is stamped on the decision bar itself; ``replay_portfolio``
    executes it at a strictly later open (SPEC-W2-06 I1).
    """
    from src.execution import _determine_position_size, decide_action
    from src.execution import is_crypto_asset
    from src.sentiment import select_hedge_asset

    params = LEGACY_SIGNAL_PARAMETERS
    bars = fixture.bars
    close = _close_panel(bars)
    index = close.index
    dates = _decision_dates(index, fixture.window, params.rebalance_cadence)
    if dates.empty:
        raise AblationError("no legacy decision dates inside the requested window.")

    if "SPY" in close.columns:
        spy = close["SPY"]
    else:
        spy = close.bfill().mean(axis=1)
    hy_pct = fixture.macro.get("HY_OAS_PCT")
    if hy_pct is None:
        hy_bps = pd.Series(450.0, index=index)
    else:
        hy_bps = hy_pct.reindex(index, method="ffill").fillna(450.0) * 100.0
    sentiment = _sentiment_score(index, spy, hy_bps)
    guard_states = (
        _rate_guard_states(fixture, dates) if switches.rate_guard_enabled else {}
    )

    symbols = list(bars)
    tradable: list[str] = list(EQUITY_TREND_SYMBOLS) + list(BOND_SYMBOLS)
    if switches.crypto_spot_enabled:
        tradable += list(CRYPTO_SYMBOLS)
    # SPEC-W2-02: the retired crypto spot loop is identified by the production
    # detector, never by list membership.
    tradable = [
        symbol
        for symbol in tradable
        if switches.crypto_spot_enabled or not is_crypto_asset(symbol)
    ]
    hedge_target = (
        params.hedge_target_symbol
        if params.hedge_target_symbol in close.columns
        else next((s for s in EQUITY_TREND_SYMBOLS if s in close.columns), "")
    )

    threshold = float(config.SENTIMENT_MIN_SCORE)
    rows: dict[pd.Timestamp, pd.Series] = {}
    previous: dict[str, float] = {}
    previous_date: pd.Timestamp | None = None

    for stamp in dates:
        drifted = _drifted_weights(previous, previous_date, stamp, close)
        raw_score = sentiment.loc[stamp] if stamp in sentiment.index else float("nan")
        score = float(raw_score) if pd.notna(raw_score) else float("nan")
        weak = math.isfinite(score) and score < threshold
        report = _sentiment_report(score)
        desired: dict[str, float] = {}

        if weak:
            if switches.active_pivot_enabled:
                # V0 Active Pivot: rotate into the inverse complex.
                desired.update(
                    _active_pivot_weights(
                        bars=bars,
                        stamp=stamp,
                        target=hedge_target,
                        score=score,
                        params=params,
                        ledger=ledger,
                        select_hedge_asset=select_hedge_asset,
                        size=_determine_position_size,
                    )
                )
            # V1: `declined_weak_sentiment` -> 0 weight (no pivot, no position).
        else:
            for symbol in tradable:
                if symbol not in close.columns:
                    continue
                state = guard_states.get(stamp)
                if state is not None and state.is_blocked(symbol):
                    continue
                prob_up = _legacy_prob_up(close, stamp, symbol, params)
                if not math.isfinite(prob_up):
                    continue
                action = decide_action(prob_up)
                if ledger is not None:
                    ledger.note("decide_action_calls")
                if action != "buy":
                    continue
                sized = _determine_position_size(
                    symbol,
                    cap=params.target_weight_cap,
                    prob_up=prob_up,
                    sentiment_report=report,
                    bars=_trailing_bars(bars[symbol], stamp, params.sizing_bars),
                )
                if ledger is not None:
                    ledger.note("position_size_calls")
                weight = _sized_weight(sized, cap=params.target_weight_cap)
                if weight > 0.0:
                    desired[symbol] = weight

        merged = _merge_with_no_trade_band(
            desired,
            drifted,
            band=params.no_trade_band,
            max_gross=params.max_gross_exposure,
        )
        previous = dict(merged)
        previous_date = stamp
        rows[stamp] = _row_from_weights(merged, symbols)

    if not rows:
        raise AblationError("legacy generator produced no target events.")
    return pd.DataFrame.from_dict(rows, orient="index").sort_index()


def _active_pivot_weights(
    *,
    bars: Mapping[str, pd.DataFrame],
    stamp: pd.Timestamp,
    target: str,
    score: float,
    params: LegacySignalParameters,
    ledger: AblationInvocationLedger | None,
    select_hedge_asset: Any,
    size: Any,
) -> dict[str, float]:
    """Active Pivot sizing via the production hedge selector (V0 only).

    ``select_hedge_asset`` fetches trailing bars through ``bar_fetcher``; the
    fetcher is bounded to bars closed at ``stamp`` so the selection is causal.
    Its chatty prints are captured into the ledger instead of the CLI report.
    """

    def fetcher(symbol: str, lookback_days: int | None = None) -> pd.DataFrame:
        return _trailing_bars(
            bars.get(symbol, pd.DataFrame()),
            stamp,
            int(lookback_days or params.hedge_correlation_lookback_days),
        )

    if not target:
        return {}
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        hedge = select_hedge_asset(
            target,
            safe_list=list(params.hedge_safe_list),
            bar_fetcher=fetcher,
            lookback_days=params.hedge_correlation_lookback_days,
            max_corr=float(config.HEDGE_MAX_CORR),
        )
    if ledger is not None:
        ledger.note_hedge(as_of=stamp, symbol=hedge)
    if not hedge or hedge not in bars:
        return {}
    sized = size(
        hedge,
        cap=params.target_weight_cap,
        prob_up=None,  # pivot hedges carry the fixed hedge conviction
        sentiment_report=_sentiment_report(score),
        bars=_trailing_bars(bars[hedge], stamp, params.sizing_bars),
    )
    if ledger is not None:
        ledger.note("position_size_calls")
    weight = _sized_weight(sized, cap=params.target_weight_cap)
    return {hedge: weight} if weight > 0.0 else {}


# ---------------------------------------------------------------------------
# V2 arm: the REAL production dual-horizon decision stack
# ---------------------------------------------------------------------------


def build_point_in_time_store(fixture: Fixture) -> Any:
    """Ingest the fixture's bars + macro records into a real PIT feature store.

    The V2 arm must run the production ``InterdayStrategist`` over a real
    :class:`src.data.PointInTimeFeatureStore`, not over hand-built proxies. Bars
    are written as daily closes (``revision_id`` = calendar date) and macro
    observations as FRED records, exactly like the live connectors.
    """
    from src.data import PointInTimeFeatureStore, PointInTimeRecord

    store = PointInTimeFeatureStore(":mem:")
    records: list[Any] = []
    for symbol, frame in fixture.bars.items():
        index = frame.index
        index = index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
        for stamp, close in zip(index, frame["close"].to_numpy(dtype=float)):
            event = pd.Timestamp(stamp).to_pydatetime()
            records.append(
                PointInTimeRecord(
                    event_time=event,
                    available_at=event,
                    source="alpaca",
                    entity_id=str(symbol),
                    field="close",
                    value=float(close),
                    revision_id=event.date().isoformat(),
                )
            )
    for rec in fixture.macro_records:
        records.append(
            PointInTimeRecord(
                event_time=rec.event_time,
                available_at=rec.available_at,
                source="fred",
                entity_id=rec.entity_id,
                field=rec.field,
                value=float(rec.value),
                revision_id=rec.revision_id,
            )
        )
    store.upsert_records(records)
    return store


def _atr_bps(frame: pd.DataFrame, stamp: pd.Timestamp, lookback: int = 14) -> float:
    """Bar-range proxy in bps: 2x the mean absolute daily move."""
    series = frame["close"].loc[:stamp].dropna()
    moves = series.pct_change().dropna().tail(lookback)
    if moves.empty:
        return float(config.DEFAULT_SPREAD_BPS)
    return abs(float(moves.abs().mean() * 2.0 * 1_0000.0))


def _edge_cost_model(cost_model: CostModel) -> Any:
    """Live net-edge cost inputs built from the SHARED replay CostModel.

    SPEC-W2-04 I6 / SPEC-W2-07 I3: the hurdle and the replay must use the same
    cost assumptions, so this is a projection of ``cost_model`` -- never a
    second, independently configured model.
    """
    from src.edge import SymbolCostModel

    return SymbolCostModel(
        commission_bps=cost_model.commission_bps,
        slippage_min_bps=cost_model.slippage_bps,
        k_atr=float(config.SLIPPAGE_ATR_COEFF),
        safety_margin_bps=float(config.TRADE_SAFETY_MARGIN_BPS),
        venue_fee_bps=cost_model.venue_fee_bps,
        ai_cost_per_decision_usd=cost_model.ai_cost_per_decision_usd,
        per_symbol_commission_bps=dict(cost_model.per_symbol_commission_bps),
    )


def build_production_targets(
    fixture: Fixture,
    *,
    cost_model: CostModel,
    initial_cash: float = 100_000.0,
    ledger: AblationInvocationLedger | None = None,
) -> pd.DataFrame:
    """V2: run the production dual-horizon decision stack over the fixture.

    Per decision bar this invokes, in order:

    1. ``InterdayStrategist.generate_allocation`` (real ``PointInTimeFeatureStore``;
       ``model_registry=None`` is the documented deterministic-momentum path used
       offline -- no model artifact is fabricated),
    2. ``src.rate_guard.evaluate_rate_guard`` + ``apply_rate_guard`` on the matrix,
    3. ``src.tactical_executor.compute_tactical_signal`` for execution urgency,
    4. ``src.edge.evaluate_net_edge`` as the entry hurdle (costs projected from
       the shared ``CostModel``); blocked NEW entries are dropped, reductions are
       never gated,
    5. ``src.treasury_sweep.plan_sweep`` on the idle cash, and the returned
       buy/sell/hold plan is APPLIED to V2's ``SGOV`` target weight (carry is
       reported separately and excluded from trading alpha).

    Only the resulting weights are handed to ``replay_portfolio``; there is no
    second execution engine in the ablation harness. Because the sweep plan is
    folded into the target schedule, ``replay_portfolio`` is what actually
    executes the SGOV buy/sell, so the blotter contains genuine SGOV fills and
    the carry ledger can reconcile against them.
    """
    from src.edge import evaluate_net_edge
    from src.rate_guard import apply_rate_guard, evaluate_rate_guard
    from src.strategist import InterdayStrategist, StrategistConfig
    from src.tactical_executor import compute_tactical_signal
    from src.treasury_sweep import plan_sweep

    bars = fixture.bars
    close = _close_panel(bars)
    dates = _decision_dates(close.index, fixture.window, 1)
    if dates.empty:
        raise AblationError("no V2 decision dates inside the requested window.")

    store = build_point_in_time_store(fixture)
    edge_costs = _edge_cost_model(cost_model)
    symbols = list(bars)
    initial_equity = float(initial_cash)
    rows: dict[pd.Timestamp, pd.Series] = {}
    held: set[str] = set()
    # Simulated SGOV sleeve, tracked as whole shares so each applied sweep plan
    # carries the prior position forward (including its own mark-to-market).
    sgov_qty = 0
    max_sgov_weight = float(config.SWEEP_MAX_ALLOCATION_PCT)
    half_spread = float(config.DEFAULT_SPREAD_BPS) / 2.0 / 10_000.0

    # SPEC-W7-01 item 5 / reviewer B4: this arm's OWN VariantSpec declares
    # ``crypto_spot=False``. ``StrategistConfig.from_config()`` builds
    # ``CORE_UNIVERSE`` from EQUITY_SYMBOLS + CRYPTO_SYMBOLS, so without this
    # filter V2 silently traded a spot-crypto sleeve its declared contract has
    # retired. Filter the crypto pairs out so the arm is truthful; no fixture
    # price or benchmark input is changed.
    strategist_config = StrategistConfig.from_config()
    if not VARIANTS["V2"].crypto_spot or not bool(
        config.CRYPTO_SPOT_EXECUTION_ENABLED
    ):
        from src.execution import is_crypto_asset

        equity_universe = tuple(
            symbol
            for symbol in strategist_config.core_universe
            if not is_crypto_asset(symbol)
        )
        if equity_universe != strategist_config.core_universe:
            strategist_config = replace(
                strategist_config, core_universe=equity_universe
            )

    with tempfile.TemporaryDirectory(prefix="ablation-strategist-") as state_dir:
        strategist = InterdayStrategist(
            config=strategist_config,
            feature_store=store,
            model_registry=None,
            state_path=str(Path(state_dir) / "strategist_state.json"),
            allow_model_fallback=False,
        )
        for stamp in dates:
            as_of = stamp.to_pydatetime()
            matrix = strategist.generate_allocation(as_of=as_of)
            if ledger is not None:
                ledger.note("strategist_calls")
                ledger.strategist_rows += len(matrix.rows)
                ledger.note_strategist_regime(str(matrix.regime))
                ledger.note_expected_return_source(
                    str(matrix.diagnostics.get("expected_return_source", "unknown"))
                )

            allocation = dict(matrix.rows)
            guard = evaluate_rate_guard(store, as_of=as_of)
            if ledger is not None:
                ledger.note("rate_guard_calls")
                ledger.note_regime(guard.regime.value)
                ledger.rate_guard_blocked_symbols += len(guard.blocked_symbols)
            allocation = apply_rate_guard(allocation, guard)
            if ledger is not None:
                ledger.note("apply_rate_guard_calls")

            weights: dict[str, float] = {}
            for symbol, row in allocation.items():
                weight = max(0.0, float(row.target_weight))
                if weight <= 1e-9 or symbol not in bars:
                    continue
                frame = bars[symbol]
                if stamp not in frame.index:
                    continue
                price = float(frame.at[stamp, "close"])
                if not math.isfinite(price) or price <= 0.0:
                    continue
                features = pd.Series(
                    {
                        "vwap_distance": 0.0,
                        "order_flow_imbalance": 0.0,
                        "volume_percentile": 0.5,
                        "spread_bps": float(config.DEFAULT_SPREAD_BPS),
                        "bar_range_bps": _atr_bps(frame, stamp),
                    }
                )
                signal = compute_tactical_signal(
                    symbol=symbol, intraday_features=features
                )
                if ledger is not None:
                    ledger.note("tactical_signal_calls")
                edge = evaluate_net_edge(
                    expected_return=row.expected_return,
                    horizon_days=row.horizon_days,
                    reference_price=price,
                    bid=price * (1.0 - half_spread),
                    ask=price * (1.0 + half_spread),
                    atr_bps=_atr_bps(frame, stamp),
                    urgency=float(signal.urgency),
                    symbol=symbol,
                    costs=edge_costs,
                    quote_age_seconds=0.0,
                    direction=1.0,
                    reduce_only=False,
                )
                if ledger is not None:
                    ledger.note_net_edge(edge.reasons, allowed=edge.allowed)
                if not edge.allowed and symbol not in held:
                    # A NEW entry that does not clear the all-in hurdle is
                    # declined; an existing position is never force-exited by
                    # the hurdle (reductions are always allowed).
                    continue
                weights[symbol] = weight
            held = set(weights)

            gross = sum(weights.values())
            sgov = bars.get(config.SWEEP_SYMBOL)
            if sgov is not None and stamp in sgov.index:
                sgov_price = float(sgov.at[stamp, "close"])
                sgov_value = float(sgov_qty) * sgov_price
                # The planner sees the cash BEFORE this event's risk entries are
                # funded, with the new risk-target notional reserved as open
                # orders (the same contract the live post-entry adapter uses).
                # That lets it sell SGOV to fund a target increase -- merely
                # restoring its 5% operating buffer would leave the risk targets
                # unfunded and force the replay to scale every buy down.
                cash_before_targets = max(0.0, initial_equity - sgov_value)
                risk_notional = float(gross) * initial_equity
                sweep = plan_sweep(
                    settled_cash=cash_before_targets,
                    open_order_notional=risk_notional,
                    # Sub-task 0B-13: ``risk_notional`` is EXCLUSIVELY the
                    # non-SGOV risk targets this event is about to fund, so the
                    # SGOV share of the reserve is a PROVEN ``0.0`` (the target
                    # schedule carries no pending unfilled treasury orders
                    # across close-to-open steps). Passing it explicitly keeps
                    # the planner's conservative "whole reserve charged to the
                    # cap" fallback for the unknown-composition case out of the
                    # replay, which would otherwise starve the sleeve.
                    pending_sgov_buy_notional=0.0,
                    sgov_position_value=sgov_value,
                    equity=initial_equity,
                    # The target schedule is a decision made at the session
                    # close and executed by the replay at the NEXT open, so the
                    # plan is evaluated for that open. Leaving the check on the
                    # close timestamp would make every DST-summer decision hold
                    # (20:00 UTC == 16:00 ET) and strand an oversized SGOV
                    # sleeve while risk targets changed. SPEC-W2-05: the
                    # planner re-checks the XNYS session on EVERY day now, so
                    # the clock is moved one minute INSIDE the session
                    # (19:59 UTC == 15:59 ET in summer) instead of trusting the
                    # caller's ``market_open`` snapshot at the closing bell.
                    now=as_of - timedelta(minutes=1),
                    market_open=True,
                    sgov_price=sgov_price,
                    sgov_bid=sgov_price * (1.0 - 1e-5),
                    sgov_ask=sgov_price * (1.0 + 1e-5),
                    quote_age_seconds=0.0,
                )
                if ledger is not None:
                    ledger.note_sweep(
                        action=str(sweep.action),
                        notional=float(getattr(sweep, "notional", 0.0) or 0.0),
                    )
                # APPLY the plan to the V2 target schedule. Without this the
                # sweep is only a counted invocation and the replay blotter can
                # never contain an SGOV fill (SPEC-W2-08 / reviewer gap).
                if sweep.action == "buy":
                    sgov_qty += int(sweep.quantity)
                elif sweep.action == "sell":
                    sgov_qty = max(0, sgov_qty - int(sweep.quantity))
                # ``hold`` keeps the existing sleeve weight unchanged.
                if sgov_qty > 0:
                    weights[config.SWEEP_SYMBOL] = min(
                        max_sgov_weight,
                        float(sgov_qty) * sgov_price / initial_equity,
                    )
            rows[stamp] = pd.Series(
                {symbol: weights.get(symbol, 0.0) for symbol in symbols}, dtype=float
            )

    if not rows:
        raise AblationError("V2 production stack produced no target events.")
    return pd.DataFrame.from_dict(rows, orient="index").sort_index()


# ---------------------------------------------------------------------------
# Variant dispatch
# ---------------------------------------------------------------------------


def build_variant_targets(
    variant: VariantSpec | str,
    fixture: Fixture,
    *,
    cost_model: CostModel,
    seed: int = DEFAULT_SEED,
    initial_cash: float = 100_000.0,
    switches: BleedSwitches | None = None,
    ledger: AblationInvocationLedger | None = None,
) -> pd.DataFrame:
    """Build the causal target-weight schedule for one variant.

    V0 and V1 are the SAME generator (:func:`build_legacy_targets`) with
    different :class:`BleedSwitches`; V2 runs the production dual-horizon stack
    (:func:`build_production_targets`). V3 is never fabricated.

    ``switches`` overrides the declared switches for an arm -- used by the
    paired-ablation test to prove that V0 and V1 are byte-identical when the
    three bleed switches are equal.
    """
    spec = VARIANTS[variant] if isinstance(variant, str) else variant
    if spec.variant_id == "V3":
        raise AblationError(
            "V3 has no Wave 3-5 signal stack in Wave 2; refusing to fabricate a "
            "target schedule (SPEC-W2-08 I3)."
        )
    if not isinstance(fixture, Fixture):
        raise TypeError("fixture must be a Fixture.")
    if not isinstance(cost_model, CostModel):
        raise TypeError("cost_model must be a CostModel.")
    if not fixture.bars:
        raise AblationError("fixture has no bars.")
    if switches is not None and spec.variant_id not in {"V0", "V1"}:
        raise AblationError("only the legacy arms (V0/V1) accept bleed switches.")

    if spec.variant_id in {"V0", "V1"}:
        targets = build_legacy_targets(
            fixture,
            switches=switches or VARIANT_BLEED_SWITCHES[spec.variant_id],
            ledger=ledger,
        )
    else:
        targets = build_production_targets(
            fixture,
            cost_model=cost_model,
            initial_cash=initial_cash,
            ledger=ledger,
        )

    if targets.empty:
        raise AblationError(f"{spec.variant_id} produced no target events.")
    if not targets.index.is_unique:
        raise AblationError(f"{spec.variant_id} target schedule has duplicate decisions.")
    return targets.sort_index()


# ---------------------------------------------------------------------------
# Replay accounting: round trips, AI allocation, metrics
# ---------------------------------------------------------------------------


@dataclass
class VariantResult:
    """One variant's replay output plus the derived trade-level evidence."""

    spec: VariantSpec
    replay: ReplayResult
    targets: pd.DataFrame
    round_trips: pd.DataFrame
    metrics: dict[str, Any]
    cost_model: CostModel
    window: tuple[str, str]
    symbols: tuple[str, ...]
    carry: dict[str, Any] = field(default_factory=dict)

    def report(self) -> dict[str, Any]:
        return {
            **self.spec.report(),
            "status": "ok",
            "window": {"start": self.window[0], "end": self.window[1]},
            "symbols": list(self.symbols),
            "metrics": _json_safe(self.metrics),
        }


ROUND_TRIP_COLUMNS: tuple[str, ...] = (
    "variant_id",
    "symbol",
    "behavior",
    "qty",
    "entry_time",
    "exit_time",
    "entry_decision_time",
    "exit_decision_time",
    "entry_reference_price",
    "exit_reference_price",
    "entry_price",
    "exit_price",
    "entry_notional_usd",
    "exit_proceeds_usd",
    "gross_pnl_usd",
    "net_pnl_usd",
    "net_pnl_bps",
    "cost_usd",
    "ai_cost_usd",
    "holding_days",
    "exit_reason",
)


def _behavior_for(symbol: str, spec: VariantSpec) -> str:
    if symbol in INVERSE_SYMBOLS:
        return "active_pivot_inverse_etf"
    if symbol in CRYPTO_SYMBOLS:
        return "crypto_spot_churn"
    if symbol in BOND_SYMBOLS:
        return "duration_rate_guarded" if spec.rate_guard else "ungated_duration"
    if symbol == config.SWEEP_SYMBOL:
        return "treasury_carry"
    return "core_equity"


def _synthetic_exit_cost(
    cost_model: CostModel,
    symbol: str,
    qty: float,
    reference_price: float,
) -> tuple[float, float, float]:
    """Price + dollar cost components for a mark-to-market liquidation.

    The replay's blotter does not contain a final exit if the window ends while
    a position is open. Leaving that PnL unrealized (and free of exit costs)
    would flatter every variant. The synthetic exit applies the SAME CostModel
    sell-side treatment as a real fill and is tagged ``mark_to_market``.
    """
    fill_price = cost_model.execution_price("sell", reference_price)
    notional = qty * fill_price
    commission = cost_model.commission(symbol, notional)
    spread_cost = abs(qty) * reference_price * (cost_model.spread_bps / 2.0) / 10_000.0
    slippage = abs(qty) * reference_price * (cost_model.slippage_bps / 10_000.0)
    venue_fee = cost_model.venue_fee(notional)
    total = commission + spread_cost + slippage + venue_fee
    return float(fill_price), float(total), float(commission + venue_fee)


def _trading_blotter(trades: pd.DataFrame) -> pd.DataFrame:
    """Blotter rows that are TRADING fills (SGOV sweep fills removed).

    Global Invariant 4: carry is not alpha. SGOV sweep fills are reconciled in
    :func:`_carry_for_variant` and must never enter FIFO round trips,
    expectancy, hit rate, profit factor or trading turnover.
    """
    if trades is None or getattr(trades, "empty", True):
        return trades
    if "symbol" not in getattr(trades, "columns", ()):
        return trades
    mask = trades["symbol"].astype(str).str.upper() != config.SWEEP_SYMBOL
    return trades.loc[mask].reset_index(drop=True)


def _build_round_trips(
    blotter: pd.DataFrame,
    *,
    spec: VariantSpec,
    cost_model: CostModel,
    final_closes: Mapping[str, float],
    final_timestamp: pd.Timestamp | None,
    ai_spend_usd: float,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """FIFO-match fills into round-trip trades and allocate AI spend once.

    AI cost is charged by the replay once per DECISION. Here each decision's
    cost is divided across the fills that decision produced, and any remaining
    cost from decisions that produced no fill is spread across the completed
    round trips. The total allocated therefore equals ``ai_spend_usd`` without
    ever charging a per-fill AI fee (SPEC-W2-07 I2).
    """
    diagnostics: dict[str, Any] = {
        "ai_spend_usd": float(ai_spend_usd),
        "ai_cost_allocated_usd": 0.0,
        "unallocated_ai_spend_usd": 0.0,
        "open_positions_liquidated": 0,
        "round_trip_count": 0,
    }
    if blotter is None or blotter.empty:
        return pd.DataFrame(columns=ROUND_TRIP_COLUMNS), diagnostics

    frame = blotter.copy().reset_index(drop=True)
    frame["_seq"] = np.arange(len(frame))
    for column in ("decision_time", "timestamp"):
        frame[column] = pd.to_datetime(frame[column], utc=True, errors="coerce")
    for column in ("qty", "price", "reference_price", "commission", "venue_fee", "total_cost"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce").fillna(0.0)

    # Per-fill share of its decision's AI fee (one fee per decision, not per fill).
    ai_cost_per_decision = float(cost_model.ai_cost_per_decision_usd)
    allocation = pd.Series(0.0, index=frame.index, dtype=float)
    if ai_cost_per_decision > 0.0 and ai_spend_usd > 0.0:
        per_decision = frame.groupby("decision_time").size()
        # The replay charged one fee per target event. Decisions that produced
        # no fill do not appear in the blotter; their fee is the residual
        # distributed after the round trips are built. If a caller injects a
        # fake replay that charged less than one fee per filled decision, scale
        # down rather than inventing spend.
        filled_decision_fees = float(ai_cost_per_decision) * len(per_decision)
        scale = min(1.0, float(ai_spend_usd) / filled_decision_fees) if filled_decision_fees else 0.0
        for stamp, count in per_decision.items():
            fee = float(ai_cost_per_decision) * scale
            allocation.loc[frame.index[frame["decision_time"] == stamp]] = (
                fee / float(count) if count else 0.0
            )

    def allocate_ai(fill_index: int, qty: float, fill_qty: float) -> float:
        if fill_qty <= 0.0:
            return 0.0
        return float(allocation.loc[fill_index]) * min(1.0, qty / fill_qty)

    round_trips: list[dict[str, Any]] = []
    lots_by_symbol: dict[str, deque[dict[str, Any]]] = {}

    for symbol, group in frame.groupby("symbol", sort=False):
        lots: deque[dict[str, Any]] = deque()
        lots_by_symbol[str(symbol)] = lots
        for index, fill in group.sort_values("_seq").iterrows():
            side = str(fill["side"]).lower()
            qty = float(fill["qty"])
            if qty <= 0.0:
                continue
            price = float(fill["price"])
            reference = float(fill["reference_price"])
            if not math.isfinite(reference) or reference <= 0.0:
                reference = price
            if side == "buy":
                lots.append(
                    {
                        "qty": qty,
                        "price": price,
                        "reference": reference,
                        "commission": float(fill["commission"]),
                        "venue_fee": float(fill["venue_fee"]),
                        "total_cost": float(fill["total_cost"]),
                        "decision_time": fill["decision_time"],
                        "fill_index": int(index),
                        "fill_qty": qty,
                    }
                )
                continue
            if side != "sell":
                raise AblationError(f"unsupported fill side {side!r}.")
            remaining = qty
            while remaining > 1e-12 and lots:
                lot = lots[0]
                matched = min(remaining, float(lot["qty"]))
                if matched <= 0.0:
                    lots.popleft()
                    continue
                share = matched / float(lot["qty"]) if lot["qty"] > 0.0 else 1.0
                entry_cost = float(lot["total_cost"]) * share
                entry_ai = allocate_ai(
                    int(lot["fill_index"]), matched, float(lot["fill_qty"])
                )
                exit_cost = float(fill["total_cost"]) * (matched / qty)
                exit_ai = allocate_ai(int(index), matched, qty)
                entry_notional = matched * float(lot["reference"]) + entry_cost
                exit_proceeds = matched * reference - exit_cost
                gross_pnl = matched * (reference - float(lot["reference"]))
                net_pnl = exit_proceeds - entry_notional - entry_ai - exit_ai
                holding_days = max(
                    0.0,
                    (fill["timestamp"] - lot["decision_time"]).total_seconds() / 86_400.0,
                )
                round_trips.append(
                    {
                        "variant_id": spec.variant_id,
                        "symbol": str(symbol),
                        "behavior": _behavior_for(str(symbol), spec),
                        "qty": matched,
                        "entry_time": lot["decision_time"],
                        "exit_time": fill["timestamp"],
                        "entry_decision_time": lot["decision_time"],
                        "exit_decision_time": fill["decision_time"],
                        "entry_reference_price": float(lot["reference"]),
                        "exit_reference_price": reference,
                        "entry_price": float(lot["price"]),
                        "exit_price": price,
                        "entry_notional_usd": entry_notional,
                        "exit_proceeds_usd": exit_proceeds,
                        "gross_pnl_usd": gross_pnl,
                        "net_pnl_usd": net_pnl,
                        "net_pnl_bps": (
                            net_pnl / entry_notional * 10_000.0
                            if entry_notional > 0.0
                            else 0.0
                        ),
                        "cost_usd": entry_cost + exit_cost,
                        "ai_cost_usd": entry_ai + exit_ai,
                        "holding_days": holding_days,
                        "exit_reason": "sell",
                    }
                )
                lot["qty"] = float(lot["qty"]) - matched
                remaining -= matched
                if lot["qty"] <= 1e-12:
                    lots.popleft()
            if remaining > 1e-9:
                raise AblationError(
                    f"sell fill for {symbol} exceeds open lots by {remaining}; "
                    "replay should be long-only."
                )

    # Mark any remaining open positions to the final close with an explicit
    # exit cost, so the report does not cherry-pick unrealized winners.
    for symbol, lots in lots_by_symbol.items():
        mark = _safe_float(final_closes.get(symbol), default=float("nan"))
        if not math.isfinite(mark) or mark <= 0.0:
            diagnostics["unpriced_open_positions"] = int(
                diagnostics.get("unpriced_open_positions", 0) + len(lots)
            )
            continue
        for lot in lots:
            qty = float(lot["qty"])
            if qty <= 1e-12:
                continue
            exit_price, exit_cost, _exit_cash_cost = _synthetic_exit_cost(
                cost_model, symbol, qty, mark
            )
            share = 1.0
            entry_cost = float(lot["total_cost"]) * share
            entry_ai = allocate_ai(
                int(lot["fill_index"]), qty, float(lot["fill_qty"])
            )
            entry_notional = qty * float(lot["reference"]) + entry_cost
            exit_proceeds = qty * mark - exit_cost
            gross_pnl = qty * (mark - float(lot["reference"]))
            net_pnl = exit_proceeds - entry_notional - entry_ai
            exit_time = final_timestamp if final_timestamp is not None else lot["decision_time"]
            round_trips.append(
                {
                    "variant_id": spec.variant_id,
                    "symbol": str(symbol),
                    "behavior": _behavior_for(str(symbol), spec),
                    "qty": qty,
                    "entry_time": lot["decision_time"],
                    "exit_time": exit_time,
                    "entry_decision_time": lot["decision_time"],
                    "exit_decision_time": pd.NaT,
                    "entry_reference_price": float(lot["reference"]),
                    "exit_reference_price": mark,
                    "entry_price": float(lot["price"]),
                    "exit_price": exit_price,
                    "entry_notional_usd": entry_notional,
                    "exit_proceeds_usd": exit_proceeds,
                    "gross_pnl_usd": gross_pnl,
                    "net_pnl_usd": net_pnl,
                    "net_pnl_bps": (
                        net_pnl / entry_notional * 10_000.0
                        if entry_notional > 0.0
                        else 0.0
                    ),
                    "cost_usd": entry_cost + exit_cost,
                    "ai_cost_usd": entry_ai,
                    "holding_days": max(
                        0.0,
                        (exit_time - lot["decision_time"]).total_seconds() / 86_400.0,
                    ),
                    "exit_reason": "mark_to_market",
                }
            )
            diagnostics["open_positions_liquidated"] += 1

    result = pd.DataFrame(round_trips, columns=list(ROUND_TRIP_COLUMNS))
    if result.empty:
        diagnostics["ai_cost_allocated_usd"] = 0.0
        diagnostics["unallocated_ai_spend_usd"] = float(ai_spend_usd)
        return result, diagnostics

    # Decisions that never produced a fill still cost real money. Spread that
    # residual evenly across completed trades so the trade-level total is net
    # of the FULL AI spend, never zero and never double-counted.
    allocated = float(result["ai_cost_usd"].sum())
    residual = max(0.0, float(ai_spend_usd) - allocated)
    if residual > 1e-12:
        per_trade = residual / len(result)
        result["ai_cost_usd"] = result["ai_cost_usd"] + per_trade
        result["net_pnl_usd"] = result["net_pnl_usd"] - per_trade
        result["net_pnl_bps"] = np.where(
            result["entry_notional_usd"] > 0.0,
            result["net_pnl_usd"] / result["entry_notional_usd"] * 10_000.0,
            0.0,
        )
        allocated += residual

    diagnostics["ai_cost_allocated_usd"] = float(allocated)
    diagnostics["unallocated_ai_spend_usd"] = max(
        0.0, float(ai_spend_usd) - float(allocated)
    )
    diagnostics["round_trip_count"] = int(len(result))
    return result.reset_index(drop=True), diagnostics


def non_overlapping_returns(equity: Sequence[float], *, window_days: int = 5) -> np.ndarray:
    """Returns sampled over NON-OVERLAPPING ``window_days`` windows.

    A 5-day label sampled every day is five overlapping labels; annualizing its
    dispersion overstates the number of independent observations. This helper
    uses only windows ``[0,5), [5,10), ...`` so the Sharpe denominator counts
    independent periods. It is used by the report's ``net_sharpe``.
    """
    if window_days < 1:
        raise ValueError("window_days must be >= 1.")
    values = np.asarray(list(equity), dtype=float)
    if values.size < window_days + 1:
        return np.array([], dtype=float)
    starts = np.arange(0, values.size - window_days, window_days, dtype=int)
    if starts.size == 0:
        return np.array([], dtype=float)
    base = values[starts]
    future = values[starts + window_days]
    with np.errstate(divide="ignore", invalid="ignore"):
        returns = np.where(base > 0.0, future / base - 1.0, np.nan)
    return returns[np.isfinite(returns)]


def _turnover(targets: pd.DataFrame) -> tuple[float, float]:
    if targets is None or targets.empty:
        return 0.0, 0.0
    frame = targets.astype(float)
    changes = frame.diff().abs().sum().sum()
    initial = frame.iloc[0].abs().sum()
    total = float(changes + initial)
    return total, total / max(len(frame), 1)


def _profit_factor(net_pnl: pd.Series) -> float | None:
    gross_profit = float(net_pnl[net_pnl > 0.0].sum())
    gross_loss = float(-net_pnl[net_pnl < 0.0].sum())
    if gross_loss <= 0.0:
        return None if gross_profit <= 0.0 else float("inf")
    return gross_profit / gross_loss


def _carry_for_variant(
    spec: VariantSpec,
    fixture: Fixture,
    replay: ReplayResult,
    cost_model: CostModel,
) -> dict[str, Any]:
    """Reconcile SGOV carry from the ACTUAL replayed SGOV fills and position.

    The previous implementation estimated carry from the equity curve (idle
    cash x SGOV return for one entry/one exit). That number was unrelated to the
    sweep plans and could not be reconciled with the blotter. This version:

    * filters the real replay blotter to SGOV sweep fills;
    * FIFO-matches every SGOV sell against the preceding SGOV buys (charging the
      same commissions/venue fees the blotter charged) into a
      :class:`~src.treasury_sweep.CarryLedger`;
    * marks any remaining SGOV inventory to the final SGOV close in the window;
    * proves the FIFO+mark result equals the SGOV sub-book cash flow plus the
      final position mark (``reconciliation_gap_usd``), and
    * splits total replay PnL with
      :func:`~src.treasury_sweep.compute_carry_vs_trading_pnl` so the carry
      contribution is explicitly separated from trading alpha.

    Carry is never added to trading expectancy: the caller removes SGOV fills
    from the trading blotter before FIFO round-trip accounting.
    """
    symbol = config.SWEEP_SYMBOL
    base: dict[str, Any] = {
        "enabled": bool(spec.sgov_sweep),
        "symbol": symbol,
        "source": "replayed_sgov_fills",
        "carry_pnl_usd": 0.0,
        "carry_gross_pnl_usd": 0.0,
        "carry_costs_usd": 0.0,
        "realized_carry_usd": 0.0,
        "unrealized_mark_usd": 0.0,
        "dividends_usd": 0.0,
        "interest_usd": 0.0,
        "sgov_fill_count": 0,
        "sgov_buy_fills": 0,
        "sgov_sell_fills": 0,
        "sgov_trade_count": 0,
        "sgov_bought_notional_usd": 0.0,
        "sgov_sold_notional_usd": 0.0,
        "sgov_open_qty": 0.0,
        "sgov_mark_price": None,
        "sgov_mark_value_usd": 0.0,
        "sgov_exit_cost_if_liquidated_usd": 0.0,
        "average_sweep_notional_usd": 0.0,
        "max_sgov_position_value_usd": 0.0,
        "total_pnl_usd": 0.0,
        "trading_pnl_usd": 0.0,
        "reconciliation_gap_usd": 0.0,
        "cashflow_reconciliation_usd": 0.0,
        "excluded_from_trading_alpha": True,
        "reason": "disabled for this variant",
        "carry_rows": [],
        "carry_pnl_path_usd": [],
    }
    if not spec.sgov_sweep:
        return base

    blotter = replay.trades
    if blotter is None or blotter.empty or "symbol" not in blotter.columns:
        base["reason"] = "no replayed SGOV sweep fills"
        return base
    frame = blotter[
        blotter["symbol"].astype(str).str.upper() == symbol
    ].copy()
    if frame.empty:
        base["reason"] = "V2 target schedule produced no executed SGOV sweep fills"
        return base

    frame["_seq"] = np.arange(len(frame))
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
    frame = frame.dropna(subset=["timestamp"])
    for column in ("qty", "price", "commission", "venue_fee", "total_cost"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce").fillna(0.0)
    frame = frame[frame["qty"] > 0.0].sort_values("_seq")
    if frame.empty:
        base["reason"] = "SGOV blotter rows carry no executed quantity"
        return base

    from src.treasury_sweep import CarryLedger, compute_carry_vs_trading_pnl

    lots: deque[dict[str, float]] = deque()
    ledger = CarryLedger(symbol=symbol)
    buy_fills = 0
    sell_fills = 0
    matched_closes = 0
    bought_notional = 0.0
    sold_notional = 0.0
    cash_in = 0.0
    cash_out = 0.0
    for row in frame.itertuples(index=False):
        side = str(getattr(row, "side", "")).lower()
        qty = float(getattr(row, "qty"))
        price = float(getattr(row, "price"))
        commission = float(getattr(row, "commission"))
        venue_fee = float(getattr(row, "venue_fee"))
        stamp = pd.Timestamp(getattr(row, "timestamp"))
        if side == "buy":
            buy_fills += 1
            bought_notional += qty * price
            cash_out += qty * price + commission + venue_fee
            lots.append(
                {
                    "qty": qty,
                    "price": price,
                    # Per-share fee rate so a partial FIFO match only carries its
                    # own share of the entry commission/venue fee.
                    "fee_per_unit": (commission + venue_fee) / qty,
                }
            )
            continue
        if side != "sell":
            raise AblationError(f"unsupported SGOV fill side {side!r}.")
        sell_fills += 1
        sold_notional += qty * price
        cash_in += qty * price - commission - venue_fee
        remaining = qty
        sell_fee_per_unit = (commission + venue_fee) / qty
        while remaining > 1e-12 and lots:
            lot = lots[0]
            matched = min(remaining, float(lot["qty"]))
            if matched <= 0.0:
                lots.popleft()
                continue
            realized = matched * (price - float(lot["price"]))
            realized -= matched * float(lot["fee_per_unit"])
            realized -= matched * sell_fee_per_unit
            ledger.record_realized(
                as_of=stamp.date(),
                qty=matched,
                price=price,
                realized=realized,
            )
            matched_closes += 1
            lot["qty"] = float(lot["qty"]) - matched
            remaining -= matched
            if float(lot["qty"]) <= 1e-12:
                lots.popleft()
        if remaining > 1e-9:
            raise AblationError(
                f"SGOV sell fill exceeds the open SGOV lots by {remaining}; "
                "the replay must be long-only."
            )

    # Final mark: the last SGOV close at or before the final replayed bar. Never
    # use a close AFTER the replay window (that would leak a future mark).
    curve = replay.equity_curve
    if curve is None or curve.empty:
        base["reason"] = "replayed SGOV fills exist but the equity curve is empty"
        return base
    curve_ts = pd.to_datetime(curve["timestamp"], utc=True, errors="coerce")
    curve_ts = curve_ts.dropna()
    if curve_ts.empty:
        base["reason"] = "replayed SGOV fills exist but the equity timestamps are invalid"
        return base
    final_ts = pd.Timestamp(curve_ts.iloc[-1])
    sgov_bars = fixture.bars.get(symbol)
    if sgov_bars is None or sgov_bars.empty:
        base["reason"] = "SGOV fills exist but SGOV bars are unavailable to mark"
        return base
    closes = pd.to_numeric(sgov_bars["close"], errors="coerce").dropna()
    closes = closes.loc[closes.index <= final_ts]
    if closes.empty:
        base["reason"] = "no SGOV close at or before the final replayed bar"
        return base
    mark_price = float(closes.iloc[-1])

    open_qty = float(sum(float(lot["qty"]) for lot in lots))
    unrealized = 0.0
    for lot in lots:
        qty = float(lot["qty"])
        unrealized += qty * (mark_price - float(lot["price"]))
        unrealized -= qty * float(lot["fee_per_unit"])
    open_value = open_qty * mark_price
    exit_cost = (
        float(_synthetic_exit_cost(cost_model, symbol, open_qty, mark_price)[1])
        if open_qty > 0.0
        else 0.0
    )

    realized_carry = float(ledger.realized_carry)
    dividends = float(ledger.dividends)
    interest = float(ledger.interest)
    fifo_mark_pnl = realized_carry + unrealized
    # Exact SGOV sub-book identity: cash received - cash paid + residual mark
    # equals FIFO realized + open mark (dividends/interest are separate accruals).
    cashflow_pnl = cash_in - cash_out + open_value
    reconciliation_gap = cashflow_pnl - fifo_mark_pnl
    carry_pnl = fifo_mark_pnl + dividends + interest
    if abs(reconciliation_gap) > 1e-4:
        raise AblationError(
            "SGOV carry does not reconcile with the replayed fills: "
            f"FIFO+mark={carry_pnl!r}, cashflow+mark={cashflow_pnl!r} "
            f"(gap={reconciliation_gap!r})."
        )

    sgov_costs = float(pd.to_numeric(frame["total_cost"], errors="coerce").fillna(0.0).sum())
    carry_gross = carry_pnl + sgov_costs

    # Time-weighted sleeve value from the actual position path, for a carry
    # return denominator that is not an idle-cash guess. The same reconstruction
    # yields the cumulative carry PnL path, which is subtracted from the marked
    # equity curve to produce ex-carry Sharpe/CAGR (carry != alpha).
    marks = closes.reindex(curve_ts, method="ffill")
    frame_sides = frame["side"].astype(str).str.lower().to_numpy()
    frame_qty = pd.to_numeric(frame["qty"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
    frame_price = pd.to_numeric(frame["price"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
    frame_commission = pd.to_numeric(
        frame["commission"], errors="coerce"
    ).fillna(0.0).to_numpy(dtype=float)
    frame_venue_fee = pd.to_numeric(
        frame["venue_fee"], errors="coerce"
    ).fillna(0.0).to_numpy(dtype=float)
    signed = np.where(frame_sides == "buy", frame_qty, -frame_qty)
    fill_cash = np.where(
        frame_sides == "buy",
        -(frame_qty * frame_price + frame_commission + frame_venue_fee),
        frame_qty * frame_price - frame_commission - frame_venue_fee,
    )
    fill_times = list(frame["timestamp"])
    qty_path = np.zeros(len(curve_ts), dtype=float)
    cash_path = np.zeros(len(curve_ts), dtype=float)
    cumulative_qty = 0.0
    cumulative_cash = 0.0
    pointer = 0
    for index, stamp in enumerate(curve_ts):
        while pointer < len(fill_times) and pd.Timestamp(fill_times[pointer]) <= stamp:
            cumulative_qty += float(signed[pointer])
            cumulative_cash += float(fill_cash[pointer])
            pointer += 1
        qty_path[index] = cumulative_qty
        cash_path[index] = cumulative_cash
    mark_values = pd.to_numeric(marks, errors="coerce").to_numpy(dtype=float)
    sleeve_values = qty_path * mark_values
    carry_path = cash_path + sleeve_values
    # Dividend/interest carry rows (none in the synthetic fixture) accrue from
    # their stamped date onward so the path still ends at total carry PnL.
    for row in ledger.rows:
        if row.kind not in {"dividend", "interest"}:
            continue
        amount = float(row.dividends) + float(row.interest)
        for index, stamp in enumerate(curve_ts):
            if pd.Timestamp(stamp).date() >= row.as_of:
                carry_path[index] += amount
    finite_sleeve_values = sleeve_values[np.isfinite(sleeve_values)]
    average_notional = (
        float(finite_sleeve_values.mean()) if finite_sleeve_values.size else 0.0
    )
    max_notional = (
        float(finite_sleeve_values.max()) if finite_sleeve_values.size else 0.0
    )
    if abs(float(carry_path[-1]) - carry_pnl) > 1e-4:
        raise AblationError(
            "SGOV carry path does not end at the reconciled carry PnL: "
            f"path={float(carry_path[-1])!r}, reconciled={carry_pnl!r}."
        )

    initial_equity = _safe_float((replay.metrics or {}).get("initial_equity"))
    final_equity = _safe_float((replay.metrics or {}).get("final_equity"))
    if not math.isfinite(initial_equity) or not math.isfinite(final_equity):
        equity = pd.to_numeric(curve["equity"], errors="coerce").dropna()
        initial_equity = float(equity.iloc[0]) if not equity.empty else 0.0
        final_equity = float(equity.iloc[-1]) if not equity.empty else 0.0
    total_pnl = float(final_equity - initial_equity)
    split = compute_carry_vs_trading_pnl(total_pnl=total_pnl, carry_pnl=carry_pnl)

    window_closes = closes[
        (closes.index >= _utc(fixture.window[0]))
        & (closes.index <= _utc(fixture.window[1]) + pd.Timedelta(hours=23, minutes=59))
    ]
    sgov_return = (
        float(window_closes.iloc[-1] / window_closes.iloc[0] - 1.0)
        if len(window_closes) >= 2
        else 0.0
    )

    return {
        **base,
        "carry_pnl_usd": round(float(carry_pnl), 10),
        "carry_gross_pnl_usd": round(float(carry_gross), 10),
        "carry_costs_usd": round(sgov_costs, 10),
        "realized_carry_usd": round(realized_carry, 10),
        "unrealized_mark_usd": round(float(unrealized), 10),
        "dividends_usd": round(float(ledger.dividends), 10),
        "interest_usd": round(float(ledger.interest), 10),
        "sgov_fill_count": int(len(frame)),
        "sgov_buy_fills": int(buy_fills),
        "sgov_sell_fills": int(sell_fills),
        "sgov_trade_count": int(matched_closes),
        "sgov_bought_notional_usd": round(bought_notional, 6),
        "sgov_sold_notional_usd": round(sold_notional, 6),
        "sgov_open_qty": round(open_qty, 10),
        "sgov_mark_price": round(mark_price, 10),
        "sgov_mark_value_usd": round(open_value, 6),
        "sgov_exit_cost_if_liquidated_usd": round(exit_cost, 10),
        "average_sweep_notional_usd": round(average_notional, 2),
        "max_sgov_position_value_usd": round(max_notional, 2),
        "sgov_return_pct": round(sgov_return, 10),
        "total_pnl_usd": round(total_pnl, 10),
        "trading_pnl_usd": round(float(split.trading_pnl), 10),
        "reconciliation_gap_usd": round(float(reconciliation_gap), 10),
        "cashflow_reconciliation_usd": round(float(cashflow_pnl), 10),
        "reason": (
            "FIFO-reconciled from the replayed SGOV fills plus the final SGOV "
            "mark; carry is excluded from trading alpha"
        ),
        "carry_rows": ledger.to_dict(),
        "carry_pnl_path_usd": [
            round(float(value), 10) for value in carry_path.tolist()
        ],
    }


def _per_symbol_metrics(round_trips: pd.DataFrame) -> dict[str, Any]:
    if round_trips.empty:
        return {}
    result: dict[str, Any] = {}
    for symbol, group in round_trips.groupby("symbol", sort=True):
        net = pd.to_numeric(group["net_pnl_usd"], errors="coerce").fillna(0.0)
        bps = pd.to_numeric(group["net_pnl_bps"], errors="coerce").fillna(0.0)
        result[str(symbol)] = {
            "trade_count": int(len(group)),
            "net_pnl_usd_total": _round(float(net.sum())),
            "net_expectancy_per_trade": _round(float(net.mean())),
            "net_expectancy_bps": _round(float(bps.mean())),
            "hit_rate": _round(float((net > 0.0).mean())),
        }
    return result


def _retired_behavior_attribution(round_trips: pd.DataFrame) -> dict[str, Any]:
    """Per-retired-behavior net expectancy in V0 (must be negative after costs)."""
    if round_trips.empty:
        return {}
    result: dict[str, Any] = {}
    for behavior in (
        "active_pivot_inverse_etf",
        "crypto_spot_churn",
        "ungated_duration",
    ):
        group = round_trips[round_trips["behavior"] == behavior]
        if group.empty:
            result[behavior] = {
                "trade_count": 0,
                "net_expectancy_bps": None,
                "net_pnl_usd_total": 0.0,
                "negative_after_costs": None,
                "note": "no trades in this arm",
            }
            continue
        net = pd.to_numeric(group["net_pnl_usd"], errors="coerce").fillna(0.0)
        bps = pd.to_numeric(group["net_pnl_bps"], errors="coerce").fillna(0.0)
        result[behavior] = {
            "trade_count": int(len(group)),
            "symbols": sorted(set(str(item) for item in group["symbol"])),
            "net_pnl_usd_total": _round(float(net.sum())),
            "net_expectancy_bps": _round(float(bps.mean())),
            "hit_rate": _round(float((net > 0.0).mean())),
            "negative_after_costs": bool(float(bps.mean()) < 0.0),
        }
    return result


def _summarise_variant(
    result: ReplayResult,
    round_trips: pd.DataFrame,
    targets: pd.DataFrame,
    *,
    cost_model: CostModel,
    window: tuple[str, str],
    symbols: Sequence[str],
    seed: int,
    min_trades: int,
    bootstrap_resamples: int,
    bootstrap_block_days: int,
    carry: Mapping[str, Any],
    ai_diagnostics: Mapping[str, Any],
) -> dict[str, Any]:
    metrics = result.metrics or {}
    equity_curve = result.equity_curve
    trade_count = int(len(round_trips))
    bps = (
        pd.to_numeric(round_trips["net_pnl_bps"], errors="coerce").fillna(0.0)
        if not round_trips.empty
        else pd.Series(dtype=float)
    )
    net = (
        pd.to_numeric(round_trips["net_pnl_usd"], errors="coerce").fillna(0.0)
        if not round_trips.empty
        else pd.Series(dtype=float)
    )
    exit_dates = (
        pd.to_datetime(round_trips["exit_time"], utc=True, errors="coerce")
        if not round_trips.empty
        else pd.Series(dtype="datetime64[ns, UTC]")
    )
    bootstrap = block_bootstrap_ci_95(
        bps.to_numpy(dtype=float),
        exit_dates,
        resamples=bootstrap_resamples,
        block_days=bootstrap_block_days,
        seed=seed,
        min_trades=min_trades,
    )
    sufficient = bool(trade_count >= int(min_trades))
    equity_values = (
        pd.to_numeric(equity_curve["equity"], errors="coerce").dropna().to_numpy(dtype=float)
        if equity_curve is not None and not equity_curve.empty
        else np.array([], dtype=float)
    )
    window_returns = non_overlapping_returns(equity_values, window_days=5)
    periods_per_year = max(int(round(252.0 / 5.0)), 1)
    total_net_sharpe = (
        float(sharpe_from_returns(window_returns, periods_per_year=periods_per_year))
        if window_returns.size >= 2
        else 0.0
    )
    gross_exposure = (
        pd.to_numeric(equity_curve["gross_exposure"], errors="coerce").fillna(0.0)
        if equity_curve is not None and not equity_curve.empty
        else pd.Series(dtype=float)
    )
    time_in_market = float((gross_exposure > 1e-9).mean()) if len(gross_exposure) else 0.0
    # Turnover is the TRADING traded notional over average equity. SGOV sweep
    # fills are a treasury rotation, not trading alpha, so they are excluded
    # here and reported separately as carry turnover. The target-weight drift is
    # reported separately: after a no-trade band, a target can drift without a
    # fill, and counting that drift as turnover would overstate what the
    # strategy actually traded.
    average_equity = float(np.mean(equity_values)) if equity_values.size else 0.0
    trading_trades = _trading_blotter(result.trades)
    traded_notional = (
        float(pd.to_numeric(trading_trades["notional"], errors="coerce").abs().sum())
        if trading_trades is not None and not trading_trades.empty
        else 0.0
    )
    carry_traded_notional = (
        float(pd.to_numeric(result.trades["notional"], errors="coerce").abs().sum())
        - traded_notional
        if result.trades is not None and not result.trades.empty
        else 0.0
    )
    turnover = traded_notional / average_equity if average_equity > 0.0 else 0.0
    turnover_per_event = turnover / max(len(targets), 1)
    carry_turnover = (
        carry_traded_notional / average_equity if average_equity > 0.0 else 0.0
    )
    target_weight_turnover, target_weight_turnover_per_event = _turnover(targets)
    all_fill_count = int(
        metrics.get(
            "total_trades",
            len(result.trades) if result.trades is not None else 0,
        )
    )
    fill_count = int(len(trading_trades)) if trading_trades is not None else 0
    carry_fill_count = int(
        (all_fill_count - fill_count) if all_fill_count >= fill_count else 0
    )
    tradable_costs = 0.0
    if trading_trades is not None and not trading_trades.empty:
        for column in ("commission", "spread", "slippage", "venue_fee"):
            if column in trading_trades.columns:
                tradable_costs += float(
                    pd.to_numeric(trading_trades[column], errors="coerce")
                    .fillna(0.0)
                    .sum()
                )
    carry_costs = _safe_float(carry.get("carry_costs_usd"))
    total_pnl = _safe_float(metrics.get("final_equity")) - _safe_float(
        metrics.get("initial_equity")
    )
    carry_pnl = _safe_float(carry.get("carry_pnl_usd"))
    # A variant without replayed SGOV fills has no carry split to reuse: its
    # entire PnL is trading PnL. Only accept the pre-computed split when the
    # carry ledger actually reconciled SGOV fills.
    split_trading_pnl = _safe_float(carry.get("trading_pnl_usd"))
    if int(carry.get("sgov_fill_count", 0) or 0) <= 0 or not math.isfinite(
        split_trading_pnl
    ):
        split_trading_pnl = total_pnl - carry_pnl
    total_cagr = metrics.get("annualized_return")
    observations = int(metrics.get("observations", len(equity_values)))
    cagr_available = bool(observations >= 30)

    # Carry is not alpha (Global Invariant 4). Subtract the replayed SGOV carry
    # PnL path from the marked equity curve before computing the trading Sharpe
    # and CAGR. The total-equity versions are reported alongside so the split is
    # auditable; for variants with no SGOV fills both are identical.
    ex_carry_sharpe = total_net_sharpe
    ex_carry_cagr = total_cagr if cagr_available else None
    ex_carry_observations = int(window_returns.size)
    ex_carry_available = False
    carry_path = carry.get("carry_pnl_path_usd") or ()
    if len(carry_path) == equity_values.size and equity_values.size >= 2:
        ex_carry_equity = equity_values - np.asarray(carry_path, dtype=float)
        if np.isfinite(ex_carry_equity).all() and (ex_carry_equity > 0.0).all():
            ex_carry_returns = non_overlapping_returns(ex_carry_equity, window_days=5)
            ex_carry_observations = int(ex_carry_returns.size)
            ex_carry_sharpe = (
                float(
                    sharpe_from_returns(
                        ex_carry_returns, periods_per_year=periods_per_year
                    )
                )
                if ex_carry_returns.size >= 2
                else 0.0
            )
            ex_carry_metrics = portfolio_metrics(
                pd.Series(ex_carry_equity, dtype=float),
                periods_per_year=252.0,
                initial_equity=metrics.get("initial_equity"),
            )
            ex_carry_cagr = (
                ex_carry_metrics.get("annualized_return")
                if cagr_available
                else None
            )
            ex_carry_available = True

    profit_factor = _profit_factor(net) if not net.empty else None
    trade_metrics = {
        "trade_count": trade_count,
        "fill_count": fill_count,
        "trading_fill_count": fill_count,
        "carry_fill_count": carry_fill_count,
        "total_fill_count": all_fill_count,
        "sgov_trade_count": int(carry.get("sgov_trade_count", 0) or 0),
        "sufficient_evidence": sufficient,
        "evidence_status": "sufficient" if sufficient else "insufficient_evidence",
        "min_trades_for_claim": int(min_trades),
        "net_pnl_usd_total": _round(float(net.sum()) if not net.empty else 0.0),
        "net_expectancy_per_trade": _round(float(net.mean()) if not net.empty else 0.0),
        "net_expectancy_bps": _round(float(bps.mean()) if not bps.empty else 0.0),
        "hit_rate": _round(float((net > 0.0).mean()) if not net.empty else 0.0),
        "profit_factor": _round(profit_factor) if profit_factor is not None else None,
        "profit_factor_note": (
            "undefined_no_losses"
            if profit_factor is None or (isinstance(profit_factor, float) and math.isinf(profit_factor))
            else "defined"
        ),
        "average_win_usd": _round(float(net[net > 0.0].mean()) if (net > 0.0).any() else 0.0),
        "average_loss_usd": _round(float(net[net < 0.0].mean()) if (net < 0.0).any() else 0.0),
        "turnover": _round(turnover),
        "turnover_per_event": _round(turnover_per_event),
        "turnover_definition": "trading fill notional / average_equity (SGOV sweep excluded)",
        "carry_turnover": _round(carry_turnover),
        "carry_turnover_definition": "SGOV sweep fill notional / average_equity",
        "target_weight_turnover": _round(target_weight_turnover),
        "target_weight_turnover_per_event": _round(target_weight_turnover_per_event),
        "time_in_market": _round(time_in_market),
        "max_drawdown": _round(metrics.get("max_drawdown")),
        "max_drawdown_scope": "total_equity_including_carry",
        "net_sharpe": _round(ex_carry_sharpe),
        "net_sharpe_scope": "trading_equity_excluding_sgov_carry",
        "net_sharpe_includes_carry": False,
        "net_sharpe_ex_carry_available": ex_carry_available,
        "net_sharpe_total_including_carry": _round(total_net_sharpe),
        "net_sharpe_window_days": 5,
        "net_sharpe_observations": ex_carry_observations,
        "cagr": _round(ex_carry_cagr)
        if cagr_available and ex_carry_cagr is not None
        else None,
        "cagr_scope": "trading_equity_excluding_sgov_carry",
        "cagr_includes_carry": False,
        "cagr_total_including_carry": _round(total_cagr)
        if cagr_available and total_cagr is not None
        else None,
        "cagr_available": cagr_available,
        "initial_equity": _round(metrics.get("initial_equity")),
        "final_equity": _round(metrics.get("final_equity")),
        "ai_spend_usd": _round(metrics.get("ai_spend_usd")),
        "ai_cost_allocated_usd": _round(ai_diagnostics.get("ai_cost_allocated_usd")),
        "unallocated_ai_spend_usd": _round(ai_diagnostics.get("unallocated_ai_spend_usd")),
        "cost_per_fill": _round(tradable_costs / fill_count) if fill_count else 0.0,
        "total_trading_costs_usd": _round(tradable_costs),
        "total_carry_costs_usd": _round(carry_costs),
        "total_costs_usd": _round(metrics.get("total_costs")),
        "borrow_cost_usd": 0.0,
        "carry_pnl": _round(carry_pnl),
        "carry_pnl_excluded_from_trading_alpha": True,
        "carry": dict(carry),
        "total_pnl_usd": _round(total_pnl),
        "trading_pnl_usd": _round(split_trading_pnl),
        "pnl_reconciliation": "total_pnl_usd == trading_pnl_usd + carry_pnl",
        "equity_curve_includes_carry": True,
        "equity_curve_scope": "total_marked_equity_including_carry",
        "trading_alpha_scope": "FIFO round trips excluding SGOV sweep fills",
        "bootstrap_ci_95": bootstrap,
        "bootstrap_ci_95_low": bootstrap.get("ci_95_low"),
        "bootstrap_ci_95_high": bootstrap.get("ci_95_high"),
        "evidence_valid": bool(metrics.get("evidence_valid", True)),
        "stale_mark_rows": int(metrics.get("stale_mark_rows", 0)),
        "deferred_order_events": int(metrics.get("deferred_order_events", 0)),
        "window": {"start": window[0], "end": window[1]},
        "symbols": list(symbols),
        "seed": int(seed),
        "per_symbol": _per_symbol_metrics(round_trips),
        "round_trip_diagnostics": dict(ai_diagnostics),
    }
    if not sufficient:
        trade_metrics["significance_claim"] = (
            "refused: trade_count below MIN_TRADES_FOR_CLAIM"
        )
    return _json_safe(trade_metrics)


# ---------------------------------------------------------------------------
# Bootstrap inference
# ---------------------------------------------------------------------------


def _date_blocks(dates: np.ndarray, block_days: int) -> list[np.ndarray]:
    """Partition unique dates into NON-OVERLAPPING consecutive blocks."""
    if block_days < 1:
        raise ValueError("block_days must be >= 1.")
    unique = np.unique(np.asarray(dates, dtype="datetime64[D]"))
    if unique.size == 0:
        return []
    count = unique.size // block_days
    return [unique[i * block_days : (i + 1) * block_days] for i in range(count)]


def _insufficient_bootstrap(
    *,
    reason: str,
    resamples: int,
    block_days: int,
    seed: int,
    trade_count: int,
    min_trades: int,
) -> dict[str, Any]:
    return {
        "sufficient_evidence": False,
        "insufficient_evidence": True,
        "reason": reason,
        "low": None,
        "high": None,
        "ci_95_low": None,
        "ci_95_high": None,
        "resamples": int(resamples),
        "block_days": int(block_days),
        "seed": int(seed),
        "trade_count": int(trade_count),
        "min_trades": int(min_trades),
    }


def block_bootstrap_ci_95(
    values: Sequence[float] | np.ndarray | pd.Series,
    dates: Sequence[Any] | pd.Series | None,
    *,
    resamples: int = config.ABLATION_BOOTSTRAP_RESAMPLES,
    block_days: int = config.ABLATION_BOOTSTRAP_BLOCK_DAYS,
    seed: int = DEFAULT_SEED,
    min_trades: int = config.MIN_TRADES_FOR_CLAIM,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Seeded, deterministic block bootstrap CI for mean ``net_expectancy_bps``.

    Dates are partitioned into non-overlapping ``block_days`` blocks, then
    blocks are resampled with replacement. A tiny sample (fewer than
    ``min_trades`` or fewer than one full block) returns an explicit
    ``insufficient_evidence`` record instead of a fake interval.
    """
    if isinstance(resamples, bool) or not isinstance(resamples, int) or resamples < 1:
        raise ValueError("resamples must be a positive integer.")
    if isinstance(block_days, bool) or not isinstance(block_days, int) or block_days < 1:
        raise ValueError("block_days must be a positive integer.")
    if isinstance(min_trades, bool) or not isinstance(min_trades, int) or min_trades < 1:
        raise ValueError("min_trades must be a positive integer.")
    if not 0.0 < float(confidence) < 1.0:
        raise ValueError("confidence must be within (0, 1).")
    values_array = np.asarray(list(values), dtype=float)
    values_array = values_array[np.isfinite(values_array)]
    trade_count = int(values_array.size)
    if trade_count < int(min_trades):
        return _insufficient_bootstrap(
            reason=(
                f"insufficient_evidence: trade_count={trade_count} < "
                f"MIN_TRADES_FOR_CLAIM={int(min_trades)}"
            ),
            resamples=resamples,
            block_days=block_days,
            seed=seed,
            trade_count=trade_count,
            min_trades=min_trades,
        )
    if dates is None:
        date_array = np.arange(trade_count, dtype="datetime64[D]")
    else:
        parsed = pd.to_datetime(pd.Series(list(dates)), utc=True, errors="coerce")
        if parsed.isna().any():
            return _insufficient_bootstrap(
                reason="insufficient_evidence: unparseable trade date",
                resamples=resamples,
                block_days=block_days,
                seed=seed,
                trade_count=trade_count,
                min_trades=min_trades,
            )
        date_array = parsed.dt.date.to_numpy(dtype="datetime64[D]")
    if date_array.size != trade_count:
        raise ValueError("values and dates must have the same length.")
    blocks = _date_blocks(date_array, block_days)
    if not blocks:
        return _insufficient_bootstrap(
            reason=(
                f"insufficient_evidence: fewer than one {block_days}-day block "
                f"(unique_dates={np.unique(date_array).size})"
            ),
            resamples=resamples,
            block_days=block_days,
            seed=seed,
            trade_count=trade_count,
            min_trades=min_trades,
        )

    # Precompute value positions per block; no date scanning inside the loop.
    block_value_indices: list[np.ndarray] = []
    for block in blocks:
        mask = np.isin(date_array, block)
        block_value_indices.append(np.flatnonzero(mask))
    valid_blocks = [indices for indices in block_value_indices if indices.size]
    if not valid_blocks:
        return _insufficient_bootstrap(
            reason="insufficient_evidence: no block contains a trade",
            resamples=resamples,
            block_days=block_days,
            seed=seed,
            trade_count=trade_count,
            min_trades=min_trades,
        )

    rng = np.random.default_rng(int(seed))
    means = np.empty(int(resamples), dtype=float)
    for position in range(int(resamples)):
        chosen = rng.integers(0, len(valid_blocks), size=len(valid_blocks))
        indices = np.concatenate([valid_blocks[index] for index in chosen])
        means[position] = float(values_array[indices].mean())
    low, high = np.percentile(means, [2.5, 97.5])
    return {
        "sufficient_evidence": True,
        "insufficient_evidence": False,
        "method": "non_overlapping_date_block_bootstrap",
        "observed_mean_bps": _round(float(values_array.mean())),
        "low": _round(float(low)),
        "high": _round(float(high)),
        "ci_95_low": _round(float(low)),
        "ci_95_high": _round(float(high)),
        "confidence": float(confidence),
        "resamples": int(resamples),
        "block_days": int(block_days),
        "seed": int(seed),
        "trade_count": trade_count,
        "min_trades": int(min_trades),
        "unique_dates": int(np.unique(date_array).size),
        "blocks": int(len(valid_blocks)),
        "prob_mean_positive": _round(float((means > 0.0).mean())),
    }


def _date_mean_map(values: Sequence[float], dates: Sequence[Any]) -> tuple[dict[np.datetime64, tuple[float, int]], np.ndarray]:
    """Map each date to ``(sum, count)`` for weighted block means."""
    values_array = np.asarray(list(values), dtype=float)
    parsed = pd.to_datetime(pd.Series(list(dates)), utc=True, errors="coerce")
    if parsed.isna().any():
        raise AblationError("paired bootstrap received an unparseable trade date.")
    date_array = parsed.dt.date.to_numpy(dtype="datetime64[D]")
    if date_array.size != values_array.size:
        raise ValueError("values and dates must have the same length.")
    result: dict[np.datetime64, tuple[float, int]] = {}
    for day, value in zip(date_array, values_array):
        if not math.isfinite(float(value)):
            continue
        total, count = result.get(day, (0.0, 0))
        result[day] = (total + float(value), count + 1)
    return result, date_array


def paired_block_bootstrap(
    a_values: Sequence[float],
    a_dates: Sequence[Any],
    b_values: Sequence[float],
    b_dates: Sequence[Any],
    *,
    resamples: int = config.ABLATION_BOOTSTRAP_RESAMPLES,
    block_days: int = config.ABLATION_BOOTSTRAP_BLOCK_DAYS,
    seed: int = DEFAULT_SEED,
    min_trades: int = config.MIN_TRADES_FOR_CLAIM,
) -> dict[str, Any]:
    """Paired comparison on the SAME resampled date blocks.

    ``paired_delta_bps = mean(a_values) - mean(b_values)`` (trade-weighted, the
    same definition as each variant's ``net_expectancy_bps``). Each bootstrap
    sample resamples one set of non-overlapping date blocks and re-computes
    BOTH variant means over that same set, so the interval is a paired interval
    rather than two independent intervals compared by eye.
    """
    if isinstance(resamples, bool) or not isinstance(resamples, int) or resamples < 1:
        raise ValueError("resamples must be a positive integer.")
    if isinstance(block_days, bool) or not isinstance(block_days, int) or block_days < 1:
        raise ValueError("block_days must be a positive integer.")
    if isinstance(min_trades, bool) or not isinstance(min_trades, int) or min_trades < 1:
        raise ValueError("min_trades must be a positive integer.")
    a = np.asarray(list(a_values), dtype=float)
    b = np.asarray(list(b_values), dtype=float)
    a = a[np.isfinite(a)]
    b = b[np.isfinite(b)]
    a_count, b_count = int(a.size), int(b.size)
    insufficient = (
        a_count < int(min_trades)
        or b_count < int(min_trades)
        or a_count == 0
        or b_count == 0
    )
    if insufficient:
        return {
            "available": True,
            "sufficient_evidence": False,
            "insufficient_evidence": True,
            "reason": (
                f"insufficient_evidence: trade counts A={a_count}, B={b_count} "
                f"below MIN_TRADES_FOR_CLAIM={int(min_trades)}"
            ),
            "paired_delta_bps": _round(float(a.mean() - b.mean()) if a_count and b_count else 0.0),
            "ci_95_low": None,
            "ci_95_high": None,
            "p_value_or_prob_positive": None,
            "prob_positive": None,
            "significant": False,
            "a_trade_count": a_count,
            "b_trade_count": b_count,
            "resamples": int(resamples),
            "block_days": int(block_days),
            "seed": int(seed),
            "same_resampled_blocks": True,
        }

    a_by_date, a_dates_array = _date_mean_map(a, a_dates)
    b_by_date, b_dates_array = _date_mean_map(b, b_dates)
    observed_delta = float(a.mean() - b.mean())

    # Pair on the UNION of trade dates. A block only participates when BOTH
    # variants traded somewhere inside it, but dates unique to one variant are
    # still eligible (excluding them would change the estimand: the observed
    # delta is computed over every trade, so the bootstrap must be too).
    a_unique = np.unique(a_dates_array)
    b_unique = np.unique(b_dates_array)
    pair_dates = np.unique(np.concatenate([a_unique, b_unique]))
    common_dates = np.intersect1d(a_unique, b_unique)
    blocks = _date_blocks(pair_dates, block_days)
    if not blocks:
        return {
            "available": True,
            "sufficient_evidence": False,
            "insufficient_evidence": True,
            "reason": (
                f"insufficient_evidence: fewer than one {block_days}-day paired "
                f"block (common_dates={common_dates.size})"
            ),
            "paired_delta_bps": _round(observed_delta),
            "ci_95_low": None,
            "ci_95_high": None,
            "p_value_or_prob_positive": None,
            "prob_positive": None,
            "significant": False,
            "a_trade_count": a_count,
            "b_trade_count": b_count,
            "common_dates": int(common_dates.size),
            "paired_dates": int(pair_dates.size),
            "resamples": int(resamples),
            "block_days": int(block_days),
            "seed": int(seed),
            "same_resampled_blocks": True,
        }

    # Per-block sufficient statistics for both variants; the SAME sampled block
    # index is applied to A and B inside each resample.
    block_stats: list[tuple[float, int, float, int]] = []
    for block in blocks:
        a_sum = a_n = b_sum = b_n = 0.0
        a_n_int = b_n_int = 0
        for day in block:
            a_item = a_by_date.get(day)
            if a_item is not None:
                a_sum += a_item[0]
                a_n_int += a_item[1]
            b_item = b_by_date.get(day)
            if b_item is not None:
                b_sum += b_item[0]
                b_n_int += b_item[1]
        if a_n_int > 0 and b_n_int > 0:
            block_stats.append((a_sum, a_n_int, b_sum, b_n_int))
    if not block_stats:
        return {
            "available": True,
            "sufficient_evidence": False,
            "insufficient_evidence": True,
            "reason": "insufficient_evidence: no paired block contains both variants",
            "paired_delta_bps": _round(observed_delta),
            "ci_95_low": None,
            "ci_95_high": None,
            "p_value_or_prob_positive": None,
            "prob_positive": None,
            "significant": False,
            "a_trade_count": a_count,
            "b_trade_count": b_count,
            "common_dates": int(common_dates.size),
            "paired_dates": int(pair_dates.size),
            "resamples": int(resamples),
            "block_days": int(block_days),
            "seed": int(seed),
            "same_resampled_blocks": True,
        }

    rng = np.random.default_rng(int(seed))
    deltas = np.empty(int(resamples), dtype=float)
    for position in range(int(resamples)):
        chosen = rng.integers(0, len(block_stats), size=len(block_stats))
        total_a = total_b = 0.0
        count_a = count_b = 0
        for index in chosen:
            a_sum, a_n, b_sum, b_n = block_stats[int(index)]
            total_a += a_sum
            count_a += a_n
            total_b += b_sum
            count_b += b_n
        if count_a == 0 or count_b == 0:
            deltas[position] = np.nan
            continue
        deltas[position] = total_a / count_a - total_b / count_b
    deltas = deltas[np.isfinite(deltas)]
    if deltas.size < max(100, int(0.9 * resamples)):
        return {
            "available": True,
            "sufficient_evidence": False,
            "insufficient_evidence": True,
            "reason": "insufficient_evidence: too few valid paired bootstrap samples",
            "paired_delta_bps": _round(observed_delta),
            "ci_95_low": None,
            "ci_95_high": None,
            "p_value_or_prob_positive": None,
            "prob_positive": None,
            "significant": False,
            "a_trade_count": a_count,
            "b_trade_count": b_count,
            "common_dates": int(common_dates.size),
            "paired_dates": int(pair_dates.size),
            "resamples": int(resamples),
            "block_days": int(block_days),
            "seed": int(seed),
            "same_resampled_blocks": True,
        }

    low, high = np.percentile(deltas, [2.5, 97.5])
    prob_positive = float((deltas > 0.0).mean())
    significant = bool(
        observed_delta > 0.0
        and float(low) > 0.0
        and prob_positive >= 0.975
        and a_count >= int(min_trades)
        and b_count >= int(min_trades)
    )
    return {
        "available": True,
        "sufficient_evidence": True,
        "insufficient_evidence": False,
        "method": "paired_non_overlapping_date_block_bootstrap",
        "paired_delta_bps": _round(observed_delta),
        "ci_95_low": _round(float(low)),
        "ci_95_high": _round(float(high)),
        "p_value_or_prob_positive": _round(prob_positive),
        "prob_positive": _round(prob_positive),
        "significant": significant,
        "a_trade_count": a_count,
        "b_trade_count": b_count,
        "common_dates": int(common_dates.size),
        "paired_dates": int(pair_dates.size),
        "blocks": int(len(block_stats)),
        "resamples": int(resamples),
        "block_days": int(block_days),
        "seed": int(seed),
        "same_resampled_blocks": True,
        "confidence": 0.95,
    }


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------


def build_default_cost_model() -> CostModel:
    """Single shared CostModel for every ablation variant (SPEC-W2-07 I3)."""
    return CostModel(
        spread_bps=config.DEFAULT_SPREAD_BPS,
        commission_bps=config.EQUITY_COMMISSION_BPS,
        slippage_bps=config.SLIPPAGE_MIN_BPS,
        venue_fee_bps=config.DEFAULT_VENUE_FEE_BPS,
        ai_cost_per_decision_usd=config.AI_COST_PER_DECISION_USD,
        per_symbol_commission_bps={
            symbol: config.CRYPTO_COMMISSION_BPS for symbol in CRYPTO_SYMBOLS
        },
    )


def git_commit_info(repo_root: str | Path = PROJECT_ROOT) -> dict[str, Any]:
    """Current commit + dirty flag, read-only. Never raises out of the harness."""
    root = Path(repo_root)
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        status = subprocess.run(
            # ``--untracked-files=normal`` is explicit: an untracked source file
            # makes the tree dirty, and the deploy gate refuses a report whose
            # ``git_dirty`` is not exactly False (SPEC-W2-09 I5).
            ["git", "status", "--porcelain", "--untracked-files=normal"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {"git_commit": "unknown", "git_dirty": None, "git_available": False}
    sha = commit.stdout.strip() if commit.returncode == 0 else "unknown"
    dirty = bool(status.stdout.strip()) if status.returncode == 0 else None
    return {
        "git_commit": sha or "unknown",
        "git_dirty": dirty,
        "git_available": sha not in ("", "unknown"),
    }


def wave3_5_artifact_status(repo_root: str | Path = PROJECT_ROOT) -> dict[str, Any]:
    """Check for the Wave 3-5 deliverables that V3 would depend on.

    Presence is necessary but NOT sufficient: there is no V3 signal-stack
    runner in Wave 2, so V3 remains ``unavailable`` even if these files exist.
    """
    root = Path(repo_root)
    artifact_root = root / "artifacts" if (root / "artifacts").is_dir() else root
    waves: dict[str, Any] = {}
    missing: list[str] = []
    for wave, relative_paths in _WAVE_ARTIFACTS.items():
        paths = []
        present = []
        for relative in relative_paths:
            candidate = root / relative
            if not candidate.exists():
                candidate = artifact_root / Path(relative).relative_to("artifacts")
            paths.append(str(candidate))
            if candidate.is_file():
                present.append(str(candidate))
            else:
                missing.append(relative)
        waves[wave] = {
            "required": list(relative_paths),
            "present": present,
            "all_present": len(present) == len(relative_paths),
        }
    all_present = all(waves[wave]["all_present"] for wave in waves)
    return {
        "artifacts_present": bool(all_present),
        "waves": waves,
        "missing": missing,
        "artifact_root": str(artifact_root),
    }


def _v3_report(repo_root: Path) -> dict[str, Any]:
    artifacts = wave3_5_artifact_status(repo_root)
    if artifacts["artifacts_present"]:
        reason = (
            "V3 unavailable: Wave 3-5 artifacts are present, but the V3 "
            "signal-stack runner is not implemented in Wave 2; refusing to "
            "fabricate a V3 comparison."
        )
    else:
        reason = (
            "V3 unavailable in Wave 2: required Wave 3-5 artifacts are missing ("
            + ", ".join(artifacts["missing"])
            + "). No V3 metrics are claimed."
        )
    return {
        **VARIANTS["V3"].report(),
        "status": "unavailable",
        "reason": reason,
        "metrics": None,
        "artifacts": artifacts,
    }


def _what_remains_unproven(repo_root: Path) -> list[str]:
    artifacts = wave3_5_artifact_status(repo_root)
    if artifacts["artifacts_present"]:
        v3_text = (
            "V3 unavailable until a Wave 3-5 signal-stack runner exists; artifact "
            "presence alone does not authorize a fabricated V3 comparison."
        )
    else:
        v3_text = (
            "V3 unavailable until Waves 3-5 exist (missing artifacts: "
            + ", ".join(artifacts["missing"])
            + ")."
        )
    return [
        v3_text,
        "V3 (Dual-Horizon + Intel + System 1 + SGOV) is not claimed in this Wave 2 "
        "report; V3 remains unavailable until Waves 3-5 exist.",
        "forward paper trading window (>=100 fills over 6-8 weeks) not yet completed.",
        "The ablation panel is a deterministic synthetic fixture, not live venue data; "
        "no execution-quality claim beyond the shared CostModel is made.",
        "V2 limit orders are modelled conservatively: the full CostModel spread and "
        "slippage are charged and no passive price improvement is credited.",
        "SGOV carry is reported on a separate ledger line and excluded from trading "
        "expectancy, Sharpe, and every paired comparison (carry != alpha).",
        "Survivorship: the fixture includes a deliberately delisted symbol and reports "
        "missing symbols, but a real-universe survivorship-free panel is not measured.",
        "AI spend is charged once per decision; the synthetic fixture makes no LLM calls, "
        "so its measured AI spend is zero. A live-LLM cost delta remains unmeasured.",
    ]


def _paired_entry(
    label: str,
    a: VariantResult | None,
    b: VariantResult | None,
    *,
    seed: int,
    resamples: int,
    block_days: int,
    min_trades: int,
) -> dict[str, Any]:
    if a is None or b is None:
        return {
            "available": False,
            "reason": f"{label} unavailable: one or both variants were not run",
            "paired_delta_bps": None,
            "ci_95_low": None,
            "ci_95_high": None,
            "p_value_or_prob_positive": None,
            "significant": False,
        }
    a_rt, b_rt = a.round_trips, b.round_trips
    if a_rt.empty or b_rt.empty:
        return {
            "available": False,
            "reason": f"{label} unavailable: a variant has no trades",
            "paired_delta_bps": None,
            "ci_95_low": None,
            "ci_95_high": None,
            "p_value_or_prob_positive": None,
            "significant": False,
        }
    comparison = paired_block_bootstrap(
        pd.to_numeric(a_rt["net_pnl_bps"], errors="coerce").fillna(0.0).to_numpy(dtype=float),
        pd.to_datetime(a_rt["exit_time"], utc=True, errors="coerce"),
        pd.to_numeric(b_rt["net_pnl_bps"], errors="coerce").fillna(0.0).to_numpy(dtype=float),
        pd.to_datetime(b_rt["exit_time"], utc=True, errors="coerce"),
        resamples=resamples,
        block_days=block_days,
        seed=seed,
        min_trades=min_trades,
    )
    comparison["label"] = label
    comparison["a_variant"] = a.spec.variant_id
    comparison["b_variant"] = b.spec.variant_id
    return comparison


def run_variant(
    variant: VariantSpec | str,
    fixture: Fixture,
    targets: pd.DataFrame,
    *,
    cost_model: CostModel,
    window: Sequence[str] | None = None,
    seed: int = DEFAULT_SEED,
    initial_cash: float = 100_000.0,
    min_trades: int = config.MIN_TRADES_FOR_CLAIM,
    bootstrap_resamples: int = config.ABLATION_BOOTSTRAP_RESAMPLES,
    bootstrap_block_days: int = config.ABLATION_BOOTSTRAP_BLOCK_DAYS,
    symbol_rules: Mapping[str, SymbolRules] | None = None,
) -> VariantResult:
    """Replay one variant through :func:`replay_portfolio` and derive metrics."""
    spec = VARIANTS[variant] if isinstance(variant, str) else variant
    if spec.variant_id == "V3":
        raise AblationError("V3 is unavailable in Wave 2; no replay is fabricated.")
    if not isinstance(cost_model, CostModel):
        raise TypeError("cost_model must be a CostModel.")
    if not isinstance(fixture, Fixture):
        raise TypeError("fixture must be a Fixture.")
    if targets is None or not isinstance(targets, pd.DataFrame) or targets.empty:
        raise AblationError(f"{spec.variant_id} needs a non-empty target schedule.")
    win = parse_window(window) if window is not None else fixture.window

    # Whole shares for equities/ETFs and the venue's 0.0001 crypto lot avoid
    # 1e-10-share floating-point residue lots. Those residues are an artifact of
    # absolute-weight rebalancing, not an economic trade, and they would dominate
    # a mean of per-trade bps ratios (a $0.0004 "trade" is always ~-10000 bps).
    rules = dict(symbol_rules or {})
    if not rules:
        rules = {symbol: SymbolRules(fractional=False) for symbol in fixture.symbols}
        for symbol in CRYPTO_SYMBOLS:
            if symbol in rules:
                rules[symbol] = SymbolRules(lot_size=0.0001)

    replay = replay_portfolio(
        fixture.bars,
        targets,
        initial_cash=initial_cash,
        cost_model=cost_model,
        periods_per_year=252.0,
        max_gross_exposure=0.95,
        symbol_rules=rules,
    )
    frame = replay.equity_curve
    if frame is not None and not frame.empty:
        final_timestamp = pd.Timestamp(frame.iloc[-1]["timestamp"])
        last_marks: dict[str, float] = {}
        for symbol, bars in fixture.bars.items():
            closes = pd.to_numeric(bars["close"], errors="coerce").dropna()
            # Never mark a position at a close that occurred AFTER the replay
            # window: that would leak future prices into the final liquidation.
            closes = closes.loc[:final_timestamp]
            if not closes.empty:
                last_marks[symbol] = float(closes.iloc[-1])
    else:
        last_marks = {}
        final_timestamp = None

    trading_blotter = _trading_blotter(replay.trades)
    round_trips, ai_diagnostics = _build_round_trips(
        trading_blotter,
        spec=spec,
        cost_model=cost_model,
        final_closes=last_marks,
        final_timestamp=final_timestamp,
        ai_spend_usd=float(replay.metrics.get("ai_spend_usd", 0.0)),
    )
    carry = _carry_for_variant(spec, fixture, replay, cost_model)
    metrics = _summarise_variant(
        replay,
        round_trips,
        targets,
        cost_model=cost_model,
        window=win,
        symbols=fixture.symbols,
        seed=seed,
        min_trades=min_trades,
        bootstrap_resamples=bootstrap_resamples,
        bootstrap_block_days=bootstrap_block_days,
        carry=carry,
        ai_diagnostics=ai_diagnostics,
    )
    metrics["retired_behavior_attribution"] = (
        _retired_behavior_attribution(round_trips) if spec.variant_id == "V0" else {}
    )
    return VariantResult(
        spec=spec,
        replay=replay,
        targets=targets,
        round_trips=round_trips,
        metrics=metrics,
        cost_model=cost_model,
        window=win,
        symbols=fixture.symbols,
        carry=carry,
    )


def _assert_identical_windows(results: Mapping[str, VariantResult]) -> None:
    windows = {result.window for result in results.values()}
    if len(windows) > 1:
        raise AblationInvariantError(
            "SPEC-W2-08 I1 violated: variants used different data windows: "
            + repr(sorted(windows))
        )


def _assert_identical_symbols(results: Mapping[str, VariantResult]) -> None:
    symbol_sets = {tuple(result.symbols) for result in results.values()}
    if len(symbol_sets) > 1:
        raise AblationInvariantError(
            "SPEC-W2-08 I1 violated: variants used different symbol sets: "
            + repr(sorted(symbol_sets))
        )


def _assert_shared_cost_model(
    results: Mapping[str, VariantResult],
    cost_model: CostModel,
) -> None:
    for result in results.values():
        if result.cost_model is not cost_model:
            raise AblationInvariantError(
                f"SPEC-W2-07 I3 violated: {result.spec.variant_id} used a "
                "different CostModel instance; all variants must share one "
                "instance so costs cannot be tuned per variant."
            )
        if result.replay.diagnostics.get("cost_inputs") != cost_model.cost_inputs():
            raise AblationInvariantError(
                f"SPEC-W2-07 I3 violated: {result.spec.variant_id} recorded "
                "different cost inputs."
            )


def run_ablation(
    *,
    variants: Sequence[str] | str = ("V0", "V1", "V2"),
    window: str | Sequence[str] | None = None,
    symbols: Iterable[str] | None = None,
    seed: int = DEFAULT_SEED,
    repo_root: str | Path = PROJECT_ROOT,
    fixture: Fixture | None = None,
    cost_model: CostModel | None = None,
    initial_cash: float = 100_000.0,
    min_trades: int = config.MIN_TRADES_FOR_CLAIM,
    bootstrap_resamples: int = config.ABLATION_BOOTSTRAP_RESAMPLES,
    bootstrap_block_days: int = config.ABLATION_BOOTSTRAP_BLOCK_DAYS,
    git_commit: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run the requested arms and return the complete SPEC-W2-08 report dict.

    V0/V1/V2 are active; V3 is always recorded as ``unavailable``. The report
    is returned, not written; call :func:`write_report` (or the CLI) to persist
    it under ``artifacts/ablation``.
    """
    if isinstance(variants, str):
        requested = [part.strip().upper() for part in variants.split(",") if part.strip()]
    else:
        requested = [str(part).strip().upper() for part in variants]
    unknown = sorted(set(requested) - set(VARIANT_IDS))
    if unknown:
        raise AblationError(f"unknown variant(s): {unknown}; expected {VARIANT_IDS}.")
    if not requested:
        raise AblationError("at least one variant is required.")
    if isinstance(min_trades, bool) or not isinstance(min_trades, int) or min_trades < 1:
        raise AblationError("min_trades must be a positive integer.")
    if (
        isinstance(bootstrap_resamples, bool)
        or not isinstance(bootstrap_resamples, int)
        or bootstrap_resamples < 1
    ):
        raise AblationError("bootstrap_resamples must be a positive integer.")
    if (
        isinstance(bootstrap_block_days, bool)
        or not isinstance(bootstrap_block_days, int)
        or bootstrap_block_days < 1
    ):
        raise AblationError("bootstrap_block_days must be a positive integer.")

    root = Path(repo_root).resolve()
    parsed_window = parse_window(window)
    panel = fixture or build_fixture(window=parsed_window, symbols=symbols, seed=seed)
    if panel.window != parsed_window:
        raise AblationInvariantError(
            f"fixture window {panel.window} != requested window {parsed_window}."
        )
    model = cost_model or build_default_cost_model()
    if not isinstance(model, CostModel):
        raise TypeError("cost_model must be a CostModel instance.")

    active_results: dict[str, VariantResult] = {}
    ledgers: dict[str, AblationInvocationLedger] = {}
    for variant_id in VARIANT_IDS:
        if variant_id == "V3":
            continue
        if variant_id not in requested:
            continue
        spec = VARIANTS[variant_id]
        ledger = AblationInvocationLedger(variant_id=variant_id)
        ledgers[variant_id] = ledger
        targets = build_variant_targets(
            spec,
            panel,
            cost_model=model,
            seed=seed,
            initial_cash=initial_cash,
            ledger=ledger,
        )
        active_results[variant_id] = run_variant(
            spec,
            panel,
            targets,
            cost_model=model,
            window=parsed_window,
            seed=seed,
            initial_cash=initial_cash,
            min_trades=min_trades,
            bootstrap_resamples=bootstrap_resamples,
            bootstrap_block_days=bootstrap_block_days,
        )

    if not active_results and requested != ["V3"]:
        raise AblationError("no active variant was run.")
    _assert_identical_windows(active_results)
    _assert_identical_symbols(active_results)
    _assert_shared_cost_model(active_results, model)

    paired: dict[str, Any] = {
        "V1_vs_V0": _paired_entry(
            "V1_vs_V0",
            active_results.get("V1"),
            active_results.get("V0"),
            seed=seed,
            resamples=bootstrap_resamples,
            block_days=bootstrap_block_days,
            min_trades=min_trades,
        ),
        "V2_vs_V1": _paired_entry(
            "V2_vs_V1",
            active_results.get("V2"),
            active_results.get("V1"),
            seed=seed,
            resamples=bootstrap_resamples,
            block_days=bootstrap_block_days,
            min_trades=min_trades,
        ),
        "V3_vs_V2": {
            "available": False,
            "reason": (
                "V3 is unavailable in Wave 2; no V3-vs-V2 paired comparison is "
                "claimed (SPEC-W2-08 I3)."
            ),
            "paired_delta_bps": None,
            "ci_95_low": None,
            "ci_95_high": None,
            "p_value_or_prob_positive": None,
            "significant": False,
            "same_resampled_blocks": True,
        },
    }

    variants_report: dict[str, Any] = {}
    production_provenance: dict[str, Any] = {}
    for variant_id in VARIANT_IDS:
        if variant_id == "V3":
            variants_report[variant_id] = _v3_report(root)
        elif variant_id in active_results:
            variants_report[variant_id] = active_results[variant_id].report()
            ledger = ledgers.get(variant_id)
            if ledger is not None:
                invocations = ledger.report()
                variants_report[variant_id]["production_invocations"] = invocations
                production_provenance[variant_id] = invocations
        else:
            variants_report[variant_id] = {
                **VARIANTS[variant_id].report(),
                "status": "not_run",
                "reason": "variant was not requested in --variants",
                "metrics": None,
            }

    window_consistent = len({result.window for result in active_results.values()}) == 1
    symbols_consistent = len({tuple(result.symbols) for result in active_results.values()}) == 1
    cost_model_shared = all(
        result.cost_model is model for result in active_results.values()
    )
    active_evidence_valid = all(
        bool(result.metrics.get("evidence_valid", False))
        for result in active_results.values()
    )
    evidence_valid = bool(
        model.evidence_valid
        and active_evidence_valid
        and window_consistent
        and symbols_consistent
        and cost_model_shared
    )
    sufficient = bool(
        all(
            bool(result.metrics.get("sufficient_evidence", False))
            for result in active_results.values()
        )
        and all(
            bool(paired[key].get("available"))
            and bool(paired[key].get("sufficient_evidence", False))
            for key in ("V1_vs_V0", "V2_vs_V1")
        )
    )

    commit_info = git_commit_info(root)
    commit = git_commit if git_commit is not None else commit_info["git_commit"]
    generated_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    window_days = len(
        pd.bdate_range(
            start=parsed_window[0], end=parsed_window[1], tz="UTC"
        )
    )
    report: dict[str, Any] = {
        "schema_version": 1,
        "spec": "SPEC-W2-08",
        "covers": "FBOT-07 (paired ablation gate)",
        "generated_at": generated_at.isoformat(),
        "run_id": generated_at.strftime("%Y%m%d-%H%M%S"),
        "git_commit": commit,
        "git_dirty": commit_info.get("git_dirty"),
        "git_available": commit_info.get("git_available"),
        "data_window": {
            "start": parsed_window[0],
            "end": parsed_window[1],
            "arg": f"{parsed_window[0]}:{parsed_window[1]}",
            "trading_days": int(window_days),
            "bar_frequency": "1D session labels",
            "label_horizon_days": BOOTSTRAP_WINDOW_DAYS,
            "execution": "next open strictly after decision; never same bar",
        },
        "symbols": list(panel.symbols),
        "requested_symbols": list(panel.requested_symbols),
        "missing_symbols": list(panel.missing_symbols),
        "delisted_symbols": [dict(item) for item in panel.delisted_symbols],
        "survivorship": {
            "requested_symbols": list(panel.requested_symbols),
            "symbols_with_bars": list(panel.symbols),
            "missing_symbols": list(panel.missing_symbols),
            "delisted_symbols": [dict(item) for item in panel.delisted_symbols],
            "silently_dropped": False,
            "note": (
                "Missing symbols are reported by name, never dropped silently. "
                "The deterministic fixture also contains a deliberately delisted "
                "symbol (SIVB) whose bars stop mid-window."
            ),
        },
        "cost_inputs": model.cost_inputs(),
        "cost_model_shared_instance": cost_model_shared,
        "cost_model_shared_across_variants": cost_model_shared,
        "rate_guard_thresholds": rate_guard_thresholds_dict(),
        "seed": int(seed),
        "bootstrap": {
            "method": "non_overlapping_date_block_bootstrap",
            "resamples": int(bootstrap_resamples),
            "block_days": int(bootstrap_block_days),
            "confidence": 0.95,
            "seed": int(seed),
            "paired_uses_same_blocks": True,
        },
        "min_trades_for_claim": int(min_trades),
        "window_consistent": window_consistent,
        "symbols_consistent": symbols_consistent,
        "legacy_signal_parameters": LEGACY_SIGNAL_PARAMETERS.report(),
        "variant_bleed_switches": {
            variant_id: switches.report()
            for variant_id, switches in VARIANT_BLEED_SWITCHES.items()
        },
        "production_provenance": production_provenance,
        "paired_invariants": {
            "v1_ge_v0": bool(
                "V0" in active_results
                and "V1" in active_results
                and active_results["V1"].metrics.get("net_expectancy_bps", -math.inf)
                >= active_results["V0"].metrics.get("net_expectancy_bps", math.inf)
            ),
            "v2_ge_v1": bool(
                "V1" in active_results
                and "V2" in active_results
                and active_results["V2"].metrics.get("net_expectancy_bps", -math.inf)
                >= active_results["V1"].metrics.get("net_expectancy_bps", math.inf)
            ),
            "v1_vs_v0_ci_low_non_negative": bool(
                isinstance(paired["V1_vs_V0"].get("ci_95_low"), (int, float))
                and paired["V1_vs_V0"]["ci_95_low"] >= 0.0
            ),
            "v2_vs_v1_ci_low_non_negative": bool(
                isinstance(paired["V2_vs_V1"].get("ci_95_low"), (int, float))
                and paired["V2_vs_V1"]["ci_95_low"] >= 0.0
            ),
        },
        "evidence_valid": evidence_valid,
        "sufficient_evidence": sufficient,
        "fixture": panel.report(),
        "variants": variants_report,
        "paired_comparisons": paired,
        "retired_behavior_attribution": (
            active_results["V0"].metrics.get("retired_behavior_attribution", {})
            if "V0" in active_results
            else {}
        ),
        "what_remains_unproven": _what_remains_unproven(root),
        "methodology": {
            "execution_engine": "src.replay.replay_portfolio (causal next-open)",
            "v0_v1_signal_generator": (
                "ONE shared generator (build_legacy_targets) over ONE parameter set; "
                "the arms differ only by active_pivot/crypto_spot/rate_guard"
            ),
            "v2_decision_stack": (
                "InterdayStrategist + rate guard + tactical signal + net-edge hurdle "
                "+ SGOV sweep plan over a real PointInTimeFeatureStore"
            ),
            "v2_expected_returns": (
                "InterdayStrategist with model_registry=None: the documented "
                "deterministic-momentum path for an offline run (no Wave 2 model "
                "artifact is fabricated); the source is recorded per call"
            ),
            "variant_windows": "identical across every arm (checked before report)",
            "variant_symbols": "identical across every arm (checked before report)",
            "costs": "one shared CostModel instance; per-symbol crypto commission",
            "ai_costs": "charged once per decision, allocated across its fills",
            "net_expectancy": "trade-weighted mean of FIFO round-trip net PnL",
            "net_expectancy_bps": "mean(net_pnl / entry_notional) * 1e4",
            "carry": (
                "SGOV sweep plans are applied to V2 targets, executed by the "
                "replay, and reconciled from the actual SGOV fills (FIFO + final "
                "mark) with carry excluded from trading expectancy/turnover"
            ),
            "sweep_execution": (
                "plan_sweep is evaluated for the NEXT replayed open (the "
                "decision bar's close is a decision stamp, not an execution "
                "session); the resulting SGOV target change is executed by "
                "replay_portfolio at that open"
            ),
            "equity_curve_metrics": (
                "net_sharpe/cagr use the total marked equity curve, which "
                "includes carry; trading PnL and carry PnL are reported separately"
            ),
            "net_sharpe": (
                "non-overlapping 5-day returns of the marked equity curve with "
                "the SGOV carry PnL path subtracted (ex-carry); the total-equity "
                "Sharpe is reported as net_sharpe_total_including_carry"
            ),
            "drawdown": "max peak-to-trough of the marked equity curve",
            "bootstrap": "seeded non-overlapping 5-day date blocks",
            "limit_orders": "V2 entries are conservative: full CostModel still charged",
            "rate_guard": "forced ON for V1/V2 as the variant definition; thresholds recorded",
            "survivorship": "missing/delisted symbols reported by name",
        },
        "warnings": (
            [
                "fixture is synthetic; no live venue/LLM data was used",
            ]
            + (
                [
                    "external bar panel has no macro fixture; rate guard fails closed"
                ]
                if panel.source != "deterministic_offline_fixture"
                else []
            )
        ),
    }
    return _json_safe(report)


def _fmt(value: Any, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not math.isfinite(number):
        return "n/a"
    return f"{number:,.{digits}f}"


def render_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise, auditable Markdown companion to ``report.json``."""
    variants = report.get("variants", {})
    paired = report.get("paired_comparisons", {})
    lines: list[str] = [
        "# FBOT-07 Four-Way Paired Ablation — Wave 2",
        "",
        f"- Generated: `{report.get('generated_at')}`",
        f"- Run ID: `{report.get('run_id')}`",
        f"- Git commit: `{report.get('git_commit')}` (dirty={report.get('git_dirty')})",
        f"- Data window: `{report.get('data_window', {}).get('start')}` → "
        f"`{report.get('data_window', {}).get('end')}` "
        f"({report.get('data_window', {}).get('trading_days')} sessions)",
        f"- Seed: `{report.get('seed')}`; bootstrap: "
        f"{report.get('bootstrap', {}).get('resamples')} resamples, "
        f"{report.get('bootstrap', {}).get('block_days')}-day non-overlapping blocks",
        f"- Evidence valid: **{report.get('evidence_valid')}**; "
        f"sufficient evidence: **{report.get('sufficient_evidence')}**",
        f"- Symbols ({len(report.get('symbols', []))}): "
        + ", ".join(f"`{item}`" for item in report.get("symbols", [])),
        "",
        "## Variants",
        "",
        "| Variant | Status | Trades | Net expectancy (bps) | CI95 low | CI95 high | Hit rate | Profit factor | Max DD | Net Sharpe | CAGR | AI spend | Cost/fill | Carry (excluded) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for variant_id in VARIANT_IDS:
        entry = variants.get(variant_id, {})
        status = entry.get("status", "unknown")
        metrics = entry.get("metrics") or {}
        bootstrap = metrics.get("bootstrap_ci_95") or {}
        lines.append(
            "| {vid} | {status} | {trades} | {expectancy} | {lo} | {hi} | {hit} | {pf} | {dd} | {sharpe} | {cagr} | {ai} | {cpf} | {carry} |".format(
                vid=variant_id,
                status=status,
                trades=metrics.get("trade_count", "n/a"),
                expectancy=_fmt(metrics.get("net_expectancy_bps"), 2),
                lo=_fmt(bootstrap.get("ci_95_low"), 2),
                hi=_fmt(bootstrap.get("ci_95_high"), 2),
                hit=_fmt(metrics.get("hit_rate"), 4),
                pf=_fmt(metrics.get("profit_factor"), 3),
                dd=_fmt(metrics.get("max_drawdown"), 4),
                sharpe=_fmt(metrics.get("net_sharpe"), 3),
                cagr=_fmt(metrics.get("cagr"), 4),
                ai=_fmt(metrics.get("ai_spend_usd"), 2),
                cpf=_fmt(metrics.get("cost_per_fill"), 4),
                carry=_fmt(metrics.get("carry_pnl"), 2),
            )
        )
    lines += [
        "",
        "`Net Sharpe`/`CAGR` in the variants table are **ex-carry**: the replayed",
        "SGOV carry PnL path is subtracted from the marked equity curve. The",
        "total-equity values are `net_sharpe_total_including_carry` /",
        "`cagr_total_including_carry` in `report.json`.",
        "",
        "V3 is explicitly **unavailable**: "
        + str(variants.get("V3", {}).get("reason", "no Wave 3-5 signal stack")),
        "",
        "## Carry ledger (SGOV sweep, excluded from trading alpha)",
        "",
        "| Variant | SGOV fills | SGOV round trips | Carry PnL | Realized | Unrealized mark | Carry costs | Avg SGOV notional | Trading PnL | Total PnL | Reconcile gap |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for variant_id in VARIANT_IDS:
        entry = variants.get(variant_id, {})
        metrics = entry.get("metrics") or {}
        carry = metrics.get("carry") or {}
        if not metrics:
            continue
        lines.append(
            "| {vid} | {fills} | {trips} | {carry} | {realized} | {mark} | {costs} | {avg} | {trading} | {total} | {gap} |".format(
                vid=variant_id,
                fills=carry.get("sgov_fill_count", 0),
                trips=carry.get("sgov_trade_count", 0),
                carry=_fmt(metrics.get("carry_pnl"), 2),
                realized=_fmt(carry.get("realized_carry_usd"), 2),
                mark=_fmt(carry.get("unrealized_mark_usd"), 2),
                costs=_fmt(carry.get("carry_costs_usd"), 2),
                avg=_fmt(carry.get("average_sweep_notional_usd"), 2),
                trading=_fmt(metrics.get("trading_pnl_usd"), 2),
                total=_fmt(metrics.get("total_pnl_usd"), 2),
                gap=_fmt(carry.get("reconciliation_gap_usd"), 10),
            )
        )
    lines += [
        "",
        "Carry is derived from the replayed SGOV fills (FIFO) plus the final SGOV",
        "mark, then split from total PnL by `compute_carry_vs_trading_pnl`. The",
        "reconcile gap is the SGOV sub-book cash-flow identity check (must be ~0).",
        "",
        "## Paired comparisons (same resampled date blocks)",
        "",
        "| Comparison | Available | Paired delta (bps) | CI95 low | CI95 high | Prob(positive) | Significant | Trades A/B |",
        "|---|---|---:|---:|---:|---:|---|---:|",
    ]
    for label in ("V1_vs_V0", "V2_vs_V1", "V3_vs_V2"):
        entry = paired.get(label, {})
        lines.append(
            "| {label} | {available} | {delta} | {lo} | {hi} | {prob} | {sig} | {a}/{b} |".format(
                label=label,
                available=entry.get("available", False),
                delta=_fmt(entry.get("paired_delta_bps"), 2),
                lo=_fmt(entry.get("ci_95_low"), 2),
                hi=_fmt(entry.get("ci_95_high"), 2),
                prob=_fmt(entry.get("p_value_or_prob_positive"), 4),
                sig=entry.get("significant", False),
                a=entry.get("a_trade_count", "n/a"),
                b=entry.get("b_trade_count", "n/a"),
            )
        )
    legacy = report.get("legacy_signal_parameters", {})
    switches = report.get("variant_bleed_switches", {})
    provenance = report.get("production_provenance", {})
    invariants = report.get("paired_invariants", {})
    lines += [
        "",
        "## V0/V1 paired contract (one generator, three declared switches)",
        "",
        f"- Shared generator: `{legacy.get('generator')}`",
        f"- Shared signal/sizing: {legacy.get('signal_function')}",
        f"- Shared parameters: lookback={legacy.get('lookback_days')}d, "
        f"cadence={legacy.get('rebalance_cadence')}, "
        f"cap={legacy.get('target_weight_cap')}, "
        f"band={legacy.get('no_trade_band')}",
    ]
    for variant_id in ("V0", "V1"):
        entry = switches.get(variant_id) or {}
        lines.append(
            f"- {variant_id} bleed switches: `{json.dumps(entry, sort_keys=True)}`"
        )
    lines += [
        "",
        "## Paired invariants (must all be true for a promotion claim)",
        "",
        "```json",
        json.dumps(invariants, indent=2, sort_keys=True),
        "```",
        "",
        "## Production invocations (V2 must call the real stack)",
        "",
        "| Variant | strategist | rate guard | net edge calls | edge blocked | tactical | sweep plans | hedge selector | legacy decide_action | legacy sizing |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for variant_id in VARIANT_IDS:
        entry = provenance.get(variant_id) or {}
        lines.append(
            "| {vid} | {strat} | {guard} | {edge} | {blocked} | {tactical} | {sweep} | {hedge} | {decide} | {size} |".format(
                vid=variant_id,
                strat=entry.get("strategist_generate_allocation_calls", 0),
                guard=entry.get("evaluate_rate_guard_calls", 0),
                edge=entry.get("evaluate_net_edge_calls", 0),
                blocked=entry.get("evaluate_net_edge_blocked", 0),
                tactical=entry.get("compute_tactical_signal_calls", 0),
                sweep=entry.get("plan_sweep_calls", 0),
                hedge=entry.get("select_hedge_asset_calls", 0),
                decide=entry.get("decide_action_calls", 0),
                size=entry.get("determine_position_size_calls", 0),
            )
        )
    retired = report.get("retired_behavior_attribution", {})
    lines += [
        "",
        "## V0 retired-behavior attribution (must be negative after costs)",
        "",
        "| Behavior | Trades | Net expectancy (bps) | Negative after costs? |",
        "|---|---:|---:|---|",
    ]
    for behavior, entry in retired.items():
        lines.append(
            f"| `{behavior}` | {entry.get('trade_count', 0)} | "
            f"{_fmt(entry.get('net_expectancy_bps'), 2)} | "
            f"{entry.get('negative_after_costs')} |"
        )
    lines += [
        "",
        "## Cost inputs (single shared `CostModel` instance)",
        "",
        "```json",
        json.dumps(report.get("cost_inputs", {}), indent=2, sort_keys=True),
        "```",
        "",
        "## Rate-guard thresholds in force",
        "",
        "```json",
        json.dumps(report.get("rate_guard_thresholds", {}), indent=2, sort_keys=True),
        "```",
        "",
        "## Survivorship / missing symbols",
        "",
        f"- Requested: {report.get('survivorship', {}).get('requested_symbols')}",
        f"- Missing (reported, not dropped): {report.get('missing_symbols')}",
        f"- Delisted in fixture: {report.get('delisted_symbols')}",
        "",
        "## What remains unproven",
        "",
    ]
    for item in report.get("what_remains_unproven", []):
        lines.append(f"- {item}")
    lines += [
        "",
        "## Methodology",
        "",
    ]
    for key, value in report.get("methodology", {}).items():
        lines.append(f"- **{key}**: {value}")
    lines += [
        "",
        "---",
        "",
        "Generated by `research_ablation.py` / `src/ablation.py`. "
        "No report is written outside `artifacts/ablation/` and that directory is gitignored.",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Report persistence
# ---------------------------------------------------------------------------


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".tmp.{os.getpid()}")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _unique_run_dir(root: Path, timestamp: str) -> Path:
    candidate = root / timestamp
    if not candidate.exists():
        return candidate
    suffix = 1
    while True:
        candidate = root / f"{timestamp}-{suffix}"
        if not candidate.exists():
            return candidate
        suffix += 1


def write_report(
    report: Mapping[str, Any],
    output_root: str | Path | None = None,
    *,
    timestamp: str | None = None,
    write_latest: bool = True,
) -> dict[str, str]:
    """Write ``report.json`` + ``report.md`` and the ``latest/`` convenience copy.

    The caller (CLI) validates that ``output_root`` is under
    ``config.ABLATION_ARTIFACTS_DIR`` (SPEC-W2-08 I5). This function itself only
    ever writes beneath the root it is given.
    """
    root = Path(output_root) if output_root is not None else Path(config.ABLATION_ARTIFACTS_DIR)
    stamp = timestamp or str(report.get("run_id") or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"))
    run_dir = _unique_run_dir(root, stamp)
    payload = dict(report)
    payload["run_id"] = run_dir.name
    payload["report_path"] = str(run_dir / "report.json")
    safe = _json_safe(payload)
    json_text = json.dumps(safe, indent=2, sort_keys=True, allow_nan=False) + "\n"
    markdown_text = render_markdown(safe) + "\n"
    _atomic_write_text(run_dir / "report.json", json_text)
    _atomic_write_text(run_dir / "report.md", markdown_text)

    paths = {
        "run_dir": str(run_dir),
        "report_json": str(run_dir / "report.json"),
        "report_md": str(run_dir / "report.md"),
    }
    if write_latest:
        latest = root / "latest"
        _atomic_write_text(latest / "report.json", json_text)
        _atomic_write_text(latest / "report.md", markdown_text)
        paths["latest_json"] = str(latest / "report.json")
        paths["latest_md"] = str(latest / "report.md")
    return paths
