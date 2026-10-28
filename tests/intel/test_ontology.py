"""SPEC-W3-02: canonical entity & ETF macro-driver ontology (FBOT-04(a), RD-08).

Offline, deterministic tests for ``src/intel/ontology.py``.  The suite proves
the six required cases (PSQ vs PSQH non-collision, ambiguous-ticker rejection,
the injected Alpaca-name seam, configured-universe coverage, the required ETF
driver seed and the persisted ontology version) plus the negative / boundary
rules that make the resolver fail closed, including the ``reviewer-task``
round-1 FAIL regressions:

* real, source-provenanced CIKs for ``PSQ``/``PSQH`` (and the ProShares share
  classes) from the SEC filing-index excerpt fixture -- no synthetic proof for
  the never-merge invariant, and no invented CIK anywhere else (I1);
* the public ``Ontology`` constructor runs the same validation as the factory
  (duplicate aliases/ids, zero CIK, deterministic ordering) -- no bypass (I2);
* binding versions are fingerprint-qualified: a custom ontology with changed
  driver weights can never claim the canonical ``1.0.0`` (I4);
* an embedded ticker in an unrecognised proper name ("PSQ Ventures") is
  conservatively rejected, never silently resolved to the ETF;
* ambiguous tickers need ``ticker_hint`` **+ asset class** (or a
  disambiguating alias) -- a bare hint alone never pins;
* bare uppercase ``AI``/``MO``/``ALL``/``KEY`` tokens raise ``AmbiguousEntity``
  instead of silently resolving to nothing;
* extra-entity CIKs require an authoritative source, mapping issuer titles are
  verified against the entity's names, all-zero CIK strings are refused, and
  normalised mapping-key collisions fail closed instead of last-write-wins;
* the company-tickers example fixture is explicitly synthetic (no authority
  claims) and the fund-metadata fixture is a source-provenanced excerpt table
  (URLs + check date; extracts, not raw API responses).

Round-2 reviewer FAIL regressions (alternate paths inside the same stated
invariants) are covered by the dedicated "round-2" section below: universal
CIK-evidence binding for the public constructor (no
``verified=True`` bypass), the immutably pinned canonical seed digest (a
modified seed can never keep ``1.0.0``), the total bare-ticker rule
(full-string or canonical name evidence -- no name-shape regex arms race),
ticker-identical names never disambiguating (all six ambiguous tickers), and
source titles surviving ``load_company_tickers`` into every builder path
(including the company-vs-fund title conflict case).

Round-3 reviewer FAIL regressions (owner-authorized bounded fix round) close
the nominal-trust gap and the registrant/series title gap: ``CikEvidence``
rows are minted at the acquisition boundary only (a hand-built row --
arbitrary source strings, missing titles, or well-formed content -- can never
attest identity), the public ``Ontology`` constructor compares against the
approved offline captured identities instead of trusting caller rows, the
bundled rows carry NAMES (registrant vs individual ETF series distinct) so a
known ticker + CIK pair is never reused with an arbitrary fake ``legal_name``,
registrant titles are checked against the registrant binding (a conflicting
registrant never hides behind a correct series title), and a missing series
name binds only with an explicit verified series identity.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
from src.intel import ontology
from src.intel.models import (
    DriverLink,
    Entity,
    compute_content_hash,
    compute_event_id,
)
from src.intel.ontology import (
    AMBIGUOUS_TICKERS,
    ONTOLOGY_VERSION,
    AmbiguousEntity,
    CikEvidence,
    NoCanonicalEntity,
    Ontology,
    OntologyError,
    OntologyIntegrityError,
    build_ontology,
    driver_exposure,
    load_company_tickers,
    load_sec_fund_metadata,
    resolve,
    resolve_exact,
)
from src.intel.store import IntelStore

UTC = timezone.utc
FIXTURES = Path(__file__).parent / "fixtures"
SYNTHETIC_EXAMPLE = FIXTURES / "company_tickers_synthetic_example.json"
SYNTHETIC_PROVENANCE = FIXTURES / "company_tickers_synthetic_example.PROVENANCE.md"
EVIDENCE = FIXTURES / "sec_fund_metadata_evidence.json"
EVIDENCE_PROVENANCE = FIXTURES / "sec_fund_metadata_evidence.PROVENANCE.md"

# Real documentary CIKs (SEC filing-index excerpts; see the evidence fixture).
REAL_CIK_PROSHARES_TRUST = "0001174610"
REAL_CIK_PSQ_HOLDINGS = "0001847064"

# Clearly-labelled format-faithful TEST DOUBLE CIKs used only to prove seam
# mechanics for injected data (Decisions.md D-008).  These are explicitly not
# identity claims.
DOUBLE_CIK_A = "9990000001"
DOUBLE_CIK_B = "9990000002"


def _double_entity(
    entity_id: str,
    ticker: str | None,
    legal_name: str,
    *,
    asset_class: str = "equity",
    cik: str | None = None,
    aliases: tuple[str, ...] = (),
    driver_links: tuple[DriverLink, ...] = (),
) -> Entity:
    return Entity(
        entity_id=entity_id,
        ticker=ticker,
        legal_name=legal_name,
        aliases=aliases,
        cik=cik,
        alpaca_asset_name=None,
        asset_class=asset_class,  # type: ignore[arg-type]
        driver_links=driver_links,
    )


# ---------------------------------------------------------------------------
# Required tests (spec table)
# ---------------------------------------------------------------------------


def test_psq_vs_psq_holdings_never_collide() -> None:
    """Two distinct ids / CIKs / names; the ETF and the company never merge."""
    psq = resolve_exact("PSQ")
    psqh = resolve_exact("PSQH")

    # Distinct identity in every dimension the spec names.
    assert psq.entity_id == "etf:US:PSQ"
    assert psqh.entity_id == "equity:US:PSQH"
    assert psq.entity_id != psqh.entity_id
    assert psq.legal_name != psqh.legal_name
    assert psq.asset_class != psqh.asset_class
    assert psq.ticker != psqh.ticker

    # Text resolution: the bare ticker resolves to the ETF, the company name to
    # the company -- and no text ever yields one merged entity for both.
    assert resolve("PSQ") == (psq,)
    assert resolve("PSQ Holdings") == (psqh,)
    assert resolve("PSQ Holdings, Inc. files its 10-K") == (psqh,)
    assert "PSQ Holdings" not in psq.aliases
    assert "PSQ" not in psqh.aliases

    # With the PSQ hint, a headline about PSQ Holdings is rejected outright --
    # the bare ticker hint is never sufficient to absorb a foreign name.
    with pytest.raises(NoCanonicalEntity):
        resolve("PSQ Holdings names a new CEO", ticker_hint="PSQ")

    # I1 "different CIKs": proven with REAL documentary evidence (SEC
    # filing-index excerpts, see tests/intel/fixtures/sec_fund_metadata_evidence.json)
    # -- not test doubles.  PSQ is a ProShares Trust share class; PSQH is
    # PSQ Holdings Inc, a different registrant.
    assert psq.cik == REAL_CIK_PROSHARES_TRUST
    assert psqh.cik == REAL_CIK_PSQ_HOLDINGS
    assert psq.cik != psqh.cik

    # A mapping that tries to hand PSQH the trust CIK (or PSQ the company CIK)
    # is refused at build time: identity conflicts never resolve silently.
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            company_tickers={
                "0": {
                    "cik_str": 1174610,
                    "ticker": "PSQH",
                    "title": "PSQ Holdings, Inc.",
                }
            }
        )
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            company_tickers={
                "0": {
                    "cik_str": 1847064,
                    "ticker": "PSQ",
                    "title": "ProShares Short QQQ",
                }
            }
        )


def test_bare_ticker_ambiguous_requires_hint() -> None:
    """``SH`` / ``DOG`` are common-word collisions: never guessed without a pin."""
    for text in ("SH", "DOG", "SH moves with the market"):
        with pytest.raises(AmbiguousEntity):
            resolve(text)

    # The ambiguous list from the spec is exactly what ships.
    assert {"SH", "DOG", "AI", "MO", "ALL", "KEY"} <= set(AMBIGUOUS_TICKERS)

    # Unambiguous bare tickers still resolve deterministically.
    assert resolve("PSQ") == (resolve_exact("PSQ"),)


def test_alpaca_asset_name_used_for_disambiguation() -> None:
    """The injected Alpaca asset-name seam supplies the exact quoted names."""
    names = {
        "PSQH": "PSQ Holdings Inc",  # surface not covered by seeded aliases
        "SH": "ProShares Short S&P 500 ETF",  # quoted differently from the seed
    }
    built = build_ontology(alpaca_asset_names=names)

    psqh = built.resolve_exact("PSQH")
    sh = built.resolve_exact("SH", asset_class="etf")
    assert psqh.alpaca_asset_name == "PSQ Holdings Inc"
    assert sh.alpaca_asset_name == "ProShares Short S&P 500 ETF"

    # The seam surface is what disambiguates: without the injection the exact
    # quoted Alpaca name resolves to nothing at all.
    assert built.resolve("PSQ Holdings Inc names a new board member") == (psqh,)
    assert built.resolve("ProShares Short S&P 500 ETF jumps 2%") == (sh,)
    assert build_ontology().resolve("ProShares Short S&P 500 ETF jumps 2%") == ()
    assert build_ontology().resolve("PSQ Holdings Inc names a new board member") == (
        resolve_exact("PSQH"),
    )


def test_every_configured_symbol_has_ontology_entry() -> None:
    """I3: no ``ontology_gap`` in ``CORE_UNIVERSE ⊕ HEDGE_UNIVERSE`` (fail CI)."""
    expected_class = {
        "AAPL": "equity",
        "MSFT": "equity",
        "BTC/USD": "crypto",
        "ETH/USD": "crypto",
        "SH": "etf",
        "PSQ": "etf",
        "BITI": "etf",
        "SARK": "etf",
        "SETH": "etf",
        "RWM": "etf",
        "DOG": "etf",
    }
    symbols = tuple(config.CORE_UNIVERSE) + tuple(config.HEDGE_UNIVERSE)

    gaps: list[str] = []
    for symbol in symbols:
        asset_class = expected_class.get(symbol)
        if asset_class is None:
            gaps.append(f"ontology_gap:{symbol}:no expected asset class")
            continue
        try:
            entity = resolve_exact(symbol, asset_class=asset_class)
        except OntologyError as exc:
            gaps.append(f"ontology_gap:{symbol}:{exc}")
            continue
        if entity.asset_class != asset_class:
            gaps.append(
                f"ontology_gap:{symbol}:class {entity.asset_class} != {asset_class}"
            )

    assert gaps == [], f"configured universe not covered: {gaps}"
    # Coverage is proven for every configured symbol, not just the hedge list.
    assert len(symbols) == 11


def test_driver_map_covers_duration_and_credit_etfs() -> None:
    """Required ETF driver seed, incl. the DGS-anchored rate drivers."""
    duration_credit = {
        "etf:US:TLT": {("rates:us10y", -1, 1.0), ("rates:real10y", -1, 0.8)},
        "etf:US:IEF": {("rates:us10y", -1, 1.0), ("rates:real10y", -1, 0.8)},
        "etf:US:LQD": {("credit:ig_oas", -1, 0.9), ("rates:us10y", -1, 0.6)},
        "etf:US:HYG": {("credit:hy_oas", -1, 1.0), ("equity:spx", 1, 0.3)},
        "etf:US:SGOV": {("rates:us3m", 1, 0.9)},
    }
    seen_driver_ids: set[str] = set()
    for entity_id, expected in duration_credit.items():
        links = driver_exposure(entity_id)
        actual = {(link.driver_id, link.sign, link.weight) for link in links}
        assert actual == expected, entity_id
        seen_driver_ids.update(link.driver_id for link in links)

    # "DGS links": the DGS-family FRED rate drivers (DGS10 / DGS3MO) and their
    # credit counterparts must be wired, per the spec test row.
    assert {"rates:us10y", "rates:us3m", "credit:ig_oas", "credit:hy_oas"} <= (
        seen_driver_ids
    )


def test_ontology_version_is_stable_and_persisted(tmp_path: Path) -> None:
    """The version string is stable and survives into stored events (I4/I5)."""
    assert ONTOLOGY_VERSION == "1.0.0"
    assert ontology.DEFAULT_ONTOLOGY.ontology_version == ONTOLOGY_VERSION

    entity = resolve_exact("PSQ")
    event_time = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)
    available_at = event_time + timedelta(minutes=1)
    raw = {
        "natural_key": "w3-02-ontology-version",
        "entity_id": entity.entity_id,
        "note": "ontology version persistence proof",
    }
    event = ontology_event(
        raw=raw,
        entity_ids=(entity.entity_id,),
        event_time=event_time,
        available_at=available_at,
    )
    store = IntelStore(tmp_path / "intel.db")
    assert store.append([event]) == 1
    (fetched,) = store.events_as_of(available_at + timedelta(seconds=1))
    assert event.ontology_version == ONTOLOGY_VERSION
    assert fetched.ontology_version == ONTOLOGY_VERSION
    assert fetched.entity_ids == (entity.entity_id,)


# ---------------------------------------------------------------------------
# Negative cases: collisions, guessing and unknown symbols
# ---------------------------------------------------------------------------


def test_unknown_symbols_are_rejected_never_created() -> None:
    """I5: nothing is auto-created by ticker concatenation or guessing."""
    before = len(ontology.DEFAULT_ONTOLOGY.entities)
    with pytest.raises(NoCanonicalEntity):
        resolve_exact("ZZZZ")
    with pytest.raises(NoCanonicalEntity):
        resolve_exact("PSQH2")
    assert resolve("Northwind Traders posts a record quarter") == ()
    assert len(ontology.DEFAULT_ONTOLOGY.entities) == before


def test_foreign_name_with_hint_is_rejected_not_guessed() -> None:
    """Bare ticker hint + foreign name in text => ``NoCanonicalEntity``."""
    with pytest.raises(NoCanonicalEntity):
        resolve("Microsoft beats estimates", ticker_hint="PSQ")
    with pytest.raises(NoCanonicalEntity):
        resolve("PSQ Holdings and PSQ both traded heavily", ticker_hint="PSQ")
    # The hinted entity itself resolves fine.
    assert resolve("PSQ Holdings names a new CEO", ticker_hint="PSQH") == (
        resolve_exact("PSQH"),
    )


def test_ambiguous_ticker_resolves_with_hint_plus_class_or_alias() -> None:
    sh = resolve_exact("SH", asset_class="etf")
    # Class-qualified hint (inline class or full entity id) pins.
    assert resolve("SH", ticker_hint="etf:SH") == (sh,)
    assert resolve("SH", ticker_hint="etf:US:SH") == (sh,)
    # Spec rule: ticker_hint + asset class pins.
    assert resolve("SH", ticker_hint="SH", asset_class="etf") == (sh,)
    # A disambiguating alias in the text needs no hint at all.
    assert resolve("ProShares Short S&P500 edges higher") == (sh,)
    # Alias in the text even satisfies a bare hint.
    assert resolve("ProShares Short S&P500 (SH) edges higher", ticker_hint="SH") == (
        sh,
    )


def test_bare_hint_or_asset_class_alone_never_pins_ambiguous() -> None:
    """Regression (reviewer FAIL): bare ``SH`` hint without asset_class passed."""
    for text in ("SH", "SH moves with the market"):
        with pytest.raises(AmbiguousEntity):
            resolve(text, ticker_hint="SH")
        with pytest.raises(AmbiguousEntity):
            resolve(text, ticker_hint="DOG")  # wrong bare hint is no pin either
        with pytest.raises(AmbiguousEntity):
            resolve(text, asset_class="etf")  # class alone is not a licence
    for ticker in ("SH", "DOG"):
        with pytest.raises(AmbiguousEntity):
            resolve(ticker, ticker_hint=ticker)


def test_common_word_never_resolves_to_ticker_entity() -> None:
    """``dog`` / ``all`` / ``key`` in prose are never ticker evidence."""
    assert resolve("dog owners rejoice in the park") == ()
    assert resolve("all hands on deck for the key meeting") == ()
    assert resolve("the mo of the market") == ()


def test_bare_ambiguous_tokens_are_never_silently_dropped() -> None:
    """Regression (reviewer FAIL): AI/MO/ALL/KEY returned () instead of raising."""
    for text in ("AI", "MO", "ALL", "KEY", "AI stocks rally on hype", "the ALL board meets"):
        with pytest.raises(AmbiguousEntity):
            resolve(text)
    # Lowercase prose stays empty (never ticker evidence) -- the uppercase
    # token rule is what makes these tokens ticker evidence at all.
    assert resolve("dog owners rejoice in the park") == ()
    # A hint cannot fabricate an entity for a ticker the registry does not know.
    with pytest.raises(NoCanonicalEntity):
        resolve("AI stocks rally", ticker_hint="AI")


def test_embedded_ticker_without_canonical_alias_is_rejected() -> None:
    """Regression (reviewer FAIL): 'PSQ Ventures …' silently resolved to the ETF."""
    psq = resolve_exact("PSQ")
    for text in (
        "PSQ Ventures announces acquisition",
        "Yesterday PSQ Ventures filed to go public",
        "PSQ Ventures Inc beats estimates",
        "PSQ-Ventures announces acquisition",  # round-2 bypass: hyphen gluing
        "PSQ ventures announces acquisition",  # round-2 bypass: lowercase gluing
        "PSQ, up 2% today",  # bare ticker inside free text is never enough
    ):
        with pytest.raises(NoCanonicalEntity):
            resolve(text)
        with pytest.raises(NoCanonicalEntity):
            resolve(text, ticker_hint="PSQ")  # a hint never overrides the name shape
    # Only the full-string ticker or canonical name/alias evidence resolves.
    assert resolve("PSQ") == (psq,)
    assert resolve("PSQ Holdings announces acquisition") == (resolve_exact("PSQH"),)
    # ... and a known alias that contains the ticker still resolves normally.
    assert resolve("ProShares Short QQQ rises") == (psq,)


def test_resolve_exact_asset_class_disambiguation() -> None:
    sh = resolve_exact("SH", asset_class="etf")
    assert sh.entity_id == "etf:US:SH"
    # The strict exact lookup demands the class for ambiguous tickers.
    with pytest.raises(AmbiguousEntity):
        resolve_exact("SH")
    with pytest.raises(AmbiguousEntity):
        resolve_exact("dog")
    with pytest.raises(NoCanonicalEntity):
        resolve_exact("SH", asset_class="equity")
    with pytest.raises(OntologyError):
        resolve_exact("SH", asset_class="bogus")
    with pytest.raises(OntologyError):
        resolve_exact("   ")


# ---------------------------------------------------------------------------
# I2 determinism + constructor validation (no bypass)
# ---------------------------------------------------------------------------


def test_resolution_is_deterministic() -> None:
    text = "Microsoft and MSFT rose while PSQ Holdings and ProShares Short QQQ diverged"
    first = resolve(text)
    assert [entity.entity_id for entity in first] == [
        "equity:US:MSFT",
        "equity:US:PSQH",
        "etf:US:PSQ",
    ]
    assert resolve(text) == first
    assert resolve(text) == first
    # A rebuilt ontology (fresh seed order) answers identically.
    assert build_ontology().resolve(text) == first


def test_direct_constructor_runs_full_validation() -> None:
    """Regression (reviewer FAIL): the public constructor bypassed validation."""
    dup_a = _double_entity(
        "equity:XX:TESTA", "ZZTS", "Test Double Alpha Holdings", aliases=("Dup Name",)
    )
    dup_b = _double_entity(
        "equity:YY:TESTB", "ZZTS", "Test Double Beta Industries", aliases=("dup name",)
    )
    # Duplicate alias surfaces across entities are refused at construction.
    with pytest.raises(OntologyIntegrityError):
        Ontology((dup_a, dup_b))
    # Duplicate aliases inside one entity are refused too.
    with pytest.raises(OntologyIntegrityError):
        Ontology(
            (_double_entity("equity:XX:TESTC", None, "Twin Names", aliases=("Same", "same")),)
        )
    # Duplicate entity ids are refused (no first/last-write-wins).
    with pytest.raises(OntologyIntegrityError):
        Ontology((dup_a, replace(dup_a, legal_name="Other Name Co")))
    # All-zero CIK strings are refused at construction as well.
    with pytest.raises(OntologyIntegrityError):
        Ontology((_double_entity("equity:XX:TESTD", "ZZZR", "Zero Cik Co", cik="0000000000"),))
    # Non-entity members are refused.
    with pytest.raises(OntologyIntegrityError):
        Ontology((dup_a, "not-an-entity"))  # type: ignore[arg-type]

    # Ordering is deterministic: input order never changes identity or results.
    a = _double_entity("equity:XX:AAAA", "ZZAA", "Zed Alpha Arms")
    b = _double_entity("equity:XX:BBBB", "ZZBB", "Zed Beta Batteries")
    forward = Ontology((a, b))
    backward = Ontology((b, a))
    assert forward.entities == backward.entities
    # Canonical names (not bare embedded tickers) keep the probe about
    # ordering only -- bare ticker evidence rule is tested separately.
    assert forward.resolve("Zed Beta Batteries and Zed Alpha Arms") == backward.resolve(
        "Zed Beta Batteries and Zed Alpha Arms"
    )


def test_binding_version_fingerprint_separates_custom_ontologies() -> None:
    """Regression (reviewer FAIL): changed weights shared the 1.0.0 version."""
    assert ontology.DEFAULT_ONTOLOGY.ontology_version == ONTOLOGY_VERSION

    fat = _double_entity(
        "macro:US:ZZMAC",
        None,
        "Test Double Macro Driver",
        asset_class="macro",
        driver_links=(DriverLink("rates:us10y", -1, 0.9, "test double weight 0.9"),),
    )
    thin = replace(
        fat,
        driver_links=(DriverLink("rates:us10y", -1, 0.8, "test double weight 0.8"),),
    )
    custom_fat = build_ontology(extra_entities=(fat,))
    custom_thin = build_ontology(extra_entities=(thin,))

    # Changed driver weights can never share a version -- with each other or
    # with the canonical seed.
    assert custom_fat.ontology_version != custom_thin.ontology_version
    assert custom_fat.ontology_version != ONTOLOGY_VERSION
    assert custom_thin.ontology_version != ONTOLOGY_VERSION
    assert custom_fat.ontology_version.startswith(ONTOLOGY_VERSION + "+")
    # Deterministic: equal content re-binds to the same qualified version.
    assert (
        build_ontology(extra_entities=(fat,)).ontology_version
        == custom_fat.ontology_version
    )
    # Injected identity data is content too (a CIK binding is a real change).
    injected = build_ontology(
        company_tickers={
            "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}
        }
    )
    assert injected.ontology_version != ONTOLOGY_VERSION
    assert injected.ontology_version.startswith(ONTOLOGY_VERSION + "+")


# ---------------------------------------------------------------------------
# CIK authority: sourced mapping/evidence only, never invented
# ---------------------------------------------------------------------------


def test_cik_comes_from_mapping_or_bundled_evidence_only() -> None:
    mapping = load_company_tickers(SYNTHETIC_EXAMPLE)
    assert {ticker: row.cik for ticker, row in mapping.items()} == {
        "AAPL": "0000320193",
        "MSFT": "0000789019",
    }
    # Source title + provenance survive the loader (round-2 gap 5).
    assert mapping["AAPL"].titles == ("Apple Inc.",)
    assert mapping["MSFT"].titles == ("Microsoft Corp",)
    assert all(row.source for row in mapping.values())

    built = build_ontology(company_tickers=mapping)
    assert built.resolve_exact("AAPL").cik == "0000320193"
    assert built.resolve_exact("MSFT").cik == "0000789019"
    # Tickers absent from every source keep a fail-closed None -- never invented.
    assert built.resolve_exact("TLT").cik is None
    assert built.resolve_exact("GLD").cik is None
    # The bundled evidence CIKs are not clobbered by an unrelated mapping.
    assert built.resolve_exact("PSQ").cik == REAL_CIK_PROSHARES_TRUST
    assert built.resolve_exact("PSQH").cik == REAL_CIK_PSQ_HOLDINGS
    # CIK is authoritative: reverse lookups go through the sourced values.
    assert built.entity_by_cik("0000320193").ticker == "AAPL"
    assert built.entity_by_cik(789019).ticker == "MSFT"
    with pytest.raises(NoCanonicalEntity):
        built.entity_by_cik("0000000042")
    with pytest.raises(OntologyError):
        built.entity_by_cik("123")


def test_only_evidence_backed_ciks_are_set_by_default() -> None:
    allowed = {
        "etf:US:PSQ": REAL_CIK_PROSHARES_TRUST,
        "etf:US:SH": REAL_CIK_PROSHARES_TRUST,
        "etf:US:DOG": REAL_CIK_PROSHARES_TRUST,
        "etf:US:RWM": REAL_CIK_PROSHARES_TRUST,
        "equity:US:PSQH": REAL_CIK_PSQ_HOLDINGS,
    }
    for entity in ontology.DEFAULT_ONTOLOGY.entities:
        assert entity.cik == allowed.get(entity.entity_id), entity.entity_id
    # AAPL/MSFT are NOT evidence-covered: the synthetic example is not authority.
    assert build_ontology().resolve_exact("AAPL").cik is None
    assert build_ontology().resolve_exact("MSFT").cik is None


def test_cik_mapping_is_fail_closed_on_bad_data() -> None:
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers({"0": {"cik_str": "not-a-cik", "ticker": "AAPL", "title": "Apple Inc."}})
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers({"0": {"cik_str": True, "ticker": "AAPL", "title": "Apple Inc."}})
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers({"0": {"cik_str": 320193, "ticker": "AAPL"}})  # title missing
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers({"0": {"cik_str": 320193, "ticker": "AAPL", "title": "   "}})
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers(
            {
                "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
                "1": {"cik_str": 789019, "ticker": "AAPL", "title": "Apple Inc."},
            }
        )
    with pytest.raises(OntologyIntegrityError):
        build_ontology(company_tickers={"AAPL": "123"})
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers(["not", "the", "official", "shape"])


def test_zero_cik_is_rejected_everywhere() -> None:
    """Regression (reviewer FAIL): the all-zero string CIK was accepted."""
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers(
            {"0": {"cik_str": 0, "ticker": "AAPL", "title": "Apple Inc."}}
        )
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers(
            {"0": {"cik_str": "0000000000", "ticker": "AAPL", "title": "Apple Inc."}}
        )
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            company_tickers={
                "0": {"cik_str": 0, "ticker": "AAPL", "title": "Apple Inc."}
            }
        )
    with pytest.raises(OntologyIntegrityError):
        Ontology((_double_entity("equity:XX:ZERO", "ZZZ0", "Zero Cik Co", cik="0000000000"),))
    with pytest.raises(OntologyError):
        ontology.DEFAULT_ONTOLOGY.entity_by_cik("0000000000")


def test_extra_entity_cik_requires_authoritative_source() -> None:
    """Regression (reviewer FAIL): arbitrary extra_entities CIKs were trusted."""
    sourced = _double_entity("equity:XX:ZZTL", "ZZTL", "Test Double Zinc Co")
    unsourced = replace(sourced, cik=DOUBLE_CIK_A)
    with pytest.raises(OntologyIntegrityError):
        build_ontology(extra_entities=(unsourced,))
    # A CIK corroborated by an injected official source is accepted.
    def zrow(cik: str) -> dict:
        return {
            "0": {
                "cik_str": int(cik),
                "ticker": "ZZTL",
                "title": "Test Double Zinc Co",
            }
        }

    built = build_ontology(company_tickers=zrow(DOUBLE_CIK_A), extra_entities=(unsourced,))
    assert built.resolve_exact("ZZTL").cik == DOUBLE_CIK_A
    # And a conflicting source is refused, not silently overridden.
    with pytest.raises(OntologyIntegrityError):
        build_ontology(company_tickers=zrow(DOUBLE_CIK_B), extra_entities=(unsourced,))


def test_mapping_issuer_title_must_match_entity() -> None:
    """Regression (reviewer FAIL): the mapping row title was ignored."""
    # The row title names a different issuer than the entity with that ticker.
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            company_tickers={
                "0": {"cik_str": 1847064, "ticker": "PSQ", "title": "PSQ Holdings Inc"}
            }
        )
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            company_tickers={
                "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Microsoft Corp"}
            }
        )
    # Matching titles bind fine (punctuation/Inc-suffix differences allowed).
    built = build_ontology(
        company_tickers={
            "0": {"cik_str": 1174610, "ticker": "PSQ", "title": "ProShares Short QQQ"},
            "1": {"cik_str": 1847064, "ticker": "PSQH", "title": "PSQ Holdings Inc"},
        }
    )
    assert built.resolve_exact("PSQ").cik == REAL_CIK_PROSHARES_TRUST
    assert built.resolve_exact("PSQH").cik == REAL_CIK_PSQ_HOLDINGS


def test_normalized_mapping_key_collisions_fail_closed() -> None:
    """Regression (reviewer FAIL): normalised Alpaca keys collided last-write-wins."""
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            alpaca_asset_names={"PSQ": "Name One Fund", "psq": "Name Two Fund"}
        )
    with pytest.raises(OntologyIntegrityError):
        build_ontology(alpaca_asset_names={"PSQ": "Same Name", "psq ": "Same Name"})
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            company_tickers={
                "0": {
                    "cik_str": 1174610,
                    "ticker": "PSQ",
                    "title": "ProShares Short QQQ",
                },
                "1": {
                    "cik_str": 1174610,
                    "ticker": "psq ",
                    "title": "ProShares Short QQQ",
                },
            }
        )


# ---------------------------------------------------------------------------
# Never-merge integrity (names, CIKs, shared tickers) + share-class rule
# ---------------------------------------------------------------------------


def test_two_entities_never_merge_but_etf_share_classes_may_share_a_cik() -> None:
    # Name surfaces are globally unique across entities (case-insensitive).
    seen: dict[str, str] = {}
    for entity in ontology.DEFAULT_ONTOLOGY.entities:
        for surface in (entity.legal_name, *entity.aliases):
            key = surface.casefold()
            owner = seen.get(key)
            # Uniqueness is cross-entity: one surface never names two entities.
            assert owner in (None, entity.entity_id), (surface, owner, entity.entity_id)
            seen[key] = entity.entity_id

    # CIK identifies the REGISTRANT: ETF share classes of one trust legitimately
    # share it (SEC evidence: PSQ/SH/DOG/RWM all under CIK 0001174610), and the
    # ticker+series pair identifies the ETF.  The default registry proves it.
    default = ontology.DEFAULT_ONTOLOGY
    for ticker in ("PSQ", "SH", "DOG", "RWM"):
        assert default.resolve_exact(ticker, asset_class="etf").cik == (
            REAL_CIK_PROSHARES_TRUST
        )
    # A registrant CIK reverse lookup is therefore ambiguous by design and
    # never guessed.
    with pytest.raises(AmbiguousEntity):
        default.entity_by_cik(REAL_CIK_PROSHARES_TRUST)
    assert {e.ticker for e in default.entities_by_cik(REAL_CIK_PROSHARES_TRUST)} == {
        "PSQ",
        "SH",
        "DOG",
        "RWM",
    }

    # Outside the ETF share-class case a shared CIK is still a merge hazard and
    # refused: two equities never share one, and an equity never shares with an
    # ETF (that is exactly the PSQ/PSQH confusion the spec forbids).
    eq_a = _double_entity("equity:XX:TESTA", "ZZEA", "Test Double Alpha Holdings")
    eq_b = _double_entity("equity:YY:TESTB", "ZZEB", "Test Double Beta Industries")
    etf_c = _double_entity(
        "etf:XX:TESTC", "ZZEF", "Test Double Gamma Fund", asset_class="etf"
    )
    def rows(*pairs: tuple[str, str, str]) -> dict:
        return {
            str(i): {"cik_str": int(cik), "ticker": ticker, "title": title}
            for i, (ticker, cik, title) in enumerate(pairs)
        }

    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            company_tickers=rows(
                ("ZZEA", DOUBLE_CIK_A, "Test Double Alpha Holdings"),
                ("ZZEB", DOUBLE_CIK_A, "Test Double Beta Industries"),
            ),
            extra_entities=(eq_a, eq_b),
        )
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            company_tickers=rows(
                ("ZZEA", DOUBLE_CIK_A, "Test Double Alpha Holdings"),
                ("ZZEF", DOUBLE_CIK_A, "Test Double Gamma Fund"),
            ),
            extra_entities=(eq_a, etf_c),
        )


def test_shared_ticker_never_guessed_requires_pinning() -> None:
    """Registry-level ticker collisions need a pin; nothing is guessed."""
    double_a = _double_entity(
        "equity:XX:TESTA", "ZZTS", "Test Double Alpha Holdings"
    )
    double_b = _double_entity(
        "equity:YY:TESTB", "ZZTS", "Test Double Beta Industries"
    )
    built = build_ontology(extra_entities=(double_a, double_b))

    with pytest.raises(AmbiguousEntity):
        built.resolve("ZZTS")
    with pytest.raises(AmbiguousEntity):
        built.resolve("ZZTS", ticker_hint="ZZTS")
    with pytest.raises(AmbiguousEntity):
        built.resolve_exact("ZZTS", asset_class="equity")
    assert built.resolve("ZZTS", ticker_hint="equity:XX:TESTA") == (double_a,)
    with pytest.raises(NoCanonicalEntity):
        built.resolve_exact("ZZTS", asset_class="crypto")


def test_alpaca_name_conflict_fails_closed() -> None:
    with pytest.raises(OntologyIntegrityError):
        build_ontology(alpaca_asset_names={"PSQ": "PSQ Holdings"})
    with pytest.raises(OntologyIntegrityError):
        build_ontology(alpaca_asset_names={"ZZZZ": "Some Unrelated Name"})


# ---------------------------------------------------------------------------
# Driver data + fail-closed driver lookups
# ---------------------------------------------------------------------------


def test_driver_links_are_data_and_valid() -> None:
    checked = 0
    for entity in ontology.DEFAULT_ONTOLOGY.entities:
        for link in entity.driver_links:
            assert link.sign in (-1, 1)
            assert 0.0 < link.weight <= 1.0
            assert link.rationale.strip()
            checked += 1
    assert checked >= 16  # every row of the required seed table

    with pytest.raises(NoCanonicalEntity):
        driver_exposure("etf:US:NOTREAL")
    # Entities without macro drivers expose an empty tuple, never a guess.
    assert driver_exposure("equity:US:AAPL") == ()


# ---------------------------------------------------------------------------
# Fixture provenance: honest synthetic example + traceable SEC evidence
# ---------------------------------------------------------------------------


def test_company_tickers_example_fixture_is_explicitly_synthetic() -> None:
    """Regression (reviewer FAIL): the 'official' fixture was transcribed from mocks."""
    payload = json.loads(SYNTHETIC_EXAMPLE.read_text(encoding="utf-8"))
    assert set(payload) == {"0", "1"}
    for row in payload.values():
        assert set(row) == {"cik_str", "ticker", "title"}
        assert isinstance(row["cik_str"], int)
    provenance = SYNTHETIC_PROVENANCE.read_text(encoding="utf-8").lower()
    # The file name and the provenance both say SYNTHETIC; no authority claimed.
    assert "synthetic" in SYNTHETIC_EXAMPLE.name
    assert "synthetic test data" in provenance
    assert "no authority" in provenance
    assert "transcribed from mocks" in provenance
    # Unsupported authority claims are gone.
    assert "hand-checked extract" not in provenance


def test_sec_fund_metadata_evidence_is_traceable() -> None:
    """Real CIK evidence: source URLs, check date, extracts (not API responses)."""
    rows = load_sec_fund_metadata(EVIDENCE)
    assert rows["PSQ"].registrant_cik == REAL_CIK_PROSHARES_TRUST
    assert rows["SH"].registrant_cik == REAL_CIK_PROSHARES_TRUST
    assert rows["DOG"].registrant_cik == REAL_CIK_PROSHARES_TRUST
    assert rows["RWM"].registrant_cik == REAL_CIK_PROSHARES_TRUST
    assert rows["PSQH"].registrant_cik == REAL_CIK_PSQ_HOLDINGS
    assert rows["PSQ"].series_id == "S000006831"
    assert rows["PSQ"].class_id == "C000018469"
    assert rows["PSQ"].series_name == "ProShares Short QQQ"

    # ticker + series/class identifies the ETF share class: the identity keys
    # are pairwise distinct even though the trust CIK is shared.
    keys = {(row.ticker, row.series_id, row.class_id) for row in rows.values()}
    assert len(keys) == len(rows)

    payload = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    assert "NOT raw API responses" in payload["label"]
    checked_at = datetime.fromisoformat(
        payload["checked_at_utc"].replace("Z", "+00:00")
    )
    assert checked_at.tzinfo is not None  # a real, timezone-qualified check date
    for source in payload["sources"]:
        assert source["source_url"].startswith("https://www.sec.gov/Archives/")
        assert source["excerpt"].strip()
        datetime.strptime(source["filed"], "%Y-%m-%d")
    provenance = EVIDENCE_PROVENANCE.read_text(encoding="utf-8")
    assert "https://www.sec.gov/Archives/edgar/data/1174610/" in provenance
    assert "0001847064" in provenance

    # The canonical seed CIKs exactly match the evidence fixture.
    default = ontology.DEFAULT_ONTOLOGY
    for ticker, row in rows.items():
        entity = default.resolve_exact(
            ticker, asset_class="etf" if ticker in AMBIGUOUS_TICKERS else None
        )
        assert entity.cik == row.registrant_cik, ticker

    # Injecting the evidence again is idempotent, and a CIK that conflicts
    # with the bundled evidence is refused rather than silently bound.
    assert (
        build_ontology(sec_fund_metadata=EVIDENCE).resolve_exact("PSQ").cik
        == REAL_CIK_PROSHARES_TRUST
    )
    bad = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    bad["share_classes"][0]["registrant_cik"] = "0001847064"
    with pytest.raises(OntologyIntegrityError):
        build_ontology(sec_fund_metadata=bad)


def test_sec_fund_metadata_loader_is_fail_closed() -> None:
    good_row = {
        "ticker": "PSQ",
        "registrant_title": "PROSHARES TRUST",
        "registrant_cik": "0001174610",
        "series_id": "S000006831",
        "class_id": "C000018469",
        "series_name": "ProShares Short QQQ",
        "source_url": "https://www.sec.gov/Archives/edgar/data/1174610/0001752724-25-186802-index.htm",
        "filed": "2025-08-13",
    }
    def payload(*rows: dict) -> dict:
        return {
            "label": "hand-transcribed extracts, NOT raw API responses",
            "checked_at_utc": "2026-10-28T04:22:37Z",
            "share_classes": list(rows),
        }

    # The provenance envelope itself is mandatory (label + check date).
    with pytest.raises(OntologyIntegrityError):
        load_sec_fund_metadata({"share_classes": [dict(good_row)]})
    with pytest.raises(OntologyIntegrityError):
        load_sec_fund_metadata(
            {"label": "x", "checked_at_utc": "not-a-date", "share_classes": [dict(good_row)]}
        )
    for mutate in (
        lambda row: row.pop("ticker"),
        lambda row: row.update(registrant_cik="0000000000"),
        lambda row: row.update(registrant_cik="123"),
        lambda row: row.update(source_url="https://example.com/evil"),
        lambda row: row.update(filed="13/42/2025"),
        lambda row: row.update(ticker=""),  # type: ignore[dict-item]
    ):
        row = dict(good_row)
        mutate(row)
        with pytest.raises(OntologyIntegrityError):
            load_sec_fund_metadata(payload(row))
    # One series id never belongs to two tickers (ticker+series identifies the ETF).
    twin = dict(good_row, ticker="SH")
    with pytest.raises(OntologyIntegrityError):
        load_sec_fund_metadata(payload(dict(good_row), twin))
    # Duplicate ticker rows are refused, never last-write-wins.
    with pytest.raises(OntologyIntegrityError):
        load_sec_fund_metadata(
            payload(dict(good_row), dict(good_row, class_id="C000018500"))
        )


# ---------------------------------------------------------------------------
# Round-2 reviewer FAIL regressions: alternate paths, same stated invariants
# ---------------------------------------------------------------------------


def test_direct_constructor_requires_validated_cik_evidence() -> None:
    """Round-2 gap 1 / round-3 gap 1: no row, caller-made or otherwise,
    self-certifies a CIK -- trust is compared against the official captured
    identities, never a caller string."""
    # 1. Arbitrary caller strings are refused at row construction: the old
    #    ``"sec.gov filing-index"`` label (a nominal trust flag under another
    #    name) and any other free string are not acquisition sources.
    with pytest.raises(OntologyIntegrityError):
        CikEvidence("FAKE", "9990000001", "sec.gov filing-index", ("Fake Industries",))
    with pytest.raises(OntologyIntegrityError):
        CikEvidence("FAKE", "9990000001", "totally arbitrary string", ("Fake Industries",))
    # 2. Missing issuer titles are refused (the identity binding is mandatory).
    with pytest.raises(OntologyIntegrityError):
        CikEvidence("FAKE", "9990000001", ontology._COMPANY_TICKERS_SOURCE, ())
    # 3. Even well-formed content cannot self-attest: rows are minted at the
    #    acquisition boundary (the validated loaders / bundled capture), so a
    #    hand-built row -- with a plausible sec.gov URL and a matching name --
    #    is still refused.
    with pytest.raises(OntologyIntegrityError):
        CikEvidence(
            "FAKE",
            "9990000001",
            "https://www.sec.gov/Archives/edgar/data/1/1/1-index.htm",
            ("Fake Industries",),
        )

    fake = _double_entity("equity:XX:FAKE", "FAKE", "Fake Industries", cik=DOUBLE_CIK_A)
    # 4. A CIK with no binding is refused, and a row for another ticker never
    #    vouches.
    with pytest.raises(OntologyIntegrityError):
        Ontology((fake,))
    other = load_company_tickers(
        {"0": {"cik_str": int(DOUBLE_CIK_A), "ticker": "OTHER", "title": "Fake Industries"}}
    )
    with pytest.raises(OntologyIntegrityError):
        Ontology((fake,), cik_evidence=other)
    # 5. Even loader-minted rows cannot introduce a new identity through the
    #    public constructor: it binds only the approved offline captured
    #    identities and compares every row against them (honest limitation;
    #    the controlled official-injection seam is build_ontology).
    minted = load_company_tickers(
        {"0": {"cik_str": int(DOUBLE_CIK_A), "ticker": "FAKE", "title": "Fake Industries"}}
    )
    with pytest.raises(OntologyIntegrityError):
        Ontology((fake,), cik_evidence=minted)
    # 6. The known ticker + CIK pair is bound to its captured name: it can
    #    never be reused with an arbitrary fake legal_name (the bundled rows
    #    carry names -- registrant vs individual ETF series distinct).
    for entity_id, ticker, name, cls, cik in (
        ("etf:US:PSQ", "PSQ", "Totally Fake Fund LLC", "etf", REAL_CIK_PROSHARES_TRUST),
        ("equity:US:PSQH", "PSQH", "Totally Fake Fund LLC", "equity", REAL_CIK_PSQ_HOLDINGS),
    ):
        with pytest.raises(OntologyIntegrityError):
            Ontology(
                (_double_entity(entity_id, ticker, name, asset_class=cls, cik=cik),)
            )
    # 7. The controlled official-injection seam remains: the same minted row
    #    binds through build_ontology's acquisition boundary (D-008 test
    #    double for seam mechanics, not an identity claim).
    built = build_ontology(company_tickers=minted, extra_entities=(fake,))
    assert built.resolve_exact("FAKE").cik == DOUBLE_CIK_A
    # 8. Corroborating rows that agree with the captured identities are fine:
    #    the constructor compares, it does not blindly trust.
    corroborated = Ontology(
        ontology._seed_entities(),
        cik_evidence=load_company_tickers(
            {
                "0": {
                    "cik_str": 1174610,
                    "ticker": "PSQ",
                    "title": "ProShares Short QQQ",
                }
            }
        ),
    )
    assert corroborated.resolve_exact("PSQ").cik == REAL_CIK_PROSHARES_TRUST
    # 9. There is no nominal "verified=True" trust flag to skip the binding.
    with pytest.raises(TypeError):
        Ontology((fake,), verified=True)  # type: ignore[call-arg]
    # 10. Seeds keep working through the bundled captured identities.
    assert (
        Ontology(ontology._seed_entities()).resolve_exact("PSQ").cik
        == REAL_CIK_PROSHARES_TRUST
    )


def test_bundled_identity_rows_carry_registrant_and_series_names() -> None:
    """Round-3 gap 1: bundled rows carry issuer identity, never bare CIKs."""
    rows = {row.ticker: row for row in ontology._bundled_evidence()}
    assert set(rows) == {"PSQ", "SH", "DOG", "RWM", "PSQH"}
    # Registrant identity (captured) is distinct from the individual ETF
    # series names: the trust name never names a share class.
    assert rows["PSQ"].registrant_titles == ("PROSHARES TRUST",)
    assert rows["PSQH"].registrant_titles == ("PSQ Holdings Inc",)
    assert rows["PSQ"].titles == ("ProShares Short QQQ",)
    assert rows["SH"].titles == ("ProShares Short S&P500",)
    assert rows["DOG"].titles == ("ProShares Short Dow30",)
    assert rows["RWM"].titles == ("ProShares Short Russell2000",)
    for ticker in ("PSQ", "SH", "DOG", "RWM"):
        assert "PROSHARES TRUST" not in rows[ticker].titles
        assert rows[ticker].series_id is not None
        assert rows[ticker].class_id is not None
    # Every bundled row names its identity -- no title-less row exists.
    assert all(row.titles for row in rows.values())
    # The captured series ids are the documented ticker + series identity.
    assert (rows["PSQ"].series_id, rows["PSQ"].class_id) == ("S000006831", "C000018469")


def test_registrant_title_checked_against_registrant_binding() -> None:
    """Round-3 gap 2: a conflicting registrant never hides behind a correct
    series/issuer title; each title is checked against its own binding."""

    def fund_row(**overrides: object) -> dict:
        row: dict = {
            "ticker": "PSQ",
            "registrant_title": "PROSHARES TRUST",
            "registrant_cik": "0001174610",
            "series_id": "S000006831",
            "class_id": "C000018469",
            "series_name": "ProShares Short QQQ",
            "source_url": "https://www.sec.gov/Archives/edgar/data/1174610/0001752724-25-186802-index.htm",
            "filed": "2025-08-13",
        }
        row.update(overrides)
        return row

    def payload(*rows: dict) -> dict:
        return {
            "label": "hand-transcribed extracts, NOT raw API responses",
            "checked_at_utc": "2026-10-28T04:22:37Z",
            "share_classes": list(rows),
        }

    company = {
        "0": {"cik_str": 1174610, "ticker": "PSQ", "title": "ProShares Short QQQ"}
    }
    # Correct company title + correct series name, conflicting registrant:
    # rejected -- the registrant check fires even when everything else agrees.
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            company_tickers=company,
            sec_fund_metadata=payload(fund_row(registrant_title="PSQ Holdings Inc")),
        )
    # Issuer row variant: the registrant title must match its captured binding.
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            sec_fund_metadata=payload(
                fund_row(
                    ticker="PSQH",
                    registrant_title="PROSHARES TRUST",
                    registrant_cik="0001847064",
                    series_id=None,
                    class_id=None,
                    series_name=None,
                    source_url="https://www.sec.gov/Archives/edgar/data/0001847064/000121390024091268/0001213900-24-091268-index.htm",
                    filed="2024-10-22",
                )
            )
        )
    # A registrant title is never accepted in the series slot either: it names
    # the trust, not the share-class entity (bindings stay distinct).
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            sec_fund_metadata=payload(
                fund_row(series_name=None, series_id=None, class_id=None)
            )
        )
    # The correctly bound combination still works.
    assert (
        build_ontology(
            company_tickers=company,
            sec_fund_metadata=payload(fund_row()),
        ).resolve_exact("PSQ").cik
        == REAL_CIK_PROSHARES_TRUST
    )


def test_missing_series_name_requires_verified_series_identity() -> None:
    """Round-3 gap 2: a missing series name binds only with the explicit
    verified captured series identity -- never on an unverified series id."""
    # The captured SH/DOG/RWM rows carry series ids but no series name: they
    # bind exactly through their verified captured series identities.
    built = build_ontology(sec_fund_metadata=EVIDENCE)
    for ticker in ("SH", "DOG", "RWM"):
        assert (
            built.resolve_exact(ticker, asset_class="etf").cik
            == REAL_CIK_PROSHARES_TRUST
        )

    # An unverified series id never binds without a captured series name.
    payload = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    for row in payload["share_classes"]:
        if row["ticker"] == "SH":
            row["series_id"] = "S999999999"
            row["class_id"] = "C999999999"
    with pytest.raises(OntologyIntegrityError):
        build_ontology(sec_fund_metadata=payload)

    # SEC rows outside the approved captured identities are refused outright
    # (honest limitation: acquisition offline is satisfied only by the
    # approved captured source identities; the official company_tickers.json
    # mapping seam is unaffected) -- with or without a series name.
    def extra_row(series_name: str | None) -> dict:
        return {
            "label": "hand-transcribed extracts, NOT raw API responses",
            "checked_at_utc": "2026-10-28T04:22:37Z",
            "share_classes": [
                {
                    "ticker": "ZZET",
                    "registrant_title": "Test Double Trust",
                    "registrant_cik": "9990000001",
                    "series_id": "S999999999",
                    "class_id": "C999999999",
                    "series_name": series_name,
                    "source_url": "https://www.sec.gov/Archives/edgar/data/1/1/1-index.htm",
                    "filed": "2025-08-13",
                }
            ],
        }

    with pytest.raises(OntologyIntegrityError):
        build_ontology(sec_fund_metadata=extra_row("Test Double Fund"))
    with pytest.raises(OntologyIntegrityError):
        build_ontology(sec_fund_metadata=extra_row(None))


def test_canonical_seed_digest_is_pinned_not_recomputed(monkeypatch) -> None:
    """Round-2 gap 2: a modified seed can never keep 1.0.0 across processes."""
    assert ONTOLOGY_VERSION == "1.0.0"
    assert ontology.DEFAULT_ONTOLOGY.ontology_version == ONTOLOGY_VERSION
    # The pin matches the shipped seed (guards a stale pin).
    assert (
        ontology._content_fingerprint(ontology._seed_entities())
        == ontology._canonical_fingerprint()
    )

    def variant(weight: float) -> tuple:
        rows = []
        for entity_id, ticker, name, aliases, asset_class, links in ontology._SEEDS:
            links = tuple(
                DriverLink(link.driver_id, link.sign, weight, link.rationale)
                if ticker == "TLT" and link.driver_id == "rates:us10y"
                else link
                for link in links
            )
            rows.append((entity_id, ticker, name, aliases, asset_class, links))
        return tuple(rows)

    versions: list[str] = []
    for weight in (0.9, 0.8):  # two simulated canonical seed weight variants
        monkeypatch.setattr(ontology, "_SEEDS", variant(weight))
        # Fresh registry + canonical-cache reset (fresh-process simulation):
        # the cached canonical digest re-pins from the immutable constant, it
        # is never recomputed from whatever the seed table now contains.
        monkeypatch.setattr(ontology, "_CANONICAL_FINGERPRINT", None)
        fresh = Ontology(ontology._seed_entities())
        fingerprint = ontology._content_fingerprint(ontology._seed_entities())
        assert ontology._canonical_fingerprint() != fingerprint
        assert fresh.ontology_version == f"{ONTOLOGY_VERSION}+{fingerprint[:16]}"
        # The builder fails closed on drifted seed content (a source driver
        # edit is a version bump, never a silent 1.0.0).
        with pytest.raises(OntologyIntegrityError):
            build_ontology()
        versions.append(fresh.ontology_version)

    # Different content never shares a version, and neither claims 1.0.0.
    assert versions[0] != versions[1]
    assert ONTOLOGY_VERSION not in versions


def test_bare_ticker_in_free_text_requires_full_string_or_canonical_name() -> None:
    """Round-2 gap 3: a total rule, not a name-shape regex arms race."""
    psq = resolve_exact("PSQ")
    for text in (
        "PSQ-Ventures announces acquisition",
        "PSQ ventures announces acquisition",
        "PSQ ventures into new markets",
        "PSQ climbs as Nasdaq falls",
    ):
        with pytest.raises(NoCanonicalEntity):
            resolve(text)
        with pytest.raises(NoCanonicalEntity):
            resolve(text, ticker_hint="PSQ")
        with pytest.raises(NoCanonicalEntity):
            resolve(text, ticker_hint="etf:PSQ")  # no hint form vouches either
    # The accepted forms are exactly: full-string ticker, canonical name/alias.
    assert resolve("PSQ") == (psq,)
    assert resolve("PSQ Holdings announces acquisition") == (resolve_exact("PSQH"),)
    assert resolve("ProShares Short QQQ rises") == (psq,)
    # Canonical name evidence for the same entity corroborates the bare ticker.
    assert resolve("ProShares Short QQQ (PSQ) rises") == (psq,)


def test_ticker_identical_names_never_disambiguate_any_ambiguous_ticker() -> None:
    """Round-2 gap 4: name == ticker (casefolded) is never name evidence."""
    assert set(AMBIGUOUS_TICKERS) == {"SH", "DOG", "AI", "MO", "ALL", "KEY"}
    for ticker in sorted(AMBIGUOUS_TICKERS):
        extras: tuple[Entity, ...] = ()
        if not any(e.ticker == ticker for e in ontology.DEFAULT_ONTOLOGY.entities):
            extras = (
                _double_entity(
                    f"equity:US:{ticker}",
                    ticker,
                    f"Test Double {ticker} Industries",
                    aliases=(ticker.lower(),),
                ),
            )
        built = build_ontology(
            extra_entities=extras, alpaca_asset_names={ticker: ticker.lower()}
        )
        entity = next(e for e in built.entities if e.ticker == ticker)
        assert entity.alpaca_asset_name == ticker.lower()
        # Lowercase prose stays prose -- the ticker-identical injected name
        # never turns it into name evidence.
        assert built.resolve(f"{ticker.lower()} owners win in the park") == ()
        # And the uppercase token never resolves silently via that name: the
        # class/hint requirement still applies and raises instead.
        with pytest.raises(AmbiguousEntity):
            built.resolve(f"{ticker} owners win in the park")
        with pytest.raises(AmbiguousEntity):
            built.resolve(ticker)
        with pytest.raises(AmbiguousEntity):
            built.resolve_exact(ticker)


def test_source_titles_survive_the_loader_and_every_path_validates() -> None:
    """Round-2 gap 5: no title-discarding hop, no setdefault hiding."""
    lying = json.loads(SYNTHETIC_EXAMPLE.read_text(encoding="utf-8"))
    lying["0"]["title"] = "Microsoft Corporation"  # a Microsoft title for AAPL
    # The raw official path refuses it ...
    with pytest.raises(OntologyIntegrityError):
        build_ontology(company_tickers=lying)
    # ... and so does the preloaded loader path (titles preserved end to end).
    with pytest.raises(OntologyIntegrityError):
        build_ontology(company_tickers=load_company_tickers(lying))
    # A bare {TICKER: cik} map carries no title evidence at all: refused.
    with pytest.raises(OntologyIntegrityError):
        build_ontology(company_tickers={"AAPL": "0000320193"})

    def fund(series_name: str) -> dict:
        return {
            "label": "hand-transcribed extracts, NOT raw API responses",
            "checked_at_utc": "2026-10-28T04:22:37Z",
            "share_classes": [
                {
                    "ticker": "PSQ",
                    "registrant_title": "PROSHARES TRUST",
                    "registrant_cik": "0001174610",
                    "series_id": "S000006831",
                    "class_id": "C000018469",
                    "series_name": series_name,
                    "source_url": "https://www.sec.gov/Archives/edgar/data/1174610/0001752724-25-186802-index.htm",
                    "filed": "2025-08-13",
                }
            ],
        }

    company = {
        "0": {"cik_str": 1174610, "ticker": "PSQ", "title": "ProShares Short QQQ"}
    }
    # A fine company title plus a conflicting fund title must reject: the
    # second source title is validated too, never hidden by setdefault.
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            company_tickers=company,
            sec_fund_metadata=fund("PSQ Holdings Inc"),
        )
    # ... in the other direction too (conflicting company title, valid fund).
    with pytest.raises(OntologyIntegrityError):
        build_ontology(
            company_tickers={
                "0": {
                    "cik_str": 1174610,
                    "ticker": "PSQ",
                    "title": "PSQ Holdings Inc",
                }
            },
            sec_fund_metadata=fund("ProShares Short QQQ"),
        )
    # Non-conflicting sources still bind.
    assert (
        build_ontology(
            company_tickers=company,
            sec_fund_metadata=fund("ProShares Short QQQ"),
        ).resolve_exact("PSQ").cik
        == REAL_CIK_PROSHARES_TRUST
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def ontology_event(*, raw: dict, entity_ids: tuple[str, ...], event_time, available_at):
    """Build a minimal valid IntelEvent for the version-persistence proof."""
    from src.intel.models import IntelEvent

    return IntelEvent(
        event_id=compute_event_id("sec_8k", raw["natural_key"], available_at),
        source="sec_8k",
        source_version="1.0.0",
        event_time=event_time,
        available_at=available_at,
        retrieved_at=available_at + timedelta(seconds=1),
        entity_ids=entity_ids,
        title="Ontology version proof",
        body="Synthetic body",
        url=None,
        content_hash=compute_content_hash(raw),
        revision_id="w3-02-rev-1",
        raw=raw,
        ontology_version=ONTOLOGY_VERSION,
        filter_version="4g-v1",
    )
