"""
Data engineering: fetch historical bars from Alpaca and build a leakage-free
feature matrix + label.

Design rules that protect predictive validity:
  * Every feature is computed from information available *at or before* the bar
    it is attached to (no look-ahead).
  * The label looks strictly into the FUTURE (next bar return) and is therefore
    only known in hindsight -- it is used for training, never as a feature.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Iterable

import numpy as np
import pandas as pd

import config


_LOGGER = logging.getLogger(__name__)

# Intel v2 feature contract (SPEC-W3-10). Mirror of
# ``src.intel.service.INTEL_FEATURE_FIELDS`` / ``INTEL_MACRO_FIELDS``: kept
# here (not imported) to avoid a circular import, because the intel service
# materializes :class:`PointInTimeRecord` values defined in this module.
INTEL_FEATURE_FIELDS: tuple[str, ...] = (
    "intel:entity_precision",
    "intel:novelty_weighted_count",
    "intel:material_8k_count_5d",
    "intel:insider_cluster_score_14d",
    "intel:gpr_shock_z",
    "intel:gdelt_shock_intensity",
    "intel:causal_horizon_mode",
)
INTEL_MACRO_FIELDS: tuple[str, ...] = (
    "intel:gpr_shock_z",
    "intel:gdelt_shock_intensity",
)

# Natural TTL per intel field (SPEC-W3-10 HIGH-1/HIGH-2): intel features are
# rolling-window as_of-evaluated values, so a derivation older than its own
# contract window must expire to missing on read even when the service was
# not re-materialized at the new as_of. Enforced in ``_eligible`` (the single
# read path for ``_series``/``query_asof``/``_latest_value``).
INTEL_FIELD_MAX_AGE: dict[str, timedelta] = {
    "intel:entity_precision": timedelta(days=7),
    "intel:novelty_weighted_count": timedelta(days=7),
    "intel:material_8k_count_5d": timedelta(days=5),
    "intel:insider_cluster_score_14d": timedelta(days=14),
    "intel:gpr_shock_z": timedelta(days=7),
    "intel:gdelt_shock_intensity": timedelta(hours=24),
    "intel:causal_horizon_mode": timedelta(days=7),
}

# ---------------------------------------------------------------------------
# Feature engineering
# ---------------------------------------------------------------------------

# Canonical, ordered list of feature columns. The live path MUST reproduce these
# exact names in this exact order, so we persist it with the model too.
FEATURE_COLUMNS: list[str] = [
    "ret_1",
    "ret_3",
    "ret_6",
    "ret_12",
    "sma_ratio_12",
    "sma_ratio_24",
    "rsi_14",
    "vol_12",
    "range_pct",
    "volume_z_24",
]


# ---------------------------------------------------------------------------
# Observed-day helpers for research features
# ---------------------------------------------------------------------------

def _utc_datetime_index(bars: pd.DataFrame, *, source: str) -> pd.DatetimeIndex:
    """Return a UTC DatetimeIndex, rejecting ambiguous row-numbered input."""
    if bars is None or not isinstance(bars, pd.DataFrame):
        raise TypeError(f"{source} must be a pandas DataFrame.")
    index = bars.index
    if not isinstance(index, pd.DatetimeIndex):
        raise TypeError(f"{source} must be indexed by timestamp, not row numbers.")
    if index.tz is None:
        return index.tz_localize("UTC")
    return index.tz_convert("UTC")


def observed_day_closes(
    bars: pd.DataFrame,
    *,
    column: str = "close",
) -> pd.Series:
    """
    Last OBSERVED close per UTC calendar day, with gaps left untouched.

    Input contract: ``bars`` contains only COMPLETED bars. This helper does not
    infer a bar duration or a current-time cutoff, because it cannot distinguish
    a completed hourly bar from an in-progress one. Network fetchers must filter
    unfinished bars first (``fetch_bars`` does this); synthetic streams must
    provide only completed observations.

    Row order is normalized by sorting the timestamp index before grouping.
    Duplicate timestamps are rejected because ``last`` would otherwise depend on
    input order and silently choose one of two conflicting closes. Non-finite or
    non-positive closes are rejected: an ``inf`` price or a zero/negative price
    is not a return-usable observation and must not be coerced into one.
    """
    if bars is None or not isinstance(bars, pd.DataFrame):
        raise TypeError("bars must be a pandas DataFrame.")
    if column not in bars.columns:
        raise ValueError(f"bars is missing required column {column!r}.")
    index = _utc_datetime_index(bars, source="bars")
    if index.has_duplicates:
        raise ValueError("bars contains duplicate timestamps; cannot choose a close deterministically.")

    raw = pd.Series(bars[column].to_numpy(), index=index)
    try:
        values = raw.astype("float64")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"bars[{column!r}] contains non-numeric observations.") from exc
    bad = ~np.isfinite(values.to_numpy(dtype="float64")) | (values.to_numpy(dtype="float64") <= 0.0)
    if bad.any():
        raise ValueError(f"bars[{column!r}] contains non-finite or non-positive closes.")

    values = values.sort_index()
    if values.empty:
        return pd.Series(dtype="float64")
    # Normalize through tz_convert as well as tz_localize: values with a
    # non-UTC tz must be bucketed by their true UTC calendar day.
    return values.groupby(values.index.tz_convert("UTC").normalize()).last().sort_index()


def observed_day_returns(
    bars: pd.DataFrame,
    *,
    column: str = "close",
) -> pd.Series:
    """Simple returns between the observed-day closes (no calendar fill)."""
    closes = observed_day_closes(bars, column=column)
    return closes.pct_change().dropna()


def annualization_factor(symbol: str, bars: pd.DataFrame | None = None) -> float:
    """
    Annualization factor for observed-day returns.

    Crypto trades every day (365); equities/ETFs trade roughly 252 sessions.
    ``bars`` is accepted for call-site symmetry, but the factor is deliberately
    symbol-based so sparse feeds cannot inflate or deflate the annualization by
    accident.
    """
    return 365.0 if "/" in str(symbol) else 252.0


def bar_availability_times(
    index: pd.DatetimeIndex,
    *,
    bar_duration: pd.Timedelta | str = "1h",
) -> pd.DatetimeIndex:
    """
    Convert bar START timestamps to the moment their OHLCV values existed.

    Alpaca hourly bars are stamped at the start of the interval, so a bar at
    14:00 is not usable until 15:00. This helper is the time-semantics bridge for
    labels, embargoes, and point-in-time availability. The input must be a
    DatetimeIndex; original timezone information is preserved.
    """
    if not isinstance(index, pd.DatetimeIndex):
        raise TypeError("index must be a pandas DatetimeIndex.")
    duration = pd.Timedelta(bar_duration)
    if duration <= pd.Timedelta(0):
        raise ValueError("bar_duration must be positive.")
    return index + duration


def forward_label_end_times(
    index: pd.DatetimeIndex,
    *,
    horizon: int = 1,
    bar_duration: pd.Timedelta | str = "1h",
) -> pd.Series:
    """
    Availability time of the close that realizes an ``horizon``-bar label.

    For each row, the target close is the symbol's ``horizon``-th FUTURE bar;
    its close is available one bar duration after that bar's start. Rows near
    the end carry ``NaT`` and must be dropped before supervised fitting. This
    preserves per-symbol gaps: a Friday equity row's label can end on Monday
    even when other symbols print intervening weekend timestamps.

    Positional semantics (deliberate): the "future" bar is picked by POSITION,
    never by timestamp label. A label-based ``shift(-h).reindex(...)`` silently
    collapses to all-``NaT`` for duplicate or unsorted timestamps, which is how
    an entire training frame lost its labels. Building a fixed-size array and
    filling it by position keeps ``len(result) == len(index)``,
    ``result.index.equals(index)`` (same order, same tz, same name) and the tail
    ``horizon`` entries ``NaT`` even for adversarial indexes.

    Values are always returned as ``datetime64[ns, UTC]`` regardless of the
    input index timezone (naive input is interpreted as UTC for the arithmetic
    only; the returned index is the caller's index verbatim).
    """
    if not isinstance(index, pd.DatetimeIndex):
        raise TypeError("index must be a pandas DatetimeIndex.")
    try:
        horizon_bars = int(horizon)
    except (TypeError, ValueError) as exc:  # e.g. horizon='soon'
        raise ValueError("horizon must be a positive integer.") from exc
    if horizon_bars < 1:
        raise ValueError("horizon must be a positive integer.")
    duration = pd.Timedelta(bar_duration)
    if duration <= pd.Timedelta(0):
        raise ValueError("bar_duration must be positive.")

    n = len(index)
    utc_index = (
        index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
    )

    # Fixed-size NaT buffer filled by position: no reindex, no accidental dedupe.
    values = np.full(n, np.datetime64("NaT", "ns"), dtype="datetime64[ns]")
    if n > horizon_bars:
        future_starts = utc_index[horizon_bars:]
        future_ends = (future_starts + duration).tz_convert("UTC")
        values[: n - horizon_bars] = future_ends.tz_localize(None).to_numpy(
            dtype="datetime64[ns]"
        )

    ends = pd.DatetimeIndex(values, tz="UTC").astype("datetime64[ns, UTC]")
    # The input index (order, tz, name, duplicates) is preserved verbatim.
    return pd.Series(ends, index=index)


def _rsi(close: pd.Series, window: int = 14) -> pd.Series:
    """Classic Wilder-ish RSI. Uses only past data (rolling mean of gains/losses)."""
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    # Rolling means are strictly backward-looking => no leakage.
    avg_gain = gain.rolling(window).mean()
    avg_loss = loss.rolling(window).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def build_features(bars: pd.DataFrame) -> pd.DataFrame:
    """
    Turn a raw OHLCV frame into the model feature matrix.

    Expects columns: open, high, low, close, volume (indexed by timestamp).
    Returns a frame containing exactly FEATURE_COLUMNS (plus close for labeling).
    """
    df = bars.copy()

    # Simple momentum features -- percentage returns over several horizons.
    # Why: short-horizon momentum/mean-reversion is the bread and butter of
    # tabular price models; multiple horizons let the tree pick the useful one.
    df["ret_1"] = df["close"].pct_change(1)
    df["ret_3"] = df["close"].pct_change(3)
    df["ret_6"] = df["close"].pct_change(6)
    df["ret_12"] = df["close"].pct_change(12)

    # Price relative to its own moving averages (trend context, scale-free).
    df["sma_ratio_12"] = df["close"] / df["close"].rolling(12).mean() - 1.0
    df["sma_ratio_24"] = df["close"] / df["close"].rolling(24).mean() - 1.0

    # Momentum oscillator.
    df["rsi_14"] = _rsi(df["close"], 14)

    # Realized volatility of recent returns (regime signal).
    df["vol_12"] = df["ret_1"].rolling(12).std()

    # Intrabar range as a fraction of open (proxy for intrabar volatility).
    df["range_pct"] = (df["high"] - df["low"]) / df["open"].replace(0.0, np.nan)

    # Volume z-score vs its own recent history (is this bar unusually active?).
    vol_mean = df["volume"].rolling(24).mean()
    vol_std = df["volume"].rolling(24).std()
    df["volume_z_24"] = (df["volume"] - vol_mean) / vol_std.replace(0.0, np.nan)

    keep = FEATURE_COLUMNS + ["close"]
    return df[keep]


def build_label(features: pd.DataFrame) -> pd.Series:
    """
    Binary label: 1 if the NEXT bar''s close is higher than this bar''s close.

    shift(-1) pulls a future value onto the current row -> this is the thing we
    predict. It is intentionally future-looking and is dropped from X.
    """
    future_ret = features["close"].shift(-1) / features["close"] - 1.0
    label = (future_ret > 0.0).astype("float64")
    # The final bar has no future close, so keep its label as NaN. This ensures
    # make_dataset() drops it instead of silently treating "unknown" as class 0.
    label[future_ret.isna()] = np.nan
    return label


def make_dataset(
    bars: pd.DataFrame,
    *,
    include_label_end: bool = False,
    label_horizon_bars: int | None = None,
    bar_duration: pd.Timedelta | str = "1h",
) -> tuple[pd.DataFrame, pd.Series] | tuple[pd.DataFrame, pd.Series, pd.Series]:
    """
    Assemble a clean, aligned dataset from completed bars.

    The default return shape remains ``(X, y)`` for public compatibility. New
    training code must request label availability explicitly with
    ``include_label_end=True`` and ``label_horizon_bars=1``. ``label_end_times``
    is then the availability time of the close that realizes the label: the
    future bar's start plus one bar duration. The value is per symbol and
    therefore resolves gaps correctly (an equity Friday last hour can end on
    Monday even when another symbol has crypto bars in between).
    """
    if include_label_end and label_horizon_bars is None:
        raise ValueError(
            "label_horizon_bars is required when include_label_end=True; "
            "training must know the label horizon."
        )
    feats = build_features(bars)
    label = build_label(feats)
    data = feats.copy()
    data["y"] = label
    if include_label_end:
        index = _utc_datetime_index(feats, source="features")
        data["label_end_time"] = forward_label_end_times(
            index, horizon=int(label_horizon_bars), bar_duration=bar_duration
        )
        # Fail with a precise message instead of the generic "no usable rows":
        # an all-NaT label column means misaligned horizon/index arithmetic, not
        # ordinary warm-up NaNs.
        if data["label_end_time"].isna().all():
            raise ValueError(
                "label_end_time is all-NaT; check horizon and index alignment."
            )
    data = data.dropna()
    if data.empty:
        raise ValueError("No usable rows after removing feature/label warm-up NaNs.")

    x = data[FEATURE_COLUMNS].astype("float64")
    y = data["y"].astype("int64")
    if not include_label_end:
        return x, y
    # Row-aligned by construction (both derive from `data`): same order/length,
    # strictly datetime64[ns, UTC] on pandas 2.x and 3.x alike.
    ends = pd.to_datetime(data["label_end_time"], utc=True)
    ends = ends.astype("datetime64[ns, UTC]").rename("label_end_time")
    return x, y, ends


# ---------------------------------------------------------------------------
# Alpaca historical data fetch (wrapped defensively)
# ---------------------------------------------------------------------------

def fetch_bars(
    symbol: str,
    lookback_days: int = config.TRAIN_LOOKBACK_DAYS,
    *,
    now: datetime | None = None,
) -> pd.DataFrame:
    """
    Pull completed historical hourly bars for one symbol.

    Alpaca timestamps an hourly bar at its START. A bar whose start plus one
    hour is still in the future is unfinished and MUST NOT be used as a feature
    or label input. ``now`` is an explicit test seam; when omitted the current
    UTC time is used. Returns an empty frame on any failure (caller decides).

    Note: uses the data clients directly (read-only market data). Order routing
    lives in src/broker.py.
    """
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_utc = now_utc.astimezone(timezone.utc)
    start = now_utc - timedelta(days=lookback_days)
    is_crypto = "/" in symbol

    try:
        if is_crypto:
            from alpaca.data.historical import CryptoHistoricalDataClient
            from alpaca.data.requests import CryptoBarsRequest
            from alpaca.data.timeframe import TimeFrame

            client = CryptoHistoricalDataClient()
            req = CryptoBarsRequest(
                symbol_or_symbols=symbol,
                timeframe=TimeFrame.Hour,
                start=start,
            )
            # Rate limit even read calls to stay a good API citizen.
            time.sleep(config.API_CALL_DELAY_SECONDS)
            bars = client.get_crypto_bars(req)
        else:
            from alpaca.data.historical import StockHistoricalDataClient
            from alpaca.data.requests import StockBarsRequest
            from alpaca.data.timeframe import TimeFrame

            client = StockHistoricalDataClient(
                api_key=os.environ["APCA_API_KEY_ID"],
                secret_key=os.environ["APCA_API_SECRET_KEY"],
            )
            req = StockBarsRequest(
                symbol_or_symbols=symbol,
                timeframe=TimeFrame.Hour,
                start=start,
            )
            time.sleep(config.API_CALL_DELAY_SECONDS)
            bars = client.get_stock_bars(req)

        df = bars.df
        if df is None or df.empty:
            return pd.DataFrame()

        # Multi-index (symbol, timestamp) -> flatten to single symbol frame.
        if isinstance(df.index, pd.MultiIndex):
            df = df.xs(symbol, level=0)

        df = df[["open", "high", "low", "close", "volume"]].sort_index()
        index = _utc_datetime_index(df, source=f"bars for {symbol}")
        completed = index + pd.Timedelta(hours=1) <= pd.Timestamp(now_utc)
        return df.loc[completed, ["open", "high", "low", "close", "volume"]]

    except KeyError as exc:
        # Missing env var -> surface loudly; secrets are mandatory.
        print(f"[data] Missing required environment variable: {exc}")
        return pd.DataFrame()
    except Exception as exc:  # noqa: BLE001 -- defensive: never let data kill the run
        print(f"[data] Failed to fetch bars for {symbol}: {exc}")
        return pd.DataFrame()


# Record the unpatched single-symbol fetch path so callers (src/macro.py) can
# detect an injected test seam and preserve it instead of going batched.
_DEFAULT_FETCH_BARS = fetch_bars

_BATCH_COLUMNS = ["open", "high", "low", "close", "volume"]


def _batch_timeframe_and_duration(timeframe):
    """Map a supported timeframe spec to (Alpaca TimeFrame, bar duration)."""
    from alpaca.data.timeframe import TimeFrame

    if isinstance(timeframe, TimeFrame):
        text = str(timeframe).lower()
        if "hour" in text:
            return timeframe, pd.Timedelta(hours=1)
        return timeframe, pd.Timedelta(days=1)
    text = str(timeframe if timeframe is not None else "1Day").strip().lower()
    if text in {"1day", "day", "1d", "daily"}:
        return TimeFrame.Day, pd.Timedelta(days=1)
    if text in {"1hour", "hour", "1h", "hourly"}:
        return TimeFrame.Hour, pd.Timedelta(hours=1)
    raise ValueError(
        f"Unsupported timeframe {timeframe!r}; expected 1Day/day/1d or 1Hour/hour/1h"
    )


def _batch_header_map(headers) -> dict[str, str]:
    """Case-insensitive header map from dict-like or HTTP header objects."""
    if not headers:
        return {}
    try:
        items = headers.items()
    except AttributeError:
        return {}
    return {str(key).strip().lower(): str(value).strip() for key, value in items}


def _batch_error_details(exc: Exception) -> tuple[bool, dict[str, str]]:
    """Return (is_rate_limited, lower-case headers) for a failed batch call."""
    headers: dict[str, str] = {}
    status: int | None = None
    for obj in (exc, getattr(exc, "response", None), getattr(exc, "error", None)):
        if obj is None:
            continue
        headers.update(_batch_header_map(getattr(obj, "headers", None)))
        for attr in ("status_code", "status", "code"):
            raw = getattr(obj, attr, None)
            if raw is None:
                continue
            try:
                status = int(raw)
            except (TypeError, ValueError):
                continue
            break
    text = f"{type(exc).__name__}: {exc}".lower()
    rate_limited = (
        status == 429
        or "429" in text
        or "rate limit" in text
        or "too many requests" in text
    )
    return rate_limited, headers


def _batch_backoff_delay(
    exc: Exception, *, attempt: int, now_utc: datetime
) -> float:
    """Honor Retry-After / X-RateLimit-Reset, else capped exponential backoff."""
    from email.utils import parsedate_to_datetime

    _, headers = _batch_error_details(exc)
    retry_after = headers.get("retry-after")
    if retry_after:
        try:
            return min(30.0, max(0.0, float(retry_after)))
        except ValueError:
            try:
                when = parsedate_to_datetime(retry_after)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                delay = (when.astimezone(timezone.utc) - now_utc).total_seconds()
                return min(30.0, max(0.0, delay))
            except (TypeError, ValueError, OverflowError):
                pass
    reset = headers.get("x-ratelimit-reset")
    if reset:
        try:
            reset_epoch = float(reset)
            if reset_epoch > 1_000_000_000_000:  # milliseconds
                reset_epoch /= 1000.0
            delay = reset_epoch - now_utc.timestamp()
            if delay > 0:
                return min(30.0, delay)
        except (TypeError, ValueError):
            pass
    return min(30.0, 0.5 * (2**max(0, int(attempt))))


def _batch_success_pause(bars, *, attempt: int, now_utc: datetime) -> float:
    """Adaptive pause ONLY when the response says the rate limit is exhausted."""
    headers: dict[str, str] = {}
    for obj in (bars, getattr(bars, "response", None)):
        if obj is None:
            continue
        headers.update(_batch_header_map(getattr(obj, "headers", None)))
    if headers.get("x-ratelimit-remaining") not in {"0"}:
        return 0.0
    reset = headers.get("x-ratelimit-reset")
    if reset:
        try:
            reset_epoch = float(reset)
            if reset_epoch > 1_000_000_000_000:  # milliseconds
                reset_epoch /= 1000.0
            delay = reset_epoch - now_utc.timestamp()
            if delay > 0:
                return min(30.0, delay)
        except (TypeError, ValueError):
            pass
    return min(30.0, 0.5 * (2**max(0, int(attempt))))


def _batch_extract_frames(bars, chunk, bar_duration, now_utc) -> dict[str, pd.DataFrame]:
    """Split a vendor batch payload into per-symbol PIT-completed frames."""
    df = getattr(bars, "df", None)
    if df is None and isinstance(bars, pd.DataFrame):
        df = bars
    if df is None and isinstance(bars, dict):
        out: dict[str, pd.DataFrame] = {}
        now_ts = pd.Timestamp(now_utc)
        for sym, frame in bars.items():
            if not isinstance(frame, pd.DataFrame) or frame.empty:
                continue
            missing = [c for c in _BATCH_COLUMNS if c not in frame.columns]
            if missing:
                print(f"[data] Batch bars for {sym} missing columns {missing}")
                continue
            try:
                sub = frame[_BATCH_COLUMNS].sort_index()
                index = _utc_datetime_index(sub, source=f"bars for {sym}")
                sub = sub.copy()
                sub.index = index
                completed = index + bar_duration <= now_ts
                sub = sub.loc[completed, _BATCH_COLUMNS]
            except Exception as exc:  # noqa: BLE001 -- skip one bad symbol
                print(f"[data] Batch bars for {sym} unusable: {exc}")
                continue
            if not sub.empty:
                out[str(sym)] = sub
        return out
    if df is None:
        return {}
    if not isinstance(df, pd.DataFrame):
        try:
            df = pd.DataFrame(df)
        except Exception:
            return {}
    if df.empty:
        return {}

    out: dict[str, pd.DataFrame] = {}
    now_ts = pd.Timestamp(now_utc)
    for sym in chunk:
        try:
            if isinstance(df.index, pd.MultiIndex):
                sym_level = 0
                for level, name in enumerate(df.index.names):
                    if name is not None and "symbol" in str(name).lower():
                        sym_level = level
                        break
                if sym not in df.index.get_level_values(sym_level):
                    continue
                sub = df.xs(sym, level=sym_level)
            else:
                # A flat DatetimeIndex can only be attributed to one symbol.
                if len(chunk) != 1:
                    continue
                sub = df
            if not isinstance(sub, pd.DataFrame) or sub.empty:
                continue
            missing = [c for c in _BATCH_COLUMNS if c not in sub.columns]
            if missing:
                print(f"[data] Batch bars for {sym} missing columns {missing}")
                continue
            sub = sub[_BATCH_COLUMNS].sort_index()
            index = _utc_datetime_index(sub, source=f"bars for {sym}")
            sub = sub.copy()
            sub.index = index
            completed = index + bar_duration <= now_ts
            sub = sub.loc[completed, _BATCH_COLUMNS]
            if not sub.empty:
                out[sym] = sub
        except Exception as exc:  # noqa: BLE001 -- one bad symbol never kills batch
            print(f"[data] Batch bars for {sym} unusable: {exc}")
            continue
    return out


def fetch_bars_batch(
    symbols: Iterable[str],
    lookback_days: int = config.TRAIN_LOOKBACK_DAYS,
    *,
    timeframe: str = "1Day",
    batch_size: int = 100,
    now: datetime | None = None,
    stock_client=None,
    crypto_client=None,
    sleeper=None,
    max_retries: int = 4,
) -> dict[str, pd.DataFrame]:
    """
    Pull completed multi-symbol bars in batches (one request per chunk).

    Equities and crypto are requested separately with multi-symbol
    ``StockBarsRequest`` / ``CryptoBarsRequest`` payloads. Unfinished bars are
    dropped (``index + bar_duration <= now``) so the output is strictly PIT.
    HTTP 429 / rate-limit failures use ``Retry-After`` / ``X-RateLimit-Reset``
    when present, else capped exponential backoff -- there is ZERO blind
    per-ticker ``sleep(1)``. Transient chunk failures never raise: the result
    contains only symbols whose bars succeeded.
    """
    try:
        lookback_days = int(lookback_days)
    except (TypeError, ValueError):
        lookback_days = int(config.TRAIN_LOOKBACK_DAYS)
    try:
        batch_size = max(1, int(batch_size))
    except (TypeError, ValueError):
        batch_size = 100
    try:
        max_retries = max(0, int(max_retries))
    except (TypeError, ValueError):
        max_retries = 4

    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_utc = now_utc.astimezone(timezone.utc)
    start = now_utc - timedelta(days=lookback_days)

    deduped: list[str] = []
    seen: set[str] = set()
    for raw in symbols or ():
        text = str(raw).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        deduped.append(text)
    if not deduped:
        return {}

    try:
        timeframe_obj, bar_duration = _batch_timeframe_and_duration(timeframe)
    except Exception as exc:  # noqa: BLE001 -- fail closed, never crash the run
        print(f"[data] Unsupported batch timeframe: {exc}")
        return {}

    sleep_fn = sleeper if sleeper is not None else time.sleep
    equities = [s for s in deduped if "/" not in s]
    cryptos = [s for s in deduped if "/" in s]

    # Lazily construct real clients only for the groups that need them.
    if equities and stock_client is None:
        try:
            from alpaca.data.historical import StockHistoricalDataClient

            stock_client = StockHistoricalDataClient(
                api_key=os.environ["APCA_API_KEY_ID"],
                secret_key=os.environ["APCA_API_SECRET_KEY"],
            )
        except KeyError as exc:
            print(f"[data] Batch equity fetch skipped; missing env var: {exc}")
            stock_client = None
        except Exception as exc:  # noqa: BLE001
            print(f"[data] Batch equity client unavailable: {exc}")
            stock_client = None
    if cryptos and crypto_client is None:
        try:
            from alpaca.data.historical import CryptoHistoricalDataClient

            try:
                crypto_client = CryptoHistoricalDataClient(
                    api_key=os.environ.get("APCA_API_KEY_ID"),
                    secret_key=os.environ.get("APCA_API_SECRET_KEY"),
                )
            except TypeError:
                crypto_client = CryptoHistoricalDataClient()
        except Exception as exc:  # noqa: BLE001
            print(f"[data] Batch crypto client unavailable: {exc}")
            crypto_client = None

    def _fetch_chunk(chunk: list[str], is_crypto: bool) -> dict[str, pd.DataFrame]:
        from alpaca.data.requests import CryptoBarsRequest, StockBarsRequest

        client = crypto_client if is_crypto else stock_client
        if client is None:
            return {}
        request_cls = CryptoBarsRequest if is_crypto else StockBarsRequest
        request = request_cls(
            symbol_or_symbols=list(chunk),
            timeframe=timeframe_obj,
            start=start,
        )
        getter_name = "get_crypto_bars" if is_crypto else "get_stock_bars"
        getter = getattr(client, getter_name, None)
        if getter is None:
            getter = getattr(
                client, "get_stock_bars" if is_crypto else "get_crypto_bars", None
            )
        if getter is None:
            print(f"[data] Batch client for {chunk[:3]} has no bars getter")
            return {}

        attempt = 0
        while True:
            try:
                bars = getter(request)
            except Exception as exc:  # noqa: BLE001
                rate_limited, _ = _batch_error_details(exc)
                if not rate_limited or attempt >= max_retries:
                    raise
                delay = _batch_backoff_delay(exc, attempt=attempt, now_utc=now_utc)
                print(
                    f"[data] Rate-limited batch {chunk[:3]}... retry "
                    f"{attempt + 1}/{max_retries} in {delay:.2f}s"
                )
                sleep_fn(delay)
                attempt += 1
                continue
            pause = _batch_success_pause(bars, attempt=attempt, now_utc=now_utc)
            if pause > 0.0:
                sleep_fn(pause)
            return _batch_extract_frames(bars, chunk, bar_duration, now_utc)

    results: dict[str, pd.DataFrame] = {}
    for group, is_crypto in ((equities, False), (cryptos, True)):
        for offset in range(0, len(group), batch_size):
            chunk = group[offset : offset + batch_size]
            try:
                results.update(_fetch_chunk(chunk, is_crypto))
            except Exception as exc:  # noqa: BLE001 -- transient batch failure
                print(f"[data] Failed to fetch bars batch for {chunk[:3]}...: {exc}")
                continue
    return results


# ===========================================================================
# ADDITIVE: Point-in-Time (PIT) Data Layer for the Dual-Horizon Engine
# ===========================================================================
# Everything above (FEATURE_COLUMNS, fetch_bars, build_features, make_dataset)
# is the legacy single-horizon contract and is intentionally unchanged. The PIT
# layer below is the anti-lookahead boundary: every feature query enforces
# available_at <= as_of so revised/late-arriving data can never leak backward.

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Literal, Mapping, Protocol

from src.edge import causal_atr_bps

AssetClass = Literal["equity", "crypto", "etf", "inverse_etf", "macro_series"]
FeatureHorizon = Literal["interday", "intraday"]

# Trading-day spacing used to translate calendar lookbacks into row counts.
_TRADING_DAYS_PER_YEAR = 252


def _to_utc(ts: datetime) -> datetime:
    """Normalize any datetime to timezone-aware UTC (naive assumed UTC)."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _as_float_or_nan(value: object) -> float:
    """Best-effort float from a record value (not-a-number when unparsable)."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


def _quote_leg_age_seconds(record: object, as_of_utc: datetime) -> float:
    """Age of ONE quote leg, measured from BOTH of its own timestamps.

    A quote record carries two knowable moments: when the book was observed
    (``event_time``) and when it became knowable to us (``available_at``). The
    age of the leg is the OLDER of the two, so a record whose ``available_at``
    is ``as_of`` while its ``event_time`` is 30 days old reports a 30-day-old
    quote instead of a freshly available (but ancient) one.

    If EITHER stamp is in the future the leg cannot be proven fresh at all, so
    the most negative age is returned (negative -> the caller's staleness gate
    fails closed as ``stale_quote``). SPEC-W2-04 I3.
    """
    event_age = (as_of_utc - _to_utc(record.event_time)).total_seconds()
    available_age = (as_of_utc - _to_utc(record.available_at)).total_seconds()
    if event_age < 0.0 or available_age < 0.0:
        return min(event_age, available_age)
    return max(event_age, available_age)


def _combine_quote_leg_ages(*ages: float) -> float:
    """Age of a two-sided book: the older leg, but never across a future stamp.

    Taking ``max`` alone let a fresh ask leg launder a bid leg stamped in the
    future: the unknown side disappeared from the age and the book passed as
    fresh. When ANY leg is negative the most negative age is reported, so both
    sides fail closed together (SPEC-W2-04 I3).
    """
    if any(age < 0.0 for age in ages):
        return min(ages)
    return max(ages)


@dataclass(frozen=True)
class PointInTimeRecord:
    """Atomic point-in-time input record (see Architecture Module A)."""

    event_time: datetime
    available_at: datetime
    source: str
    entity_id: str
    field: str
    value: Any
    revision_id: str | None = None
    confidence: float = 1.0
    # When the provider response was RETRIEVED (explicit audit metadata).
    # ``None`` for providers/records that do not state it. Historical backfill
    # keeps this stamp even when ``available_at`` is the publication lag
    # instead of the (later) retrieval instant.
    retrieved_at: datetime | None = None


# How a requested series resolves daily closes vs. per-bar intraday records.
#   'any'      -- every eligible record (legacy behaviour; intraday snapshot)
#   'daily'    -- at most ONE observation per UTC calendar date (interday path)
#   'intraday' -- per-bar series only (a daily close can never price a bar)
BarResolution = Literal["any", "daily", "intraday"]


def _is_intraday_bar_record(rec: PointInTimeRecord) -> bool:
    """
    True when ``rec`` is a per-bar intraday record rather than a daily close.

    ``_intraday_bar_records`` and ``_daily_bar_records`` (src/macro.py) both
    emit ``source='alpaca'``, ``field='close'`` records, so a series built from
    the raw store mixed 48 hourly bars into the same daily close line. Interday
    features then meant "20 HOURS" (``ret_20``) and ``horizon=5`` labels meant
    "5 HOURS" instead of 5 trading days -- a silent unit change in the labels
    the model is trained on.

    The two record kinds differ ONLY by revision id:

      * intraday bar: ``f"{symbol}:{bar_start.isoformat()}"`` -> has a ``'T'``
      * daily close:  ``event_time.date().isoformat()`` -> ``'YYYY-MM-DD'``

    Every non-alpaca source (fred yields, filings, ...) is treated as
    non-intraday: those providers do not emit hourly bars for a symbol.
    """
    if rec.source != "alpaca":
        return False
    revision = rec.revision_id
    if not revision:
        return False
    text = str(revision).strip()
    prefix = f"{rec.entity_id}:"
    suffix = text[len(prefix):] if text.startswith(prefix) else text
    return "T" in suffix


@dataclass(frozen=True)
class NewsEvent:
    """Entity-linked news / filing / alt-data text event with an embedding."""

    event_id: str
    event_time: datetime
    available_at: datetime
    source: str
    text_hash: str
    tickers: tuple[str, ...]
    themes: tuple[str, ...]
    embedding: np.ndarray
    source_weight: float
    event_weight: float


def _news_event_payload(ev: NewsEvent) -> dict[str, Any]:
    """JSON payload for one news event (shared by save + reload-merge)."""
    return {
        "event_id": ev.event_id,
        "event_time": ev.event_time.isoformat(),
        "available_at": ev.available_at.isoformat(),
        "source": ev.source,
        "text_hash": ev.text_hash,
        "tickers": list(ev.tickers),
        "themes": list(ev.themes),
        "embedding": [float(x) for x in np.asarray(ev.embedding).ravel()],
        "source_weight": ev.source_weight,
        "event_weight": ev.event_weight,
    }


def _news_event_from_mapping(raw: Mapping[str, Any]) -> NewsEvent:
    """Rebuild a news event from its JSON payload (accepts legacy rows)."""
    return NewsEvent(
        event_id=str(raw["event_id"]),
        event_time=datetime.fromisoformat(str(raw["event_time"])),
        available_at=datetime.fromisoformat(str(raw["available_at"])),
        source=str(raw["source"]),
        text_hash=str(raw["text_hash"]),
        tickers=tuple(raw.get("tickers", ())),
        themes=tuple(raw.get("themes", ())),
        embedding=np.asarray(raw.get("embedding", []), dtype="float64"),
        source_weight=float(raw.get("source_weight", 1.0)),
        event_weight=float(raw.get("event_weight", 1.0)),
    )


@dataclass(frozen=True)
class FeatureSnapshot:
    """Immutable model input matrix generated as of one decision timestamp."""

    frame: pd.DataFrame
    as_of: datetime
    horizon: FeatureHorizon
    # Scalar metadata plus structured provenance (e.g. ``price_sources`` for an
    # intraday snapshot), so ``object`` is the honest value type.
    lineage: dict[str, object]


class DataConnector(Protocol):
    """Provider boundary for external data. Implementations must be mockable."""

    def fetch_raw(
        self,
        *,
        symbols: Iterable[str],
        start: datetime,
        end: datetime,
    ) -> list[PointInTimeRecord]:
        """Fetch raw provider records with event_time and available_at set."""
        ...


def build_news_embedding_state(
    events: Iterable[NewsEvent],
    *,
    symbol: str,
    as_of: datetime,
    tau: timedelta,
    embedding_dim: int,
) -> tuple[np.ndarray, float]:
    """
    Build a time-decayed news state without lookahead.

        raw_state = Σ_s exp(-(t - available_at_s)/τ) * sw_s * ew_s * embedding_s
        mass      = Σ_s |exp(-(t - available_at_s)/τ) * sw_s * ew_s|
        direction = raw_state / ||raw_state||  (zeros if norm == 0)
        intensity = log1p(mass)

    Only events with symbol in tickers and available_at <= as_of contribute.
    """
    as_of_utc = _to_utc(as_of)
    tau_seconds = max(tau.total_seconds(), 1e-9)
    raw_state = np.zeros(int(embedding_dim), dtype="float64")
    mass = 0.0

    for ev in events:
        if symbol not in ev.tickers:
            continue
        available = _to_utc(ev.available_at)
        if available > as_of_utc:
            continue  # not knowable yet -> hard anti-lookahead gate
        age_seconds = (as_of_utc - available).total_seconds()
        decay = np.exp(-age_seconds / tau_seconds)
        weight = decay * float(ev.source_weight) * float(ev.event_weight)
        emb = np.asarray(ev.embedding, dtype="float64")
        if emb.shape[0] != raw_state.shape[0]:
            # Defensive: skip mis-sized embeddings rather than corrupt the state.
            continue
        raw_state += weight * emb
        mass += abs(weight)

    norm = float(np.linalg.norm(raw_state))
    direction = raw_state / norm if norm > 0 else np.zeros_like(raw_state)
    intensity = float(np.log1p(mass))
    return direction, intensity


def _pit_record_payload(rec: PointInTimeRecord) -> dict:
    """JSON payload for one PIT record (shared by save + reload-merge)."""
    return {
        "event_time": rec.event_time.isoformat(),
        "available_at": rec.available_at.isoformat(),
        "source": rec.source,
        "entity_id": rec.entity_id,
        "field": rec.field,
        "value": rec.value,
        "revision_id": rec.revision_id,
        "confidence": rec.confidence,
        "retrieved_at": (
            rec.retrieved_at.isoformat() if rec.retrieved_at is not None else None
        ),
    }


def _pit_record_from_mapping(raw: dict) -> PointInTimeRecord:
    """Rebuild a PIT record from its JSON payload (accepts legacy rows)."""
    retrieved_raw = raw.get("retrieved_at")
    retrieved_at = (
        datetime.fromisoformat(str(retrieved_raw)) if retrieved_raw else None
    )
    return PointInTimeRecord(
        event_time=datetime.fromisoformat(raw["event_time"]),
        available_at=datetime.fromisoformat(raw["available_at"]),
        source=str(raw["source"]),
        entity_id=str(raw["entity_id"]),
        field=str(raw["field"]),
        value=raw["value"],
        revision_id=raw.get("revision_id"),
        confidence=float(raw.get("confidence", 1.0)),
        retrieved_at=retrieved_at,
    )


def _record_key(rec: PointInTimeRecord) -> tuple:
    return (rec.source, rec.entity_id, rec.field, rec.event_time, rec.revision_id)


def persist_live_market_snapshot(
    snapshot: Mapping[str, Any],
    *,
    path: str | None = None,
) -> str | None:
    """Atomically persist a cross-process live-quote snapshot (SPEC-W7-01).

    The venues service and the equity engine are separate processes. This
    helper writes ``models/live_market_snapshot.json`` under an exclusive
    ``fcntl.flock`` and replaces it atomically, so a reader never observes a
    half-written quote map. Returns the path written, or ``None`` on failure
    (persistence telemetry must never crash a trading loop).
    """
    import fcntl
    import json as _json
    import os as _os
    import tempfile

    target = path or getattr(
        config, "LIVE_MARKET_SNAPSHOT_PATH", "models/live_market_snapshot.json"
    )
    tmp_path = None
    try:
        directory = _os.path.dirname(str(target)) or "."
        _os.makedirs(directory, exist_ok=True)
        with open(f"{target}.lock", "a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                tmp_fd, tmp_path = tempfile.mkstemp(
                    dir=directory, suffix=".tmp", prefix="live_snapshot_"
                )
                with _os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                    _json.dump(snapshot, fh, sort_keys=True)
                    fh.flush()
                    _os.fsync(fh.fileno())
                _os.replace(tmp_path, target)
                tmp_path = None
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        return str(target)
    except Exception as exc:  # noqa: BLE001 -- persistence is best-effort
        print(f"[pit] Failed to persist live market snapshot at {target!r}: {exc}")
        return None
    finally:
        if tmp_path and _os.path.exists(tmp_path):
            try:
                _os.unlink(tmp_path)
            except OSError:
                pass


class _TrackedByKey(dict):
    """Record map that flags the store's entity index dirty on mutation."""

    def __init__(self, on_change) -> None:
        super().__init__()
        self._on_change = on_change

    def _notify(self) -> None:
        self._on_change()

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        self._notify()

    def __delitem__(self, key) -> None:
        super().__delitem__(key)
        self._notify()

    def clear(self) -> None:
        super().clear()
        self._notify()

    def pop(self, *args):
        result = super().pop(*args)
        self._notify()
        return result

    def popitem(self):
        result = super().popitem()
        self._notify()
        return result

    def setdefault(self, key, default=None):
        result = super().setdefault(key, default)
        self._notify()
        return result

    def update(self, *args, **kwargs) -> None:
        super().update(*args, **kwargs)
        self._notify()

    def __ior__(self, other):
        super().__ior__(other)
        self._notify()
        return self


class PointInTimeFeatureStore:
    """
    Local point-in-time feature store and anti-lookahead boundary.

    Records are held in memory keyed by their dedupe tuple and optionally
    persisted under storage_path. No model, strategist, executor, validator, or
    backtester may read external data directly once this exists.
    """

    @property
    def _by_key(self) -> dict[tuple, PointInTimeRecord]:
        store = self.__dict__.get("_by_key_store")
        if store is None:
            legacy = self.__dict__.get("_by_key")
            if isinstance(legacy, dict):
                migrated = _TrackedByKey(self._mark_by_entity_dirty)
                dict.update(migrated, legacy)
                self.__dict__["_by_key_store"] = migrated
                self.__dict__["_by_entity_dirty"] = True
                return migrated
            store = _TrackedByKey(self._mark_by_entity_dirty)
            self.__dict__["_by_key_store"] = store
        return store

    @_by_key.setter
    def _by_key(self, value: dict[tuple, PointInTimeRecord] | None) -> None:
        if value is None:
            empty = _TrackedByKey(self._mark_by_entity_dirty)
            self.__dict__["_by_key_store"] = empty
            self._rebuild_by_entity_index()
            return
        if not isinstance(value, dict):
            raise TypeError("_by_key must be a dict")
        new_store = _TrackedByKey(self._mark_by_entity_dirty)
        dict.update(new_store, value)
        self.__dict__["_by_key_store"] = new_store
        self._rebuild_by_entity_index()

    def _mark_by_entity_dirty(self) -> None:
        self.__dict__["_by_entity_dirty"] = True

    def _rebuild_by_entity_index(self) -> None:
        index: dict[str, dict[tuple, PointInTimeRecord]] = {}
        store = self.__dict__.get("_by_key_store")
        if store is not None:
            for key, rec in store.items():
                try:
                    eid = rec.entity_id
                except AttributeError:
                    continue
                bucket = index.get(eid)
                if bucket is None:
                    bucket = {}
                    index[eid] = bucket
                bucket[key] = rec
        self.__dict__["_by_entity"] = index
        self.__dict__["_by_entity_dirty"] = False

    def _ensure_by_entity_synced(self) -> dict[str, dict[tuple, PointInTimeRecord]]:
        if "_by_entity" not in self.__dict__:
            self._rebuild_by_entity_index()
        if self.__dict__.get("_by_entity_dirty", False):
            self._rebuild_by_entity_index()
        else:
            store = self.__dict__.get("_by_key_store")
            if store is None or not isinstance(store, _TrackedByKey):
                self._rebuild_by_entity_index()
            else:
                index = self.__dict__.get("_by_entity", {})
                total = (
                    sum(len(b) for b in index.values())
                    if isinstance(index, dict)
                    else 0
                )
                if total != len(store):
                    self._rebuild_by_entity_index()
        current = self.__dict__.get("_by_entity", {})
        if not isinstance(current, dict):
            self._rebuild_by_entity_index()
            current = self.__dict__.get("_by_entity", {})
        return current

    def __init__(self, storage_path: str | None = None) -> None:
        self.storage_path = storage_path or config.FEATURE_STORE_PATH
        # Secondary per-entity index kept in sync with _by_key.
        self._by_entity: dict[str, dict[tuple, PointInTimeRecord]] = {}
        self._by_entity_dirty = False
        # Dedupe key -> record. Key = (source, entity_id, field, event_time, revision_id)
        self._by_key: dict[tuple, PointInTimeRecord] = {}
        self._news: dict[str, NewsEvent] = {}

    # -- read-only introspection --------------------------------------------

    @property
    def record_count(self) -> int:
        """Number of stored point-in-time records (usable for allocations)."""
        return len(self._by_key)

    def is_empty(self) -> bool:
        """True when there are no usable point-in-time records nor news events.

        The dual engine uses this as a fail-closed precondition: with no
        persisted point-in-time data it can only emit empty allocations, so it
        must refuse to start rather than trade on nothing.
        """
        return not self._by_key and not self._news

    def latest_available_at(self) -> datetime | None:
        """Newest available_at among stored records and news (telemetry hook).

        The tactical executor probes this name to compute data staleness for
        the risk state machine. Returns None when the store is empty.
        """
        candidates: list[datetime] = [rec.available_at for rec in self._by_key.values()]
        candidates.extend(ev.available_at for ev in self._news.values())
        return max(candidates) if candidates else None

    # -- persistence ---------------------------------------------------------

    @property
    def records_path(self) -> str:
        """Absolute path of the persisted record file."""
        import os as _os

        return _os.path.join(self.storage_path, config.PIT_RECORDS_FILENAME)

    @property
    def news_path(self) -> str:
        """Absolute path of the persisted news file."""
        import os as _os

        return _os.path.join(self.storage_path, config.PIT_NEWS_FILENAME)

    def save_to_disk(self) -> int:
        """
        Persist all records + news to JSONL under storage_path (atomic replace).

        Returns the number of records written. Failures are logged, never
        raised: persistence problems must not kill a research or live process.
        """
        import fcntl
        import json as _json
        import os as _os
        import tempfile

        written = 0
        try:
            _os.makedirs(self.storage_path, exist_ok=True)
            # SPEC-W7-01 item 8: financebot.service, financebot-venues.service
            # and build_feature_store.py all write this file. A plain
            # atomic-replace of an in-memory snapshot silently DELETED every
            # record another process added since our last load. Take an
            # exclusive lock, RELOAD+MERGE the on-disk rows with ours, then
            # atomically replace under the same lock.
            with open(f"{self.records_path}.lock", "a+", encoding="utf-8") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    merged: dict[tuple, PointInTimeRecord] = {}
                    if _os.path.exists(self.records_path):
                        try:
                            with open(self.records_path, "r", encoding="utf-8") as fh:
                                for line in fh:
                                    line = line.strip()
                                    if not line:
                                        continue
                                    rec = _pit_record_from_mapping(_json.loads(line))
                                    merged[_record_key(rec)] = rec
                        except Exception as exc:  # noqa: BLE001 -- corrupt disk
                            print(
                                f"[pit] WARNING: could not merge existing "
                                f"records at {self.records_path}: {exc}; "
                                "rewriting from in-memory state."
                            )
                            merged = {}
                    # In-memory records win for an identical vintage key (same
                    # source/entity/field/event/revision means same fact).
                    merged.update(self._by_key)

                    tmp_fd, tmp_path = tempfile.mkstemp(
                        dir=self.storage_path, suffix=".tmp", prefix="records_"
                    )
                    try:
                        with _os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                            for rec in merged.values():
                                fh.write(_json.dumps(_pit_record_payload(rec)) + "\n")
                                written += 1
                            fh.flush()
                            _os.fsync(fh.fileno())
                        _os.replace(tmp_path, self.records_path)
                    except Exception:
                        if _os.path.exists(tmp_path):
                            _os.unlink(tmp_path)
                        raise
                    # Publish the merged view in memory too, so the caller can
                    # immediately read records another process just added.
                    self._by_key = merged
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except Exception as exc:  # noqa: BLE001 -- persistence must not crash run
            print(f"[pit] Failed to persist records: {exc}")
            return 0

        # News uses the same multi-process discipline as records
        # (SPEC-W7-07c T2.1): ``ops/intel_collector.py`` and the tactical
        # executor both persist ``news.jsonl``. Reload + merge under an
        # exclusive lock so a concurrent writer's headlines are preserved,
        # and never wipe a non-empty unreadable/corrupt file to 0 bytes
        # when this store holds no news of its own.
        try:
            with open(f"{self.news_path}.lock", "a+", encoding="utf-8") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    merged_news: dict[str, NewsEvent] = {}
                    disk_corrupt_or_unreadable = False
                    disk_nonempty = False
                    if _os.path.exists(self.news_path):
                        try:
                            disk_nonempty = _os.path.getsize(self.news_path) > 0
                        except OSError:
                            disk_nonempty = True
                        try:
                            with open(self.news_path, "r", encoding="utf-8") as fh:
                                for line in fh:
                                    line = line.strip()
                                    if not line:
                                        continue
                                    try:
                                        ev = _news_event_from_mapping(_json.loads(line))
                                    except Exception as exc:  # noqa: BLE001 -- corrupt line
                                        disk_corrupt_or_unreadable = True
                                        print(
                                            f"[pit] WARNING: skipping corrupt news line "
                                            f"at {self.news_path}: {exc}"
                                        )
                                        continue
                                    merged_news[ev.event_id] = ev
                        except Exception as exc:  # noqa: BLE001 -- unreadable disk file
                            disk_corrupt_or_unreadable = True
                            print(
                                f"[pit] WARNING: could not merge existing "
                                f"news at {self.news_path}: {exc}; "
                                "preserving on-disk file when in-memory news is empty."
                            )
                    merged_news.update(self._news)
                    if disk_corrupt_or_unreadable and not merged_news and disk_nonempty:
                        print(
                            f"[pit] WARNING: refusing to overwrite non-empty "
                            f"unreadable/corrupt news at {self.news_path} with "
                            "0 bytes when in-memory news is empty."
                        )
                    else:
                        tmp_fd, tmp_path = tempfile.mkstemp(
                            dir=self.storage_path, suffix=".tmp", prefix="news_"
                        )
                        try:
                            with _os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                                for ev in merged_news.values():
                                    fh.write(_json.dumps(_news_event_payload(ev)) + "\n")
                                fh.flush()
                                _os.fsync(fh.fileno())
                            _os.replace(tmp_path, self.news_path)
                        except Exception:
                            if _os.path.exists(tmp_path):
                                _os.unlink(tmp_path)
                            raise
                        self._news = merged_news
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except Exception as exc:  # noqa: BLE001
            print(f"[pit] Failed to persist news events: {exc}")

        return written

    def load_from_disk(self) -> int:
        """
        Load persisted records + news from storage_path into memory.

        Replaces current in-memory state with what is on disk. A corrupt or
        missing file fails closed (empty store + warning), never partially
        loaded state. Returns the number of records loaded.
        """
        import json as _json
        import os as _os

        loaded = 0
        records: dict[tuple, PointInTimeRecord] = {}
        path = self.records_path
        if _os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        raw = _json.loads(line)
                        rec = _pit_record_from_mapping(raw)
                        records[_record_key(rec)] = rec
                        loaded += 1
            except Exception as exc:  # noqa: BLE001 -- corrupt file -> fail closed
                print(f"[pit] Discarding corrupt record file {path}: {exc}")
                return 0

        news: dict[str, NewsEvent] = {}
        npath = self.news_path
        if _os.path.exists(npath):
            try:
                with open(npath, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        raw = _json.loads(line)
                        ev = _news_event_from_mapping(raw)
                        news[ev.event_id] = ev
            except Exception as exc:  # noqa: BLE001
                print(f"[pit] Discarding corrupt news file {npath}: {exc}")
                news = {}

        self._by_key = records
        self._news = news
        return loaded

    # -- ingestion -----------------------------------------------------------

    def upsert_records(self, records: Iterable[PointInTimeRecord]) -> int:
        """Insert/update records, deduplicated by vintage key. Returns accepted."""
        accepted = 0
        for rec in records:
            conf = float(rec.confidence)
            if not (0.0 <= conf <= 1.0):
                print(f"[pit] Rejecting record with confidence {conf} out of [0,1].")
                continue
            norm = PointInTimeRecord(
                event_time=_to_utc(rec.event_time),
                available_at=_to_utc(rec.available_at),
                source=rec.source,
                entity_id=rec.entity_id,
                field=rec.field,
                value=rec.value,
                revision_id=rec.revision_id,
                confidence=conf,
                retrieved_at=(
                    _to_utc(rec.retrieved_at)
                    if rec.retrieved_at is not None
                    else None
                ),
            )
            key = (
                norm.source,
                norm.entity_id,
                norm.field,
                norm.event_time,
                norm.revision_id,
            )
            self._by_key[key] = norm
            accepted += 1
        return accepted

    def upsert_news(self, events: Iterable[NewsEvent]) -> int:
        """Insert/update news events keyed by event_id."""
        accepted = 0
        for ev in events:
            self._news[ev.event_id] = ev
            accepted += 1
        return accepted

    # -- eligibility helpers -------------------------------------------------

    def _eligible(
        self,
        *,
        entity_ids: set[str],
        fields: set[str] | None,
        as_of: datetime,
        lookback: timedelta | None,
        resolution: BarResolution = "any",
    ) -> list[PointInTimeRecord]:
        """Point-in-time eligible records, optionally resolved to one bar kind.

        ``resolution='daily'`` prefers the daily-close records for an
        (entity, field) and only falls back to intraday bars when the entity has
        no daily record inside the window at all (a symbol ingested on the
        intraday feed only). ``_series`` then collapses that fallback to one
        observation per UTC date, so a daily series can never be hourly.
        """
        as_of_utc = _to_utc(as_of)
        floor = as_of_utc - lookback if lookback is not None else None
        out: list[PointInTimeRecord] = []
        has_daily: dict[tuple[str, str], bool] = {}
        by_entity = self._ensure_by_entity_synced()
        for eid in entity_ids:
            for rec in by_entity.get(eid, {}).values():
                if rec.available_at > as_of_utc:
                    continue
                if rec.entity_id not in entity_ids:
                    continue
                if fields is not None and rec.field not in fields:
                    continue
                if floor is not None and rec.event_time < floor:
                    continue
                # SPEC-W3-10 HIGH-1: intel fields carry a natural window TTL;
                # a derivation older than its window always expires to missing,
                # even if ``lookback`` is None or wider than the window.
                ttl = INTEL_FIELD_MAX_AGE.get(rec.field)
                if ttl is not None:
                    effective = ttl if lookback is None else min(lookback, ttl)
                    if rec.event_time < as_of_utc - effective:
                        continue
                intraday = _is_intraday_bar_record(rec)
                if resolution == "intraday":
                    if intraday:
                        out.append(rec)
                    continue
                out.append(rec)
                if resolution == "daily" and not intraday:
                    has_daily[(rec.entity_id, rec.field)] = True
        if resolution == "daily" and has_daily:
            out = [
                rec
                for rec in out
                if not _is_intraday_bar_record(rec)
                or not has_daily.get((rec.entity_id, rec.field), False)
            ]
        return out

    def _series(
        self,
        *,
        entity_id: str,
        field: str,
        as_of: datetime,
        lookback: timedelta | None = None,
        resolution: BarResolution = "any",
    ) -> pd.Series:
        """Point-in-time value series for one entity/field (latest vintage per event).

        ``resolution='daily'`` guarantees AT MOST ONE observation per UTC
        calendar date (the latest event_time of that date wins). That is the
        contract interday features and forward labels depend on: ``ret_20`` must
        be a 20-DAY return and ``horizon=5`` a 5-DAY label, even when the store
        also holds 48 hourly bars for the same symbol. ``resolution='any'``
        returns every eligible record and remains the fallback for a store that
        has no hourly bars yet.
        """
        recs = self._eligible(
            entity_ids={entity_id},
            fields={field},
            as_of=as_of,
            lookback=lookback,
            resolution=resolution,
        )
        # Per event_time, keep the latest available vintage as of as_of.
        # Deterministic tie-break on (available_at, revision_id) so equal
        # timestamps (e.g. as_of-stamped intel derivations) never flap
        # between runs based on insertion order.
        by_event: dict[datetime, PointInTimeRecord] = {}
        for rec in recs:
            cur = by_event.get(rec.event_time)
            if cur is None or (rec.available_at, rec.revision_id or "") > (
                cur.available_at,
                cur.revision_id or "",
            ):
                by_event[rec.event_time] = rec
        if not by_event:
            return pd.Series(dtype="float64")
        if resolution == "daily":
            # Defense in depth: even a same-day daily revision pair (or an
            # intraday-only fallback) collapses to a single close per UTC date,
            # so a daily series can never contain two rows for one day.
            per_calendar_date: dict[object, tuple[datetime, PointInTimeRecord]] = {}
            for event_time, rec in by_event.items():
                day = _to_utc(event_time).date()
                current = per_calendar_date.get(day)
                if current is None or event_time > current[0]:
                    per_calendar_date[day] = (event_time, rec)
            items = sorted(per_calendar_date.values(), key=lambda pair: pair[0])
        else:
            items = sorted(by_event.items(), key=lambda kv: kv[0])
        idx = [k for k, _ in items]
        vals = [pd.to_numeric(v.value, errors="coerce") for _, v in items]
        return pd.Series(vals, index=pd.DatetimeIndex(idx), dtype="float64")

    def query_asof(
        self,
        *,
        entity_ids: Iterable[str],
        fields: Iterable[str] | None,
        as_of: datetime,
        lookback: timedelta | None = None,
    ) -> pd.DataFrame:
        """
        Return latest eligible observation per entity/field as of `as_of`.

        Missing fields become explicit `<field>_missing` indicator columns; no
        value is ever backfilled from the future.
        """
        entity_set = set(entity_ids)
        field_set = set(fields) if fields is not None else None
        # Intel macro features (SPEC-W3-10) are materialized under "MACRO"
        # (and per symbol). Include "MACRO" in the eligibility scan whenever
        # an intel macro field is requested so symbol rows can fall back to
        # it; the frame index stays exactly the requested entity_ids.
        eligible_entities = set(entity_set)
        if field_set is not None and field_set.intersection(INTEL_MACRO_FIELDS):
            eligible_entities.add("MACRO")
        recs = self._eligible(
            entity_ids=eligible_entities,
            fields=field_set,
            as_of=as_of,
            lookback=lookback,
        )

        # (entity, field) -> latest by (event_time, available_at, revision_id).
        # The revision component makes ties (two derivations stamped with the
        # same as_of) deterministic; a ``value=None`` absence tombstone can
        # win and then reads as NaN -> ``<field>_missing == 1.0``.
        best: dict[tuple[str, str], PointInTimeRecord] = {}
        for rec in recs:
            key = (rec.entity_id, rec.field)
            cur = best.get(key)
            if cur is None or (
                rec.event_time,
                rec.available_at,
                rec.revision_id or "",
            ) > (cur.event_time, cur.available_at, cur.revision_id or ""):
                best[key] = rec

        # MACRO fallback (SPEC-W3-10): compare the symbol's own record with
        # the "MACRO" record by (event_time, available_at, revision_id) and
        # take the newer one, so a fresher MACRO observation -- or a fresher
        # MACRO absence tombstone -- supersedes an older per-symbol record.
        # No value is fabricated: when the winner is absent or has
        # ``value is None`` the cell stays NaN.
        if field_set is not None:
            for macro_field in sorted(set(INTEL_MACRO_FIELDS) & field_set):
                macro_rec = best.get(("MACRO", macro_field))
                if macro_rec is None:
                    continue
                macro_key = (
                    macro_rec.event_time,
                    macro_rec.available_at,
                    macro_rec.revision_id or "",
                )
                for entity in entity_set:
                    cur = best.get((entity, macro_field))
                    if cur is None or macro_key > (
                        cur.event_time,
                        cur.available_at,
                        cur.revision_id or "",
                    ):
                        best[(entity, macro_field)] = macro_rec

        columns = sorted(field_set) if field_set is not None else sorted(
            {f for _, f in best}
        )
        index = sorted(entity_set)
        frame = pd.DataFrame(index=index, columns=columns, dtype="float64")
        for (entity, field), rec in best.items():
            if field in frame.columns and entity in frame.index:
                frame.loc[entity, field] = pd.to_numeric(rec.value, errors="coerce")

        # Missing indicators BEFORE any fill: 1.0 where absent, else 0.0.
        for col in list(frame.columns):
            frame[f"{col}_missing"] = frame[col].isna().astype("float64")
        return frame

    # -- snapshot builders ---------------------------------------------------

    def build_interday_snapshot(
        self,
        *,
        universe: Iterable[str],
        as_of: datetime,
        news_tau: timedelta,
    ) -> FeatureSnapshot:
        """Build daily strategic features for the strategist (see Module A)."""
        as_of_utc = _to_utc(as_of)
        universe = list(universe)
        price_lookback = timedelta(days=500)
        # SPEC-W3-10 I1: the 7 intel:* columns are ALWAYS emitted in the
        # snapshot (like news_intensity). Absent intel stays NaN before
        # ``_add_missing_indicators`` so ``intel:<field>_missing == 1.0``
        # and every surviving consumer treats it as structured missingness,
        # never as a fabricated 0.0. They are OPTIONAL in
        # ``src.startup_contract.OPTIONAL_INTERDAY_FEATURE_COLUMNS`` so the
        # startup feature-coverage contract is unaffected.
        news_events = list(self._news.values())
        embedding_dim = (
            int(np.asarray(news_events[0].embedding).shape[0]) if news_events else 1
        )

        rows: dict[str, dict[str, float]] = {}
        # Symbol-independent macro state: identical for every symbol, so it is
        # fetched once per call outside the per-symbol loop (100% identical
        # outputs, multi-symbol training stays fast).
        _macro_y3m = self._latest_value(symbol="US3M", field="yield", as_of=as_of_utc)
        _macro_y2 = self._latest_value(symbol="US2Y", field="yield", as_of=as_of_utc)
        _macro_y5 = self._latest_value(symbol="US5Y", field="yield", as_of=as_of_utc)
        _macro_y10 = self._latest_value(symbol="US10Y", field="yield", as_of=as_of_utc)
        _macro_curve_10y_2y = (
            _macro_y10 - _macro_y2
            if _macro_y10 is not None and _macro_y2 is not None
            else None
        )
        _macro_curve_10y_3m = (
            _macro_y10 - _macro_y3m
            if _macro_y10 is not None and _macro_y3m is not None
            else None
        )
        _macro_curve_curvature = (
            2.0 * _macro_y5 - _macro_y2 - _macro_y10
            if _macro_y10 is not None and _macro_y2 is not None and _macro_y5 is not None
            else None
        )
        _macro_cpi_index = self._series(
            entity_id="CPI", field="index", as_of=as_of_utc, lookback=None
        ).dropna()
        _macro_cpi_yoy = _yoy_percent(_macro_cpi_index, 12)
        _macro_cpi_yoy_chg: float | None = None
        if len(_macro_cpi_index) >= 16:
            _macro_yoy_now = _yoy_percent(_macro_cpi_index, 12, end=-1)
            _macro_yoy_prev = _yoy_percent(_macro_cpi_index.iloc[:-3], 12, end=-1)
            if _macro_yoy_now is not None and _macro_yoy_prev is not None:
                _macro_cpi_yoy_chg = _macro_yoy_now - _macro_yoy_prev
        _macro_unrate = self._series(
            entity_id="UNEMPLOYMENT", field="rate", as_of=as_of_utc, lookback=None
        ).dropna()
        _macro_unemployment = (
            float(_macro_unrate.iloc[-1]) if not _macro_unrate.empty else None
        )
        _macro_unemployment_chg = (
            float(_macro_unrate.iloc[-1]) - float(_macro_unrate.iloc[-4])
            if len(_macro_unrate) >= 4
            else None
        )
        _macro_fed_funds = self._latest_value(
            symbol="FEDFUNDS", field="rate", as_of=as_of_utc
        )
        for symbol in universe:
            # resolution='daily': interday features (ret_20, vol_63, drawdown)
            # are DAILY statistics. Without it a store holding hourly bars made
            # ret_20 a 20-hour return.
            close = self._series(
                entity_id=symbol,
                field="close",
                as_of=as_of_utc,
                lookback=price_lookback,
                resolution="daily",
            ).dropna()
            feats: dict[str, float] = {}
            if not close.empty:
                feats["ret_20"] = _horizon_return(close, 20)
                feats["ret_63"] = _horizon_return(close, 63)
                feats["ret_126"] = _horizon_return(close, 126)
                feats["ret_252"] = _horizon_return(close, 252)
                daily = close.pct_change().dropna()
                feats["vol_20"] = _annualized_vol(daily, 20)
                feats["vol_63"] = _annualized_vol(daily, 63)
                feats["vol_126"] = _annualized_vol(daily, 126)
                feats["drawdown_252"] = _drawdown(close, 252)

            # Point-in-time macro / yield curve (shared across symbols).
            if _macro_curve_10y_2y is not None:
                feats["curve_10y_2y"] = _macro_curve_10y_2y
            if _macro_curve_10y_3m is not None:
                feats["curve_10y_3m"] = _macro_curve_10y_3m
            if _macro_curve_curvature is not None:
                feats["curve_curvature"] = _macro_curve_curvature

            # Political-economical state: inflation, labor, policy rate.
            # All series are vintage-gated by _series (available_at <= as_of).
            if _macro_cpi_yoy is not None:
                feats["cpi_yoy"] = _macro_cpi_yoy
            if _macro_cpi_yoy_chg is not None:
                feats["cpi_yoy_chg_3m"] = _macro_cpi_yoy_chg
            if _macro_unemployment is not None:
                feats["unemployment"] = _macro_unemployment
            if _macro_unemployment_chg is not None:
                feats["unemployment_chg_3m"] = _macro_unemployment_chg
            if _macro_fed_funds is not None:
                feats["fed_funds_rate"] = _macro_fed_funds

            # SEC filing age (days since latest filing available as of as_of).
            filing_age = self._filing_age_days(symbol=symbol, as_of=as_of_utc)
            if filing_age is not None:
                feats["filing_age_days"] = filing_age

            _direction, intensity = build_news_embedding_state(
                news_events,
                symbol=symbol,
                as_of=as_of_utc,
                tau=news_tau,
                embedding_dim=embedding_dim,
            )
            feats["news_intensity"] = intensity

            # SPEC-W3-10: ALWAYS populate the 7 intel:* fields from the PIT
            # store at ``as_of_utc`` (``available_at <= as_of_utc``, natural
            # window TTL, and ``_add_missing_indicators`` provide the rest).
            # Absent fields stay NaN so
            # ``_add_missing_indicators`` emits
            # ``intel:<field>_missing == 1.0`` (never a fabricated 0.0).
            # Macro fields: compare the symbol record with the "MACRO"
            # record by (event_time, available_at, revision_id) and take the
            # newer one -- a fresher MACRO observation or absence tombstone
            # supersedes an older per-symbol record; a ``value=None`` winner
            # leaves the cell NaN.
            for intel_field in INTEL_FEATURE_FIELDS:
                if intel_field in INTEL_MACRO_FIELDS:
                    symbol_rec = self._latest_intel_record(
                        entity_id=symbol, field=intel_field, as_of=as_of_utc
                    )
                    macro_rec = self._latest_intel_record(
                        entity_id="MACRO", field=intel_field, as_of=as_of_utc
                    )
                    winner = symbol_rec
                    if macro_rec is not None:
                        if symbol_rec is None:
                            winner = macro_rec
                        elif (
                            macro_rec.event_time,
                            macro_rec.available_at,
                            macro_rec.revision_id or "",
                        ) > (
                            symbol_rec.event_time,
                            symbol_rec.available_at,
                            symbol_rec.revision_id or "",
                        ):
                            winner = macro_rec
                    intel_value = (
                        winner.value
                        if winner is not None and winner.value is not None
                        else None
                    )
                else:
                    intel_value = self._latest_value(
                        symbol=symbol, field=intel_field, as_of=as_of_utc
                    )
                feats[intel_field] = (
                    float(intel_value)
                    if intel_value is not None
                    else float("nan")
                )

            rows[symbol] = feats

        frame = pd.DataFrame.from_dict(rows, orient="index")
        frame = frame.sort_index()
        frame = _add_missing_indicators(frame)

        intel_columns = [
            c
            for c in frame.columns
            if isinstance(c, str)
            and c.startswith("intel:")
            and not c.endswith("_missing")
        ]
        if intel_columns:
            indicator_cols = [f"{c}_missing" for c in intel_columns]
            intel_missing_count = int(frame[indicator_cols].sum().sum())
            intel_features_present = intel_missing_count < (
                len(intel_columns) * len(frame)
            )
        else:
            intel_missing_count = len(INTEL_FEATURE_FIELDS) * len(universe)
            intel_features_present = False
        if intel_missing_count > 0:
            _LOGGER.info(
                "[data] intel features partially/absent: %d/%d intel cells "
                "missing at %s (neutral treatment: intel:<field>_missing == 1.0; "
                "existing columns unchanged)",
                intel_missing_count,
                len(INTEL_FEATURE_FIELDS) * len(universe),
                as_of_utc.isoformat(),
            )

        lineage = {
            "as_of": as_of_utc.isoformat(),
            "horizon": "interday",
            "n_symbols": str(len(universe)),
            "store": self.storage_path,
            "intel_features_present": (
                "true" if intel_features_present else "false"
            ),
            "intel_missing_count": str(intel_missing_count),
        }
        return FeatureSnapshot(
            frame=frame, as_of=as_of_utc, horizon="interday", lineage=lineage
        )

    def build_intraday_snapshot(
        self,
        *,
        symbols: Iterable[str],
        as_of: datetime,
        lookback_minutes: int,
    ) -> FeatureSnapshot:
        """
        Build intraday tactical execution-timing features (see Module A).

        Every input is a point-in-time series filtered to
        ``available_at <= as_of`` inside the requested lookback, so an
        in-progress bar can never leak its (still unknowable) close: intraday
        records are stamped ``available_at = bar_start + bar_duration``. The
        bar series are then capped to the most recent
        ``config.MAX_INTRADAY_LOOKBACK_BARS`` bars, so windowed statistics
        (``ret_5m``, realized vol, ``volume_percentile``) are computed over the
        same bounded window the platform ingests and advertises -- never an
        unbounded amount of history.

        Bar series are resolved with ``resolution='intraday'`` (hourly bars
        only), so a same-day DAILY close record can never outrank a fresher
        hourly bar and mix a daily price with a bar range. When the store holds
        no hourly bars at all (first run, ingest failure) the resolution falls
        back to every close vintage, so the snapshot still reports a
        ``last_price`` instead of NaN -- and that provenance is made EXPLICIT:
        ``last_price_is_daily`` is 1.0 (``lineage['price_sources'][symbol] ==
        'daily_close'``) exactly when the price came from the daily fallback, so
        the executor can never label a daily close an ``intraday_close``
        (SPEC-W1-08).

        Derived bar features (all optional, all NaN-safe):
          * ``last_price``         close of the most recent eligible bar.
          * ``last_price_is_daily`` 1.0 when ``last_price`` is a DAILY close
                                   (the intraday series was empty), else 0.0.
          * ``ret_1m``/``ret_5m``  close[-1]/close[-k] - 1 (k=2 resp. k=6; with
                                   2..5 bars ``ret_5m`` falls back to close[0]).
          * ``realized_vol_30m/60m`` stddev(bar returns) * sqrt(bars per year),
                                   annualized from the observed median bar spacing
                                   (hourly bars => ~8760 periods/year).
          * ``vwap_distance``      last_price / vwap - 1.
          * ``bar_range_bps``      (high - low) / last_price * 1e4 — a
                                   microstructure/volatility proxy per bar.
          * ``volume_percentile``  percentile rank of the latest bar volume
                                   within the lookback (explicit
                                   ``volume_percentile`` records win when a
                                   provider supplies them).
          * ``bar_volume``         volume of the latest eligible bar (NaN when
                                   the store holds no volume bars), read by
                                   the executor's participation cap.
          * ``price_age_seconds``  as_of - latest eligible bar's available_at,
                                   so the caller can enforce staleness limits.

        Quote-dependent fields (``bid``/``ask``/``spread_bps``) are kept
        EXPLICIT when absent: the ``*_missing`` indicator carries 1.0 instead of
        silently pretending a zero spread.
        """
        as_of_utc = _to_utc(as_of)
        symbols = list(symbols)
        lookback = timedelta(minutes=lookback_minutes)
        # Hard cap on how many bars a single intraday lookback may consume
        # (config.MAX_INTRADAY_LOOKBACK_BARS, 48 by default = a full weekend gap
        # of hourly bars). It is applied AFTER the point-in-time lookback filter,
        # so a too-generous lookback can never widen the windowed statistics
        # beyond what the platform advertises -- the series are the most recent
        # ``max_bars`` eligible bars, exactly what the store retains.
        max_bars = int(getattr(config, "MAX_INTRADAY_LOOKBACK_BARS", 0) or 0)

        def _cap(series: "pd.Series") -> "pd.Series":
            if max_bars > 0 and len(series) > max_bars:
                return series.iloc[-max_bars:]
            return series

        def _bar_series(symbol: str, field: str) -> tuple["pd.Series", bool]:
            """Hourly bars first, daily closes only as a fallback.

            ``resolution='intraday'`` keeps the snapshot priced off BAR closes:
            with ``'any'`` a same-day daily close (stamped at the session's last
            bar completion) outranked the newest hourly bar, so
            ``last_price``/``ret_1m``/``bar_range_bps`` could mix a daily value
            with a bar range. A store with no hourly bars yet (first run, or an
            intraday ingest failure) still degrades to the daily close instead
            of returning NaN.

            Returns ``(series, is_intraday)``: ``is_intraday`` is False when
            the values came from the ``resolution='any'`` fallback, i.e. they
            are DAILY closes. The caller must then label any price derived from
            them as ``daily_close`` (SPEC-W1-08) instead of silently calling a
            daily close an intraday one.
            """
            series = self._series(
                entity_id=symbol,
                field=field,
                as_of=as_of_utc,
                lookback=lookback,
                resolution="intraday",
            ).dropna()
            is_intraday = not series.empty
            if not is_intraday:
                series = self._series(
                    entity_id=symbol,
                    field=field,
                    as_of=as_of_utc,
                    lookback=lookback,
                    resolution="any",
                ).dropna()
            return _cap(series), is_intraday

        rows: dict[str, dict[str, float]] = {}
        # symbol -> the real provenance of ``last_price`` (SPEC-W1-08).
        price_sources: dict[str, str] = {}
        for symbol in symbols:
            close, close_is_intraday = _bar_series(symbol, "close")
            high, _ = _bar_series(symbol, "high")
            low, _ = _bar_series(symbol, "low")
            volume, _ = _bar_series(symbol, "volume")
            vwap = self._latest_value(symbol=symbol, field="vwap", as_of=as_of_utc)
            # SPEC-W2-04 I3: the quote is resolved as a RECORD (value + stamp) so
            # its age is real evidence, not an assumption. A store with no bid/
            # ask records leaves the columns absent (legacy spread_bps path).
            bid_rec = self._latest_record(
                symbol=symbol, field="bid", as_of=as_of_utc
            )
            ask_rec = self._latest_record(
                symbol=symbol, field="ask", as_of=as_of_utc
            )
            bid = None if bid_rec is None else _as_float_or_nan(bid_rec.value)
            ask = None if ask_rec is None else _as_float_or_nan(ask_rec.value)
            order_flow = self._latest_value(
                symbol=symbol, field="order_flow_imbalance", as_of=as_of_utc
            )
            volume_pct = self._latest_value(
                symbol=symbol, field="volume_percentile", as_of=as_of_utc
            )

            feats: dict[str, float] = {}
            last_price = float(close.iloc[-1]) if not close.empty else float("nan")
            feats["last_price"] = last_price
            # Provenance of the price above: 1.0 means the intraday series was
            # empty and a DAILY close was used, so the executor must report
            # ``daily_close`` (and still enforce the freshness gate) rather than
            # mislabel it ``intraday_close``.
            used_daily_fallback = (not close_is_intraday) and not close.empty
            feats["last_price_is_daily"] = 1.0 if used_daily_fallback else 0.0
            price_sources[symbol] = (
                "daily_close" if used_daily_fallback else "intraday_close"
            )
            if len(close) >= 2:
                feats["ret_1m"] = float(close.iloc[-1] / close.iloc[-2] - 1.0)
            if len(close) >= 6:
                feats["ret_5m"] = float(close.iloc[-1] / close.iloc[-6] - 1.0)
            elif len(close) >= 2:
                # Short lookbacks must still produce a usable momentum feature
                # (4 hourly bars of a 120-minute-style window, etc.).
                first = float(close.iloc[0])
                if first > 0 and np.isfinite(first):
                    feats["ret_5m"] = float(close.iloc[-1] / first - 1.0)
            if len(close) >= 2:
                bar_returns = close.pct_change().dropna()
                periods_per_year = _intraday_periods_per_year(close.index)
                feats["realized_vol_30m"] = _annualized_vol(
                    bar_returns, 30, periods_per_year
                )
                feats["realized_vol_60m"] = _annualized_vol(
                    bar_returns, 60, periods_per_year
                )
            # Explicitly NaN (not omitted) so `<field>_missing` reports 1.0.
            feats["vwap_distance"] = float("nan")
            if vwap is not None and vwap > 0 and np.isfinite(last_price):
                feats["vwap_distance"] = last_price / vwap - 1.0
            if (
                not high.empty
                and not low.empty
                and np.isfinite(last_price)
                and last_price > 0
            ):
                bar_high = float(high.iloc[-1])
                bar_low = float(low.iloc[-1])
                if np.isfinite(bar_high) and np.isfinite(bar_low):
                    feats["bar_range_bps"] = (
                        (bar_high - bar_low) / last_price * 1.0e4
                    )
            if volume_pct is not None:
                feats["volume_percentile"] = volume_pct
            elif not volume.empty:
                feats["volume_percentile"] = _percentile_rank(volume)
            # The latest bar's traded volume, exposed as a REAL feature so the
            # executor's participation cap (MAX_PARTICIPATION_PCT) is a genuine
            # liquidity constraint instead of a notional-only guess. A store
            # with no volume bars reports NaN (-> ``bar_volume_missing`` = 1.0)
            # rather than omitting the field, so "unknown liquidity" can never
            # be mistaken for "unlimited liquidity".
            feats["bar_volume"] = (
                float(volume.iloc[-1]) if not volume.empty else float("nan")
            )
            # -- quote block (SPEC-W2-04 I3) --------------------------------
            # bid/ask are exposed as REAL features (the executor's net-edge
            # hurdle reads them) together with the age of the OLDER leg. A
            # one-sided book reports NaN age, i.e. an unprovable quote.
            if bid_rec is not None or ask_rec is not None:
                feats["bid"] = float("nan") if bid is None else float(bid)
                feats["ask"] = float("nan") if ask is None else float(ask)
                if bid_rec is not None and ask_rec is not None:
                    bid_age = _quote_leg_age_seconds(bid_rec, as_of_utc)
                    ask_age = _quote_leg_age_seconds(ask_rec, as_of_utc)
                    feats["quote_age_seconds"] = _combine_quote_leg_ages(
                        bid_age, ask_age
                    )
                else:
                    feats["quote_age_seconds"] = float("nan")
            # Explicitly NaN (not omitted) so `<field>_missing` reports 1.0.
            # A crossed (ask < bid) or stale book has NO honest spread: it must
            # not look like the cheapest possible execution.
            feats["spread_bps"] = float("nan")
            quote_age = feats.get("quote_age_seconds", float("nan"))
            if (
                bid is not None
                and ask is not None
                and bid > 0.0
                and ask > 0.0
                and ask >= bid
                and np.isfinite(quote_age)
                and quote_age >= 0.0
                and quote_age <= float(config.MAX_DATA_STALENESS_SECONDS)
            ):
                midpoint = (bid + ask) / 2.0
                feats["spread_bps"] = (ask - bid) / midpoint * 10000.0
            # SPEC-W2-04 I6: the SAME causal ATR the live hurdle and the replay
            # charge, computed off this snapshot's own bars.
            feats["atr_bps"] = float("nan")
            if not high.empty and not low.empty:
                atr_frame = pd.DataFrame(
                    {
                        "high": pd.to_numeric(high, errors="coerce"),
                        "low": pd.to_numeric(low, errors="coerce"),
                        "close": pd.to_numeric(close, errors="coerce"),
                    }
                )
                atr_value = causal_atr_bps(atr_frame, as_of_utc)
                if atr_value is not None:
                    feats["atr_bps"] = float(atr_value)
            feats["order_flow_imbalance"] = (
                float("nan") if order_flow is None else order_flow
            )

            # The age must describe the SAME record that priced the snapshot:
            # prefer the newest hourly bar, fall back to any close vintage.
            latest_bar = self._latest_bar(
                symbol=symbol,
                as_of=as_of_utc,
                lookback=lookback,
                resolution="intraday",
            ) or self._latest_bar(
                symbol=symbol, as_of=as_of_utc, lookback=lookback
            )
            if latest_bar is not None:
                feats["price_age_seconds"] = (
                    as_of_utc - _to_utc(latest_bar.available_at)
                ).total_seconds()

            rows[symbol] = feats

        frame = pd.DataFrame.from_dict(rows, orient="index").sort_index()
        frame = _add_missing_indicators(
            frame, skip={"last_price", "last_price_is_daily"}
        )
        lineage = {
            "as_of": as_of_utc.isoformat(),
            "horizon": "intraday",
            "lookback_minutes": str(lookback_minutes),
            # Per-symbol price provenance so a caller can audit -- or recover --
            # which resolution actually priced the snapshot (SPEC-W1-08).
            "price_sources": price_sources,
        }
        return FeatureSnapshot(
            frame=frame, as_of=as_of_utc, horizon="intraday", lineage=lineage
        )

    # -- small point-in-time helpers ----------------------------------------

    def _latest_bar(
        self,
        *,
        symbol: str,
        as_of: datetime,
        lookback: timedelta | None = None,
        resolution: BarResolution = "any",
    ) -> PointInTimeRecord | None:
        """Newest eligible close record (bar) for one symbol, or None.

        ``resolution='intraday'`` restricts the answer to hourly bars, which is
        what ``price_age_seconds`` must report when the snapshot was priced off
        bars.
        """
        recs = self._eligible(
            entity_ids={symbol},
            fields={"close"},
            as_of=as_of,
            lookback=lookback,
            resolution=resolution,
        )
        if not recs:
            return None
        return max(recs, key=lambda r: (r.event_time, r.available_at))

    def coverage_report(
        self,
        symbols: Iterable[str],
        as_of: datetime,
        fields: Iterable[str] = ("close",),
        max_staleness_seconds: float | None = None,
    ) -> dict[str, dict]:
        """
        Per-symbol data coverage/freshness as of `as_of` (startup contract input).

        Only records with ``available_at <= as_of`` are considered, so a
        historical value can never masquerade as "fresh".

        Returns ``{symbol: {...}}`` where each entry has:
          * ``last_available_at`` — newest eligible ``available_at`` for the
            requested fields (``None`` when nothing is available yet).
          * ``age_seconds``       — ``as_of - last_available_at`` (``None``).
          * ``has_price``         — a numeric ``close`` is available.
          * ``fields_present``    — requested fields with >= 1 eligible record.
          * ``is_fresh``          — data exists and, when
            ``max_staleness_seconds`` is given, ``age_seconds`` is within it.
        """
        as_of_utc = _to_utc(as_of)
        field_tuple = tuple(dict.fromkeys(str(f) for f in fields))
        field_set = set(field_tuple)
        report: dict[str, dict] = {}
        for symbol in symbols:
            eligible = [
                rec
                for rec in self._by_key.values()
                if rec.entity_id == symbol and rec.available_at <= as_of_utc
            ]
            # `has_price` is field-list independent: a fresh close is meaningful
            # to every caller, even when it only asked about macro fields.
            has_price = False
            for rec in eligible:
                if rec.field != "close":
                    continue
                price = pd.to_numeric(rec.value, errors="coerce")
                if pd.notna(price) and np.isfinite(float(price)) and float(price) > 0:
                    has_price = True
                    break

            requested = [rec for rec in eligible if rec.field in field_set]
            last_available_at = (
                max(rec.available_at for rec in requested) if requested else None
            )
            age_seconds = (
                (as_of_utc - _to_utc(last_available_at)).total_seconds()
                if last_available_at is not None
                else None
            )
            is_fresh = age_seconds is not None and (
                max_staleness_seconds is None
                or age_seconds <= float(max_staleness_seconds)
            )
            report[symbol] = {
                "last_available_at": last_available_at,
                "age_seconds": age_seconds,
                "has_price": has_price,
                "fields_present": tuple(
                    f for f in field_tuple if any(r.field == f for r in requested)
                ),
                "is_fresh": is_fresh,
            }
        return report

    def _latest_record(
        self,
        *,
        symbol: str,
        field: str,
        as_of: datetime,
        resolution: BarResolution = "any",
    ) -> "PointInTimeRecord | None":
        """Newest eligible RECORD for one symbol/field, or None.

        Used where the record's own ``available_at`` matters (a quote's age is
        evidence, not a guess): the value alone cannot say how fresh it is.
        """
        recs = self._eligible(
            entity_ids={symbol},
            fields={field},
            as_of=as_of,
            lookback=None,
            resolution=resolution,
        )
        if not recs:
            return None
        return max(recs, key=lambda r: (r.event_time, r.available_at))

    def _latest_intel_record(
        self, *, entity_id: str, field: str, as_of: datetime
    ) -> PointInTimeRecord | None:
        """Latest TTL-eligible record for one (entity, field), or ``None``.

        Selected by ``(event_time, available_at, revision_id or "")`` so a
        newer absence tombstone can win and read as structured missingness
        (SPEC-W3-10 HIGH-1/HIGH-2).
        """
        recs = self._eligible(
            entity_ids={entity_id}, fields={field}, as_of=as_of, lookback=None
        )
        if not recs:
            return None
        return max(
            recs,
            key=lambda r: (r.event_time, r.available_at, r.revision_id or ""),
        )

    def _latest_value(
        self, *, symbol: str, field: str, as_of: datetime
    ) -> float | None:
        series = self._series(entity_id=symbol, field=field, as_of=as_of)
        if series.empty:
            return None
        val = float(series.iloc[-1])
        return None if np.isnan(val) else val

    def _filing_age_days(self, *, symbol: str, as_of: datetime) -> float | None:
        recs = self._eligible(
            entity_ids={symbol}, fields={"filing_date"}, as_of=as_of, lookback=None
        )
        if not recs:
            return None
        latest = max(recs, key=lambda r: r.event_time)
        return (_to_utc(as_of) - latest.event_time).total_seconds() / 86400.0

    def return_panel(
        self, *, universe: Iterable[str], as_of: datetime, lookback_days: int = 400
    ) -> pd.DataFrame:
        """Wide point-in-time daily-return panel (columns=symbols) up to as_of."""
        cols: dict[str, pd.Series] = {}
        for symbol in universe:
            # resolution='daily': a return PANEL is daily; hourly bars in the
            # store must never turn a 1-day return into a 1-hour return.
            close = self._series(
                entity_id=symbol,
                field="close",
                as_of=as_of,
                lookback=timedelta(days=lookback_days),
                resolution="daily",
            ).dropna()
            if not close.empty:
                cols[symbol] = close.pct_change().dropna()
        if not cols:
            return pd.DataFrame()
        return pd.DataFrame(cols).sort_index()

    def close_panel(
        self,
        *,
        universe: Iterable[str],
        end: datetime,
        lookback_days: int = 400,
    ) -> pd.DataFrame:
        """
        Long-form point-in-time daily closes (timestamp, symbol, close).

        This is the label-building input: every row respects
        available_at <= end so training labels can never see revised prices.

        Exactly ONE row per (symbol, UTC calendar date), because the series is
        resolved with ``resolution='daily'``: a store that also holds hourly
        intraday bars can therefore not turn
        ``build_forward_return_labels(horizon=5)`` into a 5-HOUR label. A symbol
        ingested only on the intraday feed is resampled to its last completed
        bar per UTC date instead of being dropped.
        """
        rows: list[pd.DataFrame] = []
        for symbol in universe:
            # resolution='daily': this frame feeds build_forward_return_labels,
            # where horizon=5 must mean 5 TRADING DAYS. Hourly bars leaking in
            # here made it 5 hours (a 5x-too-short label the model overfits).
            close = self._series(
                entity_id=symbol,
                field="close",
                as_of=_to_utc(end),
                lookback=timedelta(days=int(lookback_days)),
                resolution="daily",
            ).dropna()
            if close.empty:
                continue
            rows.append(
                pd.DataFrame(
                    {
                        "timestamp": close.index,
                        "symbol": symbol,
                        "close": close.to_numpy(dtype="float64"),
                    }
                )
            )
        if not rows:
            return pd.DataFrame(columns=["timestamp", "symbol", "close"])
        out = pd.concat(rows, ignore_index=True)
        return out.sort_values(["symbol", "timestamp"], kind="mergesort")


def _horizon_return(close: pd.Series, horizon: int) -> float:
    if len(close) <= horizon:
        return float("nan")
    return float(close.iloc[-1] / close.iloc[-1 - horizon] - 1.0)


def _yoy_percent(
    series: pd.Series, periods: int, *, end: int = -1
) -> float | None:
    """Year-over-year percent change ending at position `end` (PIT-safe).

    Returns None when insufficient history exists so callers can omit the
    feature instead of fabricating a value.
    """
    if series.empty:
        return None
    n = len(series)
    end_idx = end % n if n else 0
    if end_idx < 0:
        end_idx += n
    if end_idx < periods or n <= periods:
        return None
    now = float(series.iloc[end_idx])
    past = float(series.iloc[end_idx - periods])
    if past == 0.0 or not np.isfinite(now) or not np.isfinite(past):
        return None
    return now / past - 1.0


def _intraday_periods_per_year(index: pd.Index, *, fallback: float = 390.0) -> float:
    """Annualization factor for intraday bar returns, from observed bar spacing.

    Wall-clock minutes per year divided by the median bar spacing (hourly bars
    => ~8760). Deriving it from the data keeps the feature scale-free when a
    symbol's bars are not minute-spaced; ``fallback`` is used when fewer than
    two timestamps exist.
    """
    if len(index) < 2:
        return float(fallback)
    try:
        spacing = pd.Series(pd.DatetimeIndex(index)).diff().dropna()
    except (TypeError, ValueError):
        return float(fallback)
    if spacing.empty:
        return float(fallback)
    minutes = float(spacing.median().total_seconds()) / 60.0
    if not np.isfinite(minutes) or minutes <= 0:
        return float(fallback)
    return float(365.0 * 24.0 * 60.0) / minutes


def _percentile_rank(series: pd.Series) -> float:
    """Fraction of observations <= the last one, in [0, 1] (NaN when empty)."""
    values = series.dropna()
    if values.empty:
        return float("nan")
    latest = float(values.iloc[-1])
    if not np.isfinite(latest):
        return float("nan")
    return float((values.astype("float64") <= latest).mean())


def _annualized_vol(
    returns: pd.Series, window: int, periods_per_year: float = _TRADING_DAYS_PER_YEAR
) -> float:
    if len(returns) < 2:
        return float("nan")
    window_returns = returns.iloc[-window:]
    if len(window_returns) < 2:
        return float("nan")
    return float(window_returns.std(ddof=1) * np.sqrt(periods_per_year))


def _drawdown(close: pd.Series, window: int) -> float:
    if close.empty:
        return float("nan")
    window_close = close.iloc[-window:]
    peak = float(window_close.max())
    if peak <= 0:
        return float("nan")
    return float(window_close.iloc[-1] / peak - 1.0)


def _add_missing_indicators(
    frame: pd.DataFrame, skip: set[str] | None = None
) -> pd.DataFrame:
    """Append `<col>_missing` indicators, then fill NaNs with 0.0 (no backfill)."""
    skip = skip or set()
    if frame.empty:
        return frame
    for col in list(frame.columns):
        if col in skip or col.endswith("_missing"):
            continue
        frame[f"{col}_missing"] = frame[col].isna().astype("float64")
    fill_cols = [c for c in frame.columns if c not in skip]
    frame[fill_cols] = frame[fill_cols].fillna(0.0)
    return frame
