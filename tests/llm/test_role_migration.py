"""SPEC-W4-04 offline tests: digestor + benchmark-gated caller migration.

100% offline: every LLMService is a fake (stub or fake-client real service
over a tmp SQLite ledger); no live network, no CLI, no subprocess.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

import config
from src.intel.models import IntelEvent, compute_content_hash, compute_event_id
from src.llm.bakeoff import BAKEOFF_SCHEMA_VERSION
from src.llm.digestor import (
    IntelDigestor,
    build_default_llm_service,
    deterministic_digest_batch,
    is_role_migration_eligible,
    load_bakeoff_snapshot,
)
from src.llm.ledger import BudgetLedger, DegradationMode
from src.llm.models import ChatResponse, Usage
from src.llm.router import Router
from src.llm.service import LLMService, ServiceResult

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = load_bakeoff_snapshot()
UTC = timezone.utc


def _result(role, data, *, ok=True, source="llm", mode=DegradationMode.NORMAL,
            reason=None, cost=Decimal("0.001")):
    return ServiceResult(
        ok=ok, role=role, data=data,
        served_model="deepseek/deepseek-v4.1-flash-1017" if source == "llm" else None,
        provider="openrouter" if source == "llm" else None,
        source=source, mode=mode, degraded=source != "llm", escalated=False,
        cost_usd=cost, cache_hit_rate=Decimal("0"), savings_usd=Decimal("0"),
        template_id=role, template_version="1.0.0", schema_id=role,
        schema_version="1.0.0", prefix_hash="p", prompt_hash="h",
        fallback_events=(), reason=reason,
    )


class FakeService:
    def __init__(self, result):
        self._result = result
        self.calls = []

    def call(self, role, rendered, **kwargs):
        self.calls.append((role, rendered))
        return self._result


def _dict_event(eid, title="PSQ jumps today", source="gdelt"):
    return {
        "event_id": eid, "source": source,
        "available_at": "2026-12-06T00:00:00+00:00",
        "entity_ids": ["equity:US:AAPL"], "title": title, "body": "body text",
    }


def _intel_event():
    available = datetime(2026, 12, 6, tzinfo=UTC)
    raw = {"natural_key": "test-key-1", "macro": True}
    return IntelEvent(
        event_id=compute_event_id("gdelt", "test-key-1", available),
        source="gdelt", source_version="1", event_time=available,
        available_at=available, retrieved_at=available,
        entity_ids=("equity:US:AAPL",), title="Apple jumps today", body="shares rose",
        url=None, content_hash=compute_content_hash(raw), revision_id="rev-1",
        raw=raw, ontology_version="1", filter_version="4g-v1",
    )


class _FakeOpenRouter:
    def __init__(self, hallucinate=True):
        self.calls = 0
        self.hallucinate = hallucinate

    def chat(self, req, *args, **kwargs):
        self.calls += 1
        payload = json.loads(req.messages[-1]["content"])
        briefs = [
            {"event_id": ev["event_id"], "summary": f"{ev['source']}: {ev['title']}",
             "relevance": 0.8, "entities": list(ev["entity_ids"])}
            for ev in payload["events"]
        ]
        if self.hallucinate:
            briefs.append({"event_id": "hallucinated-id", "summary": "fake",
                           "relevance": 0.5, "entities": []})
        return ChatResponse(
            model_id=req.model_id, requested_model_id=req.model_id,
            provider="openrouter", content=json.dumps({"briefs": briefs}),
            usage=Usage(prompt_tokens=100, completion_tokens=20),
            latency_ms=1, raw={},
        )


def _real_service(tmp_path, fake):
    ledger = BudgetLedger(str(tmp_path / "ledger.db"), daily_limit_usd=Decimal("0.50"))
    return LLMService(router=Router(), ledger=ledger, openrouter_client=fake, agy_client=None)


def _synthetic_snapshot(runs):
    return {
        "schema_version": BAKEOFF_SCHEMA_VERSION,
        "captured_at": "2026-12-06T00:00:00+00:00", "budget_cap_usd": "0.35",
        "template_version": "1.0.0", "schema_version_prompts": "1.0.0",
        "corpus_digest": "0" * 64, "runs": runs,
    }


# ---------------------------------------------------------------------------
# Pinned 1: unbenchmarked / failing role blocked
# ---------------------------------------------------------------------------

def test_unbenchmarked_or_failing_role_blocked_from_migration():
    assert SNAPSHOT is not None
    # Committed snapshot clears every role.
    assert is_role_migration_eligible("digestor", SNAPSHOT).status == "ELIGIBLE"
    # Missing / invalid snapshot fails closed.
    assert is_role_migration_eligible("digestor", {}).status == "BLOCKED"
    assert is_role_migration_eligible("digestor", {"runs": []}).status == "BLOCKED"
    # Unbenchmarked: only a sentiment run present -> digestor blocked.
    sent_raw = json.dumps({"scores": [{"symbol": "AAPL", "score": 5, "label": "neutral",
                                        "rationale": "ok"}]})
    snap_other = _synthetic_snapshot([{
        "role": "sentiment", "model_id": "deepseek/deepseek-v4.1-flash-1017",
        "calls": [{"call_id": "s1", "raw_text": sent_raw, "latency_ms": 10,
                   "usage": {"prompt_tokens": 100, "completion_tokens": 10},
                   "input_event_ids": [], "input_symbols": ["AAPL"],
                   "gold_symbols": ["AAPL"]}],
    }])
    assert is_role_migration_eligible("digestor", snap_other).status == "BLOCKED"
    assert is_role_migration_eligible("sentiment", snap_other).status == "ELIGIBLE"
    # Failing: digestor primary with zero valid JSON -> blocked.
    snap_bad = _synthetic_snapshot([{
        "role": "digestor", "model_id": "deepseek/deepseek-v4.1-flash-1017",
        "calls": [{"call_id": "b1", "raw_text": "not json", "latency_ms": 10,
                   "usage": {"prompt_tokens": 100, "completion_tokens": 10},
                   "input_event_ids": ["e1"], "input_symbols": [],
                   "gold_entities_by_event_id": {"e1": ["equity:US:AAPL"]},
                   "gold_horizons_by_event_id": {}}],
    }])
    blocked = is_role_migration_eligible("digestor", snap_bad)
    assert blocked.status == "BLOCKED" and blocked.reasons


# ---------------------------------------------------------------------------
# Pinned 2: digestor batches + hallucinated ids rejected
# ---------------------------------------------------------------------------

def test_digestor_batches_wave3_events_and_rejects_hallucinated_event_ids(tmp_path):
    service = _real_service(tmp_path, _FakeOpenRouter(hallucinate=True))
    digestor = IntelDigestor(service, batch_size=10, bakeoff_snapshot=SNAPSHOT)
    events = [_intel_event()] + [_dict_event(f"e{i}", title=f"Title {i}") for i in range(11)]
    result = digestor.digest(events, as_of="2026-12-06T12:00:00+00:00")
    assert result.batches == 2
    assert result.source == "llm" and result.llm_used is True and result.degraded is False
    assert result.rejected_event_ids == ("hallucinated-id",)
    assert len(result.briefs) == 12
    assert all(b.event_id not in result.rejected_event_ids for b in result.briefs)
    assert result.briefs[0].entities == ("equity:US:AAPL",)
    assert result.cost_usd > 0


# ---------------------------------------------------------------------------
# Pinned 3: budget exhaustion -> deterministic brief
# ---------------------------------------------------------------------------

def test_digestor_budget_exhaustion_produces_deterministic_brief(tmp_path):
    service = _real_service(tmp_path, _FakeOpenRouter())
    # Pre-spend the ledger into overrun -> HALT_INTEL on next call.
    ledger = service._ledger  # noqa: SLF001 -- test-only seeding
    spec = Router().route_for("digestor").primary
    reservation = ledger.reserve(
        call_id="seed", role="digestor", model_id=spec.model_id,
        max_cost_usd=Decimal("0.50"), provider="openrouter",
    )
    ledger.reconcile(
        reservation,
        usage=Usage(prompt_tokens=100_000_000, completion_tokens=100_000_000),
        model=spec,
    )
    digestor = IntelDigestor(service, batch_size=10, bakeoff_snapshot=SNAPSHOT)
    events = [_dict_event("e1"), _dict_event("e2", title="Earnings announced")]
    result = digestor.digest(events)
    assert result.source == "deterministic"
    assert result.llm_used is False and result.degraded is True
    assert result.mode == DegradationMode.HALT_INTEL
    assert [b.event_id for b in result.briefs] == ["e1", "e2"]
    assert all(0.2 <= b.relevance <= 0.9 for b in result.briefs)
    # Deterministic fallback itself is stable.
    assert deterministic_digest_batch(events) == deterministic_digest_batch(events)


# ---------------------------------------------------------------------------
# Pinned 4: sentiment routes via LLMService + preserves prior on halt
# ---------------------------------------------------------------------------

def test_sentiment_routes_via_llm_service_and_preserves_prior_file_on_budget_halt(tmp_path, monkeypatch):
    import generate_sentiment

    monkeypatch.setattr(
        generate_sentiment, "_momentum_context",
        lambda sym, lookback_days: {"last_close": 100.0, "ret_5d_pct": 0.5,
                                    "ret_20d_pct": 1.0, "ann_vol_pct": 12.0},
    )
    out = tmp_path / "daily_sentiment.json"
    fake = FakeService(_result("sentiment", {"scores": [
        {"symbol": "SPY", "score": 7.234, "label": "bullish", "rationale": "momentum up"},
        {"symbol": "QQQ", "score": 4.0, "label": "neutral", "rationale": "flat"},
        {"symbol": "FAKE", "score": 9.0, "label": "bullish", "rationale": "hallucinated"},
    ]}))
    report = generate_sentiment.generate(
        universe=["SPY", "QQQ"], out_path=str(out),
        llm_service=fake, bakeoff_snapshot=SNAPSHOT,
    )
    assert fake.calls and fake.calls[0][0] == "sentiment"
    assert set(report) == {"SPY", "QQQ"}  # hallucinated symbol filtered
    assert report["SPY"]["score"] == 7.23 and report["SPY"]["summary"] == "momentum up"
    assert json.loads(out.read_text()) == report

    prior = {"SPY": {"date": "2026-12-01", "score": 9.9, "summary": "old"}}
    out.write_text(json.dumps(prior), encoding="utf-8")
    halted = FakeService(_result(
        "sentiment", None, ok=False, source="deterministic",
        mode=DegradationMode.DETERMINISTIC, reason="budget_exhausted",
    ))
    with pytest.raises(RuntimeError):
        generate_sentiment.generate(
            universe=["SPY", "QQQ"], out_path=str(out),
            llm_service=halted, bakeoff_snapshot=SNAPSHOT,
        )
    assert json.loads(out.read_text()) == prior  # untouched


# ---------------------------------------------------------------------------
# Pinned 5: curator routes via LLMService + liquidity/sector caps
# ---------------------------------------------------------------------------

def _stats(vol):
    return {"avg_dollar_vol": vol, "ret_20d_pct": 1.0, "ret_60d_pct": 2.0,
            "ann_vol_pct": 20.0, "drawdown_60d_pct": -3.0, "corr_spy": 0.5}


def test_curator_routes_via_llm_service_and_enforces_liquidity_and_sector_caps(tmp_path, monkeypatch):
    import curate_universe

    monkeypatch.setattr(config, "CURATOR_MAX_PER_SECTOR", 2)
    monkeypatch.setattr(config, "CURATOR_LIQUIDITY_FLOOR_USD", 50_000_000)
    selected = ["NVDA", "XLK", "AAPL", "MSFT", "AVGO", "SPY", "NFLX", "GLD", "TLT", "XLF", "XLE"]
    quant = {s: _stats(500_000_000) for s in selected}
    quant["NVDA"] = _stats(1_000_000)  # below liquidity floor
    monkeypatch.setattr(curate_universe, "_quant_screen", lambda c: dict(quant))
    monkeypatch.setattr(curate_universe, "_macro_brief", lambda *a, **k: {"regime": "neutral"})
    monkeypatch.setattr(curate_universe, "_news_corpus", lambda c, **k: {"policy": [], "symbols": {}})
    fake = FakeService(_result("curator", {"selected": [
        {"symbol": s, "sector": "x", "rationale": f"why {s}"} for s in selected
    ]}))
    result = curate_universe.curate(
        target_size=10, dry_run=True, llm_service=fake,
        bakeoff_snapshot=SNAPSHOT, intel_digests=[{"event_id": "e1"}],
    )
    assert fake.calls and fake.calls[0][0] == "curator"
    pool = result["pool"]
    assert pool[0] == "BTC/USD" and pool[1] == "ETH/USD"
    assert "NVDA" not in pool  # liquidity floor enforced by code
    tech = [s for s in pool if s in {"XLK", "AAPL", "MSFT", "NVDA", "AVGO"}]
    assert tech == ["XLK", "AAPL"]  # sector cap 2 enforced, LLM order kept
    assert len(pool) == 10


def test_curator_preserves_prior_file_on_failure(tmp_path, monkeypatch):
    import curate_universe

    monkeypatch.setattr(curate_universe, "_quant_screen", lambda c: {})
    monkeypatch.setattr(curate_universe, "_macro_brief", lambda *a, **k: {})
    monkeypatch.setattr(curate_universe, "_news_corpus", lambda c, **k: {"policy": [], "symbols": {}})
    prior_path = tmp_path / "active_universe.json"
    prior = {"version": 1, "as_of": "2026-12-01T00:00:00Z", "symbols": ["SPY"]}
    prior_path.write_text(json.dumps(prior), encoding="utf-8")
    monkeypatch.setattr(config, "ACTIVE_UNIVERSE_PATH", str(prior_path))
    degraded = FakeService(_result(
        "curator", None, ok=False, source="halt_intel",
        mode=DegradationMode.HALT_INTEL, reason="halt_intel",
    ))
    with pytest.raises(RuntimeError):
        curate_universe.curate(
            target_size=10, llm_service=degraded, bakeoff_snapshot=SNAPSHOT,
        )
    assert json.loads(prior_path.read_text()) == prior


# ---------------------------------------------------------------------------
# Pinned 6: strategist consult via LLMService + cap + fail-safe keep
# ---------------------------------------------------------------------------

def _bars(n=100):
    import pandas as pd

    index = pd.date_range("2025-01-01", periods=n, freq="1D", tz="UTC")
    close = pd.Series([100.0 + (i % 5) * 0.3 for i in range(n)], index=index, dtype="float64")
    return pd.DataFrame({"open": close - 0.5, "high": close + 1.0, "low": close - 1.0,
                         "close": close, "volume": [1000.0] * n}, index=index)


def _consult(monkeypatch, tmp_path, service, symbol, day, **kw):
    from src import execution

    monkeypatch.setattr(execution, "_build_research_file",
                        lambda *a, **k: {"news_trajectory": ["dated headline"]})
    return execution._strategist_consult(
        symbol, held_days=9.0, prob_up=0.50, sentiment_report={},
        fetcher=lambda s, lookback_days: _bars(), now=day,
        verdicts_path=str(tmp_path / "v.json"), llm_service=service,
        bakeoff_snapshot=SNAPSHOT, **kw,
    )


def test_strategist_consult_uses_llm_service_enforces_daily_cap_and_fails_safe_keep(tmp_path, monkeypatch):
    from src import execution

    # Happy path: LLMService verdict parsed + cached.
    day = datetime(2026, 12, 10, 15, tzinfo=UTC)
    fake = FakeService(_result("strategist", {
        "symbol": "AAPL", "verdict": "discard", "rationale": "thesis deteriorated"}))
    decision, reason = _consult(monkeypatch, tmp_path, fake, "AAPL", day,
                                intel_digests=[{"event_id": "e1", "summary": "s"}])
    assert decision == "discard" and reason == "thesis deteriorated"
    assert fake.calls and fake.calls[0][0] == "strategist"
    payload = json.loads(fake.calls[0][1].messages[-1]["content"])
    assert payload["research"]["intel_digests"] == [{"event_id": "e1", "summary": "s"}]
    assert execution._load_verdicts(str(tmp_path / "v.json"))["AAPL"]["decision"] == "discard"

    # Daily cap: cap=2 on a fresh day, third consult never reaches the service.
    monkeypatch.setattr(config, "MAX_STRATEGIST_CALLS_PER_DAY", 2)
    cap_day = datetime(2026, 12, 11, 15, tzinfo=UTC)
    capped = FakeService(_result("strategist", {
        "symbol": "X", "verdict": "discard", "rationale": "r"}))
    assert _consult(monkeypatch, tmp_path, capped, "AAPL", cap_day)[0] == "discard"
    assert _consult(monkeypatch, tmp_path, capped, "MSFT", cap_day)[0] == "discard"
    decision, reason = _consult(monkeypatch, tmp_path, capped, "NVDA", cap_day)
    assert decision == "keep" and "daily cap" in reason
    assert len(capped.calls) == 2

    # Fail-safe: degraded service result -> keep.
    halted = FakeService(_result(
        "strategist", None, ok=False, source="deterministic",
        mode=DegradationMode.DETERMINISTIC, reason="budget_exhausted"))
    decision, _ = _consult(monkeypatch, tmp_path, halted, "AAPL",
                           datetime(2026, 12, 12, 15, tzinfo=UTC))
    assert decision == "keep"


def test_strategist_negotiate_reentry_routes_and_fails_safe_uphold(tmp_path, monkeypatch):
    from src import execution

    monkeypatch.setattr(execution, "_build_research_file",
                        lambda *a, **k: {"news_trajectory": ["fresh item"]})
    day = datetime(2026, 12, 13, 15, tzinfo=UTC)
    allow = FakeService(_result("strategist", {
        "symbol": "AAPL", "verdict": "allow", "rationale": "concerns addressed"}))
    decision, reason = execution._strategist_negotiate_reentry(
        "AAPL", discard_verdict={"decision": "discard", "reason": "morning"},
        prob_up=0.9, sentiment_report={}, now=day,
        llm_service=allow, bakeoff_snapshot=SNAPSHOT,
    )
    assert decision == "allow" and reason == "concerns addressed"
    assert allow.calls[0][1].messages[-1]["content"]  # prompt built

    halted = FakeService(_result(
        "strategist", None, ok=False, source="halt_intel",
        mode=DegradationMode.HALT_INTEL, reason="halt_intel"))
    decision, _ = execution._strategist_negotiate_reentry(
        "AAPL", discard_verdict={"decision": "discard"}, prob_up=0.9,
        sentiment_report={}, now=datetime(2026, 12, 14, 15, tzinfo=UTC),
        llm_service=halted, bakeoff_snapshot=SNAPSHOT,
    )
    assert decision == "uphold"

    # Cap: cap=1 on a fresh day, second negotiation upholds without a call.
    monkeypatch.setattr(config, "MAX_STRATEGIST_CALLS_PER_DAY", 1)
    capped = FakeService(_result("strategist", {
        "symbol": "AAPL", "verdict": "allow", "rationale": "ok"}))
    cap_day = datetime(2026, 12, 15, 15, tzinfo=UTC)
    kwargs = dict(discard_verdict={"decision": "discard"}, prob_up=0.9,
                  sentiment_report={}, now=cap_day,
                  llm_service=capped, bakeoff_snapshot=SNAPSHOT)
    assert execution._strategist_negotiate_reentry("AAPL", **kwargs)[0] == "allow"
    decision, reason = execution._strategist_negotiate_reentry("MSFT", **kwargs)
    assert decision == "uphold" and "daily cap" in reason
    assert len(capped.calls) == 1


# ---------------------------------------------------------------------------
# Pinned 7: strategist module remains pure math
# ---------------------------------------------------------------------------

def test_interday_strategist_module_remains_pure_math_no_llm_imports():
    tree = ast.parse((PROJECT_ROOT / "src" / "strategist.py").read_text(encoding="utf-8"))
    modules = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    banned = ("llm", "openrouter", "agy", "antigravity", "generate_sentiment",
              "curate_universe", "src.execution", "execution")
    for mod in modules:
        assert not any(b in mod.lower() for b in banned), f"strategist imports LLM: {mod}"


# ---------------------------------------------------------------------------
# Pinned 8: config budget clamp / rejection
# ---------------------------------------------------------------------------

def test_config_daily_budget_rejected_above_fifty_dollars():
    from config import parse_llm_daily_budget_usd

    assert parse_llm_daily_budget_usd("0.50") == Decimal("0.50")
    assert parse_llm_daily_budget_usd(Decimal("0.25")) == Decimal("0.25")
    assert parse_llm_daily_budget_usd(0.5) == Decimal("0.5")
    assert parse_llm_daily_budget_usd("2.00") == Decimal("2.00")
    assert parse_llm_daily_budget_usd("50.00") == Decimal("50.00")
    for bad in ("50.01", "100", "0", "-0.10", "abc", "", None, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            parse_llm_daily_budget_usd(bad)
    assert isinstance(config.LLM_DAILY_BUDGET_USD, Decimal)
    assert config.LLM_DAILY_BUDGET_USD == Decimal("2.00")
    assert config.LLM_MODEL == "deepseek/deepseek-v4.1-flash-1017"
    assert "glm-5.3-flash" not in config.LLM_MODEL
    assert config.MAX_STRATEGIST_CALLS_PER_DAY >= 1
    assert config.MAX_CURATOR_CALLS_PER_DAY >= 1


def test_build_default_llm_service_uses_config_caps_and_ledger(tmp_path):
    service = build_default_llm_service(ledger_path=str(tmp_path / "ledger.db"))
    assert isinstance(service, LLMService)
    assert service._router.route_for("curator").daily_call_cap == config.MAX_CURATOR_CALLS_PER_DAY
    assert service._router.route_for("strategist").daily_call_cap == config.MAX_STRATEGIST_CALLS_PER_DAY
    assert (tmp_path / "ledger.db").exists()
