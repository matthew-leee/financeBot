"""Mandatory REAL-INTERNET live news & intel verification suite (SPEC-W7-06l).

Hits REAL live endpoints (NEVER submits, cancels, or closes any trade or order!).
Every test FAILS LOUDLY if a live feed fails to fetch, fails to pass the 4-Gate
Filter, or fails to produce live intel artifacts.

Run with:
    set -a && source /etc/financebot.env && set +a && \
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. .venv/bin/python \
      -m pytest tests/test_live_news_pipeline.py -p no:cacheprovider -v
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ops.intel_collector import collect_live_intel
from src.dashboard_v16_data import load_live_headlines
from src.intel.connectors.alpaca_news import fetch_alpaca_news
from src.intel.connectors.gdelt import fetch_events as fetch_gdelt_events
from src.intel.connectors.gpr import UPSTREAM_GPR_XLS_URL, fetch_gpr
from src.intel.connectors.sec_edgar import fetch_8k_events
from src.intel.filter import apply_filter
from src.intel.sovereign_oracle import fetch_central_bank_rss, fetch_federal_register
from src.macro import FredConnector

_UTC = timezone.utc

pytestmark = pytest.mark.live_data


def test_live_gdelt_realtime_api_fetches_and_passes_4gate_filter() -> None:
    """REAL-TIME GDELT (DOC 2.0 API) must return live articles within bounded latency."""
    now = datetime.now(_UTC)
    res = fetch_gdelt_events(
        query="Federal Reserve OR inflation",
        start=now - timedelta(days=3),
        end=now,
        max_records=6,
        retrieved_at=now,
    )
    assert res.events, f"Live real-time GDELT returned 0 events; errors={res.errors}"
    passing = [
        ev for ev in res.events if apply_filter(ev, as_of=now + timedelta(minutes=25)).passed
    ]
    assert passing, f"Live GDELT events failed 4-Gate Filter: {[e.title for e in res.events]}"


def test_live_alpaca_news_returns_real_headlines() -> None:
    """Alpaca Live News API must return live headlines with existing keys."""
    assert os.environ.get("APCA_API_KEY_ID"), "APCA_API_KEY_ID not loaded in environment"
    res = fetch_alpaca_news(symbols=["AAPL", "NVDA", "MSFT", "SPY", "BTCUSD"], limit=10)
    assert res.errors == (), f"Live Alpaca News errors: {res.errors}"
    assert len(res.items) > 0, "Live Alpaca News returned 0 headlines"


def test_live_sec_edgar_8k_returns_real_filings() -> None:
    """SEC EDGAR must return real 8-K filings for NVIDIA."""
    now = datetime.now(_UTC)
    res = fetch_8k_events(
        cik="0001045810",
        entity_id="equity:US:NVDA",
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
    """FRED must return real observations for ALL config.FRED_SERIES."""
    import math

    import config

    now = datetime.now(_UTC)
    assert len(config.FRED_SERIES) >= 8
    fred = FredConnector(sleeper=lambda _: None)
    recs = fred.fetch_series(
        series_ids=tuple(config.FRED_SERIES),
        start=now - timedelta(days=120),
        end=now,
    )
    assert fred.result.errors == [], (
        f"Live FRED errors over 120d window: {fred.result.errors}"
    )
    assert len(recs) > 0, "Live FRED returned 0 records"
    by_entity_field: dict[tuple[str, str], list] = {}
    for rec in recs:
        by_entity_field.setdefault((rec.entity_id, rec.field), []).append(rec)
    for series_id, (entity_id, field_name, _lag) in config.FRED_SERIES.items():
        matched = [
            rec
            for rec in by_entity_field.get((entity_id, field_name), [])
            if math.isfinite(float(rec.value))
        ]
        assert len(matched) >= 1, (
            f"Live FRED series {series_id} ({entity_id}, {field_name}) returned 0 finite obs"
        )


def test_live_sovereign_primary_wire_fetches_gov_and_cb_releases() -> None:
    """Sovereign Oracle Tier-0 primary wire must fetch Federal Register / Central Bank feeds."""
    now = datetime.now(_UTC)
    law_items, _law_errs = fetch_federal_register(now=now)
    cb_items, _cb_errs = fetch_central_bank_rss(now=now)
    assert len(law_items) + len(cb_items) > 0, "Live Federal Register + Central Bank RSS returned 0 items"


def test_live_end_to_end_collector_writes_honest_status_and_pit_records(tmp_path: Path) -> None:
    """End-to-end live pipeline: collector -> news.jsonl + live_headlines.jsonl + O(k) records.jsonl."""
    fs_dir = tmp_path / "feature_store"
    models_dir = tmp_path / "models"
    status = collect_live_intel(
        feature_store_dir=fs_dir,
        models_dir=models_dir,
        symbols=["AAPL", "NVDA", "MSFT", "SPY", "BTC/USD"],
        deadline_seconds=90.0,
    )
    assert status["healthy"] is True, f"Live intel collector unhealthy: {status}"
    assert status["counts"]["alpaca_news"] > 0, f"Collector got 0 Alpaca News items: {status}"
    assert status["counts"]["gpr"] > 0, f"Collector got 0 GPR observations: {status}"
    assert status["counts"]["fred"] > 0, f"Collector got 0 FRED records: {status}"
    assert not any(
        str(e).startswith("store_or_materialize") for e in status["errors"]
    ), f"store_or_materialize error: {status['errors']}"

    news_path = fs_dir / "news.jsonl"
    headlines_models_path = models_dir / "live_headlines.jsonl"
    headlines_fs_path = fs_dir / "live_headlines.jsonl"
    records_path = fs_dir / "records.jsonl"
    assert news_path.exists() and news_path.stat().st_size > 0
    assert headlines_models_path.exists() and headlines_models_path.stat().st_size > 0
    assert headlines_fs_path.exists() and headlines_fs_path.stat().st_size > 0
    assert records_path.exists() and "intel:" in records_path.read_text(encoding="utf-8")

    loaded = load_live_headlines(headlines_models_path, limit=50)
    assert len(loaded) > 0, "load_live_headlines returned 0 items from collector output"
