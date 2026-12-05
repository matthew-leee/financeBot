"""SPEC-W3-02: canonical entity & ETF macro-driver ontology (offline suite)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
from src.intel import ontology
from src.intel.models import DriverLink, Entity, compute_content_hash, compute_event_id
from src.intel.ontology import AMBIGUOUS_TICKERS, ONTOLOGY_VERSION, AmbiguousEntity, NoCanonicalEntity, Ontology, OntologyError, OntologyIntegrityError, build_ontology, driver_exposure, entities_by_cik, entity_by_cik, load_company_tickers, resolve, resolve_exact, search_query_for
from src.intel.store import IntelStore

UTC = timezone.utc
FIXTURES = Path(__file__).parent / "fixtures"
SYNTHETIC = FIXTURES / "company_tickers_synthetic_example.json"
REAL_TRUST = "0001174610"
REAL_PSQH = "0001847064"


def _double(eid, ticker, name, *, cls="equity", cik=None, aliases=(), links=()):
    return Entity(entity_id=eid, ticker=ticker, legal_name=name, aliases=aliases, cik=cik, alpaca_asset_name=None, asset_class=cls, driver_links=links)  # type: ignore[arg-type]


def test_psq_vs_psq_holdings_never_collide():
    psq, psqh = resolve_exact("PSQ"), resolve_exact("PSQH")
    assert (psq.entity_id, psqh.entity_id) == ("etf:US:PSQ", "equity:US:PSQH")
    assert psq.cik == REAL_TRUST and psqh.cik == REAL_PSQH and psq.cik != psqh.cik
    assert psq.legal_name == "ProShares Short QQQ" and psqh.legal_name == "PSQ Holdings, Inc."
    assert resolve("PSQ") == (psq,) and resolve("PSQ Holdings") == (psqh,)
    assert resolve("PSQ Holdings, Inc. files its 10-K") == (psqh,)
    with pytest.raises(OntologyIntegrityError):
        build_ontology(company_tickers={"0": {"cik_str": 1174610, "ticker": "PSQH", "title": "PSQ Holdings, Inc."}})
    with pytest.raises(OntologyIntegrityError):
        build_ontology(company_tickers={"0": {"cik_str": 1847064, "ticker": "PSQ", "title": "ProShares Short QQQ"}})


def test_bare_ticker_ambiguous_requires_hint():
    for text in ("SH", "DOG", "SH moves with the market", "DOG rallies as Dow drops"):
        with pytest.raises(AmbiguousEntity):
            resolve(text)
    assert {"SH", "DOG", "AI", "MO", "ALL", "KEY"} <= set(AMBIGUOUS_TICKERS)
    assert resolve("PSQ") == (resolve_exact("PSQ"),)
    assert resolve("AAPL") == (resolve_exact("AAPL"),)


def test_alpaca_asset_name_used_for_disambiguation():
    built = build_ontology(alpaca_asset_names={"PSQH": "PSQ Holdings Inc", "SH": "ProShares Short S&P 500 ETF"})
    psqh, sh = built.resolve_exact("PSQH"), built.resolve_exact("SH", asset_class="etf")
    assert psqh.alpaca_asset_name == "PSQ Holdings Inc" and sh.alpaca_asset_name == "ProShares Short S&P 500 ETF"
    assert built.resolve("PSQ Holdings Inc names a new board member") == (psqh,)
    assert built.resolve("ProShares Short S&P 500 ETF jumps 2%") == (sh,)
    assert build_ontology().resolve("ProShares Short S&P 500 ETF jumps 2%") == ()


def test_every_configured_symbol_has_ontology_entry():
    expected = {"AAPL": "equity", "MSFT": "equity", "BTC/USD": "crypto", "ETH/USD": "crypto", "SH": "etf", "PSQ": "etf", "BITI": "etf", "SARK": "etf", "SETH": "etf", "RWM": "etf", "DOG": "etf"}
    symbols = tuple(config.CORE_UNIVERSE) + tuple(config.HEDGE_UNIVERSE)
    assert len(symbols) == 11
    for sym in symbols:
        assert resolve_exact(sym, asset_class=expected[sym]).asset_class == expected[sym]


def test_driver_map_covers_duration_and_credit_etfs():
    expect = {
        "etf:US:TLT": {("rates:us10y", -1, 1.0), ("rates:real10y", -1, 0.8)},
        "etf:US:IEF": {("rates:us10y", -1, 1.0), ("rates:real10y", -1, 0.8)},
        "etf:US:LQD": {("credit:ig_oas", -1, 0.9), ("rates:us10y", -1, 0.6)},
        "etf:US:HYG": {("credit:hy_oas", -1, 1.0), ("equity:spx", 1, 0.3)},
        "etf:US:SGOV": {("rates:us3m", 1, 0.9)},
    }
    seen = set()
    for eid, want in expect.items():
        got = {(l.driver_id, l.sign, l.weight) for l in driver_exposure(eid)}
        assert got == want, eid
        seen.update(l.driver_id for l in driver_exposure(eid))
    assert {"rates:us10y", "rates:us3m", "credit:ig_oas", "credit:hy_oas"} <= seen


def test_ontology_version_is_stable_and_persisted(tmp_path):
    assert ONTOLOGY_VERSION == "1.0.0" and ontology.DEFAULT_ONTOLOGY.ontology_version == "1.0.0"
    e = resolve_exact("PSQ")
    et = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)
    avail = et + timedelta(minutes=1)
    raw = {"natural_key": "w3-02-ontology-version", "entity_id": e.entity_id, "note": "proof"}
    from src.intel.models import IntelEvent
    ev = IntelEvent(event_id=compute_event_id("sec_8k", raw["natural_key"], avail), source="sec_8k", source_version="1.0.0", event_time=et, available_at=avail, retrieved_at=avail + timedelta(seconds=1), entity_ids=(e.entity_id,), title="t", body="b", url=None, content_hash=compute_content_hash(raw), revision_id="r1", raw=raw, ontology_version=ONTOLOGY_VERSION, filter_version="4g-v1")
    store = IntelStore(tmp_path / "intel.db")
    assert store.append([ev]) == 1
    (fetched,) = store.events_as_of(avail + timedelta(seconds=1))
    assert fetched.ontology_version == "1.0.0" and fetched.entity_ids == (e.entity_id,)


def test_i1_distinct_identities():
    psq, psqh = resolve_exact("PSQ"), resolve_exact("PSQH")
    assert psq.entity_id != psqh.entity_id and psq.cik != psqh.cik and psq.legal_name != psqh.legal_name


def test_i2_deterministic_ordering():
    text = "Microsoft and MSFT rose while PSQ Holdings and ProShares Short QQQ diverged"
    first = resolve(text)
    assert [e.entity_id for e in first] == ["equity:US:MSFT", "equity:US:PSQH", "etf:US:PSQ"]
    assert resolve(text) == first and build_ontology().resolve(text) == first
    assert resolve(text) == first


def test_i3_configured_universe_no_gap():
    gaps = [s for s in tuple(config.CORE_UNIVERSE) + tuple(config.HEDGE_UNIVERSE) if _gap(s)]
    assert gaps == []


def _gap(sym):
    cls = {"AAPL": "equity", "MSFT": "equity", "BTC/USD": "crypto", "ETH/USD": "crypto", "SH": "etf", "PSQ": "etf", "BITI": "etf", "SARK": "etf", "SETH": "etf", "RWM": "etf", "DOG": "etf"}[sym]
    try:
        return resolve_exact(sym, asset_class=cls).asset_class != cls
    except OntologyError:
        return True


def test_i4_weight_change_lifts_version():
    fat = _double("macro:US:ZZMAC", None, "Test Double Macro Driver", cls="macro", links=(DriverLink("rates:us10y", -1, 0.9, "w0.9"),))
    thin = _double("macro:US:ZZMAC", None, "Test Double Macro Driver", cls="macro", links=(DriverLink("rates:us10y", -1, 0.8, "w0.8"),))
    a, b = build_ontology(extra_entities=(fat,)), build_ontology(extra_entities=(thin,))
    assert a.ontology_version != b.ontology_version and a.ontology_version != "1.0.0" and a.ontology_version.startswith("1.0.0+")
    assert len(a.ontology_version) == len("1.0.0+") + 12
    assert build_ontology(extra_entities=(fat,)).ontology_version == a.ontology_version


def test_i5_unknown_rejected_never_created():
    before = len(ontology.DEFAULT_ONTOLOGY.entities)
    for sym in ("ZZZZ", "PSQH2"):
        with pytest.raises(NoCanonicalEntity):
            resolve_exact(sym)
    assert resolve("Northwind Traders posts a record quarter") == ()
    assert len(ontology.DEFAULT_ONTOLOGY.entities) == before


def test_psqh_alias_company_tickers_title_accepted():
    built = build_ontology(company_tickers={"0": {"cik_str": 1847064, "ticker": "PSQH", "title": "PSQ Holdings"}})
    assert built.resolve_exact("PSQH").cik == REAL_PSQH
    assert resolve("PublicSquare announces expansion") == (resolve_exact("PSQH"),)
    assert resolve("PSQ Holdings") == (resolve_exact("PSQH"),)


def test_psq_ventures_foreign_name_rejected():
    for text in ("PSQ Ventures announces acquisition", "PSQ-Ventures announces acquisition", "PSQ Ventures Inc beats estimates"):
        with pytest.raises(NoCanonicalEntity):
            resolve(text)
        with pytest.raises(NoCanonicalEntity):
            resolve(text, ticker_hint="PSQ")


def test_ambiguous_candidates_psq_jumps():
    with pytest.raises(AmbiguousEntity) as exc:
        resolve("PSQ jumps 3% as Nasdaq tumbles")
    assert tuple(e.entity_id for e in exc.value.candidates) == ("equity:US:PSQH", "etf:US:PSQ")
    assert exc.value.reason == "ambiguous_mention"


def test_ambiguous_candidates_dog_rallies():
    with pytest.raises(AmbiguousEntity) as exc:
        resolve("DOG rallies as Dow drops")
    assert tuple(e.entity_id for e in exc.value.candidates) == ("etf:US:DOG",)
    assert resolve("dog owners rejoice in the park") == ()


def test_candidates_sorted_and_reason_default():
    with pytest.raises(AmbiguousEntity) as exc:
        resolve_exact("SH")
    assert [e.entity_id for e in exc.value.candidates] == ["etf:US:SH"] and exc.value.reason == "ambiguous_mention"
    with pytest.raises(AmbiguousEntity) as exc2:
        resolve("AI stocks rally on hype")
    assert [e.entity_id for e in exc2.value.candidates] == ["equity:US:AI"]


def test_loader_rejects_zero_cik():
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers({"0": {"cik_str": 0, "ticker": "AAPL", "title": "Apple Inc."}})
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers({"0": {"cik_str": "0000000000", "ticker": "AAPL", "title": "Apple Inc."}})
    with pytest.raises(OntologyIntegrityError):
        Ontology((_double("equity:US:ZZ", "ZZ", "Zero Cik Co", cik="0000000000"),))


def test_loader_rejects_empty_mapping():
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers({})
    with pytest.raises(OntologyIntegrityError):
        build_ontology(company_tickers={})
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers({"0": {"cik_str": 320193, "ticker": "AAPL"}})


def test_loader_rejects_title_mismatch():
    for title in ("Microsoft Corporation", "Totally Fake Corp"):
        with pytest.raises(OntologyIntegrityError):
            build_ontology(company_tickers={"0": {"cik_str": 1847064, "ticker": "PSQH", "title": title}})
    with pytest.raises(OntologyIntegrityError):
        build_ontology(company_tickers={"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Microsoft Corp"}})


def test_loader_rejects_normalized_key_collision():
    with pytest.raises(OntologyIntegrityError):
        build_ontology(alpaca_asset_names={"PSQ": "Name One Fund", "psq": "Name Two Fund"})
    with pytest.raises(OntologyIntegrityError):
        load_company_tickers({"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}, "1": {"cik_str": 789019, "ticker": "aapl ", "title": "Apple Inc."}})


def test_synthetic_fixture_seam():
    rows = load_company_tickers(SYNTHETIC)
    assert {k: v.cik for k, v in rows.items()} == {"AAPL": "0000320193", "MSFT": "0000789019"}
    assert rows["AAPL"].title == "Apple Inc."
    built = build_ontology(company_tickers=rows)
    assert built.resolve_exact("AAPL").cik == "0000320193" and built.resolve_exact("MSFT").cik == "0000789019"
    assert built.resolve_exact("PSQ").cik == REAL_TRUST and built.resolve_exact("TLT").cik is None


def test_search_query_for_returns_quoted_name():
    assert search_query_for("PSQ") == '"ProShares Short QQQ"'
    assert search_query_for("equity:US:PSQH") == '"PSQ Holdings, Inc."'
    assert search_query_for("DOG", asset_class="etf") == '"ProShares Short Dow30"'
    built = build_ontology(alpaca_asset_names={"PSQ": "ProShares Short QQQ ETF"})
    assert built.search_query_for("PSQ") == '"ProShares Short QQQ ETF"'
    with pytest.raises(AmbiguousEntity):
        search_query_for("SH")
    with pytest.raises(NoCanonicalEntity):
        search_query_for("ZZZZ")


def test_entities_by_cik_and_entity_by_cik():
    trust = entities_by_cik(REAL_TRUST)
    assert {e.ticker for e in trust} == {"PSQ", "SH", "DOG", "RWM"}
    assert [e.entity_id for e in trust] == sorted(e.entity_id for e in trust)
    with pytest.raises(AmbiguousEntity) as exc:
        entity_by_cik(REAL_TRUST)
    assert {e.entity_id for e in exc.value.candidates} == {"etf:US:PSQ", "etf:US:SH", "etf:US:DOG", "etf:US:RWM"}
    assert entity_by_cik(REAL_PSQH).entity_id == "equity:US:PSQH"
    assert entities_by_cik(1174610) == entities_by_cik("0001174610")
    with pytest.raises(NoCanonicalEntity):
        entity_by_cik("0000000042")
    with pytest.raises(OntologyError):
        entity_by_cik("123")


def test_seed_ciks_only_real():
    allowed = {"etf:US:PSQ": REAL_TRUST, "etf:US:SH": REAL_TRUST, "etf:US:DOG": REAL_TRUST, "etf:US:RWM": REAL_TRUST, "equity:US:PSQH": REAL_PSQH}
    for e in ontology.DEFAULT_ONTOLOGY.entities:
        assert e.cik == allowed.get(e.entity_id), e.entity_id
    assert build_ontology().resolve_exact("AAPL").cik is None


def test_hint_plus_class_pins_but_bare_never():
    sh = resolve_exact("SH", asset_class="etf")
    assert resolve("SH", ticker_hint="etf:SH") == (sh,)
    assert resolve("SH", ticker_hint="etf:US:SH") == (sh,)
    assert resolve("SH", ticker_hint="SH", asset_class="etf") == (sh,)
    for kw in ({"ticker_hint": "SH"}, {"ticker_hint": "DOG"}, {"asset_class": "etf"}):
        with pytest.raises(AmbiguousEntity):
            resolve("SH", **kw)


def test_alpaca_ticker_identical_never_disambiguates():
    built = build_ontology(alpaca_asset_names={"DOG": "DOG", "SH": "sh"})
    assert built.resolve_exact("DOG", asset_class="etf").alpaca_asset_name == "DOG"
    assert built.resolve("dog owners win in the park") == ()
    with pytest.raises(AmbiguousEntity):
        built.resolve("DOG owners win in the park")
    with pytest.raises(AmbiguousEntity):
        built.resolve("DOG")


def test_direct_constructor_validates():
    a = _double("equity:XX:TEA", "ZZEA", "Dup Alpha", aliases=("Dup Name",))
    b = _double("equity:YY:TEB", "ZZEB", "Dup Beta", aliases=("dup name",))
    with pytest.raises(OntologyIntegrityError):
        Ontology((a, b))
    with pytest.raises(OntologyIntegrityError):
        Ontology((a, _double("equity:XX:TEA", "ZZEC", "Other Co")))
    forward = Ontology((_double("equity:XX:AAAA", "ZZAA", "Zed Alpha Arms"), _double("equity:XX:BBBB", "ZZBB", "Zed Beta Batteries")))
    backward = Ontology((_double("equity:XX:BBBB", "ZZBB", "Zed Beta Batteries"), _double("equity:XX:AAAA", "ZZAA", "Zed Alpha Arms")))
    assert forward.entities == backward.entities


def test_cik_collisions_only_etf_share_classes():
    rows = {"0": {"cik_str": 9990000001, "ticker": "ZZEA", "title": "Test Double Alpha Holdings"}, "1": {"cik_str": 9990000001, "ticker": "ZZEB", "title": "Test Double Beta Industries"}}
    with pytest.raises(OntologyIntegrityError):
        build_ontology(company_tickers=rows, extra_entities=(_double("equity:XX:TEA", "ZZEA", "Test Double Alpha Holdings"), _double("equity:YY:TEB", "ZZEB", "Test Double Beta Industries")))
    with pytest.raises(OntologyIntegrityError):
        Ontology((_double("equity:XX:TEA", "ZZEA", "Share Alpha", cik="9990000001"), _double("equity:YY:TEB", "ZZEB", "Share Beta", cik="9990000001")))


def test_driver_links_are_data():
    n = sum(len(e.driver_links) for e in ontology.DEFAULT_ONTOLOGY.entities)
    assert n >= 16
    assert {(l.driver_id, l.sign, l.weight) for l in driver_exposure("etf:US:GLD")} == {("commodity:gold", 1, 1.0)}
    assert {(l.driver_id, l.sign, l.weight) for l in driver_exposure("etf:US:USO")} == {("commodity:oil", 1, 1.0)}
    assert {(l.driver_id, l.sign, l.weight) for l in driver_exposure("etf:US:SARK")} == {("equity:arkk", -1, 1.0)}
    assert driver_exposure("equity:US:AAPL") == ()
    with pytest.raises(NoCanonicalEntity):
        driver_exposure("etf:US:NOTREAL")


def test_bare_hint_never_overrides_foreign_name():
    with pytest.raises(NoCanonicalEntity):
        resolve("Microsoft beats estimates", ticker_hint="PSQ")
    with pytest.raises(NoCanonicalEntity):
        resolve("PSQ Holdings names a new CEO", ticker_hint="PSQ")
    assert resolve("PSQ Holdings names a new CEO", ticker_hint="PSQH") == (resolve_exact("PSQH"),)


def test_resolve_exact_multi_class_requires_class():
    a = _double("equity:XX:TEA", "ZZTS", "Test Double Alpha Holdings")
    b = _double("equity:YY:TEB", "ZZTS", "Test Double Beta Industries")
    built = build_ontology(extra_entities=(a, b))
    with pytest.raises(AmbiguousEntity):
        built.resolve_exact("ZZTS")  # same class, two owners still ambiguous
    with pytest.raises(AmbiguousEntity):
        built.resolve("ZZTS")
    assert built.resolve("ZZTS", ticker_hint="equity:XX:TEA") == (a,)
    with pytest.raises(NoCanonicalEntity):
        built.resolve_exact("ZZTS", asset_class="crypto")


def test_extra_entity_cik_agreement_enforced():
    unsourced = _double("equity:XX:ZZTL", "ZZTL", "Test Double Zinc Co", cik="9990000001")
    with pytest.raises(OntologyIntegrityError):
        build_ontology(company_tickers={"0": {"cik_str": 9990000002, "ticker": "ZZTL", "title": "Test Double Zinc Co"}}, extra_entities=(unsourced,))
    built = build_ontology(company_tickers={"0": {"cik_str": 9990000001, "ticker": "ZZTL", "title": "Test Double Zinc Co"}}, extra_entities=(unsourced,))
    assert built.resolve_exact("ZZTL").cik == "9990000001"
    plain = _double("equity:XX:ZZTM", "ZZTM", "Test Double Zinc Co Two")
    assert build_ontology(company_tickers={"0": {"cik_str": 9990000001, "ticker": "ZZTM", "title": "Test Double Zinc Co Two"}}, extra_entities=(plain,)).resolve_exact("ZZTM").cik == "9990000001"


def test_resolve_longest_name_consumes_ticker():
    assert resolve("PSQ Holdings") == (resolve_exact("PSQH"),)
    assert resolve("ProShares Short QQQ (PSQ) rises") == (resolve_exact("PSQ"),)
    assert resolve("PSQ Holdings and ProShares Short QQQ diverged") == (resolve_exact("PSQH"), resolve_exact("PSQ"))


def test_lowercase_prose_never_ticker_evidence():
    assert resolve("dog owners rejoice in the park") == ()
    assert resolve("all hands on deck for the key meeting") == ()
    assert resolve("the mo of the market") == ()


def test_import_star_and_no_network_imports():
    ns: dict = {}
    exec("from src.intel.ontology import *", ns)
    for name in ("ONTOLOGY_VERSION", "AMBIGUOUS_TICKERS", "Ontology", "AmbiguousEntity", "NoCanonicalEntity", "OntologyError", "OntologyIntegrityError", "CompanyTickerRecord", "build_ontology", "load_company_tickers", "resolve", "resolve_exact", "driver_exposure", "search_query_for", "entities_by_cik", "entity_by_cik", "DEFAULT_ONTOLOGY"):
        assert name in ns, name
    assert ns["ONTOLOGY_VERSION"] == "1.0.0"
    assert isinstance(ns["AmbiguousEntity"]("x", candidates=(resolve_exact("PSQ"),)), OntologyError)
    src = Path(ontology.__file__).read_text(encoding="utf-8")
    for mod in ("requests", "httpx", "urllib", "socket", "openai", "anthropic", "alpaca"):
        assert f"import {mod}" not in src and f"from {mod}" not in src, mod
    assert json.loads(SYNTHETIC.read_text())["0"]["ticker"] == "AAPL"


def test_reviewer_alpaca_surface_integrity_regressions():
    for names in ({"PSQH": "PSQ"}, {"AAPL": "MSFT"}, {"SH": "DOG"}, {"PSQH": "ProShares Short QQQ."}, {"PSQH": "ProShares Short QQQ ETF"}):
        with pytest.raises(OntologyIntegrityError):
            build_ontology(alpaca_asset_names=names)
    with pytest.raises(OntologyIntegrityError):
        build_ontology(extra_entities=(_double("equity:XX:TEA", "ZZEA", "Test Double Alpha", aliases=("PSQ",)),))
    with pytest.raises(OntologyIntegrityError):
        build_ontology(extra_entities=(_double("equity:XX:TEB", "ZZEB", "Test Double Beta", aliases=("ProShares Short QQQ.",)),))


def test_reviewer_alpaca_name_cannot_vouch_for_company_title():
    with pytest.raises(OntologyIntegrityError):
        build_ontology(alpaca_asset_names={"AAPL": "Foo Bar Inc"}, company_tickers={"0": {"ticker": "AAPL", "cik_str": 999, "title": "Foo Bar Inc"}})


def test_reviewer_alpaca_surface_hijack_closed():
    for names in ({"MSFT": "PublicSquare Inc"}, {"AAPL": "Altria Holdings Inc"}, {"PSQH": "PSQ Fund"}):
        with pytest.raises(OntologyIntegrityError):
            build_ontology(alpaca_asset_names=names)
    for names in ({"PSQ": "ProShares Short QQQ"}, {"AAPL": "Apple Inc. Common Stock"}, {"DOG": "ProShares Short Dow30"}, {"SH": "ProShares Short S&P500"}):
        build_ontology(alpaca_asset_names=names)
    built = build_ontology(alpaca_asset_names={"PSQH": "PSQ Holdings, Inc. Class A Common Stock"})
    assert [e.entity_id for e in built.resolve("PSQ Holdings, Inc. Class A Common Stock")] == ["equity:US:PSQH"]
