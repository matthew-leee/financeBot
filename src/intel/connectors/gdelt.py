"""GDELT geopolitical / supply-chain shock feed (SPEC-W3-06, FBOT-04(d)).

Turns GDELT DOC 2.0 articles into immutable :class:`IntelEvent` facts.  The
HTTP transport and sleeper are injected so tests never touch the network;
``seendate`` becomes available only after ``GDELT_INGESTION_LAG``, and feed
failures degrade into ``errors`` (I3) instead of an exception storm.  Macro
shocks carry no guessed entities: gate 1 owns entity attribution.
"""

from __future__ import annotations

import hashlib
import json
import math
import numbers
import re
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlparse

from ..models import (
    IntelEvent, IntelValidationError, compute_content_hash,
    compute_event_id, ensure_utc,
)
from ..ontology import ONTOLOGY_VERSION

GDELT_CONNECTOR_VERSION = "1.0.0"

#: The 4-gate filter (SPEC-W3-09) re-stamps events before they are actionable.
PENDING_FILTER_VERSION = "4g-pending"

#: GDELT's 15-minute update cadence plus a 5-minute safety margin.
GDELT_INGESTION_LAG = timedelta(minutes=20)

#: GDELT asks callers to issue at most one request every five seconds (I4).
GDELT_MIN_REQUEST_INTERVAL_SECONDS = 5.0

GDELT_DOC_API_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
GDELT_CONTEXT_API_URL = "https://api.gdeltproject.org/api/v2/context/context"

#: Retail clickbait domains permanently banned even on GDELT Context 2.0 live hits.
_BANNED_GDELT_DOMAINS: frozenset[str] = frozenset({
    "fool.com", "seekingalpha.com", "zacks.com",
    "marketbeat.com", "insidermonkey.com", "investopedia.com",
})

#: Tier 1/2 domains from SPEC-W3-09; gate 2 still re-checks the source tier.
TRUSTED_GDELT_DOMAINS: frozenset[str] = frozenset({
    "reuters.com", "apnews.com", "ft.com", "wsj.com", "bloomberg.com",
    "economist.com", "federalreserve.gov", "bls.gov", "sec.gov",
    "fred.stlouisfed.org", "gdeltproject.org",
})

SHOCK_TAXONOMY = {
    "conflict": ("WAR", "ARMEDCONFLICT", "TERROR", "MILITARY"),
    "sanctions": ("SANCTION", "EMBARGO", "EXPORT_CONTROL"),
    "supply_chain": ("BLOCKADE", "PORT", "SHIPPING", "STRIKE", "LOGISTICS"),
    "energy": ("OIL", "GAS", "PIPELINE", "OPEC"),
}

#: Regex bodies add safe plural/inflection forms.  The alphanumeric
#: lookarounds below still reject WARN, HARDWARE, REPORT, SUPPORT, PASSPORT and
#: GASP, so recall grows without substring false positives.
_TERM_BODIES: dict[str, str] = {
    "WAR": r"WARS?",
    "ARMEDCONFLICT": r"ARMED[\s_-]?CONFLICTS?",
    "TERROR": r"TERROR(?:ISM|IST|ISTS)?",
    "MILITARY": r"MILITARY",
    "SANCTION": r"SANCTION(?:S|ED|ING)?",
    "EMBARGO": r"EMBARGO(?:ES|ED)?",
    "EXPORT_CONTROL": r"EXPORT[\s_-]?CONTROLS?",
    "BLOCKADE": r"BLOCKADE(?:S|D)?",
    "PORT": r"PORTS?",
    "SHIPPING": r"SHIPPING",
    "STRIKE": r"STRIKES?",
    "LOGISTICS": r"LOGISTICS",
    "OIL": r"OILS?",
    "GAS": r"GAS",
    "PIPELINE": r"PIPELINES?",
    "OPEC": r"OPEC",
}

_UTC = timezone.utc
_DOC_SEENDATE = re.compile(r"\d{8}T\d{6}Z")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class GdeltFetchResult:
    """One fetch attempt: successfully parsed events plus non-fatal errors."""

    events: tuple[IntelEvent, ...] = ()
    errors: tuple[str, ...] = ()


def _term_pattern(term: str) -> re.Pattern[str]:
    """Token-aware, case-insensitive regex with interchangeable separators."""
    body = _TERM_BODIES.get(term)
    if body is None:
        body = r"[\s_-]+".join(re.escape(word) for word in term.split("_"))
    # Alphanumeric lookarounds keep PORT out of report/support/passport.
    return re.compile(rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])", re.I)


_SHOCK_PATTERNS = tuple(
    (category, tuple(_term_pattern(term) for term in terms))
    for category, terms in SHOCK_TAXONOMY.items()
)


def classify_shock(text: str) -> tuple[str, ...]:
    """Sorted, unique taxonomy categories mentioned in ``text``."""
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    return tuple(sorted(
        c for c, patterns in _SHOCK_PATTERNS
        if any(pattern.search(text) for pattern in patterns)
    ))


def _normalize_title(value: str) -> str:
    return " ".join(_NON_ALNUM.sub(" ", value.casefold()).split())


def _normalize_domain(value: str) -> str:
    return value.strip().lower().rstrip(".").removeprefix("www.")


def _parse_url(value: Any) -> tuple[str, str] | None:
    """Return ``(raw_url, normalized_host)`` for a valid http(s) URL."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        parsed = urlparse(raw)
        host = parsed.hostname
        _port = parsed.port  # reject malformed/out-of-range ports
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not host:
        return None
    return raw, _normalize_domain(host)


def _normalize_url(url: str) -> str:
    """Canonical dedupe key: lower scheme/host, no fragment/trailing slash."""
    parsed = urlparse(url)
    host = _normalize_domain(parsed.hostname or "")
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    path = parsed.path.rstrip("/") or "/"
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.scheme.lower()}://{netloc}{path}{query}"


def _domain_allowed(domain: str, allowed: frozenset[str]) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in allowed)


def _is_english(article: Mapping[str, Any]) -> bool:
    """Fail closed: the article must explicitly declare English."""
    language = article.get("language")
    return isinstance(language, str) and language.strip().casefold() in {
        "en", "eng", "english",
    }


def _parse_seendate(value: Any) -> datetime:
    """Parse GDELT ``YYYYMMDDTHHMMSSZ`` or ISO-8601 into aware UTC."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("seendate is missing or not a string")
    raw = value.strip()
    if _DOC_SEENDATE.fullmatch(raw):
        return datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=_UTC)
    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    parsed = datetime.fromisoformat(iso)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("ISO-8601 seendate must carry a timezone")
    return parsed.astimezone(_UTC)


def _revision_id(natural_key: str) -> str:
    material = f"gdelt|{GDELT_CONNECTOR_VERSION}|{natural_key}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _build_context_url(query: str, *, max_records: int) -> str:
    """Build a real-time GDELT Context 2.0 query URL (minutes-fresh, not 15m CSV)."""
    clean_q = " ".join(query.strip().split())
    if re.search(r"\bOR\b", clean_q, re.IGNORECASE) and not (
        clean_q.startswith("(") and clean_q.endswith(")")
    ):
        clean_q = f"({clean_q})"
    params = {
        "query": clean_q,
        "format": "json",
        "maxrecords": str(max_records),
    }
    return f"{GDELT_CONTEXT_API_URL}?{urlencode(params)}"


def _default_http_get(url: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "financeBot/1.0 (read-only research/intel)"},
    )
    with urllib.request.urlopen(req, timeout=30) as response:  # noqa: S310
        return response.read()


def _coerce_payload(raw: Any) -> Any:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    return json.loads(raw) if isinstance(raw, str) else raw


def _build_url(query: str, *, start: datetime, end: datetime,
               max_records: int, allowed_domains: frozenset[str]) -> str:
    clauses = [f"({query.strip()})", "sourcelang:english"]
    if allowed_domains:
        domains = " OR ".join(f"domain:{d}" for d in sorted(allowed_domains))
        clauses.append(f"({domains})")
    params = {
        "query": " ".join(clauses), "mode": "artlist", "format": "json",
        "maxrecords": str(max_records), "sort": "datedesc",
        "startdatetime": start.strftime("%Y%m%d%H%M%S"),
        "enddatetime": end.strftime("%Y%m%d%H%M%S"),
    }
    return f"{GDELT_DOC_API_URL}?{urlencode(params)}"


def _normalize_allowed(allowed: frozenset[str] | None) -> frozenset[str]:
    if allowed is None:
        return TRUSTED_GDELT_DOMAINS
    if isinstance(allowed, (str, bytes)):
        raise TypeError("allowed_domains must be an iterable of strings")
    normalized = set()
    for domain in allowed:
        if not isinstance(domain, str) or not domain.strip():
            raise TypeError("allowed_domains must contain non-empty domains")
        normalized.add(_normalize_domain(domain))
    return frozenset(normalized)


def fetch_events(
    *,
    query: str,
    start: datetime,
    end: datetime,
    max_records: int = 250,
    http_get: Callable[[str], Any] | None = None,
    sleeper: Callable[[float], None] | None = None,
    delay: float = GDELT_MIN_REQUEST_INTERVAL_SECONDS,
    retrieved_at: datetime | None = None,
    allowed_domains: frozenset[str] | None = None,
    use_context_fallback: bool | None = None,
) -> GdeltFetchResult:
    """Fetch GDELT articles as macro PIT events; never raises feed errors.

    Tries GDELT DOC 2.0 first. On live calls (``http_get is None`` or explicit
    ``use_context_fallback=True``), if DOC 2.0 returns HTTP 429 (common on
    cloud VPS subnets), falls back to GDELT's official real-time Context 2.0
    API (``/api/v2/context/context``) — still real-time GDELT articles
    published minutes ago, never the 15-minute bulk CSV.
    """
    if not isinstance(query, str) or not query.strip():
        raise IntelValidationError("query must be a non-empty string")
    start_utc = ensure_utc(start, "start")
    end_utc = ensure_utc(end, "end")
    if start_utc > end_utc:
        raise IntelValidationError("start must be on or before end")
    if (isinstance(max_records, bool) or not isinstance(max_records, int)
            or max_records <= 0):
        raise IntelValidationError("max_records must be a positive integer")

    fetched_at = (datetime.now(_UTC) if retrieved_at is None
                  else ensure_utc(retrieved_at, "retrieved_at"))
    domains = _normalize_allowed(allowed_domains)
    sleep_fn = time.sleep if sleeper is None else sleeper
    get_fn = _default_http_get if http_get is None else http_get
    allow_context_fallback = (
        (http_get is None) if use_context_fallback is None else bool(use_context_fallback)
    )

    # I4: never go faster than GDELT's requested five-second interval.
    try:
        requested_delay = float(delay)
    except (TypeError, ValueError, OverflowError):
        requested_delay = GDELT_MIN_REQUEST_INTERVAL_SECONDS
    if not math.isfinite(requested_delay):
        requested_delay = GDELT_MIN_REQUEST_INTERVAL_SECONDS
    effective_delay = max(requested_delay, GDELT_MIN_REQUEST_INTERVAL_SECONDS)
    sleep_fn(effective_delay)

    url = _build_url(
        query, start=start_utc, end=end_utc, max_records=max_records,
        allowed_domains=domains,
    )
    used_endpoint = "doc_v2"
    payload: Any = None
    doc_error: str | None = None
    try:
        payload = _coerce_payload(get_fn(url))
    except Exception as exc:  # noqa: BLE001 - transport/JSON must not escape
        doc_error = f"gdelt fetch failed: {exc}"

    if doc_error is not None:
        if not allow_context_fallback:
            return GdeltFetchResult(errors=(doc_error,))
        # Real-time GDELT Context 2.0 fallback (polite spacing first)
        sleep_fn(effective_delay)
        ctx_url = _build_context_url(query, max_records=max_records)
        try:
            payload = _coerce_payload(get_fn(ctx_url))
            used_endpoint = "context_v2"
        except Exception as ctx_exc:  # noqa: BLE001
            return GdeltFetchResult(
                errors=(doc_error, f"gdelt context_v2 fallback failed: {ctx_exc}")
            )

    if not isinstance(payload, Mapping):
        return GdeltFetchResult(errors=("gdelt response is not a JSON object",))
    if "articles" not in payload:
        return GdeltFetchResult(errors=("gdelt response is missing 'articles'",))
    articles = payload.get("articles")
    if not isinstance(articles, list):
        return GdeltFetchResult(errors=("gdelt response 'articles' is not a list",))

    events: list[IntelEvent] = []
    errors: list[str] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()

    for index, article in enumerate(articles):
        if not isinstance(article, Mapping):
            errors.append(f"gdelt article {index} is not a JSON object")
            continue
        if not _is_english(article):
            continue

        parsed_url = _parse_url(article.get("url"))
        if parsed_url is None:
            errors.append(f"gdelt article {index} has an invalid url")
            continue
        article_url, host = parsed_url

        claimed = article.get("domain")
        if claimed is not None:
            if not isinstance(claimed, str) or not claimed.strip():
                continue
            claimed_domain = _normalize_domain(claimed)
            if claimed_domain != host and not host.endswith("." + claimed_domain):
                continue

        if used_endpoint == "doc_v2":
            if not _domain_allowed(host, domains):
                continue
            event_url: str | None = article_url
        else:
            # Context 2.0 real-time hits: still strictly ban Tier-3 clickbait.
            if _domain_allowed(host, _BANNED_GDELT_DOMAINS):
                continue
            event_url = article_url if _domain_allowed(host, domains) else None

        title_value = article.get("title")
        title = title_value.strip() if isinstance(title_value, str) else ""
        body_parts = []
        for body_key in ("body", "sentence", "context"):
            val = article.get(body_key)
            if isinstance(val, str) and val.strip():
                body_parts.append(val.strip())
        body = " ".join(body_parts)[:1000]

        try:
            event_time = _parse_seendate(article.get("seendate"))
            available_at = event_time + GDELT_INGESTION_LAG
        except (TypeError, ValueError, OverflowError) as exc:
            errors.append(f"gdelt article {index} bad seendate: {exc}")
            continue

        if used_endpoint == "context_v2" and (event_time < start_utc or event_time > end_utc):
            continue

        normalized_title = _normalize_title(title)
        title_hash = hashlib.sha256(
            normalized_title.encode("utf-8")).hexdigest()
        normalized_url = _normalize_url(article_url)
        if normalized_url in seen_urls:
            continue
        if normalized_title and title_hash in seen_titles:
            continue

        natural_key = f"{article_url}#{title_hash}"
        categories = classify_shock(f"{title} {body}")
        raw = {
            "macro": True, "natural_key": natural_key,
            "shock_categories": list(categories),
            "taxonomy": list(categories) if categories else ["macro"],
            "domain": host, "url": article_url, "article_url": article_url,
            "gdelt_endpoint": used_endpoint,
        }
        try:
            event = IntelEvent(
                event_id=compute_event_id("gdelt", natural_key, available_at),
                source="gdelt", source_version=GDELT_CONNECTOR_VERSION,
                event_time=event_time, available_at=available_at,
                retrieved_at=fetched_at, entity_ids=(),
                title=title, body=body, url=event_url,
                content_hash=compute_content_hash(raw),
                revision_id=_revision_id(natural_key), raw=raw,
                ontology_version=ONTOLOGY_VERSION,
                filter_version=PENDING_FILTER_VERSION,
            )
        except (TypeError, ValueError, OverflowError) as exc:
            errors.append(f"gdelt article {index} invalid: {exc}")
            continue

        seen_urls.add(normalized_url)
        if normalized_title:
            seen_titles.add(title_hash)
        events.append(event)

    return GdeltFetchResult(tuple(events), tuple(errors))


def shock_intensity(
    events: Sequence[IntelEvent],
    *,
    as_of: datetime,
    window_hours: int = 24,
) -> dict[str, float]:
    """Absolute counts in the strict ``(as_of - window_hours, as_of]`` window.

    ``available_at <= as_of`` gates every event (no look-ahead) and this
    function never calls ``datetime.now()`` (I2).
    """
    as_of_utc = ensure_utc(as_of, "as_of")
    if (isinstance(window_hours, bool)
            or not isinstance(window_hours, numbers.Real)):
        raise ValueError("window_hours must be a positive finite number")
    try:
        valid_window = math.isfinite(window_hours) and window_hours > 0
    except (OverflowError, TypeError):
        valid_window = False
    if not valid_window:
        raise ValueError("window_hours must be a positive finite number")
    try:
        window_start = as_of_utc - timedelta(hours=window_hours)
    except OverflowError as exc:
        raise ValueError("window_hours is out of range") from exc

    counts = {category: 0.0 for category in SHOCK_TAXONOMY}

    for event in events:
        if event.available_at > as_of_utc:
            continue
        if not window_start < event.event_time <= as_of_utc:
            continue
        categories = event.raw.get("shock_categories")
        if categories is None:
            categories = classify_shock(f"{event.title} {event.body}")
        elif isinstance(categories, str):
            categories = (categories,)
        for category in categories:
            if isinstance(category, str) and category in counts:
                counts[category] += 1.0
    return counts


__all__ = [
    "GDELT_CONNECTOR_VERSION", "GDELT_DOC_API_URL", "GDELT_INGESTION_LAG",
    "GDELT_MIN_REQUEST_INTERVAL_SECONDS", "PENDING_FILTER_VERSION",
    "SHOCK_TAXONOMY", "TRUSTED_GDELT_DOMAINS", "GdeltFetchResult",
    "classify_shock", "fetch_events", "shock_intensity",
]
