"""Offline unit tests for SPEC-W7-06k: post-cutoff Polymarket backtest.

100% offline: zero network calls, zero live ledger mutation, AST guard proving
both new ``ops/`` scripts contain zero signing, private-key, or live-order code.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from ops.fetch_polymarket_pit_history import (
    DATA_PROVENANCE_REAL,
    MODEL_HARD_CUTOFF_UTC,
    classify_topic,
    compute_dataset_sha256,
    fetch_post_cutoff_dataset,
    filter_pit_headlines,
    select_decision_point,
)
from ops.run_pm_post_cutoff_backtest import (
    BacktestBudgetLedger,
    BudgetCapReachedError,
    LeakageViolationError,
    assert_market_anti_leakage,
    build_blind_forecast_prompt,
    check_market_anti_leakage,
    compute_calibration_ece,
    paired_day_blocked_bootstrap,
    parse_forecast_json,
    render_markdown_report,
    run_post_cutoff_backtest,
    simulate_market_trade_and_score,
    validate_dataset_integrity,
    validate_model_id,
)
from src.intel.connectors.gdelt import GdeltFetchResult
from src.intel.models import IntelEvent, compute_content_hash, compute_event_id
from src.llm.models import ChatRequest, ChatResponse, Usage
from src.venues.polymarket_paper import compute_venue_taker_fee_usd
from src.venues.scoring import score_contract

_UTC = timezone.utc
_REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_gdelt_event(
    *,
    title: str,
    event_time: datetime,
    available_at: datetime,
    domain: str = "reuters.com",
) -> IntelEvent:
    url = f"https://{domain}/article/{abs(hash(title)) % 100000}"
    natural_key = f"{url}#{title}"
    raw = {"domain": domain, "url": url, "macro": True, "natural_key": natural_key}
    return IntelEvent(
        event_id=compute_event_id("gdelt", natural_key, available_at),
        source="gdelt",
        source_version="1.0.0",
        event_time=event_time,
        available_at=available_at,
        retrieved_at=available_at,
        entity_ids=(),
        title=title,
        body="",
        url=url,
        content_hash=compute_content_hash(raw),
        revision_id="rev-1",
        raw=raw,
        ontology_version="1.0.0",
        filter_version="4g-pending",
    )


def _make_sample_dataset(
    *,
    n_markets: int = 8,
    base_created: datetime = datetime(2026, 11, 12, 0, 0, 0, tzinfo=_UTC),
    include_pre_cutoff: bool = False,
) -> dict[str, Any]:
    topics = ["macro_politics_tech", "crypto", "sports_esports", "other"]
    fee_cats = ["economics", "crypto", "sports", "culture"]
    markets: list[dict[str, Any]] = []
    for i in range(n_markets):
        created = base_created + timedelta(days=i % 4)
        decision = created + timedelta(hours=12)
        resolved = created + timedelta(days=2)
        topic = topics[i % len(topics)]
        fee_cat = fee_cats[i % len(fee_cats)]
        markets.append(
            {
                "market_id": f"mkt-{i:03d}",
                "condition_id": f"0xcond{i:03d}",
                "slug": f"sample-market-{i:03d}",
                "question": f"Will sample event {i} resolve YES before cutoff?",
                "resolution_rules": f"Resolves YES if official source confirms event {i}.",
                "gamma_category": "",
                "topic": topic,
                "fee_category": fee_cat,
                "yes_token_id": f"tok-yes-{i:03d}",
                "no_token_id": f"tok-no-{i:03d}",
                "created_at": created.isoformat(),
                "decision_time": decision.isoformat(),
                "resolved_at": resolved.isoformat(),
                "volume_usd": 50000.0 + i * 1000.0,
                "market_prob_at_decision": 0.45 if i % 2 == 0 else 0.55,
                "outcome": 1 if i % 2 == 0 else 0,
                "history_points_count": 24,
                "price_history": [
                    {"t": int(decision.timestamp()), "ts_utc": decision.isoformat(), "p": 0.45 if i % 2 == 0 else 0.55}
                ],
                "gdelt_query": f"sample event {i}",
                "pit_headlines": [
                    {
                        "event_id": f"ev-past-{i}",
                        "published_at": (decision - timedelta(hours=3)).isoformat(),
                        "available_at": (decision - timedelta(hours=2)).isoformat(),
                        "title": f"Past headline for event {i}",
                        "domain": "reuters.com",
                    },
                    {
                        # Deliberately future headline to verify prompt builder strips it too!
                        "event_id": f"ev-future-{i}",
                        "published_at": (decision + timedelta(hours=1)).isoformat(),
                        "available_at": (decision + timedelta(hours=2)).isoformat(),
                        "title": f"LEAKED FUTURE HEADLINE {i}",
                        "domain": "reuters.com",
                    },
                ],
            }
        )

    if include_pre_cutoff:
        pre_created = datetime(2026, 11, 5, 0, 0, 0, tzinfo=_UTC)
        markets.append(
            {
                "market_id": "mkt-pre-muse",
                "condition_id": "0xpremuse",
                "slug": "pre-muse-market",
                "question": "Will event before Muse release happen?",
                "resolution_rules": "Resolves YES on Nov 8.",
                "gamma_category": "",
                "topic": "macro_politics_tech",
                "fee_category": "politics",
                "yes_token_id": "tok-yes-pre",
                "no_token_id": "tok-no-pre",
                "created_at": pre_created.isoformat(),
                "decision_time": (pre_created + timedelta(hours=12)).isoformat(),
                "resolved_at": (pre_created + timedelta(days=3)).isoformat(),
                "volume_usd": 100000.0,
                "market_prob_at_decision": 0.50,
                "outcome": 1,
                "history_points_count": 12,
                "price_history": [],
                "gdelt_query": "muse",
                "pit_headlines": [],
            }
        )

    ds: dict[str, Any] = {
        "schema_version": "1.0.0",
        "data_provenance": DATA_PROVENANCE_REAL,
        "real_market_verified": True,
        "fetched_at_utc": datetime(2026, 12, 7, 12, 0, 0, tzinfo=_UTC).isoformat(),
        "cutoff_floor_utc": "2026-11-10T00:00:00+00:00",
        "end_before_utc": "2026-12-07T00:00:00+00:00",
        "markets_accepted": len(markets),
        "markets": markets,
    }
    ds["dataset_sha256"] = compute_dataset_sha256(ds)
    return ds


class _FakeOpenRouterClient:
    """Deterministic offline OpenRouter stub recording every request sent."""

    def __init__(
        self,
        prob_by_model: dict[str, Any] | None = None,
        cost_per_call: Decimal = Decimal("0.0005"),
    ) -> None:
        self.requests: list[ChatRequest] = []
        self.prob_by_model = prob_by_model or {
            "deepseek/deepseek-v4.1-flash-1017": (0.72, 0.28),
            "meta/muse-ember": (0.55, 0.45),
        }
        self.cost_per_call = cost_per_call

    def chat(
        self,
        req: ChatRequest,
        *,
        allowed_model_aliases: tuple[str, ...] = (),
        max_retries: int | None = None,
    ) -> ChatResponse:
        self.requests.append(req)
        user_msg = req.messages[1]["content"]
        # Infer event index parity from question text (only in offline stub to test distinct skill!)
        idx = 0
        for tok in user_msg.split():
            if tok.isdigit():
                idx = int(tok)
                break
        p_even, p_odd = self.prob_by_model[req.model_id]
        prob = p_even if idx % 2 == 0 else p_odd
        payload = {
            "probability": prob,
            "lower_bound": round(max(0.01, prob - 0.05), 4),
            "rationale": f"Offline deterministic stub for {req.model_id} event {idx}.",
        }
        return ChatResponse(
            model_id=allowed_model_aliases[0] if allowed_model_aliases else req.model_id,
            requested_model_id=req.model_id,
            provider="openrouter",
            content=json.dumps(payload),
            usage=Usage(
                prompt_tokens=300,
                completion_tokens=60,
                cached_tokens=0,
                cache_write_tokens=0,
                reasoning_tokens=0,
                provider_cost_usd=self.cost_per_call,
            ),
            latency_ms=42,
            raw={"id": "fake"},
            logprobs=None,
        )


# ---------------------------------------------------------------------------
# 1. Hard release-date anti-leakage & model validation
# ---------------------------------------------------------------------------


def test_anti_leakage_rejects_pre_cutoff_and_post_resolution_markets() -> None:
    # Nov 5 is AFTER DeepSeek cutoff (Oct 18) but BEFORE Muse Ember cutoff (Nov 10)
    nov5_market = {
        "market_id": "m-nov5",
        "created_at": "2026-11-05T00:00:00+00:00",
        "decision_time": "2026-11-06T00:00:00+00:00",
        "resolved_at": "2026-11-08T00:00:00+00:00",
    }
    ok_ds, reason_ds = check_market_anti_leakage(
        nov5_market, model_id="deepseek/deepseek-v4.1-flash-1017"
    )
    assert ok_ds is True and reason_ds is None

    ok_muse, reason_muse = check_market_anti_leakage(
        nov5_market, model_id="meta/muse-ember"
    )
    assert ok_muse is False
    assert reason_muse == "created_before_model_cutoff"
    with pytest.raises(LeakageViolationError):
        assert_market_anti_leakage(nov5_market, model_id="meta/muse-ember")

    # Oct 17 (day of DeepSeek release, before Oct 18 floor) must be rejected for DeepSeek
    oct17_market = {
        "market_id": "m-oct17",
        "created_at": "2026-10-17T12:00:00+00:00",
        "decision_time": "2026-10-18T12:00:00+00:00",
        "resolved_at": "2026-10-20T00:00:00+00:00",
    }
    ok_oct17, reason_oct17 = check_market_anti_leakage(
        oct17_market, model_id="deepseek/deepseek-v4.1-flash-1017"
    )
    assert ok_oct17 is False and reason_oct17 == "created_before_model_cutoff"

    # decision_time >= resolved_at must be rejected
    post_res_market = {
        "market_id": "m-post-res",
        "created_at": "2026-11-12T00:00:00+00:00",
        "decision_time": "2026-11-15T00:00:00+00:00",
        "resolved_at": "2026-11-15T00:00:00+00:00",
    }
    ok_pr, reason_pr = check_market_anti_leakage(
        post_res_market, model_id="meta/muse-ember"
    )
    assert ok_pr is False and reason_pr == "decision_at_or_after_resolution"

    # Banned models & unknown models fail closed
    with pytest.raises(ValueError, match="banned"):
        validate_model_id("openai/gpt-6.1-terra")
    with pytest.raises(ValueError, match="banned"):
        validate_model_id("z-ai/glm-5.3-flash")
    with pytest.raises(ValueError, match="MODEL_HARD_CUTOFF_UTC"):
        validate_model_id("unknown/model-x")


# ---------------------------------------------------------------------------
# 2. Blind-before-odds prompt sanitization & strict PIT headline filtering
# ---------------------------------------------------------------------------


def test_blind_prompt_sanitization_strips_odds_outcomes_and_future_headlines() -> None:
    decision = datetime(2026, 11, 15, 12, 0, 0, tzinfo=_UTC)
    market = {
        "market_id": "m-sanitize",
        "question": "Will CPI print below 2.5% in November?",
        "resolution_rules": "Resolves YES based on official BLS release.",
        "topic": "macro_politics_tech",
        "created_at": "2026-11-12T00:00:00+00:00",
        "decision_time": decision.isoformat(),
        "resolved_at": "2026-11-20T14:00:00+00:00",
        "outcome": 1,
        "outcomePrices": ["1", "0"],
        "market_prob_at_decision": 0.734219,
        "volume_usd": 987654.32,
        "price_history": [{"t": 1794744000, "p": 0.734219}],
        "pit_headlines": [
            {
                "published_at": "2026-11-15T09:00:00+00:00",
                "available_at": "2026-11-15T09:20:00+00:00",
                "title": "SAFE PRE-DECISION CPI PREVIEW",
                "domain": "reuters.com",
            },
            {
                "published_at": "2026-11-15T11:55:00+00:00",
                "available_at": "2026-11-15T12:15:00+00:00",  # ingestion lag crosses decision_time!
                "title": "UNAVAILABLE DUE TO INGESTION LAG",
                "domain": "reuters.com",
            },
            {
                "published_at": "2026-11-16T08:00:00+00:00",
                "available_at": "2026-11-16T08:20:00+00:00",
                "title": "FUTURE POST-DECISION SPOILER",
                "domain": "bloomberg.com",
            },
        ],
    }

    prior_bundle = build_blind_forecast_prompt(market, mode="blind_prior")
    assert prior_bundle.odds_seen is False
    assert prior_bundle.headlines_included == 0
    prior_text = "\n".join(m["content"] for m in prior_bundle.messages)
    for secret in ("0.734219", "987654", "2026-11-20T14:00:00", "outcomePrices", "SAFE PRE-DECISION"):
        assert secret not in prior_text

    news_bundle = build_blind_forecast_prompt(market, mode="pit_news")
    assert news_bundle.odds_seen is False
    assert news_bundle.headlines_included == 1
    news_text = "\n".join(m["content"] for m in news_bundle.messages)
    assert "SAFE PRE-DECISION CPI PREVIEW" in news_text
    assert "UNAVAILABLE DUE TO INGESTION LAG" not in news_text
    assert "FUTURE POST-DECISION SPOILER" not in news_text
    for secret in ("0.734219", "987654", "2026-11-20T14:00:00", "outcomePrices"):
        assert secret not in news_text


def test_filter_pit_headlines_rejects_future_and_ingestion_lag_articles() -> None:
    decision = datetime(2026, 11, 15, 12, 0, 0, tzinfo=_UTC)
    ev_ok = _make_gdelt_event(
        title="Allowed headline",
        event_time=decision - timedelta(hours=2),
        available_at=decision - timedelta(hours=1, minutes=40),
    )
    ev_lag = _make_gdelt_event(
        title="Ingestion lag crosses decision",
        event_time=decision - timedelta(minutes=10),
        available_at=decision + timedelta(minutes=10),
    )
    ev_future = _make_gdelt_event(
        title="Future headline",
        event_time=decision + timedelta(hours=1),
        available_at=decision + timedelta(hours=1, minutes=20),
    )
    filtered = filter_pit_headlines(
        GdeltFetchResult(events=(ev_ok, ev_lag, ev_future), errors=()),
        decision_time=decision,
    )
    assert len(filtered) == 1
    assert filtered[0]["title"] == "Allowed headline"


# ---------------------------------------------------------------------------
# 3. Fetcher pre-resolution decision selection, price screening & offline fetch
# ---------------------------------------------------------------------------


def test_fetcher_screens_pre_cutoff_already_decided_and_short_history() -> None:
    cutoff = datetime(2026, 11, 10, 0, 0, 0, tzinfo=_UTC)
    end_before = datetime(2026, 12, 7, 0, 0, 0, tzinfo=_UTC)
    t0 = datetime(2026, 11, 12, 0, 0, 0, tzinfo=_UTC)
    t_res = datetime(2026, 11, 16, 0, 0, 0, tzinfo=_UTC)

    gamma_rows = [
        # 1. Valid market
        {
            "id": "m-good",
            "conditionId": "0xgood",
            "slug": "fed-rate-cut-nov",
            "question": "Will the Federal Reserve cut interest rates in November?",
            "description": "Resolves YES if FOMC announces a cut.",
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["1", "0"]',
            "clobTokenIds": '["tok-good-yes", "tok-good-no"]',
            "createdAt": t0.isoformat(),
            "closedTime": t_res.isoformat(),
            "volumeNum": 150000.0,
        },
        # 2. Created before cutoff -> rejected
        {
            "id": "m-old",
            "question": "Old pre-cutoff market?",
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["1", "0"]',
            "clobTokenIds": '["tok-old-yes", "tok-old-no"]',
            "createdAt": "2026-11-01T00:00:00+00:00",
            "closedTime": t_res.isoformat(),
            "volumeNum": 200000.0,
        },
        # 3. Already decided (all prices >= 0.98) -> rejected
        {
            "id": "m-decided",
            "question": "Bitcoin above $1?",
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["1", "0"]',
            "clobTokenIds": '["tok-dec-yes", "tok-dec-no"]',
            "createdAt": t0.isoformat(),
            "closedTime": t_res.isoformat(),
            "volumeNum": 50000.0,
        },
        # 4. Short history (< 6 bars) -> rejected
        {
            "id": "m-short",
            "question": "NBA Lakers vs Celtics?",
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["0", "1"]',
            "clobTokenIds": '["tok-short-yes", "tok-short-no"]',
            "createdAt": t0.isoformat(),
            "closedTime": t_res.isoformat(),
            "volumeNum": 50000.0,
        },
    ]

    def fake_gamma(url: str) -> list[dict[str, Any]]:
        assert "gamma-api.polymarket.com/markets" in url
        return gamma_rows

    def fake_clob(url: str) -> dict[str, Any]:
        assert "clob.polymarket.com/prices-history" in url
        assert "interval=max" in url
        if "tok-good-yes" in url:
            return {
                "history": [
                    {"t": int((t0 + timedelta(hours=h * 6)).timestamp()), "p": 0.42 + h * 0.02}
                    for h in range(12)
                ]
            }
        if "tok-dec-yes" in url:
            return {
                "history": [
                    {"t": int((t0 + timedelta(hours=h * 6)).timestamp()), "p": 0.99}
                    for h in range(10)
                ]
            }
        return {
            "history": [
                {"t": int((t0 + timedelta(hours=h)).timestamp()), "p": 0.50}
                for h in range(3)
            ]
        }

    def fake_gdelt(**kwargs: Any) -> GdeltFetchResult:
        end_dt = kwargs["end"]
        return GdeltFetchResult(
            events=(
                _make_gdelt_event(
                    title="Fed officials weigh rate path",
                    event_time=end_dt - timedelta(hours=4),
                    available_at=end_dt - timedelta(hours=3),
                ),
                _make_gdelt_event(
                    title="Post-decision spoiler",
                    event_time=end_dt + timedelta(hours=2),
                    available_at=end_dt + timedelta(hours=3),
                ),
            ),
            errors=(),
        )

    dataset = fetch_post_cutoff_dataset(
        cutoff_floor=cutoff,
        end_before=end_before,
        max_markets=50,
        min_volume_usd=10_000.0,
        min_history_points=6,
        min_price=0.05,
        max_price=0.95,
        include_gdelt=True,
        clob_delay_seconds=0.0,
        gamma_transport=fake_gamma,
        clob_transport=fake_clob,
        gdelt_fetcher=fake_gdelt,
        sleeper=lambda _s: None,
        now_utc=end_before,
    )

    validate_dataset_integrity(dataset)
    assert dataset["markets_accepted"] == 1
    assert dataset["screened_out"]["created_before_cutoff"] == 1
    assert dataset["screened_out"]["already_decided_or_no_pre_resolution_bar"] == 1
    assert dataset["screened_out"]["insufficient_history_points"] == 1
    mkt = dataset["markets"][0]
    assert mkt["market_id"] == "m-good"
    assert mkt["topic"] == "macro_politics_tech"
    assert mkt["fee_category"] == "economics"
    assert 0.05 <= mkt["market_prob_at_decision"] <= 0.95
    assert mkt["created_at"] <= mkt["decision_time"] < mkt["resolved_at"]
    assert len(mkt["pit_headlines"]) == 1
    assert mkt["pit_headlines"][0]["title"] == "Fed officials weigh rate path"

    # Tampering dataset must fail closed
    tampered = dict(dataset)
    tampered["markets_accepted"] = 999
    with pytest.raises(ValueError, match="dataset_sha256 mismatch"):
        validate_dataset_integrity(tampered)


def test_topic_classifier_buckets() -> None:
    assert classify_topic("Will Bitcoin exceed $100k by December?") == "crypto"
    assert classify_topic("Lakers vs. Celtics NBA Game 3") == "sports_esports"
    assert classify_topic("Will OpenAI release GPT-6 before December?") == "macro_politics_tech"
    assert classify_topic("Will it rain in Tokyo tomorrow?") == "other"


# ---------------------------------------------------------------------------
# 4. Conservative +200 bps spread haircut + taker fee + exact intel_cost scoring
# ---------------------------------------------------------------------------


def test_conservative_spread_haircut_taker_fee_and_intel_cost_scoring() -> None:
    resolved = datetime(2026, 11, 20, 0, 0, 0, tzinfo=_UTC)
    # Edge smaller than +200 bps haircut -> no bet placed, still scores Brier and deducts intel_cost
    cs_skip, meta_skip = simulate_market_trade_and_score(
        market_id="m-small-edge",
        model_prob=0.515,
        market_prob_at_decision=0.50,
        outcome=1,
        resolved_at=resolved,
        fee_category="economics",
        intel_cost_usd=0.0012,
        spread_haircut_bps=200.0,
    )
    assert meta_skip["bet_placed"] is False
    assert meta_skip["contracts"] == 0.0
    assert meta_skip["fees_usd"] == 0.0
    assert pytest.approx(cs_skip.paper_pnl, abs=1e-9) == -0.0012

    # Meaningful YES edge: model 0.75 vs market 0.50 -> entry_vwap = 0.52 (+200 bps)
    cs_bet, meta_bet = simulate_market_trade_and_score(
        market_id="m-yes-edge",
        model_prob=0.75,
        market_prob_at_decision=0.50,
        outcome=1,
        resolved_at=resolved,
        fee_category="sports",
        intel_cost_usd=0.0020,
        spread_haircut_bps=200.0,
        kelly_lambda=0.25,
        bankroll_usd=400.0,
        max_notional_usd=20.0,
    )
    assert meta_bet["bet_placed"] is True
    assert meta_bet["side"] == "YES"
    assert pytest.approx(meta_bet["entry_vwap"], abs=1e-6) == 0.52
    expected_fee = compute_venue_taker_fee_usd(
        contracts=meta_bet["contracts"], price=0.52, category="sports"
    )
    assert pytest.approx(cs_bet.fees, abs=1e-6) == expected_fee
    expected_pnl = meta_bet["contracts"] * (1.0 - 0.52) - expected_fee - 0.0020
    assert pytest.approx(cs_bet.paper_pnl, abs=1e-6) == expected_pnl


# ---------------------------------------------------------------------------
# 5. End-to-end paired DeepSeek vs Muse backtest, bootstrap CI, ECE & determinism
# ---------------------------------------------------------------------------


def test_paired_backtest_bootstrap_topic_ece_and_reproducibility() -> None:
    dataset = _make_sample_dataset(n_markets=8, include_pre_cutoff=True)
    client_1 = _FakeOpenRouterClient()
    report_1 = run_post_cutoff_backtest(
        dataset,
        models=("deepseek/deepseek-v4.1-flash-1017", "meta/muse-ember"),
        modes=("blind_prior", "pit_news"),
        max_spend_usd=Decimal("1.00"),
        spread_haircut_bps=200.0,
        bootstrap=400,
        seed=42,
        openrouter_client=client_1,
        sleeper=lambda _s: None,
        now_utc=datetime(2026, 12, 7, 15, 0, 0, tzinfo=_UTC),
    )

    # Pre-Muse market (Nov 5) must be rejected for Muse Ember but allowed for DeepSeek
    rejected = report_1["leakage_audit"]["leakage_rejected"]
    assert any(
        r["market_id"] == "mkt-pre-muse" and r["model_id"] == "meta/muse-ember"
        for r in rejected
    )
    assert not any(
        r["market_id"] == "mkt-pre-muse" and r["model_id"] == "deepseek/deepseek-v4.1-flash-1017"
        for r in rejected
    )

    # Every prompt must have temperature=0.0, reasoning_effort='low', odds_seen=False, and ZERO leaked future headlines
    for req in client_1.requests:
        assert req.temperature == 0.0
        assert req.reasoning_effort == "low"
        assert req.max_tokens == 2048
        full_prompt = "\n".join(m["content"] for m in req.messages)
        assert "LEAKED FUTURE HEADLINE" not in full_prompt
        assert "market_prob_at_decision" not in full_prompt

    # DeepSeek stub (0.72/0.28) beats Muse stub (0.55/0.45) on paired post-Nov-10 markets
    bp = report_1["results_by_mode"]["blind_prior"]
    assert bp["models"]["deepseek/deepseek-v4.1-flash-1017"]["n"] == 9
    assert bp["models"]["meta/muse-ember"]["n"] == 8
    assert bp["models"]["naive_50pct"]["n"] == 9
    assert bp["models"]["market_crowd"]["brier_skill"] == 0.0

    paired = bp["paired_comparison"]["overall"]
    assert paired["n_paired_markets"] == 8
    assert paired["brier_diff_a_minus_b"] < 0.0
    assert paired["p_a_better_brier"] > 0.90
    assert paired["net_pnl_diff_a_minus_b"] > 0.0

    # Topic breakdown & ECE present
    assert set(bp["by_topic"].keys()) == {"macro_politics_tech", "crypto", "sports_esports", "other"}
    assert 0.0 <= bp["models"]["meta/muse-ember"]["calibration_ece"] <= 1.0
    assert report_1["what_remains_unproven"]["book_depth_reconstructed"] is False
    assert report_1["what_remains_unproven"]["graduation_gate_bypassed"] is False

    # Reproducibility SHA-256 is deterministic across runs (even with different now_utc)
    client_2 = _FakeOpenRouterClient()
    report_2 = run_post_cutoff_backtest(
        dataset,
        models=("deepseek/deepseek-v4.1-flash-1017", "meta/muse-ember"),
        modes=("blind_prior", "pit_news"),
        max_spend_usd=Decimal("1.00"),
        spread_haircut_bps=200.0,
        bootstrap=400,
        seed=42,
        openrouter_client=client_2,
        sleeper=lambda _s: None,
        now_utc=datetime(2026, 12, 7, 16, 30, 0, tzinfo=_UTC),
    )
    assert report_1["reproducibility_sha256"] == report_2["reproducibility_sha256"]

    # Markdown report renders cleanly
    md = render_markdown_report(report_1)
    assert "Post-Cutoff Polymarket Backtest Report" in md
    assert "What Remains Unproven" in md


# ---------------------------------------------------------------------------
# 6. Isolated spend ceiling enforcement & zero live-ledger mutation
# ---------------------------------------------------------------------------


def test_budget_cap_halts_cleanly_and_refuses_live_ledger_paths(tmp_path: Path) -> None:
    # Refuses live ledger paths fail-closed
    with pytest.raises(ValueError, match="isolated throwaway path"):
        BacktestBudgetLedger("/opt/financebot/models/backtest.db", max_spend_usd=Decimal("1.00"))
    with pytest.raises(ValueError, match="isolated throwaway path"):
        BacktestBudgetLedger(tmp_path / "llm_budget_ledger.db", max_spend_usd=Decimal("1.00"))

    # Scenario A: Normal pricing — tight budget cap halts cleanly and NEVER exceeds cap
    dataset = _make_sample_dataset(n_markets=10)
    live_ledger_path = _REPO_ROOT / "models" / "llm_budget_ledger.db"
    live_mtime_before = live_ledger_path.stat().st_mtime_ns if live_ledger_path.exists() else None

    client_normal = _FakeOpenRouterClient(cost_per_call=Decimal("0.0001"))
    report_normal = run_post_cutoff_backtest(
        dataset,
        models=("deepseek/deepseek-v4.1-flash-1017", "meta/muse-ember"),
        modes=("blind_prior",),
        max_spend_usd=Decimal("0.0008"),
        bootstrap=100,
        seed=42,
        openrouter_client=client_normal,
        sleeper=lambda _s: None,
    )

    assert report_normal["spend"]["halted_on_budget_cap"] is True
    assert report_normal["spend"]["live_ledger_touched"] is False
    assert Decimal(report_normal["spend"]["total_spent_usd"]) <= Decimal("0.0008")
    assert 0 < len(client_normal.requests) < 20

    # Scenario B: Provider cost spike over estimate — books exact actual cost and halts on next call
    client_spike = _FakeOpenRouterClient(cost_per_call=Decimal("0.0030"))
    report_spike = run_post_cutoff_backtest(
        dataset,
        models=("deepseek/deepseek-v4.1-flash-1017", "meta/muse-ember"),
        modes=("blind_prior",),
        max_spend_usd=Decimal("0.0050"),
        bootstrap=100,
        seed=42,
        openrouter_client=client_spike,
        sleeper=lambda _s: None,
    )
    assert report_spike["spend"]["halted_on_budget_cap"] is True
    assert len(client_spike.requests) == 2
    assert Decimal(report_spike["spend"]["total_spent_usd"]) == Decimal("0.00600000")

    live_mtime_after = live_ledger_path.stat().st_mtime_ns if live_ledger_path.exists() else None
    assert live_mtime_before == live_mtime_after


# ---------------------------------------------------------------------------
# 7. JSON parser fail-closed edge cases
# ---------------------------------------------------------------------------


def test_parse_forecast_json_handles_fences_and_rejects_bad_values() -> None:
    p, lb, rat, clamped = parse_forecast_json(
        '```json\n{"probability": 0.62, "lower_bound": 0.70, "rationale": "ok"}\n```'
    )
    assert p == 0.62 and lb == 0.62 and clamped is True and rat == "ok"

    with pytest.raises(ValueError, match="out of"):
        parse_forecast_json('{"probability": 1.4, "lower_bound": 0.2, "rationale": "bad"}')
    with pytest.raises(ValueError, match="numeric"):
        parse_forecast_json('{"probability": true, "lower_bound": 0.2, "rationale": "bad"}')


# ---------------------------------------------------------------------------
# 8. AST zero-real-money / zero-write guard across both new ops/ scripts
# ---------------------------------------------------------------------------


def test_ast_guard_zero_real_money_or_signing_in_both_ops_scripts() -> None:
    forbidden_modules = {
        "eth_account",
        "web3",
        "py_clob_client",
        "alpaca",
        "ccxt",
        "hyperliquid",
        "subprocess",
    }
    forbidden_name_tokens = (
        "submit_order",
        "place_order",
        "post_order",
        "cancel_order",
        "sign_order",
        "private_key",
    )

    for rel_path in (
        "ops/fetch_polymarket_pit_history.py",
        "ops/run_pm_post_cutoff_backtest.py",
    ):
        src_path = _REPO_ROOT / rel_path
        source = src_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(src_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".")[0]
                    assert root_mod not in forbidden_modules, (
                        f"Forbidden import {alias.name!r} in {rel_path}"
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    root_mod = node.module.split(".")[0]
                    assert root_mod not in forbidden_modules, (
                        f"Forbidden import from {node.module!r} in {rel_path}"
                    )
            elif isinstance(node, ast.Attribute):
                low = node.attr.lower()
                for tok in forbidden_name_tokens:
                    assert tok not in low, f"Forbidden attribute {node.attr!r} in {rel_path}"
            elif isinstance(node, ast.Name):
                low = node.id.lower()
                for tok in forbidden_name_tokens:
                    assert tok not in low, f"Forbidden identifier {node.id!r} in {rel_path}"
