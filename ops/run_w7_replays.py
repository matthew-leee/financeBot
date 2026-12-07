"""Historical causal replay CLI for Engine 2B and Engine 3 (SPEC-W7-06c).

Covers ``FBOT-07``, ``FBOT-12``, ``FBOT-13`` and ``RD-10``.

Two strictly causal, offline-by-default replays live in this module:

* **Engine 2B** -- 1-year Hyperliquid carry-aligned TSMOM replay.  A signal
  computed on bar ``t`` may only fill on bar ``t + 1`` through a
  ``trade_through`` maker limit (1.5 bps).  Entries paying more than 30% APR
  funding are skipped, and every ``3.0 x ATR_14`` hard stop is charged the
  full taker schedule (4.5 bps + full spread + one ATR of slippage).
* **Engine 3** -- 2-year Alpaca concentrated catalyst replay.  Every event
  must be point-in-time safe (``available_at <= decision_time``), every entry
  fills on the next session bar, and ``TLT/IEF/LQD/HYG`` plus inverse ETFs are
  hard-excluded.  SGOV residual carry is tracked on a separate ledger line so
  it can never contaminate trading alpha or the confidence interval.

Both reports carry explicit ``data_provenance`` and a canonical
``reproducibility_sha256`` (excluding the volatile ``generated_at``).  A
``synthetic_fixture`` report can never claim ``real_market_verified=True``.

The only network path is the manual-only ``--fetch-hl-live`` flag.  It is
strictly allow-listed to ``POST https://api.hyperliquid.xyz/info`` with
``type in {"candleSnapshot", "fundingHistory"}``; there is no signing code,
no private key, no order/exchange endpoint and no write path.  Pytest never
invokes it (an injectable ``transport`` keeps unit tests offline).

JSON input contracts (``--hl-data`` / ``--alpaca-data``)::

    HL:      {"data_provenance": "...", "source": {...},
              "coins": {"BTC": {"bars": [{"timestamp", "open", "high",
                                          "low", "close", "funding_apr",
                                          "spread_bps"}],
                                 "funding": [{"time", "funding_rate"}]}}}
    Alpaca:  {"data_provenance": "...", "source": {...},
              "events": [{"symbol", "catalyst_type", "decision_time",
                          "available_at", "hold_days_max",
                          "trailing_stop_atr_mult", "expected_return",
                          "metadata"}],
              "bars": {"MID1": [{"timestamp", "open", "high", "low",
                                 "close"}]},
              "sgov": [{"timestamp", "close"}],
              "universe": {"MID1": {"market_cap_usd", "price", "adv_usd",
                                    "quoted_spread_bps"}}}

``data_provenance=real_market_history`` requires a non-empty ``source`` block
(venue/timestamps/checksum evidence); provenance is never assumed.
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import math
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Running ``python ops/run_w7_replays.py`` puts ``ops/`` on sys.path, not the
# repo root. Add the root once so the documented CLI form can import ``src``.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pandas as pd

from src.catalyst_scanner import (
    CatalystUniverseFilter,
    evaluate_catalyst_exit,
)
from src.strategist import (
    CATALYST_SGOV_SYMBOL,
    InterdayStrategist,
    StrategistConfig,
    allocate_offensive_catalysts,
)
from src.venues.hl_offensive_engine import (
    SLEEVE_2B_BASE_UNIVERSE,
    SLEEVE_2B_MAX_CONCURRENT,
    maker_limit_fill,
    plan_tsmom_entry,
    stop_exit_cost_bps,
    tsmom_signal,
)

__all__ = [
    "DEFAULT_BOOTSTRAP_RESAMPLES",
    "DEFAULT_SEED",
    "HL_ALLOWED_INFO_TYPES",
    "HL_INFO_URL",
    "HL_LIVE_COINS",
    "AlpacaCatalystReplayReport",
    "AlpacaDataset",
    "DailyBar",
    "HlDataset",
    "HlTsmomReplayReport",
    "ReplayDataError",
    "W7ReplaysReport",
    "build_synthetic_alpaca_dataset",
    "build_synthetic_hl_dataset",
    "build_w7_replays_report",
    "compute_reproducibility_sha256",
    "day_blocked_bootstrap_ci",
    "fetch_hl_live_history",
    "load_alpaca_dataset",
    "load_hl_dataset",
    "main",
    "render_markdown",
    "run_alpaca_catalyst_replay",
    "run_hl_tsmom_replay",
    "validate_hl_info_request",
]

W7_REPLAYS_VERSION = "1.0.0"
W7_REPLAYS_SCHEMA_VERSION = "1.0.0"

DEFAULT_SEED = 42
DEFAULT_BOOTSTRAP_RESAMPLES = 2000
DEFAULT_CONFIDENCE = 0.95

HL_CAPITAL_USD_DEFAULT = 10_000.0
ALPACA_EQUITY_USD_DEFAULT = 10_000.0

#: Engine 2B significance floor and completed-window floor (1-year replay).
MIN_TSMOM_TRADES = 25
MIN_TSMOM_REPLAY_DAYS = 300
MIN_TSMOM_HISTORY_BARS = 61
ATR_WINDOW = 14

#: Engine 3 significance floor and completed-window floor (2-year replay).
MIN_CATALYST_EVENTS = 100
MIN_CATALYST_REPLAY_DAYS = 400
CATALYST_ENTRY_SLIPPAGE_BPS = 5.0
DEFAULT_CATALYST_SPREAD_BPS = 10.0
MIN_CATALYST_HISTORY_ROWS = 20

#: The single read-only Hyperliquid information endpoint and allowed request
#: types.  Everything else is refused before any transport call.
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_ALLOWED_INFO_TYPES: frozenset[str] = frozenset(
    {"candleSnapshot", "fundingHistory"}
)
HL_LIVE_COINS: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE")

_REAL_PROVENANCE = "real_market_history"
_SYNTHETIC_PROVENANCE = "synthetic_fixture"
_PROVENANCE_VALUES: frozenset[str] = frozenset(
    {_REAL_PROVENANCE, _SYNTHETIC_PROVENANCE}
)
_SYNTHETIC_CANNOT_GRADUATE = (
    "data_provenance=synthetic_fixture: a deterministic synthetic fixture can "
    "never graduate live capital; only real historical market data may be "
    "submitted as replay evidence."
)
_DEFAULT_UNPROVEN = (
    "Daily replay bars cannot resolve intraday fill/stop sequencing; fills are "
    "modelled conservatively from OHLC and the venue fee schedule.",
    "No live-paper round trips exist yet, so engine graduation stays "
    "CONTINUE_PAPER until independent forward-paper evidence accumulates.",
)
_BPS_PER_UNIT = 1e4
_HOURS_PER_YEAR = 24.0 * 365.0
_DAYS_PER_YEAR = 365.0

_HARD_BAN_REASONS = frozenset(
    {"hard_banned_symbol", "inverse_etf_banned", "inverse_etf_name_marker"}
)

_CATALYST_ALIASES = {
    "s1": "form4_cluster",
    "form4": "form4_cluster",
    "form4_cluster": "form4_cluster",
    "s2": "pead",
    "pead": "pead",
    "s3": "material_8k",
    "material_8k": "material_8k",
    "8k": "material_8k",
}

_UNIVERSE_FILTER = CatalystUniverseFilter()

Transport = Callable[[str, Mapping[str, Any], float], Any]


class ReplayDataError(ValueError):
    """Raised when replay inputs are malformed, naive or not causal."""


# ---------------------------------------------------------------------------
# Small validation / JSON helpers
# ---------------------------------------------------------------------------


def _finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReplayDataError(f"{name} must be a finite number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ReplayDataError(f"{name} must be finite, got {value!r}")
    return number


def _positive_float(value: Any, name: str) -> float:
    number = _finite_float(value, name)
    if number <= 0.0:
        raise ReplayDataError(f"{name} must be > 0, got {value!r}")
    return number


def _nonnegative_float(value: Any, name: str) -> float:
    number = _finite_float(value, name)
    if number < 0.0:
        raise ReplayDataError(f"{name} must be >= 0, got {value!r}")
    return number


def _optional_finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _market_float(value: Any, name: str) -> float:
    """Coerce a venue JSON number (numeric string or real) fail-closed."""
    if isinstance(value, bool) or value is None:
        raise ReplayDataError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ReplayDataError(f"{name} must be a finite number") from exc
    if not math.isfinite(number):
        raise ReplayDataError(f"{name} must be finite")
    return number


def _validate_provenance(value: Any) -> str:
    if not isinstance(value, str) or value not in _PROVENANCE_VALUES:
        raise ReplayDataError(
            "data_provenance must be 'real_market_history' or "
            f"'synthetic_fixture', got {value!r}"
        )
    return value


def _bar_timestamp(value: Any, name: str) -> datetime:
    """Parse a bar stamp; date-only values denote a UTC calendar day."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ReplayDataError(f"{name} must be timezone-aware")
        return value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        milliseconds = float(value)
        if not math.isfinite(milliseconds) or milliseconds <= 0.0:
            raise ReplayDataError(f"{name} must be a positive millisecond stamp")
        return datetime.fromtimestamp(milliseconds / 1000.0, tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ReplayDataError(f"{name} must be a non-empty timestamp")
        try:
            if len(text) == 10 and text[4] == "-" and text[7] == "-":
                day = date.fromisoformat(text)
                return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
            parsed = datetime.fromisoformat(
                text[:-1] + "+00:00" if text.endswith("Z") else text
            )
        except ValueError as exc:
            raise ReplayDataError(f"{name} is not ISO-8601: {value!r}") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ReplayDataError(f"{name} must be timezone-aware")
        return parsed.astimezone(timezone.utc)
    raise ReplayDataError(f"{name} must be a timestamp, got {value!r}")


def _event_timestamp(value: Any) -> datetime | None:
    """PIT event stamps must be timezone-aware; naive/date-only is rejected."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(
                text[:-1] + "+00:00" if text.endswith("Z") else text
            )
        except ValueError:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)
    return None


def _calendar_day(value: Any) -> date | None:
    """UTC calendar day for bootstrap grouping; naive datetimes are refused."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc).date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            if len(text) == 10 and text[4] == "-" and text[7] == "-":
                return date.fromisoformat(text)
            parsed = datetime.fromisoformat(
                text[:-1] + "+00:00" if text.endswith("Z") else text
            )
        except ValueError:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc).date()
    return None


def _json_safe(value: Any) -> Any:
    """Recursively convert to deterministic JSON-safe primitives."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ReplayDataError("report contains a non-finite float")
        return value
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        number = float(value)
        if not math.isfinite(number):
            raise ReplayDataError("report contains a non-finite float")
        return number
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    raise ReplayDataError(f"cannot serialise {type(value).__name__} to JSON")


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        _json_safe(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_reproducibility_sha256(payload: Mapping[str, Any]) -> str:
    """Canonical SHA-256 excluding volatile ``generated_at``/hash fields."""
    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a mapping")
    filtered = {
        str(key): value
        for key, value in payload.items()
        if str(key) not in ("generated_at", "run_id", "reproducibility_sha256")
    }
    return hashlib.sha256(_canonical_json(filtered).encode("utf-8")).hexdigest()


def _significance(value: int, floor: int, ci_low: float | None) -> str:
    if value < floor:
        return "insufficient_evidence"
    if ci_low is not None and math.isfinite(ci_low) and ci_low > 0.0:
        return "significant"
    return "not_significant"


# ---------------------------------------------------------------------------
# Deterministic day-blocked bootstrap 95% CI
# ---------------------------------------------------------------------------


def day_blocked_bootstrap_ci(
    values: Sequence[float],
    days: Sequence[Any],
    *,
    seed: int = DEFAULT_SEED,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    confidence: float = DEFAULT_CONFIDENCE,
) -> tuple[float | None, float | None, float | None, float | None]:
    """Seeded day-blocked bootstrap CI for mean per-trade PnL.

    Trades are grouped by calendar UTC day so same-day correlated trades
    resample as one block; each draw resamples days with replacement and takes
    the trade-weighted mean over the sampled days.  Returns
    ``(ci_low, ci_high, mean, p_positive)``.

    Fails closed with ``(None, None, None, None)`` when fewer than two calendar
    days are present, when any value/day is unusable, or when an input is
    non-finite.  A positive interval is never fabricated.
    """
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    if isinstance(resamples, bool) or not isinstance(resamples, int) or resamples < 1:
        raise ValueError("resamples must be a positive integer")
    if not 0.0 < float(confidence) < 1.0:
        raise ValueError("confidence must be within (0, 1)")
    value_list = list(values)
    day_list = list(days)
    if len(value_list) != len(day_list):
        raise ValueError("values and days must have the same length")
    if not value_list:
        return (None, None, None, None)

    by_day: dict[date, list[float]] = {}
    all_values: list[float] = []
    for index, (raw_value, raw_day) in enumerate(zip(value_list, day_list)):
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            return (None, None, None, None)
        number = float(raw_value)
        if not math.isfinite(number):
            return (None, None, None, None)
        day = _calendar_day(raw_day)
        if day is None:
            return (None, None, None, None)
        by_day.setdefault(day, []).append(number)
        all_values.append(number)
    if len(by_day) < 2:
        return (None, None, None, None)

    ordered_days = sorted(by_day)
    rng = np.random.default_rng(int(seed))
    means = np.empty(int(resamples), dtype="float64")
    for position in range(int(resamples)):
        chosen = rng.integers(0, len(ordered_days), size=len(ordered_days))
        sampled: list[float] = []
        for index in chosen:
            sampled.extend(by_day[ordered_days[int(index)]])
        means[position] = float(np.mean(sampled))
    alpha = (1.0 - float(confidence)) / 2.0 * 100.0
    low, high = np.percentile(means, [alpha, 100.0 - alpha])
    return (
        float(low),
        float(high),
        float(np.mean(all_values)),
        float(np.mean(means > 0.0)),
    )


# ---------------------------------------------------------------------------
# Data containers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DailyBar:
    """One validated daily OHLC bar with optional funding and spread."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    funding_apr: float | None = None
    spread_bps: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.timestamp, datetime):
            raise ReplayDataError("bar timestamp must be a datetime")
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ReplayDataError("bar timestamp must be timezone-aware")
        open_price = _positive_float(self.open, "bar.open")
        high = _positive_float(self.high, "bar.high")
        low = _positive_float(self.low, "bar.low")
        close = _positive_float(self.close, "bar.close")
        if high < low:
            raise ReplayDataError("bar.high must be >= bar.low")
        if high < max(open_price, close) or low > min(open_price, close):
            raise ReplayDataError("bar OHLC is inconsistent")
        if self.funding_apr is not None:
            _finite_float(self.funding_apr, "bar.funding_apr")
        if self.spread_bps is not None:
            _nonnegative_float(self.spread_bps, "bar.spread_bps")
        object.__setattr__(
            self, "timestamp", self.timestamp.astimezone(timezone.utc)
        )

    @property
    def day(self) -> date:
        return self.timestamp.astimezone(timezone.utc).date()

    @property
    def funding_hourly(self) -> float | None:
        if self.funding_apr is None:
            return None
        return self.funding_apr / _HOURS_PER_YEAR


@dataclass(frozen=True)
class HlDataset:
    """Hyperliquid daily OHLCV + funding per coin, with explicit provenance."""

    coins: Mapping[str, tuple[DailyBar, ...]]
    data_provenance: str
    source: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        provenance = _validate_provenance(self.data_provenance)
        normalized: dict[str, tuple[DailyBar, ...]] = {}
        for key, bars in dict(self.coins).items():
            if not isinstance(key, str) or not key.strip():
                raise ReplayDataError("HL coin keys must be non-empty strings")
            coin = key.strip().upper()
            bar_tuple = tuple(bars)
            if not bar_tuple:
                raise ReplayDataError(f"HL coin {coin!r} has no bars")
            ordered = tuple(sorted(bar_tuple, key=lambda bar: bar.timestamp))
            seen: set[date] = set()
            for bar in ordered:
                if not isinstance(bar, DailyBar):
                    raise TypeError("HL bars must be DailyBar instances")
                if bar.day in seen:
                    raise ReplayDataError(f"HL coin {coin!r} has duplicate days")
                seen.add(bar.day)
            normalized[coin] = ordered
        if not normalized:
            raise ReplayDataError("HL dataset contains no coins")
        source = dict(self.source)
        if provenance == _REAL_PROVENANCE and not source:
            raise ReplayDataError(
                "real_market_history HL dataset requires a non-empty source block"
            )
        object.__setattr__(self, "coins", normalized)
        object.__setattr__(self, "data_provenance", provenance)
        object.__setattr__(self, "source", source)


@dataclass(frozen=True)
class AlpacaDataset:
    """PIT catalyst events, daily bars, universe snapshots and SGOV carry."""

    events: tuple[Mapping[str, Any], ...]
    bars: Mapping[str, tuple[DailyBar, ...]]
    sgov_bars: tuple[DailyBar, ...]
    universe: Mapping[str, Mapping[str, Any]]
    data_provenance: str
    source: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        provenance = _validate_provenance(self.data_provenance)
        normalized_bars: dict[str, tuple[DailyBar, ...]] = {}
        for key, bars in dict(self.bars).items():
            if not isinstance(key, str) or not key.strip():
                raise ReplayDataError("Alpaca bar keys must be symbols")
            symbol = key.strip().upper()
            ordered = tuple(sorted(tuple(bars), key=lambda bar: bar.timestamp))
            if not ordered:
                raise ReplayDataError(f"Alpaca symbol {symbol!r} has no bars")
            seen: set[date] = set()
            for bar in ordered:
                if not isinstance(bar, DailyBar):
                    raise TypeError("Alpaca bars must be DailyBar instances")
                if bar.day in seen:
                    raise ReplayDataError(
                        f"Alpaca symbol {symbol!r} has duplicate days"
                    )
                seen.add(bar.day)
            normalized_bars[symbol] = ordered
        if not normalized_bars:
            raise ReplayDataError("Alpaca dataset contains no bars")
        normalized_universe = {
            str(key).strip().upper(): dict(value)
            for key, value in dict(self.universe).items()
        }
        source = dict(self.source)
        if provenance == _REAL_PROVENANCE and not source:
            raise ReplayDataError(
                "real_market_history Alpaca dataset requires a non-empty source "
                "block"
            )
        object.__setattr__(self, "events", tuple(dict(event) for event in self.events))
        object.__setattr__(self, "bars", normalized_bars)
        object.__setattr__(self, "sgov_bars", tuple(self.sgov_bars))
        object.__setattr__(self, "universe", normalized_universe)
        object.__setattr__(self, "data_provenance", provenance)
        object.__setattr__(self, "source", source)


# ---------------------------------------------------------------------------
# Parsing helpers (JSON files / injected mappings)
# ---------------------------------------------------------------------------


def _read_json_source(source: Any) -> Mapping[str, Any]:
    if isinstance(source, Mapping):
        return source
    if isinstance(source, (str, Path)):
        path = Path(source)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ReplayDataError(f"replay data is not readable: {path}: {exc}") from exc
        try:
            document = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ReplayDataError(f"replay data is not valid JSON: {path}: {exc}") from exc
        if not isinstance(document, Mapping):
            raise ReplayDataError("replay JSON root must be an object")
        return document
    raise TypeError("source must be a mapping, path string or Path")


def _document_provenance(document: Mapping[str, Any]) -> str:
    for key in ("data_provenance", "provenance"):
        if key in document:
            return _validate_provenance(document[key])
    raise ReplayDataError(
        "replay data must declare data_provenance ('real_market_history' or "
        "'synthetic_fixture'); provenance is never assumed"
    )


def _parse_daily_bar(raw: Any, name: str) -> DailyBar:
    if not isinstance(raw, Mapping):
        raise ReplayDataError(f"{name} must be an object")
    stamp_raw = raw.get("timestamp", raw.get("ts", raw.get("time")))
    stamp = _bar_timestamp(stamp_raw, f"{name}.timestamp")
    close = _positive_float(raw.get("close"), f"{name}.close")
    high = _positive_float(raw.get("high"), f"{name}.high")
    low = _positive_float(raw.get("low"), f"{name}.low")
    open_price = _positive_float(
        raw.get("open", raw.get("o")), f"{name}.open"
    )
    if high < low:
        raise ReplayDataError(f"{name}.high must be >= low")
    apr = _optional_finite(raw.get("funding_apr"))
    hourly = _optional_finite(raw.get("funding_hourly"))
    if apr is None and hourly is not None:
        apr = hourly * _HOURS_PER_YEAR
    spread = _optional_finite(raw.get("spread_bps"))
    if spread is not None and spread < 0.0:
        raise ReplayDataError(f"{name}.spread_bps must be >= 0")
    return DailyBar(
        timestamp=stamp,
        open=open_price,
        high=high,
        low=low,
        close=close,
        funding_apr=apr,
        spread_bps=spread,
    )


def _funding_series_to_daily(records: Any, name: str) -> dict[date, float]:
    """Mean hourly funding rate per UTC day from a read-only HL series."""
    if records is None:
        return {}
    if not isinstance(records, (list, tuple)):
        raise ReplayDataError(f"{name} must be a list of records")
    sums: dict[date, tuple[float, int]] = {}
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            raise ReplayDataError(f"{name}[{index}] must be an object")
        stamp = _bar_timestamp(
            record.get("time", record.get("timestamp")),
            f"{name}[{index}].time",
        )
        rate = record.get("funding_rate", record.get("fundingRate"))
        if rate is None and record.get("funding_apr") is not None:
            rate = _market_float(
                record["funding_apr"], f"{name}[{index}].funding_apr"
            )
            rate = float(rate) / _HOURS_PER_YEAR
        hourly = _market_float(rate, f"{name}[{index}].funding_rate")
        day = stamp.date()
        total, count = sums.get(day, (0.0, 0))
        sums[day] = (total + hourly, count + 1)
    return {day: total / count for day, (total, count) in sums.items()}


def load_hl_dataset(
    source: HlDataset | Mapping[str, Any] | str | Path,
) -> HlDataset:
    """Load a Hyperliquid replay dataset from a mapping, JSON file or object."""
    if isinstance(source, HlDataset):
        return source
    document = _read_json_source(source)
    provenance = _document_provenance(document)
    source_block = document.get("source", {})
    if not isinstance(source_block, Mapping):
        raise ReplayDataError("HL 'source' must be an object")
    if provenance == _REAL_PROVENANCE and not source_block:
        raise ReplayDataError(
            "real_market_history HL data must include a non-empty 'source' "
            "block (venue, timestamps, checksum/evidence); provenance is never "
            "assumed from a bare price file"
        )
    raw_coins = document.get("coins", document.get("data"))
    if not isinstance(raw_coins, Mapping):
        raise ReplayDataError("HL data must contain a 'coins' object")
    coins: dict[str, tuple[DailyBar, ...]] = {}
    for key, raw_coin in raw_coins.items():
        coin = str(key).strip().upper()
        if not isinstance(raw_coin, Mapping):
            if isinstance(raw_coin, (list, tuple)):
                raw_bars = raw_coin
                external_funding = {}
            else:
                raise ReplayDataError(f"HL coin {coin!r} must be an object or list")
        else:
            raw_bars = raw_coin.get("bars", raw_coin.get("ohlcv"))
            external_funding = _funding_series_to_daily(
                raw_coin.get("funding", raw_coin.get("funding_history")),
                f"coins[{coin!r}].funding",
            )
        if not isinstance(raw_bars, (list, tuple)):
            raise ReplayDataError(f"HL coin {coin!r} must contain a bar list")
        bars: list[DailyBar] = []
        for index, raw_bar in enumerate(raw_bars):
            bar = _parse_daily_bar(raw_bar, f"coins[{coin!r}].bars[{index}]")
            if bar.funding_apr is None and bar.day in external_funding:
                hourly = external_funding[bar.day]
                bar = replace(bar, funding_apr=hourly * _HOURS_PER_YEAR)
            bars.append(bar)
        coins[coin] = tuple(bars)
    return HlDataset(
        coins=coins,
        data_provenance=provenance,
        source=dict(source_block) or {"document": "inline"},
    )


def _bars_from_raw(raw_bars: Any, name: str) -> tuple[DailyBar, ...]:
    if not isinstance(raw_bars, (list, tuple)):
        raise ReplayDataError(f"{name} must be a bar list")
    return tuple(
        _parse_daily_bar(raw, f"{name}[{index}]")
        for index, raw in enumerate(raw_bars)
    )


def load_alpaca_dataset(
    source: AlpacaDataset | Mapping[str, Any] | str | Path,
) -> AlpacaDataset:
    """Load a PIT Alpaca catalyst replay dataset."""
    if isinstance(source, AlpacaDataset):
        return source
    document = _read_json_source(source)
    provenance = _document_provenance(document)
    source_block = document.get("source", {})
    if not isinstance(source_block, Mapping):
        raise ReplayDataError("Alpaca 'source' must be an object")
    if provenance == _REAL_PROVENANCE and not source_block:
        raise ReplayDataError(
            "real_market_history Alpaca data must include a non-empty 'source' "
            "block (venue, timestamps, checksum/evidence); provenance is never "
            "assumed from a bare price file"
        )
    raw_events = document.get("events")
    if not isinstance(raw_events, (list, tuple)):
        raise ReplayDataError("Alpaca data must contain an 'events' list")
    raw_bars = document.get("bars")
    if not isinstance(raw_bars, Mapping):
        raise ReplayDataError("Alpaca data must contain a 'bars' object")
    bars = {
        str(key).strip().upper(): _bars_from_raw(value, f"bars[{key!r}]")
        for key, value in raw_bars.items()
    }
    raw_sgov = document.get("sgov", document.get("sgov_bars"))
    if raw_sgov is None:
        sgov_bars: tuple[DailyBar, ...] = ()
    elif isinstance(raw_sgov, Mapping):
        sgov_bars = _bars_from_raw(
            raw_sgov.get(CATALYST_SGOV_SYMBOL, raw_sgov.get("SGOV")),
            "sgov",
        )
    else:
        sgov_bars = _bars_from_raw(raw_sgov, "sgov")
    raw_universe = document.get("universe", {})
    if not isinstance(raw_universe, Mapping):
        raise ReplayDataError("Alpaca 'universe' must be an object")
    universe: dict[str, dict[str, Any]] = {}
    for key, value in raw_universe.items():
        if not isinstance(value, Mapping):
            raise ReplayDataError(
                f"Alpaca universe[{key!r}] must be an object"
            )
        universe[str(key).strip().upper()] = dict(value)
    events: list[Mapping[str, Any]] = []
    for index, event in enumerate(raw_events):
        if not isinstance(event, Mapping):
            raise ReplayDataError(f"Alpaca events[{index}] must be an object")
        events.append(dict(event))
    return AlpacaDataset(
        events=tuple(events),
        bars=bars,
        sgov_bars=sgov_bars,
        universe=universe,
        data_provenance=provenance,
        source=dict(source_block) or {"document": "inline"},
    )


# ---------------------------------------------------------------------------
# Engine 2B report
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HlTsmomReplayReport:
    data_provenance: str
    real_market_verified: bool
    coins: tuple[str, ...]
    window_start: str | None
    window_end: str | None
    trade_count: int
    net_expectancy_usd: float
    net_return_pct: float
    max_drawdown: float
    sharpe_annualized: float
    replay_ci_low: float | None
    replay_ci_high: float | None
    replay_completed: bool
    crowding_skips: int
    taker_stop_exits: int
    significance: str
    what_remains_unproven: tuple[str, ...]
    graduation_fields: Mapping[str, Any]
    trades: tuple[Mapping[str, Any], ...] = ()
    equity_start_usd: float = 0.0
    equity_end_usd: float = 0.0
    window_days: int = 0
    funding_missing_skips: int = 0

    def __post_init__(self) -> None:
        provenance = _validate_provenance(self.data_provenance)
        verified = bool(self.real_market_verified)
        if provenance == _SYNTHETIC_PROVENANCE:
            verified = False
        warnings = tuple(str(item) for item in self.what_remains_unproven)
        if provenance == _SYNTHETIC_PROVENANCE and _SYNTHETIC_CANNOT_GRADUATE not in warnings:
            warnings = (_SYNTHETIC_CANNOT_GRADUATE, *warnings)
        if self.significance not in (
            "insufficient_evidence",
            "significant",
            "not_significant",
        ):
            raise ReplayDataError(f"invalid significance {self.significance!r}")
        object.__setattr__(self, "data_provenance", provenance)
        object.__setattr__(self, "real_market_verified", verified)
        object.__setattr__(self, "what_remains_unproven", warnings)
        object.__setattr__(self, "graduation_fields", dict(self.graduation_fields))
        object.__setattr__(self, "trades", tuple(dict(trade) for trade in self.trades))

    @property
    def graduation_replay_fields(self) -> Mapping[str, Any]:
        """Alias used by the Wave 7 spec wording."""
        return self.graduation_fields

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "schema_version": W7_REPLAYS_SCHEMA_VERSION,
            "data_provenance": self.data_provenance,
            "real_market_verified": self.real_market_verified,
            "coins": list(self.coins),
            "window_start": self.window_start,
            "window_end": self.window_end,
            "window_days": int(self.window_days),
            "trade_count": int(self.trade_count),
            "net_expectancy_usd": float(self.net_expectancy_usd),
            "net_return_pct": float(self.net_return_pct),
            "max_drawdown": float(self.max_drawdown),
            "sharpe_annualized": float(self.sharpe_annualized),
            "replay_ci_low": self.replay_ci_low,
            "replay_ci_high": self.replay_ci_high,
            "replay_completed": bool(self.replay_completed),
            "crowding_skips": int(self.crowding_skips),
            "taker_stop_exits": int(self.taker_stop_exits),
            "funding_missing_skips": int(self.funding_missing_skips),
            "significance": self.significance,
            "equity_start_usd": float(self.equity_start_usd),
            "equity_end_usd": float(self.equity_end_usd),
            "graduation_fields": dict(self.graduation_fields),
            "graduation_replay_fields": dict(self.graduation_fields),
            "what_remains_unproven": list(self.what_remains_unproven),
            "trades": [dict(trade) for trade in self.trades],
        }
        payload["reproducibility_sha256"] = compute_reproducibility_sha256(payload)
        return payload

    def reproducibility_sha256(self) -> str:
        return str(self.to_dict()["reproducibility_sha256"])


# ---------------------------------------------------------------------------
# Engine 2B replay
# ---------------------------------------------------------------------------


def _true_range(bars: Sequence[DailyBar], index: int) -> float:
    bar = bars[index]
    if index <= 0:
        return bar.high - bar.low
    previous = bars[index - 1].close
    return max(
        bar.high - bar.low,
        abs(bar.high - previous),
        abs(bar.low - previous),
    )


def _atr_bps(bars: Sequence[DailyBar], index: int) -> float | None:
    if index < ATR_WINDOW:
        return None
    window = [
        _true_range(bars, position)
        for position in range(index - ATR_WINDOW + 1, index + 1)
    ]
    atr = float(np.mean(window))
    close = bars[index].close
    if not math.isfinite(atr) or atr <= 0.0 or close <= 0.0:
        return None
    return atr / close * _BPS_PER_UNIT


def _annualized_sigma(bars: Sequence[DailyBar], index: int, lookback: int = 60) -> float | None:
    if index < lookback:
        return None
    closes = np.array([bar.close for bar in bars[index - lookback : index + 1]])
    if np.any(closes <= 0.0) or not np.all(np.isfinite(closes)):
        return None
    returns = closes[1:] / closes[:-1] - 1.0
    if returns.size < 2:
        return None
    sigma = float(np.std(returns, ddof=1)) * math.sqrt(_DAYS_PER_YEAR)
    if not math.isfinite(sigma) or sigma <= 0.0:
        return None
    return sigma


def _funding_apr(bar: DailyBar) -> float | None:
    if bar.funding_apr is None:
        return None
    return float(bar.funding_apr)


def _spread_for_bar(bar: DailyBar, default_spread_bps: float) -> float:
    if bar.spread_bps is not None:
        return float(bar.spread_bps)
    return float(default_spread_bps)


def run_hl_tsmom_replay(
    dataset: HlDataset | Mapping[str, Any] | str | Path,
    *,
    sleeve_capital_usd: float = HL_CAPITAL_USD_DEFAULT,
    seed: int = DEFAULT_SEED,
    bootstrap_resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    default_spread_bps: float = 2.0,
    max_concurrent: int = SLEEVE_2B_MAX_CONCURRENT,
) -> HlTsmomReplayReport:
    """Run the strict causal 1-year Hyperliquid TSMOM replay.

    Decision at bar ``t`` reads only bars ``<= t``.  The maker limit is tested
    against bar ``t + 1`` alone (a same-bar fill is impossible), and every
    ``3.0 x ATR_14`` stop is charged the taker schedule.
    """
    if isinstance(dataset, (HlDataset, Mapping, str, Path)):
        data = load_hl_dataset(dataset)
    else:
        raise TypeError("dataset must be an HlDataset, mapping, path or Path")
    capital = _positive_float(sleeve_capital_usd, "sleeve_capital_usd")
    spread_default = _nonnegative_float(default_spread_bps, "default_spread_bps")
    if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int):
        raise ValueError("max_concurrent must be an integer")
    if max_concurrent < 1:
        raise ValueError("max_concurrent must be >= 1")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")

    coins = tuple(sorted(data.coins))
    bar_maps = {
        coin: {bar.day: index for index, bar in enumerate(data.coins[coin])}
        for coin in coins
    }
    all_days = sorted({bar.day for coin in coins for bar in data.coins[coin]})
    if not all_days:
        raise ReplayDataError("HL dataset has no trading days")

    trades: list[dict[str, Any]] = []
    open_positions: dict[str, dict[str, Any]] = {}
    realized_pnl = 0.0
    crowding_skips = 0
    funding_missing_skips = 0
    taker_stop_exits = 0

    # Pending causal fills: fill day -> [(coin, signal index, fill index)].
    pending: dict[date, list[tuple[str, int, int]]] = {}
    for coin in coins:
        bars = data.coins[coin]
        for index in range(MIN_TSMOM_HISTORY_BARS - 1, len(bars) - 1):
            pending.setdefault(bars[index + 1].day, []).append(
                (coin, index, index + 1)
            )

    def _accrue_funding(position: dict[str, Any], bar: DailyBar) -> bool:
        if bar.funding_apr is None:
            return False
        position["funding_usd"] += (
            -position["direction"]
            * position["quantity"]
            * bar.close
            * float(bar.funding_hourly)
            * 24.0
        )
        return True

    def _close_position(
        position: dict[str, Any],
        *,
        exit_day: date,
        exit_price: float,
        exit_reason: str,
        exit_fill_mode: str,
        exit_cost_bps: float,
        exit_fee_bps: float,
        slippage_bps: float,
        exit_index: int,
    ) -> None:
        nonlocal realized_pnl, taker_stop_exits
        quantity = position["quantity"]
        exit_fee = quantity * exit_price * exit_fee_bps / _BPS_PER_UNIT
        slippage = quantity * exit_price * slippage_bps / _BPS_PER_UNIT
        gross = position["direction"] * quantity * (
            exit_price - position["entry_price"]
        )
        net = (
            gross
            + position["funding_usd"]
            - position["entry_fee_usd"]
            - exit_fee
            - slippage
        )
        realized_pnl += net
        if exit_reason == "three_atr_hard_stop":
            taker_stop_exits += 1
        trades.append(
            {
                "coin": position["coin"],
                "side": "LONG" if position["direction"] > 0 else "SHORT",
                "signal_date": position["signal_date"].isoformat(),
                "entry_date": position["entry_date"].isoformat(),
                "exit_date": exit_day.isoformat(),
                "signal_index": int(position["signal_index"]),
                "entry_index": int(position["entry_index"]),
                "exit_index": int(exit_index),
                "entry_price": float(position["entry_price"]),
                "exit_price": float(exit_price),
                "quantity": float(quantity),
                "notional_usd": float(position["notional_usd"]),
                "funding_usd": float(position["funding_usd"]),
                "entry_fee_usd": float(position["entry_fee_usd"]),
                "exit_fee_usd": float(exit_fee),
                "slippage_usd": float(slippage),
                "fees_usd": float(position["entry_fee_usd"] + exit_fee + slippage),
                "gross_pnl_usd": float(gross),
                "net_pnl_usd": float(net),
                "entry_fill_mode": "trade_through_maker",
                "exit_reason": exit_reason,
                "exit_fill_mode": exit_fill_mode,
                "exit_cost_bps": float(exit_cost_bps),
                "bars_held": int(exit_index - position["entry_index"]),
                "stop_price": float(position["stop_price"]),
                "atr_bps": float(position["atr_bps"]),
                "spread_bps": float(position["spread_bps"]),
                "sigma_ann": float(position["sigma_ann"]),
                "paying_funding_apr": float(position["paying_funding_apr"]),
            }
        )

    equity_points: list[tuple[date, float]] = []

    for day in all_days:
        exited_today: set[str] = set()
        # -- 1. manage open positions with bars <= today (stop first) --------
        for coin in sorted(list(open_positions)):
            position = open_positions[coin]
            index = bar_maps[coin].get(day)
            if index is None or index < position["entry_index"]:
                continue
            bars = data.coins[coin]
            bar = bars[index]

            # Funding must exist for every held day; otherwise fail closed.
            if index > position["entry_index"]:
                if not _accrue_funding(position, bar):
                    _close_position(
                        position,
                        exit_day=day,
                        exit_price=bar.close,
                        exit_reason="funding_data_missing",
                        exit_fill_mode="taker",
                        exit_cost_bps=stop_exit_cost_bps(
                            spread_bps=position["spread_bps"],
                            atr_bps=position["atr_bps"],
                            taker_fee_bps=position["taker_fee_bps"],
                        ),
                        exit_fee_bps=position["taker_fee_bps"],
                        slippage_bps=position["spread_bps"] + position["atr_bps"],
                        exit_index=index,
                    )
                    del open_positions[coin]
                    exited_today.add(coin)
                    continue

            stop_hit = (
                bar.low <= position["stop_price"]
                if position["direction"] > 0
                else bar.high >= position["stop_price"]
            )
            if stop_hit:
                _close_position(
                    position,
                    exit_day=day,
                    exit_price=position["stop_price"],
                    exit_reason="three_atr_hard_stop",
                    exit_fill_mode="taker",
                    exit_cost_bps=stop_exit_cost_bps(
                        spread_bps=position["spread_bps"],
                        atr_bps=position["atr_bps"],
                        taker_fee_bps=position["taker_fee_bps"],
                    ),
                    exit_fee_bps=position["taker_fee_bps"],
                    slippage_bps=position["spread_bps"] + position["atr_bps"],
                    exit_index=index,
                )
                del open_positions[coin]
                exited_today.add(coin)
                continue

            # Causal signal flip exits are taker (never maker-costed).
            check_index = index
            sigma = _annualized_sigma(bars, check_index)
            atr = _atr_bps(bars, check_index)
            if (
                sigma is not None
                and atr is not None
                and check_index >= 20
                and check_index >= 60
            ):
                r_20 = bars[check_index].close / bars[check_index - 20].close - 1.0
                r_60 = bars[check_index].close / bars[check_index - 60].close - 1.0
                flipped = tsmom_signal(r_20, r_60, sigma)
                if (
                    flipped.valid
                    and flipped.direction != 0
                    and flipped.direction == -position["direction"]
                ):
                    _close_position(
                        position,
                        exit_day=day,
                        exit_price=bar.close,
                        exit_reason="signal_flip",
                        exit_fill_mode="taker",
                        exit_cost_bps=stop_exit_cost_bps(
                            spread_bps=position["spread_bps"],
                            atr_bps=position["atr_bps"],
                            taker_fee_bps=position["taker_fee_bps"],
                        ),
                        exit_fee_bps=position["taker_fee_bps"],
                        slippage_bps=position["spread_bps"] + position["atr_bps"],
                        exit_index=index,
                    )
                    del open_positions[coin]
                    exited_today.add(coin)
                    continue

        # -- 2. test pending maker limits on their strict t+1 bar ------------
        for coin, signal_index, fill_index in sorted(pending.get(day, ())):
            if coin not in SLEEVE_2B_BASE_UNIVERSE:
                continue
            if coin in open_positions or coin in exited_today:
                continue
            if len(open_positions) >= max_concurrent:
                continue
            bars = data.coins[coin]
            signal_bar = bars[signal_index]
            fill_bar = bars[fill_index]
            if signal_bar.close <= 0.0 or fill_bar.high < fill_bar.low:
                continue
            sigma = _annualized_sigma(bars, signal_index)
            atr = _atr_bps(bars, signal_index)
            if sigma is None or atr is None:
                continue
            r_20 = (
                signal_bar.close / bars[signal_index - 20].close - 1.0
                if signal_index >= 20
                else None
            )
            r_60 = (
                signal_bar.close / bars[signal_index - 60].close - 1.0
                if signal_index >= 60
                else None
            )
            funding_apr = _funding_apr(signal_bar)
            if funding_apr is None:
                funding_missing_skips += 1
                crowding_skips += 1
                continue
            spread = _spread_for_bar(signal_bar, spread_default)
            try:
                plan = plan_tsmom_entry(
                    coin=coin,
                    sleeve_capital_usd=capital,
                    reference_price=signal_bar.close,
                    spread_bps=spread,
                    atr_bps=atr,
                    r_20=r_20,
                    r_60=r_60,
                    sigma_ann=sigma,
                    funding_apr=funding_apr,
                    open_positions=len(open_positions),
                    allowed_coins=SLEEVE_2B_BASE_UNIVERSE,
                    margin_mode="isolated",
                )
            except ValueError:
                funding_missing_skips += 1
                crowding_skips += 1
                continue
            if not plan.authorized:
                if any(
                    "funding" in reason or "crowding" in reason
                    for reason in plan.reasons
                ):
                    crowding_skips += 1
                continue
            side = "LONG" if plan.direction > 0 else "SHORT"
            if not maker_limit_fill(
                side=side,
                limit_price=plan.entry_limit_price,
                next_bar={"high": fill_bar.high, "low": fill_bar.low},
            ):
                # The t+1 bar never traded through the limit: no fill exists.
                continue
            quantity = plan.notional_usd / plan.entry_limit_price
            open_positions[coin] = {
                "coin": coin,
                "direction": float(plan.direction),
                "signal_index": int(signal_index),
                "entry_index": int(fill_index),
                "signal_date": signal_bar.timestamp,
                "entry_date": fill_bar.timestamp,
                "entry_price": float(plan.entry_limit_price),
                "quantity": float(quantity),
                "notional_usd": float(plan.notional_usd),
                "entry_fee_usd": float(
                    quantity
                    * plan.entry_limit_price
                    * plan.maker_fee_bps
                    / _BPS_PER_UNIT
                ),
                "maker_fee_bps": float(plan.maker_fee_bps),
                "taker_fee_bps": float(plan.taker_stop_fee_bps),
                "funding_usd": 0.0,
                "stop_price": float(plan.stop_price),
                "atr_bps": float(atr),
                "spread_bps": float(spread),
                "sigma_ann": float(sigma),
                "paying_funding_apr": float(plan.direction * funding_apr),
            }
            # Canonical simulate_tsmom convention: the entry bar's own range
            # can trigger the 3x ATR stop after the maker limit filled.
            entry_bar = fill_bar
            stop_hit_on_entry = (
                entry_bar.low <= plan.stop_price
                if plan.direction > 0
                else entry_bar.high >= plan.stop_price
            )
            if stop_hit_on_entry:
                _close_position(
                    open_positions[coin],
                    exit_day=day,
                    exit_price=float(plan.stop_price),
                    exit_reason="three_atr_hard_stop",
                    exit_fill_mode="taker",
                    exit_cost_bps=stop_exit_cost_bps(
                        spread_bps=spread,
                        atr_bps=atr,
                        taker_fee_bps=plan.taker_stop_fee_bps,
                    ),
                    exit_fee_bps=plan.taker_stop_fee_bps,
                    slippage_bps=spread + atr,
                    exit_index=fill_index,
                )
                del open_positions[coin]
                exited_today.add(coin)

        # -- 3. mark-to-market equity for drawdown / Sharpe ------------------
        unrealized = 0.0
        for coin, position in open_positions.items():
            index = bar_maps[coin].get(day)
            if index is None:
                continue
            close = data.coins[coin][index].close
            unrealized += (
                position["direction"]
                * position["quantity"]
                * (close - position["entry_price"])
                + position["funding_usd"]
                - position["entry_fee_usd"]
            )
        equity_points.append((day, capital + realized_pnl + unrealized))

    # -- 4. force-close survivors at their final observed close --------------
    for coin in sorted(list(open_positions)):
        position = open_positions[coin]
        bars = data.coins[coin]
        final_index = len(bars) - 1
        # Funding was already accrued day-by-day while the position was held.
        _close_position(
            position,
            exit_day=bars[final_index].day,
            exit_price=bars[final_index].close,
            exit_reason="end_of_replay",
            exit_fill_mode="maker",
            exit_cost_bps=position["maker_fee_bps"],
            exit_fee_bps=position["maker_fee_bps"],
            slippage_bps=0.0,
            exit_index=final_index,
        )
        del open_positions[coin]
    if trades:
        final_equity = capital + realized_pnl
        equity_points.append((all_days[-1], final_equity))
    else:
        final_equity = capital

    window_start = data.coins[coins[0]][0].timestamp.isoformat()
    window_end = max(data.coins[coin][-1].timestamp for coin in coins).isoformat()
    window_days = (
        max(data.coins[coin][-1].day for coin in coins)
        - min(data.coins[coin][0].day for coin in coins)
    ).days

    daily_returns: list[float] = []
    if len(equity_points) >= 2:
        values = [point[1] for point in equity_points]
        for index in range(1, len(values)):
            if values[index - 1] > 0.0:
                daily_returns.append(values[index] / values[index - 1] - 1.0)
    if len(daily_returns) >= 2:
        std = float(np.std(daily_returns, ddof=1))
        sharpe = (
            float(np.mean(daily_returns)) / std * math.sqrt(_DAYS_PER_YEAR)
            if std > 0.0
            else 0.0
        )
    else:
        sharpe = 0.0

    peak = -math.inf
    max_drawdown = 0.0
    for _day, equity in equity_points:
        peak = max(peak, equity)
        if peak > 0.0:
            max_drawdown = max(max_drawdown, 1.0 - equity / peak)

    per_trade = [float(trade["net_pnl_usd"]) for trade in trades]
    exit_days = [trade["exit_date"] for trade in trades]
    ci_low, ci_high, _mean, _p_positive = day_blocked_bootstrap_ci(
        per_trade,
        exit_days,
        seed=seed,
        resamples=bootstrap_resamples,
    )
    expectancy = float(np.mean(per_trade)) if per_trade else 0.0

    window_complete = (
        window_days >= MIN_TSMOM_REPLAY_DAYS
        and set(HL_LIVE_COINS).issubset(coins)
        and all(len(data.coins[coin]) >= MIN_TSMOM_REPLAY_DAYS for coin in coins)
    )
    significance = _significance(len(trades), MIN_TSMOM_TRADES, ci_low)

    warnings: list[str] = list(_DEFAULT_UNPROVEN)
    if not window_complete:
        warnings.append(
            f"Replay window covers {window_days} days; a completed 1-year "
            "Hyperliquid replay requires at least "
            f"{MIN_TSMOM_REPLAY_DAYS} days across all four majors."
        )
    if len(trades) < MIN_TSMOM_TRADES:
        warnings.append(
            f"trade_count={len(trades)} < {MIN_TSMOM_TRADES}: replay CI is "
            "insufficient evidence for a live-capital decision."
        )
    if funding_missing_skips:
        warnings.append(
            f"{funding_missing_skips} signals were skipped because funding was "
            "missing/non-finite (anti-crowding fails closed)."
        )
    if data.data_provenance == _SYNTHETIC_PROVENANCE:
        warnings.insert(0, _SYNTHETIC_CANNOT_GRADUATE)

    return HlTsmomReplayReport(
        data_provenance=data.data_provenance,
        real_market_verified=data.data_provenance == _REAL_PROVENANCE,
        coins=coins,
        window_start=window_start,
        window_end=window_end,
        trade_count=len(trades),
        net_expectancy_usd=expectancy,
        net_return_pct=(final_equity / capital - 1.0) * 100.0,
        max_drawdown=max_drawdown,
        sharpe_annualized=sharpe,
        replay_ci_low=ci_low,
        replay_ci_high=ci_high,
        replay_completed=window_complete,
        crowding_skips=crowding_skips,
        taker_stop_exits=taker_stop_exits,
        significance=significance,
        what_remains_unproven=tuple(warnings),
        graduation_fields={
            "replay_ci_low": ci_low,
            "replay_completed": bool(window_complete),
        },
        trades=tuple(trades),
        equity_start_usd=float(capital),
        equity_end_usd=float(final_equity),
        window_days=int(window_days),
        funding_missing_skips=int(funding_missing_skips),
    )


# ---------------------------------------------------------------------------
# Engine 3 report
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AlpacaCatalystReplayReport:
    data_provenance: str
    real_market_verified: bool
    replay_events: int
    pit_violations_blocked: int
    banned_symbol_blocks: int
    trading_net_pnl_usd: float
    sgov_carry_usd: float
    mean_slippage_bps: float
    max_drawdown: float
    replay_ci_low: float | None
    replay_ci_high: float | None
    significance: str
    what_remains_unproven: tuple[str, ...]
    graduation_fields: Mapping[str, Any]
    trades: tuple[Mapping[str, Any], ...] = ()
    universe_filter_blocks: int = 0
    invalid_event_blocks: int = 0
    missing_bars_blocks: int = 0
    window_start: str | None = None
    window_end: str | None = None
    window_days: int = 0
    equity_start_usd: float = 0.0
    equity_end_usd: float = 0.0
    sharpe_annualized: float = 0.0

    def __post_init__(self) -> None:
        provenance = _validate_provenance(self.data_provenance)
        verified = bool(self.real_market_verified)
        if provenance == _SYNTHETIC_PROVENANCE:
            verified = False
        warnings = tuple(str(item) for item in self.what_remains_unproven)
        if provenance == _SYNTHETIC_PROVENANCE and _SYNTHETIC_CANNOT_GRADUATE not in warnings:
            warnings = (_SYNTHETIC_CANNOT_GRADUATE, *warnings)
        if self.significance not in (
            "insufficient_evidence",
            "significant",
            "not_significant",
        ):
            raise ReplayDataError(f"invalid significance {self.significance!r}")
        object.__setattr__(self, "data_provenance", provenance)
        object.__setattr__(self, "real_market_verified", verified)
        object.__setattr__(self, "what_remains_unproven", warnings)
        object.__setattr__(self, "graduation_fields", dict(self.graduation_fields))
        object.__setattr__(self, "trades", tuple(dict(trade) for trade in self.trades))

    @property
    def graduation_replay_fields(self) -> Mapping[str, Any]:
        return self.graduation_fields

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "schema_version": W7_REPLAYS_SCHEMA_VERSION,
            "data_provenance": self.data_provenance,
            "real_market_verified": self.real_market_verified,
            "replay_events": int(self.replay_events),
            "pit_violations_blocked": int(self.pit_violations_blocked),
            "banned_symbol_blocks": int(self.banned_symbol_blocks),
            "universe_filter_blocks": int(self.universe_filter_blocks),
            "invalid_event_blocks": int(self.invalid_event_blocks),
            "missing_bars_blocks": int(self.missing_bars_blocks),
            "trading_net_pnl_usd": float(self.trading_net_pnl_usd),
            "sgov_carry_usd": float(self.sgov_carry_usd),
            "mean_slippage_bps": float(self.mean_slippage_bps),
            "max_drawdown": float(self.max_drawdown),
            "replay_ci_low": self.replay_ci_low,
            "replay_ci_high": self.replay_ci_high,
            "significance": self.significance,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "window_days": int(self.window_days),
            "equity_start_usd": float(self.equity_start_usd),
            "equity_end_usd": float(self.equity_end_usd),
            "sharpe_annualized": float(self.sharpe_annualized),
            "graduation_fields": dict(self.graduation_fields),
            "graduation_replay_fields": dict(self.graduation_fields),
            "what_remains_unproven": list(self.what_remains_unproven),
            "trades": [dict(trade) for trade in self.trades],
        }
        payload["reproducibility_sha256"] = compute_reproducibility_sha256(payload)
        return payload

    def reproducibility_sha256(self) -> str:
        return str(self.to_dict()["reproducibility_sha256"])


# ---------------------------------------------------------------------------
# Engine 3 replay
# ---------------------------------------------------------------------------

_COVARIANCE_STRATEGIST: InterdayStrategist | None = None


def _covariance_strategist() -> InterdayStrategist:
    global _COVARIANCE_STRATEGIST
    if _COVARIANCE_STRATEGIST is None:
        _COVARIANCE_STRATEGIST = InterdayStrategist(
            config=StrategistConfig.from_config(),
            feature_store=None,
        )
    return _COVARIANCE_STRATEGIST


def _catalyst_type(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return _CATALYST_ALIASES.get(value.strip().lower())


def _annualized_covariance(
    bars_by_symbol: Mapping[str, tuple[DailyBar, ...]],
    symbols: Sequence[str],
    decision_day: date,
) -> pd.DataFrame | None:
    series: list[pd.Series] = []
    for symbol in sorted(set(symbols)):
        bars = bars_by_symbol.get(symbol)
        if not bars:
            continue
        rows = [
            (bar.day, bar.close)
            for bar in bars
            if bar.day <= decision_day and bar.close > 0.0
        ]
        if len(rows) < 3:
            continue
        index = pd.to_datetime([day for day, _close in rows], utc=True)
        values = pd.Series([close for _day, close in rows], index=index)
        returns = values.pct_change().dropna()
        if returns.empty:
            continue
        series.append(returns.rename(symbol))
    if not series:
        return None
    panel = pd.concat(series, axis=1).sort_index().tail(120)
    if len(panel) < 2:
        return None
    strategist = _covariance_strategist()
    covariance = strategist.estimate_covariance(
        panel,
        halflife_days=strategist.config.covariance_halflife_days,
        shrinkage=strategist.config.covariance_shrinkage,
    )
    return covariance if not covariance.empty else None


def _next_bar_index(bars: Sequence[DailyBar], decision_day: date) -> int | None:
    for index, bar in enumerate(bars):
        if bar.day > decision_day:
            return index
    return None


def _thesis_verdict(event: Mapping[str, Any], bar_day: date) -> Any:
    raw = event.get("thesis_integrity")
    if raw is None:
        return None
    if isinstance(raw, Mapping) and "broken_at" in raw:
        stamp = _event_timestamp(raw.get("broken_at"))
        if stamp is None:
            raise ReplayDataError(
                "thesis_integrity.broken_at must be a timezone-aware timestamp"
            )
        if bar_day < stamp.date():
            return None
        probability = raw.get("p", raw.get("probability"))
        return {"decision": "broken", "p": probability}
    return raw


def run_alpaca_catalyst_replay(
    dataset: AlpacaDataset | Mapping[str, Any] | str | Path,
    *,
    equity_usd: float = ALPACA_EQUITY_USD_DEFAULT,
    seed: int = DEFAULT_SEED,
    bootstrap_resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    default_spread_bps: float = DEFAULT_CATALYST_SPREAD_BPS,
) -> AlpacaCatalystReplayReport:
    """Run the strict-PIT 2-year concentrated Alpaca catalyst replay."""
    if isinstance(dataset, (AlpacaDataset, Mapping, str, Path)):
        data = load_alpaca_dataset(dataset)
    else:
        raise TypeError("dataset must be an AlpacaDataset, mapping, path or Path")
    capital = _positive_float(equity_usd, "equity_usd")
    spread_default = _nonnegative_float(default_spread_bps, "default_spread_bps")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")

    bars_by_symbol = dict(data.bars)
    bar_maps = {
        symbol: {bar.day: index for index, bar in enumerate(bars)}
        for symbol, bars in bars_by_symbol.items()
    }
    sgov_returns: dict[date, float] = {}
    if data.sgov_bars:
        ordered_sgov = sorted(data.sgov_bars, key=lambda bar: bar.timestamp)
        for index in range(1, len(ordered_sgov)):
            previous = ordered_sgov[index - 1].close
            if previous > 0.0:
                sgov_returns[ordered_sgov[index].day] = (
                    ordered_sgov[index].close / previous - 1.0
                )
    all_days = sorted({bar.day for bars in bars_by_symbol.values() for bar in bars})
    if not all_days:
        raise ReplayDataError("Alpaca dataset has no trading days")

    def _session_on_or_after(day: date) -> date | None:
        index = bisect.bisect_left(all_days, day)
        return all_days[index] if index < len(all_days) else None

    pit_violations = 0
    banned_blocks = 0
    universe_blocks = 0
    invalid_blocks = 0
    missing_bars_blocks = 0

    valid_events: dict[date, list[dict[str, Any]]] = {}
    for original in data.events:
        event = dict(original)
        raw_symbol = event.get("symbol", event.get("ticker"))
        if not isinstance(raw_symbol, str) or not raw_symbol.strip():
            invalid_blocks += 1
            continue
        symbol = raw_symbol.strip().upper()
        catalyst_type = _catalyst_type(
            event.get("catalyst_type", event.get("type"))
        )
        if catalyst_type is None:
            invalid_blocks += 1
            continue
        available = _event_timestamp(event.get("available_at"))
        decision = _event_timestamp(event.get("decision_time"))
        if available is None or decision is None or available > decision:
            # Future-dated, missing or naive stamps never reach scoring.
            pit_violations += 1
            continue
        snapshot = data.universe.get(symbol)
        if snapshot is None:
            snapshot = event.get("universe", event.get("snapshot", event))
        if not isinstance(snapshot, Mapping):
            universe_blocks += 1
            continue
        screen = _UNIVERSE_FILTER.evaluate(snapshot, symbol=symbol)
        if not screen.passed:
            if any(reason in _HARD_BAN_REASONS for reason in screen.reasons):
                banned_blocks += 1
            else:
                universe_blocks += 1
            continue
        if symbol not in bars_by_symbol:
            missing_bars_blocks += 1
            continue
        hold_max = event.get("hold_days_max")
        if isinstance(hold_max, bool) or not isinstance(hold_max, int) or hold_max < 1:
            invalid_blocks += 1
            continue
        trailing = event.get("trailing_stop_atr_mult", 2.5)
        try:
            trailing_mult = _positive_float(
                trailing, "trailing_stop_atr_mult"
            )
        except ReplayDataError:
            invalid_blocks += 1
            continue
        expected_raw = event.get("expected_return", event.get("expected_return_pct"))
        expected_return = _optional_finite(expected_raw)
        raw_score = event.get("score")
        score_value = _optional_finite(raw_score)
        if raw_score is not None and score_value is None:
            invalid_blocks += 1
            continue
        metadata_raw = event.get("metadata", event.get("intel_features", {}))
        metadata = dict(metadata_raw) if isinstance(metadata_raw, Mapping) else {}
        session = _session_on_or_after(decision.date())
        if session is None:
            missing_bars_blocks += 1
            continue
        valid_events.setdefault(session, []).append(
            {
                "symbol": symbol,
                "catalyst_type": catalyst_type,
                "decision_time": decision,
                "expected_return": expected_return,
                "hold_days_max": int(hold_max),
                "trailing_stop_atr_mult": float(trailing_mult),
                "score": float(score_value) if score_value is not None else 0.0,
                "metadata": metadata,
                "thesis_integrity": event.get("thesis_integrity"),
                "spread_bps": _spread_for_bar(
                    bars_by_symbol[symbol][0], spread_default
                ),
            }
        )

    trades: list[dict[str, Any]] = []
    open_positions: dict[str, dict[str, Any]] = {}
    realized_pnl = 0.0
    sgov_carry = 0.0
    sgov_weight = 0.0
    previous_equity = capital
    equity_points: list[tuple[date, float]] = []
    slippage_observations: list[float] = []
    pending_entries: dict[date, list[dict[str, Any]]] = {}

    def _spread(symbol: str) -> float:
        snapshot = data.universe.get(symbol)
        if isinstance(snapshot, Mapping):
            value = _optional_finite(
                snapshot.get(
                    "quoted_spread_bps",
                    snapshot.get("spread_bps"),
                )
            )
            if value is not None and 0.0 <= value <= 25.0:
                return value
        bars = bars_by_symbol.get(symbol)
        if bars and bars[0].spread_bps is not None:
            return float(bars[0].spread_bps)
        return spread_default

    def _equity_now(day: date) -> float:
        unrealized = 0.0
        for symbol, position in open_positions.items():
            index = bar_maps[symbol].get(day)
            if index is None or index < position["entry_index"]:
                continue
            close = bars_by_symbol[symbol][index].close
            unrealized += position["quantity"] * (close - position["entry_price"])
        return capital + realized_pnl + unrealized

    def _invested_notional(day: date) -> float:
        total = 0.0
        for symbol, position in open_positions.items():
            index = bar_maps[symbol].get(day)
            if index is not None and index < position["entry_index"]:
                continue
            total += position["notional_usd"]
        return total

    def _evaluate_and_close(symbol: str, position: dict[str, Any], index: int) -> bool:
        """Evaluate one bar through ``evaluate_catalyst_exit``; close if due."""
        nonlocal realized_pnl
        bars = bars_by_symbol[symbol]
        bar = bars[index]
        atr_bps = _atr_bps(bars, index)
        if atr_bps is None:
            raise ReplayDataError(
                f"ATR_14 unavailable for {symbol} on {bar.day.isoformat()}"
            )
        atr_price = atr_bps / _BPS_PER_UNIT * bar.close
        peak = max(position["peak_price"], bar.high)
        hard_stop_level = position["entry_price"] * 0.88
        # A hard stop only exists when the bar actually traded through it.
        evaluation_price = (
            min(bar.close, hard_stop_level)
            if bar.low <= hard_stop_level
            else bar.close
        )
        decision = evaluate_catalyst_exit(
            entry_price=position["entry_price"],
            current_price=evaluation_price,
            peak_price=peak,
            atr_14=atr_price,
            days_held=index - position["entry_index"],
            hold_days_max=position["hold_days_max"],
            trailing_stop_atr_mult=position["trailing_stop_atr_mult"],
            thesis_integrity=_thesis_verdict(position["event"], bar.day),
            symbol=symbol,
        )
        position["peak_price"] = peak
        if not decision.should_exit:
            return False
        if not decision.reduce_only:
            raise ReplayDataError("catalyst exit was not reduce_only")
        exit_slip = position["spread_bps"] / 2.0 + CATALYST_ENTRY_SLIPPAGE_BPS
        exit_price = evaluation_price * (1.0 - exit_slip / _BPS_PER_UNIT)
        quantity = position["quantity"]
        gross = quantity * (exit_price - position["entry_price"])
        realized_pnl += gross
        slippage_observations.append(exit_slip)
        trades.append(
            {
                "symbol": symbol,
                "catalyst_type": position["catalyst_type"],
                "decision_time": position["decision_time"].isoformat(),
                "entry_date": position["entry_date"].isoformat(),
                "exit_date": bar.day.isoformat(),
                "entry_price": float(position["entry_price"]),
                "exit_price": float(exit_price),
                "quantity": float(quantity),
                "notional_usd": float(position["notional_usd"]),
                "gross_pnl_usd": float(gross),
                "net_pnl_usd": float(gross),
                "exit_reason": decision.exit_reason,
                "reduce_only": True,
                "entry_slippage_bps": float(position["entry_slippage_bps"]),
                "exit_slippage_bps": float(exit_slip),
                "equity_at_entry": float(position["equity_at_entry"]),
                "bars_held": int(index - position["entry_index"]),
            }
        )
        del open_positions[symbol]
        return True

    for day in all_days:
        # -- 1. SGOV residual carry accrues on a separate ledger line --------
        if sgov_weight > 0.0:
            daily_return = sgov_returns.get(day)
            if daily_return is not None:
                sgov_carry += sgov_weight * previous_equity * daily_return

        # -- 2. exit checks strictly via evaluate_catalyst_exit ---------------
        for symbol in sorted(list(open_positions)):
            position = open_positions[symbol]
            index = bar_maps[symbol].get(day)
            if index is None or index <= position["entry_index"]:
                continue
            _evaluate_and_close(symbol, position, index)

        # -- 3. execute entries scheduled for this session (strict t+1) ------
        for entry in sorted(
            pending_entries.get(day, ()), key=lambda item: item["symbol"]
        ):
            symbol = entry["symbol"]
            if symbol in open_positions:
                continue
            if len(open_positions) >= entry["target_slots"]:
                continue
            bars = bars_by_symbol[symbol]
            index = bar_maps[symbol].get(day)
            if index is None or index != entry["entry_index"]:
                continue
            position = {
                "symbol": symbol,
                "catalyst_type": entry["catalyst_type"],
                "decision_time": entry["decision_time"],
                "entry_index": int(index),
                "entry_date": bars[index].timestamp,
                "entry_price": float(entry["entry_price"]),
                "entry_slippage_bps": float(entry["entry_slippage_bps"]),
                "quantity": float(entry["quantity"]),
                "notional_usd": float(entry["notional_usd"]),
                "spread_bps": float(entry["spread_bps"]),
                "hold_days_max": int(entry["hold_days_max"]),
                "trailing_stop_atr_mult": float(entry["trailing_stop_atr_mult"]),
                "peak_price": float(entry["entry_price"]),
                "equity_at_entry": float(entry["equity_at_entry"]),
                "event": entry["event"],
            }
            open_positions[symbol] = position
            slippage_observations.append(position["entry_slippage_bps"])
            # Conservative entry-bar exit check through evaluate_catalyst_exit.
            _evaluate_and_close(symbol, position, index)

        # -- 4. score today's PIT events and size the next-session entries ---
        todays_events = valid_events.get(day, [])
        if todays_events:
            by_symbol: dict[str, dict[str, Any]] = {}
            for event in todays_events:
                current = by_symbol.get(event["symbol"])
                if current is None or (
                    event["score"],
                    event["catalyst_type"],
                ) > (
                    current["score"],
                    current["catalyst_type"],
                ):
                    by_symbol[event["symbol"]] = event
            candidates: list[dict[str, Any]] = []
            expected_returns: dict[str, float] = {}
            for symbol in sorted(by_symbol):
                event = by_symbol[symbol]
                candidates.append(
                    {
                        "symbol": symbol,
                        "catalyst_type": event["catalyst_type"],
                        "score": event["score"],
                        "metadata": dict(event["metadata"]),
                    }
                )
                if event["expected_return"] is not None:
                    expected_returns[symbol] = float(event["expected_return"])
            covariance = _annualized_covariance(
                bars_by_symbol,
                tuple(by_symbol),
                day,
            )
            if covariance is None or len(expected_returns) == 0:
                continue
            equity_now = _equity_now(day)
            if equity_now <= 0.0:
                continue
            allocation = allocate_offensive_catalysts(
                equity=equity_now,
                candidates=candidates,
                expected_returns=expected_returns,
                covariance=covariance,
                intel_features=None,
                as_of=datetime(
                    day.year, day.month, day.day, 23, 59, tzinfo=timezone.utc
                ),
                sgov_symbol=CATALYST_SGOV_SYMBOL,
            )
            sgov_weight = float(allocation.sgov_weight)
            if allocation.slot_count == 0:
                continue
            invested = _invested_notional(day) / equity_now
            remaining = max(0.0, 1.0 - invested)
            requested = sum(
                allocation.weight_for(slot.symbol) for slot in allocation.slots
            )
            scale = min(1.0, remaining / requested) if requested > 0.0 else 0.0
            for slot in allocation.slots:
                symbol = slot.symbol
                if symbol in open_positions:
                    continue
                event = by_symbol.get(symbol)
                if event is None:
                    continue
                bars = bars_by_symbol[symbol]
                entry_index = _next_bar_index(bars, day)
                if entry_index is None:
                    continue
                spread = _spread(symbol)
                entry_slip = spread / 2.0 + CATALYST_ENTRY_SLIPPAGE_BPS
                raw_open = bars[entry_index].open
                entry_price = raw_open * (1.0 + entry_slip / _BPS_PER_UNIT)
                weight = allocation.weight_for(symbol) * scale
                notional = equity_now * weight
                if notional <= 0.0:
                    continue
                quantity = notional / entry_price
                pending_entries.setdefault(bars[entry_index].day, []).append(
                    {
                        "symbol": symbol,
                        "catalyst_type": event["catalyst_type"],
                        "decision_time": event["decision_time"],
                        "entry_index": int(entry_index),
                        "entry_price": float(entry_price),
                        "entry_slippage_bps": float(entry_slip),
                        "quantity": float(quantity),
                        "notional_usd": float(notional),
                        "spread_bps": float(spread),
                        "hold_days_max": int(event["hold_days_max"]),
                        "trailing_stop_atr_mult": float(
                            event["trailing_stop_atr_mult"]
                        ),
                        "target_slots": int(allocation.target_slots),
                        "equity_at_entry": float(equity_now),
                        "event": event,
                    }
                )

        # -- 5. mark-to-market trading equity (SGOV carry excluded) ----------
        equity_points.append((day, _equity_now(day)))
        previous_equity = equity_points[-1][1]

    # -- 6. force-close survivors at their final observed close --------------
    for symbol in sorted(list(open_positions)):
        position = open_positions[symbol]
        bars = bars_by_symbol[symbol]
        final_index = len(bars) - 1
        exit_slip = position["spread_bps"] / 2.0 + CATALYST_ENTRY_SLIPPAGE_BPS
        exit_price = bars[final_index].close * (1.0 - exit_slip / _BPS_PER_UNIT)
        gross = position["quantity"] * (exit_price - position["entry_price"])
        realized_pnl += gross
        slippage_observations.append(exit_slip)
        trades.append(
            {
                "symbol": symbol,
                "catalyst_type": position["catalyst_type"],
                "decision_time": position["decision_time"].isoformat(),
                "entry_date": position["entry_date"].isoformat(),
                "exit_date": bars[final_index].day.isoformat(),
                "entry_price": float(position["entry_price"]),
                "exit_price": float(exit_price),
                "quantity": float(position["quantity"]),
                "notional_usd": float(position["notional_usd"]),
                "gross_pnl_usd": float(gross),
                "net_pnl_usd": float(gross),
                "exit_reason": "end_of_replay",
                "reduce_only": True,
                "entry_slippage_bps": float(position["entry_slippage_bps"]),
                "exit_slippage_bps": float(exit_slip),
                "equity_at_entry": float(position["equity_at_entry"]),
                "bars_held": int(final_index - position["entry_index"]),
            }
        )
        del open_positions[symbol]

    if trades:
        equity_points.append((all_days[-1], capital + realized_pnl))
    final_equity = capital + realized_pnl

    daily_returns: list[float] = []
    if len(equity_points) >= 2:
        values = [point[1] for point in equity_points]
        for index in range(1, len(values)):
            if values[index - 1] > 0.0:
                daily_returns.append(values[index] / values[index - 1] - 1.0)
    if len(daily_returns) >= 2:
        std = float(np.std(daily_returns, ddof=1))
        sharpe = (
            float(np.mean(daily_returns)) / std * math.sqrt(252.0)
            if std > 0.0
            else 0.0
        )
    else:
        sharpe = 0.0

    peak = -math.inf
    max_drawdown = 0.0
    for _day, equity in equity_points:
        peak = max(peak, equity)
        if peak > 0.0:
            max_drawdown = max(max_drawdown, 1.0 - equity / peak)

    per_trade = [float(trade["net_pnl_usd"]) for trade in trades]
    exit_days = [trade["exit_date"] for trade in trades]
    ci_low, ci_high, _mean, _p_positive = day_blocked_bootstrap_ci(
        per_trade,
        exit_days,
        seed=seed,
        resamples=bootstrap_resamples,
    )
    trading_pnl = float(sum(per_trade))
    mean_slippage = (
        float(np.mean(slippage_observations)) if slippage_observations else 0.0
    )
    window_days = (all_days[-1] - all_days[0]).days
    significance = _significance(len(trades), MIN_CATALYST_EVENTS, ci_low)

    warnings: list[str] = list(_DEFAULT_UNPROVEN)
    warnings.append(
        "SGOV carry is tracked on a separate ledger line and excluded from "
        "trading PnL, drawdown, Sharpe and the bootstrap CI."
    )
    if len(trades) < MIN_CATALYST_EVENTS:
        warnings.append(
            f"replay_events={len(trades)} < {MIN_CATALYST_EVENTS}: replay CI "
            "is insufficient evidence for a live-capital decision."
        )
    if window_days < MIN_CATALYST_REPLAY_DAYS:
        warnings.append(
            f"Replay window covers {window_days} days; the 2-year Alpaca "
            f"contract requires at least {MIN_CATALYST_REPLAY_DAYS} days."
        )
    if data.data_provenance == _SYNTHETIC_PROVENANCE:
        warnings.insert(0, _SYNTHETIC_CANNOT_GRADUATE)

    return AlpacaCatalystReplayReport(
        data_provenance=data.data_provenance,
        real_market_verified=data.data_provenance == _REAL_PROVENANCE,
        replay_events=len(trades),
        pit_violations_blocked=pit_violations,
        banned_symbol_blocks=banned_blocks,
        trading_net_pnl_usd=trading_pnl,
        sgov_carry_usd=float(sgov_carry),
        mean_slippage_bps=mean_slippage,
        max_drawdown=max_drawdown,
        replay_ci_low=ci_low,
        replay_ci_high=ci_high,
        significance=significance,
        what_remains_unproven=tuple(warnings),
        graduation_fields={
            "replay_events": len(trades),
            "replay_ci_low": ci_low,
        },
        trades=tuple(trades),
        universe_filter_blocks=universe_blocks,
        invalid_event_blocks=invalid_blocks,
        missing_bars_blocks=missing_bars_blocks,
        window_start=min(
            (bars[0].timestamp for bars in bars_by_symbol.values()),
        ).isoformat(),
        window_end=max(
            (bars[-1].timestamp for bars in bars_by_symbol.values()),
        ).isoformat(),
        window_days=int(window_days),
        equity_start_usd=float(capital),
        equity_end_usd=float(final_equity),
        sharpe_annualized=float(sharpe),
    )


# ---------------------------------------------------------------------------
# Combined report + graduation-gate bridge
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class W7ReplaysReport:
    hl_tsmom: HlTsmomReplayReport
    alpaca_catalyst: AlpacaCatalystReplayReport
    data_provenance: str
    real_market_verified: bool
    generated_at: str
    what_remains_unproven: tuple[str, ...] = ()
    reproducibility_sha256: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.hl_tsmom, HlTsmomReplayReport):
            raise TypeError("hl_tsmom must be an HlTsmomReplayReport")
        if not isinstance(self.alpaca_catalyst, AlpacaCatalystReplayReport):
            raise TypeError("alpaca_catalyst must be an AlpacaCatalystReplayReport")
        provenance = _validate_provenance(self.data_provenance)
        if (
            self.hl_tsmom.data_provenance == _SYNTHETIC_PROVENANCE
            or self.alpaca_catalyst.data_provenance == _SYNTHETIC_PROVENANCE
        ):
            provenance = _SYNTHETIC_PROVENANCE
        verified = bool(self.real_market_verified)
        if provenance == _SYNTHETIC_PROVENANCE:
            verified = False
        if not (
            self.hl_tsmom.real_market_verified
            and self.alpaca_catalyst.real_market_verified
        ):
            verified = False
        warnings = tuple(str(item) for item in self.what_remains_unproven)
        if provenance == _SYNTHETIC_PROVENANCE and _SYNTHETIC_CANNOT_GRADUATE not in warnings:
            warnings = (_SYNTHETIC_CANNOT_GRADUATE, *warnings)
        object.__setattr__(self, "data_provenance", provenance)
        object.__setattr__(self, "real_market_verified", verified)
        object.__setattr__(self, "what_remains_unproven", warnings)
        expected = compute_reproducibility_sha256(self._stable_payload())
        if not self.reproducibility_sha256:
            object.__setattr__(self, "reproducibility_sha256", expected)
        elif self.reproducibility_sha256 != expected:
            raise ValueError("reproducibility_sha256 does not match payload")

    def _stable_payload(self) -> dict[str, Any]:
        payload = self.to_dict()
        payload.pop("generated_at", None)
        payload.pop("reproducibility_sha256", None)
        return payload

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": W7_REPLAYS_SCHEMA_VERSION,
            "generated_at": self.generated_at,
            "data_provenance": self.data_provenance,
            "real_market_verified": self.real_market_verified,
            "hl_tsmom": self.hl_tsmom.to_dict(),
            "alpaca_catalyst": self.alpaca_catalyst.to_dict(),
            "what_remains_unproven": list(self.what_remains_unproven),
            "reproducibility_sha256": self.reproducibility_sha256,
        }

    def to_graduation_inputs(self) -> dict[str, dict[str, Any]]:
        """Metrics consumable by ``ops/graduation_gate.py``.

        Only real-market-verified replays are submitted; synthetic fixtures are
        omitted so every engine remains ``CONTINUE_PAPER``.  ``live_paper_round_trips``
        is pinned to 0 because this module has no live-paper evidence, which keeps
        the graduation gate in paper mode.
        """
        engines: dict[str, dict[str, Any]] = {}
        if self.hl_tsmom.real_market_verified:
            engines["2B"] = {
                "replay_ci_low": self.hl_tsmom.replay_ci_low,
                "replay_completed": bool(self.hl_tsmom.replay_completed),
                "live_paper_round_trips": 0,
                "net_expectancy": float(self.hl_tsmom.net_expectancy_usd),
                "max_drawdown": float(self.hl_tsmom.max_drawdown),
            }
        if self.alpaca_catalyst.real_market_verified:
            engines["3"] = {
                "replay_events": int(self.alpaca_catalyst.replay_events),
                "replay_ci_low": self.alpaca_catalyst.replay_ci_low,
                "live_paper_round_trips": 0,
                "days_observed": int(self.alpaca_catalyst.window_days),
                "slippage_bps": float(self.alpaca_catalyst.mean_slippage_bps),
                "net_pnl_usd": float(self.alpaca_catalyst.trading_net_pnl_usd),
            }
        return engines


def build_w7_replays_report(
    *,
    hl_dataset: HlDataset,
    alpaca_dataset: AlpacaDataset,
    hl_capital_usd: float = HL_CAPITAL_USD_DEFAULT,
    alpaca_equity_usd: float = ALPACA_EQUITY_USD_DEFAULT,
    seed: int = DEFAULT_SEED,
    bootstrap_resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    now: datetime | None = None,
) -> W7ReplaysReport:
    """Run both replays and assemble the combined, hash-addressed report."""
    hl_report = run_hl_tsmom_replay(
        hl_dataset,
        sleeve_capital_usd=hl_capital_usd,
        seed=seed,
        bootstrap_resamples=bootstrap_resamples,
    )
    catalyst_report = run_alpaca_catalyst_replay(
        alpaca_dataset,
        equity_usd=alpaca_equity_usd,
        seed=seed,
        bootstrap_resamples=bootstrap_resamples,
    )
    stamp = now or datetime.now(timezone.utc).replace(microsecond=0)
    combined_provenance = (
        _REAL_PROVENANCE
        if hl_report.data_provenance == _REAL_PROVENANCE
        and catalyst_report.data_provenance == _REAL_PROVENANCE
        else _SYNTHETIC_PROVENANCE
    )
    warnings: list[str] = []
    if hl_report.data_provenance == _SYNTHETIC_PROVENANCE:
        warnings.append(
            "Engine 2B replay used a synthetic fixture; supply --hl-data or "
            "--fetch-hl-live real 1-year history before treating it as evidence."
        )
    if catalyst_report.data_provenance == _SYNTHETIC_PROVENANCE:
        warnings.append(
            "Engine 3 replay used a synthetic fixture; supply --alpaca-data "
            "real 2-year PIT history before treating it as evidence."
        )
    warnings.extend(hl_report.what_remains_unproven)
    warnings.extend(catalyst_report.what_remains_unproven)
    # Preserve order while removing duplicate strings.
    deduped = tuple(dict.fromkeys(warnings))
    return W7ReplaysReport(
        hl_tsmom=hl_report,
        alpaca_catalyst=catalyst_report,
        data_provenance=combined_provenance,
        real_market_verified=(
            hl_report.real_market_verified and catalyst_report.real_market_verified
        ),
        generated_at=stamp.isoformat(),
        what_remains_unproven=deduped,
    )


def render_markdown(report: W7ReplaysReport) -> str:
    """Deterministic human-readable summary with the canonical hash."""
    hl = report.hl_tsmom
    catalyst = report.alpaca_catalyst
    lines = [
        "# Wave 7 — Historical Causal Replay Report (SPEC-W7-06c)",
        "",
        f"- generated_at: `{report.generated_at}`",
        f"- reproducibility_sha256: `{report.reproducibility_sha256}`",
        f"- data_provenance: `{report.data_provenance}`",
        f"- real_market_verified: `{report.real_market_verified}`",
        "",
        "## Engine 2B — Hyperliquid 1-yr TSMOM",
        "",
        f"- coins: {', '.join(hl.coins)}",
        f"- window: `{hl.window_start}` -> `{hl.window_end}` ({hl.window_days} days)",
        f"- trades: {hl.trade_count} | net expectancy: ${hl.net_expectancy_usd:.2f}",
        f"- net return: {hl.net_return_pct:.2f}% | max drawdown: {hl.max_drawdown:.2%}",
        f"- Sharpe (annualized): {hl.sharpe_annualized:.2f}",
        f"- replay CI 95%: [{hl.replay_ci_low}, {hl.replay_ci_high}]",
        f"- replay_completed: `{hl.replay_completed}` | significance: `{hl.significance}`",
        f"- crowding skips: {hl.crowding_skips} | taker stop exits: {hl.taker_stop_exits}",
        "",
        "## Engine 3 — Alpaca 2-yr concentrated catalysts",
        "",
        f"- window: `{catalyst.window_start}` -> `{catalyst.window_end}` ({catalyst.window_days} days)",
        f"- replay_events: {catalyst.replay_events}",
        f"- trading net PnL: ${catalyst.trading_net_pnl_usd:.2f}",
        f"- SGOV carry (separate): ${catalyst.sgov_carry_usd:.2f}",
        f"- mean slippage: {catalyst.mean_slippage_bps:.2f} bps",
        f"- max drawdown: {catalyst.max_drawdown:.2%}",
        f"- replay CI 95%: [{catalyst.replay_ci_low}, {catalyst.replay_ci_high}]",
        f"- PIT violations blocked: {catalyst.pit_violations_blocked}",
        f"- banned symbol blocks: {catalyst.banned_symbol_blocks}",
        f"- significance: `{catalyst.significance}`",
        "",
        "## What remains unproven",
        "",
    ]
    for item in report.what_remains_unproven:
        lines.append(f"- {item}")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Manual-only read-only Hyperliquid history fetcher
# ---------------------------------------------------------------------------


_HL_RATE_LIMIT_SLEEP_S = 0.45
_HL_MAX_429_RETRIES = 5


def _default_hl_transport(
    url: str,
    payload: Mapping[str, Any],
    timeout: float,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """Stdlib POST to the single read-only information endpoint (manual CLI)."""
    body = json.dumps(dict(payload), separators=(",", ":")).encode("utf-8")
    for attempt in range(_HL_MAX_429_RETRIES + 1):
        if _HL_RATE_LIMIT_SLEEP_S > 0:
            sleep_fn(_HL_RATE_LIMIT_SLEEP_S)
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                raw = response.read()
            return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < _HL_MAX_429_RETRIES:
                backoff = min(16.0, float(2**attempt))
                sleep_fn(backoff)
                continue
            raise
    raise ReplayDataError("Hyperliquid transport exhausted 429 retries")


def validate_hl_info_request(
    url: str, payload: Mapping[str, Any]
) -> dict[str, Any]:
    """Allow-list one read-only Hyperliquid ``/info`` request or raise.

    Only ``candleSnapshot`` and ``fundingHistory`` are accepted.  Any other
    URL, request type or signing/exchange key is rejected before transport.
    ``candleSnapshot`` uses the documented nested ``req`` object; a flat form
    is also accepted for compatibility and normalized to the nested form.
    """
    if url != HL_INFO_URL:
        raise ValueError(
            f"Hyperliquid history fetch is allow-listed to {HL_INFO_URL!r}; "
            f"refusing {url!r}"
        )
    if not isinstance(payload, Mapping):
        raise ValueError("Hyperliquid info payload must be an object")
    forbidden_keys = frozenset(
        {
            "action",
            "signature",
            "nonce",
            "privateKey",
            "vaultAddress",
            "orders",
            "order",
            "cancel",
            "exchange",
        }
    )
    offenders = forbidden_keys.intersection(str(key) for key in payload)
    if offenders:
        raise ValueError(
            "Hyperliquid info payload contains forbidden write/signing keys: "
            + ", ".join(sorted(offenders))
        )
    request_type = payload.get("type")
    if request_type not in HL_ALLOWED_INFO_TYPES:
        raise ValueError(
            "Hyperliquid history fetch only allows type in "
            f"{sorted(HL_ALLOWED_INFO_TYPES)}; refusing {request_type!r}"
        )

    def _window(source: Mapping[str, Any], label: str) -> dict[str, Any]:
        nested_offenders = forbidden_keys.intersection(str(key) for key in source)
        if nested_offenders:
            raise ValueError(
                f"Hyperliquid {label} contains forbidden write/signing keys: "
                + ", ".join(sorted(nested_offenders))
            )
        coin = source.get("coin")
        if not isinstance(coin, str) or not coin.strip():
            raise ValueError(f"Hyperliquid {label} requires a coin")
        for key in ("startTime", "endTime"):
            value = source.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"Hyperliquid {label} {key} must be a positive int (ms)")
        if int(source["startTime"]) >= int(source["endTime"]):
            raise ValueError(f"{label} startTime must be strictly below endTime")
        normalized: dict[str, Any] = {
            "coin": coin.strip().upper(),
            "startTime": int(source["startTime"]),
            "endTime": int(source["endTime"]),
        }
        if "interval" in source:
            interval = source["interval"]
            if not isinstance(interval, str) or not interval.strip():
                raise ValueError(f"Hyperliquid {label} interval must be a string")
            normalized["interval"] = interval.strip()
        return normalized

    if request_type == "fundingHistory":
        allowed_keys = {"type", "coin", "startTime", "endTime"}
        unknown = set(str(key) for key in payload).difference(allowed_keys)
        if unknown:
            raise ValueError(
                "Hyperliquid info payload contains unsupported keys: "
                + ", ".join(sorted(unknown))
            )
        normalized_flat = _window(payload, "fundingHistory")
        return {"type": "fundingHistory", **normalized_flat}

    # candleSnapshot: documented request nests the window under ``req``.
    if "req" in payload:
        allowed_keys = {"type", "req"}
        unknown = set(str(key) for key in payload).difference(allowed_keys)
        if unknown:
            raise ValueError(
                "Hyperliquid candleSnapshot payload contains unsupported keys: "
                + ", ".join(sorted(unknown))
            )
        req = payload["req"]
        if not isinstance(req, Mapping):
            raise ValueError("Hyperliquid candleSnapshot req must be an object")
        unknown_nested = set(str(key) for key in req).difference(
            {"coin", "startTime", "endTime", "interval"}
        )
        if unknown_nested:
            raise ValueError(
                "Hyperliquid candleSnapshot req contains unsupported keys: "
                + ", ".join(sorted(unknown_nested))
            )
        normalized_req = _window(req, "candleSnapshot")
        if "interval" not in normalized_req:
            raise ValueError("Hyperliquid candleSnapshot req requires an interval")
        return {"type": "candleSnapshot", "req": normalized_req}

    allowed_keys = {"type", "coin", "startTime", "endTime", "interval"}
    unknown = set(str(key) for key in payload).difference(allowed_keys)
    if unknown:
        raise ValueError(
            "Hyperliquid info payload contains unsupported keys: "
            + ", ".join(sorted(unknown))
        )
    normalized_flat = _window(payload, "candleSnapshot")
    if "interval" not in normalized_flat:
        raise ValueError("Hyperliquid candleSnapshot requires an interval")
    return {"type": "candleSnapshot", "req": normalized_flat}


def _hl_candles_to_bars(records: Any, coin: str) -> tuple[DailyBar, ...]:
    if not isinstance(records, (list, tuple)) or not records:
        raise ReplayDataError(f"candleSnapshot returned no candles for {coin}")
    bars: list[DailyBar] = []
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            raise ReplayDataError(
                f"candleSnapshot[{coin}][{index}] must be an object"
            )
        stamp = _bar_timestamp(
            record.get("t", record.get("time")),
            f"candleSnapshot[{coin}][{index}].t",
        )
        bars.append(
            DailyBar(
                timestamp=stamp,
                open=_market_float(record.get("o", record.get("open")), "open"),
                high=_market_float(record.get("h", record.get("high")), "high"),
                low=_market_float(record.get("l", record.get("low")), "low"),
                close=_market_float(record.get("c", record.get("close")), "close"),
            )
        )
    for bar in bars:
        if (
            bar.open <= 0.0
            or bar.high <= 0.0
            or bar.low <= 0.0
            or bar.close <= 0.0
            or bar.high < bar.low
        ):
            raise ReplayDataError(f"candleSnapshot returned an invalid bar for {coin}")
    return tuple(bars)


def _decode_hl_response(response: Any, request_type: str) -> list[Any]:
    if isinstance(response, (bytes, str)):
        try:
            response = json.loads(
                response.decode("utf-8")
                if isinstance(response, bytes)
                else response
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ReplayDataError(
                f"{request_type} returned invalid JSON"
            ) from exc
    if not isinstance(response, (list, tuple)):
        raise ReplayDataError(f"{request_type} response must be a list")
    return list(response)


def _hl_record_stamp(record: Any, request_type: str) -> int:
    if not isinstance(record, Mapping):
        raise ReplayDataError(f"{request_type} records must be objects")
    key = "t" if request_type == "candleSnapshot" else "time"
    value = record.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ReplayDataError(
            f"{request_type} record {key} must be a positive int (ms)"
        )
    return value


def _fetch_hl_pages(
    caller: Transport,
    *,
    coin: str,
    start_ms: int,
    end_ms: int,
    request_type: str,
    timeout: float,
) -> list[Any]:
    """Read every allow-listed page of one HL time-range request.

    Hyperliquid caps time-range responses at 500 records, so hourly funding
    over a year requires pagination.  The function refuses to silently
    truncate: a stalled or over-long pagination raises.
    """
    merged: dict[int, Mapping[str, Any]] = {}
    cursor = int(start_ms)
    for _page in range(64):
        if cursor >= end_ms:
            break
        if request_type == "candleSnapshot":
            raw_payload: dict[str, Any] = {
                "type": "candleSnapshot",
                "req": {
                    "coin": coin,
                    "startTime": cursor,
                    "endTime": int(end_ms),
                    "interval": "1d",
                },
            }
        else:
            raw_payload = {
                "type": "fundingHistory",
                "coin": coin,
                "startTime": cursor,
                "endTime": int(end_ms),
            }
        payload = validate_hl_info_request(HL_INFO_URL, raw_payload)
        response = _decode_hl_response(
            caller(HL_INFO_URL, payload, timeout), request_type
        )
        if not response:
            break
        max_stamp = 0
        new_records = 0
        for record in response:
            stamp = _hl_record_stamp(record, request_type)
            if stamp not in merged:
                merged[stamp] = dict(record)
                new_records += 1
            max_stamp = max(max_stamp, stamp)
        if new_records == 0:
            # Hyperliquid can echo the current in-progress bar (whose open
            # timestamp precedes ``cursor``) once pagination has already
            # reached the final interval before ``end_ms``; reject any
            # mid-range stall so history is never silently truncated.
            interval_ms = (
                86_400_000 if request_type == "candleSnapshot" else 3_600_000
            )
            if _page > 0 and merged and (end_ms - max_stamp) <= interval_ms:
                break
            raise ReplayDataError(
                f"{request_type} pagination did not advance for {coin}"
            )
        if max_stamp < cursor:
            raise ReplayDataError(
                f"{request_type} pagination did not advance for {coin}"
            )
        cursor = max_stamp + 1
        if len(merged) >= 50_000:
            raise ReplayDataError(
                f"{request_type} pagination exceeded the safety record cap"
            )
    else:
        raise ReplayDataError(
            f"{request_type} pagination exceeded 64 pages for {coin}"
        )
    if not merged:
        raise ReplayDataError(f"{request_type} returned no records for {coin}")
    return [merged[stamp] for stamp in sorted(merged)]


def fetch_hl_live_history(
    *,
    coins: Sequence[str] = HL_LIVE_COINS,
    start: datetime,
    end: datetime,
    transport: Transport | None = None,
    timeout: float = 30.0,
) -> HlDataset:
    """Manual-only read-only 1-year Hyperliquid history backfill.

    Never called by pytest.  Refuses any non-``/info`` URL, any request type
    other than ``candleSnapshot``/``fundingHistory`` and any signing key.  An
    injectable ``transport`` keeps unit tests hermetic.
    """
    begin = _bar_timestamp(start, "start")
    finish = _bar_timestamp(end, "end")
    if begin >= finish:
        raise ValueError("start must be strictly before end")
    if isinstance(coins, (str, bytes)):
        raise TypeError("coins must be a sequence of coin strings")
    normalized: list[str] = []
    for coin in coins:
        if not isinstance(coin, str) or not coin.strip():
            raise ValueError("coins must contain non-empty strings")
        normalized.append(coin.strip().upper())
    if not normalized:
        raise ValueError("coins must not be empty")
    caller = transport or _default_hl_transport
    start_ms = int(begin.timestamp() * 1000)
    end_ms = int(finish.timestamp() * 1000)

    dataset: dict[str, tuple[DailyBar, ...]] = {}
    for coin in normalized:
        candle_records = _fetch_hl_pages(
            caller,
            coin=coin,
            start_ms=start_ms,
            end_ms=end_ms,
            request_type="candleSnapshot",
            timeout=timeout,
        )
        bars = _hl_candles_to_bars(candle_records, coin)

        funding_records = _fetch_hl_pages(
            caller,
            coin=coin,
            start_ms=start_ms,
            end_ms=end_ms,
            request_type="fundingHistory",
            timeout=timeout,
        )
        daily_funding = _funding_series_to_daily(
            funding_records, "fundingHistory"
        )
        enriched: list[DailyBar] = []
        for bar in bars:
            if bar.day in daily_funding:
                enriched.append(
                    replace(
                        bar,
                        funding_apr=daily_funding[bar.day] * _HOURS_PER_YEAR,
                    )
                )
            else:
                # Missing funding stays missing; the replay fails closed.
                enriched.append(bar)
        dataset[coin] = tuple(enriched)

    checksum_payload = {
        coin: [
            {
                "timestamp": bar.timestamp.isoformat(),
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "funding_apr": bar.funding_apr,
            }
            for bar in bars
        ]
        for coin, bars in dataset.items()
    }
    return HlDataset(
        coins=dataset,
        data_provenance=_REAL_PROVENANCE,
        source={
            "endpoint": HL_INFO_URL,
            "request_types": sorted(HL_ALLOWED_INFO_TYPES),
            "coins": sorted(dataset),
            "start": begin.isoformat(),
            "end": finish.isoformat(),
            "checksum_sha256": hashlib.sha256(
                _canonical_json(checksum_payload).encode("utf-8")
            ).hexdigest(),
            "manual_only": True,
            "cost_usd": 0.0,
        },
    )


# ---------------------------------------------------------------------------
# Deterministic synthetic fixtures (offline self-check only)
# ---------------------------------------------------------------------------


def build_synthetic_hl_dataset(
    *, seed: int = DEFAULT_SEED, days: int = 365
) -> HlDataset:
    """Build a deterministic synthetic 1-year HL fixture (never real evidence)."""
    if isinstance(days, bool) or not isinstance(days, int) or days < 90:
        raise ValueError("days must be an integer >= 90")
    rng = np.random.default_rng(int(seed))
    start_day = date(2025, 1, 1)
    anchors = {"BTC": 60_000.0, "ETH": 3_000.0, "SOL": 150.0, "HYPE": 30.0}
    coins: dict[str, tuple[DailyBar, ...]] = {}
    for offset, coin in enumerate(HL_LIVE_COINS):
        drift = 0.0006 * np.sin(
            np.arange(days) * 2.0 * math.pi / 90.0 + offset
        )
        vol = 0.022 + 0.004 * offset
        returns = drift + vol * rng.normal(size=days)
        closes = anchors[coin] * np.exp(np.cumsum(returns))
        opens = np.empty(days)
        opens[0] = anchors[coin]
        opens[1:] = closes[:-1] * (1.0 + 0.0005 * rng.normal(size=days - 1))
        highs = np.maximum(opens, closes) * (
            1.0 + np.abs(rng.normal(0.0, 0.006, size=days))
        )
        lows = np.minimum(opens, closes) * (
            1.0 - np.abs(rng.normal(0.0, 0.006, size=days))
        )
        funding_apr = 0.08 + 0.40 * np.sin(
            np.arange(days) * 2.0 * math.pi / 75.0 + offset * 1.7
        ) + 0.05 * rng.normal(size=days)
        spread = 1.5 + 0.5 * np.abs(rng.normal(size=days))
        bars = tuple(
            DailyBar(
                timestamp=datetime(
                    start_day.year,
                    start_day.month,
                    start_day.day,
                    tzinfo=timezone.utc,
                )
                + timedelta(days=index),
                open=float(max(opens[index], 1e-9)),
                high=float(max(highs[index], max(opens[index], closes[index]))),
                low=float(
                    min(lows[index], min(opens[index], closes[index]))
                ),
                close=float(max(closes[index], 1e-9)),
                funding_apr=float(funding_apr[index]),
                spread_bps=float(spread[index]),
            )
            for index in range(days)
        )
        coins[coin] = bars
    return HlDataset(
        coins=coins,
        data_provenance=_SYNTHETIC_PROVENANCE,
        source={"fixture": "w7_06c_hl_synthetic", "seed": int(seed)},
    )


def build_synthetic_alpaca_dataset(
    *, seed: int = DEFAULT_SEED, sessions: int = 520
) -> AlpacaDataset:
    """Build a deterministic synthetic 2-year PIT catalyst fixture."""
    if isinstance(sessions, bool) or not isinstance(sessions, int) or sessions < 120:
        raise ValueError("sessions must be an integer >= 120")
    rng = np.random.default_rng(int(seed))
    start_day = date(2024, 12, 2)
    trading_days: list[date] = []
    cursor = start_day
    while len(trading_days) < sessions:
        if cursor.weekday() < 5:
            trading_days.append(cursor)
        cursor += timedelta(days=1)

    tradable = ("MID1", "MID2", "MID3", "MID4", "MID5", "MID6", "MID7", "MID8")
    banned = ("TLT", "IEF", "LQD", "HYG", "PSQ", "SQQQ")
    universe: dict[str, dict[str, Any]] = {}
    bars: dict[str, tuple[DailyBar, ...]] = {}
    for offset, symbol in enumerate((*tradable, *banned)):
        drift = 0.0002 + 0.0001 * np.sin(np.arange(sessions) / 40.0 + offset)
        vol = 0.022 + 0.0015 * offset
        returns = drift + vol * rng.normal(size=sessions)
        closes = 25.0 * np.exp(np.cumsum(returns))
        opens = np.empty(sessions)
        opens[0] = 25.0
        opens[1:] = closes[:-1] * (1.0 + 0.001 * rng.normal(size=sessions - 1))
        highs = np.maximum(opens, closes) * (
            1.0 + np.abs(rng.normal(0.0, 0.008, size=sessions))
        )
        lows = np.minimum(opens, closes) * (
            1.0 - np.abs(rng.normal(0.0, 0.008, size=sessions))
        )
        bars[symbol] = tuple(
            DailyBar(
                timestamp=datetime.combine(
                    trading_days[index], datetime.min.time(), tzinfo=timezone.utc
                ),
                open=float(max(opens[index], 1e-9)),
                high=float(max(highs[index], max(opens[index], closes[index]))),
                low=float(min(lows[index], min(opens[index], closes[index]))),
                close=float(max(closes[index], 1e-9)),
                spread_bps=8.0,
            )
            for index in range(sessions)
        )
        universe[symbol] = {
            "market_cap_usd": 1_500_000_000.0 + 10_000_000.0 * offset,
            "price": float(closes[-1]),
            "adv_usd": 8_000_000.0,
            "quoted_spread_bps": 8.0,
            "asset_class": "equity",
        }

    sgov_returns = 0.00019 + 0.00001 * rng.normal(size=sessions)
    sgov_closes = np.cumprod(1.0 + sgov_returns) * 100.0
    sgov_bars = tuple(
        DailyBar(
            timestamp=datetime.combine(
                trading_days[index], datetime.min.time(), tzinfo=timezone.utc
            ),
            open=float(sgov_closes[index] / (1.0 + sgov_returns[index])),
            high=float(sgov_closes[index]),
            low=float(sgov_closes[index] / (1.0 + sgov_returns[index])),
            close=float(sgov_closes[index]),
            spread_bps=1.0,
        )
        for index in range(sessions)
    )

    catalyst_types = ("form4_cluster", "pead", "material_8k")
    events: list[dict[str, Any]] = []
    for index in range(96):
        symbol = tradable[index % len(tradable)]
        decision_index = 40 + index * 4
        if decision_index >= sessions - 12:
            break
        decision_day = trading_days[decision_index]
        decision_time = datetime.combine(
            decision_day, datetime.min.time(), tzinfo=timezone.utc
        ) + timedelta(hours=20, minutes=30)
        catalyst_type = catalyst_types[index % 3]
        metadata: dict[str, float] = {"intel:s1_signed_conviction": 0.45}
        if catalyst_type == "form4_cluster":
            metadata["intel:insider_cluster_usd_pct_mcap"] = 0.0035
        elif catalyst_type == "pead":
            metadata["intel:pead_gap_z"] = 2.2
        else:
            metadata["intel:digest_signed_score"] = 0.55
        events.append(
            {
                "symbol": symbol,
                "catalyst_type": catalyst_type,
                "decision_time": decision_time.isoformat(),
                "available_at": (
                    decision_time - timedelta(hours=2)
                ).isoformat(),
                "hold_days_min": 2,
                "hold_days_max": 6 + (index % 8),
                "trailing_stop_atr_mult": 2.5 if index % 2 else 2.0,
                "expected_return": 0.025 + 0.001 * (index % 10),
                "score": 0.5 + 0.01 * (index % 20),
                "metadata": metadata,
            }
        )
    # Adversarial-but-expected violations: banned symbols and PIT leaks.
    for extra_index, symbol in enumerate(banned):
        decision_day = trading_days[60 + extra_index * 5]
        decision_time = datetime.combine(
            decision_day, datetime.min.time(), tzinfo=timezone.utc
        ) + timedelta(hours=20)
        metadata = {"intel:insider_cluster_usd_pct_mcap": 0.01}
        events.append(
            {
                "symbol": symbol,
                "catalyst_type": "form4_cluster",
                "decision_time": decision_time.isoformat(),
                "available_at": (decision_time - timedelta(hours=1)).isoformat(),
                "hold_days_min": 2,
                "hold_days_max": 8,
                "trailing_stop_atr_mult": 2.5,
                "expected_return": 0.05,
                "score": 0.9,
                "metadata": metadata,
            }
        )
    for leak_index in range(2):
        decision_day = trading_days[100 + leak_index * 10]
        decision_time = datetime.combine(
            decision_day, datetime.min.time(), tzinfo=timezone.utc
        ) + timedelta(hours=20)
        metadata = {"intel:pead_gap_z": 3.0}
        events.append(
            {
                "symbol": tradable[leak_index],
                "catalyst_type": "pead",
                "decision_time": decision_time.isoformat(),
                "available_at": (decision_time + timedelta(days=1)).isoformat(),
                "hold_days_min": 2,
                "hold_days_max": 8,
                "trailing_stop_atr_mult": 2.5,
                "expected_return": 0.20,
                "score": 1.0,
                "metadata": metadata,
            }
        )
    events.append(
        {
            "symbol": tradable[0],
            "catalyst_type": "pead",
            "decision_time": datetime(
                2025, 6, 2, 20, 0, tzinfo=timezone.utc
            ).isoformat(),
            "available_at": "2025-06-02T18:00:00",  # naive: must be rejected
            "hold_days_min": 2,
            "hold_days_max": 8,
            "trailing_stop_atr_mult": 2.5,
            "expected_return": 0.20,
            "score": 1.0,
            "metadata": {"intel:pead_gap_z": 3.0},
        }
    )
    events.sort(key=lambda event: (event["decision_time"], event["symbol"]))
    return AlpacaDataset(
        events=tuple(events),
        bars=bars,
        sgov_bars=sgov_bars,
        universe=universe,
        data_provenance=_SYNTHETIC_PROVENANCE,
        source={"fixture": "w7_06c_alpaca_synthetic", "seed": int(seed)},
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Historical causal replay CLI for Engine 2B (1-yr Hyperliquid "
            "TSMOM) and Engine 3 (2-yr Alpaca catalysts). Offline by default; "
            "the only network path is the manual read-only --fetch-hl-live flag."
        )
    )
    parser.add_argument(
        "--synthetic-fixture",
        action="store_true",
        help=(
            "Deterministic offline self-check. Stamps data_provenance="
            "synthetic_fixture and real_market_verified=false."
        ),
    )
    parser.add_argument("--hl-data", default=None, help="Hyperliquid replay JSON")
    parser.add_argument("--alpaca-data", default=None, help="Alpaca replay JSON")
    parser.add_argument(
        "--fetch-hl-live",
        action="store_true",
        help=(
            "Manual-only read-only 1-year Hyperliquid backfill via the "
            "allow-listed POST https://api.hyperliquid.xyz/info endpoint."
        ),
    )
    parser.add_argument("--output-json", default=None)
    parser.add_argument("--output-md", default=None)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument(
        "--hl-capital-usd", type=float, default=HL_CAPITAL_USD_DEFAULT
    )
    parser.add_argument(
        "--alpaca-equity-usd", type=float, default=ALPACA_EQUITY_USD_DEFAULT
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    modes = sum(
        bool(flag)
        for flag in (args.synthetic_fixture, args.hl_data, args.fetch_hl_live)
    )
    if modes > 1:
        print(
            "[w7-replays] BLOCKED: choose exactly one HL source "
            "(--synthetic-fixture, --hl-data or --fetch-hl-live).",
            file=sys.stderr,
        )
        return 2
    if not (
        args.synthetic_fixture
        or args.hl_data
        or args.fetch_hl_live
        or args.alpaca_data
    ):
        print(
            "[w7-replays] BLOCKED: no replay source. Pass --synthetic-fixture "
            "for the offline self-check, or --hl-data / --alpaca-data / "
            "--fetch-hl-live for real history.",
            file=sys.stderr,
        )
        return 2
    if args.synthetic_fixture and args.alpaca_data:
        print(
            "[w7-replays] BLOCKED: --synthetic-fixture cannot be combined "
            "with --alpaca-data.",
            file=sys.stderr,
        )
        return 2
    try:
        if args.synthetic_fixture:
            hl_dataset = build_synthetic_hl_dataset(seed=args.seed)
        elif args.hl_data:
            hl_dataset = load_hl_dataset(args.hl_data)
        else:
            print(
                "[w7-replays] MANUAL ONLY: read-only POST "
                f"{HL_INFO_URL} (candleSnapshot/fundingHistory), zero signing, "
                "$0.00.",
                file=sys.stderr,
            )
            end = datetime.now(timezone.utc).replace(microsecond=0)
            hl_dataset = fetch_hl_live_history(
                coins=HL_LIVE_COINS,
                start=end - timedelta(days=365),
                end=end,
            )
        if args.alpaca_data:
            alpaca_dataset = load_alpaca_dataset(args.alpaca_data)
        else:
            alpaca_dataset = build_synthetic_alpaca_dataset(seed=args.seed + 1)
        report = build_w7_replays_report(
            hl_dataset=hl_dataset,
            alpaca_dataset=alpaca_dataset,
            hl_capital_usd=args.hl_capital_usd,
            alpaca_equity_usd=args.alpaca_equity_usd,
            seed=args.seed,
        )
    except (ReplayDataError, ValueError) as exc:
        print(f"[w7-replays] BLOCKED: {exc}", file=sys.stderr)
        return 2

    if args.output_json:
        path = Path(args.output_json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(report.to_dict(), indent=2, sort_keys=True, allow_nan=False)
            + "\n",
            encoding="utf-8",
        )
    if args.output_md:
        path = Path(args.output_md)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_markdown(report), encoding="utf-8")

    hl = report.hl_tsmom
    catalyst = report.alpaca_catalyst
    print(f"[w7-replays] reproducibility_sha256={report.reproducibility_sha256}")
    print(
        f"[w7-replays] provenance={report.data_provenance} "
        f"real_market_verified={report.real_market_verified}"
    )
    print(
        f"[w7-replays] 2B trades={hl.trade_count} "
        f"expectancy=${hl.net_expectancy_usd:.2f} "
        f"ci=[{hl.replay_ci_low}, {hl.replay_ci_high}] "
        f"significance={hl.significance}"
    )
    print(
        f"[w7-replays] 3 events={catalyst.replay_events} "
        f"pnl=${catalyst.trading_net_pnl_usd:.2f} "
        f"sgov_carry=${catalyst.sgov_carry_usd:.2f} "
        f"pit_blocked={catalyst.pit_violations_blocked} "
        f"significance={catalyst.significance}"
    )
    for item in report.what_remains_unproven:
        print(f"[w7-replays] unproven: {item}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
