"""SEC EDGAR: item-coded 8-K events + Form 4 insider purchase clusters.

SPEC-W3-03 (FBOT-04(b)).  8-K: only material items become events
(``9.01`` alone never does, I6); ``event_time == available_at`` is the
``acceptanceDateTime`` or ``filingDate`` + 1-day conservative lag (never
earlier than macro's 0.75d lag).  Form 4: XML is captured verbatim; only
open-market ``P`` purchases (non-derivative, non-10b5-1, known positive
price) cluster -- sales/grants/derivatives/10b5-1/price-less rows are
excluded and reported, never priced as 0 (I2).  External JSON/XML is
validated at this boundary; malformed payloads/HTTP failures land in
``result.errors`` and never raise (I5, D-030).  Reuses macro's SEC
acceptance parsing, User-Agent and submissions URL, ``config`` rate-limit
delay, and the intel models/ontology versions.
"""
from __future__ import annotations

import json
import math
import re
import time
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

try:
    import config
except Exception:  # pragma: no cover
    config = None  # type: ignore[assignment]

from src.intel.models import IntelEvent, compute_content_hash, compute_event_id, ensure_utc
from src.intel.ontology import DEFAULT_ONTOLOGY, ONTOLOGY_VERSION
from src.macro import SecEdgarConnector, _default_http_get

SEC_CONNECTOR_VERSION = "1.0.0"
PENDING_FILTER_VERSION = "4g-pending"
FALLBACK_LAG_DAYS = 1.0

MATERIAL_8K_ITEMS = {
    "1.01": "material_definitive_agreement",
    "1.02": "termination_of_material_agreement",
    "1.03": "bankruptcy_or_receivership",
    "2.01": "completion_of_acquisition_or_disposition",
    "2.02": "results_of_operations",
    "2.03": "creation_of_direct_financial_obligation",
    "2.05": "costs_associated_with_exit_or_disposal",
    "2.06": "material_impairments",
    "3.01": "notice_of_delisting",
    "4.01": "change_in_certifying_accountant",
    "4.02": "non_reliance_on_prior_financials",
    "5.01": "change_in_control",
    "5.02": "departure_or_appointment_of_officers",
    "7.01": "regulation_fd_disclosure",
    "8.01": "other_material_event",
}
POISON_PILL_ITEMS = {"9.01"}


@dataclass(frozen=True)
class InsiderPurchase:
    issuer_cik: str
    insider_name: str
    insider_cik: str | None
    transaction_code: str
    transaction_date: date
    shares: float
    price_per_share: float | None
    aggregate_usd: float
    is_10b5_1_plan: bool
    is_derivative: bool
    accession: str
    acceptance_time: datetime


@dataclass(frozen=True)
class InsiderCluster:
    issuer_cik: str
    entity_id: str | None
    insiders: tuple[str, ...]
    distinct_insiders: int
    aggregate_usd: float
    cluster_score: float
    event_time: datetime
    available_at: datetime
    accessions: tuple[str, ...]
    revision_id: str


@dataclass(frozen=True)
class SecFetchResult:
    events: tuple[IntelEvent, ...] = ()
    purchases: tuple[InsiderPurchase, ...] = ()
    clusters: tuple[InsiderCluster, ...] = ()
    errors: tuple[str, ...] = ()


def _delay() -> float:
    return float(getattr(config, "API_CALL_DELAY_SECONDS", 1.0))


def _connector() -> SecEdgarConnector:
    return SecEdgarConnector(http_get=lambda **_k: b"", sleeper=lambda _s: None)


def _acceptance(raw: Any) -> datetime | None:
    return _connector()._parse_acceptance_datetime(raw)


def _cik(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value).zfill(10) if value > 0 else None
    text = str(value).strip()
    return text.zfill(10) if text.isdigit() and int(text) > 0 else None


def _get(mapping: Mapping[str, Any], *names: str) -> Any:
    return next((mapping[n] for n in names if n in mapping and mapping[n] is not None), None)


def _items(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple)):
        return tuple(str(i).strip() for i in raw if str(i).strip())
    return tuple(p.strip() for p in str(raw).split(",") if p.strip())


def _material(items: Sequence[str]) -> bool:
    return any(i in MATERIAL_8K_ITEMS and i not in POISON_PILL_ITEMS for i in items)


def _filing_date(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        base = raw.date()
    elif isinstance(raw, date):
        base = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            base = date.fromisoformat(raw.strip()[:10])
        except ValueError:
            return None
    else:
        return None
    return datetime(base.year, base.month, base.day, tzinfo=timezone.utc)


def _entity_by_cik(cik: str | None) -> str | None:
    if not cik:
        return None
    try:
        found = DEFAULT_ONTOLOGY.entities_by_cik(cik)
    except Exception:
        return None
    return found[0].entity_id if len(found) == 1 else None


def _entity_by_ticker(ticker: str | None) -> str | None:
    if not ticker or not str(ticker).strip():
        return None
    try:
        return DEFAULT_ONTOLOGY.resolve_exact(str(ticker).strip()).entity_id
    except Exception:
        return None


def _resolve_entity(entity_id, cik, ticker, mapping, errors, context) -> str | None:
    if entity_id is not None:
        if isinstance(entity_id, str) and entity_id.strip():
            return entity_id.strip()
        errors.append(f"{context}: entity_id must be a non-empty string")
        return None
    if mapping:
        for key in (cik, ticker):
            if key and key in mapping and str(mapping[key]).strip():
                return str(mapping[key]).strip()
    return (
        _entity_by_ticker(ticker)
        or _entity_by_cik(cik)
        or (f"equity:CIK:{cik}" if cik else None)
        or _fail(errors, context)
    )


def _fail(errors, context) -> None:
    errors.append(f"{context}: cannot resolve entity (no entity_id/CIK/ticker)")
    return None


def _utc(value, name) -> datetime | None:
    try:
        return ensure_utc(value, name)
    except Exception:
        return None


# ---------------------------------------------------------------- 8-K parsing


def _filings(payload: Any, errors: list[str]) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        out = []
        for i, entry in enumerate(payload):
            if isinstance(entry, Mapping):
                out.append(dict(entry))
            else:
                errors.append(f"8-K entry {i} is not a mapping; skipped")
        return out
    if not isinstance(payload, Mapping):
        errors.append(f"8-K payload must be a mapping or list, got {type(payload).__name__}")
        return []
    data = dict(payload)
    filings = data.get("filings")
    recent = filings.get("recent") if isinstance(filings, Mapping) else data.get("recent")
    if isinstance(recent, Mapping) and "form" in recent:
        forms = recent.get("form")
        if not isinstance(forms, (list, tuple)):
            errors.append(f"8-K filings.recent.form must be a list, got {type(forms).__name__}; no filings parsed")
            return []
        out = []
        for pos, form in enumerate(forms):
            entry: dict[str, Any] = {"form": form}
            for key in ("filingDate", "accessionNumber", "acceptanceDateTime", "items", "primaryDocument"):
                array = recent.get(key)
                if isinstance(array, (list, tuple)) and pos < len(array):
                    entry[key] = array[pos]
            if "cik" in data:
                entry["cik"] = data["cik"]
            out.append(entry)
        return out
    if isinstance(recent, list):
        return [dict(e) for e in recent if isinstance(e, Mapping)]
    if any(k in data for k in ("accessionNumber", "form", "items")):
        return [data]
    errors.append("unrecognized 8-K payload shape")
    return []


def parse_8k_events(payload, *, issuer_cik=None, cik=None, ticker=None, entity_id=None,
                    cik_to_entity=None, retrieved_at=None, fallback_lag_days=FALLBACK_LAG_DAYS) -> SecFetchResult:
    """Parse submissions JSON / filing dict / list into material 8-K events."""
    errors: list[str] = []
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = bytes(payload).decode("utf-8")
        except Exception as exc:
            return SecFetchResult(errors=(f"8-K payload decode failure: {exc}",))
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception as exc:
            return SecFetchResult(errors=(f"8-K malformed JSON: {exc}",))
    explicit_cik = _cik(issuer_cik if issuer_cik is not None else cik)
    retrieved_fixed = _utc(retrieved_at, "retrieved_at") if retrieved_at else None
    if retrieved_at is not None and retrieved_fixed is None:
        errors.append("retrieved_at must be timezone-aware; using event time")
    events: list[IntelEvent] = []
    for filing in _filings(payload, errors):
        form = str(_get(filing, "form", "formType") or "").strip()
        if form not in ("8-K", "8-K/A"):
            continue
        accession = str(_get(filing, "accessionNumber", "accession_number", "accession") or "").strip()
        context = f"8-K accession={accession or '<missing>'}"
        if not accession:
            errors.append("8-K filing missing accession number; skipped")
            continue
        items = _items(_get(filing, "items", "item", "itemCodes"))
        if not _material(items):
            continue
        effective_cik = explicit_cik or _cik(_get(filing, "cik", "issuerCik", "issuer_cik", "CIK"))
        resolved = _resolve_entity(entity_id, effective_cik, str(_get(filing, "ticker", "symbol") or ticker or "") or None,
                                   cik_to_entity, errors, context)
        if resolved is None:
            continue
        acceptance_raw = _get(filing, "acceptanceDateTime", "acceptance_time")
        acceptance = None
        if acceptance_raw not in (None, ""):
            try:
                acceptance = _acceptance(acceptance_raw)
            except ValueError as exc:
                errors.append(f"{context}: malformed acceptanceDateTime ({exc})")
        if acceptance is not None:
            event_time = ensure_utc(acceptance, "event_time")
        else:
            filing_dt = _filing_date(_get(filing, "filingDate", "filing_date"))
            if filing_dt is None:
                errors.append(f"{context}: missing/invalid filingDate and no acceptance timestamp; skipped")
                continue
            event_time = filing_dt + timedelta(days=float(fallback_lag_days))
        raw = {"natural_key": accession, "accession": accession, "issuer_cik": effective_cik or "",
               "items": list(items), "form": "8-K", "entity_id": resolved}
        url = (f"https://www.sec.gov/Archives/edgar/data/{int(effective_cik)}/{accession.replace('-', '')}/"
               if effective_cik else None)
        try:
            events.append(IntelEvent(
                event_id=compute_event_id("sec_8k", accession, event_time), source="sec_8k",
                source_version=SEC_CONNECTOR_VERSION, event_time=event_time, available_at=event_time,
                retrieved_at=retrieved_fixed or event_time, entity_ids=(resolved,),
                title=f"8-K {accession}: {', '.join(items)}",
                body=f"SEC 8-K filing {accession} for CIK {effective_cik or 'unknown'} with items {', '.join(items)}.",
                url=url, content_hash=compute_content_hash(raw), revision_id=accession, raw=raw,
                ontology_version=ONTOLOGY_VERSION, filter_version=PENDING_FILTER_VERSION))
        except Exception as exc:  # never raise through (I5)
            errors.append(f"{context}: invalid event ({exc}); skipped")
    return SecFetchResult(events=tuple(events), errors=tuple(errors))


# ------------------------------------------------------------------ HTTP seams


def _http(http_get, url, headers):
    try:
        return http_get(url=url, headers=headers)
    except TypeError:
        pass
    try:
        return http_get(url, headers)
    except TypeError:
        return http_get(url)


def _decode(response, errors, context):
    if hasattr(response, "status_code") and isinstance(response.status_code, int) and response.status_code >= 400:
        errors.append(f"{context}: HTTP status {response.status_code}")
        return None
    if hasattr(response, "content"):
        return _decode(response.content, errors, context)
    if hasattr(response, "text"):
        return _decode(response.text, errors, context)
    return response


def _json_payload(response):
    if isinstance(response, (bytes, bytearray)):
        return json.loads(bytes(response).decode("utf-8"))
    if isinstance(response, str):
        return json.loads(response)
    return response


def _ticker_cik(payload, symbols) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if isinstance(payload, Mapping):
        wanted = {s.upper() for s in symbols}
        for entry in payload.values():
            if isinstance(entry, Mapping):
                tick, norm = str(entry.get("ticker", "")).strip().upper(), _cik(entry.get("cik_str", entry.get("cik")))
                if tick in wanted and norm:
                    mapping[tick] = norm
    return mapping


def fetch_8k_events(*, cik=None, ciks=None, ticker=None, tickers=None, symbols=None, urls=None,
                    entity_id=None, cik_to_entity=None, http_get=None, sleeper=None,
                    delay_seconds=None, retrieved_at=None, fallback_lag_days=FALLBACK_LAG_DAYS) -> SecFetchResult:
    """Fetch submissions JSON per issuer; emit material 8-K events (I4/I5)."""
    errors: list[str] = []
    transport, sleep_fn = http_get or _default_http_get, sleeper or time.sleep
    delay = _delay() if delay_seconds is None else float(delay_seconds)
    headers = {"User-Agent": _connector()._user_agent()}
    retrieved = _utc(retrieved_at, "retrieved_at") if retrieved_at else datetime.now(timezone.utc)
    if retrieved is None:
        return SecFetchResult(errors=("retrieved_at must be timezone-aware; fetch aborted",))
    calls = 0

    def fetch_one(url, context):
        nonlocal calls
        if calls > 0:
            try:
                sleep_fn(delay)
            except Exception:
                pass
        calls += 1
        try:
            return _decode(_http(transport, url, headers), errors, context)
        except Exception as exc:
            errors.append(f"{context}: {type(exc).__name__}: {exc}")
            return None

    jobs: list[tuple[str, str | None, str | None]] = []
    if urls:
        jobs = [(u, _cik(cik), ticker) for u in urls]
    elif ciks is not None or cik is not None:
        for item in (list(ciks) if ciks is not None else [cik]):
            norm = _cik(item)
            if norm is None:
                errors.append(f"invalid CIK {item!r}; skipped")
            else:
                jobs.append((SecEdgarConnector.SUBMISSIONS_URL.format(cik=int(norm)), norm, ticker))
    elif tickers is not None or symbols is not None or ticker is not None:
        symbol_list = list(tickers or symbols or [ticker])
        raw_map = fetch_one(SecEdgarConnector.TICKERS_URL, "SEC company_tickers fetch")
        try:
            mapping = _ticker_cik(_json_payload(raw_map), symbol_list) if raw_map is not None else {}
        except Exception as exc:
            errors.append(f"SEC company_tickers malformed JSON: {exc}")
            mapping = {}
        for symbol in symbol_list:
            norm = mapping.get(symbol.upper())
            if norm is None:
                errors.append(f"no CIK found for ticker {symbol!r}; skipped")
            else:
                jobs.append((SecEdgarConnector.SUBMISSIONS_URL.format(cik=int(norm)), norm, symbol))
    else:
        return SecFetchResult(errors=("fetch_8k_events requires cik/ciks/ticker(s)/symbols or urls",))
    events: list[IntelEvent] = []
    for url, job_cik, job_ticker in jobs:
        payload = fetch_one(url, f"SEC submissions fetch {url}")
        if payload is None:
            continue
        result = parse_8k_events(payload, issuer_cik=job_cik, ticker=job_ticker, entity_id=entity_id,
                                 cik_to_entity=cik_to_entity, retrieved_at=retrieved, fallback_lag_days=fallback_lag_days)
        events.extend(result.events)
        errors.extend(result.errors)
    return SecFetchResult(events=tuple(events), errors=tuple(errors))


# --------------------------------------------------------------- Form 4 parsing


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _first(root, name):
    return next((e for e in root.iter() if _local(e.tag).casefold() == name.casefold()), None)


def _text(element) -> str:
    # Real SEC Form 4 schema wraps text in a <value> child, e.g.
    # <transactionDate><value>2026-01-02</value></transactionDate> (F1);
    # fall back to direct element text when <value> is absent.
    if element is None:
        return ""
    for child in element:
        if _local(child.tag).casefold() == "value":
            return "" if child.text is None else child.text.strip()
    return "" if element.text is None else element.text.strip()


def _desc(root, name) -> str:
    return _text(_first(root, name))


def _float(raw: str) -> float | None:
    try:
        value = float(raw.strip().replace(",", ""))
    except (TypeError, ValueError):
        return None
    return value if raw.strip() and math.isfinite(value) else None


def _is_10b5_1(root) -> bool:
    return any(_local(e.tag).casefold() in {"aff10b5one", "is10b5one", "aff10b5_1"}
               and _text(e).casefold() in {"1", "true"} for e in root.iter())


class _DisallowedXmlError(ValueError):
    """Raised by expat handlers on DOCTYPE/ENTITY declarations (F6b)."""


def _reject_doctype_entities(xml_bytes: bytes) -> None:
    """F6b: expat-level DOCTYPE/ENTITY rejection for ALL encodings.

    The UTF-8 substring probe is bypassed by UTF-16 payloads; the expat
    handlers fire regardless of encoding/BOM, before any entity expansion.
    (Python 3.14's ET.XMLParser no longer exposes its expat parser, so the
    deny handlers are attached to a standalone expat parser pre-scan.)
    """

    def _deny(*_args):
        raise _DisallowedXmlError("DOCTYPE/ENTITY declarations are disallowed in Form 4 XML")

    expat_parser = expat.ParserCreate()
    expat_parser.StartDoctypeDeclHandler = _deny
    expat_parser.EntityDeclHandler = _deny
    expat_parser.UnparsedEntityDeclHandler = _deny
    expat_parser.ExternalEntityRefHandler = _deny
    expat_parser.Parse(xml_bytes, True)


def parse_form4_xml(xml, *, issuer_cik=None, accession=None, acceptance_time=None,
                    retrieved_at=None, entity_id=None) -> SecFetchResult:
    """Parse one Form 4 XML document into InsiderPurchase rows (all codes)."""
    errors: list[str] = []
    if isinstance(xml, str):
        xml_bytes = xml.encode("utf-8")
    elif isinstance(xml, (bytes, bytearray)):
        xml_bytes = bytes(xml)
    else:
        return SecFetchResult(errors=(f"Form 4 payload must be str/bytes, got {type(xml).__name__}",))
    probe = xml_bytes.decode("utf-8", errors="ignore").lower()
    if "<!doctype" in probe or "<!entity" in probe:  # fast path; F6b expat guard below is authoritative
        return SecFetchResult(errors=("Form 4 XML rejected: DOCTYPE/ENTITY declarations are not allowed",))
    try:
        _reject_doctype_entities(xml_bytes)
    except _DisallowedXmlError as exc:
        return SecFetchResult(errors=(f"Form 4 XML rejected: {exc}",))
    except Exception:
        pass  # malformed XML is reported by the ET parse below
    try:
        root = ET.fromstring(xml_bytes)
    except Exception as exc:
        return SecFetchResult(errors=(f"Form 4 malformed XML: {exc}",))
    issuer = _first(root, "issuer")
    effective_cik = _cik(issuer_cik) or (_cik(_desc(issuer, "issuerCik")) if issuer is not None else None)
    owner = _first(root, "reportingOwner")
    insider_name = _desc(owner, "rptOwnerName") if owner is not None else ""
    insider_cik = _cik(_desc(owner, "rptOwnerCik")) if owner is not None else None
    effective_accession = (accession or _desc(root, "accessionNumber") or _desc(root, "accession") or "").strip()
    acceptance_fixed = _utc(acceptance_time, "acceptance_time") if acceptance_time else None
    if acceptance_time is not None and acceptance_fixed is None:
        errors.append("acceptance_time must be timezone-aware")
    if acceptance_fixed is None and _desc(root, "acceptanceDateTime"):
        try:
            acceptance_fixed = _acceptance(_desc(root, "acceptanceDateTime"))
        except ValueError as exc:
            errors.append(f"Form 4 malformed acceptanceDateTime ({exc})")
    retrieved_fixed = _utc(retrieved_at, "retrieved_at") if retrieved_at else None
    # Real SEC schema: <aff10b5One> is a direct child of <ownershipDocument>
    # (F2); the transaction-level check stays as a secondary OR.
    doc_10b5_1 = _is_10b5_1(root)
    tables = [(t, d) for name, d in (("nonDerivativeTable", False), ("derivativeTable", True))
              if (t := _first(root, name)) is not None]
    if not tables:  # tolerate flat fixtures with bare transaction elements
        tables = [(e, _local(e.tag).casefold() == "derivativetransaction") for e in root.iter()
                  if _local(e.tag).casefold() in {"nonderivativetransaction", "derivativetransaction"}]
    purchases: list[InsiderPurchase] = []
    for table, is_derivative in tables:
        txns = [table] if _local(table.tag).casefold() in {"nonderivativetransaction", "derivativetransaction"} else \
            [e for e in table.iter() if _local(e.tag).casefold() in {"nonderivativetransaction", "derivativetransaction", "transaction"}]
        for txn in txns:
            context = f"Form 4 {effective_accession or '<no-accession>'}"
            if not effective_cik:
                errors.append(f"{context}: missing issuer CIK; skipped")
                continue
            try:
                txn_date = date.fromisoformat(_desc(txn, "transactionDate")[:10])
            except ValueError:
                errors.append(f"{context}: missing/invalid transactionDate; skipped")
                continue
            code = _desc(txn, "transactionCode").strip()
            if not code:
                errors.append(f"{context}: missing transactionCode; skipped")
                continue
            shares = _float(_desc(txn, "transactionShares"))
            if shares is None:
                errors.append(f"{context}: missing/invalid transactionShares; skipped")
                continue
            price_raw = _desc(txn, "transactionPricePerShare")
            price = _float(price_raw)
            if price_raw.strip() and price is None:
                errors.append(f"{context}: malformed transactionPricePerShare {price_raw.strip()!r}; treated as missing")
            # F3: never fall back to trade-date midnight -- Form 4 may be filed
            # up to 2 business days after the trade. Conservative +3d lag,
            # recorded; retrieved_at only if explicitly >= the conservative lag.
            conservative = datetime(txn_date.year, txn_date.month, txn_date.day, tzinfo=timezone.utc) + timedelta(days=3)
            if acceptance_fixed is not None:
                effective_acceptance = acceptance_fixed
            else:
                errors.append(f"{context}: missing acceptance_time; using conservative transaction_date+3d availability (Form 4 may be filed up to 2 business days after the trade)")
                effective_acceptance = max(retrieved_fixed, conservative) if (retrieved_fixed is not None and retrieved_fixed >= conservative) else conservative
            purchases.append(InsiderPurchase(
                issuer_cik=effective_cik, insider_name=insider_name, insider_cik=insider_cik,
                transaction_code=code, transaction_date=txn_date, shares=shares, price_per_share=price,
                aggregate_usd=shares * price if price is not None else 0.0,
                is_10b5_1_plan=doc_10b5_1 or _is_10b5_1(txn), is_derivative=is_derivative,
                accession=effective_accession, acceptance_time=ensure_utc(effective_acceptance, "acceptance_time")))
    return SecFetchResult(purchases=tuple(purchases), errors=tuple(errors))


def fetch_form4_purchases(*, cik=None, ciks=None, ticker=None, tickers=None, symbols=None,
                          urls=None, xml_urls=None, url=None, xml_url=None, accession=None,
                          acceptance_time=None, http_get=None, sleeper=None, delay_seconds=None,
                          retrieved_at=None) -> SecFetchResult:
    """Fetch Form 4 XML (direct URLs, or CIK submissions -> primaryDocument)."""
    errors: list[str] = []
    transport, sleep_fn = http_get or _default_http_get, sleeper or time.sleep
    delay = _delay() if delay_seconds is None else float(delay_seconds)
    headers = {"User-Agent": _connector()._user_agent()}
    retrieved = _utc(retrieved_at, "retrieved_at") if retrieved_at else None
    if retrieved_at is not None and retrieved is None:
        return SecFetchResult(errors=("retrieved_at must be timezone-aware; fetch aborted",))
    calls = 0

    def fetch_one(fetch_url, context):
        nonlocal calls
        if calls > 0:
            try:
                sleep_fn(delay)
            except Exception:
                pass
        calls += 1
        try:
            return _decode(_http(transport, fetch_url, headers), errors, context)
        except Exception as exc:
            errors.append(f"{context}: {type(exc).__name__}: {exc}")
            return None

    purchases: list[InsiderPurchase] = []
    direct = [str(u) for src in (urls, xml_urls) if src for u in src] + ([url] if url else []) + ([xml_url] if xml_url else [])
    if direct:
        for fetch_url in direct:
            payload = fetch_one(fetch_url, f"SEC Form 4 fetch {fetch_url}")
            if payload is not None:
                result = parse_form4_xml(payload, issuer_cik=cik, accession=accession,
                                         acceptance_time=acceptance_time, retrieved_at=retrieved)
                purchases.extend(result.purchases)
                errors.extend(result.errors)
        return SecFetchResult(purchases=tuple(purchases), errors=tuple(errors))
    if ciks is not None or cik is not None:
        cik_list = list(ciks) if ciks is not None else [cik]
    elif tickers is not None or symbols is not None or ticker is not None:
        symbol_list = list(tickers or symbols or [ticker])
        raw_map = fetch_one(SecEdgarConnector.TICKERS_URL, "SEC company_tickers fetch")
        try:
            mapping = _ticker_cik(_json_payload(raw_map), symbol_list) if raw_map is not None else {}
        except Exception as exc:
            errors.append(f"SEC company_tickers malformed JSON: {exc}")
            mapping = {}
        cik_list = []
        for symbol in symbol_list:
            if symbol.upper() in mapping:
                cik_list.append(mapping[symbol.upper()])
            else:
                errors.append(f"no CIK found for ticker {symbol!r}; skipped")
    else:
        return SecFetchResult(errors=("fetch_form4_purchases requires cik/ciks/ticker(s)/symbols or urls/xml_urls",))
    for item in cik_list:
        normalized = _cik(item)
        if normalized is None:
            errors.append(f"invalid CIK {item!r}; skipped")
            continue
        submissions = fetch_one(SecEdgarConnector.SUBMISSIONS_URL.format(cik=int(normalized)), f"SEC submissions CIK {normalized}")
        if submissions is None:
            continue
        try:
            submissions = _json_payload(submissions)
        except Exception as exc:
            errors.append(f"SEC submissions malformed JSON: {exc}")
            continue
        filing_errors: list[str] = []
        all_filings = _filings(submissions, filing_errors)
        errors.extend(filing_errors)
        for filing in all_filings:
            if str(_get(filing, "form") or "").strip() not in ("4", "4/A"):
                continue
            acc = str(_get(filing, "accessionNumber", "accession") or "").strip()
            if not acc:
                errors.append("Form 4 filing missing accession; skipped")
                continue
            acc_time = None
            raw_acc = _get(filing, "acceptanceDateTime")
            if raw_acc not in (None, ""):
                try:
                    acc_time = _acceptance(raw_acc)
                except ValueError as exc:
                    errors.append(f"Form 4 {acc}: malformed acceptanceDateTime ({exc})")
            primary = _get(filing, "primaryDocument")
            if not (isinstance(primary, str) and primary.strip().endswith(".xml")):
                errors.append(f"Form 4 {acc}: no XML primary document; skipped")
                continue
            xml_url_fetch = f"https://www.sec.gov/Archives/edgar/data/{int(normalized)}/{acc.replace('-', '')}/{primary.strip()}"
            payload = fetch_one(xml_url_fetch, f"SEC Form 4 fetch {xml_url_fetch}")
            if payload is None:
                continue
            result = parse_form4_xml(payload, issuer_cik=normalized, accession=acc,
                                     acceptance_time=acc_time, retrieved_at=retrieved)
            purchases.extend(result.purchases)
            errors.extend(result.errors)
    return SecFetchResult(purchases=tuple(purchases), errors=tuple(errors))


# ------------------------------------------------------------------ Clustering


def _insider_key(purchase: InsiderPurchase) -> tuple[str, str]:
    cik = _cik(purchase.insider_cik) if purchase.insider_cik else None
    return ("cik", cik) if cik else ("name", " ".join(re.sub(r"[^a-z0-9]+", " ", purchase.insider_name.casefold()).split()))


def insider_purchase_clusters(purchases, *, window_days=14, min_distinct_insiders=2,
                              min_aggregate_usd=50_000.0, errors=None) -> tuple[InsiderCluster, ...]:
    """Every qualifying rolling window per issuer; no early knowledge (I1/F5).

    Window ``[t - window_days, t]`` anchored at each purchase (exact
    boundary included, day 15 excluded) by UTC ``acceptance_time``.  A
    qualifying ``cluster(t)`` is emitted at its own purchase timestamp even
    when a later, larger cluster supersedes it.
    """
    window = timedelta(days=float(window_days))
    eligible: list[tuple[InsiderPurchase, datetime]] = []
    for purchase in purchases:
        if purchase.transaction_code != "P" or purchase.is_derivative or purchase.is_10b5_1_plan:
            continue
        price = purchase.price_per_share
        if price is None or isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(float(price)) or float(price) <= 0:
            if errors is not None:
                errors.append(f"Form 4 {purchase.accession} insider {purchase.insider_name!r}: missing/non-positive price_per_share {price!r}; excluded from cluster (price never fabricated)")
            continue
        if not isinstance(purchase.aggregate_usd, (int, float)) or isinstance(purchase.aggregate_usd, bool) or not math.isfinite(float(purchase.aggregate_usd)):
            if errors is not None:
                errors.append(f"Form 4 {purchase.accession}: non-finite aggregate_usd {purchase.aggregate_usd!r}; excluded from cluster")
            continue
        acceptance = _utc(purchase.acceptance_time, "acceptance_time")
        if acceptance is None:
            if errors is not None:
                errors.append(f"Form 4 {purchase.accession}: acceptance_time must be timezone-aware; excluded from cluster")
            continue
        if not str(purchase.issuer_cik).strip():
            if errors is not None:
                errors.append(f"Form 4 {purchase.accession}: missing issuer_cik; excluded from cluster")
            continue
        eligible.append((purchase, acceptance))
    by_issuer: dict[str, list] = {}
    for purchase, acceptance in eligible:
        by_issuer.setdefault(str(purchase.issuer_cik).strip(), []).append((purchase, acceptance))
    clusters: list[InsiderCluster] = []
    for issuer_cik in sorted(by_issuer):
        ordered = sorted(by_issuer[issuer_cik], key=lambda pair: (pair[1], pair[0].accession, _insider_key(pair[0])))
        candidates, seen = [], set()
        for anchor_index, (_, anchor_time) in enumerate(ordered):
            members_idx = [i for i, pair in enumerate(ordered[: anchor_index + 1]) if pair[1] >= anchor_time - window]
            member_set = frozenset(members_idx)
            if member_set in seen:
                continue
            seen.add(member_set)
            members = [ordered[i] for i in members_idx]
            distinct = {_insider_key(p) for p, _ in members}
            total = sum(float(p.aggregate_usd) for p, _ in members)
            if len(distinct) >= min_distinct_insiders and total >= min_aggregate_usd:
                candidates.append((member_set, members))
        # F5: emit every qualifying cluster(t) in anchor order; an earlier
        # cluster(t) still stands when a later purchase extends it.
        for _member_set, members in candidates:
            distinct = {_insider_key(p) for p, _ in members}
            total = sum(float(p.aggregate_usd) for p, _ in members)
            available = max(acc for _, acc in members)
            reps: dict[tuple[str, str], str] = {}
            for purchase, _ in members:
                reps.setdefault(_insider_key(purchase), purchase.insider_name.strip())
            accessions = tuple(sorted({p.accession for p, _ in members if p.accession}))
            clusters.append(InsiderCluster(
                issuer_cik=issuer_cik, entity_id=_entity_by_cik(issuer_cik),
                insiders=tuple(sorted(reps.values())), distinct_insiders=len(distinct),
                aggregate_usd=total, cluster_score=math.log1p(total) * len(distinct),
                event_time=available, available_at=available, accessions=accessions,
                revision_id=f"{issuer_cik}:{'|'.join(accessions)}" if accessions else f"{issuer_cik}:{available.isoformat()}"))
    clusters.sort(key=lambda c: (c.available_at, c.issuer_cik, c.revision_id))
    return tuple(clusters)


def clusters_to_events(clusters, *, retrieved_at=None, entity_id=None, cik_to_entity=None) -> tuple[IntelEvent, ...]:
    """One ``sec_form4`` IntelEvent per cluster (store-ready, idempotent)."""
    events: list[IntelEvent] = []
    retrieved_fixed = _utc(retrieved_at, "retrieved_at") if retrieved_at else None
    for cluster in clusters:
        event_time, available = _utc(cluster.event_time, "event_time"), _utc(cluster.available_at, "available_at")
        if event_time is None or available is None:
            continue
        available = max(available, event_time)
        resolved = entity_id or cluster.entity_id
        if resolved is None:
            errs: list[str] = []
            resolved = _resolve_entity(None, _cik(cluster.issuer_cik), None, cik_to_entity, errs, f"cluster {cluster.revision_id}")
        if not resolved:
            continue
        raw = {"natural_key": cluster.revision_id, "issuer_cik": cluster.issuer_cik, "entity_id": resolved,
               "insiders": list(cluster.insiders), "distinct_insiders": cluster.distinct_insiders,
               "aggregate_usd": cluster.aggregate_usd, "cluster_score": cluster.cluster_score,
               "accessions": list(cluster.accessions), "field": "insider_purchase", "form": "4"}
        try:
            events.append(IntelEvent(
                event_id=compute_event_id("sec_form4", cluster.revision_id, available), source="sec_form4",
                source_version=SEC_CONNECTOR_VERSION, event_time=event_time, available_at=available,
                retrieved_at=retrieved_fixed or available, entity_ids=(resolved,),
                title=f"Form 4 insider purchase cluster {cluster.issuer_cik}",
                body=f"{cluster.distinct_insiders} distinct insiders bought ${cluster.aggregate_usd:,.2f} (score {cluster.cluster_score:.6f}).",
                url=None, content_hash=compute_content_hash(raw), revision_id=cluster.revision_id, raw=raw,
                ontology_version=ONTOLOGY_VERSION, filter_version=PENDING_FILTER_VERSION))
        except Exception:
            continue
    return tuple(events)


__all__ = ["FALLBACK_LAG_DAYS", "MATERIAL_8K_ITEMS", "PENDING_FILTER_VERSION", "POISON_PILL_ITEMS",
           "SEC_CONNECTOR_VERSION", "InsiderCluster", "InsiderPurchase", "SecFetchResult",
           "clusters_to_events", "fetch_8k_events", "fetch_form4_purchases",
           "insider_purchase_clusters", "parse_8k_events", "parse_form4_xml"]
