"""Mandatory REAL-INTERNET live news & intel verification suite (SPEC-W7-06l).

Hits REAL live endpoints (NEVER submits any trade or order!).
Every test FAILS LOUDLY if a live news feed fails to fetch, fails to pass
the 4-Gate Filter, or fails to digest with the live LLM digestor.

Run with:
    set -a && source /etc/financebot.env && set +a && \
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python \
      -m pytest tests/test_live_news_pipeline.py -p no:cacheprovider -v
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

import curate_universe
import generate_sentiment
from ops.intel_collector import collect_live_intel
from src import news as news_mod
from src.intel.connectors.alpaca_news import fetch_alpaca_news
from src.intel.connectors.gdelt import fetch_events as fetch_gdelt_events
from src.intel.connectors.gpr import UPSTREAM_GPR_XLS_URL, fetch_gpr
from src.intel.connectors.sec_edgar import fetch_8k_events
from src.intel.filter import apply_filter
from src.llm.digestor import IntelDigestor, build_default_llm_service
from src.macro import FredConnector
from src.startup_contract import verify_live_startup_contract

_UTC = timezone.utc

pytestmark = pytest.mark.live_data


def test_live_gdelt_realtime_api_fetches_and_passes_4gate_filter() -> None:
    """REAL-TIME GDELT (DOC 2.0 / Context 2.0 API, NOT 15-min CSV) must return live articles."""
    now = datetime.now(_UTC)
    res = fetch_gdelt_events(
        query="Federal Reserve",
        start=now - timedelta(days=3),
        end=now,
        max_records=6,
        delay=0.0,
        sleeper=lambda _: None,
        retrieved_at=now,
    )
    assert res.events, f"Live real-time GDELT returned 0 events; errors={res.errors}"
    passing = [
        ev for ev in res.events if apply_filter(ev, as_of=now + timedelta(minutes=25)).passed
    ]
    assert passing, f"Live GDELT events failed 4-Gate Filter: {[e.title for e in res.events]}"


def test_live_alpaca_news_returns_real_headlines() -> None:
    """Alpaca Live News API (Benzinga wire) must return live headlines with existing keys."""
    assert os.environ.get("APCA_API_KEY_ID"), "APCA_API_KEY_ID not loaded in environment"
    res = fetch_alpaca_news(symbols=["AAPL", "NVDA", "MSFT", "SPY", "BTCUSD"], limit=10)
    assert res.errors == (), f"Live Alpaca News errors: {res.errors}"
    assert len(res.items) > 0, "Live Alpaca News returned 0 headlines"


def test_live_sec_edgar_8k_returns_real_filings() -> None:
    """SEC EDGAR must return real 8-K filings for NVIDIA."""
    now = datetime.now(_UTC)
    res = fetch_8k_events(
        cik="0001045810",
        entity_id="NVDA",
        sleeper=lambda _: None,
        retrieved_at=now,
    )
    assert len(res.events) > 0, f"Live SEC EDGAR 8-K returned 0 events; errors={res.errors}"


def test_live_gpr_xls_parses_real_index_and_passes_4gate_filter() -> None:
    """Caldara-Iacoviello real binary .xls must parse cleanly via xlrd and pass 4-Gate Filter."""
    now = datetime.now(_UTC)
    res = fetch_gpr(
        start=now - timedelta(days=30),
        end=now,
        source_url=UPSTREAM_GPR_XLS_URL,
        retrieved_at=now,
        sleeper=lambda _: None,
    )
    assert len(res.observations) > 0, f"Live GPR .xls returned 0 observations; errors={res.errors}"
    assert len(res.events) > 0, f"Live GPR returned 0 events; errors={res.errors}"
    verdict = apply_filter(res.events[-1], as_of=now + timedelta(days=2))
    assert verdict.passed, f"Live GPR event failed 4-Gate Filter: {verdict.gate_results}"


def test_live_fred_macro_returns_real_series() -> None:
    """FRED must return real observations for ALL 8 config.FRED_SERIES."""
    import math

    import config

    now = datetime.now(_UTC)
    assert len(config.FRED_SERIES) == 8, (
        f"Expected 8 FRED series, got {len(config.FRED_SERIES)}: {sorted(config.FRED_SERIES)}"
    )
    expected_series = {
        "DGS3MO",
        "DGS2",
        "DGS5",
        "DGS10",
        "DFII10",
        "BAMLH0A0HYM2",
        "CPIAUCSL",
        "FEDFUNDS",
    }
    assert set(config.FRED_SERIES) == expected_series, (
        f"FRED series set mismatch: {sorted(config.FRED_SERIES)}"
    )
    fred = FredConnector(sleeper=lambda _: None)
    recs = fred.fetch_series(
        series_ids=tuple(config.FRED_SERIES),
        start=now - timedelta(days=120),
        end=now,
    )
    assert fred.result.errors == [], (
        f"Live FRED errors over 120d window: {fred.result.errors}"
    )
    assert len(recs) > 0, "Live FRED returned 0 records across all 8 series"
    by_entity_field: dict[tuple[str, str], list] = {}
    for rec in recs:
        key = (rec.entity_id, rec.field)
        by_entity_field.setdefault(key, []).append(rec)
    for series_id, (entity_id, field_name, _lag) in config.FRED_SERIES.items():
        matched = [
            rec
            for rec in by_entity_field.get((entity_id, field_name), [])
            if math.isfinite(float(rec.value))
        ]
        assert len(matched) >= 1, (
            f"Live FRED series {series_id} ({entity_id}, {field_name}) returned "
            f"0 finite observations over 120d; total recs={len(recs)}"
        )


def test_live_policy_rss_returns_real_gov_announcements() -> None:
    """Fed / BLS / SEC Policy RSS must return real government announcements."""
    now = datetime.now(_UTC)
    items = news_mod.fetch_policy_news(now=now, sleeper=lambda _: None)
    assert len(items) > 0, "Live Policy RSS returned 0 items"


def test_live_ai_digestor_digests_real_live_gdelt_and_sec_events() -> None:
    """Real live AI digestor (OpenRouter, throwaway $0.05 cap) must digest live GDELT + SEC events."""
    assert os.environ.get("OPENAI_API_KEY") or os.environ.get("OPENROUTER_API_KEY"), (
        "OpenRouter API key missing from environment"
    )
    now = datetime.now(_UTC)
    res_g = fetch_gdelt_events(
        query="tariffs",
        start=now - timedelta(days=3),
        end=now,
        max_records=3,
        delay=0.0,
        sleeper=lambda _: None,
        retrieved_at=now,
    )
    res_sec = fetch_8k_events(
        cik="0001045810",
        entity_id="NVDA",
        sleeper=lambda _: None,
        retrieved_at=now,
    )
    live_batch = list(res_g.events[:1]) + list(res_sec.events[:1])
    assert len(live_batch) == 2, (
        f"Need 1 live GDELT + 1 live SEC event to digest; got gdelt={len(res_g.events)}, sec={len(res_sec.events)}"
    )
    with tempfile.TemporaryDirectory(prefix="live_digest_test_") as td:
        svc = build_default_llm_service(
            ledger_path=Path(td) / "live_digest_test.db",
            daily_budget_usd=Decimal("0.05"),
            agy_enabled=False,
        )
        digestor = IntelDigestor(svc, batch_size=3)
        dres = digestor.digest(live_batch, as_of=now)
        assert dres.llm_used is True, f"AI Digestor did not use LLM: source={dres.source} reason={dres.reason}"
        assert dres.degraded is False, f"AI Digestor degraded: reason={dres.reason}"
        assert len(dres.briefs) == 2, f"Expected 2 AI briefs, got {len(dres.briefs)}"


def test_live_end_to_end_collector_sentiment_curator_and_startup_contract(tmp_path: Path) -> None:
    """End-to-end live pipeline: collector -> news.jsonl -> sentiment + curator + startup contract."""
    fs_dir = tmp_path / "feature_store"
    models_dir = tmp_path / "models"
    status = collect_live_intel(
        feature_store_dir=fs_dir,
        models_dir=models_dir,
        symbols=["AAPL", "NVDA", "MSFT", "SPY", "BTC/USD"],
        gdelt_queries=("Federal Reserve",),
        fred_series=("DGS10",),
    )
    assert status["healthy"] is True, f"Live intel collector unhealthy: {status}"
    assert status["counts"]["gdelt"] > 0, f"Collector got 0 GDELT events: {status}"
    assert status["counts"]["alpaca_news"] > 0, f"Collector got 0 Alpaca News items: {status}"
    assert status["counts"]["gpr"] > 0, f"Collector got 0 GPR observations: {status}"
    assert status["counts"]["policy_rss"] > 0, f"Collector got 0 Policy RSS items: {status}"
    assert status["counts"]["intel_events_ingested"] > 0, f"Collector ingested 0 4-Gate events: {status}"
    assert not any(e.startswith("intel_feature_derive") for e in status["errors"]), f"derive_intel_features error: {status['errors']}"

    news_path = fs_dir / "news.jsonl"
    headlines_path = fs_dir / "live_headlines.jsonl"
    records_path = fs_dir / "records.jsonl"
    assert news_path.exists() and news_path.stat().st_size > 0
    assert headlines_path.exists() and headlines_path.stat().st_size > 0
    assert records_path.exists() and "intel:" in records_path.read_text(encoding="utf-8")

    # Sentiment loader must get real headlines (never empty!)
    per_sym, macro = generate_sentiment._load_live_news_for_sentiment(
        ["AAPL", "NVDA", "MSFT", "SPY", "BTC/USD"],
        news_jsonl_path=str(headlines_path),
        allow_live_fetch=False,
    )
    assert per_sym or macro, "Sentiment loader got 0 live headlines from collector live_headlines.jsonl"
    assert macro, "Sentiment loader got 0 live GDELT/policy macro headlines"

    # Curator must get real company AND macro headlines (never empty!)
    corpus = curate_universe._news_corpus(
        ["AAPL", "NVDA", "MSFT", "SPY", "BTC/USD"],
        news_jsonl_path=str(headlines_path),
        allow_live_fetch=False,
    )
    assert corpus["policy"], "Curator got 0 policy headlines"
    assert corpus["macro"], "Curator got 0 GDELT/macro headlines"
    assert corpus["symbols"], "Curator got 0 per-symbol company headlines"

    # Startup contract with require_live_news=True must PASS on the live collected news
    from tests.test_startup_contract import _make_store, _registry_with_expected_return

    now_utc = datetime.now(_UTC)
    store = _make_store(symbols=["AAPL", "NVDA"], as_of=now_utc)
    registry = _registry_with_expected_return(tmp_path / "registry")
    rep = verify_live_startup_contract(
        feature_store=store,
        model_registry=registry,
        symbols=["AAPL", "NVDA"],
        as_of=now_utc,
        require_live_news=True,
        news_jsonl_path=news_path,
        live_news_status_path=models_dir / "live_news_status.json",
    )
    assert rep.problems == ()
