"""Universe curator + news ingestion tests (all transports mocked, no network)."""

from __future__ import annotations

import json

import pytest

import config
from src.news import NewsItem, _parse_feed, fetch_policy_news, fetch_symbol_news
from curate_universe import (
    SECTOR_GROUPS,
    _normalize_sector_label,
    _sector_of,
    _validate_selection,
)

NOW = __import__("datetime").datetime(2026, 8, 28, tzinfo=__import__("datetime").timezone.utc)


# ---------------------------------------------------------------------------
# RSS parsing + news connectors
# ---------------------------------------------------------------------------

RSS_SAMPLE = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<item><title>NVDA surges on datacenter demand</title>
<pubDate>Thu, 27 Aug 2026 14:00:00 GMT</pubDate>
<link>https://example.com/a</link></item>
<item><title>NVDA old headline</title>
<pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate>
<link>https://example.com/b</link></item>
</channel></rss>"""


def test_parse_feed_rss_extracts_items():
    items = _parse_feed(RSS_SAMPLE)
    assert len(items) == 2
    assert items[0].title.startswith("NVDA surges")
    assert items[0].published is not None and items[0].published.year == 2026


def test_symbol_news_filters_stale_and_caps(tmp_path):
    sleeps: list[float] = []
    items = fetch_symbol_news(
        "NVDA",
        lookback_days=7,
        max_items=5,
        http_get=lambda url, timeout=20.0: RSS_SAMPLE,
        sleeper=sleeps.append,
        now=NOW,
        legacy_enabled=True,
    )
    assert len(items) == 1  # the 2024 headline is filtered out
    assert items[0].source == "news:NVDA"
    assert len(sleeps) == 1  # rate limiting engaged


def test_dead_feed_degrades_to_empty_not_raise():
    def boom(url, timeout=20.0):
        raise OSError("down")

    assert fetch_symbol_news(
        "NVDA", http_get=boom, sleeper=lambda s: None, now=NOW, legacy_enabled=True
    ) == []
    assert fetch_policy_news(http_get=boom, sleeper=lambda s: None, now=NOW) == []


# ---------------------------------------------------------------------------
# Deterministic post-validation
# ---------------------------------------------------------------------------

def _stats(sym: str, dollar_vol: float = 500_000_000) -> dict:
    return {
        "avg_dollar_vol": dollar_vol,
        "ret_20d_pct": 1.0,
        "ret_60d_pct": 2.0,
        "ann_vol_pct": 20.0,
        "drawdown_60d_pct": -3.0,
        "corr_spy": 0.5,
    }


@pytest.fixture(autouse=True)
def _small_settings(monkeypatch):
    monkeypatch.setattr(config, "UNIVERSE_CURATOR_TARGET_SIZE", 32)
    monkeypatch.setattr(config, "CURATOR_LIQUIDITY_FLOOR_USD", 50_000_000)
    monkeypatch.setattr(config, "CURATOR_MAX_PER_SECTOR", 6)


def test_hallucinated_and_malformed_symbols_dropped():
    raw = ["NVDA", "FAKECOIN", "nvda", "x!"]
    pool, audit = _validate_selection(
        raw, {"NVDA": _stats("NVDA")}, target_size=32
    )
    assert pool[2] == "NVDA"  # after force-included BTC/ETH
    assert any("FAKECOIN" in a for a in audit)


def test_liquidity_floor_enforced_by_code():
    raw = ["NVDA", "SPY"]
    quant = {"NVDA": _stats("NVDA", 10_000_000), "SPY": _stats("SPY", 20_000_000_000)}
    pool, _ = _validate_selection(raw, quant, target_size=32)
    assert pool[2] == "SPY"  # NVDA floor-dropped; crypto force-kept


def test_sector_cap_forces_breadth(monkeypatch):
    monkeypatch.setattr(config, "CURATOR_MAX_PER_SECTOR", 3)
    raw = ["XLK", "AAPL", "MSFT", "NVDA", "AVGO", "AMD", "NFLX", "SPY"]
    quant = {s: _stats(s) for s in raw}
    # 6 tech candidates vs cap 3 -> LLM-order priority keeps the first three.
    pool, audit = _validate_selection(raw, quant, target_size=32)
    tech = [s for s in pool if SECTOR_GROUPS.get(s) == "tech"]
    assert tech == ["XLK", "AAPL", "MSFT"]
    assert "NVDA" not in pool
    assert any("sector" in a for a in audit)
    assert "SPY" in pool


def test_crypto_always_included_and_first():
    raw = ["SPY", "NVDA"]
    quant = {s: _stats(s) for s in raw}
    # BTC/ETH absent from the model's proposal -> code force-includes them.
    pool, _ = _validate_selection(raw, quant, target_size=32)
    assert pool[0] == "BTC/USD" and pool[1] == "ETH/USD"


def test_truncation_to_target_size():
    raw = [s for s in SECTOR_GROUPS]  # every mapped symbol
    quant = {s: _stats(s) for s in raw}
    pool, _ = _validate_selection(raw, quant, target_size=12)
    assert len(pool) == 12
    assert pool[0] == "BTC/USD"


def test_sector_of_unknown_is_other():
    assert _sector_of("ZZZZ") == "other"
    assert _sector_of("NVDA") == "tech"


def test_research_body_uses_supported_reasoning_shape(monkeypatch):
    monkeypatch.setenv(config.LLM_API_KEY_ENV, "dummy-key-for-tests")
    from curate_universe import _gemini_select

    captured: dict = {}

    def transport(url, *, headers, body):
        captured.update(body)
        return {"choices": [{"message": {"content": json.dumps({"symbols": ["SPY"], "rationale": {}, "macro_note": ""})}}]}

    _gemini_select("sys", "user", transport=transport)
    assert captured["max_tokens"] >= 8000
    assert captured.get("reasoning_effort") == "low"
    assert "reasoning" not in captured  # the rejected enabled:false shape


# ---------------------------------------------------------------------------
# SPEC-W7-07h: sector-label normalization + 120-stock override bucketing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("technology", "tech"),
        ("Information Technology", "tech"),
        ("TECH", "tech"),
        ("healthcare", "health"),
        ("Health Care", "health"),
        ("health", "health"),
        ("financial", "financials"),
        ("Finance", "financials"),
        ("financials", "financials"),
        ("consumer discretionary", "cons_disc"),
        ("Consumer Discretionary", "cons_disc"),
        ("cons_disc", "cons_disc"),
        ("consumer staples", "cons_staples"),
        ("cons_staples", "cons_staples"),
        ("communication services", "comm"),
        ("telecom", "comm"),
        ("comm", "comm"),
        ("real estate", "reit"),
        ("REIT", "reit"),
        ("basic materials", "materials"),
        ("Materials", "materials"),
        ("energy", "energy"),
        ("industrials", "industrials"),
        ("utilities", "utilities"),
        ("broad", "broad"),
        ("rates_credit", "rates_credit"),
        ("Rates Credit", "rates_credit"),
        ("metals", "metals"),
        ("intl", "intl"),
        ("International", "intl"),
    ],
)
def test_normalize_sector_label_aliases(raw, expected):
    assert _normalize_sector_label(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "other", "Other", "UNKNOWN", "unknown", "misc"])
def test_normalize_sector_label_empty_or_unknown_is_none(raw):
    assert _normalize_sector_label(raw) is None


def test_normalize_sector_label_unknown_narrow_returns_none():
    assert _normalize_sector_label("semiconductors") is None
    assert _normalize_sector_label("banks") is None
    assert _normalize_sector_label(123) is None


def test_validate_selection_120_dynamic_with_sector_overrides(monkeypatch):
    monkeypatch.setattr(config, "CURATOR_MAX_PER_SECTOR", 25)
    broad = [
        "tech", "financials", "health", "energy", "industrials",
        "cons_disc", "cons_staples", "comm", "materials", "utilities",
        "reit", "broad", "rates_credit", "metals", "intl",
    ]
    # Exercise alias normalization in the bulk path, not just canonical ids.
    alias_for = {
        "tech": "technology",
        "financials": "Finance",
        "health": "healthcare",
        "energy": "Energy",
        "industrials": "Industrials",
        "cons_disc": "consumer discretionary",
        "cons_staples": "Consumer Staples",
        "comm": "telecom",
        "materials": "basic materials",
        "utilities": "Utilities",
        "reit": "real estate",
        "broad": "Broad",
        "rates_credit": "Rates Credit",
        "metals": "Metals",
        "intl": "International",
    }
    symbols = [f"DYN{i:03d}" for i in range(120)]
    quant = {s: _stats(s) for s in symbols}
    overrides = {
        sym: alias_for[broad[i % len(broad)]] for i, sym in enumerate(symbols)
    }
    pool, audit = _validate_selection(
        symbols, quant, target_size=120, sector_overrides=overrides
    )
    assert len(pool) == 120
    assert pool[0] == "BTC/USD" and pool[1] == "ETH/USD"
    assert not any("sector" in a and "at cap" in a for a in audit)
    # Every kept equity has a real bucket (none collapsed into "other").
    for sym in pool[2:]:
        assert _normalize_sector_label(overrides[sym]) is not None
    # Bottleneck proof: the same 120 names without overrides all collide in
    # "other" and cap out far below 120.
    pool_no_overrides, _ = _validate_selection(
        symbols, quant, target_size=120
    )
    assert len(pool_no_overrides) < 30


def test_validate_selection_sector_overrides_cap_enforced(monkeypatch):
    monkeypatch.setattr(config, "CURATOR_MAX_PER_SECTOR", 2)
    raw = ["DYN000", "DYN001", "DYN002", "DYN003"]
    quant = {s: _stats(s) for s in raw}
    overrides = {s: "technology" for s in raw}
    pool, audit = _validate_selection(
        raw, quant, target_size=32, sector_overrides=overrides
    )
    assert pool == ["BTC/USD", "ETH/USD", "DYN000", "DYN001"]
    assert any("sector 'tech' at cap" in a for a in audit)


def test_validate_selection_sector_groups_priority_over_overrides(monkeypatch):
    monkeypatch.setattr(config, "CURATOR_MAX_PER_SECTOR", 1)
    raw = ["NVDA", "DYN000"]
    quant = {s: _stats(s) for s in raw}
    # NVDA is in SECTOR_GROUPS as tech; its override says healthcare but must
    # not win. DYN000 -> tech, so the tech cap of 1 drops DYN000.
    overrides = {"NVDA": "healthcare", "DYN000": "technology"}
    pool, audit = _validate_selection(
        raw, quant, target_size=32, sector_overrides=overrides
    )
    assert pool == ["BTC/USD", "ETH/USD", "NVDA"]
    assert any("DYN000" in a and "sector 'tech' at cap" in a for a in audit)


def test_validate_selection_sector_overrides_unknown_falls_back_to_other(monkeypatch):
    monkeypatch.setattr(config, "CURATOR_MAX_PER_SECTOR", 1)
    raw = ["DYN000", "DYN001"]
    quant = {s: _stats(s) for s in raw}
    overrides = {"DYN000": "semiconductors", "DYN001": "unknown"}
    pool, audit = _validate_selection(
        raw, quant, target_size=32, sector_overrides=overrides
    )
    # Neither override names a real sector, so both land in "other" (cap 1).
    assert pool == ["BTC/USD", "ETH/USD", "DYN000"]
    assert any("sector 'other' at cap" in a for a in audit)


def test_build_curator_prompt_rubric_target_size_and_broad_sectors():
    from src.llm.prompts import build_curator_prompt

    rendered = build_curator_prompt(
        {}, {}, [], target_size=120, max_per_sector=25, as_of="2026-12-08"
    )
    content = rendered.messages[0]["content"]
    assert "target_size" in content and "max_per_sector" in content
    assert "select target_size symbols whenever enough liquid candidates exist" in content
    assert "never exceeding" in content
    assert "at most max_per_sector per sector" in content
    for label in (
        "tech", "financials", "health", "energy", "industrials",
        "cons_disc", "cons_staples", "comm", "materials", "utilities",
        "reit", "broad", "rates_credit", "metals", "intl",
    ):
        assert label in content
    assert "12 words" in content
    # Static prefix stays stable: volatile sizing lives in messages[1] only.
    other = build_curator_prompt(
        {"a": 1}, {"b": 2}, [{"x": 1}], target_size=32, max_per_sector=6, as_of="2026-12-06"
    )
    assert rendered.prefix_hash == other.prefix_hash
    assert rendered.messages[0] == other.messages[0]
    assert "120" not in content and "32" not in content
    assert json.loads(rendered.messages[1]["content"])["target_size"] == 120
