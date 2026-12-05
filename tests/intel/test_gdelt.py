"""SPEC-W3-06: offline tests for the GDELT shock connector.

Every test injects the HTTP transport and sleeper, so the suite makes zero
network calls.  Coverage tracks the spec invariants: taxonomy classification,
dedupe, ingestion-lag gating (I1), intensity window/availability boundaries
(I2), error degradation (I3) and the 5-second rate limit (I4).
"""

from __future__ import annotations

import itertools
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from src.intel.connectors.gdelt import (
    GDELT_CONNECTOR_VERSION,
    GDELT_DOC_API_URL,
    GDELT_INGESTION_LAG,
    GDELT_MIN_REQUEST_INTERVAL_SECONDS,
    PENDING_FILTER_VERSION,
    SHOCK_TAXONOMY,
    TRUSTED_GDELT_DOMAINS,
    GdeltFetchResult,
    classify_shock,
    fetch_events,
    shock_intensity,
)
from src.intel import IntelStore
from src.intel.models import (
    IntelEvent,
    compute_content_hash,
    compute_event_id,
)
from src.intel.ontology import ONTOLOGY_VERSION

UTC = timezone.utc
START = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
END = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
NOW = datetime(2026, 3, 1, 12, 30, tzinfo=UTC)


def _article(
    *,
    title: str,
    url: str,
    domain: str | None = "reuters.com",
    language: str | None = "English",
    seendate: str = "20260301T100000Z",
) -> dict:
    article = {"title": title, "url": url, "seendate": seendate}
    if domain is not None:
        article["domain"] = domain
    if language is not None:
        article["language"] = language
    return article


def _fetch(payload_or_get, **overrides) -> GdeltFetchResult:
    http_get = (
        payload_or_get
        if callable(payload_or_get)
        else (lambda _url: json.dumps(payload_or_get))
    )
    kwargs = {
        "query": "oil",
        "start": START,
        "end": END,
        "http_get": http_get,
        "sleeper": lambda _seconds: None,
        "retrieved_at": NOW,
    }
    kwargs.update(overrides)
    return fetch_events(**kwargs)


_seq = itertools.count()


def _event(
    event_time: datetime,
    *,
    available_at: datetime | None = None,
    title: str = "",
    body: str = "",
    categories: tuple[str, ...] | None = None,
) -> IntelEvent:
    seq = next(_seq)
    natural_key = f"test-natural-{seq}-{event_time.isoformat()}"
    raw: dict = {"macro": True, "natural_key": natural_key}
    if categories is not None:
        raw["shock_categories"] = list(categories)
    available = event_time if available_at is None else available_at
    return IntelEvent(
        event_id=compute_event_id("gdelt", natural_key, available),
        source="gdelt",
        source_version=GDELT_CONNECTOR_VERSION,
        event_time=event_time,
        available_at=available,
        retrieved_at=available,
        entity_ids=(),
        title=title,
        body=body,
        url=None,
        content_hash=compute_content_hash(raw),
        revision_id=f"rev-{seq}",
        raw=raw,
        ontology_version=ONTOLOGY_VERSION,
        filter_version=PENDING_FILTER_VERSION,
    )


# ---------------------------------------------------------------------------
# Constants and taxonomy
# ---------------------------------------------------------------------------


def test_constants_match_spec() -> None:
    assert GDELT_CONNECTOR_VERSION == "1.0.0"
    assert PENDING_FILTER_VERSION == "4g-pending"
    assert GDELT_INGESTION_LAG == timedelta(minutes=20)
    assert GDELT_MIN_REQUEST_INTERVAL_SECONDS == 5.0
    assert GDELT_DOC_API_URL == "https://api.gdeltproject.org/api/v2/doc/doc"
    assert TRUSTED_GDELT_DOMAINS == frozenset(
        {
            "reuters.com",
            "apnews.com",
            "ft.com",
            "wsj.com",
            "bloomberg.com",
            "economist.com",
            "federalreserve.gov",
            "bls.gov",
            "sec.gov",
            "fred.stlouisfed.org",
            "gdeltproject.org",
        }
    )
    assert SHOCK_TAXONOMY["conflict"] == (
        "WAR",
        "ARMEDCONFLICT",
        "TERROR",
        "MILITARY",
    )
    assert SHOCK_TAXONOMY["sanctions"] == (
        "SANCTION",
        "EMBARGO",
        "EXPORT_CONTROL",
    )
    assert SHOCK_TAXONOMY["supply_chain"] == (
        "BLOCKADE",
        "PORT",
        "SHIPPING",
        "STRIKE",
        "LOGISTICS",
    )
    assert SHOCK_TAXONOMY["energy"] == ("OIL", "GAS", "PIPELINE", "OPEC")


def test_classify_shock_covers_all_buckets_and_separator_variants() -> None:
    samples = {
        "conflict": ("war", "armedconflict", "ARMED CONFLICT", "terror", "military"),
        "sanctions": (
            "sanction",
            "embargo",
            "export_control",
            "EXPORT CONTROL",
            "export-control",
        ),
        "supply_chain": (
            "blockade",
            "port",
            "shipping",
            "strike",
            "logistics",
        ),
        "energy": ("oil", "gas", "pipeline", "OPEC"),
    }
    for expected, texts in samples.items():
        for text in texts:
            assert expected in classify_shock(text), (expected, text)


def test_classify_shock_matches_safe_plural_and_inflection_forms() -> None:
    samples = {
        "conflict": (
            "wars",
            "armed conflicts",
            "terrorism",
            "terrorist",
            "terrorists",
        ),
        "sanctions": (
            "sanctions",
            "sanctioned",
            "sanctioning",
            "embargoes",
            "embargoed",
            "export controls",
        ),
        "supply_chain": ("blockades", "blockaded", "ports", "strikes"),
        "energy": ("oils", "pipelines"),
    }
    for expected, texts in samples.items():
        for text in texts:
            assert expected in classify_shock(text), (expected, text)


def test_classify_shock_rejects_substring_false_positives() -> None:
    assert classify_shock(
        "warn hardware report support passport gasp"
    ) == ()
    assert classify_shock("warm gasoline") == ()


def test_classify_shock_returns_sorted_unique_multi_category() -> None:
    assert classify_shock("OPEC oil embargo and port strike") == (
        "energy",
        "sanctions",
        "supply_chain",
    )
    assert classify_shock("War, oil and sanction") == (
        "conflict",
        "energy",
        "sanctions",
    )


def test_classify_shock_word_boundaries_and_empty_match() -> None:
    # PORT must never match REPORT / SUPPORT / PASSPORT / IMPORTANT.
    assert classify_shock("report support passport important") == ()
    assert classify_shock("warm gasoline") == ()
    assert classify_shock("port closure") == ("supply_chain",)
    assert classify_shock("") == ()
    assert classify_shock("nothing geopolitical here") == ()


# ---------------------------------------------------------------------------
# Fetch: dedupe, lag, event shape
# ---------------------------------------------------------------------------


def test_fetch_dedupes_by_url_and_normalized_title_hash() -> None:
    payload = {
        "articles": [
            _article(
                title="Oil pipeline fire", url="https://reuters.com/a"
            ),
            # Same URL, different headline: duplicate by URL.
            _article(
                title="A different headline", url="https://reuters.com/a"
            ),
            # Different URL, identical title: duplicate by title hash.
            _article(
                title="Oil pipeline fire",
                url="https://apnews.com/b",
                domain=None,
            ),
            # Normalizes to the same title (punctuation/case ignored).
            _article(
                title="OIL PIPELINE FIRE!",
                url="https://ft.com/c",
                domain=None,
            ),
            _article(
                title="Gas prices rise", url="https://reuters.com/d"
            ),
        ]
    }
    result = _fetch(payload)
    assert result.errors == ()
    assert len(result.events) == 2
    assert len({event.event_id for event in result.events}) == 2
    assert [event.url for event in result.events] == [
        "https://reuters.com/a",
        "https://reuters.com/d",
    ]
    first = result.events[0]
    assert first.raw["macro"] is True
    assert list(first.raw["shock_categories"]) == ["energy"]
    assert first.raw["domain"] == "reuters.com"
    assert first.raw["url"] == "https://reuters.com/a"
    assert "natural_key" in first.raw


def test_fetch_empty_titles_do_not_collapse_distinct_urls() -> None:
    payload = {
        "articles": [
            _article(title="", url="https://reuters.com/one"),
            _article(title="", url="https://reuters.com/two"),
        ]
    }
    result = _fetch(payload)
    assert result.errors == ()
    assert [event.url for event in result.events] == [
        "https://reuters.com/one",
        "https://reuters.com/two",
    ]


def test_fetch_dedupes_on_normalized_url() -> None:
    payload = {
        "articles": [
            _article(title="Oil fire", url="https://reuters.com/a"),
            _article(
                title="Different headline",
                url="HTTPS://WWW.REUTERS.COM/a/",
                domain=None,
            ),
        ]
    }
    result = _fetch(payload)
    assert result.errors == ()
    assert len(result.events) == 1


def test_fetch_applies_ingestion_lag_and_store_round_trip(tmp_path) -> None:
    payload = {
        "articles": [
            _article(
                title="Red Sea shipping blockade",
                url="https://reuters.com/shipping",
                seendate="20260301T100000Z",
            )
        ]
    }
    result = _fetch(payload)
    assert result.errors == ()
    (event,) = result.events

    assert event.event_time == datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
    # I1: never available before seendate + ingestion lag.
    assert event.available_at == event.event_time + GDELT_INGESTION_LAG
    assert event.source == "gdelt"
    assert event.source_version == GDELT_CONNECTOR_VERSION
    assert event.entity_ids == ()
    assert event.filter_version == PENDING_FILTER_VERSION
    assert event.ontology_version == ONTOLOGY_VERSION
    assert event.revision_id
    assert list(event.raw["shock_categories"]) == ["supply_chain"]

    store = IntelStore(tmp_path / "intel.sqlite")
    assert store.append(result.events) == 1
    assert store.append(result.events) == 0

    before = store.events_as_of(
        event.available_at - timedelta(microseconds=1)
    )
    assert before == ()
    after = store.events_as_of(event.available_at)
    assert len(after) == 1
    assert after[0].event_id == event.event_id
    assert after[0].content_hash == event.content_hash


def test_fetch_is_deterministic_across_calls() -> None:
    payload = {
        "articles": [
            _article(title="Pipeline fire", url="https://reuters.com/x")
        ]
    }
    first = _fetch(payload)
    second = _fetch(payload)
    assert [event.event_id for event in first.events] == [
        event.event_id for event in second.events
    ]
    assert [event.revision_id for event in first.events] == [
        event.revision_id for event in second.events
    ]


# ---------------------------------------------------------------------------
# Fetch: error degradation (I3)
# ---------------------------------------------------------------------------


def test_transport_error_degrades_to_errors() -> None:
    def boom(_url: str) -> bytes:
        raise RuntimeError("connection reset")

    result = _fetch(boom)
    assert result.events == ()
    assert len(result.errors) == 1
    assert "gdelt fetch failed" in result.errors[0]


def test_invalid_json_degrades_to_errors() -> None:
    result = _fetch(lambda _url: b"{not-json")
    assert result.events == ()
    assert len(result.errors) == 1


def test_missing_articles_schema_degrades_to_errors() -> None:
    result = _fetch({"status": "ok", "articles": None})
    assert result.events == ()
    assert len(result.errors) == 1
    assert "articles" in result.errors[0]


def test_malformed_article_is_skipped_but_valid_article_survives() -> None:
    payload = {
        "articles": [
            "not-an-object",
            _article(
                title="Broken date",
                url="https://reuters.com/bad-date",
                seendate="yesterday",
            ),
            {"title": "No URL", "domain": "reuters.com", "language": "English"},
            _article(
                title="Oil refinery outage",
                url="https://reuters.com/good",
            ),
        ]
    }
    result = _fetch(payload)
    assert len(result.events) == 1
    assert result.events[0].title == "Oil refinery outage"
    assert len(result.errors) == 3
    assert all(isinstance(error, str) for error in result.errors)
    assert any("seendate" in error for error in result.errors)
    assert any("url" in error for error in result.errors)


def test_hostile_dates_degrade_to_errors_without_raising() -> None:
    payload = {
        "articles": [
            _article(
                title="Year 9999",
                url="https://reuters.com/y9999",
                seendate="99991231T235959Z",
            ),
            _article(
                title="Underflow",
                url="https://reuters.com/under",
                seendate="0001-01-01T00:00:00+05:00",
            ),
            _article(
                title="Overflow",
                url="https://reuters.com/over",
                seendate="9999-12-31T23:59:59-05:00",
            ),
            _article(
                title="Valid",
                url="https://reuters.com/ok",
                seendate="20260301T100000Z",
            ),
        ]
    }
    result = _fetch(payload)
    assert [event.title for event in result.events] == ["Valid"]
    assert len(result.errors) == 3
    assert all("seendate" in error for error in result.errors)


# ---------------------------------------------------------------------------
# Fetch: rate limit (I4)
# ---------------------------------------------------------------------------


def test_rate_limit_sleeper_gets_at_least_five_seconds() -> None:
    calls: list[float] = []
    payload = {
        "articles": [
            _article(title="Oil", url="https://reuters.com/rl")
        ]
    }
    result = _fetch(payload, delay=0.1, sleeper=calls.append)
    assert result.errors == ()
    assert len(calls) == 1
    assert calls[0] >= GDELT_MIN_REQUEST_INTERVAL_SECONDS
    assert calls[0] == GDELT_MIN_REQUEST_INTERVAL_SECONDS


def test_rate_limit_keeps_larger_explicit_delay() -> None:
    calls: list[float] = []
    _fetch(
        {"articles": []},
        delay=12.5,
        sleeper=calls.append,
    )
    assert calls == [12.5]


def test_rate_limit_clamps_non_finite_delay() -> None:
    for bad_delay in (float("nan"), float("inf"), float("-inf")):
        calls: list[float] = []
        _fetch(
            {"articles": []},
            delay=bad_delay,
            sleeper=calls.append,
        )
        assert calls == [GDELT_MIN_REQUEST_INTERVAL_SECONDS], bad_delay


def test_request_url_restricts_language_and_domains() -> None:
    captured: dict[str, str] = {}

    def get(url: str) -> str:
        captured["url"] = url
        return json.dumps({"articles": []})

    result = _fetch(get)
    assert result.errors == ()
    parsed = urlsplit(captured["url"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == GDELT_DOC_API_URL
    params = parse_qs(parsed.query)
    query = params["query"][0]
    assert "sourcelang:english" in query
    assert "domain:reuters.com" in query
    assert params["mode"] == ["artlist"]
    assert params["format"] == ["json"]
    assert params["maxrecords"] == ["250"]
    assert params["startdatetime"] == ["20260301090000"]
    assert params["enddatetime"] == ["20260301120000"]


# ---------------------------------------------------------------------------
# Fetch: language and trusted-domain filtering
# ---------------------------------------------------------------------------


def test_english_and_trusted_domain_filtering_with_subdomains() -> None:
    payload = {
        "articles": [
            _article(title="One", url="https://www.reuters.com/1"),
            _article(
                title="Two",
                url="https://uk.reuters.com/2",
                domain="uk.reuters.com",
            ),
            _article(
                title="Three",
                url="https://example.com/3",
                domain="example.com",
            ),
            _article(
                title="Four",
                url="https://reuters.com/4",
                language="Spanish",
            ),
            # Domain absent: derived from the URL host.
            _article(
                title="Five",
                url="https://www.apnews.com/5",
                domain=None,
                language="English",
            ),
            # Not a subdomain of reuters.com.
            _article(
                title="Six",
                url="https://notreuters.com/6",
                domain="notreuters.com",
            ),
            _article(
                title="Seven",
                url="https://bloomberg.com/7",
                domain="bloomberg.com",
                language="eng",
            ),
        ]
    }
    result = _fetch(payload)
    assert result.errors == ()
    assert [event.title for event in result.events] == [
        "One",
        "Two",
        "Five",
        "Seven",
    ]


def test_fetch_requires_explicit_english_language() -> None:
    non_string = _article(title="Numeric", url="https://reuters.com/numeric")
    non_string["language"] = 123
    payload = {
        "articles": [
            _article(title="En", url="https://reuters.com/en", language="en"),
            _article(title="Eng", url="https://reuters.com/eng", language="Eng"),
            _article(
                title="English",
                url="https://reuters.com/english",
                language="English",
            ),
            _article(
                title="Suffix",
                url="https://reuters.com/suffix",
                language="englishfoo",
            ),
            _article(
                title="Region",
                url="https://reuters.com/region",
                language="English (US)",
            ),
            _article(
                title="Spanish",
                url="https://reuters.com/es",
                language="Spanish",
            ),
            _article(
                title="Missing",
                url="https://reuters.com/missing",
                language=None,
            ),
            non_string,
        ]
    }
    result = _fetch(payload)
    assert result.errors == ()
    assert [event.title for event in result.events] == ["En", "Eng", "English"]


def test_fetch_validates_url_host_against_claimed_domain() -> None:
    payload = {
        "articles": [
            _article(
                title="Suffix attack",
                url="https://reuters.com.evil.org/a",
                domain="reuters.com",
            ),
            _article(
                title="Other host",
                url="https://x.com/a",
                domain="reuters.com",
            ),
            _article(
                title="Wrong parent",
                url="https://reuters.com/b",
                domain="apnews.com",
            ),
            _article(
                title="FTP",
                url="ftp://reuters.com/c",
                domain="reuters.com",
            ),
            _article(
                title="No host",
                url="https:///d",
                domain="reuters.com",
            ),
            _article(
                title="Parent ok",
                url="https://uk.reuters.com/e",
                domain="reuters.com",
            ),
        ]
    }
    result = _fetch(payload)
    assert [event.title for event in result.events] == ["Parent ok"]
    assert len(result.errors) == 2
    assert all("invalid url" in error for error in result.errors)


def test_custom_allowed_domains_override_default() -> None:
    captured: dict[str, str] = {}

    def get(url: str) -> str:
        captured["url"] = url
        return json.dumps(
            {
                "articles": [
                    _article(
                        title="Kept",
                        url="https://example.com/kept",
                        domain="example.com",
                    ),
                    _article(
                        title="Dropped",
                        url="https://reuters.com/dropped",
                    ),
                ]
            }
        )

    result = _fetch(get, allowed_domains=frozenset({"example.com"}))
    assert [event.title for event in result.events] == ["Kept"]
    query = parse_qs(urlsplit(captured["url"]).query)["query"][0]
    assert "domain:example.com" in query
    assert "domain:reuters.com" not in query


# ---------------------------------------------------------------------------
# shock_intensity (I2)
# ---------------------------------------------------------------------------


def test_shock_intensity_is_strict_half_open_window_and_availability_gated() -> None:
    as_of = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    lower = as_of - timedelta(hours=24)

    at_lower_boundary = _event(lower, categories=("energy",))
    just_inside = _event(
        lower + timedelta(seconds=1), categories=("energy",)
    )
    at_as_of = _event(as_of, categories=("conflict",))
    future_event_time = _event(
        as_of + timedelta(seconds=1), categories=("conflict",)
    )
    future_availability = _event(
        as_of - timedelta(hours=1),
        available_at=as_of + timedelta(seconds=1),
        categories=("sanctions",),
    )
    title_fallback = _event(
        as_of - timedelta(hours=2),
        title="Port workers strike",
        body="",
    )

    counts = shock_intensity(
        [
            at_lower_boundary,
            just_inside,
            at_as_of,
            future_event_time,
            future_availability,
            title_fallback,
        ],
        as_of=as_of,
        window_hours=24,
    )

    assert set(counts) == set(SHOCK_TAXONOMY)
    assert all(isinstance(value, float) for value in counts.values())
    # event_time == as_of - 24h is excluded; +1s is included.
    assert counts == {
        "conflict": 1.0,
        "sanctions": 0.0,
        "supply_chain": 1.0,
        "energy": 1.0,
    }


def test_shock_intensity_always_returns_all_four_float_keys() -> None:
    counts = shock_intensity(
        [], as_of=datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    )
    assert counts == {
        "conflict": 0.0,
        "sanctions": 0.0,
        "supply_chain": 0.0,
        "energy": 0.0,
    }
    assert all(isinstance(value, float) for value in counts.values())


def test_shock_intensity_rejects_naive_as_of_and_bad_window() -> None:
    event = _event(datetime(2026, 3, 1, 11, 0, tzinfo=UTC))
    with pytest.raises(ValueError):
        shock_intensity([event], as_of=datetime(2026, 3, 1, 12, 0))
    with pytest.raises(ValueError):
        shock_intensity(
            [event], as_of=datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
            window_hours=0,
        )
    with pytest.raises(ValueError):
        shock_intensity(
            [event], as_of=datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
            window_hours=-1,
        )


def test_shock_intensity_rejects_non_finite_or_overflowing_window() -> None:
    as_of = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    for window in (
        float("nan"),
        float("inf"),
        float("-inf"),
        10**9,
        10**20,
        10**1000,
    ):
        with pytest.raises(ValueError):
            shock_intensity([], as_of=as_of, window_hours=window)
