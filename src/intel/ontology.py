"""Canonical entity & ETF macro-driver ontology (SPEC-W3-02, FBOT-04(a), RD-08).

Owns identity: every fact must resolve to one canonical Entity before use.
Deterministic, offline, fail-closed. Loaders validate at the boundary;
in-process callers are trusted (no DRM/ContextVar/weakref).
"""
from __future__ import annotations
import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal
from .models import DriverLink, Entity
ONTOLOGY_VERSION = "1.0.0"
AMBIGUOUS_TICKERS: frozenset[str] = frozenset({"SH", "DOG", "AI", "MO", "ALL", "KEY"})
VALID_ASSET_CLASSES: frozenset[str] = frozenset({"equity", "etf", "crypto", "macro"})
AssetClass = Literal["equity", "etf", "crypto", "macro"]
_AMBIGUOUS_PATTERN = re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(sorted(re.escape(t) for t in AMBIGUOUS_TICKERS)) + r")(?![A-Za-z0-9])")
_COMPANY_SUFFIXES = frozenset({"ventures", "venture", "inc", "corp", "corporation", "company", "llc", "holdings", "technologies", "technology", "enterprises", "group", "labs", "partners", "capital", "industries", "systems", "services", "global", "international", "bancorp", "financial"})
class OntologyError(ValueError):
    """Base class for ontology failures (invalid input or unresolvable text)."""
class OntologyIntegrityError(OntologyError):
    """Seed/mapping data would break a never-merge invariant."""
class NoCanonicalEntity(OntologyError):
    """No canonical entity exists for the symbol/text (never auto-created)."""
class AmbiguousEntity(OntologyError):
    """Collision-prone ticker not pinned; carries the Wave 5 shortlist."""
    def __init__(self, message: str = "", *, candidates: tuple[Entity, ...] = (), reason: str = "ambiguous_mention") -> None:
        super().__init__(message)
        self.candidates = tuple(sorted(candidates, key=lambda e: e.entity_id))
        self.reason = reason
def _normalize_title(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.casefold()).split())
def _check_asset_class(asset_class: str | None) -> None:
    if asset_class is not None and asset_class not in VALID_ASSET_CLASSES:
        raise OntologyError(f"asset_class must be one of {sorted(VALID_ASSET_CLASSES)}, got {asset_class!r}")
def _normalize_cik(value: Any) -> str:
    if isinstance(value, bool):
        raise OntologyIntegrityError(f"cik must be an int or 10-digit string, got {value!r}")
    if isinstance(value, int):
        if not 0 < value < 10**10:
            raise OntologyIntegrityError(f"cik must be a positive int of at most 10 digits, got {value!r}")
        return str(value).zfill(10)
    if isinstance(value, str) and re.fullmatch(r"\d{10}", value) and int(value) > 0:
        return value
    raise OntologyIntegrityError(f"cik must be a non-zero int or 10-digit zero-padded string, got {value!r}")
def _cik_lookup(cik: Any) -> str:
    if isinstance(cik, bool):
        raise OntologyError(f"cik must be an int or digit string, got {cik!r}")
    try:
        return _normalize_cik(cik)
    except OntologyIntegrityError as exc:
        raise OntologyError(str(exc)) from exc
def _content_fingerprint(entities: Iterable[Entity]) -> str:
    records = [{"entity_id": e.entity_id, "ticker": e.ticker, "legal_name": e.legal_name, "aliases": list(e.aliases), "cik": e.cik, "alpaca_asset_name": e.alpaca_asset_name, "asset_class": e.asset_class, "drivers": [{"driver_id": l.driver_id, "sign": l.sign, "weight": l.weight, "rationale": l.rationale} for l in e.driver_links]} for e in sorted(entities, key=lambda x: x.entity_id)]
    return hashlib.sha256(json.dumps(records, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
def _link(driver_id: str, sign: Literal[-1, 1], weight: float, rationale: str) -> DriverLink:
    return DriverLink(driver_id=driver_id, sign=sign, weight=weight, rationale=rationale)
_TLT_IEF = (_link("rates:us10y", -1, 1.0, "Long-duration Treasury ETF: price moves inversely with the 10y constant-maturity yield (FRED DGS10)."), _link("rates:real10y", -1, 0.8, "Duration also carries real-yield exposure (FRED DFII10, 10y TIPS yield/breakeven)."))
_LQD = (_link("credit:ig_oas", -1, 0.9, "Investment-grade corporate bond ETF: price falls when IG option-adjusted spreads widen (FRED BAML0A0CM)."), _link("rates:us10y", -1, 0.6, "IG credit duration tracks the 10y benchmark yield (FRED DGS10)."))
_HYG = (_link("credit:hy_oas", -1, 1.0, "High-yield corporate bond ETF: price falls when HY option-adjusted spreads widen (FRED BAMLH0A0HYM2)."), _link("equity:spx", 1, 0.3, "High-yield credit co-moves with equity risk appetite (S&P 500)."))
_SGOV = (_link("rates:us3m", 1, 0.9, "0-3 month T-bill ETF: yield level tracks the 3m bill rate (FRED DGS3MO)."),)
def _inverse(driver_id: str, index_name: str) -> DriverLink:
    return _link(driver_id, -1, 1.0, f"Inverse ETF seeking -1x the daily performance of the {index_name}.")
_SEED_CIK = {"PSQ": "0001174610", "SH": "0001174610", "DOG": "0001174610", "RWM": "0001174610", "PSQH": "0001847064"}
_SEEDS: tuple[tuple[str, str, str, tuple[str, ...], str, tuple[DriverLink, ...]], ...] = (
    ("equity:US:AAPL", "AAPL", "Apple Inc.", ("Apple",), "equity", ()), ("equity:US:MSFT", "MSFT", "Microsoft Corporation", ("Microsoft", "Microsoft Corp"), "equity", ()), ("equity:US:PSQH", "PSQH", "PSQ Holdings, Inc.", ("PSQ Holdings", "PublicSquare"), "equity", ()), ("equity:US:AI", "AI", "C3.ai, Inc.", ("C3.ai",), "equity", ()), ("equity:US:MO", "MO", "Altria Group, Inc.", ("Altria", "Altria Group"), "equity", ()), ("equity:US:ALL", "ALL", "The Allstate Corporation", ("Allstate", "Allstate Corporation"), "equity", ()), ("equity:US:KEY", "KEY", "KeyCorp", (), "equity", ()),
    ("etf:US:TLT", "TLT", "iShares 20+ Year Treasury Bond ETF", (), "etf", _TLT_IEF), ("etf:US:IEF", "IEF", "iShares 7-10 Year Treasury Bond ETF", (), "etf", _TLT_IEF), ("etf:US:LQD", "LQD", "iShares iBoxx $ Investment Grade Corporate Bond ETF", (), "etf", _LQD), ("etf:US:HYG", "HYG", "iShares iBoxx $ High Yield Corporate Bond ETF", (), "etf", _HYG), ("etf:US:SGOV", "SGOV", "iShares 0-3 Month Treasury Bond ETF", (), "etf", _SGOV), ("etf:US:PSQ", "PSQ", "ProShares Short QQQ", (), "etf", (_inverse("equity:ndx", "Nasdaq-100"),)), ("etf:US:SH", "SH", "ProShares Short S&P500", (), "etf", (_inverse("equity:spx", "S&P 500"),)), ("etf:US:DOG", "DOG", "ProShares Short Dow30", (), "etf", (_inverse("equity:dji", "Dow Jones Industrial Average"),)), ("etf:US:RWM", "RWM", "ProShares Short Russell2000", (), "etf", (_inverse("equity:rut", "Russell 2000"),)), ("etf:US:SETH", "SETH", "ProShares Short Ether Strategy ETF", (), "etf", (_inverse("crypto:eth", "ether"),)), ("etf:US:BITI", "BITI", "ProShares Short Bitcoin Strategy ETF", (), "etf", (_inverse("crypto:btc", "bitcoin"),)), ("etf:US:GLD", "GLD", "SPDR Gold Shares", (), "etf", (_link("commodity:gold", 1, 1.0, "Physically backed gold trust: NAV tracks the gold spot price."),)), ("etf:US:USO", "USO", "United States Oil Fund, LP", ("United States Oil Fund",), "etf", (_link("commodity:oil", 1, 1.0, "Holds WTI crude futures: NAV tracks the crude oil price."),)), ("etf:US:SARK", "SARK", "AXS Short Innovation Daily ETF", (), "etf", (_inverse("equity:arkk", "ARK Innovation ETF (ARKK)"),)),
    ("crypto:US:BTC", "BTC", "Bitcoin", ("BTC/USD", "BTC-USD", "XBT"), "crypto", ()), ("crypto:US:ETH", "ETH", "Ethereum", ("ETH/USD", "ETH-USD", "Ether"), "crypto", ()),)
def _seed_entities() -> tuple[Entity, ...]:
    return tuple(Entity(entity_id=i, ticker=t, legal_name=n, aliases=a, cik=_SEED_CIK.get(t), alpaca_asset_name=None, asset_class=c, driver_links=d) for i, t, n, a, c, d in _SEEDS)  # type: ignore[arg-type]
def _attached_to_proper_noun(text: str, start: int, end: int) -> bool:
    if start > 0 and text[start - 1] == "-":
        return True
    if end < len(text) and text[end] == "-":
        return True
    m = re.match(r"\s*([A-Za-z][A-Za-z0-9']*)", text[end:end + 60])
    if m:
        w = m.group(1)
        if len(w) >= 2 and w[0].isupper() and not w.isupper():
            return True
        if w.casefold() in _COMPANY_SUFFIXES:
            return True
    return False
class Ontology:
    """Immutable deterministic registry; constructor validates like build_ontology."""
    def __init__(self, entities: Iterable[Entity]) -> None:
        try:
            given = tuple(entities)
        except TypeError as exc:
            raise OntologyIntegrityError("entities must be an iterable of Entity instances") from exc
        if any(not isinstance(e, Entity) for e in given):
            raise OntologyIntegrityError("entities must contain only Entity instances")
        ordered = tuple(sorted(given, key=lambda e: e.entity_id))
        _check_integrity(ordered)
        self._entities = ordered
        self._by_id = {e.entity_id: e for e in ordered}
        self._by_ticker: dict[str, tuple[Entity, ...]] = {}
        self._by_cik: dict[str, tuple[Entity, ...]] = {}
        for e in ordered:
            if e.ticker is not None:
                k = e.ticker.upper()
                self._by_ticker[k] = self._by_ticker.get(k, ()) + (e,)
            if e.cik is not None:
                self._by_cik[e.cik] = self._by_cik.get(e.cik, ()) + (e,)
        self._fingerprint = _content_fingerprint(ordered)
        surfaces: list[tuple[re.Pattern[str], Entity, str, str]] = []
        for e in ordered:
            tkey = e.ticker.casefold() if e.ticker is not None else None
            seen: set[str] = set()
            for name in (e.legal_name, *e.aliases, *((e.alpaca_asset_name,) if e.alpaca_asset_name else ())):
                key = name.casefold()
                if key in seen:
                    continue
                seen.add(key)
                if tkey is not None and key == tkey:
                    continue
                surfaces.append((re.compile(r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])", re.IGNORECASE), e, "name", name))
            if e.ticker is not None:
                flags = 0 if e.ticker in AMBIGUOUS_TICKERS else re.IGNORECASE
                surfaces.append((re.compile(r"(?<![A-Za-z0-9])" + re.escape(e.ticker) + r"(?![A-Za-z0-9])", flags), e, "ticker", e.ticker))
        self._surfaces = tuple(surfaces)
    @property
    def entities(self) -> tuple[Entity, ...]:
        return self._entities
    @property
    def content_fingerprint(self) -> str:
        return self._fingerprint
    @property
    def ontology_version(self) -> str:
        return ONTOLOGY_VERSION if self._fingerprint == _canonical_fingerprint() else f"{ONTOLOGY_VERSION}+{self._fingerprint[:12]}"
    def entity(self, entity_id: str) -> Entity:
        try:
            return self._by_id[entity_id]
        except KeyError:
            raise NoCanonicalEntity(f"no entity with id {entity_id!r}") from None
    def driver_exposure(self, entity_id: str) -> tuple[DriverLink, ...]:
        return self.entity(entity_id).driver_links
    def entities_by_cik(self, cik: str | int) -> tuple[Entity, ...]:
        return self._by_cik.get(_cik_lookup(cik), ())
    def entity_by_cik(self, cik: str | int) -> Entity:
        found = self._by_cik.get(_cik_lookup(cik), ())
        if not found:
            raise NoCanonicalEntity(f"no entity with CIK {cik!r}")
        if len(found) > 1:
            raise AmbiguousEntity(f"CIK {_cik_lookup(cik)!r} has {[e.entity_id for e in found]}", candidates=found)
        return found[0]
    def search_query_for(self, symbol_or_entity_id: str, *, asset_class: str | None = None) -> str:
        if not isinstance(symbol_or_entity_id, str) or not symbol_or_entity_id.strip():
            raise OntologyError("symbol_or_entity_id must be a non-empty string")
        s = symbol_or_entity_id.strip()
        e = self._by_id.get(s) or self.resolve_exact(s, asset_class=asset_class)
        return f'"{e.alpaca_asset_name or e.legal_name}"'
    def resolve_exact(self, ticker: str, *, asset_class: str | None = None) -> Entity:
        if not isinstance(ticker, str) or not ticker.strip():
            raise OntologyError("symbol must be a non-empty string")
        _check_asset_class(asset_class)
        s = ticker.strip()
        if s in self._by_id and (asset_class is None or self._by_id[s].asset_class == asset_class):
            return self._by_id[s]
        key = s.upper()
        cands = [e for e in self._by_ticker.get(key, ()) if asset_class is None or e.asset_class == asset_class]
        if len(cands) == 1 and (asset_class is not None or key not in AMBIGUOUS_TICKERS):
            return cands[0]
        if len(cands) > 1 or (len(cands) == 1 and key in AMBIGUOUS_TICKERS):
            raise AmbiguousEntity(f"symbol {ticker!r} maps to {[e.entity_id for e in cands]}", candidates=tuple(cands))
        if not cands:
            a = self._alias_entity(s)
            if a is not None and (asset_class is None or a.asset_class == asset_class):
                return a
            raise NoCanonicalEntity(f"no canonical entity for symbol {ticker!r}")
        raise AmbiguousEntity(f"symbol {ticker!r} maps to {[e.entity_id for e in cands]}", candidates=tuple(cands))
    def _alias_entity(self, surface: str) -> Entity | None:
        key = surface.casefold()
        for _, e, kind, name in self._surfaces:
            if kind == "name" and name.casefold() == key:
                return e
        return None
    def _parse_hint(self, ticker_hint: str | None, asset_class: str | None) -> tuple[Entity | None, bool]:
        if ticker_hint is None:
            return None, False
        if not isinstance(ticker_hint, str) or not ticker_hint.strip():
            raise OntologyError("ticker_hint must be a non-empty string or None")
        h = ticker_hint.strip()
        if h.count(":") == 2:
            return self.entity(h), True
        if h.count(":") == 1:
            cls, _, tick = h.partition(":")
            _check_asset_class(cls)
            return self.resolve_exact(tick, asset_class=cls), True
        return self._hint_symbol(h, asset_class), asset_class is not None
    def _hint_symbol(self, tick: str, asset_class: str | None) -> Entity:
        key = tick.strip().upper()
        cands = [e for e in self._by_ticker.get(key, ()) if asset_class is None or e.asset_class == asset_class]
        if len(cands) == 1:
            return cands[0]
        if len(cands) > 1:
            raise AmbiguousEntity(f"hint {tick!r} maps to {[e.entity_id for e in cands]}", candidates=tuple(cands))
        raise NoCanonicalEntity(f"no canonical entity for hint {tick!r}")
    def _colliding(self, token: str) -> tuple[Entity, ...]:
        base = list(self._by_ticker.get(token.upper(), ()))
        extra = [e for e in self._entities if e.ticker and e.ticker.upper() != token.upper() and e.ticker.upper().startswith(token.upper())]
        return tuple(sorted(base + [e for e in extra if e not in base], key=lambda x: x.entity_id))
    def resolve(self, text: str, *, ticker_hint: str | None = None, asset_class: str | None = None) -> tuple[Entity, ...]:
        if not isinstance(text, str):
            raise OntologyError("text must be a string")
        _check_asset_class(asset_class)
        hint, qualified = self._parse_hint(ticker_hint, asset_class)
        if not text.strip():
            return ()
        raw: list[tuple[int, int, str, Entity, str]] = []
        for pat, e, kind, surface in self._surfaces:
            for hit in pat.finditer(text):
                raw.append((hit.start(), hit.end(), kind, e, surface))
        raw.sort(key=lambda m: (m[0], -(m[1] - m[0]), m[3].entity_id, m[2]))
        accepted: list[tuple[int, int, list[tuple[int, int, str, Entity, str]]]] = []
        last_end = -1
        for m in raw:
            if accepted and accepted[-1][0] == m[0] and accepted[-1][1] == m[1]:
                accepted[-1][2].append(m)
                continue
            if m[0] < last_end:
                continue
            accepted.append((m[0], m[1], [m]))
            last_end = m[1]
        name_entities = {x[3] for _, _, g in accepted for x in g if x[2] == "name"}
        if hint is not None and any(e != hint for e in name_entities):
            raise NoCanonicalEntity(f"hint {ticker_hint!r} resolves to {hint.entity_id} but the text names foreign entities")
        results: set[Entity] = set()
        for start, end, group in accepted:
            names = [x for x in group if x[2] == "name"]
            if names:
                results.update(x[3] for x in names)
                continue
            contribs = {x[3] for x in group}
            token = group[0][4].upper()
            if hint is not None and hint in contribs and qualified:
                results.add(hint)
                continue
            corr = contribs & name_entities
            if len(corr) == 1:
                results.update(corr)
                continue
            full = text.strip().casefold() == group[0][4].casefold()
            if full and token not in AMBIGUOUS_TICKERS and len(contribs) == 1:
                results.update(contribs)
                continue
            if full:
                raise AmbiguousEntity(f"ticker {token!r} needs a class-qualified hint", candidates=self._colliding(token))
            if _attached_to_proper_noun(text, start, end):
                raise NoCanonicalEntity(f"bare ticker {text[start:end]!r} is part of an unrecognized proper name; refused")
            raise AmbiguousEntity(f"bare ticker {token!r} in free text needs a canonical name/alias", candidates=self._colliding(token))
        if hint is not None and any(e != hint for e in results):
            raise NoCanonicalEntity(f"hint {ticker_hint!r} resolves to {hint.entity_id} but the text names foreign entities")
        covered = [(s, e) for s, e, _ in accepted]
        for hit in _AMBIGUOUS_PATTERN.finditer(text):
            if any(s <= hit.start() and hit.end() <= e for s, e in covered):
                continue
            raise AmbiguousEntity(f"bare ambiguous token {hit.group()!r} needs a class-qualified hint", candidates=self._colliding(hit.group().upper()))
        return tuple(sorted(results, key=lambda e: e.entity_id))
def _check_integrity(entities: tuple[Entity, ...]) -> None:
    by_id: set[str] = set()
    owner: dict[str, str] = {}
    ciks: dict[str, list[Entity]] = {}
    t_owner: dict[str, set[str]] = {}
    for _e in entities:
        if _e.ticker is not None:
            t_owner.setdefault(_normalize_title(_e.ticker), set()).add(_e.entity_id)
    def _other_ticker(norm: str, own: str) -> str | None:
        for o in sorted(t_owner.get(norm, ())):
            if o != own:
                return o
        return None
    for e in entities:
        if e.entity_id in by_id:
            raise OntologyIntegrityError(f"duplicate entity_id {e.entity_id}")
        by_id.add(e.entity_id)
        if e.cik is not None:
            if e.cik == "0000000000":
                raise OntologyIntegrityError(f"{e.entity_id} carries the all-zero CIK")
            ciks.setdefault(e.cik, []).append(e)
        seen: set[str] = set()
        for a in e.aliases:
            k = a.casefold()
            if k in seen:
                raise OntologyIntegrityError(f"{e.entity_id} repeats alias {a!r}")
            seen.add(k)
            if (o := _other_ticker(_normalize_title(a), e.entity_id)) is not None:
                raise OntologyIntegrityError(f"alias {a!r} of {e.entity_id} equals ticker of {o}")
        names = (e.alpaca_asset_name,) if e.alpaca_asset_name else ()
        for a in names:
            if (o := _other_ticker(_normalize_title(a), e.entity_id)) is not None:
                raise OntologyIntegrityError(f"alpaca_asset_name {a!r} of {e.entity_id} equals ticker of {o}")
        for name in (e.legal_name, *e.aliases, *names):
            k = _normalize_title(name)
            o = owner.get(k)
            if o is not None and o != e.entity_id:
                raise OntologyIntegrityError(f"name {name!r} is shared by {o} and {e.entity_id}")
            owner[k] = e.entity_id
    for cik, owners in ciks.items():
        if len(owners) < 2:
            continue
        ok = all(o.asset_class == "etf" and o.ticker is not None for o in owners) and len({(o.ticker or "").upper() for o in owners}) == len(owners)
        if not ok:
            raise OntologyIntegrityError(f"CIK {cik} is claimed by {[o.entity_id for o in owners]}; only ETF share classes may share a CIK")
    for e in entities:
        if not e.alpaca_asset_name:
            continue
        hay = f" {_normalize_title(e.alpaca_asset_name)} "
        nt_e = _normalize_title(e.ticker) if e.ticker else ""
        for o in entities:
            if o.entity_id == e.entity_id:
                continue
            nt_o = _normalize_title(o.ticker) if o.ticker else ""
            for s in (o.legal_name, *o.aliases):
                n = _normalize_title(s)
                if n and n != nt_o and n != nt_e and f" {n} " in hay:
                    raise OntologyIntegrityError(f"alpaca_asset_name {e.alpaca_asset_name!r} of {e.entity_id} contains {s!r} of {o.entity_id}")
        own_nt = _normalize_title(e.ticker) if e.ticker else ""
        if any((n := _normalize_title(s)) and n != own_nt and f" {n} " in hay for s in (e.legal_name, *e.aliases)):
            continue
        for o in entities:
            if o.entity_id == e.entity_id or not o.ticker:
                continue
            t = _normalize_title(o.ticker)
            if " " not in t and t and f" {t} " in hay:
                raise OntologyIntegrityError(f"alpaca_asset_name {e.alpaca_asset_name!r} of {e.entity_id} contains ticker {t!r} of {o.entity_id}")
@dataclass(frozen=True)
class CompanyTickerRecord:
    ticker: str
    cik: str
    title: str
def _parse_company_payload(payload: Any) -> dict[str, CompanyTickerRecord]:
    if not isinstance(payload, Mapping) or not payload:
        raise OntologyIntegrityError("company_tickers payload must be a non-empty mapping of rows")
    rows: dict[str, CompanyTickerRecord] = {}
    for key in payload:
        row = payload[key]
        if not isinstance(row, Mapping):
            raise OntologyIntegrityError(f"company_tickers row {key!r} must be a mapping")
        if "ticker" not in row or "cik_str" not in row or "title" not in row:
            raise OntologyIntegrityError(f"company_tickers row {key!r} must carry 'ticker', 'cik_str' and 'title'")
        t, title = row["ticker"], row["title"]
        if not isinstance(t, str) or not t.strip():
            raise OntologyIntegrityError(f"company_tickers row {key!r} has an invalid ticker")
        if not isinstance(title, str) or not title.strip():
            raise OntologyIntegrityError(f"company_tickers row {key!r} has an invalid title")
        cik = _normalize_cik(row["cik_str"])
        ticker = t.strip().upper()
        if ticker in rows:
            raise OntologyIntegrityError(f"company_tickers maps {ticker} twice; duplicates are refused")
        rows[ticker] = CompanyTickerRecord(ticker=ticker, cik=cik, title=title.strip())
    return rows
def load_company_tickers(source: str | Path | Mapping[str, Any]) -> dict[str, CompanyTickerRecord]:
    """Parse official SEC company_tickers.json dict-of-dicts -> validated records."""
    if isinstance(source, (str, Path)):
        try:
            payload = json.loads(Path(source).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise OntologyIntegrityError(f"cannot read company_tickers mapping from {source!r}: {exc}") from exc
    elif isinstance(source, Mapping):
        payload = source
    else:
        raise OntologyIntegrityError("company_tickers source must be a path or a mapping")
    return _parse_company_payload(payload)
_SEC_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9./\-]{0,19}$")


def _sec_cap_bound(name: str, value: Any) -> float | None:
    """Validate one optional market-cap bound (``None`` means unbounded)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OntologyIntegrityError(
            f"{name} must be a finite number or None, got {value!r}"
        )
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        raise OntologyIntegrityError(
            f"{name} must be a finite non-negative number or None, got {value!r}"
        )
    return number


def _read_sec_cik_payload(source: str | Path | Mapping[str, Any] | list[Any]) -> Any:
    if isinstance(source, Mapping) or isinstance(source, list):
        return source
    if not isinstance(source, (str, Path)):
        raise OntologyIntegrityError(
            "SEC CIK snapshot source must be a path, mapping or list of records"
        )
    path = Path(source)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OntologyIntegrityError(
            f"cannot read SEC CIK snapshot from {str(path)!r}: {exc}"
        ) from exc
    try:
        return json.loads(text)
    except (TypeError, ValueError) as exc:
        raise OntologyIntegrityError(
            f"SEC CIK snapshot {str(path)!r} is not valid JSON: {exc}"
        ) from exc


def _parse_sec_cik_records(
    payload: Any,
    *,
    min_market_cap_usd: float | None,
    max_market_cap_usd: float | None,
) -> tuple[dict[str, Any], ...]:
    """Validate a PIT ``company_tickers.json`` payload into normalized rows.

    Both the official dict-of-dicts shape (``{"0": {...}}``) and a
    list-of-dicts shape are accepted.  Required identity fields are validated
    strictly; the optional ``market_cap_usd`` filter only removes rows whose
    *present* market cap falls outside the requested band.
    """
    if isinstance(payload, Mapping):
        if not payload:
            raise OntologyIntegrityError("SEC CIK snapshot must be a non-empty mapping")
        raw_rows = list(payload.values())
    elif isinstance(payload, (list, tuple)):
        raw_rows = list(payload)
    else:
        raise OntologyIntegrityError(
            "SEC CIK snapshot must be a mapping or a list of records"
        )
    if not raw_rows:
        raise OntologyIntegrityError("SEC CIK snapshot contains no records")

    records: list[dict[str, Any]] = []
    seen_tickers: dict[str, str] = {}
    seen_pairs: set[tuple[str, str]] = set()
    for index, raw in enumerate(raw_rows):
        if not isinstance(raw, Mapping):
            raise OntologyIntegrityError(
                f"SEC CIK record {index} must be a mapping, got "
                f"{type(raw).__name__}"
            )
        cik_raw = raw.get("cik_str", raw.get("cik"))
        if cik_raw is None:
            raise OntologyIntegrityError(
                f"SEC CIK record {index} is missing required 'cik_str'/'cik'"
            )
        cik = _normalize_cik(cik_raw)
        ticker_raw = raw.get("ticker")
        if not isinstance(ticker_raw, str) or not ticker_raw.strip():
            raise OntologyIntegrityError(
                f"SEC CIK record {index} has an invalid 'ticker'"
            )
        ticker = ticker_raw.strip().upper()
        if not _SEC_TICKER_RE.fullmatch(ticker) or not any(
            ch.isalpha() for ch in ticker
        ):
            raise OntologyIntegrityError(
                f"SEC CIK record {index} has a malformed ticker {ticker_raw!r}"
            )
        pair = (ticker, cik)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        if ticker in seen_tickers and seen_tickers[ticker] != cik:
            raise OntologyIntegrityError(
                f"SEC CIK snapshot maps ticker {ticker!r} twice; duplicates are refused"
            )
        seen_tickers[ticker] = cik
        title_raw = raw.get("title")
        if not isinstance(title_raw, str) or not title_raw.strip():
            raise OntologyIntegrityError(
                f"SEC CIK record {index} has an invalid 'title'"
            )
        title = title_raw.strip()

        market_cap: float | None = None
        if "market_cap_usd" in raw and raw.get("market_cap_usd") is not None:
            cap_raw = raw["market_cap_usd"]
            if isinstance(cap_raw, bool) or not isinstance(cap_raw, (int, float)):
                raise OntologyIntegrityError(
                    f"SEC CIK record {index} has a non-numeric market_cap_usd "
                    f"{cap_raw!r}"
                )
            market_cap = float(cap_raw)
            if not math.isfinite(market_cap):
                raise OntologyIntegrityError(
                    f"SEC CIK record {index} has a non-finite market_cap_usd "
                    f"{cap_raw!r}"
                )
            if market_cap < 0.0:
                raise OntologyIntegrityError(
                    f"SEC CIK record {index} has a negative market_cap_usd "
                    f"{cap_raw!r}"
                )
        if market_cap is not None:
            if (
                min_market_cap_usd is not None
                and market_cap < min_market_cap_usd
            ):
                continue
            if (
                max_market_cap_usd is not None
                and market_cap > max_market_cap_usd
            ):
                continue
        records.append({"cik": cik, "ticker": ticker, "title": title})
    return tuple(records)


def load_sec_cik_ontology(
    path: str | Path | Mapping[str, Any] | list[Any],
    *,
    base_ontology: Ontology | None = None,
    min_market_cap_usd: float | None = 300_000_000.0,
    max_market_cap_usd: float | None = 10_000_000_000.0,
) -> Ontology:
    """Build an ontology from a PIT SEC ``company_tickers.json`` snapshot.

    Deterministic and fail-closed (SPEC-W7-04 item 1):

    * required fields ``cik_str``/``cik``, ``ticker`` and ``title`` are
      validated; malformed JSON/records raise :class:`OntologyIntegrityError`;
    * rows whose *present* ``market_cap_usd`` falls outside
      ``[min_market_cap_usd, max_market_cap_usd]`` are excluded;
    * every entity in ``base_ontology`` (default :data:`DEFAULT_ONTOLOGY`) is
      preserved byte-for-byte.  A snapshot ticker that already exists in the
      base ontology never overwrites/merges it, so the seed ``PSQ`` (ETF) and
      ``PSQH`` (equity) identities and their distinct CIKs stay canonical;
    * only new equity identities are added, with deterministic entity ids and
      a content fingerprint derived from the resulting immutable registry.
    """
    minimum = _sec_cap_bound("min_market_cap_usd", min_market_cap_usd)
    maximum = _sec_cap_bound("max_market_cap_usd", max_market_cap_usd)
    if (
        minimum is not None
        and maximum is not None
        and minimum > maximum
    ):
        raise OntologyIntegrityError(
            "min_market_cap_usd must be <= max_market_cap_usd "
            f"({minimum!r} > {maximum!r})"
        )
    base = DEFAULT_ONTOLOGY if base_ontology is None else base_ontology
    if not isinstance(base, Ontology):
        raise OntologyError(
            "base_ontology must be an Ontology instance or None, got "
            f"{type(base_ontology).__name__}"
        )
    payload = _read_sec_cik_payload(path)
    records = _parse_sec_cik_records(
        payload,
        min_market_cap_usd=minimum,
        max_market_cap_usd=maximum,
    )

    entities = list(base.entities)
    used_ids = {entity.entity_id for entity in entities}
    ticker_owner: dict[str, Entity] = {
        entity.ticker.upper(): entity
        for entity in entities
        if entity.ticker is not None
    }
    used_names: set[str] = set()
    for entity in entities:
        used_names.add(_normalize_title(entity.legal_name))
        for name in entity.aliases:
            used_names.add(_normalize_title(name))
        if entity.alpaca_asset_name:
            used_names.add(_normalize_title(entity.alpaca_asset_name))
    base_ciks = {
        entity.cik
        for entity in entities
        if entity.cik is not None
    }

    # Group NEW share-class tickers that share a canonical CIK.  The first
    # ticker (deterministic lexical order) becomes the entity; additional
    # tickers become resolution aliases only when the legal title is identical.
    groups: dict[str, list[dict[str, Any]]] = {}
    reserved_tickers = set(ticker_owner)
    for record in sorted(records, key=lambda r: (r["cik"], r["ticker"])):
        ticker = record["ticker"]
        if ticker in reserved_tickers:
            continue
        if _normalize_title(ticker) in used_names:
            continue
        # A CIK already claimed by a base entity may not be merged with a new
        # asset class, and a base entity may never be mutated.
        if record["cik"] in base_ciks:
            continue
        groups.setdefault(record["cik"], []).append(record)
        reserved_tickers.add(ticker)

    # Cross-entity ticker-collision guard (T3.3): map every normalized ticker
    # to the owning entity_id across base entities AND all planned new
    # entities (deterministic primary ticker per CIK group). A new legal
    # name or share-class alias colliding with ANOTHER entity's ticker is
    # disambiguated/skipped, while a same-CIK alias that merely normalizes
    # like its own primary ticker (e.g. BRK/B, BRK.B on equity:US:BRK-B)
    # is preserved.
    all_planned_ticker_norms: dict[str, set[str]] = {}
    for entity in entities:
        if entity.ticker is not None:
            all_planned_ticker_norms.setdefault(
                _normalize_title(entity.ticker), set()
            ).add(entity.entity_id)
    for _cik_key, _group in groups.items():
        _sorted_group = sorted(_group, key=lambda r: r["ticker"])
        _primary = _sorted_group[0]
        _entity_id = f"equity:US:{_primary['ticker']}"
        all_planned_ticker_norms.setdefault(
            _normalize_title(_primary["ticker"]), set()
        ).add(_entity_id)

    def _collides_other(norm: str, own_id: str) -> bool:
        return any(other != own_id for other in all_planned_ticker_norms.get(norm, ()))

    for cik in sorted(groups):
        group = sorted(groups[cik], key=lambda r: r["ticker"])
        primary = group[0]
        entity_id = f"equity:US:{primary['ticker']}"
        if entity_id in used_ids:
            continue
        legal_name = primary["title"]
        if _normalize_title(legal_name) in used_names or _collides_other(
            _normalize_title(legal_name), entity_id
        ):
            candidate = f"{primary['title']} ({primary['ticker']})"
            if _normalize_title(candidate) in used_names or _collides_other(
                _normalize_title(candidate), entity_id
            ):
                candidate = f"{primary['title']} (CIK {cik})"
            legal_name = candidate
        aliases: list[str] = []
        primary_title = _normalize_title(primary["title"])
        reserved_aliases = {primary["ticker"]}
        for extra in group[1:]:
            alias = extra["ticker"]
            if alias in ticker_owner or alias in reserved_aliases:
                continue
            if _normalize_title(extra["title"]) != primary_title:
                continue
            if _normalize_title(alias) in used_names:
                continue
            if _collides_other(_normalize_title(alias), entity_id):
                continue
            aliases.append(alias)
            reserved_aliases.add(alias)
        entities.append(
            Entity(
                entity_id=entity_id,
                ticker=primary["ticker"],
                legal_name=legal_name,
                aliases=tuple(aliases),
                cik=cik,
                alpaca_asset_name=None,
                asset_class="equity",
                driver_links=(),
            )
        )
        used_ids.add(entity_id)
        ticker_owner[primary["ticker"]] = entities[-1]
        used_names.add(_normalize_title(legal_name))
        for alias in aliases:
            used_names.add(_normalize_title(alias))

    return Ontology(entities)


def build_ontology(*, alpaca_asset_names: Mapping[str, str] | None = None, company_tickers: Any = None, extra_entities: Iterable[Entity] = ()) -> Ontology:
    """Build from seeds + validated external injections (see SPEC-W3-02)."""
    extras: list[Entity] = []
    for e in extra_entities:
        if not isinstance(e, Entity):
            raise OntologyIntegrityError(f"extra_entities must contain Entity instances, got {e!r}")
        extras.append(e)
    alpaca: dict[str, str] = {}
    if alpaca_asset_names is not None:
        if not isinstance(alpaca_asset_names, Mapping):
            raise OntologyIntegrityError("alpaca_asset_names must be a mapping")
        for k, v in alpaca_asset_names.items():
            if not isinstance(k, str) or not k.strip():
                raise OntologyIntegrityError(f"alpaca_asset_names keys must be tickers, got {k!r}")
            if not isinstance(v, str) or not v.strip():
                raise OntologyIntegrityError(f"alpaca asset name for {k!r} must be a non-empty string")
            nk = k.strip().upper()
            if nk in alpaca:
                raise OntologyIntegrityError(f"alpaca_asset_names keys collide on {nk!r} after normalisation")
            alpaca[nk] = v.strip()
    rows: dict[str, CompanyTickerRecord] = {}
    if company_tickers is not None:
        if isinstance(company_tickers, (str, Path)):
            rows = load_company_tickers(company_tickers)
        elif not isinstance(company_tickers, Mapping) or not company_tickers:
            raise OntologyIntegrityError("company_tickers must be a non-empty mapping")
        else:
            first = next(iter(company_tickers.values()))
            if isinstance(first, CompanyTickerRecord):
                for k, rec in company_tickers.items():
                    if not isinstance(rec, CompanyTickerRecord):
                        raise OntologyIntegrityError("company_tickers values must be CompanyTickerRecord rows")
                    if not isinstance(k, str) or not k.strip() or k.strip().upper() != rec.ticker:
                        raise OntologyIntegrityError(f"company_tickers key {k!r} does not name row ticker {rec.ticker!r}")
                    _normalize_cik(rec.cik)
                    rows[rec.ticker] = rec
            elif isinstance(first, Mapping):
                rows = load_company_tickers(company_tickers)
            else:
                raise OntologyIntegrityError("company_tickers must be the raw company_tickers.json payload or CompanyTickerRecord rows")
    entities = list(_seed_entities()) + extras
    for ticker, rec in rows.items():
        owners = [e for e in entities if e.ticker is not None and e.ticker.upper() == ticker]
        if len(owners) != 1:
            raise OntologyIntegrityError(f"company_tickers ticker {ticker!r} has {len(owners)} ontology entities; injection refused")
        e = owners[0]
        allowed = {_normalize_title(e.legal_name)}
        tk = (e.ticker or "").casefold()
        for a in e.aliases:
            if a.casefold() != tk:
                allowed.add(_normalize_title(a))
        if _normalize_title(rec.title) not in allowed:
            raise OntologyIntegrityError(f"company_tickers title {rec.title!r} does not name {e.entity_id}")
        if e.cik is not None and e.cik != rec.cik:
            raise OntologyIntegrityError(f"{e.entity_id} declares CIK {e.cik} but mapping says {rec.cik}")
        if e.cik is None:
            entities[entities.index(e)] = replace(e, cik=rec.cik)
    if alpaca:
        by_tick: dict[str, list[Entity]] = {}
        for e in entities:
            if e.ticker is not None:
                by_tick.setdefault(e.ticker.upper(), []).append(e)
        for ticker, name in alpaca.items():
            owners = by_tick.get(ticker, [])
            if len(owners) != 1:
                raise OntologyIntegrityError(f"alpaca_asset_names key {ticker!r} has {len(owners)} ontology entities")
            e = owners[0]
            entities[entities.index(e)] = replace(e, alpaca_asset_name=name)
    ordered = tuple(sorted(entities, key=lambda e: e.entity_id))
    _check_integrity(ordered)
    return Ontology(ordered)
_CANONICAL_FINGERPRINT: str | None = None
def _canonical_fingerprint() -> str:
    global _CANONICAL_FINGERPRINT
    if _CANONICAL_FINGERPRINT is None:
        _CANONICAL_FINGERPRINT = _content_fingerprint(_seed_entities())
    return _CANONICAL_FINGERPRINT
DEFAULT_ONTOLOGY: Ontology = build_ontology()
def resolve(text: str, *, ticker_hint: str | None = None, asset_class: str | None = None) -> tuple[Entity, ...]:
    return DEFAULT_ONTOLOGY.resolve(text, ticker_hint=ticker_hint, asset_class=asset_class)
def resolve_exact(ticker: str, *, asset_class: str | None = None) -> Entity:
    return DEFAULT_ONTOLOGY.resolve_exact(ticker, asset_class=asset_class)
def driver_exposure(entity_id: str) -> tuple[DriverLink, ...]:
    return DEFAULT_ONTOLOGY.driver_exposure(entity_id)
def search_query_for(symbol_or_entity_id: str, *, asset_class: str | None = None) -> str:
    return DEFAULT_ONTOLOGY.search_query_for(symbol_or_entity_id, asset_class=asset_class)
def entities_by_cik(cik: str | int) -> tuple[Entity, ...]:
    return DEFAULT_ONTOLOGY.entities_by_cik(cik)
def entity_by_cik(cik: str | int) -> Entity:
    return DEFAULT_ONTOLOGY.entity_by_cik(cik)
__all__ = ["AMBIGUOUS_TICKERS", "ONTOLOGY_VERSION", "VALID_ASSET_CLASSES", "AmbiguousEntity", "CompanyTickerRecord", "DriverLink", "Entity", "NoCanonicalEntity", "Ontology", "OntologyError", "OntologyIntegrityError", "DEFAULT_ONTOLOGY", "build_ontology", "driver_exposure", "entities_by_cik", "entity_by_cik", "load_company_tickers", "load_sec_cik_ontology", "resolve", "resolve_exact", "search_query_for"]
