"""Real 2-year Alpaca + SEC EDGAR PIT fetcher for the Engine 3 replay.

SPEC-W7-06e (FBOT-04 / FBOT-07 / FBOT-13).

This CLI collects genuinely historical, point-in-time safe catalyst evidence
and writes the exact ``--alpaca-data`` JSON contract consumed by
``ops/run_w7_replays.py::load_alpaca_dataset``:

* SEC EDGAR is read-only: ``company_tickers.json``, per-CIK submissions JSON
  and (only with ``--include-form4``) Form 4 XML.  Every request carries a
  compliant ``User-Agent`` and is paced at ``>= 0.15s``.  A true
  ``acceptanceDateTime`` is parsed as UTC; when it is absent the filing is
  only knowable at ``filingDate + 3 calendar days`` -- never same-day.
* Alpaca supplies split-adjusted daily OHLCV through the read-only market-data
  client only.  Credentials come from ``APCA_API_KEY_ID`` /
  ``APCA_API_SECRET_KEY`` in the environment and a missing credential is a
  hard failure (exit code 2), never a synthetic fallback.
* Hard-banned Treasury/credit ETFs and inverse ETFs can never emit bars or
  events.  The remaining names must pass price / ADV / market-cap screening.
* ``--catalyst-types`` restricts emitted catalyst families (for example a
  pure-math ``pead,form4_cluster`` replay); distress 8-K items are always
  parsed so the 30-day Form 4 veto is never weakened by that filter.

The module has no broker or execution code, no write endpoint and no hardcoded
secret.  Both network seams (``sec_transport`` and ``bars_fetcher``) are
injectable, so the whole test suite runs with zero network calls.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import statistics
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any

# Running ``python ops/fetch_alpaca_pit_history.py`` puts ``ops/`` on
# sys.path, not the repo root.  Add the root once so ``src`` imports work.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.catalyst_scanner import (
    CATALYST_MARKET_CAP_MAX_USD,
    CATALYST_MARKET_CAP_MIN_USD,
    CATALYST_MIN_ADV_USD,
    CATALYST_MIN_PRICE,
    HARD_BANNED_CATALYST_SYMBOLS,
    INVERSE_ETF_BAN,
    CatalystUniverseFilter,
)
from src.intel.connectors.sec_edgar import (
    InsiderPurchase,
    insider_purchase_clusters,
    parse_8k_events,
    parse_form4_xml,
)

__all__ = [
    "ALPACA_API_CALL_DELAY_SECONDS",
    "DEFAULT_DAYS",
    "DEFAULT_SYMBOLS",
    "PROXY_MARKET_CAP_USD",
    "SEC_ALLOWED_HOSTS",
    "SEC_MIN_REQUEST_DELAY_SECONDS",
    "SEC_TICKERS_URL",
    "VALID_CATALYST_TYPES",
    "AlpacaCredentialsError",
    "PitHistoryError",
    "SecSubmissionsResult",
    "build_alpaca_pit_dataset",
    "compute_dataset_sha256",
    "extract_pit_catalyst_events",
    "fetch_alpaca_daily_bars",
    "fetch_form4_purchases_for_symbol",
    "fetch_sec_submissions",
    "main",
    "screen_universe_symbol",
    "validate_sec_url",
]

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DAYS = 730

#: Deliberately conservative mid-cap catalyst names (~40 liquid US equities).
#: The list never includes the hard-banned Treasury/credit or inverse ETFs and
#: is only a *starting universe*: every symbol is re-screened against its real
#: Alpaca bars (price >= $5, trailing ADV >= $2M) before use.
DEFAULT_SYMBOLS: tuple[str, ...] = (
    "ACIW",
    "AEIS",
    "AIT",
    "ALKS",
    "ANF",
    "ASGN",
    "ATI",
    "AVNT",
    "AZZ",
    "BCPC",
    "BKH",
    "BOOT",
    "CALM",
    "CCOI",
    "CHEF",
    "CHH",
    "CMC",
    "COKE",
    "CORT",
    "CRS",
    "CSWI",
    "CVCO",
    "DDS",
    "DIOD",
    "EAT",
    "EXLS",
    "EXPO",
    "FCN",
    "FLO",
    "FLS",
    "FSS",
    "GATX",
    "GMS",
    "HAE",
    "HRI",
    "IBP",
    "IDCC",
    "ITGR",
    "KEX",
    "KNSL",
)

#: Alpaca does not expose shares outstanding in daily bars.  The curated list
#: is mid-cap by construction, so a conservative in-band proxy is used and
#: recorded in ``source.market_cap_basis``.  A caller-supplied cap always wins.
PROXY_MARKET_CAP_USD = 1_500_000_000.0

#: Conservative daily-bar spread assumption for the replay's transaction-cost
#: model.  It is not presented as a quote; it is a recorded cost parameter.
DEFAULT_QUOTED_SPREAD_BPS = 10.0

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SEC_ARCHIVES_PREFIX = "https://www.sec.gov/Archives/edgar/data/"
SEC_ALLOWED_HOSTS: frozenset[str] = frozenset({"www.sec.gov", "data.sec.gov"})
SEC_USER_AGENT_ENV = "FINANCEBOT_SEC_USER_AGENT"
DEFAULT_SEC_USER_AGENT = "financeBot research@financebot.local"
SEC_MIN_REQUEST_DELAY_SECONDS = 0.15
SEC_MAX_RETRIES = 3
SEC_REQUEST_TIMEOUT_SECONDS = 30.0

ALPACA_API_CALL_DELAY_SECONDS = 0.25
ALPACA_BATCH_SIZE = 50
ALPACA_MAX_RETRIES = 3
ALPACA_FEED_ENV = "ALPACA_DATA_FEED"
ALPACA_DEFAULT_FEED = "iex"

FALLBACK_ACCEPTANCE_LAG_DAYS = 3.0
DISTRESS_LOOKBACK_DAYS = 30
SMA_WINDOW = 20
ADV_WINDOW = 20
RVOL_WINDOW = 20

PEAD_MIN_GAP = 0.04
PEAD_MIN_RVOL = 2.0
MATERIAL_8K_ITEMS: frozenset[str] = frozenset({"1.01", "2.01", "5.02"})
DISTRESS_8K_ITEMS: frozenset[str] = frozenset({"1.03", "3.01", "4.02"})
VALID_CATALYST_TYPES: frozenset[str] = frozenset(
    {"pead", "form4_cluster", "material_8k"}
)
CATALYST_TYPE_ORDER: tuple[str, ...] = ("pead", "form4_cluster", "material_8k")
#: Backwards-compatible alias used by the high-level event validator.
ALLOWED_CATALYST_TYPES: frozenset[str] = VALID_CATALYST_TYPES

_US_CLOSE = dt_time(22, 0)  # 17:00/18:00 ET: after the US close in both DST regimes.
_US_OPEN_UTC = dt_time(13, 30)  # 09:30 ET in summer; conservative for winter.

SecTransport = Callable[..., Any]
BarsFetcher = Callable[
    [Sequence[str], datetime, datetime], Mapping[str, Sequence[Any]]
]


class PitHistoryError(ValueError):
    """Raised when real PIT history cannot be collected fail-closed."""


class AlpacaCredentialsError(PitHistoryError):
    """Raised when live Alpaca mode is missing one of its env credentials."""


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def _as_utc(value: Any, name: str) -> datetime:
    """Parse an aware timestamp; naive inputs are rejected."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise PitHistoryError(f"{name} must be a non-empty timestamp")
        try:
            parsed = datetime.fromisoformat(
                text[:-1] + "+00:00" if text.endswith("Z") else text
            )
        except ValueError as exc:
            raise PitHistoryError(f"{name} is not ISO-8601: {value!r}") from exc
    else:
        raise PitHistoryError(f"{name} must be a timestamp, got {value!r}")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise PitHistoryError(f"{name} must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def _as_date(value: Any, name: str) -> date:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise PitHistoryError(f"{name} must be timezone-aware")
        return value.astimezone(timezone.utc).date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text[:10])
        except ValueError as exc:
            raise PitHistoryError(f"{name} is not an ISO date: {value!r}") from exc
    raise PitHistoryError(f"{name} must be a date, got {value!r}")


def _finite(value: Any, name: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PitHistoryError(f"{name} must be a finite number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise PitHistoryError(f"{name} must be finite, got {value!r}")
    if positive and number <= 0.0:
        raise PitHistoryError(f"{name} must be > 0, got {value!r}")
    return number


def _get(record: Any, *names: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        for name in names:
            if name in record and record[name] is not None:
                return record[name]
        return default
    for name in names:
        if hasattr(record, name):
            value = getattr(record, name)
            if value is not None:
                return value
    return default


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _json_safe(value: Any) -> Any:
    """Convert nested values to deterministic JSON-safe primitives."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise PitHistoryError("dataset contains a non-finite float")
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    raise PitHistoryError(f"cannot serialise {type(value).__name__} to JSON")


def _parse_catalyst_types(
    raw: Sequence[str] | str | None,
) -> tuple[str, ...]:
    """Parse a strict catalyst-type subset; unknown/empty names fail closed.

    ``None`` selects all supported families.  A comma-separated string or a
    sequence is accepted, names are case/whitespace-normalised, duplicates
    collapse (first occurrence wins) and the original caller order is kept.
    """
    if raw is None:
        return CATALYST_TYPE_ORDER
    if isinstance(raw, str):
        parts: Sequence[Any] = raw.split(",")
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        parts = raw
    else:
        raise ValueError(
            "catalyst_types must be a comma-separated string, a sequence of "
            f"names, or None; got {type(raw).__name__}"
        )
    selected: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            raise ValueError(
                f"catalyst type names must be strings, got {type(part).__name__}"
            )
        name = part.strip().lower()
        if not name:
            raise ValueError("catalyst type names must not be empty")
        if name not in VALID_CATALYST_TYPES:
            raise ValueError(
                f"unknown catalyst type {part!r}; valid types: "
                + ", ".join(CATALYST_TYPE_ORDER)
            )
        if name not in selected:
            selected.append(name)
    if not selected:
        raise ValueError("at least one catalyst type must be selected")
    return tuple(selected)


# ---------------------------------------------------------------------------
# Daily bars
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PitDailyBar:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def day(self) -> date:
        return self.timestamp.date()


def _bar_timestamp(value: Any, name: str) -> datetime:
    """Bar stamps may be full aware timestamps or ISO calendar days."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise PitHistoryError(f"{name} must be timezone-aware")
        return value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise PitHistoryError(f"{name} must be a non-empty timestamp")
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            day = date.fromisoformat(text)
            return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        try:
            parsed = datetime.fromisoformat(
                text[:-1] + "+00:00" if text.endswith("Z") else text
            )
        except ValueError as exc:
            raise PitHistoryError(f"{name} is not ISO-8601: {value!r}") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise PitHistoryError(f"{name} must be timezone-aware")
        return parsed.astimezone(timezone.utc)
    raise PitHistoryError(f"{name} must be a timestamp, got {value!r}")


def _bar_from_record(record: Any, name: str) -> PitDailyBar:
    stamp = _bar_timestamp(_get(record, "timestamp", "ts", "time"), f"{name}.timestamp")
    open_price = _finite(_get(record, "open", "o"), f"{name}.open", positive=True)
    high = _finite(_get(record, "high", "h"), f"{name}.high", positive=True)
    low = _finite(_get(record, "low", "l"), f"{name}.low", positive=True)
    close = _finite(_get(record, "close", "c"), f"{name}.close", positive=True)
    volume = _finite(_get(record, "volume", "v"), f"{name}.volume")
    if volume < 0.0:
        raise PitHistoryError(f"{name}.volume must be >= 0")
    if high < max(open_price, close) or low > min(open_price, close):
        raise PitHistoryError(f"{name} OHLC bounds are inconsistent")
    return PitDailyBar(
        timestamp=stamp,
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def normalize_daily_bars(
    bars: Sequence[Any],
    *,
    name: str = "bars",
    start: date | None = None,
    end: date | None = None,
) -> tuple[PitDailyBar, ...]:
    """Validate, filter and sort a symbol's daily bars ascending."""
    if isinstance(bars, (str, bytes)) or not isinstance(bars, Sequence):
        raise PitHistoryError(f"{name} must be a bar sequence")
    parsed: list[PitDailyBar] = []
    for index, raw in enumerate(bars):
        bar = _bar_from_record(raw, f"{name}[{index}]")
        if start is not None and bar.day < start:
            continue
        if end is not None and bar.day > end:
            continue
        parsed.append(bar)
    parsed.sort(key=lambda bar: bar.timestamp)
    seen: set[date] = set()
    for bar in parsed:
        if bar.day in seen:
            raise PitHistoryError(f"{name} has duplicate session {bar.day.isoformat()}")
        seen.add(bar.day)
    return tuple(parsed)


def _bar_dict(bar: PitDailyBar, *, include_volume: bool = True) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "timestamp": _iso(bar.timestamp),
        "open": float(bar.open),
        "high": float(bar.high),
        "low": float(bar.low),
        "close": float(bar.close),
    }
    if include_volume:
        payload["volume"] = float(bar.volume)
    return payload


# ---------------------------------------------------------------------------
# SEC EDGAR read-only transport
# ---------------------------------------------------------------------------


def validate_sec_url(url: str) -> str:
    """Allow-list the only SEC hosts/paths this collector may read."""
    if not isinstance(url, str) or not url.strip():
        raise PitHistoryError("SEC URL must be a non-empty string")
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme != "https":
        raise PitHistoryError(f"SEC URL must use https, got {url!r}")
    if parsed.username or parsed.password:
        raise PitHistoryError("SEC URL must not contain userinfo")
    host = (parsed.hostname or "").lower()
    if host not in SEC_ALLOWED_HOSTS:
        raise PitHistoryError(
            f"SEC URL host {host!r} is not allow-listed "
            f"({sorted(SEC_ALLOWED_HOSTS)})"
        )
    if parsed.port not in (None, 443):
        raise PitHistoryError("SEC URL must use the default https port")
    path = parsed.path
    allowed = (
        (host == "www.sec.gov" and path == "/files/company_tickers.json")
        or (host == "www.sec.gov" and path.startswith("/Archives/edgar/data/"))
        or (host == "data.sec.gov" and path.startswith("/submissions/"))
    )
    if not allowed:
        raise PitHistoryError(f"SEC URL path is not allow-listed: {url!r}")
    if parsed.query or parsed.fragment:
        raise PitHistoryError("SEC URL must not contain a query or fragment")
    return url.strip()


def _validate_user_agent(value: str) -> str:
    user_agent = str(value).strip()
    if "\r" in user_agent or "\n" in user_agent:
        raise PitHistoryError("SEC User-Agent must not contain newlines")
    if len(user_agent) < 8:
        raise PitHistoryError("SEC User-Agent is too short to be compliant")
    return user_agent


def sec_user_agent() -> str:
    """Compliant UA from env, with a safe non-secret default."""
    raw = os.environ.get(SEC_USER_AGENT_ENV, "").strip()
    return _validate_user_agent(raw or DEFAULT_SEC_USER_AGENT)


def _default_sec_transport(
    url: str,
    headers: Mapping[str, str],
    *,
    timeout: float = SEC_REQUEST_TIMEOUT_SECONDS,
) -> bytes:
    """One read-only GET against an allow-listed SEC URL."""
    validate_sec_url(url)
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        # Redirects are followed by urllib; re-validate the final target so a
        # redirected request can never leave the allow-listed SEC hosts.
        validate_sec_url(response.geturl())
        return response.read()


def _call_transport(
    transport: SecTransport,
    url: str,
    headers: Mapping[str, str],
) -> Any:
    """Support both ``(url, headers)`` and legacy ``(url=, headers=)`` seams."""
    try:
        return transport(url, dict(headers))
    except TypeError:
        return transport(url=url, headers=dict(headers))


def _http_status(exc: BaseException) -> int | None:
    for name in ("code", "status", "status_code"):
        value = getattr(exc, name, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _decode_sec_payload(raw: Any) -> Any:
    if isinstance(raw, Mapping):
        return dict(raw)
    if hasattr(raw, "read"):
        raw = raw.read()
    elif hasattr(raw, "content"):
        raw = raw.content
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8")
        except Exception as exc:
            raise PitHistoryError(f"SEC payload is not UTF-8: {exc}") from exc
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PitHistoryError(f"SEC payload is not JSON: {exc}") from exc
    raise PitHistoryError(f"unsupported SEC payload type {type(raw).__name__}")


class _RequestPacer:
    """Enforce a minimum delay between consecutive SEC requests."""

    def __init__(self, delay: float, sleep_fn: Callable[[float], None]) -> None:
        self.delay = max(SEC_MIN_REQUEST_DELAY_SECONDS, float(delay))
        self._sleep = sleep_fn
        self.calls = 0

    def wait(self) -> None:
        if self.calls > 0:
            self._sleep(self.delay)
        self.calls += 1

    def backoff(self, attempt: int) -> None:
        self._sleep(min(4.0, self.delay * (2 ** (attempt + 1))))


@dataclass(frozen=True)
class SecSubmissionsResult:
    cik_by_symbol: Mapping[str, str] = field(default_factory=dict)
    submissions_by_symbol: Mapping[str, Mapping[str, Any]] = field(
        default_factory=dict
    )
    retrieved_at: datetime | None = None
    errors: tuple[str, ...] = ()


def _ticker_cik_map(payload: Any) -> dict[str, str]:
    if not isinstance(payload, Mapping):
        raise PitHistoryError("SEC company_tickers payload must be an object")
    mapping: dict[str, str] = {}
    for entry in payload.values():
        if not isinstance(entry, Mapping):
            continue
        ticker = str(entry.get("ticker", "")).strip().upper()
        raw_cik = entry.get("cik_str", entry.get("cik"))
        if not ticker or raw_cik is None:
            continue
        try:
            cik = int(raw_cik)
        except (TypeError, ValueError):
            continue
        if cik > 0:
            mapping[ticker] = f"{cik:010d}"
    return mapping


def fetch_sec_submissions(
    symbols: Sequence[str],
    *,
    transport: SecTransport | None = None,
    sec_transport: SecTransport | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    user_agent: str | None = None,
    retrieved_at: datetime | None = None,
    delay_seconds: float = SEC_MIN_REQUEST_DELAY_SECONDS,
    pacer: _RequestPacer | None = None,
) -> SecSubmissionsResult:
    """Read company_tickers + per-CIK submissions with polite pacing/retry.

    Pass a shared ``pacer`` to keep the ``>= SEC_MIN_REQUEST_DELAY_SECONDS``
    gap across consecutive SEC requests made by separate fetch calls.
    """
    if transport is not None and sec_transport is not None:
        raise PitHistoryError("pass only one of transport / sec_transport")
    normalized = tuple(
        dict.fromkeys(
            str(symbol).strip().upper()
            for symbol in symbols
            if str(symbol).strip()
        )
    )
    if not normalized:
        raise PitHistoryError("fetch_sec_submissions needs at least one symbol")
    fetcher = transport or sec_transport or _default_sec_transport
    headers = {
        "User-Agent": _validate_user_agent(user_agent)
        if user_agent is not None
        else sec_user_agent()
    }
    retrieved = _as_utc(retrieved_at, "retrieved_at") if retrieved_at else datetime.now(
        timezone.utc
    )
    if pacer is None:
        pacer = _RequestPacer(delay_seconds, sleep_fn)
    errors: list[str] = []

    def get(url: str, context: str) -> Any:
        validate_sec_url(url)
        for attempt in range(SEC_MAX_RETRIES + 1):
            pacer.wait()
            try:
                return _decode_sec_payload(_call_transport(fetcher, url, headers))
            except Exception as exc:  # noqa: BLE001 - reported fail-closed
                status = _http_status(exc)
                if status in (429, 503) and attempt < SEC_MAX_RETRIES:
                    pacer.backoff(attempt)
                    continue
                errors.append(f"{context}: {type(exc).__name__}: {exc}")
                return None
        return None

    tickers_payload = get(SEC_TICKERS_URL, "SEC company_tickers fetch")
    if tickers_payload is None:
        raise PitHistoryError(
            "SEC company_tickers fetch failed; refusing to fabricate an empty "
            "catalyst history"
        )
    cik_map = _ticker_cik_map(tickers_payload)
    submissions: dict[str, Mapping[str, Any]] = {}
    cik_by_symbol: dict[str, str] = {}
    for symbol in normalized:
        cik = cik_map.get(symbol)
        if cik is None:
            errors.append(f"no SEC CIK found for {symbol!r}; skipped")
            continue
        url = SEC_SUBMISSIONS_URL.format(cik=int(cik))
        payload = get(url, f"SEC submissions fetch {symbol} CIK {cik}")
        if payload is None:
            continue
        if not isinstance(payload, Mapping):
            errors.append(f"SEC submissions for {symbol} is not an object; skipped")
            continue
        cik_by_symbol[symbol] = cik
        submissions[symbol] = dict(payload)
    return SecSubmissionsResult(
        cik_by_symbol=cik_by_symbol,
        submissions_by_symbol=submissions,
        retrieved_at=retrieved,
        errors=tuple(errors),
    )


# ---------------------------------------------------------------------------
# PIT catalyst extraction
# ---------------------------------------------------------------------------


def _first_session_on_or_after(
    bars: Sequence[PitDailyBar], published_at: datetime
) -> int | None:
    """First session whose open can reflect ``published_at``.

    A filing accepted before 13:30 UTC (at/ before the US open) may react on
    that same session's opening gap.  Anything later is deferred to the next
    session, so the decision timestamp (that session's close) is always after
    publication.
    """
    published_day = published_at.date()
    same_day_is_public = published_at.timetz().replace(tzinfo=None) <= _US_OPEN_UTC
    for index, bar in enumerate(bars):
        if bar.day > published_day:
            return index
        if bar.day == published_day and same_day_is_public:
            return index
    return None


def _decision_stamp(bar: PitDailyBar) -> datetime:
    return datetime.combine(bar.day, _US_CLOSE, tzinfo=timezone.utc)


def _sma(bars: Sequence[PitDailyBar], index: int, window: int = SMA_WINDOW) -> float | None:
    if index + 1 < window:
        return None
    return float(statistics.fmean(bar.close for bar in bars[index + 1 - window : index + 1]))


def _distress_seen(
    filings: Sequence[Mapping[str, Any]],
    *,
    decision_time: datetime,
    lookback_days: int = DISTRESS_LOOKBACK_DAYS,
) -> bool:
    floor = decision_time - timedelta(days=lookback_days)
    for filing in filings:
        if not set(filing.get("items", ())) & DISTRESS_8K_ITEMS:
            continue
        available = filing.get("available_at")
        if not isinstance(available, datetime):
            continue
        if floor <= available <= decision_time:
            return True
    return False


def _pead_metrics(
    bars: Sequence[PitDailyBar], reaction_index: int
) -> tuple[float, float, float] | None:
    """Return ``(gap, rvol, gap_z)`` using only bars <= reaction day."""
    if reaction_index < 1 or reaction_index < SMA_WINDOW + 1:
        return None
    previous_close = bars[reaction_index - 1].close
    reaction_open = bars[reaction_index].open
    if previous_close <= 0.0 or reaction_open <= 0.0:
        return None
    gap = (reaction_open - previous_close) / previous_close

    prior_volumes = [bar.volume for bar in bars[reaction_index - RVOL_WINDOW : reaction_index]]
    if len(prior_volumes) < RVOL_WINDOW or any(volume <= 0.0 for volume in prior_volumes):
        return None
    mean_volume = float(statistics.fmean(prior_volumes))
    if mean_volume <= 0.0:
        return None
    rvol = bars[reaction_index].volume / mean_volume

    history = [
        (bars[index].open - bars[index - 1].close) / bars[index - 1].close
        for index in range(1, reaction_index)
        if bars[index - 1].close > 0.0
    ]
    if len(history) < SMA_WINDOW:
        return None
    mean_gap = float(statistics.fmean(history))
    std_gap = float(statistics.stdev(history))
    if not math.isfinite(std_gap) or std_gap <= 1e-9:
        return None
    gap_z = (gap - mean_gap) / std_gap
    if not math.isfinite(gap_z):
        return None
    return gap, rvol, gap_z


def _form4_officer_or_director(xml_bytes: bytes) -> bool:
    """True when a Form 4 XML declares an officer/director relationship."""
    probe = xml_bytes.decode("utf-8", errors="ignore").lower()
    if "<!doctype" in probe or "<!entity" in probe:
        return False
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return False

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].casefold()

    def text(element: Any) -> str:
        for child in element:
            if local(child.tag) == "value":
                return (child.text or "").strip()
        return (element.text or "").strip()

    for element in root.iter():
        if local(element.tag) in {"isofficer", "isdirector"}:
            if text(element).casefold() in {"1", "true", "y", "yes"}:
                return True
    return False


def _record_is_officer_or_director(record: Any) -> bool:
    import re

    for name in ("is_officer", "is_director", "is_officer_or_director"):
        value = _get(record, name, default=None)
        if value is True:
            return True
    role = _get(
        record,
        "role",
        "relationship",
        "officer_title",
        "insider_role",
        "title",
        default=None,
    )
    return bool(
        isinstance(role, str)
        and re.search(
            r"\b(?:officer|director|ceo|cfo|coo|cto|president|chair|chief|"
            r"evp|svp|vp|board|executive)\b",
            role,
            re.IGNORECASE,
        )
    )


def _record_is_non_10b5_1(record: Any) -> bool:
    values: list[bool] = []
    for name in ("is_10b5_1", "is_10b5_1_plan", "is_rule_10b5_1"):
        value = _get(record, name, default=None)
        if value is None:
            continue
        if not isinstance(value, bool):
            return False
        values.append(value)
    return bool(values) and all(value is False for value in values)


def _as_insider_purchase(
    record: Any,
    *,
    issuer_cik: str,
    fallback_acceptance: datetime | None = None,
) -> InsiderPurchase | None:
    """Normalize an injected purchase record; officer/director required."""
    if isinstance(record, InsiderPurchase):
        return record
    if not isinstance(record, Mapping):
        return None
    if not _record_is_officer_or_director(record):
        return None
    if not _record_is_non_10b5_1(record):
        return None
    if _get(record, "is_derivative", "derivative", default=False) is True:
        return None
    code = _get(record, "transaction_code", "transactionCode", "code", default=None)
    if not isinstance(code, str) or code.strip() != "P":
        return None
    name = str(_get(record, "insider_name", "reporting_owner", "owner_name", default="") or "").strip()
    raw_cik = _get(record, "insider_cik", "reporting_owner_cik", default=None)
    insider_cik = str(raw_cik).strip() if raw_cik is not None else None
    if not name and not insider_cik:
        return None
    try:
        transaction_day = _as_date(
            _get(record, "transaction_date", "transactionDate", "trade_date"),
            "Form 4 transaction_date",
        )
    except PitHistoryError:
        return None
    available_raw = _get(
        record,
        "available_at",
        "acceptance_time",
        "acceptance_datetime",
        "acceptanceDateTime",
    )
    try:
        available = (
            _as_utc(available_raw, "Form 4 available_at")
            if available_raw is not None
            else fallback_acceptance
        )
    except PitHistoryError:
        return None
    if available is None:
        return None
    if available < datetime(
        transaction_day.year, transaction_day.month, transaction_day.day, tzinfo=timezone.utc
    ) + timedelta(days=3):
        # Same conservative rule as the SEC connector: a Form 4 may be filed
        # up to two business days after the trade.
        available = datetime(
            transaction_day.year, transaction_day.month, transaction_day.day, tzinfo=timezone.utc
        ) + timedelta(days=3)
    shares = _get(record, "shares", "quantity", "securities_transacted", default=None)
    price = _get(record, "price_per_share", "price", "transaction_price", default=None)
    aggregate_raw = _get(
        record, "aggregate_usd", "total_usd", "notional_usd", "transaction_value_usd", default=None
    )
    try:
        aggregate = (
            _finite(aggregate_raw, "Form 4 aggregate_usd", positive=True)
            if aggregate_raw is not None
            else _finite(shares, "Form 4 shares", positive=True)
            * _finite(price, "Form 4 price_per_share", positive=True)
        )
        shares_value = (
            _finite(shares, "Form 4 shares", positive=True)
            if shares is not None
            else aggregate / _finite(price, "Form 4 price_per_share", positive=True)
        )
    except PitHistoryError:
        return None
    price_value = (
        _finite(price, "Form 4 price_per_share", positive=True)
        if price is not None
        else aggregate / shares_value
    )
    return InsiderPurchase(
        issuer_cik=issuer_cik,
        insider_name=name,
        insider_cik=insider_cik,
        transaction_code="P",
        transaction_date=transaction_day,
        shares=shares_value,
        price_per_share=price_value,
        aggregate_usd=aggregate,
        is_10b5_1_plan=False,
        is_derivative=False,
        accession=str(_get(record, "accession", "accession_number", default="") or ""),
        acceptance_time=available,
    )


def _filing_records(submissions: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Flatten ``filings.recent`` into simple records for distress/Form 4 use."""
    if not isinstance(submissions, Mapping):
        return []
    filings = submissions.get("filings")
    recent = filings.get("recent") if isinstance(filings, Mapping) else filings
    if isinstance(recent, list):
        return [dict(entry) for entry in recent if isinstance(entry, Mapping)]
    if not isinstance(recent, Mapping) or not isinstance(recent.get("form"), Sequence):
        return []
    forms = list(recent.get("form") or [])
    records: list[dict[str, Any]] = []
    for position, form in enumerate(forms):
        record: dict[str, Any] = {"form": form}
        for key in (
            "filingDate",
            "accessionNumber",
            "acceptanceDateTime",
            "items",
            "primaryDocument",
        ):
            values = recent.get(key)
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                if position < len(values):
                    record[key] = values[position]
        records.append(record)
    return records


def _eight_k_filings(
    *,
    symbol: str,
    submissions: Mapping[str, Any] | None,
    cik: str | None,
    retrieved_at: datetime,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse submissions through the shared SEC connector (PIT rules reused)."""
    if not isinstance(submissions, Mapping):
        return [], [f"{symbol}: no submissions payload"]
    result = parse_8k_events(
        submissions,
        issuer_cik=cik,
        ticker=symbol,
        retrieved_at=retrieved_at,
        fallback_lag_days=FALLBACK_ACCEPTANCE_LAG_DAYS,
    )
    records: list[dict[str, Any]] = []
    parse_errors = list(result.errors)
    for event in result.events:
        if event.available_at > retrieved_at:
            parse_errors.append(
                f"{symbol}: 8-K {event.revision_id} acceptance "
                f"{event.available_at.isoformat()} is after retrieved_at; skipped"
            )
            continue
        raw = dict(event.raw or {})
        records.append(
            {
                "symbol": symbol,
                "accession": str(raw.get("accession", event.revision_id)),
                "items": tuple(str(item) for item in raw.get("items", ())),
                "available_at": event.available_at.astimezone(timezone.utc),
                "form": str(raw.get("form", "8-K")),
            }
        )
    return records, parse_errors


def fetch_form4_purchases_for_symbol(
    *,
    symbol: str,
    submissions: Mapping[str, Any] | None,
    cik: str,
    transport: SecTransport | None = None,
    sec_transport: SecTransport | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    delay_seconds: float = SEC_MIN_REQUEST_DELAY_SECONDS,
    user_agent: str | None = None,
    pacer: _RequestPacer | None = None,
) -> tuple[tuple[InsiderPurchase, ...], list[str]]:
    """Fetch/parse officer-director Form 4 XMLs (only with --include-form4).

    Pass a shared ``pacer`` to keep the ``>= SEC_MIN_REQUEST_DELAY_SECONDS``
    gap across consecutive SEC requests made by separate fetch calls.
    """
    if transport is not None and sec_transport is not None:
        raise PitHistoryError("pass only one of transport / sec_transport")
    records = _filing_records(submissions)
    fetcher = transport or sec_transport or _default_sec_transport
    headers = {
        "User-Agent": _validate_user_agent(user_agent)
        if user_agent is not None
        else sec_user_agent()
    }
    if pacer is None:
        pacer = _RequestPacer(delay_seconds, sleep_fn)
    errors: list[str] = []
    purchases: list[InsiderPurchase] = []
    seen: set[tuple[str, str, str, float]] = set()

    def fetch(url: str, context: str) -> bytes | None:
        validate_sec_url(url)
        for attempt in range(SEC_MAX_RETRIES + 1):
            pacer.wait()
            try:
                raw = _call_transport(fetcher, url, headers)
                if hasattr(raw, "read"):
                    raw = raw.read()
                elif hasattr(raw, "content"):
                    raw = raw.content
                if isinstance(raw, str):
                    return raw.encode("utf-8")
                return bytes(raw) if isinstance(raw, (bytes, bytearray)) else None
            except Exception as exc:  # noqa: BLE001
                if _http_status(exc) in (429, 503) and attempt < SEC_MAX_RETRIES:
                    pacer.backoff(attempt)
                    continue
                errors.append(f"{context}: {type(exc).__name__}: {exc}")
                return None
        return None

    for record in records:
        if str(record.get("form", "")).strip() not in ("4", "4/A"):
            continue
        accession = str(record.get("accessionNumber") or record.get("accession") or "").strip()
        if not accession:
            continue
        primary = str(record.get("primaryDocument") or "").strip()
        if not primary.endswith(".xml"):
            errors.append(f"Form 4 {accession}: no XML primary document; skipped")
            continue
        # Submissions sometimes points at the XSL-rendered path
        # (``xslF345X05/ownership.xml``); the raw document is its basename.
        raw_name = primary.rsplit("/", 1)[-1]
        url = (
            f"{SEC_ARCHIVES_PREFIX}{int(cik)}/{accession.replace('-', '')}/{raw_name}"
        )
        raw_acceptance = record.get("acceptanceDateTime")
        acceptance: datetime | None = None
        if raw_acceptance not in (None, ""):
            try:
                acceptance = _as_utc(raw_acceptance, "Form 4 acceptanceDateTime")
            except PitHistoryError as exc:
                errors.append(f"Form 4 {accession}: {exc}; skipped")
                continue
        xml_bytes = fetch(url, f"SEC Form 4 fetch {accession}")
        if xml_bytes is None:
            continue
        if not _form4_officer_or_director(xml_bytes):
            errors.append(f"Form 4 {accession}: no officer/director relationship; skipped")
            continue
        result = parse_form4_xml(
            xml_bytes,
            issuer_cik=cik,
            accession=accession,
            acceptance_time=acceptance,
            # No retrieval-time fallback: historical backfill must use the
            # connector's conservative transaction_date + 3d availability.
            retrieved_at=None,
        )
        errors.extend(result.errors)
        for purchase in result.purchases:
            key = (
                purchase.accession,
                purchase.insider_name,
                purchase.transaction_date.isoformat(),
                float(purchase.aggregate_usd),
            )
            if key in seen:
                continue
            seen.add(key)
            purchases.append(purchase)
    return tuple(purchases), errors


def _candidate_events_for_symbol(
    *,
    symbol: str,
    submissions: Mapping[str, Any] | None,
    bars: Sequence[PitDailyBar],
    window_start: datetime,
    window_end: datetime,
    cik: str | None,
    form4_purchases: Sequence[Any],
    market_cap_usd: float,
    retrieved_at: datetime,
    catalyst_types: Sequence[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    if not bars:
        return [], [f"{symbol}: no bars for catalyst extraction"]
    selected_types = set(catalyst_types)
    filings, errors = _eight_k_filings(
        symbol=symbol,
        submissions=submissions,
        cik=cik,
        retrieved_at=retrieved_at,
    )
    if not filings:
        errors.append(f"{symbol}: no 8-K filings parsed; Form 4 evidence still checked")
    all_filings = sorted(filings, key=lambda item: item["available_at"])
    candidate_filings = [
        filing
        for filing in all_filings
        if window_start <= filing["available_at"] <= window_end
    ]
    events: list[dict[str, Any]] = []

    for filing in candidate_filings:
        items = set(filing["items"])
        available = filing["available_at"]
        reaction_index = _first_session_on_or_after(bars, available)
        if reaction_index is None:
            continue
        decision = _decision_stamp(bars[reaction_index])
        if decision < available or decision > window_end:
            continue

        if (
            "pead" in selected_types
            and "2.02" in items
            and not (items & DISTRESS_8K_ITEMS)
        ):
            metrics = _pead_metrics(bars, reaction_index)
            if metrics is not None:
                gap, rvol, gap_z = metrics
                if gap >= PEAD_MIN_GAP and rvol >= PEAD_MIN_RVOL:
                    expected = min(0.06, max(0.01, 0.5 * gap + 0.005 * gap_z))
                    events.append(
                        {
                            "symbol": symbol,
                            "catalyst_type": "pead",
                            "decision_time": _iso(decision),
                            "available_at": _iso(available),
                            "hold_days_min": 20,
                            "hold_days_max": 60,
                            "trailing_stop_atr_mult": 2.0,
                            "expected_return": float(expected),
                            "score": float(gap_z),
                            "metadata": {
                                "pead_gap_z": float(gap_z),
                                "gap_pct": float(gap),
                                "rvol": float(rvol),
                                "accession": filing["accession"],
                                "filing_items": sorted(items),
                            },
                        }
                    )

        if (
            "material_8k" in selected_types
            and items & MATERIAL_8K_ITEMS
            and not (items & DISTRESS_8K_ITEMS)
        ):
            if not _distress_seen(
                all_filings, decision_time=decision, lookback_days=DISTRESS_LOOKBACK_DAYS
            ):
                events.append(
                    {
                        "symbol": symbol,
                        "catalyst_type": "material_8k",
                        "decision_time": _iso(decision),
                        "available_at": _iso(available),
                        "hold_days_min": 10,
                        "hold_days_max": 20,
                        "trailing_stop_atr_mult": 2.0,
                        "expected_return": 0.02,
                        "score": 1.0,
                        "metadata": {
                            "items": sorted(items & MATERIAL_8K_ITEMS),
                            "accession": filing["accession"],
                            "filing_items": sorted(items),
                        },
                    }
                )

    if "form4_cluster" in selected_types and form4_purchases:
        normalized: list[InsiderPurchase] = []
        for record in form4_purchases:
            purchase = _as_insider_purchase(
                record,
                issuer_cik=cik or f"SYMBOL:{symbol}",
            )
            if purchase is not None:
                normalized.append(purchase)
        if normalized:
            clusters = insider_purchase_clusters(
                normalized,
                window_days=14,
                min_distinct_insiders=2,
                min_aggregate_usd=100_000.0,
                errors=errors,
            )
            for cluster in clusters:
                reaction_index = _first_session_on_or_after(bars, cluster.available_at)
                if reaction_index is None:
                    continue
                decision = _decision_stamp(bars[reaction_index])
                if decision < cluster.available_at or decision > window_end:
                    continue
                if decision < window_start:
                    continue
                close = bars[reaction_index].close
                sma = _sma(bars, reaction_index)
                if sma is None or close <= sma:
                    continue
                if _distress_seen(
                    all_filings,
                    decision_time=decision,
                    lookback_days=DISTRESS_LOOKBACK_DAYS,
                ):
                    continue
                ratio = cluster.aggregate_usd / market_cap_usd if market_cap_usd > 0 else 0.0
                expected = min(0.06, max(0.01, 0.01 + 0.5 * min(1.0, ratio)))
                events.append(
                    {
                        "symbol": symbol,
                        "catalyst_type": "form4_cluster",
                        "decision_time": _iso(decision),
                        "available_at": _iso(cluster.available_at),
                        "hold_days_min": 20,
                        "hold_days_max": 60,
                        "trailing_stop_atr_mult": 2.5,
                        "expected_return": float(expected),
                        "score": float(cluster.cluster_score),
                        "metadata": {
                            "insiders": list(cluster.insiders),
                            "distinct_insiders": int(cluster.distinct_insiders),
                            "total_buy_usd": float(cluster.aggregate_usd),
                            "accessions": list(cluster.accessions),
                            "close": float(close),
                            "sma_20": float(sma),
                        },
                    }
                )
    return events, errors


def _dedupe_events(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Keep the strongest event per (symbol, family, decision day)."""
    best: dict[tuple[str, str, str], dict[str, Any]] = {}
    for event in events:
        key = (
            str(event["symbol"]),
            str(event["catalyst_type"]),
            str(event["decision_time"])[:10],
        )
        current = best.get(key)
        if current is None or float(event.get("score", 0.0)) > float(
            current.get("score", 0.0)
        ):
            best[key] = dict(event)
    return sorted(
        best.values(),
        key=lambda item: (item["decision_time"], item["symbol"], item["catalyst_type"]),
    )


def _validate_event(event: Mapping[str, Any]) -> dict[str, Any]:
    symbol = str(event.get("symbol", "")).strip().upper()
    if not symbol:
        raise PitHistoryError("catalyst event is missing a symbol")
    if symbol in HARD_BANNED_CATALYST_SYMBOLS or symbol in INVERSE_ETF_BAN:
        raise PitHistoryError(f"banned symbol {symbol!r} reached the event layer")
    catalyst_type = str(event.get("catalyst_type", ""))
    if catalyst_type not in ALLOWED_CATALYST_TYPES:
        raise PitHistoryError(f"unsupported catalyst_type {catalyst_type!r}")
    available = _as_utc(event.get("available_at"), "event.available_at")
    decision = _as_utc(event.get("decision_time"), "event.decision_time")
    if available > decision:
        raise PitHistoryError(
            f"{symbol} {catalyst_type}: available_at > decision_time (PIT leak)"
        )
    hold_max = event.get("hold_days_max")
    if isinstance(hold_max, bool) or not isinstance(hold_max, int) or hold_max < 1:
        raise PitHistoryError(f"{symbol}: invalid hold_days_max {hold_max!r}")
    hold_min_raw = event.get("hold_days_min", 1)
    if isinstance(hold_min_raw, bool) or not isinstance(hold_min_raw, int) or hold_min_raw < 1:
        raise PitHistoryError(f"{symbol}: invalid hold_days_min {hold_min_raw!r}")
    if hold_min_raw > hold_max:
        raise PitHistoryError(f"{symbol}: hold_days_min must be <= hold_days_max")
    trailing = _finite(
        event.get("trailing_stop_atr_mult"), "trailing_stop_atr_mult", positive=True
    )
    expected = _finite(event.get("expected_return"), "expected_return", positive=True)
    metadata = event.get("metadata")
    if not isinstance(metadata, Mapping):
        raise PitHistoryError(f"{symbol}: event metadata must be an object")
    return {
        "symbol": symbol,
        "catalyst_type": catalyst_type,
        "decision_time": _iso(decision),
        "available_at": _iso(available),
        "hold_days_min": int(hold_min_raw),
        "hold_days_max": int(hold_max),
        "trailing_stop_atr_mult": float(trailing),
        "expected_return": float(expected),
        "score": float(_finite(event.get("score", 0.0), "score")),
        "metadata": dict(metadata),
    }


def _window_bound(value: Any, name: str, *, end_of_day: bool) -> datetime:
    """Accept aware datetimes, calendar dates or ISO strings as window bounds."""
    if isinstance(value, datetime):
        return _as_utc(value, name)
    if isinstance(value, date):
        return datetime.combine(
            value, dt_time.max if end_of_day else dt_time.min, tzinfo=timezone.utc
        )
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise PitHistoryError(f"{name} must be a non-empty timestamp")
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            parsed_day = date.fromisoformat(text)
            return datetime.combine(
                parsed_day,
                dt_time.max if end_of_day else dt_time.min,
                tzinfo=timezone.utc,
            )
        return _as_utc(text, name)
    raise PitHistoryError(f"{name} must be a date/timestamp, got {value!r}")


def extract_pit_catalyst_events(
    symbol: str,
    submissions: Mapping[str, Any] | None,
    bars: Sequence[Any],
    *,
    window_start: datetime | date | str,
    window_end: datetime | date | str,
    cik: str | None = None,
    form4_purchases: Sequence[Any] = (),
    market_cap_usd: float = PROXY_MARKET_CAP_USD,
    retrieved_at: datetime | None = None,
    catalyst_types: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract S1/S2/S3 PIT-safe events for one symbol.

    ``submissions`` is the raw SEC submissions JSON (or ``None``).  Bars may be
    mappings or :class:`PitDailyBar` objects.  Every returned event has aware
    ``available_at <= decision_time`` and only uses information known by that
    session close.  ``catalyst_types`` restricts emission to the selected
    families; distress 8-K parsing always runs so the 30-day Form 4 veto is
    never weakened by excluding ``material_8k``.
    """
    selected_types = _parse_catalyst_types(catalyst_types)
    if not isinstance(symbol, str) or not symbol.strip():
        raise PitHistoryError("symbol must be a non-empty string")
    ticker = symbol.strip().upper()
    if ticker in HARD_BANNED_CATALYST_SYMBOLS or ticker in INVERSE_ETF_BAN:
        return []
    start = _window_bound(window_start, "window_start", end_of_day=False)
    end = _window_bound(window_end, "window_end", end_of_day=True)
    if start > end:
        raise PitHistoryError("window_start must be <= window_end")
    normalized = normalize_daily_bars(bars, name=f"{ticker} bars")
    if not normalized:
        return []
    retrieved = (
        _as_utc(retrieved_at, "retrieved_at")
        if retrieved_at is not None
        else end
    )
    cap = _finite(market_cap_usd, "market_cap_usd", positive=True)
    events, _errors = _candidate_events_for_symbol(
        symbol=ticker,
        submissions=submissions,
        bars=normalized,
        window_start=start,
        window_end=end,
        cik=cik,
        form4_purchases=form4_purchases,
        market_cap_usd=cap,
        retrieved_at=retrieved,
        catalyst_types=selected_types,
    )
    return [_validate_event(event) for event in _dedupe_events(events)]


# ---------------------------------------------------------------------------
# Universe screening
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UniverseScreen:
    symbol: str
    passed: bool
    reasons: tuple[str, ...]
    snapshot: Mapping[str, Any] | None
    adv_usd: float | None = None
    median_price: float | None = None


def screen_universe_symbol(
    symbol: str,
    bars: Sequence[Any],
    *,
    market_cap_usd: float = PROXY_MARKET_CAP_USD,
    quoted_spread_bps: float = DEFAULT_QUOTED_SPREAD_BPS,
) -> UniverseScreen:
    """Screen one symbol against the hard bans and liquid mid-cap floors."""
    ticker = str(symbol).strip().upper()
    if ticker in HARD_BANNED_CATALYST_SYMBOLS or ticker in INVERSE_ETF_BAN:
        return UniverseScreen(
            symbol=ticker,
            passed=False,
            reasons=(
                "hard_banned_symbol"
                if ticker in HARD_BANNED_CATALYST_SYMBOLS
                else "inverse_etf_banned",
            ),
            snapshot=None,
        )
    try:
        normalized = normalize_daily_bars(bars, name=f"{ticker} bars")
    except PitHistoryError:
        return UniverseScreen(
            symbol=ticker,
            passed=False,
            reasons=("invalid_bars",),
            snapshot=None,
        )
    if len(normalized) < ADV_WINDOW + 1:
        return UniverseScreen(
            symbol=ticker,
            passed=False,
            reasons=("insufficient_bars",),
            snapshot=None,
        )
    trailing = normalized[-ADV_WINDOW:]
    adv = float(statistics.fmean(bar.close * bar.volume for bar in trailing))
    median_price = float(statistics.median(bar.close for bar in normalized))
    last_close = normalized[-1].close
    cap = _finite(market_cap_usd, "market_cap_usd", positive=True)
    snapshot = {
        "market_cap_usd": float(cap),
        "price": float(last_close),
        "adv_usd": float(adv),
        "quoted_spread_bps": float(quoted_spread_bps),
        "is_inverse_etf": False,
    }
    reasons: list[str] = []
    if not (CATALYST_MARKET_CAP_MIN_USD <= cap <= CATALYST_MARKET_CAP_MAX_USD):
        reasons.append("market_cap_out_of_band")
    if last_close < CATALYST_MIN_PRICE or median_price < CATALYST_MIN_PRICE:
        reasons.append("price_below_floor")
    if adv < CATALYST_MIN_ADV_USD:
        reasons.append("adv_below_floor")
    screen = CatalystUniverseFilter().evaluate(snapshot, symbol=ticker)
    if not screen.passed:
        for reason in screen.reasons:
            if reason not in reasons:
                reasons.append(reason)
    return UniverseScreen(
        symbol=ticker,
        passed=not reasons,
        reasons=tuple(reasons),
        snapshot=snapshot if not reasons else None,
        adv_usd=adv,
        median_price=median_price,
    )


# ---------------------------------------------------------------------------
# Alpaca read-only daily bars
# ---------------------------------------------------------------------------


def _alpaca_credentials() -> tuple[str, str]:
    key = os.environ.get("APCA_API_KEY_ID", "").strip()
    secret = os.environ.get("APCA_API_SECRET_KEY", "").strip()
    missing = [
        name
        for name, value in (
            ("APCA_API_KEY_ID", key),
            ("APCA_API_SECRET_KEY", secret),
        )
        if not value
    ]
    if missing:
        raise AlpacaCredentialsError(
            "live Alpaca mode requires "
            + " and ".join(missing)
            + "; refusing to fabricate historical bars"
        )
    return key, secret


def _alpaca_status(exc: BaseException) -> int | None:
    return _http_status(exc)


def _call_alpaca_with_retry(
    call: Callable[[], Any], *, sleep_fn: Callable[[float], None]
) -> Any:
    last: BaseException | None = None
    for attempt in range(ALPACA_MAX_RETRIES + 1):
        try:
            return call()
        except Exception as exc:  # noqa: BLE001 - bounded retry then raise
            last = exc
            if _alpaca_status(exc) in (429, 503) and attempt < ALPACA_MAX_RETRIES:
                sleep_fn(min(4.0, ALPACA_API_CALL_DELAY_SECONDS * (2 ** (attempt + 1))))
                continue
            raise
    raise PitHistoryError(f"Alpaca market-data request failed: {last}")


def fetch_alpaca_daily_bars(
    symbols: Sequence[str],
    start: datetime | date,
    end: datetime | date,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    feed: str | None = None,
    batch_size: int = ALPACA_BATCH_SIZE,
) -> dict[str, tuple[PitDailyBar, ...]]:
    """Fetch split-adjusted daily OHLCV from the read-only market-data client."""
    api_key, api_secret = _alpaca_credentials()
    normalized = tuple(
        dict.fromkeys(
            str(symbol).strip().upper()
            for symbol in symbols
            if str(symbol).strip()
        )
    )
    if not normalized:
        raise PitHistoryError("fetch_alpaca_daily_bars needs at least one symbol")
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise PitHistoryError("batch_size must be a positive int")
    start_day = _as_date(start, "start")
    end_day = _as_date(end, "end")
    if start_day > end_day:
        raise PitHistoryError("start must be <= end")
    # Never ingest a possibly-partial current session: only completed daily
    # bars are eligible for a historical PIT replay.
    today = datetime.now(timezone.utc).date()
    completed_end = min(end_day, today - timedelta(days=1))
    if completed_end < start_day:
        raise PitHistoryError(
            "no completed daily session is available in the requested window"
        )
    feed_name = (feed or os.environ.get(ALPACA_FEED_ENV, ALPACA_DEFAULT_FEED)).strip().lower()
    if not feed_name:
        feed_name = ALPACA_DEFAULT_FEED

    try:
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise PitHistoryError(f"alpaca-py market-data SDK unavailable: {exc}") from exc

    try:
        client = StockHistoricalDataClient(api_key, api_secret)
    except Exception as exc:  # noqa: BLE001 - fail closed with a clear error
        raise PitHistoryError(
            f"Alpaca market-data client initialization failed: {exc}"
        ) from exc
    start_dt = datetime.combine(start_day, dt_time.min, tzinfo=timezone.utc)
    # Include the completed end calendar day: daily bars are stamped at the
    # session open.
    end_dt = datetime.combine(
        completed_end + timedelta(days=1), dt_time.min, tzinfo=timezone.utc
    )
    bars_by_symbol: dict[str, tuple[PitDailyBar, ...]] = {}
    batches = [
        normalized[index : index + batch_size]
        for index in range(0, len(normalized), batch_size)
    ]
    for batch_index, batch in enumerate(batches):
        if batch_index > 0:
            sleep_fn(ALPACA_API_CALL_DELAY_SECONDS)

        def request_bars(feed_value: str) -> Any:
            feed_enum = DataFeed.IEX if feed_value == "iex" else DataFeed(feed_value)
            request = StockBarsRequest(
                symbol_or_symbols=list(batch),
                timeframe=TimeFrame.Day,
                start=start_dt,
                end=end_dt,
                adjustment=Adjustment.SPLIT,
                feed=feed_enum,
            )
            return client.get_stock_bars(request)

        try:
            response = _call_alpaca_with_retry(
                lambda: request_bars(feed_name), sleep_fn=sleep_fn
            )
        except Exception as exc:  # noqa: BLE001
            # A paper key may be entitled to SIP but not IEX (or vice versa);
            # try the other real feed once, never a synthetic substitute.
            fallback = "sip" if feed_name == "iex" else "iex"
            try:
                response = _call_alpaca_with_retry(
                    lambda: request_bars(fallback), sleep_fn=sleep_fn
                )
            except Exception:
                raise PitHistoryError(
                    f"Alpaca daily-bar fetch failed for {list(batch)}: {exc}"
                ) from exc
        payload = getattr(response, "data", response)
        if not isinstance(payload, Mapping):
            raise PitHistoryError("Alpaca daily-bar response is not a symbol mapping")
        for symbol in batch:
            raw_bars = payload.get(symbol) or payload.get(symbol.lower())
            if raw_bars is None:
                continue
            bars_by_symbol[symbol] = normalize_daily_bars(
                list(raw_bars),
                name=f"Alpaca {symbol} bars",
                start=start_day,
                end=completed_end,
            )
    return bars_by_symbol


# ---------------------------------------------------------------------------
# Dataset assembly
# ---------------------------------------------------------------------------


def _normalize_symbols(symbols: Sequence[str] | str | None) -> list[str]:
    if symbols is None:
        raw: Sequence[str] = DEFAULT_SYMBOLS
    elif isinstance(symbols, str):
        raw = [part for part in symbols.split(",")]
    else:
        raw = symbols
    return list(
        dict.fromkeys(
            str(symbol).strip().upper()
            for symbol in raw
            if str(symbol).strip()
        )
    )


def compute_dataset_sha256(document: Mapping[str, Any]) -> str:
    """Canonical SHA-256 over events/bars/sgov/universe (not volatile metadata)."""
    payload = {
        key: document.get(key)
        for key in ("events", "bars", "sgov", "universe")
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _merge_screened(
    screened: dict[str, Any],
    symbol: str,
    reasons: Sequence[str],
) -> None:
    counts = screened["counts"]
    reason_map = screened["reasons"]
    reason_map[symbol] = list(dict.fromkeys(str(reason) for reason in reasons))
    for reason in reason_map[symbol]:
        counts[reason] = int(counts.get(reason, 0)) + 1


def build_alpaca_pit_dataset(
    *,
    symbols: Sequence[str] | str | None = None,
    days: int = DEFAULT_DAYS,
    include_form4: bool = False,
    bars_fetcher: BarsFetcher | None = None,
    sec_transport: SecTransport | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
    market_caps: Mapping[str, float] | None = None,
    catalyst_types: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Collect and assemble the real-market Engine 3 replay dataset.

    ``bars_fetcher`` is injectable for offline tests and receives
    ``(symbols, start, end)`` with aware UTC datetimes.  Live mode uses
    :func:`fetch_alpaca_daily_bars` and therefore requires both Alpaca env
    credentials.  ``catalyst_types`` restricts emitted families (default: all
    three) and is recorded verbatim in ``source``.
    """
    selected_types = _parse_catalyst_types(catalyst_types)
    if isinstance(days, bool) or not isinstance(days, int) or days < 30:
        raise PitHistoryError("days must be an integer >= 30")
    requested = _normalize_symbols(symbols)
    if not requested:
        raise PitHistoryError("at least one symbol is required")
    end = (
        _window_bound(now, "now", end_of_day=False)
        if now is not None
        else datetime.now(timezone.utc).replace(microsecond=0)
    )
    start = end - timedelta(days=days)
    banned = sorted(
        {
            symbol
            for symbol in requested
            if symbol in HARD_BANNED_CATALYST_SYMBOLS or symbol in INVERSE_ETF_BAN
        }
    )
    reserved = {"SGOV"}
    eligible = [
        symbol
        for symbol in requested
        if symbol not in set(banned) and symbol not in reserved
    ]
    if not eligible:
        raise PitHistoryError(
            "every requested symbol is hard-banned or reserved for SGOV carry; "
            "no tradable universe remains"
        )
    screened: dict[str, Any] = {
        "banned_symbols": banned,
        "counts": {"banned_symbols": len(banned)},
        "reasons": {},
    }
    if banned:
        screened["reasons"] = {symbol: ["banned_symbol"] for symbol in banned}
    for symbol in sorted(reserved.intersection(requested)):
        _merge_screened(screened, symbol, ("reserved_cash_symbol",))
    screened["counts"].setdefault("reserved_cash_symbol", 0)

    fetch_symbols = [*eligible, "SGOV"]
    fetcher = bars_fetcher or fetch_alpaca_daily_bars
    try:
        raw_bars = fetcher(tuple(fetch_symbols), start, end)
    except PitHistoryError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PitHistoryError(f"bars fetcher failed: {exc}") from exc
    if not isinstance(raw_bars, Mapping):
        raise PitHistoryError("bars fetcher must return a symbol -> bar-sequence mapping")
    bars_by_symbol: dict[str, tuple[PitDailyBar, ...]] = {}
    for key, value in raw_bars.items():
        symbol = str(key).strip().upper()
        if symbol not in fetch_symbols:
            continue
        try:
            bars_by_symbol[symbol] = normalize_daily_bars(
                value,
                name=f"{symbol} bars",
                start=start.date(),
                end=end.date(),
            )
        except PitHistoryError as exc:
            if symbol == "SGOV":
                raise PitHistoryError(f"SGOV bars are invalid: {exc}") from exc
            _merge_screened(screened, symbol, ("invalid_bars",))

    caps = {
        str(key).strip().upper(): float(value)
        for key, value in (market_caps or {}).items()
        if str(key).strip()
    }
    cap_basis = "provided" if caps else "conservative_midcap_proxy"
    included: list[str] = []
    universe: dict[str, dict[str, Any]] = {}
    for symbol in eligible:
        bars = bars_by_symbol.get(symbol, ())
        if not bars:
            _merge_screened(screened, symbol, ("missing_bars",))
            continue
        cap = caps.get(symbol, PROXY_MARKET_CAP_USD)
        screen = screen_universe_symbol(symbol, bars, market_cap_usd=cap)
        if not screen.passed:
            _merge_screened(screened, symbol, screen.reasons)
            continue
        included.append(symbol)
        universe[symbol] = dict(screen.snapshot or {})

    if not included:
        raise PitHistoryError(
            "no requested symbol passed the liquid mid-cap universe screen; "
            "refusing to emit an empty real-market dataset"
        )

    sgov_bars = bars_by_symbol.get("SGOV", ())
    if not sgov_bars:
        raise PitHistoryError(
            "SGOV daily bars are missing; Engine 3 idle-cash carry cannot be "
            "reconstructed and synthetic data is forbidden"
        )

    sec_result = SecSubmissionsResult()
    sec_pacer = _RequestPacer(SEC_MIN_REQUEST_DELAY_SECONDS, sleep_fn)
    if included:
        sec_result = fetch_sec_submissions(
            included,
            transport=sec_transport,
            sleep_fn=sleep_fn,
            pacer=sec_pacer,
        )
        if not sec_result.submissions_by_symbol:
            raise PitHistoryError(
                "SEC EDGAR returned no submissions for the screened universe: "
                + "; ".join(sec_result.errors[:5])
            )
    errors: list[str] = list(sec_result.errors)
    events: list[dict[str, Any]] = []
    for symbol in included:
        submissions = sec_result.submissions_by_symbol.get(symbol)
        cik = sec_result.cik_by_symbol.get(symbol)
        form4_purchases: Sequence[Any] = ()
        if include_form4 and submissions is not None and cik is not None:
            purchases, form4_errors = fetch_form4_purchases_for_symbol(
                symbol=symbol,
                submissions=submissions,
                cik=cik,
                transport=sec_transport or _default_sec_transport,
                pacer=sec_pacer,
                user_agent=sec_user_agent(),
            )
            errors.extend(form4_errors)
            form4_purchases = purchases
        symbol_events, symbol_errors = _candidate_events_for_symbol(
            symbol=symbol,
            submissions=submissions,
            bars=bars_by_symbol[symbol],
            window_start=start,
            window_end=end,
            cik=cik,
            form4_purchases=form4_purchases,
            market_cap_usd=universe[symbol]["market_cap_usd"],
            retrieved_at=sec_result.retrieved_at or end,
            catalyst_types=selected_types,
        )
        errors.extend(symbol_errors)
        events.extend(symbol_events)
    events = [_validate_event(event) for event in _dedupe_events(events)]

    ordered_bars = {
        symbol: [_bar_dict(bar) for bar in bars_by_symbol[symbol]]
        for symbol in included
    }
    # The replay loader validates SGOV through the same OHLC parser, so the
    # real open/high/low are kept alongside the contract's timestamp/close.
    ordered_sgov = [_bar_dict(bar) for bar in sgov_bars]
    document: dict[str, Any] = {
        "data_provenance": "real_market_history",
        "source": {},
        "events": events,
        "bars": ordered_bars,
        "sgov": ordered_sgov,
        "universe": {symbol: universe[symbol] for symbol in included},
    }
    dataset_sha = compute_dataset_sha256(document)
    counts = screened["counts"]
    for reason in (
        "missing_bars",
        "invalid_bars",
        "insufficient_bars",
        "price_below_floor",
        "adv_below_floor",
        "market_cap_out_of_band",
    ):
        counts.setdefault(reason, 0)
    document["source"] = {
        "venues": ["sec_edgar", "alpaca_market_data"],
        "fetched_at": _iso(end),
        "window_start": _iso(start),
        "window_end": _iso(end),
        "symbols_requested": len(requested),
        "symbols_included": len(included),
        "requested_symbols": requested,
        "included_symbols": included,
        "screened_out": screened,
        "dataset_sha256": dataset_sha,
        "collection_mode": (
            "injected_test_double"
            if bars_fetcher is not None or sec_transport is not None
            else "live_read_only"
        ),
        "market_cap_basis": cap_basis,
        "market_cap_proxy_usd": PROXY_MARKET_CAP_USD,
        "bar_adjustment": "split",
        "quoted_spread_assumption_bps": DEFAULT_QUOTED_SPREAD_BPS,
        "form4_included": bool(include_form4),
        "catalyst_types": list(selected_types),
        "event_counts": {
            catalyst_type: sum(
                1 for event in events if event["catalyst_type"] == catalyst_type
            )
            for catalyst_type in CATALYST_TYPE_ORDER
        },
        "sec_errors": errors[:50],
        "sec_retrieved_at": _iso(sec_result.retrieved_at)
        if sec_result.retrieved_at is not None
        else None,
        "bar_symbols": ["SGOV", *included],
    }
    return _json_safe(document)


# ---------------------------------------------------------------------------
# Replay convenience + CLI
# ---------------------------------------------------------------------------


def _load_replay_module() -> Any:
    path = Path(__file__).with_name("run_w7_replays.py")
    spec = importlib.util.spec_from_file_location("_w7_replays_for_pit_fetch", path)
    if spec is None or spec.loader is None:
        raise PitHistoryError(f"cannot load replay module at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _render_engine3_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# Engine 3 — Real 2-Year Alpaca Catalyst Replay",
        "",
        f"- provenance: `{report.get('data_provenance')}`",
        f"- real_market_verified: `{report.get('real_market_verified')}`",
        f"- replay_events: `{report.get('replay_events')}`",
        f"- pit_violations_blocked: `{report.get('pit_violations_blocked')}`",
        f"- banned_symbol_blocks: `{report.get('banned_symbol_blocks')}`",
        f"- trading_net_pnl_usd: `{report.get('trading_net_pnl_usd')}`",
        f"- sgov_carry_usd: `{report.get('sgov_carry_usd')}`",
        f"- significance: `{report.get('significance')}`",
        f"- window: `{report.get('window_start')}` → `{report.get('window_end')}`",
        f"- reproducibility_sha256: `{report.get('reproducibility_sha256')}`",
        "",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only SEC EDGAR + Alpaca PIT historical fetcher for the "
            "Engine 3 two-year catalyst replay (SPEC-W7-06e)."
        )
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Required JSON output path for the --alpaca-data dataset.",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help="Lookback window in calendar days (default: 730).",
    )
    parser.add_argument(
        "--symbols",
        default=None,
        help="Optional CSV symbol override; defaults to the curated mid-cap list.",
    )
    parser.add_argument(
        "--include-form4",
        action="store_true",
        help="Also fetch/parse Form 4 XMLs for S1 insider clusters (slower).",
    )
    parser.add_argument(
        "--catalyst-types",
        default=None,
        help=(
            "Comma-separated catalyst subset of "
            "pead,form4_cluster,material_8k (default: all three)."
        ),
    )
    parser.add_argument(
        "--run-replay-out-json",
        default=None,
        help="Optional Engine 3 replay report JSON path.",
    )
    parser.add_argument(
        "--run-replay-out-md",
        default=None,
        help="Optional Engine 3 replay report Markdown path.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        catalyst_types = _parse_catalyst_types(args.catalyst_types)
    except ValueError as exc:
        print(f"[fetch-alpaca-pit] BLOCKED: {exc}", file=sys.stderr)
        return 2
    try:
        dataset = build_alpaca_pit_dataset(
            symbols=args.symbols,
            days=args.days,
            include_form4=args.include_form4,
            catalyst_types=catalyst_types,
        )
    except AlpacaCredentialsError as exc:
        print(f"[fetch-alpaca-pit] BLOCKED: {exc}", file=sys.stderr)
        return 2
    except PitHistoryError as exc:
        print(f"[fetch-alpaca-pit] BLOCKED: {exc}", file=sys.stderr)
        return 2
    except (ValueError, TypeError) as exc:
        print(f"[fetch-alpaca-pit] BLOCKED: {exc}", file=sys.stderr)
        return 2

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(dataset, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    source = dataset["source"]
    print(
        "[fetch-alpaca-pit] wrote "
        f"{output} symbols={source['symbols_included']}/"
        f"{source['symbols_requested']} events={len(dataset['events'])} "
        f"sha256={source['dataset_sha256']}"
    )

    if args.run_replay_out_json or args.run_replay_out_md:
        try:
            replays = _load_replay_module()
            loaded = replays.load_alpaca_dataset(output)
            report = replays.run_alpaca_catalyst_replay(loaded).to_dict()
        except (ValueError, TypeError, PitHistoryError) as exc:
            print(f"[fetch-alpaca-pit] replay BLOCKED: {exc}", file=sys.stderr)
            return 2
        if args.run_replay_out_json:
            replay_path = Path(args.run_replay_out_json)
            replay_path.parent.mkdir(parents=True, exist_ok=True)
            replay_path.write_text(
                json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n",
                encoding="utf-8",
            )
        if args.run_replay_out_md:
            markdown_path = Path(args.run_replay_out_md)
            markdown_path.parent.mkdir(parents=True, exist_ok=True)
            markdown_path.write_text(
                _render_engine3_markdown(report), encoding="utf-8"
            )
        print(
            "[fetch-alpaca-pit] engine3 "
            f"provenance={report['data_provenance']} "
            f"real_market_verified={report['real_market_verified']} "
            f"events={report['replay_events']} "
            f"pit_violations_blocked={report['pit_violations_blocked']} "
            f"trading_net_pnl_usd={report['trading_net_pnl_usd']:.2f} "
            f"sgov_carry_usd={report['sgov_carry_usd']:.2f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
