"""Deterministic, versioned 4-Gate filter (SPEC-W3-09, FBOT-04(f), RD-01).

Gates run in fixed order 1 -> 2 -> 3 -> 4 and short-circuit on the
first failure.  Every attempted gate is recorded on the verdict.
The module is pure and deterministic: decision time comes from the
caller-supplied ``as_of`` only, and no network or model call is made.
External payloads are validated strictly at load boundaries; in-process
callers are trusted (D-029 / D-030).
"""
from __future__ import annotations

import config
import math
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from src.intel.models import (
    FILTER_VERSION_PREFIX,
    MACRO_SOURCES,
    VALID_INTEL_SOURCES,
    FilterVerdict,
    GateResult,
    IntelEvent,
    ensure_utc,
)
from src.intel.ontology import (
    DEFAULT_ONTOLOGY,
    AmbiguousEntity,
    NoCanonicalEntity,
    Ontology,
    OntologyError,
)

FILTER_VERSION = "4g-v1"
# Re-exported prefix for version checks; must match models.FILTER_VERSION_PREFIX.
FILTER_VERSION_PREFIX = "4g"

SOURCE_TIERS: dict[int, set[str]] = {
    1: {
        "sec.gov",
        "fred.stlouisfed.org",
        "federalreserve.gov",
        "bls.gov",
        "matteoiacoviello.com",
        "gdeltproject.org",
        "polymarket.com",
        "kalshi.com",
    },
    2: {
        "reuters.com",
        "apnews.com",
        "ft.com",
        "wsj.com",
        "bloomberg.com",
        "economist.com",
    },
    3: {
        "fool.com",
        "seekingalpha.com",
        "zacks.com",
        "benzinga.com",
        "marketbeat.com",
        "insidermonkey.com",
        "investopedia.com",
        "yahoo.com",
        "nasdaq.com",
    },
}

BANNED_TIER_3 = True

PRIMARY_SOURCE_DOMAINS: dict[str, str] = {
    "sec_8k": "sec.gov",
    "sec_form4": "sec.gov",
    "fred": "fred.stlouisfed.org",
    "gpr": "matteoiacoviello.com",
    "gdelt": "gdeltproject.org",
    "polymarket": "polymarket.com",
    "kalshi": "kalshi.com",
}

NOVELTY_MIN_THRESHOLD = 0.10

TIER_WEIGHTS: dict[int, float] = {1: 1.0, 2: 0.7, 3: 0.0}

HORIZON_WEIGHTS: dict[str, float] = {
    "INTRADAY": 0.5,
    "DAYS_1_5": 0.8,
    "WEEKS_1_4": 1.0,
    "MONTHS_1_12": 0.8,
    "STRUCTURAL": 0.6,
}

__all__ = [
    "BANNED_TIER_3",
    "FILTER_VERSION",
    "FILTER_VERSION_PREFIX",
    "HORIZON_WEIGHTS",
    "NOVELTY_MIN_THRESHOLD",
    "PRIMARY_SOURCE_DOMAINS",
    "SOURCE_TIERS",
    "TIER_WEIGHTS",
    "apply_filter",
    "filter_and_store_rejected",
]


def _is_macro(event: IntelEvent) -> bool:
    try:
        raw_macro = event.raw.get("macro")
    except AttributeError:
        return event.source in MACRO_SOURCES
    return event.source in MACRO_SOURCES or raw_macro is True


def _normalize_title(title: Any) -> str:
    if not isinstance(title, str):
        return ""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", title.casefold()).split())


def _word_present(word: str, text: str) -> bool:
    if not word:
        return False
    pattern = r"(?<![A-Za-z0-9])" + re.escape(word) + r"(?![A-Za-z0-9])"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _has_cik_evidence(entity: Any, event: IntelEvent, mention_text: str) -> bool:
    cik = getattr(entity, "cik", None)
    if cik is None:
        return False
    normalized = str(cik).strip()
    if not normalized:
        return False
    for key in ("cik", "issuer_cik", "entity_cik", "company_cik"):
        try:
            value = event.raw.get(key)
        except AttributeError:
            value = None
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, int):
            candidate = str(value).zfill(10)
        elif isinstance(value, str):
            candidate = value.strip()
        else:
            candidate = str(value).strip()
        if candidate == normalized:
            return True
    # A verbatim CIK string in the mention text is also CIK evidence.
    if _word_present(normalized, mention_text):
        return True
    return False


def _precision_for_entity(entity: Any, mention_text: str, event: IntelEvent) -> float:
    ticker = getattr(entity, "ticker", None)
    legal_name = getattr(entity, "legal_name", "") or ""
    alpaca_name = getattr(entity, "alpaca_asset_name", None)
    aliases = getattr(entity, "aliases", ()) or ()
    has_ticker = bool(ticker) and _word_present(str(ticker), mention_text)
    has_legal = bool(legal_name) and _word_present(str(legal_name), mention_text)
    if alpaca_name and _word_present(str(alpaca_name), mention_text):
        has_legal = True
    has_alias = any(_word_present(str(a), mention_text) for a in aliases)
    has_cik = _has_cik_evidence(entity, event, mention_text)
    if has_ticker and has_legal:
        return 1.0
    if has_alias and has_cik:
        return 0.9
    return 0.7


def _compute_entity_precision(
    event: IntelEvent,
    ont: Ontology,
    mention_text: str | None,
    *,
    is_macro: bool,
) -> float:
    """Deterministic entity precision.

    - ``1.0`` exact ticker+name match: the mention evidences both the
      entity ticker and its legal (or Alpaca) name; a verified macro
      event without ambiguity; or a canonical entity-id-only event
      (primary filing match: caller supplied canonical ids verified
      against the ontology, with no headline to disambiguate).
    - ``0.9`` alias+CIK match: the mention evidences an alias and the
      payload carries the entity CIK (raw CIK keys or CIK in text).
    - ``0.7`` alias-only match: the weakest verified surface
      (alias-only, ticker-only, legal-only without the 1.0
      ticker+name pair, or any other resolved surface).  Verified
      events never score below 0.7; multi-entity events take the
      minimum per-entity precision (weakest link).
    """
    claimed = tuple(event.entity_ids or ())
    if is_macro and not claimed:
        return 1.0
    if mention_text is None:
        return 1.0
    if not claimed:
        return 1.0
    precisions: list[float] = []
    for eid in claimed:
        entity = ont.entity(eid)
        precisions.append(_precision_for_entity(entity, mention_text, event))
    return min(precisions) if precisions else 1.0


def _tier_for_host(host: str) -> tuple[int, str] | None:
    best: tuple[int, str] | None = None
    for tier in (1, 2, 3):
        for domain in SOURCE_TIERS[tier]:
            if host == domain or host.endswith("." + domain):
                if best is None or len(domain) > len(best[1]):
                    best = (tier, domain)
    return best


def _host_from_url(url: Any) -> str | None:
    if not isinstance(url, str) or not url:
        return None
    # Fail closed on any whitespace or control character anywhere in the
    # URL, including leading/trailing ASCII or Unicode whitespace (e.g.
    # NBSP U+00A0): never silently strip it, since browsers/WHATWG may
    # route a stripped URL to a different host.
    for ch in url:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F:
            return None
    # WHATWG URL parsing treats a backslash as a slash, so e.g.
    # ``https://seekingalpha.com\@sec.gov/`` routes to seekingalpha.com in
    # a browser, while ``urlparse().hostname`` would report ``sec.gov``.
    # Reject fail-closed instead of trusting Python's parse.
    if "\\" in url:
        return None
    try:
        parsed = urlparse(url)
    except (ValueError, TypeError, AttributeError):
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    # Reject any userinfo in the authority component (``https://user@host/``,
    # ``https://user:pass@host/``): the string before ``@`` is not the host.
    try:
        if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
            return None
    except (ValueError, TypeError, AttributeError):
        return None
    try:
        host = parsed.hostname
        _ = parsed.port
    except (ValueError, TypeError):
        return None
    if not host:
        return None
    host = host.lower().rstrip(".")
    if not host or ".." in host or host.startswith("."):
        return None
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        return None
    labels = host.split(".")
    if any(not lab or lab.startswith("-") or lab.endswith("-") or len(lab) > 63 for lab in labels):
        return None
    return host


def _collect_items(raw: Any) -> list[str]:
    items: list[str] = []
    try:
        getter = raw.get  # type: ignore[attr-defined]
    except AttributeError:
        return items
    for key in ("items", "item", "8k_items", "material_items", "material_8k_items", "eight_k_items"):
        if key not in raw:
            continue
        value = getter(key)
        if isinstance(value, str):
            items.extend(s.strip() for s in value.split(",") if s.strip())
        elif isinstance(value, (list, tuple)):
            for entry in value:
                text = str(entry).strip()
                if text:
                    items.append(text)
        elif value is not None and not isinstance(value, bool):
            text = str(value).strip()
            if text:
                items.append(text)
    return items


def _collect_strings(raw: Any, keys: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for key in keys:
        try:
            if key not in raw:
                continue
            value = raw.get(key)
        except AttributeError:
            continue
        if isinstance(value, str) and value.strip():
            out.append(value.strip())
        elif isinstance(value, (list, tuple)):
            for entry in value:
                text = str(entry).strip()
                if text:
                    out.append(text)
        elif isinstance(value, dict):
            for sub in value.keys():
                text = str(sub).strip()
                if text:
                    out.append(text)
    return out


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None
    return None


_8K_PRIORITY: tuple[tuple[str, str], ...] = (
    ("1.03", "STRUCTURAL"),
    ("3.01", "STRUCTURAL"),
    ("5.01", "STRUCTURAL"),
    ("2.06", "MONTHS_1_12"),
    ("2.05", "MONTHS_1_12"),
    ("4.01", "MONTHS_1_12"),
    ("4.02", "MONTHS_1_12"),
    ("1.01", "WEEKS_1_4"),
    ("1.02", "WEEKS_1_4"),
    ("2.01", "WEEKS_1_4"),
    ("2.03", "WEEKS_1_4"),
    ("2.02", "DAYS_1_5"),
    ("5.02", "DAYS_1_5"),
    ("8.01", "DAYS_1_5"),
    ("7.01", "INTRADAY"),
)


def _structured_horizon(event: IntelEvent) -> str | None:
    raw = event.raw
    # NOTE: raw["horizon"] / raw["causal_horizon"] are deliberately NOT
    # honored. External payloads must not self-label a causal horizon to
    # bypass Gate 4; only the deterministic source/structure cues below and
    # the word-boundary keyword rules apply.
    # SEC 8-K item codes.
    if event.source == "sec_8k":
        items = _collect_items(raw)
        if items:
            item_set = set(items)
            for code, horizon in _8K_PRIORITY:
                if code in item_set:
                    return horizon
    # SEC Form 4 insider purchase cues.
    if event.source == "sec_form4":
        try:
            txn = raw.get("transaction_code")
            insider = raw.get("insider_purchase")
            has_aggregate = "aggregate_usd" in raw or "cluster_score" in raw or "insiders" in raw
        except AttributeError:
            txn, insider, has_aggregate = None, None, False
        if txn == "P" or insider is True or has_aggregate:
            return "DAYS_1_5"
    # FRED series cues.
    if event.source == "fred":
        tokens = [t.upper() for t in _collect_strings(raw, ("series", "series_id", "field", "name"))]
        try:
            fields = raw.get("fields")
        except AttributeError:
            fields = None
        if isinstance(fields, dict):
            tokens.extend(str(k).upper() for k in fields.keys())
        if tokens:
            joined = " ".join(tokens)
            if "CPIAUCSL" in joined or "FEDFUNDS" in joined or "UNRATE" in joined:
                return "MONTHS_1_12"
            return "WEEKS_1_4"
    # GPR cues.
    if event.source == "gpr":
        try:
            shock = raw.get("shock") is True or raw.get("gpr_shock") is True
            escalation = raw.get("escalation") is True
            z_value: Any = None
            for key in ("z_score", "zscore", "z", "gpr_z"):
                if key in raw:
                    z_value = raw.get(key)
                    break
        except AttributeError:
            shock, escalation, z_value = False, False, None
        z_num = _as_float(z_value)
        if shock or (z_num is not None and z_num >= 2.0):
            return "INTRADAY"
        if escalation:
            return "DAYS_1_5"
        tokens = [t.upper() for t in _collect_strings(raw, ("series", "series_id", "field"))]
        if any(t in {"GPRD", "GPRT", "GPRA"} for t in tokens):
            return "DAYS_1_5"
    # GDELT taxonomy cues.
    if event.source == "gdelt":
        tokens = _collect_strings(raw, ("taxonomy", "shock_taxonomy", "category", "shocks", "shock"))
        if tokens:
            lowered = " ".join(tokens).casefold()
            if any(w in lowered for w in ("conflict", "war", "terror", "military", "acts")):
                return "INTRADAY"
            if any(
                w in lowered
                for w in ("sanction", "embargo", "supply", "blockade", "port", "shipping", "strike", "logistics", "energy", "oil", "gas", "pipeline", "opec")
            ):
                return "WEEKS_1_4"
            return "WEEKS_1_4"
    # Prediction-market fields.
    if event.source in ("polymarket", "kalshi"):
        for key in ("probability", "price", "mid", "bid", "ask", "candlestick", "prices_history", "token_id", "market_id"):
            try:
                present = key in raw
                value = raw.get(key) if present else None
            except AttributeError:
                present, value = False, None
            if present and value is not None:
                return "INTRADAY"
    return None


_KEYWORD_FRAGMENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "STRUCTURAL",
        (
            r"structural(?:ly)?",
            r"secular",
            r"permanent(?:ly)?",
            r"bankruptcy|bankrupt",
            r"receivership",
            r"delist(?:ed|ing)?",
            r"regime\s+change",
            r"overhaul",
            r"transformation",
            r"long[- ]term",
            r"long[- ]run",
            r"multi[- ]years?",
            r"decades?",
            r"irreversible",
            r"paradigm\s+shift",
        ),
    ),
    (
        "MONTHS_1_12",
        (
            r"months?",
            r"next\s+years?",
            r"years?\s+ahead",
            r"fiscal\s+years?",
            r"year[- ]long",
            r"over\s+the\s+next\s+year",
            r"through\s+next\s+year",
            r"annual(?:ly)?",
            r"next\s+quarters?",
        ),
    ),
    (
        "WEEKS_1_4",
        (
            r"weeks?",
            r"next\s+weeks?",
            r"outlook",
            r"guidance",
            r"upgrades?|upgraded|upgrading",
            r"downgrades?|downgraded|downgrading",
            r"price\s+targets?",
            r"analysts?",
            r"forecasts?|forecasting",
            r"overweights?|underweights?",
            r"initiates?|initiated",
        ),
    ),
    (
        "DAYS_1_5",
        (
            r"days?",
            r"tomorrow",
            r"this\s+weeks?",
            r"earnings",
            r"quarterly\s+results|earnings\s+results|financial\s+results|annual\s+results|monthly\s+results",
            r"announc(?:e|es|ed|ement|ing)?",
            r"files\s+(?:its\s+|the\s+)?report|files\s+for\s+(?:chapter|bankruptcy)|filed\s+for\s+(?:chapter|bankruptcy)|sec\s+filing",
            r"conference\s+call",
            r"within\s+days?",
        ),
    ),
    (
        "INTRADAY",
        (
            r"today(?:'s)?",
            r"intraday",
            r"this\s+morning",
            r"this\s+afternoon",
            r"breaking",
            r"flash",
            r"live\s+trading|live\s+market",
            r"jumps?|jumped|jumping",
            r"rall(?:y|ies|ied|ying)",
            r"plung(?:e|es|ed|ing)",
            r"surge(?:s|d)?|surging",
            r"drops?|dropped|dropping",
            r"falls?|fell|falling",
            r"rises?|rose|rising",
            r"tumbles?|tumbled|tumbling",
            r"spikes?|spiked|spiking",
            r"trading\s+halt|intraday\s+trading|after[- ]hours\s+trading|pre[- ]market\s+trading",
            r"minutes?",
            r"hours?",
            r"immediate(?:ly)?",
            r"right\s+now",
        ),
    ),
)

_KEYWORD_PATTERNS: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = tuple(
    (horizon, tuple(re.compile(r"(?<![A-Za-z0-9])(?:" + frag + r")(?![A-Za-z0-9])", re.IGNORECASE) for frag in frags))
    for horizon, frags in _KEYWORD_FRAGMENTS
)


def _keyword_horizon(text: str) -> str | None:
    for horizon, patterns in _KEYWORD_PATTERNS:
        for pattern in patterns:
            if pattern.search(text):
                return horizon
    return None


def _horizon_for_event(event: IntelEvent) -> str | None:
    structured = _structured_horizon(event)
    if structured is not None:
        return structured
    text = f"{event.title or ''} {event.body or ''}"
    return _keyword_horizon(text)


def _verdict(
    *,
    event_id: str,
    passed: bool,
    gates: tuple[GateResult, ...],
    ontology_version: str,
    confidence: float,
    causal_horizon: str,
    novelty: float,
    decided_at: datetime,
) -> FilterVerdict:
    return FilterVerdict(
        event_id=event_id,
        passed=passed,
        gate_results=gates,
        filter_version=FILTER_VERSION,
        ontology_version=ontology_version,
        confidence=float(confidence),
        causal_horizon=causal_horizon,
        novelty=float(novelty),
        decided_at=decided_at,
    )


def apply_filter(
    event: IntelEvent,
    *,
    as_of: datetime,
    known_events: Any = (),
    ontology: Ontology | None = None,
) -> FilterVerdict:
    """Apply the 4-Gate filter deterministically.

    Gate order is fixed 1 -> 2 -> 3 -> 4; the first failure
    short-circuits with all attempted gates recorded.
    """
    if not isinstance(event, IntelEvent):
        raise TypeError("event must be an IntelEvent")
    decided_at = ensure_utc(as_of, "as_of")
    ont = DEFAULT_ONTOLOGY if ontology is None else ontology
    if not isinstance(ont, Ontology):
        raise TypeError("ontology must be an Ontology")
    ontology_version = ont.ontology_version
    is_macro = _is_macro(event)

    gates: list[GateResult] = []

    # ---- Gate 1: entity disambiguation ----
    raw = event.raw
    claimed = tuple(event.entity_ids or ())
    if not claimed and not is_macro:
        gate1 = GateResult(gate=1, passed=False, reason="gate1_missing_entity", detail={"entity_ids": [], "macro": False})
        gates.append(gate1)
        return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
    unknown: list[str] = []
    for eid in claimed:
        try:
            ont.entity(eid)
        except NoCanonicalEntity:
            unknown.append(eid)
        except OntologyError:
            unknown.append(eid)
    if unknown:
        gate1 = GateResult(gate=1, passed=False, reason="gate1_unknown_entity", detail={"unknown_entity_ids": sorted(unknown), "entity_ids": list(claimed)})
        gates.append(gate1)
        return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)

    mention_text: str | None = None
    needs_mention = False
    try:
        has_mention_key = "mention_text" in raw
        verify_flag = raw.get("verify_headline_mentions") is True
    except AttributeError:
        has_mention_key, verify_flag = False, False
    if has_mention_key or verify_flag:
        needs_mention = True
        if has_mention_key:
            candidate = raw.get("mention_text")
            if not isinstance(candidate, str) or not candidate.strip():
                gate1 = GateResult(gate=1, passed=False, reason="gate1_no_canonical_entity", detail={"error": "invalid_mention_text", "entity_ids": list(claimed)})
                gates.append(gate1)
                return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
            mention_text = candidate
        else:
            title = event.title
            if not isinstance(title, str) or not title.strip():
                gate1 = GateResult(gate=1, passed=False, reason="gate1_no_canonical_entity", detail={"error": "invalid_mention_text", "entity_ids": list(claimed)})
                gates.append(gate1)
                return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
            mention_text = title

    resolved_ids: list[str] | None = None
    if needs_mention and mention_text is not None:
        try:
            ticker_hint = raw.get("ticker_hint")
            asset_class = raw.get("asset_class")
        except AttributeError:
            ticker_hint, asset_class = None, None
        try:
            resolved = ont.resolve(mention_text, ticker_hint=ticker_hint, asset_class=asset_class)
        except AmbiguousEntity as exc:
            candidates = sorted(e.entity_id for e in exc.candidates)
            gate1 = GateResult(
                gate=1,
                passed=False,
                reason="gate1_entity_ambiguous",
                detail={"candidates": candidates, "ambiguity_reason": exc.reason, "entity_ids": list(claimed)},
            )
            gates.append(gate1)
            return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
        except (NoCanonicalEntity, OntologyError) as exc:
            gate1 = GateResult(
                gate=1,
                passed=False,
                reason="gate1_no_canonical_entity",
                detail={"error": str(exc), "entity_ids": list(claimed)},
            )
            gates.append(gate1)
            return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
        except Exception as exc:  # fail closed on any resolver failure
            gate1 = GateResult(
                gate=1,
                passed=False,
                reason="gate1_no_canonical_entity",
                detail={"error": str(exc), "entity_ids": list(claimed)},
            )
            gates.append(gate1)
            return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
        resolved_ids = [e.entity_id for e in resolved]
        if not resolved and not is_macro:
            gate1 = GateResult(gate=1, passed=False, reason="gate1_no_canonical_entity", detail={"resolved_entity_ids": [], "entity_ids": list(claimed)})
            gates.append(gate1)
            return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
        if claimed and resolved and set(resolved_ids) != set(claimed):
            gate1 = GateResult(
                gate=1,
                passed=False,
                reason="gate1_entity_mismatch",
                detail={"resolved_entity_ids": sorted(resolved_ids), "entity_ids": list(claimed)},
            )
            gates.append(gate1)
            return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)

    entity_precision = _compute_entity_precision(event, ont, mention_text if needs_mention else None, is_macro=is_macro)
    gate1_detail: dict[str, Any] = {"entity_precision": float(entity_precision), "entity_ids": list(claimed)}
    if resolved_ids is not None:
        gate1_detail["resolved_entity_ids"] = sorted(resolved_ids)
    if is_macro:
        gate1_detail["macro"] = True
    gate1 = GateResult(gate=1, passed=True, reason="entity_resolved", detail=gate1_detail)
    gates.append(gate1)

    # ---- Gate 2: source tiering ----
    host: str | None = None
    if event.url is None:
        if event.source not in VALID_INTEL_SOURCES:
            gate2 = GateResult(gate=2, passed=False, reason="gate2_unknown_domain", detail={"source": event.source, "host": None})
            gates.append(gate2)
            return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
        domain = PRIMARY_SOURCE_DOMAINS.get(event.source)
        if domain is None:
            gate2 = GateResult(gate=2, passed=False, reason="gate2_unknown_domain", detail={"source": event.source, "host": None})
            gates.append(gate2)
            return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
        host = domain
        tier_match = _tier_for_host(host)
        if tier_match is None:
            gate2 = GateResult(gate=2, passed=False, reason="gate2_unknown_domain", detail={"host": host, "source": event.source})
            gates.append(gate2)
            return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
        tier, matched_domain = tier_match
    else:
        host = _host_from_url(event.url)
        if host is None:
            gate2 = GateResult(gate=2, passed=False, reason="gate2_unknown_domain", detail={"url": event.url, "host": None})
            gates.append(gate2)
            return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
        tier_match = _tier_for_host(host)
        if tier_match is None:
            gate2 = GateResult(gate=2, passed=False, reason="gate2_unknown_domain", detail={"host": host})
            gates.append(gate2)
            return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)
        tier, matched_domain = tier_match

    if tier == 3 and BANNED_TIER_3:
        gate2 = GateResult(gate=2, passed=False, reason="gate2_banned_tier3", detail={"host": host, "domain": matched_domain, "tier": 3})
        gates.append(gate2)
        return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)

    tier_weight = float(TIER_WEIGHTS.get(tier, 0.0))
    gate2 = GateResult(gate=2, passed=True, reason="tier_ok", detail={"host": host, "domain": matched_domain, "tier": tier, "tier_weight": tier_weight})
    gates.append(gate2)

    # ---- Gate 3: duplicate & novelty decay (D-030) ----
    eligible: list[Any] = []
    if known_events is not None:
        for known in known_events:
            if not isinstance(known, IntelEvent):
                raise TypeError("known_events must contain only IntelEvent instances")
            known_avail = ensure_utc(known.available_at, "available_at")
            if known_avail <= decided_at and known.event_id != event.event_id:
                eligible.append(known)
    eligible.sort(key=lambda k: str(k.event_id))
    event_norm_title = _normalize_title(event.title)
    event_entities_sorted = tuple(sorted(claimed))
    duplicate_of: str | None = None
    for known in eligible:
        if event.content_hash and known.content_hash and event.content_hash == known.content_hash:
            duplicate_of = known.event_id
            break
        known_norm = _normalize_title(getattr(known, "title", ""))
        if event_norm_title and known_norm and event_norm_title == known_norm:
            known_entities = tuple(sorted(getattr(known, "entity_ids", ()) or ()))
            if event_entities_sorted == known_entities:
                duplicate_of = known.event_id
                break
    if duplicate_of is not None:
        gate3 = GateResult(gate=3, passed=False, reason="gate3_duplicate", detail={"duplicate_of": duplicate_of, "novelty": 0.0})
        gates.append(gate3)
        return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=0.0, decided_at=decided_at)

    event_time_utc = ensure_utc(event.event_time, "event_time")
    age_days = max(0.0, (decided_at - event_time_utc).total_seconds() / 86400.0)
    tau = float(config.NEWS_TAU_DAYS)
    novelty = math.exp(-age_days / tau) if tau > 0 else 0.0
    novelty = float(novelty)
    if novelty < NOVELTY_MIN_THRESHOLD:
        gate3 = GateResult(gate=3, passed=False, reason="gate3_stale", detail={"novelty": novelty, "age_days": float(age_days), "tau_days": tau, "threshold": NOVELTY_MIN_THRESHOLD})
        gates.append(gate3)
        return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=novelty, decided_at=decided_at)
    gate3 = GateResult(gate=3, passed=True, reason="novelty_ok", detail={"novelty": novelty, "age_days": float(age_days), "tau_days": tau, "threshold": NOVELTY_MIN_THRESHOLD})
    gates.append(gate3)

    # ---- Gate 4: causal horizon tagging ----
    horizon = _horizon_for_event(event)
    if horizon is None:
        gate4 = GateResult(gate=4, passed=False, reason="gate4_unclassified", detail={"novelty": novelty})
        gates.append(gate4)
        return _verdict(event_id=event.event_id, passed=False, gates=tuple(gates), ontology_version=ontology_version, confidence=0.0, causal_horizon="", novelty=novelty, decided_at=decided_at)
    horizon_weight = float(HORIZON_WEIGHTS[horizon])
    gate4 = GateResult(gate=4, passed=True, reason="horizon_tagged", detail={"causal_horizon": horizon, "horizon_weight": horizon_weight})
    gates.append(gate4)

    confidence = float(tier_weight * float(entity_precision) * float(novelty) * horizon_weight)
    confidence = float(min(1.0, max(0.0, confidence)))
    return _verdict(event_id=event.event_id, passed=True, gates=tuple(gates), ontology_version=ontology_version, confidence=confidence, causal_horizon=horizon, novelty=novelty, decided_at=decided_at)


def filter_and_store_rejected(
    event: IntelEvent,
    *,
    as_of: datetime,
    store: Any,
    known_events: Any = (),
    ontology: Ontology | None = None,
) -> FilterVerdict:
    """Apply the filter and persist the verdict if it was rejected."""
    verdict = apply_filter(event, as_of=as_of, known_events=known_events, ontology=ontology)
    if not verdict.passed:
        store.insert_rejected(verdict)
    return verdict
