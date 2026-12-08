"""Offline unit & regression tests for SPEC-W7-06l live news & intel wiring."""

from __future__ import annotations

import ast
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import config
import curate_universe
import generate_sentiment
import run_bot
from ops.intel_collector import collect_live_intel
from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.intel.connectors.alpaca_news import AlpacaNewsFetchResult, AlpacaNewsItem, fetch_alpaca_news
from src.intel.connectors.gdelt import (
    GDELT_CONTEXT_API_URL,
    GDELT_DOC_API_URL,
    GdeltFetchResult,
    fetch_events as fetch_gdelt_events,
)
from src.intel.connectors.gpr import GprFetchResult, GprObservation
from src.intel.connectors.sec_edgar import SecFetchResult
from src.intel.filter import apply_filter
from src.intel.models import IntelEvent, compute_content_hash, compute_event_id
from src.news import NewsItem
from src.startup_contract import StartupContractError, verify_live_startup_contract

_UTC = timezone.utc
_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_gdelt_realtime_context_v2_fallback_on_doc_429_and_tier3_ban() -> None:
    now = datetime(2026, 12, 8, 2, 0, 0, tzinfo=_UTC)
    seen_urls: list[str] = []

    def fake_get(url: str) -> bytes:
        seen_urls.append(url)
        if url.startswith(GDELT_DOC_API_URL):
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)  # type: ignore[arg-type]
        assert url.startswith(GDELT_CONTEXT_API_URL)
        return json.dumps(
            {
                "articles": [
                    {
                        "url": "https://www.econotimes.com/fed-rate-story-123",
                        "title": "Fed Officials Weigh Tariff Shock Before Policy Decision",
                        "seendate": "20261208T013000Z",
                        "domain": "econotimes.com",
                        "language": "ENGLISH",
                        "sentence": "Sanctions and tariffs drove inflation expectations higher.",
                    },
                    {
                        "url": "https://www.fool.com/clickbait-stock-pick",
                        "title": "3 Stocks to Buy Before Tariffs",
                        "seendate": "20261208T013100Z",
                        "domain": "fool.com",
                        "language": "ENGLISH",
                    },
                ]
            }
        ).encode("utf-8")

    res = fetch_gdelt_events(
        query="Federal Reserve",
        start=now - timedelta(days=2),
        end=now,
        max_records=5,
        http_get=fake_get,
        sleeper=lambda _: None,
        retrieved_at=now,
        use_context_fallback=True,
    )
    assert len(seen_urls) == 2
    assert res.errors == ()
    assert len(res.events) == 1
    ev = res.events[0]
    assert ev.raw["gdelt_endpoint"] == "context_v2"
    assert ev.raw["domain"] == "econotimes.com"
    assert ev.url is None  # attributed to primary gdeltproject.org; Tier-3 fool.com dropped
    verdict = apply_filter(ev, as_of=now + timedelta(minutes=30))
    assert verdict.passed is True


def test_alpaca_news_connector_parses_and_fails_closed_without_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    missing = fetch_alpaca_news(symbols=["NVDA"])
    assert len(missing.items) == 0
    assert missing.errors

    def fake_get(url: str, headers: Any) -> dict[str, Any]:
        assert "data.alpaca.markets/v1beta1/news" in url
        assert "NVDA" in url
        return {
            "news": [
                {
                    "id": 9991,
                    "headline": "NVIDIA Unveils Next-Gen AI Accelerator",
                    "summary": "Major enterprise demand expansion.",
                    "source": "benzinga",
                    "author": "Wire Desk",
                    "url": "https://www.benzinga.com/news/9991",
                    "symbols": ["NVDA"],
                    "created_at": "2026-12-08T01:15:00Z",
                    "updated_at": "2026-12-08T01:16:00Z",
                }
            ]
        }

    res = fetch_alpaca_news(
        symbols=["NVDA"],
        api_key="k",
        api_secret="s",
        http_get=fake_get,
    )
    assert res.errors == ()
    assert len(res.items) == 1
    rec = res.items[0].to_news_jsonl_record()
    assert rec["id"] == "alpaca:9991"
    assert rec["symbols"] == ["NVDA"]


def test_startup_contract_requires_live_news_when_enabled(tmp_path: Path) -> None:
    from tests.test_startup_contract import _make_store, _registry_with_expected_return, AS_OF

    store = _make_store(symbols=["AAA", "BBB"], as_of=AS_OF)
    registry = _registry_with_expected_return(tmp_path / "registry")

    # 1. Missing news.jsonl -> fails closed
    with pytest.raises(StartupContractError, match="Live news store missing"):
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=["AAA", "BBB"],
            as_of=AS_OF,
            require_live_news=True,
            news_jsonl_path=tmp_path / "missing_news.jsonl",
        )

    # 2. Empty (0-byte) news.jsonl -> fails closed
    empty_news = tmp_path / "news.jsonl"
    empty_news.write_text("", encoding="utf-8")
    with pytest.raises(StartupContractError, match="empty"):
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=["AAA", "BBB"],
            as_of=AS_OF,
            require_live_news=True,
            news_jsonl_path=empty_news,
        )

    # 3. Stale (>24h old) news.jsonl -> fails closed
    stale_ts = (AS_OF - timedelta(hours=36)).isoformat()
    empty_news.write_text(
        json.dumps({"id": "old", "title": "Old story", "timestamp": stale_ts, "available_at": stale_ts}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(StartupContractError, match="0 fresh headlines"):
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=["AAA", "BBB"],
            as_of=AS_OF,
            require_live_news=True,
            news_jsonl_path=empty_news,
        )

    # 4. Fresh headline + unhealthy status file -> fails closed
    fresh_ts = (AS_OF - timedelta(hours=1)).isoformat()
    empty_news.write_text(
        json.dumps({"id": "new", "title": "Fresh story", "timestamp": fresh_ts, "available_at": fresh_ts}) + "\n",
        encoding="utf-8",
    )
    bad_status = tmp_path / "live_news_status.json"
    bad_status.write_text(json.dumps({"healthy": False, "errors": ["gdelt down"]}), encoding="utf-8")
    with pytest.raises(StartupContractError, match="unhealthy"):
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=["AAA", "BBB"],
            as_of=AS_OF,
            require_live_news=True,
            news_jsonl_path=empty_news,
            live_news_status_path=bad_status,
        )

    # 5. Fresh headline + healthy status -> PASS
    bad_status.write_text(json.dumps({"healthy": True, "errors": []}), encoding="utf-8")
    report = verify_live_startup_contract(
        feature_store=store,
        model_registry=registry,
        symbols=["AAA", "BBB"],
        as_of=AS_OF,
        require_live_news=True,
        news_jsonl_path=empty_news,
        live_news_status_path=bad_status,
    )
    assert report.problems == ()


def test_sentiment_fails_when_require_news_and_empty_and_loads_live_news(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_news = tmp_path / "empty_news.jsonl"
    empty_news.write_text("", encoding="utf-8")

    with pytest.raises(RuntimeError, match="ZERO live news headlines"):
        generate_sentiment.generate(
            universe=["NVDA"],
            out_path=str(tmp_path / "sent.json"),
            transport=lambda *a, **kw: {},
            news_jsonl_path=str(empty_news),
            require_news=True,
            allow_live_news_fetch=False,
        )

    # With populated news.jsonl, headlines flow into the contexts & prompt
    now_iso = datetime.now(_UTC).isoformat()
    pop_news = tmp_path / "news.jsonl"
    pop_news.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "alp:1",
                        "source": "alpaca_news:benzinga",
                        "title": "NVIDIA Beats Earnings Expectations",
                        "symbols": ["NVDA"],
                        "timestamp": now_iso,
                        "available_at": now_iso,
                    }
                ),
                json.dumps(
                    {
                        "id": "gdelt:1",
                        "source": "gdelt:context_v2",
                        "title": "Federal Reserve Holds Rates Steady",
                        "symbols": [],
                        "timestamp": now_iso,
                        "available_at": now_iso,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    per_sym, macro = generate_sentiment._load_live_news_for_sentiment(
        ["NVDA", "SPY"],
        news_jsonl_path=str(pop_news),
        allow_live_fetch=False,
    )
    assert "NVDA" in per_sym and "NVIDIA Beats Earnings Expectations" in per_sym["NVDA"][0]
    assert macro and "Federal Reserve Holds Rates Steady" in macro[0]

    # Curator also picks up both company and GDELT macro news from news.jsonl
    monkeypatch.setattr("src.news.fetch_policy_news", lambda **kw: [])
    corpus = curate_universe._news_corpus(
        ["NVDA", "SPY"],
        news_jsonl_path=str(pop_news),
        allow_live_fetch=False,
    )
    assert "NVDA" in corpus["symbols"]
    assert corpus["macro"]


def test_intel_collector_persists_news_and_flags_unhealthy_on_missing_feed(tmp_path: Path) -> None:
    now = datetime(2026, 12, 8, 2, 0, 0, tzinfo=_UTC)
    ev_raw = {
        "macro": True,
        "natural_key": "gdelt-test-1",
        "shock_categories": ["sanctions"],
        "taxonomy": ["sanctions"],
        "domain": "econotimes.com",
        "article_url": "https://econotimes.com/1",
        "gdelt_endpoint": "context_v2",
    }
    ev = IntelEvent(
        event_id=compute_event_id("gdelt", "gdelt-test-1", now),
        source="gdelt",
        source_version="1.0.0",
        event_time=now - timedelta(minutes=10),
        available_at=now,
        retrieved_at=now,
        entity_ids=(),
        title="New sanctions announced on energy exports",
        body="Sanctions expanded.",
        url=None,
        content_hash=compute_content_hash(ev_raw),
        revision_id="rev-gdelt-1",
        raw=ev_raw,
        ontology_version="1.0.0",
        filter_version="4g-pending",
    )
    alp_item = AlpacaNewsItem(
        news_id="1001",
        headline="Apple Announces Record Quarter",
        summary="Strong services growth.",
        source="benzinga",
        author="Desk",
        url="https://example.com/1001",
        symbols=("AAPL",),
        created_at=now - timedelta(minutes=5),
        updated_at=now - timedelta(minutes=5),
    )
    gpr_obs = GprObservation(
        series="GPRD",
        event_time=now - timedelta(days=1),
        value=114.4,
        available_at=now,
        revision_id="gpr-1",
        source_url="https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.xls",
    )

    class _FakeFred:
        def fetch_series(self, **kwargs: Any) -> list[PointInTimeRecord]:
            return [
                PointInTimeRecord(
                    entity_id="MACRO",
                    field="DGS10",
                    event_time=now - timedelta(days=1),
                    available_at=now,
                    value=4.25,
                    source="fred",
                    revision_id="dgs10-1",
                )
            ]

    status = collect_live_intel(
        feature_store_dir=tmp_path / "fs",
        models_dir=tmp_path / "models",
        symbols=["AAPL", "NVDA"],
        gdelt_queries=("Federal Reserve",),
        now=now,
        gdelt_fetcher=lambda **kw: GdeltFetchResult(events=(ev,), errors=()),
        alpaca_fetcher=lambda **kw: AlpacaNewsFetchResult(items=(alp_item,), errors=()),
        sec_fetcher=lambda **kw: SecFetchResult(events=(), errors=()),
        gpr_fetcher=lambda **kw: GprFetchResult(observations=(gpr_obs,), events=(), errors=()),
        fred_connector=_FakeFred(),
        policy_fetcher=lambda **kw: [NewsItem(source="federalreserve", title="Fed Press Release", published=now, link="https://federalreserve.gov/1")],
        sleeper=lambda _: None,
    )
    assert status["healthy"] is True
    assert status["counts"]["gdelt"] == 1
    assert status["counts"]["alpaca_news"] == 1
    assert status["counts"]["gpr"] == 1
    assert status["counts"]["policy_rss"] == 1
    assert status["counts"]["intel_events_ingested"] == 1
    assert status["errors"] == []
    assert (tmp_path / "fs" / "news.jsonl").stat().st_size > 0
    assert (tmp_path / "fs" / "records.jsonl").exists()
    assert "intel:" in (tmp_path / "fs" / "records.jsonl").read_text(encoding="utf-8")
    assert (tmp_path / "models" / "live_news_status.json").exists()

    # If GDELT fails (0 events), collector MUST flag healthy=False
    bad = collect_live_intel(
        feature_store_dir=tmp_path / "fs2",
        models_dir=tmp_path / "models2",
        symbols=["AAPL"],
        gdelt_queries=("Federal Reserve",),
        now=now,
        gdelt_fetcher=lambda **kw: GdeltFetchResult(events=(), errors=("HTTP 429",)),
        alpaca_fetcher=lambda **kw: AlpacaNewsFetchResult(items=(alp_item,), errors=()),
        sec_fetcher=lambda **kw: SecFetchResult(events=(), errors=()),
        gpr_fetcher=lambda **kw: GprFetchResult(observations=(gpr_obs,), events=(), errors=()),
        fred_connector=_FakeFred(),
        policy_fetcher=lambda **kw: [NewsItem(source="federalreserve", title="Fed Press Release", published=now, link="https://federalreserve.gov/1")],
        sleeper=lambda _: None,
    )
    assert bad["healthy"] is False


def test_curator_fails_closed_on_empty_news_and_passes_nonempty_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SPEC-W7-06l B1: curate() must never silently pass empty [] digests when require_news=True."""
    empty_hl = tmp_path / "empty.jsonl"
    empty_hl.write_text("", encoding="utf-8")

    cands_8 = ("BTC/USD", "ETH/USD", "AAPL", "JPM", "XOM", "UNH", "WMT", "CAT")
    monkeypatch.setattr(curate_universe, "FULL_CANDIDATE_UNIVERSE", cands_8)
    monkeypatch.setattr(
        curate_universe,
        "_quant_screen",
        lambda cands: {
            s: {"ret_60d_pct": 5.0, "ann_vol_pct": 15.0, "avg_dollar_vol": 5e9, "price": 100.0}
            for s in cands
        },
    )
    monkeypatch.setattr(curate_universe, "_macro_brief", lambda: {"DGS10": 4.2})
    monkeypatch.setattr("src.news.fetch_policy_news", lambda **kw: [])
    monkeypatch.setattr(config, "LEGACY_NEWS_ENABLED", False)

    # 1. Empty news + require_news=True -> raises RuntimeError fail-closed
    with pytest.raises(RuntimeError, match="ZERO live news headlines"):
        curate_universe.curate(
            target_size=8,
            dry_run=True,
            news_jsonl_path=str(empty_hl),
            require_news=True,
        )

    # 2. Populated live_headlines.jsonl -> build_curator_prompt receives non-empty digests
    now_iso = datetime.now(_UTC).isoformat()
    pop_hl = tmp_path / "live_headlines.jsonl"
    pop_hl.write_text(
        json.dumps(
            {
                "id": "gdelt:99",
                "source": "gdelt:context_v2",
                "title": "Federal Reserve signals steady rates",
                "symbols": [],
                "timestamp": now_iso,
                "available_at": now_iso,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    captured_digests: list[Any] = []

    class _FakeLLMService:
        def call(self, role: str, rendered: Any) -> Any:
            return type(
                "Res",
                (),
                {
                    "ok": True,
                    "source": "llm",
                    "data": {
                        "selected": [
                            {"symbol": s, "sector": "core", "rationale": "Fed steady rates"}
                            for s in cands_8
                        ]
                    },
                },
            )()

    import src.llm.prompts as _prompts_mod

    orig_build = _prompts_mod.build_curator_prompt

    def _spy_build(quant: Any, macro: Any, digests: Any, **kw: Any) -> Any:
        captured_digests.extend(digests)
        return orig_build(quant, macro, digests, **kw)

    monkeypatch.setattr(_prompts_mod, "build_curator_prompt", _spy_build)
    monkeypatch.setattr(
        "src.llm.digestor.is_role_migration_eligible",
        lambda role, snap=None: type("Elig", (), {"status": "ELIGIBLE"})(),
    )

    curate_universe.curate(
        target_size=8,
        dry_run=True,
        llm_service=_FakeLLMService(),
        news_jsonl_path=str(pop_hl),
        require_news=True,
    )
    assert len(captured_digests) >= 1
    assert any("Federal Reserve signals steady rates" in str(d.get("summary", "")) for d in captured_digests)


def test_live_pm_blind_estimator_uses_live_news_reserves_budget_caches_and_releases_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SPEC-W7-06l B2: executable test for build_live_pm_blind_estimator."""
    from decimal import Decimal
    from ops.venues_paper_runner import BLIND_PRIOR_MODEL, build_live_pm_blind_estimator
    from src.llm.ledger import BudgetLedger
    from src.llm.models import ChatRequest, ChatResponse, Usage
    from src.venues.polymarket_paper import MarketMeta

    now = datetime(2026, 12, 8, 2, 0, 0, tzinfo=_UTC)
    monkeypatch.delenv("FINANCEBOT_PM_LLM_ENABLED", raising=False)
    assert build_live_pm_blind_estimator(models_dir=tmp_path, now=now) is None

    monkeypatch.setenv("FINANCEBOT_PM_LLM_ENABLED", "true")
    hl_path = tmp_path / "live_headlines.jsonl"
    hl_path.write_text(
        json.dumps(
            {
                "id": "gdelt:pm1",
                "source": "gdelt:context_v2",
                "title": "Federal Reserve chair hints at December rate hold",
                "symbols": [],
                "timestamp": (now - timedelta(hours=1)).isoformat(),
                "available_at": (now - timedelta(hours=1)).isoformat(),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    seen_reqs: list[ChatRequest] = []

    class _StubOR:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail

        def chat(self, req: ChatRequest, *, allowed_model_aliases: tuple[str, ...] = ()) -> ChatResponse:
            seen_reqs.append(req)
            if self.fail:
                raise RuntimeError("simulated upstream 503")
            return ChatResponse(
                model_id=allowed_model_aliases[0] if allowed_model_aliases else req.model_id,
                requested_model_id=req.model_id,
                provider="openrouter",
                content=json.dumps({"probability": 0.68, "lower_bound": 0.60, "rationale": "Fed signals hold."}),
                usage=Usage(
                    prompt_tokens=150,
                    completion_tokens=40,
                    cached_tokens=0,
                    cache_write_tokens=0,
                    reasoning_tokens=0,
                    provider_cost_usd=Decimal("0.0002"),
                ),
                latency_ms=50,
                raw={"id": "stub"},
                logprobs=None,
            )

    mkt = MarketMeta(
        market_id="pm-fed-dec",
        question="Will the Federal Reserve hold rates in December?",
        resolution_rules="Resolves YES if FOMC holds target range.",
        close_time=now + timedelta(days=2),
        cluster_id="macro",
        yes_token_id="tok-yes",
        category="economics",
    )

    est = build_live_pm_blind_estimator(
        models_dir=tmp_path,
        now=now,
        news_jsonl_path=hl_path,
        openrouter_client=_StubOR(fail=False),
    )
    assert est is not None
    p1, hw1, tag1 = est(mkt)
    assert p1 == pytest.approx(0.68)
    assert hw1 == pytest.approx(0.08)
    assert "meta/muse-ember+live_news(1)" == tag1
    assert len(seen_reqs) == 1
    prompt_txt = "\n".join(m["content"] for m in seen_reqs[0].messages)
    assert "Federal Reserve chair hints at December rate hold" in prompt_txt
    assert "market_prob" not in prompt_txt and "outcomePrices" not in prompt_txt

    # Second call hits cache -> zero additional API calls
    p2, hw2, tag2 = est(mkt)
    assert (p2, hw2, tag2) == (p1, hw1, tag1)
    assert len(seen_reqs) == 1

    # BudgetLedger recorded exact reconciled cost and 0 dangling reserved
    ledger = BudgetLedger(tmp_path / "llm_budget_ledger.db", daily_limit_usd=Decimal("0.50"))
    snap = ledger.day_totals(ledger.current_day())
    assert snap.spent_usd == Decimal("0.0002")
    assert snap.reserved_usd == Decimal("0")

    # Failure path releases reservation cleanly and degrades to BLIND_PRIOR_MODEL
    mkt2 = MarketMeta(
        market_id="pm-err-2",
        question="Will tariffs rise?",
        resolution_rules="Resolves YES if announced.",
        close_time=now + timedelta(days=2),
        cluster_id="macro",
        yes_token_id="tok-yes-2",
        category="economics",
    )
    est_fail = build_live_pm_blind_estimator(
        models_dir=tmp_path,
        now=now,
        news_jsonl_path=hl_path,
        openrouter_client=_StubOR(fail=True),
    )
    assert est_fail is not None
    pf, hwf, tagf = est_fail(mkt2)
    assert tagf == BLIND_PRIOR_MODEL
    snap_after = ledger.day_totals(ledger.current_day())
    assert snap_after.reserved_usd == Decimal("0")


def test_ast_guard_no_order_submission_in_news_collector_or_alpaca_news() -> None:
    forbidden_tokens = ("submit_order", "place_order", "cancel_order", "sign_order", "private_key")
    for rel in ("src/intel/connectors/alpaca_news.py", "ops/intel_collector.py"):
        src_path = _REPO_ROOT / rel
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                for tok in forbidden_tokens:
                    assert tok not in node.attr.lower()
            elif isinstance(node, ast.Name):
                for tok in forbidden_tokens:
                    assert tok not in node.id.lower()
