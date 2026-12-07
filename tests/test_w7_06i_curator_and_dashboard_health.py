"""Offline tests for SPEC-W7-06i: curator fallback, policy feeds, venue cycle errors, and dashboard health."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from ops import venues_paper_runner
from src import news
from src.dashboard_v16_data import (
    DEFAULT_SYSTEMD_UNITS,
    build_operational_alerts,
    get_systemd_statuses,
    load_v16_dashboard_snapshot,
)
from src.llm.agy_client import AgyClient
from src.llm.ledger import BudgetLedger
from src.llm.client import OpenRouterClient
from src.llm.models import ChatRequest, ProviderError
from src.llm.prompts import build_curator_prompt
from src.llm.router import Router
from src.llm.service import LLMService


NOW = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)


def _openrouter_body(model: str, content: str) -> str:
    return json.dumps(
        {
            "id": "gen-1",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "cost": 0.0002,
            },
        }
    )


# ---------------------------------------------------------------------------
# 1. Empty HTTP 200 content -> no same-model retry, falls back to next model
# ---------------------------------------------------------------------------


def test_openrouter_empty_200_sets_fallback_eligible_without_retry():
    client = OpenRouterClient(
        api_key="sk-test-1234",
        transport=lambda u, h, b, t: (200, {}, _openrouter_body("google/gemini-4-carbon", "   ")),
        max_retries=2,
        sleeper=lambda _: None,
    )
    req = ChatRequest(
        model_id="google/gemini-4-carbon",
        messages=({"role": "user", "content": "hi"},),
        max_tokens=100,
        temperature=0.0,
        response_format=None,
        json_schema=None,
        logprobs=False,
        cache_control=(),
        idempotency_key="idem-empty-200",
    )
    with pytest.raises(ProviderError) as excinfo:
        client.chat(req)
    assert excinfo.value.status_code == 200
    assert excinfo.value.retryable is False
    assert excinfo.value.fallback_eligible is True


def test_llm_service_curator_falls_back_on_empty_200_but_stops_on_400(tmp_path: Path):
    router = Router()
    ledger = BudgetLedger(tmp_path / "llm_budget.db", daily_limit_usd=Decimal("0.50"))
    rendered = build_curator_prompt(
        {"AAPL": {"ret_20d": 0.05}},
        {"US10Y": 4.2},
        [{"source": "sec", "title": "Test release", "age_days": 1.0}],
        target_size=12,
        max_per_sector=4,
        as_of="2026-12-07",
    )

    called_models: list[str] = []

    def _missing_agy(*_args, **_kwargs):
        raise FileNotFoundError("agy not found")

    def _or_transport_empty_then_ember(url, headers, body, timeout):
        payload = json.loads(body)
        model = payload["model"]
        called_models.append(model)
        if model == "google/gemini-4-carbon":
            return 200, {}, _openrouter_body(model, "")
        valid_json = json.dumps(
            {
                "selected": [
                    {"symbol": "BTC/USD", "sector": "crypto", "rationale": "Core crypto anchor"},
                    {"symbol": "ETH/USD", "sector": "crypto", "rationale": "Core crypto anchor"},
                    {"symbol": "AAPL", "sector": "technology", "rationale": "Strong momentum per quant screen"},
                ],
            }
        )
        return 200, {}, _openrouter_body(model, valid_json)

    service = LLMService(
        router=router,
        ledger=ledger,
        agy_client=AgyClient(runner=_missing_agy),
        openrouter_client=OpenRouterClient(
            api_key="sk-test-1234",
            transport=_or_transport_empty_then_ember,
            max_retries=2,
            sleeper=lambda _: None,
        ),
        clock=lambda: NOW,
        sleeper=lambda _: None,
    )
    res = service.call("curator", rendered)
    assert res.ok is True
    assert res.served_model == "meta/muse-ember"
    # google/gemini-4-carbon must be called ONCE (retryable=False) then fallback to meta/muse-ember
    assert called_models == ["google/gemini-4-carbon", "meta/muse-ember"]

    # Negative: HTTP 400 (non-retryable, fallback_eligible=False) must still stop the chain!
    called_400: list[str] = []

    def _or_transport_400(url, headers, body, timeout):
        payload = json.loads(body)
        called_400.append(payload["model"])
        return 400, {}, json.dumps({"error": "invalid request"})

    service_400 = LLMService(
        router=router,
        ledger=BudgetLedger(tmp_path / "llm_budget2.db", daily_limit_usd=Decimal("0.50")),
        agy_client=AgyClient(runner=_missing_agy),
        openrouter_client=OpenRouterClient(
            api_key="sk-test-1234",
            transport=_or_transport_400,
            max_retries=2,
            sleeper=lambda _: None,
        ),
        clock=lambda: NOW,
        sleeper=lambda _: None,
    )
    with pytest.raises(ProviderError) as exc400:
        service_400.call("curator", rendered)
    assert exc400.value.status_code == 400
    assert called_400 == ["google/gemini-4-carbon"]


# ---------------------------------------------------------------------------
# 2. Policy RSS feeds updated (Fed + BLS latest + SEC)
# ---------------------------------------------------------------------------


def test_policy_feeds_replace_broken_urls_and_parse_offline():
    feed_map = dict(news.POLICY_FEEDS)
    assert feed_map["federalreserve"] == "https://www.federalreserve.gov/feeds/press_all.xml"
    assert feed_map["bls"] == "https://www.bls.gov/feed/bls_latest.rss"
    assert feed_map["sec"] == "https://www.sec.gov/news/pressreleases.rss"
    assert "home.treasury.gov" not in " ".join(feed_map.values())

    def _fake_rss(url: str, timeout: float = 20.0) -> bytes:
        tag = url.split("//", 1)[-1].split("/", 1)[0]
        return (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f"<rss><channel><item>"
            f"<title>Policy Release from {tag}</title>"
            f"<link>{url}</link>"
            f"<pubDate>Mon, 07 Dec 2026 12:00:00 GMT</pubDate>"
            f"</item></channel></rss>"
        ).encode("utf-8")

    items = news.fetch_policy_news(
        http_get=_fake_rss,
        sleeper=lambda _: None,
        now=NOW,
    )
    assert len(items) == 3
    assert {it.source for it in items} == {"federalreserve", "bls", "sec"}


# ---------------------------------------------------------------------------
# 3. Venue runner per-cycle vs cumulative error tracking
# ---------------------------------------------------------------------------


def test_venues_runner_tracks_cycle_errors_separately_from_lifetime(tmp_path: Path, capsys):
    state = venues_paper_runner._fresh_state()
    # Seed a historical pre-fix cumulative error count
    state["venue_errors"]["kalshi"] = 224
    venues_paper_runner.save_runner_state(tmp_path, state)

    # Run a clean fixture cycle -> last_cycle_venue_errors resets to 0 while cumulative stays 224
    venues_paper_runner.run_once(
        models_dir=tmp_path,
        dry_run_fixtures=True,
        now=NOW,
    )
    out = capsys.readouterr().out
    reloaded = venues_paper_runner.load_runner_state(tmp_path)
    assert reloaded["venue_errors"]["kalshi"] == 224
    assert reloaded["last_cycle_venue_errors"] == {"hyperliquid": 0, "polymarket": 0, "kalshi": 0}
    assert "cycle_errors=0" in out
    assert "venue_errors=224" in out

    # Now trigger a real error on one venue -> increments BOTH cumulative & last_cycle + stamps timestamp
    venues_paper_runner._venue_error(reloaded, "kalshi", ValueError("empty book"))
    assert reloaded["venue_errors"]["kalshi"] == 225
    assert reloaded["last_cycle_venue_errors"]["kalshi"] == 1
    assert isinstance(reloaded["last_venue_error_at"]["kalshi"], str)


# ---------------------------------------------------------------------------
# 4. Dashboard oneshot systemd checks, market freshness & operational alerts
# ---------------------------------------------------------------------------


def test_dashboard_oneshot_systemd_statuses_and_market_freshness(tmp_path: Path, monkeypatch):
    import src.dashboard_v16_data as data_mod

    assert "financebot-watchdog.service" in DEFAULT_SYSTEMD_UNITS
    assert "financebot-curate.service" in DEFAULT_SYSTEMD_UNITS
    assert "financebot-sentiment.service" in DEFAULT_SYSTEMD_UNITS

    def _fake_run(cmd, **_kwargs):
        if cmd[1] == "is-active":
            return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")
        unit = cmd[2]
        if unit == "financebot-watchdog.service":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="ActiveState=failed\nResult=exit-code\nExecMainStatus=2\n",
                stderr="",
            )
        if unit == "financebot-curate.service":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="ActiveState=failed\nResult=exit-code\nExecMainStatus=1\n",
                stderr="",
            )
        if unit == "financebot-sentiment.service":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="ActiveState=inactive\nResult=success\nExecMainStatus=0\n",
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(data_mod.subprocess, "run", _fake_run)
    statuses = get_systemd_statuses(DEFAULT_SYSTEMD_UNITS)
    assert statuses["financebot"] == "active"
    assert statuses["financebot-watchdog.service"] == "failed"
    assert statuses["financebot-curate.service"] == "failed"
    assert statuses["financebot-sentiment.service"] == "ok"

    # Market-data freshness: fresh live_market_snapshot.json
    models = tmp_path / "models"
    models.mkdir(parents=True)
    recent_iso = datetime.now(timezone.utc).isoformat()
    (models / "live_market_snapshot.json").write_text(
        json.dumps(
            {
                "updated_at": recent_iso,
                "market_open": True,
                "symbol_count": 10,
                "fresh_count": 10,
                "freshest_age_seconds": 12.0,
            }
        ),
        encoding="utf-8",
    )
    snap_fresh = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    assert snap_fresh.market_data_status == "ok"
    assert snap_fresh.market_data_fresh is True
    assert snap_fresh.market_data_source == "live_market_snapshot.json"
    assert snap_fresh.operational_alerts == ()

    # Stale snapshot -> operational alert raised!
    old_iso = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    (models / "live_market_snapshot.json").write_text(
        json.dumps(
            {
                "updated_at": old_iso,
                "market_open": True,
                "symbol_count": 10,
                "fresh_count": 0,
                "freshest_age_seconds": 10800.0,
            }
        ),
        encoding="utf-8",
    )
    snap_stale = load_v16_dashboard_snapshot(tmp_path, check_systemd=True)
    assert snap_stale.market_data_fresh is False
    codes = {a["code"] for a in snap_stale.operational_alerts}
    assert {"watchdog_failed", "curator_failed", "stale_market_data"}.issubset(codes)

    # Corrupt live_market_snapshot.json fails closed
    (models / "live_market_snapshot.json").write_text("{corrupt", encoding="utf-8")
    snap_corrupt = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    assert snap_corrupt.market_data_status == "corrupt"
    assert snap_corrupt.market_data_fresh is False

    # Fallback to data/feature_store/records.jsonl mtime when snapshot absent
    (models / "live_market_snapshot.json").unlink()
    fs_dir = tmp_path / "data" / "feature_store"
    fs_dir.mkdir(parents=True)
    rec_file = fs_dir / "records.jsonl"
    rec_file.write_text("{}\n", encoding="utf-8")
    old_epoch = (datetime.now(timezone.utc) - timedelta(hours=5)).timestamp()
    os.utime(rec_file, (old_epoch, old_epoch))
    snap_fs = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    assert snap_fs.market_data_status == "ok"
    assert snap_fs.market_data_source == "data/feature_store/records.jsonl"
    assert snap_fs.market_data_fresh is False

    # Operational alerts helper surfaces active last-cycle venue errors
    alerts = build_operational_alerts(
        systemd_statuses={"financebot": "active", "financebot-watchdog.service": "ok"},
        check_systemd=True,
        risk_state_name="NORMAL",
        market_data={"status": "ok", "fresh": True, "age_seconds": 10.0},
        last_cycle_venue_errors={"hyperliquid": 0, "polymarket": 0, "kalshi": 2},
    )
    assert len(alerts) == 1
    assert alerts[0]["code"] == "venue_cycle_errors"
    assert "kalshi: 2" in alerts[0]["detail"]
