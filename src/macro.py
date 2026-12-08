"""
Political-economical data connectors: FRED, BLS, SEC EDGAR.

These connectors turn public macro/filing releases into point-in-time
``PointInTimeRecord`` objects so the interday Strategist can consume long-horizon
political-economical trends through the anti-lookahead feature store boundary:

    provider HTTP ──► vintage-safe available_at ──► PointInTimeRecord
                          (event_time + publication lag)      │
                                                              ▼
                                              PointInTimeFeatureStore.upsert_records()

Hard rules (see AGENTS.md / Architecture.txt):
  * Every record carries event_time AND available_at. available_at is the
    earliest moment the public could know the value -- never earlier.
  * No secrets hardcoded: optional API keys come from environment variables.
  * Strict try/except around every network call; failures degrade to empty
    results + error strings so research/live loops never die on one provider.
  * Rate limited: every outbound call sleeps config.API_CALL_DELAY_SECONDS.
  * Fully mockable: HTTP transport and sleep are injected seams. Tests patch
    these and NEVER hit the network.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

import config
from src.data import PointInTimeRecord

HttpGetter = Callable[..., bytes]

_log = logging.getLogger(__name__)


def _to_utc(ts: datetime) -> datetime:
    """Normalize any datetime to timezone-aware UTC (naive assumed UTC)."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _warn(message: str) -> None:
    """Log a WARN (never raise) for recoverable provider/clock anomalies."""
    _log.warning(message)


def _vintage_tag(*, available_at: datetime, value: float) -> str:
    """
    Deterministic per-vintage tag: stamp + value fingerprint.

    The timestamp alone is not enough — two fetches can share a retrieval stamp
    while returning different (revised) values, and those must stay distinct
    vintages. The value fingerprint guarantees that, while identical
    re-ingestion produces a byte-identical id (fully idempotent).
    """
    fingerprint = hashlib.sha1(f"{float(value):.10g}".encode("utf-8")).hexdigest()[:12]
    return f"{_to_utc(available_at).isoformat()}:{fingerprint}"


def _revision_id(*, series_id: str, event_time: datetime, vintage_tag: str) -> str:
    """Vintage-safe revision id: series + observation + vintage fingerprint."""
    return f"{series_id}:{_to_utc(event_time).isoformat()}:{vintage_tag}"


def _dedupe_identical(
    records: Iterable[PointInTimeRecord],
) -> list[PointInTimeRecord]:
    """
    Collapse only IDENTICAL vintages ``(event_time, revision_id)``.

    Never keeps "the latest row per event_time": distinct vintages are the whole
    point of a point-in-time store and must all be retained so historical
    decisions stay reconstructable.
    """
    deduped: dict[tuple[datetime, str], PointInTimeRecord] = {}
    for rec in records:
        deduped[(rec.event_time, str(rec.revision_id))] = rec
    return sorted(
        deduped.values(),
        key=lambda r: (r.event_time, r.available_at, str(r.revision_id)),
    )


def _default_http_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    method: str = "GET",
    body: bytes | None = None,
) -> bytes:
    """Real HTTP transport used only outside tests."""
    req = urllib.request.Request(url, headers=headers or {}, method=method, data=body)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.read()


class ConnectorResult:
    """Outcome of one connector pass: records plus non-fatal error strings."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.records: list[PointInTimeRecord] = []
        self.errors: list[str] = []

    def add(self, record: PointInTimeRecord) -> None:
        self.records.append(record)

    def fail(self, message: str) -> None:
        self.errors.append(message)

    @property
    def ok(self) -> bool:
        return not self.errors


class MacroConnectorBase:
    """Shared defensive plumbing: throttling, transport seam, error capture."""

    source_name: str = "macro"

    def __init__(
        self,
        *,
        http_get: HttpGetter | None = None,
        sleeper: Callable[[float], None] | None = None,
        delay_seconds: float | None = None,
        retrieved_at: datetime | None = None,
        backfill_mode: bool = False,
    ) -> None:
        self._http_get = http_get or _default_http_get
        self._sleep = sleeper or time.sleep
        self._delay = (
            config.API_CALL_DELAY_SECONDS if delay_seconds is None else delay_seconds
        )
        self._retrieved_at = _to_utc(retrieved_at or datetime.now(timezone.utc))
        # SPEC-W7-01 item 9: historical backfills (ALFRED-style pulls for
        # research/replay) may stamp the PUBLICATION date instead of today's
        # retrieval instant. Real-time fetches keep the strict current-vintage
        # ``max(event + lag, retrieved_at)`` contract (SPEC-W1-03) by default.
        self._backfill_mode = bool(backfill_mode)
        self.result = ConnectorResult(self.source_name)

    def _throttle(self) -> None:
        """Enforce the global minimum delay between provider calls."""
        if self._delay > 0:
            try:
                self._sleep(self._delay)
            except Exception:  # noqa: BLE001 -- a broken sleeper must not kill us
                pass

    def _fetch_bytes(self, **kwargs) -> bytes | None:
        try:
            self._throttle()
            return self._http_get(**kwargs)
        except Exception as exc:  # noqa: BLE001 -- provider failure is not fatal
            self.result.fail(f"{type(exc).__name__}: {exc}")
            return None


# ---------------------------------------------------------------------------
# FRED -- rates, inflation, policy rate (keyless CSV endpoint by default)
# ---------------------------------------------------------------------------


class FredConnector(MacroConnectorBase):
    """
    Fetch FRED series with truthful CURRENT-VINTAGE availability.

    ``fredgraph.csv`` returns the latest revised values, not the values that
    existed on each observation date. A date-only publication lag therefore
    does not make historical observations safe: for revision-prone series the
    fetched value is not knowable before the retrieval time. Records are stamped
    ``available_at = max(observation_date + lag, retrieved_at)``. If a caller
    needs true historical vintages, it must use an ALFRED/vintage-aware source
    instead of this current-vintage connector.
    """

    source_name = "fred"

    FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"

    def fetch_series(
        self,
        *,
        series_ids: Iterable[str],
        start: datetime,
        end: datetime,
    ) -> list[PointInTimeRecord]:
        self.result = ConnectorResult(self.source_name)
        start_d = _to_utc(start).date()
        end_d = _to_utc(end).date()

        for sid in series_ids:
            spec = config.FRED_SERIES.get(sid)
            if spec is None:
                self.result.fail(f"Unknown FRED series '{sid}' (not in config.FRED_SERIES)")
                continue
            entity_id, field_name, lag_days = spec
            url = (
                f"{self.FRED_CSV_URL}?id={sid}"
                f"&cosd={start_d.isoformat()}&coed={end_d.isoformat()}"
            )
            raw = self._fetch_bytes(url=url)
            if raw is None:
                continue
            parsed = self._parse_csv(
                raw,
                sid=sid,
                lag_days=lag_days,
                retrieved_at=self._retrieved_at,
                backfill_mode=self._backfill_mode,
            )
            if not parsed:
                self.result.fail(f"FRED series '{sid}' returned no usable observations")
                continue
            self.result.records.extend(parsed)
        return list(self.result.records)

    def _parse_csv(
        self,
        raw: bytes,
        *,
        sid: str,
        lag_days: float,
        retrieved_at: datetime | None = None,
        backfill_mode: bool | None = None,
    ) -> list[PointInTimeRecord]:
        out: list[PointInTimeRecord] = []
        try:
            text = raw.decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            self.result.fail(f"FRED decode failure for {sid}: {exc}")
            return out

        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
        if len(rows) < 2:
            return out

        retrieval = _to_utc(retrieved_at or self._retrieved_at)
        skew_warned = False

        # Header may be "DATE,<SID>" or "observation_date,<SID>"; column order
        # is stable (date first), which is all we rely on.
        for row in rows[1:]:
            if len(row) < 2:
                continue
            date_raw, value_raw = row[0].strip(), row[1].strip()
            if not date_raw or not value_raw or value_raw in {".", "NA", ""}:
                continue
            try:
                event_time = datetime.fromisoformat(date_raw).replace(tzinfo=timezone.utc)
                value = float(value_raw)
            except (ValueError, TypeError):
                continue
            if retrieval < event_time and not skew_warned:
                # Clock skew / fixture error: retrieval cannot precede the
                # observation. Never fabricate back-history (lag still binds).
                skew_warned = True
                _warn(
                    f"[fred] retrieval stamp {retrieval.isoformat()} precedes "
                    f"observation {event_time.isoformat()} for {sid}; "
                    "enforcing observation + publication lag."
                )
            lagged_available_at = event_time + timedelta(days=float(lag_days))
            backfill = (
                self._backfill_mode if backfill_mode is None else bool(backfill_mode)
            )
            if backfill and retrieval > lagged_available_at:
                # Historical observation older than its publication lag AND
                # fetched later (a backfill): the value was knowable at the
                # publication date, not at our retrieval instant. ``retrieved_at``
                # below keeps the later fetch as explicit audit metadata.
                available_at = lagged_available_at
            else:
                # SPEC-W1-03 (unchanged default): a current-vintage CSV returns
                # the LATEST revised value, so it is not knowable before we
                # retrieved it. Strict max(event + lag, retrieved_at).
                available_at = max(lagged_available_at, retrieval)
            out.append(
                PointInTimeRecord(
                    event_time=event_time,
                    available_at=available_at,
                    source="fred",
                    entity_id=config.FRED_SERIES[sid][0],
                    field=config.FRED_SERIES[sid][1],
                    value=value,
                    # Vintage-safe: revised values for the same observation
                    # append instead of overwriting (SPEC-W1-09).
                    revision_id=_revision_id(
                        series_id=sid,
                        event_time=event_time,
                        vintage_tag=_vintage_tag(
                            available_at=available_at, value=value
                        ),
                    ),
                    retrieved_at=retrieval,
                )
            )

        # Dedupe ONLY identical (event_time, revision_id) pairs. Keeping "the
        # last row per event_time" would silently discard earlier vintages.
        return _dedupe_identical(out)


# ---------------------------------------------------------------------------
# BLS -- labor market statistics (optional; empty default series map)
# ---------------------------------------------------------------------------


class BlsConnector(MacroConnectorBase):
    """
    Fetch BLS series via public API v2 (with key) or v1 (without).

    The API returns latest revised values for each period, so date-only
    publication lags are not enough to make history vintage-safe. Availability
    is bounded below by the retrieval time, exactly like FRED.
    """

    source_name = "bls"

    BLS_V2_URL = "https://api.bls.gov/publicAPI/v2/timeseries/data"
    BLS_V1_URL = "https://api.bls.gov/publicAPI/v1/timeseries/data"

    def _api_key(self) -> str:
        env = getattr(config, "BLS_API_KEY_ENV", "BLS_API_KEY")
        return os.environ.get(env, "").strip()

    def fetch_series(
        self,
        *,
        series_ids: Iterable[str],
        start: datetime,
        end: datetime,
    ) -> list[PointInTimeRecord]:
        self.result = ConnectorResult(self.source_name)
        ids = [s for s in series_ids if s in config.BLS_SERIES]
        unknown = [s for s in series_ids if s not in config.BLS_SERIES]
        for sid in unknown:
            self.result.fail(f"Unknown BLS series '{sid}' (not in config.BLS_SERIES)")
        if not ids:
            return []

        payload = {
            "seriesid": ids,
            "startyear": str(_to_utc(start).year),
            "endyear": str(_to_utc(end).year),
        }
        key = self._api_key()
        headers = {"Content-Type": "application/json"}
        url = self.BLS_V1_URL
        if key:
            payload["registrationkey"] = key
            url = self.BLS_V2_URL

        body = json.dumps(payload).encode("utf-8")
        raw = self._fetch_bytes(url=url, headers=headers, method="POST", body=body)
        if raw is None:
            return []
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            self.result.fail(f"BLS JSON parse failure: {exc}")
            return []
        if str(data.get("status", "")).upper() != "REQUEST_SUCCEEDED":
            self.result.fail(f"BLS status: {data.get('status', 'unknown')}")
        return self._parse_payload(data, retrieved_at=self._retrieved_at)

    def _parse_payload(
        self, data: dict, *, retrieved_at: datetime | None = None
    ) -> list[PointInTimeRecord]:
        out: list[PointInTimeRecord] = []
        for series in (data.get("Results", {}) or {}).get("series", []) or []:
            sid = str(series.get("seriesID", ""))
            spec = config.BLS_SERIES.get(sid)
            if spec is None:
                continue
            entity_id, field_name, lag_days = spec
            observations: list[tuple[datetime, float]] = []
            for obs in series.get("data", []) or []:
                year = str(obs.get("year", ""))
                period = str(obs.get("period", ""))
                value_raw = str(obs.get("value", "")).strip()
                # Monthly periods only (M01..M12); skip M13 annual averages.
                if not year or period not in {f"M{m:02d}" for m in range(1, 13)}:
                    continue
                if not value_raw or value_raw in {"-", "NA"}:
                    continue
                try:
                    month = int(period[1:])
                    event_time = datetime(
                        int(year), month, 1, tzinfo=timezone.utc
                    ) + timedelta(days=31)
                    event_time = event_time.replace(day=1) - timedelta(days=1)
                    value = float(value_raw)
                except (ValueError, TypeError):
                    continue
                # Every distinct observation is kept: a revised period adds a
                # vintage instead of replacing the earlier one.
                observations.append((event_time, value))

            retrieval = _to_utc(retrieved_at or self._retrieved_at)
            skew_warned = False
            for event_time, value in sorted(observations):
                if retrieval < event_time and not skew_warned:
                    skew_warned = True
                    _warn(
                        f"[bls] retrieval stamp {retrieval.isoformat()} precedes "
                        f"observation {event_time.isoformat()} for {sid}; "
                        "enforcing observation + publication lag."
                    )
                available_at = max(
                    event_time + timedelta(days=float(lag_days)), retrieval
                )
                out.append(
                    PointInTimeRecord(
                        event_time=event_time,
                        available_at=available_at,
                        source="bls",
                        entity_id=entity_id,
                        field=field_name,
                        value=value,
                        revision_id=_revision_id(
                            series_id=sid,
                            event_time=event_time,
                            vintage_tag=_vintage_tag(
                                available_at=available_at, value=value
                            ),
                        ),
                    )
                )
        # Dedupe identical vintages only; distinct revisions are all retained.
        return _dedupe_identical(out)


# ---------------------------------------------------------------------------
# SEC EDGAR -- corporate filing timeline (filing-age features)
# ---------------------------------------------------------------------------


class SecEdgarConnector(MacroConnectorBase):
    """
    Fetch filing timelines per ticker from data.sec.gov.

    Two-step flow, both cached-friendly GETs:
      1. company_tickers.json  -> ticker -> CIK mapping
      2. submissions/CIK##########.json -> recent filings arrays

    A filing becomes ``available_at`` filing_date + a conservative lag
    (filings are mostly accepted after US market close; see config).
    """

    source_name = "sec"

    TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
    SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"

    # SEC emits acceptanceDateTime as ISO 8601 ("2026-02-01T16:31:27.000Z") and
    # also as the legacy 14-digit "YYYYMMDDHHMMSS"; both mean UTC when naive.
    _SEC_ACCEPTANCE_LEN = 14

    TRACKED_FORMS = {
        "10-K",
        "10-Q",
        "8-K",
        "6-K",
        "20-F",
        "S-1",
        "S-3",
        "424B5",
        "DEF 14A",
        "13D",
        "13G",
    }

    def _user_agent(self) -> str:
        env = getattr(config, "SEC_USER_AGENT_EMAIL_ENV", "SEC_CONTACT_EMAIL")
        email = os.environ.get(env, "").strip()
        contact = email or "financebot-operator@example.com"
        return f"financeBot ({contact})"

    def _ticker_to_cik(self, symbols: Iterable[str]) -> dict[str, int]:
        wanted = {s.upper() for s in symbols}
        raw = self._fetch_bytes(
            url=self.TICKERS_URL, headers={"User-Agent": self._user_agent()}
        )
        if raw is None:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            self.result.fail(f"EDGAR ticker map parse failure: {exc}")
            return {}
        mapping: dict[str, int] = {}
        for entry in (data or {}).values():
            try:
                ticker = str(entry.get("ticker", "")).upper()
                cik = int(entry.get("cik_str"))
            except (TypeError, ValueError, AttributeError):
                continue
            if ticker in wanted:
                mapping[ticker] = cik
        return mapping

    def fetch_filings(
        self,
        *,
        symbols: Iterable[str],
        start: datetime,
        end: datetime,
    ) -> list[PointInTimeRecord]:
        self.result = ConnectorResult(self.source_name)
        start_utc = _to_utc(start)
        end_utc = _to_utc(end)
        lag = timedelta(days=float(getattr(config, "SEC_FILING_AVAILABLE_LAG_DAYS", 0.75)))

        mapping = self._ticker_to_cik(symbols)
        missing = [s.upper() for s in symbols if s.upper() not in mapping]
        for sym in missing:
            # Not fatal: many tradables (ETFs, crypto pairs) have no CIK.
            self.result.fail(f"No CIK found for '{sym}' (skipped)")

        headers = {"User-Agent": self._user_agent()}
        for sym in sorted(mapping):
            cik = mapping[sym]
            raw = self._fetch_bytes(
                url=self.SUBMISSIONS_URL.format(cik=cik), headers=headers
            )
            if raw is None:
                continue
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                self.result.fail(f"EDGAR submissions parse failure for {sym}: {exc}")
                continue
            records = self._parse_submissions(
                data,
                symbol=sym,
                start=start_utc,
                end=end_utc,
                lag=lag,
            )
            if not records:
                self.result.fail(f"EDGAR returned no tracked filings for {sym}")
            self.result.records.extend(records)
        return list(self.result.records)

    def _parse_acceptance_datetime(self, raw: Any) -> datetime | None:
        """
        Parse SEC ``acceptanceDateTime`` (ISO 8601 or 14-digit UTC stamp).

        Returns ``None`` when the field is ABSENT/empty (caller falls back to
        ``filingDate + lag``) and raises ``ValueError`` when it is present but
        malformed, so the caller can WARN instead of guessing silently. Naive
        values are UTC (SEC publishes in UTC).
        """
        if raw is None:
            return None
        text = str(raw).strip()
        if not text:
            return None
        if len(text) == self._SEC_ACCEPTANCE_LEN and text.isdigit():
            try:
                return datetime.strptime(text, "%Y%m%d%H%M%S").replace(
                    tzinfo=timezone.utc
                )
            except ValueError as exc:
                raise ValueError(f"invalid 14-digit timestamp {text!r}") from exc
        try:
            # Python >= 3.11 accepts a trailing "Z" natively; normalize anyway.
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"invalid ISO 8601 timestamp {text!r}") from exc
        return _to_utc(parsed)

    def _parse_submissions(
        self,
        data: dict,
        *,
        symbol: str,
        start: datetime,
        end: datetime,
        lag: timedelta,
        retrieved_at: datetime | None = None,
    ) -> list[PointInTimeRecord]:
        """
        Emit one record per tracked recent filing.

        Availability semantics:
          * ``acceptanceDateTime`` present and valid -> the filing is knowable at
            acceptance: ``event_time = available_at = acceptance_time``.
          * absent -> conservative fallback ``event_time = filingDate 00:00Z``,
            ``available_at = filingDate + lag`` (never before acceptance).
          * malformed -> WARN + conservative fallback (never crash the run).
          * future-dated acceptance (> ``min(end, retrieved_at)``) -> recorded
            error + skipped: no data from the future ever enters the store.
            ``retrieved_at`` (default: this connector's construction stamp) is
            the moment WE fetched the payload, so a filing accepted after that
            instant could not have been in the response -- accepting it would
            fabricate back-history that the store would then serve as knowable.
        """
        retrieval_stamp = _to_utc(retrieved_at or self._retrieved_at)
        horizon_end = min(_to_utc(end), retrieval_stamp)
        out: list[PointInTimeRecord] = []
        recent = (data or {}).get("filings", {}).get("recent", {}) or {}
        forms = recent.get("form", []) or []
        dates = recent.get("filingDate", []) or []
        accessions = recent.get("accessionNumber", []) or []
        acceptances = recent.get("acceptanceDateTime", []) or []
        for position, (form, filing_date_raw, accession) in enumerate(
            zip(forms, dates, accessions)
        ):
            if form not in self.TRACKED_FORMS:
                continue
            try:
                # filingDate is ISO "YYYY-MM-DD" (sometimes with time).
                filing_date = datetime.fromisoformat(str(filing_date_raw)[:10]).replace(
                    tzinfo=timezone.utc
                )
            except (ValueError, TypeError):
                continue

            acceptance_raw = (
                acceptances[position] if position < len(acceptances) else None
            )
            try:
                acceptance_time = self._parse_acceptance_datetime(acceptance_raw)
            except ValueError as exc:
                acceptance_time = None
                _warn(
                    f"[sec] Malformed acceptanceDateTime {acceptance_raw!r} for "
                    f"{symbol}/{accession} ({exc}); falling back to filingDate + lag."
                )

            if acceptance_time is not None:
                if acceptance_time > horizon_end:
                    self.result.fail(
                        f"SEC acceptanceDateTime {acceptance_time.isoformat()} for "
                        f"{symbol}/{accession} is in the future (window end "
                        f"{horizon_end.isoformat()}, retrieved_at "
                        f"{retrieval_stamp.isoformat()}); skipped."
                    )
                    continue
                event_time = acceptance_time
                available_at = acceptance_time
            else:
                event_time = filing_date
                available_at = filing_date + lag

            if event_time < start or event_time > end:
                continue
            out.append(
                PointInTimeRecord(
                    event_time=event_time,
                    available_at=available_at,
                    source="sec",
                    entity_id=symbol,
                    field="filing_date",
                    value=str(accession),
                    revision_id=str(accession),
                )
            )
        return sorted(out, key=lambda r: r.event_time)


# ---------------------------------------------------------------------------
# Orchestration: bars + macro + filings -> PointInTimeFeatureStore
# ---------------------------------------------------------------------------


# Intraday bars are only useful while fresh: the tactical layer looks back
# config.INTRADAY_LOOKBACK_MINUTES (120 min) and refuses prices older than
# config.MAX_DATA_STALENESS_SECONDS. Replaying hundreds of days of hourly bars
# into the store would add tens of thousands of records that can never be used,
# so the build pass ingests a bounded window (>= 2x the lookback and wide enough
# to cross a weekend gap).
INTRADAY_INGEST_DAYS: float = 7.0


def _memoized_bar_provider(symbols=None, lookback_days=None, batch_fetcher=None) -> Callable[[str], Any]:
    """
    Fetch each symbol's bars at most ONCE per build pass.

    ``_daily_bar_records`` and ``_intraday_bar_records`` need the same vendor
    payload; without memoization one build issued two rate-limited HTTP calls
    per symbol. Failures are cached and re-raised so a broken provider is not
    hammered and every consumer still reports the error. When ``symbols`` is
    given, prefetches via ``fetch_bars_batch`` (T3.3, zero blind per-ticker
    sleeps; monkeypatched ``fetch_bars`` compatibility preserved).
    """
    cache: dict[str, Any] = {}
    prefetched: bool = False

    def get(symbol: str):
        nonlocal prefetched
        if symbol not in cache:
            import src.data as data_mod

            if batch_fetcher is not None:
                _bf = batch_fetcher
            elif (
                symbols is not None
                and getattr(data_mod, "fetch_bars", None)
                is getattr(data_mod, "_DEFAULT_FETCH_BARS", object())
                and hasattr(data_mod, "fetch_bars_batch")
            ):
                _bf = data_mod.fetch_bars_batch
            else:
                _bf = None
            if _bf is not None and symbols is not None and not prefetched:
                prefetched = True
                _syms = list(symbols)
                try:
                    _lb = int(lookback_days) if lookback_days is not None else int(getattr(config, "TRAIN_LOOKBACK_DAYS", 400))
                except Exception:  # noqa: BLE001
                    _lb = 400
                try:
                    _frames = None
                    if callable(_bf):
                        _batch_kwargs: dict[str, Any] = {}
                        try:
                            import inspect as _inspect

                            _sig = _inspect.signature(_bf)
                            _params = _sig.parameters
                            if "timeframe" in _params or any(
                                p.kind == _inspect.Parameter.VAR_KEYWORD
                                for p in _params.values()
                            ):
                                _batch_kwargs["timeframe"] = "1Hour"
                        except (TypeError, ValueError):
                            _batch_kwargs["timeframe"] = "1Hour"
                        try:
                            _frames = _bf(_syms, _lb, **_batch_kwargs)
                        except TypeError:
                            if "timeframe" in _batch_kwargs:
                                _frames = _bf(_syms, _lb)
                            else:
                                raise
                    if isinstance(_frames, dict):
                        for _s, _df in _frames.items():
                            cache[str(_s)] = _df
                except Exception:  # noqa: BLE001 -- fall back per-symbol below
                    pass
            if symbol not in cache:
                try:
                    cache[symbol] = data_mod.fetch_bars(symbol)
                except Exception as exc:  # noqa: BLE001 -- re-raised for consumers
                    cache[symbol] = exc
        value = cache[symbol]
        if isinstance(value, Exception):
            raise value
        return value

    return get


def _daily_bar_records(
    *,
    symbols: Iterable[str],
    start: datetime,
    end: datetime,
    bars_provider: Callable[[str], Any] | None = None,
) -> tuple[list[PointInTimeRecord], list[str]]:
    """
    Convert Alpaca hourly bars into PIT daily-close records (source='alpaca').

    Anti-lookahead rule: each day's record is stamped at the COMPLETION of its
    last hourly bar (event_time = last bar start + 1h) and available_at equals
    that moment, so an intraday query can never see the current day's close
    early. Reuses the legacy ``fetch_bars`` HTTP path (rate-limited there).

    ``bars_provider`` is an optional injection seam (see
    ``_memoized_bar_provider``); when omitted, ``fetch_bars`` is used directly.
    """
    import pandas as pd

    from src.data import fetch_bars

    fetch = bars_provider or fetch_bars
    records: list[PointInTimeRecord] = []
    errors: list[str] = []
    for symbol in symbols:
        try:
            bars = fetch(symbol)
        except Exception as exc:  # noqa: BLE001 -- data fetch must not crash build
            errors.append(f"{symbol}: {type(exc).__name__}: {exc}")
            continue
        if bars is None or getattr(bars, "empty", True):
            errors.append(f"{symbol}: no bars returned")
            continue
        try:
            if not isinstance(bars.index, pd.DatetimeIndex):
                errors.append(f"{symbol}: non-datetime bar index")
                continue
            idx = bars.index
            idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
            closes = pd.Series(
                bars["close"].to_numpy(dtype="float64"), index=idx
            ).dropna()
            if closes.empty:
                errors.append(f"{symbol}: no usable closes")
                continue
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{symbol}: normalization failed: {exc}")
            continue

        start_utc = _to_utc(start)
        end_utc = _to_utc(end)
        for _, day_series in closes.groupby(closes.index.date):
            if day_series.empty:
                continue
            last_bar_start = day_series.index[-1].to_pydatetime()
            event_time = last_bar_start + timedelta(hours=1)  # bar completion
            if event_time < start_utc or event_time > end_utc:
                continue
            records.append(
                PointInTimeRecord(
                    event_time=event_time,
                    available_at=event_time,
                    source="alpaca",
                    entity_id=symbol,
                    field="close",
                    value=float(day_series.iloc[-1]),
                    revision_id=event_time.date().isoformat(),
                )
            )
    return records, errors


class _MixedBarTimezones(ValueError):
    """Bar index carries more than one timezone; refusing to coerce silently."""


def _bar_index_utc(index: Any) -> Any:
    """
    Return a UTC ``DatetimeIndex`` for a bars frame, rejecting mixed timezones.

    Naive timestamps are normalized ONCE to UTC. An object index holding several
    distinct timezones is an upstream defect: coercing it would shift bars and
    corrupt availability, so it raises ``_MixedBarTimezones`` instead.
    """
    import pandas as pd

    if isinstance(index, pd.DatetimeIndex):
        return index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
    offsets = {getattr(value, "tzinfo", None) for value in index}
    if len(offsets) > 1:
        raise _MixedBarTimezones(
            "bar index contains mixed timezones; normalize bars upstream"
        )
    return pd.DatetimeIndex(index).tz_localize("UTC")


def _coerce_bar_duration(value: Any) -> timedelta:
    """Parse a configured intraday bar duration into a ``timedelta``.

    Accepts a ``timedelta``/``pd.Timedelta`` (passthrough), a number of SECONDS
    (an operator writing ``1800`` means half an hour, not 1800ns) or a pandas
    offset alias string such as config's ``INTRADAY_BAR_DURATION = "1h"``.
    Anything unparseable raises ``ValueError`` rather than defaulting silently:
    a wrong bar duration silently shifts every ``available_at`` stamp.
    """
    import pandas as pd

    if isinstance(value, timedelta):
        return value
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Invalid intraday bar_duration {value!r}.")
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        try:
            seconds = float(pd.to_timedelta(str(value)).total_seconds())
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Invalid intraday bar_duration {value!r}; expected a "
                "timedelta, a number of seconds, or a pandas offset alias "
                "such as '1h'/'30min'."
            ) from exc
    duration = timedelta(seconds=seconds)
    if duration <= timedelta(0):
        raise ValueError("bar_duration must be positive.")
    return duration


def _intraday_bar_records(
    *,
    symbols: Iterable[str],
    start: datetime,
    end: datetime,
    bar_duration: timedelta | str | float | None = None,
    max_bars: int | None = None,
    bars_provider: Callable[[str], Any] | None = None,
) -> tuple[list[PointInTimeRecord], list[str]]:
    """
    Convert Alpaca hourly bars into per-bar PIT records (source='alpaca').

    One record per (symbol, bar start, field) so the tactical layer can price an
    order off the freshest COMPLETED bar instead of yesterday's daily close:

        event_time   = bar start          (the interval the bar describes)
        available_at = bar start + duration   (knowable only at completion)
        revision_id  = f"{symbol}:{bar_start.isoformat()}"

    ``bar_duration`` defaults to ``config.INTRADAY_BAR_DURATION`` (the single
    source of truth for how long a bar takes to become knowable), and
    ``max_bars`` to ``config.MAX_INTRADAY_LOOKBACK_BARS``: only the most recent
    ``max_bars`` completed bars per symbol are emitted, because nothing older
    can be reached by any configured intraday lookback and every extra bar is
    permanent store weight.

    Anti-lookahead rules:
      * a bar is invisible until ``available_at`` (see the store's
        ``available_at <= as_of`` filter);
      * bars whose ``close`` is NaN are skipped and counted in ``errors`` so a
        NaN never becomes a feature;
      * duplicate bar timestamps collapse to a single record per
        ``(event_time, revision_id)``;
      * daily and intraday records carry different revision ids, so they coexist
        in the store instead of overwriting each other.
    """
    import math

    import pandas as pd

    from src.data import fetch_bars

    fetch = bars_provider or fetch_bars
    duration = _coerce_bar_duration(
        config.INTRADAY_BAR_DURATION if bar_duration is None else bar_duration
    )
    bar_cap = config.MAX_INTRADAY_LOOKBACK_BARS if max_bars is None else max_bars
    try:
        bar_cap = int(bar_cap)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid max_bars {max_bars!r}.") from exc
    if bar_cap < 1:
        raise ValueError("max_bars must be a positive integer.")

    start_utc = _to_utc(start)
    end_utc = _to_utc(end)
    fields = ("close", "open", "high", "low", "volume", "vwap")

    records: list[PointInTimeRecord] = []
    errors: list[str] = []
    for symbol in symbols:
        try:
            bars = fetch(symbol)
        except Exception as exc:  # noqa: BLE001 -- data fetch must not crash build
            errors.append(f"{symbol}: {type(exc).__name__}: {exc}")
            continue
        if bars is None or getattr(bars, "empty", True):
            errors.append(f"{symbol}: no bars returned")
            continue
        try:
            idx = _bar_index_utc(bars.index)
        except _MixedBarTimezones as exc:
            errors.append(f"{symbol}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{symbol}: non-datetime bar index: {exc}")
            continue

        frame = pd.DataFrame(
            {name: bars[name].to_numpy() for name in fields if name in bars.columns},
            index=idx,
        )
        seen: set[tuple[datetime, str]] = set()
        usable: list[int] = []  # offsets of emit-able bars, chronological
        for offset in range(len(frame)):
            event_time = _to_utc(idx[offset].to_pydatetime())
            key = (event_time, f"{symbol}:{event_time.isoformat()}")
            if key in seen:
                # Duplicate bar timestamp: exactly one vintage is emitted.
                continue
            if event_time < start_utc or event_time > end_utc:
                continue
            bar = frame.iloc[offset]
            if "close" in frame.columns:
                try:
                    close_value = float(bar["close"])
                except (TypeError, ValueError):
                    close_value = float("nan")
                if not math.isfinite(close_value):
                    # NaN/inf close: the bar is unusable, never emit a NaN feature.
                    errors.append(
                        f"{symbol}: bar {event_time.isoformat()} has a non-finite "
                        "close; skipped"
                    )
                    continue
            seen.add(key)
            usable.append(offset)

        # Retain only the most recent ``bar_cap`` completed bars per symbol:
        # the tactical layer can never look further back than the configured
        # cap, so older history would only bloat the store forever.
        if len(usable) > bar_cap:
            usable = usable[-bar_cap:]

        for offset in usable:
            event_time = _to_utc(idx[offset].to_pydatetime())
            revision_id = f"{symbol}:{event_time.isoformat()}"
            bar = frame.iloc[offset]
            for name in fields:
                if name not in frame.columns:
                    continue
                try:
                    value = float(bar[name])
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(value):
                    continue
                records.append(
                    PointInTimeRecord(
                        event_time=event_time,
                        available_at=event_time + duration,
                        source="alpaca",
                        entity_id=symbol,
                        field=name,
                        value=value,
                        revision_id=revision_id,
                    )
                )
    return (
        sorted(
            records,
            key=lambda r: (r.event_time, r.entity_id, r.field),
        ),
        errors,
    )


def populate_feature_store(
    store,
    *,
    symbols: Iterable[str],
    lookback_days: int = 400,
    include_edgar: bool = True,
    connectors: dict | None = None,
) -> dict:
    """
    Populate a PointInTimeFeatureStore from all providers (offline research path).

    Every connector failure is captured, never raised: the store ends up with
    whatever succeeded and the summary reports what did not. Returns a summary
    dict {records, by_source, errors}.

    ``connectors`` allows tests to inject doubles; production builds defaults.
    """
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=int(lookback_days))
    symbols = [s for s in symbols]

    by_source: dict[str, int] = {}
    all_errors: list[str] = []

    def _absorb(records: list[PointInTimeRecord], source: str, errors: list[str]) -> None:
        accepted = store.upsert_records(records)
        by_source[source] = by_source.get(source, 0) + accepted
        all_errors.extend(f"[{source}] {e}" for e in errors)

    # 1) Market bars (Alpaca via legacy fetch path).
    #    Daily closes keep the strategic back-history; intraday bars give the
    #    tactical executor a fresh, completed bar to price orders off. Both live
    #    in the same store under distinct revision ids, and the shared provider
    #    keeps this to ONE vendor fetch per symbol.
    bar_provider = _memoized_bar_provider(symbols=symbols, lookback_days=lookback_days)
    bar_records, bar_errors = _daily_bar_records(
        symbols=symbols, start=start, end=now, bars_provider=bar_provider
    )
    _absorb(bar_records, "alpaca", bar_errors)
    intraday_records, intraday_errors = _intraday_bar_records(
        symbols=symbols,
        start=max(start, now - timedelta(days=float(INTRADAY_INGEST_DAYS))),
        end=now,
        bars_provider=bar_provider,
    )
    _absorb(intraday_records, "alpaca", intraday_errors)

    # 2) FRED macro series.
    fred = (
        connectors.get("fred") if connectors else None
    ) or FredConnector()
    fred_records = fred.fetch_series(
        series_ids=tuple(config.FRED_SERIES), start=start, end=now
    )
    _absorb(fred_records, "fred", list(fred.result.errors))

    # 3) BLS labor series (empty default map -> zero network calls).
    bls = (connectors.get("bls") if connectors else None) or BlsConnector()
    bls_records = bls.fetch_series(
        series_ids=tuple(config.BLS_SERIES), start=start, end=now
    )
    _absorb(bls_records, "bls", list(bls.result.errors))

    # 4) SEC EDGAR filing timelines for equity tickers.
    if include_edgar:
        sec = (connectors.get("sec") if connectors else None) or SecEdgarConnector()
        equity_symbols = [s for s in symbols if "/" not in s]
        sec_records = sec.fetch_filings(
            symbols=equity_symbols, start=start, end=now
        )
        _absorb(sec_records, "sec", list(sec.result.errors))

    persisted = store.save_to_disk() if hasattr(store, "save_to_disk") else 0
    return {
        "records": sum(by_source.values()),
        "by_source": by_source,
        "persisted": persisted,
        "errors": all_errors,
    }
