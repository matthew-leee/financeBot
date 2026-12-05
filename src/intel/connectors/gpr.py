"""Caldara-Iacoviello Geopolitical Risk connector (SPEC-W3-05, FBOT-04(d)).

Parses daily GPRD/GPRT/GPRA CSV/TSV bytes into PIT observations and macro
IntelEvents, plus a shift-safe shock detector. Transport injected
(http_get/sleeper) so tests never touch the network. The upstream
Caldara-Iacoviello endpoint serves a binary ``.xls`` file (OLE) at
``UPSTREAM_GPR_XLS_URL``; callers must supply an explicit ``source_url`` and
``retrieved_at`` -- no fabricated dead default is assumed. Binary ``.xls``
payloads are parsed via ``xlrd`` when importable, otherwise fail closed.
D-030: validate at this loader boundary, fail closed into errors; no DRM.
"""
from __future__ import annotations

import csv
import hashlib
import importlib.util
import io
import math
import re
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

import config
from src.intel.models import (
    IntelEvent,
    compute_content_hash,
    compute_event_id,
    ensure_utc,
)
from src.intel.ontology import ONTOLOGY_VERSION

if TYPE_CHECKING:
    from src.intel.store import IntelStore

GPR_CONNECTOR_VERSION = "1.0.0"
PENDING_FILTER_VERSION = "4g-pending"
GPR_SERIES = {"GPRD": "daily", "GPRT": "threats", "GPRA": "acts"}
#: Real Caldara-Iacoviello upstream: binary ``.xls`` (OLE), not ``.csv``.
UPSTREAM_GPR_XLS_URL = "https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.xls"
UTC = timezone.utc

#: Caldara-Iacoviello published column aliases: the paper files name the
#: threats/acts components GPRD_THREAT / GPRD_ACT. Accept both spellings and
#: normalize onto the canonical GPRT / GPRA series keys.
_HEADER_ALIASES = {
    "GPRD": "GPRD",
    "GPRT": "GPRT",
    "GPRD_THREAT": "GPRT",
    "GPRA": "GPRA",
    "GPRD_ACT": "GPRA",
}

#: Strict ASCII decimal: digits with optional fraction/exponent. Rejects
#: underscores (``1_0``), a leading ``+`` (``+5``) and non-ASCII digits such
#: as Arabic-Indic numerals, all of which ``float()`` would otherwise accept.
_NUMERIC_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$")

@dataclass(frozen=True)
class GprObservation:
    series: str
    event_time: datetime
    value: float
    available_at: datetime
    revision_id: str
    source_url: str

@dataclass(frozen=True)
class GprShockSignal:
    event_time: datetime
    available_at: datetime
    gprd: float
    z_score: float | None
    shock: bool
    escalation: bool
    acts_ratio: float | None
    status: str

@dataclass(frozen=True)
class GprFetchResult:
    observations: tuple[GprObservation, ...] = ()
    events: tuple[IntelEvent, ...] = ()
    errors: tuple[str, ...] = ()

def _event_date(raw: str) -> datetime | None:
    text = raw.strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            d = datetime.strptime(text, fmt)
            return datetime(d.year, d.month, d.day, tzinfo=UTC)
        except ValueError:
            continue
    return None

def _as_utc(v: datetime) -> datetime:
    return v.replace(tzinfo=UTC) if v.tzinfo is None or v.utcoffset() is None else v.astimezone(UTC)

def _revision(series: str, event_time: datetime, vintage: str, value: float) -> str:
    return hashlib.sha256(f"{series}|{event_time.isoformat()}|{vintage}|{value!r}".encode()).hexdigest()

def _available(event_time, published_at, errors, lineno) -> datetime:
    cons = event_time + timedelta(days=1)
    if published_at is None:
        return cons
    if published_at.tzinfo is None or published_at.utcoffset() is None:
        errors.append(f"line {lineno}: naive published_at; conservative +1 day used")
        return cons
    pub = published_at.astimezone(UTC)
    if pub <= event_time:
        errors.append(f"line {lineno}: published_at <= event_time; conservative +1 day used")
        return cons
    return pub

def parse_gpr_csv(
    raw_bytes: bytes,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    published_at: datetime | None = None,
    source_url: str = UPSTREAM_GPR_XLS_URL,
    file_vintage: str | None = None,
) -> tuple[tuple[GprObservation, ...], tuple[str, ...]]:
    """Parse daily GPR bytes -> (observations, errors). Never raises.

    CSV/TSV text is parsed with the stdlib ``csv`` module. Binary ``.xls``
    (OLE ``\\xd0\\xcf\\x11\\xe0``) is parsed via ``xlrd``/``pandas.read_excel``
    when ``xlrd`` is importable; otherwise fails closed with
    ``"binary .xls payload requires xlrd or pre-converted CSV"``.
    """
    errors_: list[str] = []
    if raw_bytes is None:
        return (), ("raw_bytes is None",)
    if isinstance(raw_bytes, str):
        raw_bytes = raw_bytes.encode("utf-8")
    if not isinstance(raw_bytes, (bytes, bytearray)):
        return (), (f"raw_bytes must be bytes, got {type(raw_bytes).__name__}",)
    raw_b = bytes(raw_bytes)
    if raw_b[:4] == b"\xd0\xcf\x11\xe0":
        if importlib.util.find_spec("xlrd") is None:
            return (), ("binary .xls payload requires xlrd or pre-converted CSV",)
        try:
            frame = pd.read_excel(io.BytesIO(raw_b), engine="xlrd")
            raw_b = frame.to_csv(index=False).encode("utf-8")
        except Exception as e:  # noqa: BLE001
            return (), (f"binary .xls payload requires xlrd or pre-converted CSV: {e}",)
    raw_bytes = raw_b
    errors: list[str] = errors_
    try:
        text = bytes(raw_bytes).decode("utf-8-sig")
    except (UnicodeDecodeError, ValueError) as e:
        return (), (f"binary/non-UTF-8 payload requires CSV conversion: {e}",)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return (), ("empty gpr payload: no header row",)
    delim = ","
    if lines[0].count("\t") >= 1 and lines[0].count("\t") >= lines[0].count(","):
        delim = "\t"
    elif lines[0].count(";") > lines[0].count(","):
        delim = ";"
    rows = iter(csv.reader(io.StringIO(text), delimiter=delim))
    header = next((r for r in rows if r and any(c.strip() for c in r)), None)
    if header is None:
        return (), ("empty gpr payload: no header row",)
    norm = [c.strip().upper() for c in header]
    # Duplicate header columns are ambiguous: fail closed.
    seen_norm: set[str] = set()
    dup_names: list[str] = []
    for n in norm:
        if n in seen_norm and n not in dup_names:
            dup_names.append(n)
        seen_norm.add(n)
    if dup_names:
        return (), (f"gpr header has duplicate columns {dup_names}: {header!r}",)
    date_idx = next(
        (i for i, n in enumerate(norm) if n in ("DAY", "DATE") or "DAY" in n or "DATE" in n),
        None,
    )
    sidx: dict[str, int] = {}
    for idx, n in enumerate(norm):
        series = _HEADER_ALIASES.get(n)
        if series is None:
            continue
        if series in sidx:
            return (), (
                f"gpr header has duplicate series column for {series}: {header!r}",
            )
        sidx[series] = idx
    if date_idx is None or len(sidx) != len(GPR_SERIES):
        return (), (f"gpr header must carry DAY/date plus {sorted(GPR_SERIES)}; got {header!r}",)
    needed = max(date_idx, *sidx.values())
    vintage = (
        file_vintage
        if file_vintage is not None
        else hashlib.sha256(bytes(raw_bytes)).hexdigest()[:12]
    )
    low = _as_utc(start).date() if start is not None else None
    high = _as_utc(end).date() if end is not None else None
    # physical line number of header (for error messages)
    try:
        header_lineno = text.splitlines().index(lines[0]) + 1
    except ValueError:
        header_lineno = 1
    lineno, obs = header_lineno, []
    seen_dates: set[str] = set()
    data_rows_seen = 0
    for row in rows:
        lineno += 1
        if not row or all(not c.strip() for c in row):
            continue
        data_rows_seen += 1
        if len(row) != len(header):
            errors.append(
                f"line {lineno}: column count mismatch (expected {len(header)}, "
                f"got {len(row)}); row skipped"
            )
            continue
        et = _event_date(row[date_idx])
        if et is None:
            errors.append(f"line {lineno}: unparseable date {row[date_idx]!r}; row skipped")
            continue
        date_key = et.date().isoformat()
        if date_key in seen_dates:
            errors.append(f"line {lineno}: duplicate date {date_key}; row skipped")
            continue
        seen_dates.add(date_key)
        if (low and et.date() < low) or (high and et.date() > high):
            continue
        avail = _available(et, published_at, errors, lineno)
        for series, idx in sorted(sidx.items()):
            cell = row[idx].strip()
            if cell in ("", "."):
                errors.append(f"line {lineno}: missing {series} value; skipped")
                continue
            if not _NUMERIC_RE.fullmatch(cell):
                errors.append(f"line {lineno}: malformed {series} value {cell!r}; skipped")
                continue
            try:
                val = float(cell)
            except ValueError:
                errors.append(f"line {lineno}: malformed {series} value {cell!r}; skipped")
                continue
            if not math.isfinite(val) or val < 0.0:
                errors.append(f"line {lineno}: invalid {series} value {cell!r} (must be finite, >=0); skipped")
                continue
            obs.append(
                GprObservation(series, et, val, avail,
                               _revision(series, et, vintage, val), source_url)
            )
    if data_rows_seen == 0:
        errors.append("header-only payload: no data rows; no observations emitted")
    obs.sort(key=lambda o: (o.event_time, o.series))
    return tuple(obs), tuple(errors)

def _to_event(obs: GprObservation, retrieved_at: datetime) -> IntelEvent:
    nk = f"gpr|{obs.series}|{obs.event_time.date().isoformat()}|{obs.revision_id}"
    raw: dict[str, Any] = {
        "macro": True, "series": obs.series, "field": obs.series,
        "value": obs.value, obs.series: obs.value,
        "event_date": obs.event_time.date().isoformat(),
        "source_url": obs.source_url, "natural_key": nk,
    }
    return IntelEvent(
        event_id=compute_event_id("gpr", nk, obs.available_at),
        source="gpr", source_version=GPR_CONNECTOR_VERSION,
        event_time=obs.event_time, available_at=obs.available_at,
        retrieved_at=retrieved_at, entity_ids=(),
        title=f"GPR {obs.series} geopolitical risk index: {obs.value:g}",
        body=(
            f"Caldara-Iacoviello geopolitical risk {obs.series} "
            f"({GPR_SERIES[obs.series]}) value {obs.value:g} on "
            f"{obs.event_time.date().isoformat()} from {obs.source_url}."
        ),
        url=obs.source_url, content_hash=compute_content_hash(raw),
        revision_id=obs.revision_id, raw=raw,
        ontology_version=ONTOLOGY_VERSION, filter_version=PENDING_FILTER_VERSION,
    )

def _coerce(p: Any) -> bytes:
    if isinstance(p, (bytes, bytearray)):
        return bytes(p)
    if isinstance(p, str):
        return p.encode("utf-8")
    for attr in ("content", "data", "text"):
        if hasattr(p, attr):
            return _coerce(getattr(p, attr))
    if hasattr(p, "read"):
        return _coerce(p.read())
    raise TypeError(f"http_get returned unsupported payload: {type(p).__name__}")

def _default_get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=15) as r:  # noqa: S310
        return r.read()

def fetch_gpr(
    *,
    start: datetime,
    end: datetime,
    source_url: str,
    retrieved_at: datetime,
    http_get=None,
    sleeper=None,
    delay: float | None = None,
    published_at: datetime | None = None,
) -> GprFetchResult:
    """Fetch GPR file via injected transport -> observations + macro events.

    ``source_url`` and ``retrieved_at`` are explicit required keywords (no
    silent defaults, never ``datetime.now()`` or a dead fabricated URL).
    ``retrieved_at`` is validated with ``ensure_utc`` and never fabricated as
    ``available_at``. ``delay`` defaults to ``config.API_CALL_DELAY_SECONDS``;
    when ``sleeper`` is supplied it is invoked with that effective delay if
    positive.
    """
    if not isinstance(source_url, str) or not source_url.strip():
        return GprFetchResult((), (), ("source_url must be a non-empty string",))
    try:
        effective_retrieved = ensure_utc(retrieved_at, "retrieved_at")
    except Exception as e:  # noqa: BLE001
        return GprFetchResult((), (), (f"invalid retrieved_at: {e}",))
    try:
        effective_delay = (
            float(config.API_CALL_DELAY_SECONDS) if delay is None else float(delay)
        )
        if sleeper is not None and effective_delay > 0:
            sleeper(effective_delay)
        payload = (http_get if http_get is not None else _default_get)(source_url)
        raw = _coerce(payload)
    except Exception as e:  # noqa: BLE001
        return GprFetchResult((), (), (f"fetch failed: {e}",))
    obs, perrs = parse_gpr_csv(
        raw, start=start, end=end, published_at=published_at, source_url=source_url
    )
    errors, events = list(perrs), []
    for o in obs:
        try:
            events.append(_to_event(o, effective_retrieved))
        except Exception as e:  # noqa: BLE001
            errors.append(f"event build failed for {o.series} {o.event_time.date().isoformat()}: {e}")
    return GprFetchResult(tuple(obs), tuple(events), tuple(errors))

def ingest_gpr_events(store: "IntelStore", events: Sequence[IntelEvent]) -> int:
    """Idempotently ingest GPR events, tolerating newer ``retrieved_at``.

    Skips any event already present in ``store`` with identical
    ``(content_hash, revision_id, available_at)`` for the same ``event_id``
    (even when the re-fetch carries a later ``retrieved_at``). All other
    (new/revised vintage) events delegate to ``store.append`` which still
    fails closed with ``IntelStoreConflictError`` when an ``event_id`` exists
    with a different ``content_hash``. Returns rows inserted.
    """
    if events is None:
        raise TypeError("events must be a sequence of IntelEvent")
    batch = tuple(events)
    for e in batch:
        if not isinstance(e, IntelEvent):
            raise TypeError("events must contain only IntelEvent instances")
    if not batch:
        return 0
    max_available = max(e.available_at for e in batch)
    # Public read path only: everything knowable by the latest candidate.
    existing = store.events_as_of(max_available, sources={"gpr"})
    by_id = {e.event_id: e for e in existing}
    to_insert: list[IntelEvent] = []
    for ev in batch:
        cur = by_id.get(ev.event_id)
        if (
            cur is not None
            and cur.content_hash == ev.content_hash
            and cur.revision_id == ev.revision_id
            and cur.available_at == ev.available_at
        ):
            continue
        to_insert.append(ev)
    if not to_insert:
        return 0
    return store.append(tuple(to_insert))

def gpr_shock(
    series: pd.Series,
    *,
    window: int = 252,
    z_threshold: float = 2.0,
    escalation_window: int = 20,
    escalation_threshold: float = 0.25,
    gpra: pd.Series | None = None,
) -> pd.DataFrame:
    """Shift-safe shock detector: baseline=shift(1), rolling mean/sd(ddof=1).

    Insufficient history or zero/non-finite sd -> NaN z, shock=False,
    status="insufficient_history" (never inf). Escalation compares to the
    prior-window max; acts_ratio is GPRA/GPRD (NaN when GPRD<=0/missing).
    """
    if not isinstance(series, pd.Series):
        raise TypeError("series must be a pandas Series")
    if window < 2:
        raise ValueError("window must be >= 2 for ddof=1")
    if escalation_window < 1:
        raise ValueError("escalation_window must be >= 1")
    if not math.isfinite(z_threshold) or not math.isfinite(escalation_threshold):
        raise ValueError("thresholds must be finite")
    vals = pd.to_numeric(series, errors="coerce").astype(float)
    base = vals.shift(1)
    mean = base.rolling(window=window, min_periods=window).mean()
    sd = base.rolling(window=window, min_periods=window).std(ddof=1)
    pmax = base.rolling(window=escalation_window, min_periods=escalation_window).max()
    fin = lambda s: pd.Series(np.isfinite(s.to_numpy()), index=s.index)  # noqa: E731
    zraw = (vals - mean) / sd
    valid = (
        mean.notna() & sd.notna() & (sd != 0.0) & fin(mean) & fin(sd)
        & vals.notna() & fin(vals) & zraw.notna() & fin(zraw)
    )
    z = zraw.where(valid, float("nan"))
    shock = pd.Series(
        np.asarray((valid & z.notna() & (z >= z_threshold)).fillna(False), dtype=bool),
        index=series.index,
    )
    ok = pmax.notna() & (pmax > 0.0) & vals.notna() & fin(pmax) & fin(vals)
    ratio = pd.Series(float("nan"), index=series.index, dtype=float)
    rv = vals[ok] / pmax[ok] - 1.0
    ratio.loc[rv.index] = rv
    esc = pd.Series(
        np.asarray(
            (ok & ratio.notna() & fin(ratio) & (ratio >= escalation_threshold)).fillna(False),
            dtype=bool,
        ),
        index=series.index,
    )
    if gpra is None:
        acts = pd.Series(float("nan"), index=series.index, dtype=float)
    else:
        if not isinstance(gpra, pd.Series):
            raise TypeError("gpra must be a pandas Series or None")
        g = pd.to_numeric(gpra, errors="coerce").astype(float).reindex(series.index)
        acts = pd.Series(float("nan"), index=series.index, dtype=float)
        m = g.notna() & vals.notna() & (vals > 0.0) & fin(g) & fin(vals)
        acts.loc[m] = g.loc[m] / vals.loc[m]
        acts = acts.where(m, float("nan"))
    status = pd.Series(
        ["ok" if bool(v) else "insufficient_history" for v in valid],
        index=series.index, dtype=object,
    )
    return pd.DataFrame(
        {
            "gprd": vals, "z_score": z.astype(float),
            "shock": shock.astype(bool), "escalation": esc.astype(bool),
            "acts_ratio": acts.astype(float), "status": status,
        },
        index=series.index,
    )

def gpr_shock_signals(
    series: pd.Series,
    *,
    window: int = 252,
    z_threshold: float = 2.0,
    escalation_window: int = 20,
    escalation_threshold: float = 0.25,
    gpra: pd.Series | None = None,
    available_at_lag_days: int = 1,
) -> tuple[GprShockSignal, ...]:
    """DataFrame -> GprShockSignal view (NaN maps to None)."""
    frame = gpr_shock(
        series, window=window, z_threshold=z_threshold,
        escalation_window=escalation_window,
        escalation_threshold=escalation_threshold, gpra=gpra,
    )
    out = []
    for label, row in frame.iterrows():
        if isinstance(label, pd.Timestamp):
            m = label.to_pydatetime()
        elif isinstance(label, datetime):
            m = label
        else:
            raise TypeError(f"gpr index label must be datetime, got {label!r}")
        m = _as_utc(m)
        et = datetime(m.year, m.month, m.day, tzinfo=UTC)
        out.append(
            GprShockSignal(
                et, et + timedelta(days=available_at_lag_days), float(row["gprd"]),
                None if pd.isna(row["z_score"]) else float(row["z_score"]),
                bool(row["shock"]), bool(row["escalation"]),
                None if pd.isna(row["acts_ratio"]) else float(row["acts_ratio"]),
                str(row["status"]),
            )
        )
    return tuple(out)

__all__ = ["GPR_CONNECTOR_VERSION", "GPR_SERIES", "PENDING_FILTER_VERSION", "UPSTREAM_GPR_XLS_URL", "GprFetchResult", "GprObservation", "GprShockSignal", "fetch_gpr", "gpr_shock", "gpr_shock_signals", "ingest_gpr_events", "parse_gpr_csv"]
