"""SPEC-W7-05 Active AI Offense Stack — LLM side (100% offline).

Covers: router catalog refresh (``2026-12-06T00:00:00Z``) + 7-day expiry
warning, ``D-033`` ban intact, ``$0`` AGY Carbon ``pm_forecaster`` /
``pm_rule_auditor`` roles (30/day), strict blind forecast prompt,
``RuleEquivalenceReceipt``, signed ``DigestBrief`` + static cacheable
prefix, offensive ``$0.15/day`` runtime default, equity-scaled soft
governor, exact ``C_intel`` booking, and Day-60 ROI demotion.
"""

from __future__ import annotations

import ast
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from src.llm.digestor import DigestBrief, deterministic_digest_batch
from src.llm.ledger import (
    DAILY_LIMIT_USD,
    OFFENSIVE_RUNTIME_DAILY_USD,
    BudgetLedger,
    IntelCostBooking,
    aggregate_intel_cost,
    apply_intel_cost_to_pnl,
    equity_soft_cap_usd,
    evaluate_ai_roi_demotion,
    offensive_runtime_budget,
    should_defer_tier_a_batch,
)
from src.llm.models import ModelSpec, RouteConfigError
from src.llm.prompts import (
    DIGESTOR_CACHE_PREFIX,
    RuleEquivalenceReceipt,
    build_digestor_prompt,
    build_pm_forecaster_prompt,
    build_pm_rule_auditor_prompt,
    validate_json_output,
    validate_rule_equivalence_receipt,
)
from src.llm.router import (
    BANNED_MODELS,
    MODEL_VERIFICATION_MAX_AGE_DAYS,
    Router,
    check_catalog_expiry_warning,
)

UTC = timezone.utc
AS_OF = "2026-12-06T00:00:00+00:00"
PROJECT_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 1. Catalog refresh + expiry warning + D-033
# ---------------------------------------------------------------------------


def test_verified_at_refreshed_and_fixture_parity():
    from src.llm.router import DEFAULT_CATALOG

    expected = datetime(2026, 12, 6, 0, 0, 0, tzinfo=UTC)
    assert set(DEFAULT_CATALOG) == {
        "agy/gemini-4-carbon-high",
        "deepseek/deepseek-v4.1-flash-1017",
        "google/gemini-4-carbon",
        "meta/muse-ember",
    }
    for spec in DEFAULT_CATALOG.values():
        assert spec.verified_at == expected
    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "openrouter_catalog_verified.json").read_text(
            encoding="utf-8"
        )
    )
    assert fixture["captured_at"] == "2026-12-06T00:00:00+00:00"
    for entry in fixture["models"].values():
        assert entry["verified_at"] == "2026-12-06T00:00:00+00:00"


def test_catalog_expiry_warning_7day_window(caplog):
    verified = datetime(2026, 12, 6, 0, 0, 0, tzinfo=UTC)
    expires = verified + timedelta(days=MODEL_VERIFICATION_MAX_AGE_DAYS)
    with caplog.at_level(logging.WARNING):
        fresh = check_catalog_expiry_warning(
            verified + timedelta(days=10), verified_at=verified
        )
    assert fresh["is_expiring_soon"] is False
    assert fresh["is_expired"] is False
    assert fresh["level"] == "info"
    assert fresh["warning"] is None

    with caplog.at_level(logging.WARNING):
        soon = check_catalog_expiry_warning(
            expires - timedelta(days=7), verified_at=verified
        )
    assert soon["is_expiring_soon"] is True
    assert soon["is_expired"] is False
    assert soon["level"] == "warning"
    assert "EXPIRY WARNING" in soon["warning"]
    assert "[router] CATALOG EXPIRY WARNING" in caplog.text

    with caplog.at_level(logging.WARNING):
        after = check_catalog_expiry_warning(
            expires + timedelta(days=1), verified_at=verified
        )
    assert after["is_expired"] is True
    assert after["level"] == "expired"
    assert "EXPIRED" in after["warning"]

    method = Router().check_catalog_expiry_warning(expires - timedelta(days=7))
    assert method["is_expiring_soon"] is True
    assert method["verified_at"] == "2026-12-06T00:00:00+00:00"


def test_banned_models_intact_and_no_route_uses_them():
    assert "z-ai/glm-5.3-flash" in BANNED_MODELS
    assert "openai/gpt-6.1-terra" in BANNED_MODELS
    router = Router()
    for route in router.routes.values():
        ids = [route.primary.model_id, *(s.model_id for s in route.fallbacks)]
        for banned in ("z-ai/glm-5.3-flash", "gpt-6.1-terra", "glm-5.3-flash"):
            assert banned not in ids
    router_src = (PROJECT_ROOT / "src" / "llm" / "router.py").read_text(encoding="utf-8")
    for line in router_src.splitlines():
        if "BANNED_MODELS" in line or "_BANNED_SUBSTRINGS" in line:
            continue
        assert "z-ai/glm-5.3-flash" not in line
        assert "openai/gpt-6.1-terra" not in line
    banned_spec = ModelSpec(
        model_id="z-ai/glm-5.3-flash",
        provider="openrouter",
        tier="A",
        price_in_per_m=Decimal("0.1"),
        price_out_per_m=Decimal("0.1"),
        price_cache_read_per_m=Decimal("0.1"),
        price_cache_write_per_m=Decimal("0.1"),
        context_window=1024,
        supports_structured_outputs=True,
        supports_logprobs=False,
        supports_reasoning_effort=False,
        verified_at=datetime(2026, 12, 6, tzinfo=UTC),
        source="https://openrouter.ai/api/v1/models/x/endpoints#sha256=abc",
    )
    with pytest.raises(RouteConfigError):
        Router(catalog={"banned": banned_spec}, routes={})


# ---------------------------------------------------------------------------
# 2. $0 AGY Carbon offensive roles (30/day) + Wave 4 caps preserved
# ---------------------------------------------------------------------------


def test_offensive_roles_chain_and_caps():
    router = Router()
    chain = (
        "agy/gemini-4-carbon-high",
        "google/gemini-4-carbon",
        "meta/muse-ember",
        "deepseek/deepseek-v4.1-flash-1017",
    )
    for role in ("pm_forecaster", "pm_rule_auditor"):
        route = router.route_for(role)  # type: ignore[arg-type]
        assert route.tier == "B"
        assert route.primary.model_id == chain[0]
        assert tuple(s.model_id for s in route.fallbacks) == chain[1:]
        assert route.daily_call_cap == 30
        assert route.primary.price_in_per_m == Decimal("0")
        assert route.primary.provider == "antigravity"
    # Wave 4 invariants preserved exactly.
    assert router.route_for("curator").daily_call_cap == 2
    assert router.route_for("strategist").daily_call_cap == 10
    assert router.route_for("digestor").primary.model_id == "deepseek/deepseek-v4.1-flash-1017"


def test_pm_forecaster_blind_prompt_no_odds_in_payload():
    rendered = build_pm_forecaster_prompt(
        "Will the outage last past 5pm?",
        "Primary source: outage posterboard says crews on site.",
        as_of=AS_OF,
    )
    assert rendered.role == "pm_forecaster"
    payload = json.loads(rendered.messages[1]["content"])
    assert set(payload) == {"as_of", "market_question", "evidence"}
    assert payload["market_question"] == "Will the outage last past 5pm?"
    # No odds/price numbers can hide in the volatile keys: the payload
    # carries exactly the question, the evidence text, and as_of.
    assert payload["evidence"] == "Primary source: outage posterboard says crews on site."
    # Structured output schema still validates a clean forecast.
    out = validate_json_output(
        json.dumps(
            {
                "market_question": "Will the outage last past 5pm?",
                "p_yes": 0.65,
                "rationale": "Crews on site per posterboard.",
            }
        ),
        rendered.json_schema,
    )
    assert out["p_yes"] == 0.65


@pytest.mark.parametrize(
    "kwargs",
    [
        {"odds": 0.65},
        {"market_odds": 0.65},
        {"price": 0.65},
        {"yes_price": 0.65},
        {"mid_price": 0.65},
        {"p_mkt": 0.65},
    ],
)
def test_pm_forecaster_rejects_odds_price_kwargs(kwargs):
    with pytest.raises(ValueError, match="blind"):
        build_pm_forecaster_prompt("q?", "evidence text", as_of=AS_OF, **kwargs)


@pytest.mark.parametrize(
    "evidence",
    [
        {"market_odds": 0.65, "text": "x"},
        {"nested": {"yes_price": 1}},
        [{"last_price": 5}, {"text": "y"}],
        {"note": "ok", "askprice": 10},
    ],
)
def test_pm_forecaster_rejects_nested_odds_price(evidence):
    with pytest.raises(ValueError, match="blind"):
        build_pm_forecaster_prompt("q?", evidence, as_of=AS_OF)


def test_pm_forecaster_ast_guard_and_dict_question_rejected():
    tree = ast.parse((PROJECT_ROOT / "src" / "llm" / "prompts.py").read_text(encoding="utf-8"))
    fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "build_pm_forecaster_prompt"
    )
    src = ast.get_source_segment(
        (PROJECT_ROOT / "src" / "llm" / "prompts.py").read_text(encoding="utf-8"), fn
    )
    assert "_scan_forbidden_pm_fields" in src
    assert "ValueError" in src
    with pytest.raises(ValueError, match="blind"):
        build_pm_forecaster_prompt({"market_price": 1}, "evidence", as_of=AS_OF)


def test_pm_rule_auditor_receipt_schema():
    rendered = build_pm_rule_auditor_prompt(
        {"source": "NWS", "deadline": "2026-12-20", "threshold": ">= 3"},
        {"source": "NWS", "deadline": "2026-12-20", "threshold": ">= 3"},
        as_of=AS_OF,
    )
    assert rendered.role == "pm_rule_auditor"
    receipt = RuleEquivalenceReceipt(
        market_question="Hurricane landfall?",
        equivalent=True,
        source_match=True,
        deadline_match=True,
        threshold_match=True,
        rationale="All three elements match.",
    )
    validated = validate_json_output(json.dumps(receipt.to_dict()), rendered.json_schema)
    assert validated["equivalent"] is True
    assert validate_rule_equivalence_receipt(json.dumps(receipt.to_dict()))["equivalent"] is True
    mismatch = RuleEquivalenceReceipt(
        market_question="Hurricane landfall?",
        equivalent=False,
        source_match=True,
        deadline_match=False,
        threshold_match=True,
        rationale="Deadlines differ.",
    )
    assert validate_rule_equivalence_receipt(json.dumps(mismatch.to_dict()))["equivalent"] is False
    with pytest.raises(ValueError):
        RuleEquivalenceReceipt(
            market_question="q?",
            equivalent=True,
            source_match=True,
            deadline_match=False,
            threshold_match=True,
            rationale="contradiction",
        )


# ---------------------------------------------------------------------------
# 3. Signed DigestBrief + static >=1024-token cacheable prefix
# ---------------------------------------------------------------------------


def test_digest_brief_defaults_and_validation():
    legacy = DigestBrief("e1", "summary", 0.5, ("A",))
    assert legacy.direction == 0
    assert legacy.catalyst_type == ""
    signed = DigestBrief("e1", "summary", 0.5, ("A",), direction=1, catalyst_type="earnings")
    assert signed.direction == 1
    negative = DigestBrief("e1", "summary", 0.5, ("A",), direction=-1)
    assert negative.direction == -1
    with pytest.raises(ValueError):
        DigestBrief("e1", "summary", 0.5, (), direction=2)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        DigestBrief("e1", "summary", 0.5, (), direction="up")  # type: ignore[arg-type]
    briefs = deterministic_digest_batch(
        [{"event_id": "x", "source": "s", "title": "t", "body": "b", "entity_ids": ["A"], "available_at": ""}]
    )
    assert briefs[0].direction == 0 and briefs[0].catalyst_type == ""


def test_digestor_static_cacheable_prefix():
    first = build_digestor_prompt([{"event_id": "e1", "d": 1}], as_of=AS_OF)
    second = build_digestor_prompt([{"event_id": "e2"}, {"event_id": "e3"}], as_of="2026-12-07")
    prefix_a = first.messages[0]["content"]
    prefix_b = second.messages[0]["content"]
    assert prefix_a == prefix_b
    assert first.prefix_hash == second.prefix_hash
    assert first.prompt_hash != second.prompt_hash
    assert DIGESTOR_CACHE_PREFIX in prefix_a
    assert len(DIGESTOR_CACHE_PREFIX) // 4 >= 1024
    assert len(prefix_a) // 4 >= 1024
    assert "e1" not in prefix_a and "e2" not in prefix_a
    assert first.cache_control == (0,)


def test_digestor_schema_signed_fields_optional():
    base = {"event_id": "e1", "summary": "s", "relevance": 0.5, "entities": []}
    signed = {**base, "direction": 1, "catalyst_type": "macro"}
    assert validate_json_output(json.dumps({"briefs": [base]}), build_digestor_prompt([], as_of=AS_OF).json_schema)
    assert validate_json_output(json.dumps({"briefs": [signed]}), build_digestor_prompt([], as_of=AS_OF).json_schema)
    bad = {**base, "direction": 2}
    with pytest.raises(Exception):
        validate_json_output(json.dumps({"briefs": [bad]}), build_digestor_prompt([], as_of=AS_OF).json_schema)


# ---------------------------------------------------------------------------
# 4. Offensive $0.15/day + equity governor + C_intel + Day-60 demotion
# ---------------------------------------------------------------------------


def test_offensive_runtime_profile_and_hard_ceiling_intact():
    profile = offensive_runtime_budget()
    assert profile["system2_usd"] == Decimal("0.10")
    assert profile["system1_usd"] == Decimal("0.05")
    assert profile["total_usd"] == Decimal("0.15") == OFFENSIVE_RUNTIME_DAILY_USD
    assert DAILY_LIMIT_USD == Decimal("0.50")  # Wave 4 hard ceiling unchanged


def test_equity_soft_cap_scaling():
    assert abs(equity_soft_cap_usd(Decimal("1000")) - Decimal("15") / Decimal("365")) < Decimal("1e-12")
    assert equity_soft_cap_usd(Decimal("1000")) < Decimal("0.05")
    assert equity_soft_cap_usd(Decimal("5000")) == Decimal("0.12")
    assert equity_soft_cap_usd(Decimal("100000")) == Decimal("0.12")
    assert equity_soft_cap_usd(Decimal("0")) == Decimal("0")
    with pytest.raises(ValueError):
        equity_soft_cap_usd(Decimal("-1"))


def test_tier_a_deferral_preserves_urgent():
    cap = equity_soft_cap_usd(Decimal("1000"))
    assert should_defer_tier_a_batch(urgent=True, spent_usd=cap, total_equity=Decimal("1000")) is False
    assert should_defer_tier_a_batch(urgent=False, spent_usd=Decimal("0"), total_equity=Decimal("1000")) is False
    assert should_defer_tier_a_batch(urgent=False, spent_usd=cap, total_equity=Decimal("1000")) is True
    assert should_defer_tier_a_batch(urgent=False, spent_usd=cap + Decimal("0.01"), total_equity=Decimal("1000")) is True


def test_c_intel_exact_booking():
    bookings = [
        IntelCostBooking(trade_id="t1", sleeve="2A", C_intel_usd=Decimal("0.0125")),
        IntelCostBooking(trade_id="t2", sleeve="2A", C_intel_usd=Decimal("0.0075")),
    ]
    assert aggregate_intel_cost(bookings) == Decimal("0.0200")
    assert apply_intel_cost_to_pnl(Decimal("1.00"), Decimal("0.0125")) == Decimal("0.9875")
    with pytest.raises(ValueError):
        IntelCostBooking(trade_id="t", sleeve="2A", C_intel_usd=Decimal("-0.01"))
    with pytest.raises(ValueError):
        aggregate_intel_cost([object()])  # type: ignore[list-item]


def test_day60_roi_demotion():
    # Before Day 60: never demote, even at a loss.
    assert evaluate_ai_roi_demotion(Decimal("5.00"), Decimal("-1.00"), 59) is False
    assert evaluate_ai_roi_demotion(Decimal("5.00"), Decimal("100.00"), 59) is False
    # Day 60+: non-positive gross profit demotes.
    assert evaluate_ai_roi_demotion(Decimal("0.00"), Decimal("0.00"), 60) is True
    assert evaluate_ai_roi_demotion(Decimal("1.00"), Decimal("-5.00"), 60) is True
    # AI spend > 10% of gross profit demotes; exactly 10% does not.
    assert evaluate_ai_roi_demotion(Decimal("10.01"), Decimal("100.00"), 60) is True
    assert evaluate_ai_roi_demotion(Decimal("10.00"), Decimal("100.00"), 60) is False
    assert evaluate_ai_roi_demotion(Decimal("1.00"), Decimal("100.00"), 90) is False


def test_agy_pm_roles_30_day_cap_enforced(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "ledger.db"))
    from datetime import date

    day = date(2026, 12, 6)
    for i in range(30):
        ledger.reserve(
            call_id=f"pm-{i}",
            role="pm_forecaster",
            model_id="agy/gemini-4-carbon-high",
            max_cost_usd=Decimal("0"),
            provider="antigravity",
            daily_call_cap=30,
            day=day,
        )
    with pytest.raises(Exception, match="cap"):
        ledger.reserve(
            call_id="pm-30",
            role="pm_forecaster",
            model_id="agy/gemini-4-carbon-high",
            max_cost_usd=Decimal("0"),
            provider="antigravity",
            daily_call_cap=30,
            day=day,
        )
