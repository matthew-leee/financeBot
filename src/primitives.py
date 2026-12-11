"""Shared verified primitives for financeBot.

Single source of truth for:
  1. Total finiteness & numeric validation (eliminates NaN/Inf/bool bypasses).
  2. Authoritative symbol canonicalization (never mangles BRK-B or EUSD into crypto).
  3. Order-preserving UTC timestamps (fixed 6-digit microseconds -> SQLite & lexicographical
     order == true chronological order; eliminates '.' < 'Z' replay inversions).
  4. Atomic durable JSON persistence (temp + fsync + os.replace; fail-closed on corruption).
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from typing import Any, Iterable

import config

# Known crypto base tickers (augmented dynamically by config.CRYPTO_SYMBOLS).
_KNOWN_CRYPTO_BASES: frozenset[str] = frozenset(
    {
        "BTC",
        "ETH",
        "SOL",
        "HYPE",
        "DOGE",
        "AVAX",
        "LINK",
        "XRP",
        "ADA",
        "LTC",
        "DOT",
        "ATOM",
        "UNI",
        "AAVE",
        "ARB",
        "OP",
        "SUI",
        "APT",
        "MATIC",
        "POL",
        "BCH",
        "SHIB",
        "PEPE",
        "WIF",
        "NEAR",
        "TRX",
        "TON",
        "BNB",
    }
)
_CRYPTO_QUOTES: tuple[str, ...] = ("USDT", "USDC", "USD")


def _crypto_bases(extra_symbols: Iterable[str] | None = None) -> set[str]:
    bases = set(_KNOWN_CRYPTO_BASES)
    for sym in getattr(config, "CRYPTO_SYMBOLS", ()) or ():
        s = str(sym or "").strip().upper()
        if "/" in s:
            bases.add(s.split("/", 1)[0])
        elif "-" in s:
            bases.add(s.split("-", 1)[0])
        elif s:
            bases.add(s)
    if extra_symbols:
        for sym in extra_symbols:
            s = str(sym or "").strip().upper()
            if "/" in s:
                bases.add(s.split("/", 1)[0])
    return bases


def canonical_symbol(symbol: object, *, extra_crypto: Iterable[str] | None = None) -> str:
    """Canonicalize symbol without EVER mangling US equity tickers into crypto pairs.

    Examples:
        'BTC/USD', 'BTC-USD', 'BTCUSD', 'btc/usd' -> 'BTC/USD'
        'BRK-B', 'BF-B'                           -> 'BRK-B', 'BF-B' (preserved!)
        'EUSD', 'SUSD', 'MUSD'                    -> 'EUSD', 'SUSD', 'MUSD' (preserved!)
    """
    text = str(symbol or "").strip().upper()
    if not text:
        return ""
    bases = _crypto_bases(extra_crypto)
    if "/" in text:
        base, quote = text.split("/", 1)
        return f"{base.strip()}/{quote.strip()}"
    if "-" in text:
        base, quote = text.split("-", 1)
        if base in bases and quote in _CRYPTO_QUOTES:
            return f"{base}/{quote}"
        return text
    for quote in _CRYPTO_QUOTES:
        if text.endswith(quote) and len(text) > len(quote):
            base = text[: -len(quote)]
            if base in bases:
                return f"{base}/{quote}"
    return text


def is_crypto_asset(symbol: object) -> bool:
    """True iff symbol is a crypto pair (never True for US equities like BRK-B or EUSD)."""
    canon = canonical_symbol(symbol)
    if not canon:
        return False
    if "/" in canon:
        return True
    return canon in _crypto_bases()


def is_finite_number(value: object) -> bool:
    """True iff value is a real finite int/float/Decimal (never bool, NaN, or Inf)."""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, Decimal):
        return value.is_finite()
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    return False


def finite_or_none(value: object) -> float | None:
    """Coerce value to a finite float, else None (rejects bool, NaN, Inf, non-numeric)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def require_finite(value: object, name: str = "value") -> float:
    """Return finite float or raise ValueError (rejects bool, NaN, Inf)."""
    num = finite_or_none(value)
    if num is None:
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return num


def require_positive(value: object, name: str = "value") -> float:
    num = require_finite(value, name)
    if num <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return num


def require_nonnegative(value: object, name: str = "value") -> float:
    num = require_finite(value, name)
    if num < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return num


def safe_exp_clamped(exponent: float, *, low: float, high: float) -> float:
    """Compute clip(exp(exponent), low, high) without ever raising OverflowError."""
    x = require_finite(exponent, "exponent")
    lo = require_positive(low, "low")
    hi = require_positive(high, "high")
    if lo > hi:
        raise ValueError(f"low ({lo}) must be <= high ({hi})")
    log_lo = math.log(lo)
    log_hi = math.log(hi)
    if x <= log_lo:
        return lo
    if x >= log_hi:
        return hi
    return min(hi, max(lo, math.exp(x)))


def to_utc(value: datetime | None) -> datetime:
    """Convert datetime to aware UTC (naive treated as UTC; None -> now UTC)."""
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_utc_iso(value: datetime) -> str:
    """Format aware/naive datetime as fixed-width microsecond UTC ISO-8601.

    Fixed-width '%Y-%m-%dT%H:%M:%S.%fZ' guarantees lexicographical ordering in
    SQLite and Python is IDENTICAL to chronological ordering (never '.' < 'Z').
    """
    return to_utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_utc_iso(value: object) -> datetime | None:
    """Parse ISO-8601 string/datetime/date into aware UTC datetime, or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return to_utc(value)
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return to_utc(parsed)


def to_decimal(value: object, name: str = "value") -> Decimal:
    """Convert value to exact finite Decimal (rejects bool, NaN, Inf)."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{name} must be a finite decimal, got {value!r}")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    return dec


def atomic_write_json(path: str | os.PathLike[str], payload: Any, *, indent: int = 2) -> None:
    """Durably replace ``path`` via same-directory temp file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=indent, sort_keys=True, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
        tmp_name = ""
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def load_json_strict(path: str | os.PathLike[str]) -> Any | None:
    """Load JSON from ``path``; return None ONLY if absent, raise on corruption."""
    target = Path(path)
    if not target.exists():
        return None
    with target.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def is_treasury_sweep_symbol(symbol: object) -> bool:
    """Return True iff ``symbol`` is the active cash-equivalent treasury sweep ETF.

    Only returns True while ``config.SWEEP_ENABLED`` is True so that disabling the
    treasury sweep immediately restores standard single-symbol and net-exposure
    risk limits on that symbol (fail-closed).
    """
    if not bool(getattr(config, "SWEEP_ENABLED", False)):
        return False
    sweep_sym = str(getattr(config, "SWEEP_SYMBOL", "") or "").strip()
    if not sweep_sym:
        return False
    cand = str(symbol or "").strip()
    if not cand:
        return False
    return canonical_symbol(cand) == canonical_symbol(sweep_sym)


def quantize_equity_limit_price(price: float, side: str, *, symbol: str = "") -> float:
    """Quantize a limit price to SEC Rule 612 tick increments for US equities.

    US equity prices >= $1.00 use $0.01 ticks; prices < $1.00 use $0.0001 ticks.
    Rounds conservatively (``ROUND_FLOOR`` for buys, ``ROUND_CEILING`` for sells)
    so an order never breaches the caller's price limit and never triggers broker
    sub-penny rejections (Alpaca 42210000). Crypto symbols retain 8-decimal precision.
    """
    val = require_positive(price, "limit_price")
    side_norm = str(side or "").strip().lower()
    if side_norm not in ("buy", "sell"):
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    if symbol and (is_crypto_asset(symbol) or "/" in str(symbol)):
        return round(val, 8)
    d = Decimal(f"{val:.8f}")
    tick = Decimal("0.01") if d >= Decimal("1.00") else Decimal("0.0001")
    rounding = ROUND_FLOOR if side_norm == "buy" else ROUND_CEILING
    q = d.quantize(tick, rounding=rounding)
    if q <= Decimal("0"):
        q = tick
    return float(q)


def sanitize_json_value(value: Any) -> Any:
    """Recursively replace non-finite floats (NaN/±Inf) with None for RFC-8259 JSON."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_json_value(v) for v in value]
    if isinstance(value, tuple):
        return [sanitize_json_value(v) for v in value]
    return value


def json_dumps_strict(value: Any, **kwargs: Any) -> str:
    """Serialize ``value`` as guaranteed RFC-8259 compliant JSON (no NaN/Infinity)."""
    kwargs.pop("allow_nan", None)
    return json.dumps(sanitize_json_value(value), allow_nan=False, **kwargs)
