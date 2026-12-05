"""SPEC-W3-09: deterministic, versioned 4-Gate filter (offline suite)."""
from __future__ import annotations

import itertools
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
from src.intel import filter as intel_filter
from src.intel.filter import (
    BANNED_TIER_3,
    FILTER_VERSION,
    HORIZON_WEIGHTS,
    NOVELTY_MIN_THRESHOLD,
    PRIMARY_SOURCE_DOMAINS,
    SOURCE_TIERS,
    TIER_WEIGHTS,
    apply_filter,
    filter_and_store_rejected,
)
from src.intel.models import (
    FILTER_VERSION_PREFIX,
    IntelEvent,
    IntelValidationError,
    compute_content_hash,
    compute_event_id,
)
from src.intel.ontology import DEFAULT_ONTOLOGY, build_ontology
from src.intel.store import IntelStore

UTC = timezone.utc
AS_OF = datetime(2026, 3, 9, 15, 0, tzinfo=UTC)
AAPL = "equity:US:AAPL"
PSQH = "equity:US:PSQH"
PSQ = "etf:US:PSQ"

_counter = itertools.count(1)


def _make_event(
    *,
    source: str = "sec_8k",
    url: str | None = None,
    title: str = "Apple announces earnings tomorrow",
    body: str = "",
    entity_ids: tuple[str, ...] | None = None,
    event_time: datetime | None = None,
    available_at: datetime | None = None,
    raw: dict | None = None,
    raw_extra: dict | None = None,
) -> IntelEvent:
    n = next(_counter)
    et = AS_OF if event_time is None else event_time
    av = et + timedelta(minutes=1) if available_at is None else available_at
    if entity_ids is None:
        entity_ids = () if source in ("fred", "gpr", "gdelt", "polymarket", "kalshi") else (AAPL,)
    if raw is None:
        raw = {"natural_key": f"w3-09-{source}-{n}"}
        if raw_extra:
            raw.update(raw_extra)
    natural_key = raw.get("natural_key", f"w3-09-{n}")
    return IntelEvent(
        event_id=compute_event_id(source, str(natural_key), av),
        source=source,
        source_version="1.0.0",
        event_time=et,
        available_at=av,
        retrieved_at=av + timedelta(seconds=1),
        entity_ids=tuple(entity_ids),
        title=title,
        body=body,
        url=url,
        content_hash=compute_content_hash(raw),
        revision_id=f"rev-{n}",
        raw=raw,
        ontology_version=DEFAULT_ONTOLOGY.ontology_version,
        filter_version=FILTER_VERSION,
    )


def _gate(verdict, number: int):
    for gate in verdict.gate_results:
        if gate.gate == number:
            return gate
    raise AssertionError(f"gate {number} not attempted: {verdict.gate_results}")


# ---------------------------------------------------------------------------
# Constants & purity
# ---------------------------------------------------------------------------

def test_constants_match_spec():
    assert FILTER_VERSION == "4g-v1"
    assert FILTER_VERSION.startswith(FILTER_VERSION_PREFIX)
    assert FILTER_VERSION_PREFIX == "4g"
    assert intel_filter.FILTER_VERSION_PREFIX == "4g"
    assert SOURCE_TIERS == {
        1: {"sec.gov", "fred.stlouisfed.org", "federalreserve.gov", "bls.gov", "matteoiacoviello.com", "gdeltproject.org", "polymarket.com", "kalshi.com"},
        2: {"reuters.com", "apnews.com", "ft.com", "wsj.com", "bloomberg.com", "economist.com"},
        3: {"fool.com", "seekingalpha.com", "zacks.com", "benzinga.com", "marketbeat.com", "insidermonkey.com", "investopedia.com", "yahoo.com", "nasdaq.com"},
    }
    assert BANNED_TIER_3 is True
    assert PRIMARY_SOURCE_DOMAINS == {
        "sec_8k": "sec.gov",
        "sec_form4": "sec.gov",
        "fred": "fred.stlouisfed.org",
        "gpr": "matteoiacoviello.com",
        "gdelt": "gdeltproject.org",
        "polymarket": "polymarket.com",
        "kalshi": "kalshi.com",
    }
    assert NOVELTY_MIN_THRESHOLD == 0.10
    assert TIER_WEIGHTS == {1: 1.0, 2: 0.7, 3: 0.0}
    assert HORIZON_WEIGHTS == {"INTRADAY": 0.5, "DAYS_1_5": 0.8, "WEEKS_1_4": 1.0, "MONTHS_1_12": 0.8, "STRUCTURAL": 0.6}
    assert float(config.NEWS_TAU_DAYS) == 7.0


def test_filter_reuses_models_and_has_no_network_or_wall_clock():
    src = Path(intel_filter.__file__).read_text(encoding="utf-8")
    assert "from src.intel.models import" in src
    assert "FilterVerdict" in src and "GateResult" in src
    assert "class GateResult" not in src
    assert "class FilterVerdict" not in src
    assert "datetime.now" not in src
    assert ".now(" not in src
    for banned in ("import requests", "import httpx", "urllib.request", "import openai", "import anthropic", "import alpaca", "import http.client", "import socket", "from requests", "from httpx", "from openai", "from anthropic", "from alpaca"):
        assert banned not in src, banned


def test_versions_persisted_on_verdict():
    event = _make_event()
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is True
    assert verdict.filter_version == FILTER_VERSION
    assert verdict.ontology_version == DEFAULT_ONTOLOGY.ontology_version
    assert verdict.decided_at == AS_OF
    assert {g.gate for g in verdict.gate_results} == {1, 2, 3, 4}
    assert [g.gate for g in verdict.gate_results] == [1, 2, 3, 4]


def test_custom_ontology_version_persisted():
    custom = build_ontology(alpaca_asset_names={"AAPL": "Apple Inc. Common Stock"})
    # alpaca name must not hijack another entity; AAPL exact name is fine
    event = _make_event()
    verdict = apply_filter(event, as_of=AS_OF, ontology=custom)
    assert verdict.ontology_version == custom.ontology_version
    assert verdict.filter_version == FILTER_VERSION


def test_naive_as_of_rejected():
    event = _make_event()
    naive = datetime(2026, 3, 9, 15, 0)
    with pytest.raises(IntelValidationError):
        apply_filter(event, as_of=naive)


# ---------------------------------------------------------------------------
# Gate 1
# ---------------------------------------------------------------------------

def test_gate1_unknown_entity():
    event = _make_event(entity_ids=("equity:US:UNKNOWN",))
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False and verdict.confidence == 0.0
    assert len(verdict.gate_results) == 1
    gate = verdict.gate_results[0]
    assert gate.gate == 1 and gate.passed is False and gate.reason == "gate1_unknown_entity"
    assert "equity:US:UNKNOWN" in gate.detail["unknown_entity_ids"]


def test_gate1_missing_entity_defensive():
    # IntelEvent itself refuses empty non-macro events; use setattr to
    # exercise the filter's defensive missing-entity branch (D-030
    # trusted in-process callers, but gate 1 still fails closed).
    macro_event = _make_event(source="fred", entity_ids=())
    object.__setattr__(macro_event, "source", "sec_8k")
    # raw has no macro=True, so sec_8k + empty is not macro
    verdict = apply_filter(macro_event, as_of=AS_OF)
    assert verdict.passed is False
    assert verdict.gate_results[-1].gate == 1
    assert verdict.gate_results[-1].reason == "gate1_missing_entity"


def test_gate1_macro_empty_passes():
    event = _make_event(source="fred", entity_ids=(), url=None, title="CPI release in months ahead", raw_extra={"series": "CPIAUCSL"})
    verdict = apply_filter(event, as_of=AS_OF)
    assert _gate(verdict, 1).passed is True
    assert _gate(verdict, 1).detail["entity_precision"] == 1.0


def test_gate1_ambiguous_carries_wave5_candidates():
    event = _make_event(entity_ids=(PSQ,), raw_extra={"mention_text": "PSQ jumps 3% as Nasdaq tumbles"})
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False
    gate = _gate(verdict, 1)
    assert gate.reason == "gate1_entity_ambiguous"
    assert list(gate.detail["candidates"]) == sorted(gate.detail["candidates"])
    assert list(gate.detail["candidates"]) == [PSQH, PSQ]
    assert gate.detail["ambiguity_reason"] == "ambiguous_mention"


def test_gate1_no_canonical_empty_resolve():
    # mention text naming no entity, non-macro -> rejected; also foreign name
    event = _make_event(entity_ids=(AAPL,), raw_extra={"mention_text": "Northwind Traders posts a record quarter"})
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 1).reason == "gate1_no_canonical_entity"


def test_gate1_no_canonical_foreign_name():
    event = _make_event(entity_ids=(PSQ,), raw_extra={"mention_text": "PSQ Ventures announces acquisition"})
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 1).reason == "gate1_no_canonical_entity"


def test_gate1_entity_mismatch():
    event = _make_event(entity_ids=(AAPL,), raw_extra={"mention_text": "Microsoft Corporation reports results"})
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False
    gate = _gate(verdict, 1)
    assert gate.reason == "gate1_entity_mismatch"
    assert list(gate.detail["resolved_entity_ids"]) == ["equity:US:MSFT"]


def test_gate1_invalid_mention_text_fail_closed():
    for bad in ("", "   "):
        event = _make_event(raw_extra={"mention_text": bad})
        verdict = apply_filter(event, as_of=AS_OF)
        assert verdict.passed is False
        assert _gate(verdict, 1).reason == "gate1_no_canonical_entity"
    # non-string mention_text via object bypass is impossible through
    # IntelEvent JSON raw as int is JSON-safe, so test int payload
    event = _make_event(raw_extra={"mention_text": 123})
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 1).reason == "gate1_no_canonical_entity"


def test_gate1_verify_flag_uses_title():
    # verify flag with no mention_text resolves the title
    event = _make_event(title="Apple Inc. files its report tomorrow", raw_extra={"verify_headline_mentions": True})
    verdict = apply_filter(event, as_of=AS_OF)
    assert _gate(verdict, 1).passed is True
    assert "resolved_entity_ids" in _gate(verdict, 1).detail


def test_entity_precision_1_0_ticker_plus_name():
    event = _make_event(raw_extra={"mention_text": "AAPL Apple Inc."})
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is True
    assert _gate(verdict, 1).detail["entity_precision"] == 1.0


def test_entity_precision_0_9_alias_plus_cik():
    event = _make_event(entity_ids=(PSQH,), raw_extra={"mention_text": "PublicSquare", "cik": "0001847064"})
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is True
    assert _gate(verdict, 1).detail["entity_precision"] == 0.9


def test_entity_precision_0_7_alias_only():
    event = _make_event(raw_extra={"mention_text": "Apple"})
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is True
    assert _gate(verdict, 1).detail["entity_precision"] == 0.7


def test_entity_precision_no_mention_is_1_0():
    event = _make_event()
    verdict = apply_filter(event, as_of=AS_OF)
    assert _gate(verdict, 1).detail["entity_precision"] == 1.0


# ---------------------------------------------------------------------------
# Gate 2
# ---------------------------------------------------------------------------

def test_gate2_tier1_primary_url_none_and_subdomain():
    assert apply_filter(_make_event(url=None), as_of=AS_OF).passed is True
    assert apply_filter(_make_event(url="https://www.sec.gov/Archives/edgar/data/1", source="sec_8k"), as_of=AS_OF).passed is True
    assert _gate(apply_filter(_make_event(url="https://www.sec.gov/x"), as_of=AS_OF), 2).detail["tier"] == 1


def test_gate2_tier2_pass_weight():
    event = _make_event(url="https://www.reuters.com/world/us/")
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is True
    assert _gate(verdict, 2).detail["tier"] == 2
    assert _gate(verdict, 2).detail["tier_weight"] == 0.7


@pytest.mark.parametrize("url", ["https://www.fool.com/investing/", "https://seekingalpha.com/article", "https://finance.yahoo.com/quote", "https://www.nasdaq.com/market-activity"])
def test_gate2_tier3_banned(url):
    event = _make_event(url=url)
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False
    assert [g.gate for g in verdict.gate_results] == [1, 2]
    assert _gate(verdict, 2).reason == "gate2_banned_tier3"
    assert _gate(verdict, 2).detail["tier"] == 3


@pytest.mark.parametrize("url", [
    "https://evilreuters.com/article",
    "https://reuters.com.evil.org/article",
    "https://sub.fool.com/article",
    "https://sec.gov.fool.com/article",
    "https://notreuters.com/article",
    "https://reuters.com@evil.org/article",
])
def test_gate2_spoof_lookalikes_rejected(url):
    verdict = apply_filter(_make_event(url=url), as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 2).reason in ("gate2_unknown_domain", "gate2_banned_tier3")
    if "fool.com/article" in url and url != "https://reuters.com@evil.org/article":
        # fool.com subdomains and sec.gov.fool.com inherit Tier 3
        assert _gate(verdict, 2).reason == "gate2_banned_tier3"


@pytest.mark.parametrize("url", [
    "ftp://www.reuters.com/article",
    "www.reuters.com/article",
    "https://www.reuters.com:badport/article",
    "https://www.reuters.com:99999/article",
    "https:///article",
    "https:// /article",
    "",
    "not a url",
])
def test_gate2_malformed_urls_unknown(url):
    verdict = apply_filter(_make_event(url=url), as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 2).reason == "gate2_unknown_domain"


def test_gate2_unknown_domain():
    verdict = apply_filter(_make_event(url="https://example.com/article"), as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 2).reason == "gate2_unknown_domain"
    assert _gate(verdict, 2).detail["host"] == "example.com"


def test_gate2_url_always_checked_even_for_primary_source():
    # sec_8k maps to Tier 1 when url is None, but a Tier-3 url bans it
    event = _make_event(source="sec_8k", url="https://www.fool.com/x")
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 2).reason == "gate2_banned_tier3"
    # fred with a Tier-2 url uses Tier 2, not the Tier-1 primary map
    fred = _make_event(source="fred", entity_ids=(), url="https://www.reuters.com/x", title="Yields outlook in weeks", raw_extra={"series": "DGS10"})
    verdict2 = apply_filter(fred, as_of=AS_OF)
    assert verdict2.passed is True
    assert _gate(verdict2, 2).detail["tier"] == 2


@pytest.mark.parametrize("url", [
    r"https://seekingalpha.com\@sec.gov/x",
    r"https://fool.com\@reuters.com/x",
])
def test_gate2_backslash_spoof_rejected_fail_closed(url):
    # WHATWG browsers treat "\" as "/", so these route to the banned
    # Tier-3 host even though urlparse().hostname would report the
    # Tier-1/2 host after "@". The filter must fail closed.
    verdict = apply_filter(_make_event(url=url), as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 2).reason == "gate2_unknown_domain"


@pytest.mark.parametrize("url", [
    "https://user@reuters.com/x",
    "https://user:pass@reuters.com/x",
    "https://user@www.sec.gov/x",
])
def test_gate2_userinfo_rejected(url):
    verdict = apply_filter(_make_event(url=url), as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 2).reason == "gate2_unknown_domain"


@pytest.mark.parametrize("url", [
    " https://www.sec.gov/x",
    "https://www.sec.gov/x ",
    "\thttps://www.sec.gov/x",
    "https://www.sec.gov/x\n",
    "\xa0https://www.sec.gov/x",
    "https://www.sec.gov/x\xa0",
    "https://www.sec.gov/\tx",
    "https://www.\xa0sec.gov/x",
])
def test_gate2_whitespace_or_control_rejected(url):
    # Leading/trailing ASCII and Unicode (NBSP) whitespace, and any
    # embedded whitespace/control, must be rejected, never stripped.
    verdict = apply_filter(_make_event(url=url), as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 2).reason == "gate2_unknown_domain"


# ---------------------------------------------------------------------------
# Gate 3
# ---------------------------------------------------------------------------

def test_gate3_novelty_at_zero_is_one():
    event = _make_event(event_time=AS_OF)
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is True
    assert verdict.novelty == 1.0
    assert _gate(verdict, 3).detail["novelty"] == 1.0


def test_gate3_stale_at_30_days():
    event = _make_event(event_time=AS_OF - timedelta(days=30))
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 3).reason == "gate3_stale"
    expected = math.exp(-30.0 / 7.0)
    assert verdict.novelty == pytest.approx(expected)
    assert verdict.novelty < 0.02
    assert verdict.novelty < NOVELTY_MIN_THRESHOLD


def test_gate3_threshold_boundary():
    # exp(-16/7)=0.1016 passes, exp(-17/7)=0.088 fails
    assert apply_filter(_make_event(event_time=AS_OF - timedelta(days=16)), as_of=AS_OF).passed is True
    stale = apply_filter(_make_event(event_time=AS_OF - timedelta(days=17)), as_of=AS_OF)
    assert stale.passed is False and _gate(stale, 3).reason == "gate3_stale"


def test_gate3_duplicate_by_content_hash():
    raw = {"natural_key": "dup-hash", "note": "same payload"}
    known = _make_event(raw=dict(raw), event_time=AS_OF - timedelta(hours=2), available_at=AS_OF - timedelta(hours=1))
    fresh = _make_event(raw=dict(raw), event_time=AS_OF, available_at=AS_OF)
    assert known.content_hash == fresh.content_hash and known.event_id != fresh.event_id
    verdict = apply_filter(fresh, as_of=AS_OF, known_events=[known])
    assert verdict.passed is False
    assert _gate(verdict, 3).reason == "gate3_duplicate"
    assert _gate(verdict, 3).detail["duplicate_of"] == known.event_id
    assert verdict.novelty == 0.0


def test_gate3_duplicate_by_normalized_title_and_entities():
    known = _make_event(title="Apple   Announces Earnings Tomorrow!", body="one", event_time=AS_OF - timedelta(hours=2), available_at=AS_OF - timedelta(hours=1))
    fresh = _make_event(title="apple announces earnings tomorrow", body="different body", raw_extra={"extra": "diff"})
    verdict = apply_filter(fresh, as_of=AS_OF, known_events=[known])
    assert verdict.passed is False
    assert _gate(verdict, 3).reason == "gate3_duplicate"
    assert _gate(verdict, 3).detail["duplicate_of"] == known.event_id


def test_gate3_empty_titles_do_not_falsely_collide():
    known = _make_event(title="", body="known body")
    fresh = _make_event(title="", body="fresh body", raw_extra={"extra": "x"})
    assert known.content_hash != fresh.content_hash
    verdict = apply_filter(fresh, as_of=AS_OF, known_events=[known])
    # empty titles guard: not a duplicate; stale/dupe aside it reaches gate 4
    assert _gate(verdict, 3).reason != "gate3_duplicate"


def test_gate3_future_known_ignored_pit_safe():
    raw = {"natural_key": "future-dup", "note": "same"}
    future = _make_event(raw=dict(raw), event_time=AS_OF + timedelta(days=1), available_at=AS_OF + timedelta(days=1))
    fresh = _make_event(raw=dict(raw), event_time=AS_OF, available_at=AS_OF)
    verdict = apply_filter(fresh, as_of=AS_OF, known_events=[future])
    assert verdict.passed is True


def test_gate3_self_event_id_excluded():
    event = _make_event()
    verdict = apply_filter(event, as_of=AS_OF, known_events=[event])
    assert verdict.passed is True


def test_gate3_duplicate_checked_before_staleness():
    raw = {"natural_key": "dup-stale", "note": "same"}
    known = _make_event(raw=dict(raw), event_time=AS_OF - timedelta(days=40), available_at=AS_OF - timedelta(days=40))
    stale_dup = _make_event(raw=dict(raw), event_time=AS_OF - timedelta(days=40), available_at=AS_OF - timedelta(days=39))
    verdict = apply_filter(stale_dup, as_of=AS_OF, known_events=[known])
    assert _gate(verdict, 3).reason == "gate3_duplicate"


# ---------------------------------------------------------------------------
# Gate 4
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("title", "horizon"),
    [
        ("Shares jump today in intraday trading", "INTRADAY"),
        ("Apple reports earnings tomorrow", "DAYS_1_5"),
        ("Analysts raise outlook for weeks ahead", "WEEKS_1_4"),
        ("Forecast for months ahead and next year", "MONTHS_1_12"),
        ("Structural permanent shift and overhaul", "STRUCTURAL"),
    ],
)
def test_gate4_keyword_coverage(title, horizon):
    verdict = apply_filter(_make_event(title=title), as_of=AS_OF)
    assert verdict.passed is True
    assert verdict.causal_horizon == horizon
    assert _gate(verdict, 4).detail["causal_horizon"] == horizon


@pytest.mark.parametrize(
    ("items", "horizon"),
    [
        ("1.03", "STRUCTURAL"),
        ("7.01", "INTRADAY"),
        ("2.02", "DAYS_1_5"),
        ("1.01", "WEEKS_1_4"),
        ("2.06", "MONTHS_1_12"),
    ],
)
def test_gate4_structured_8k_items(items, horizon):
    event = _make_event(title="Filing posted", body="See filing.", raw_extra={"items": items})
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is True
    assert verdict.causal_horizon == horizon


def test_gate4_structured_sources():
    form4 = _make_event(source="sec_form4", title="Filing posted", body="See filing.", raw_extra={"transaction_code": "P"})
    assert apply_filter(form4, as_of=AS_OF).causal_horizon == "DAYS_1_5"
    fred_cpi = _make_event(source="fred", entity_ids=(), title="Release posted", body="See release.", raw_extra={"series": "CPIAUCSL"})
    assert apply_filter(fred_cpi, as_of=AS_OF).causal_horizon == "MONTHS_1_12"
    fred_yield = _make_event(source="fred", entity_ids=(), title="Release posted", body="See release.", raw_extra={"series": "DGS10"})
    assert apply_filter(fred_yield, as_of=AS_OF).causal_horizon == "WEEKS_1_4"
    gpr_shock = _make_event(source="gpr", entity_ids=(), title="Release posted", body="See release.", raw_extra={"shock": True})
    assert apply_filter(gpr_shock, as_of=AS_OF).causal_horizon == "INTRADAY"
    gdelt_conflict = _make_event(source="gdelt", entity_ids=(), title="Release posted", body="See release.", raw_extra={"taxonomy": "conflict"})
    assert apply_filter(gdelt_conflict, as_of=AS_OF).causal_horizon == "INTRADAY"
    gdelt_sanctions = _make_event(source="gdelt", entity_ids=(), title="Release posted", body="See release.", raw_extra={"taxonomy": "sanctions"})
    assert apply_filter(gdelt_sanctions, as_of=AS_OF).causal_horizon == "WEEKS_1_4"
    polymaket = _make_event(source="polymarket", entity_ids=(), title="Market posted", body="See market.", raw_extra={"probability": 0.5})
    assert apply_filter(polymaket, as_of=AS_OF).causal_horizon == "INTRADAY"
    # Self-labeled raw horizons must NOT unlock Gate 4 on fluff text.
    for key in ("causal_horizon", "horizon"):
        fluff = _make_event(title="Zzz qqq", body="Zzz qqq.", raw_extra={key: "WEEKS_1_4"})
        verdict = apply_filter(fluff, as_of=AS_OF)
        assert verdict.passed is False
        assert _gate(verdict, 4).reason == "gate4_unclassified"


def test_gate4_unclassified():
    event = _make_event(title="Update posted", body="See attached note.")
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False
    assert [g.gate for g in verdict.gate_results] == [1, 2, 3, 4]
    assert _gate(verdict, 4).reason == "gate4_unclassified"
    assert verdict.causal_horizon == "" and verdict.confidence == 0.0


@pytest.mark.parametrize("raw_extra", [{"horizon": "STRUCTURAL"}, {"causal_horizon": "STRUCTURAL"}, {"horizon": "INTRADAY"}, {"causal_horizon": "INTRADAY"}])
def test_gate4_raw_horizon_bypass_rejected(raw_extra):
    # External raw payloads must not bypass Gate 4 by self-labeling.
    event = _make_event(title="Zzz qqq", body="Zzz qqq.", raw_extra=raw_extra)
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 4).reason == "gate4_unclassified"
    assert verdict.causal_horizon == "" and verdict.confidence == 0.0


@pytest.mark.parametrize("title", [
    "Apple stock is live on the app",
    "Results are posted on the site",
    "Trading is available in the app",
    "It files under miscellaneous",
])
def test_gate4_bare_live_files_trading_results_fluff_rejected(title):
    # Bare live/files/trading/results without compound financial phrases
    # are fluff and must not classify.
    event = _make_event(title=title, body="See note.")
    verdict = apply_filter(event, as_of=AS_OF)
    assert verdict.passed is False
    assert _gate(verdict, 4).reason == "gate4_unclassified"


# ---------------------------------------------------------------------------
# Order, confidence, determinism, audit
# ---------------------------------------------------------------------------

def test_gate_order_short_circuits():
    # gate1 failure + tier3 + stale + unclassified => only gate1
    bad_entity = _make_event(entity_ids=("equity:US:UNKNOWN",), url="https://www.fool.com/x", event_time=AS_OF - timedelta(days=30), title="Update posted")
    v1 = apply_filter(bad_entity, as_of=AS_OF)
    assert [g.gate for g in v1.gate_results] == [1] and v1.confidence == 0.0
    # gate2 failure + stale => gates 1,2 only
    tier3_stale = _make_event(url="https://www.fool.com/x", event_time=AS_OF - timedelta(days=30))
    v2 = apply_filter(tier3_stale, as_of=AS_OF)
    assert [g.gate for g in v2.gate_results] == [1, 2]
    # gate3 failure + unclassified => gates 1,2,3 only
    stale = _make_event(event_time=AS_OF - timedelta(days=30), title="Update posted")
    v3 = apply_filter(stale, as_of=AS_OF)
    assert [g.gate for g in v3.gate_results] == [1, 2, 3]


def test_confidence_formula():
    # tier2 0.7 * precision 1.0 * novelty 1.0 * weeks 1.0 = 0.7
    weeks = _make_event(url="https://www.reuters.com/x", title="Outlook raised for weeks ahead")
    assert apply_filter(weeks, as_of=AS_OF).confidence == pytest.approx(0.7)
    # tier1 1.0 * 1.0 * 1.0 * intraday 0.5 = 0.5
    intra = _make_event(title="Shares jump today")
    assert apply_filter(intra, as_of=AS_OF).confidence == pytest.approx(0.5)
    # tier1 1.0 * precision 0.7 * 1.0 * days 0.8 = 0.56
    alias_only = _make_event(raw_extra={"mention_text": "Apple"})
    verdict = apply_filter(alias_only, as_of=AS_OF)
    assert verdict.confidence == pytest.approx(0.7 * 0.8)
    # aged novelty flows through: 7 days => exp(-1) * tier * precision * horizon
    aged = _make_event(event_time=AS_OF - timedelta(days=7), title="Outlook raised for weeks ahead")
    verdict2 = apply_filter(aged, as_of=AS_OF)
    assert verdict2.novelty == pytest.approx(math.exp(-1.0))
    assert verdict2.confidence == pytest.approx(math.exp(-1.0) * 1.0 * 1.0 * 1.0)


def test_determinism():
    event = _make_event()
    first = apply_filter(event, as_of=AS_OF)
    second = apply_filter(event, as_of=AS_OF)
    assert first == second
    known = _make_event(title="Apple announces earnings tomorrow")
    third = apply_filter(event, as_of=AS_OF, known_events=[known])
    fourth = apply_filter(event, as_of=AS_OF, known_events=[known])
    assert third == fourth


def test_rejection_audit_via_store(tmp_path):
    store = IntelStore(tmp_path / "intel.db")
    rejected_event = _make_event(url="https://www.fool.com/x")
    verdict = apply_filter(rejected_event, as_of=AS_OF)
    assert verdict.passed is False
    store.insert_rejected(verdict)
    stored = store.rejected_verdicts()
    assert len(stored) == 1
    assert stored[0].event_id == verdict.event_id
    assert stored[0].filter_version == FILTER_VERSION
    assert stored[0].ontology_version == verdict.ontology_version
    assert stored[0].gate_results[-1].reason == "gate2_banned_tier3"
    assert store.counts()["rejected"] == 1
    # passing verdicts cannot be inserted as rejections
    passed = apply_filter(_make_event(), as_of=AS_OF)
    assert passed.passed is True
    with pytest.raises(ValueError):
        store.insert_rejected(passed)


def test_filter_and_store_rejected_helper(tmp_path):
    store = IntelStore(tmp_path / "intel.db")
    rejected_event = _make_event(entity_ids=("equity:US:UNKNOWN",))
    verdict = filter_and_store_rejected(rejected_event, as_of=AS_OF, store=store)
    assert verdict.passed is False
    assert [v.event_id for v in store.rejected_verdicts()] == [rejected_event.event_id]
    passed_event = _make_event()
    passed = filter_and_store_rejected(passed_event, as_of=AS_OF, store=store)
    assert passed.passed is True
    assert len(store.rejected_verdicts()) == 1
