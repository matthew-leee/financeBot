"""Active LLM BudgetLedger, DegradationMode, D-033 ban, and LLMService tests."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from src.llm.ledger import (
    MAX_DAILY_LIMIT_USD,
    BudgetLedger,
    DegradationMode,
    HaltIntelError,
    LedgerCorruptError,
    ReservationRefusedError,
)
from src.llm.models import ChatResponse, ModelSpec, ProviderError, RenderedPrompt, Usage
from src.llm.router import BANNED_MODELS, Router
from src.llm.service import LLMService

UTC = timezone.utc


class _MutableClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 5, 14, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _spec(model_id: str = "deepseek/deepseek-v3.2", *, provider: str = "openrouter", price_in: str = "0.25", price_out: str = "0.38") -> ModelSpec:
    return ModelSpec(
        model_id=model_id,
        provider=provider,  # type: ignore[arg-type]
        tier="A",
        price_in_per_m=Decimal(price_in),
        price_out_per_m=Decimal(price_out),
        price_cache_read_per_m=Decimal("0"),
        price_cache_write_per_m=Decimal("0"),
        context_window=64000,
        supports_structured_outputs=True,
        supports_logprobs=False,
        supports_reasoning_effort=False,
        verified_at=datetime(2026, 12, 1, tzinfo=UTC),
        source="test",
    )


def _prompt(role: str = "digestor") -> RenderedPrompt:
    return RenderedPrompt(
        role=role,  # type: ignore[arg-type]
        template_id="t1",
        template_version="1",
        schema_id="s1",
        schema_version="1",
        messages=(
            {"role": "system", "content": "Return JSON"},
            {"role": "user", "content": "Hello"},
        ),
        json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
        response_format={"type": "json_object"},
        cache_control=(),
        prefix_hash="p" * 64,
        prompt_hash="q" * 64,
    )


def test_budget_ledger_reserve_reconcile_release_and_orphan_expiry(tmp_path: Path):
    clock = _MutableClock()
    ledger = BudgetLedger(tmp_path / "budget.db", daily_limit_usd=Decimal("1.00"), clock=clock)
    try:
        res1 = ledger.reserve(call_id="c1", role="digestor", model_id="deepseek/deepseek-v3.2", max_cost_usd=Decimal("0.40"))
        res2 = ledger.reserve(call_id="c2", role="sentiment", model_id="deepseek/deepseek-v3.2", max_cost_usd=Decimal("0.40"))
        assert ledger.day_totals(date(2026, 12, 5)).reserved_usd == Decimal("0.80")

        # Insufficient remaining budget -> refused
        with pytest.raises(ReservationRefusedError):
            ledger.reserve(call_id="c3", role="curator", model_id="deepseek/deepseek-v3.2", max_cost_usd=Decimal("0.30"))

        # Reconcile res1 with $0.05 cost -> frees reservation and records spend
        rec = ledger.reconcile(
            res1,
            usage=Usage(prompt_tokens=100, completion_tokens=50, provider_cost_usd=Decimal("0.05")),
            model=_spec(),
        )
        assert rec.cost_usd == Decimal("0.05")
        assert rec.overrun is False
        totals = ledger.day_totals(date(2026, 12, 5))
        assert totals.spent_usd == Decimal("0.05")
        assert totals.reserved_usd == Decimal("0.40")

        # Release res2 cleanly -> clears reserved_usd
        ledger.release(res2, reason="provider_error")
        assert ledger.day_totals(date(2026, 12, 5)).reserved_usd == Decimal("0")

        # Duplicate reserve on same call_id fails closed
        with pytest.raises(Exception):
            ledger.reserve(call_id="c1", role="digestor", model_id="deepseek/deepseek-v3.2", max_cost_usd=Decimal("0.10"))

        # Orphan expiration after 16 minutes frees stuck reservation
        ledger.reserve(call_id="c4", role="digestor", model_id="deepseek/deepseek-v3.2", max_cost_usd=Decimal("0.20"))
        clock.now += timedelta(minutes=20)
        assert ledger.expire_orphans(now=clock.now) == 1
        assert ledger.day_totals(date(2026, 12, 5)).reserved_usd == Decimal("0")
    finally:
        ledger.close()


def test_overrun_triggers_halt_intel_and_d033_banned_model_refused(tmp_path: Path):
    clock = _MutableClock()
    ledger = BudgetLedger(tmp_path / "halt.db", daily_limit_usd=Decimal("0.50"), clock=clock)
    try:
        for banned in sorted(BANNED_MODELS):
            with pytest.raises(ReservationRefusedError):
                ledger.reserve(call_id=f"ban-{banned}", role="digestor", model_id=banned, max_cost_usd=Decimal("0.01"))

        res = ledger.reserve(call_id="over-1", role="digestor", model_id="deepseek/deepseek-v3.2", max_cost_usd=Decimal("0.10"))
        rec = ledger.reconcile(
            res,
            usage=Usage(prompt_tokens=100, completion_tokens=100, provider_cost_usd=Decimal("5.00")),
            model=_spec(),
        )
        assert rec.overrun is True
        assert ledger.get_mode(date(2026, 12, 5)) is DegradationMode.HALT_INTEL

        with pytest.raises(HaltIntelError):
            ledger.reserve(call_id="after-halt", role="digestor", model_id="deepseek/deepseek-v3.2", max_cost_usd=Decimal("0.01"))
    finally:
        ledger.close()


def test_daily_call_cap_and_stricter_configured_limit_fail_closed(tmp_path: Path):
    clock = _MutableClock()
    path = tmp_path / "strict.db"
    l1 = BudgetLedger(path, daily_limit_usd=Decimal("1.00"), clock=clock)
    l1.reserve(call_id="cap-1", role="curator", model_id="deepseek/deepseek-v3.2", max_cost_usd=Decimal("0.10"), daily_call_cap=1)
    with pytest.raises(ReservationRefusedError, match="daily_call_cap"):
        l1.reserve(call_id="cap-2", role="curator", model_id="deepseek/deepseek-v3.2", max_cost_usd=Decimal("0.10"), daily_call_cap=1)
    l1.close()

    # Reopening with stricter daily_limit_usd enforces the stricter cap immediately
    l2 = BudgetLedger(path, daily_limit_usd=Decimal("0.05"), clock=clock)
    try:
        with pytest.raises(ReservationRefusedError):
            l2.reserve(call_id="strict-1", role="digestor", model_id="deepseek/deepseek-v3.2", max_cost_usd=Decimal("0.01"))
    finally:
        l2.close()


def test_tampered_or_dropped_table_fails_closed(tmp_path: Path):
    path = tmp_path / "tamper.db"
    ledger = BudgetLedger(path, daily_limit_usd=Decimal("1.00"))
    ledger.reserve(call_id="s1", role="digestor", model_id="deepseek/deepseek-v3.2", max_cost_usd=Decimal("0.01"))
    ledger.close()

    with sqlite3.connect(str(path)) as conn:
        conn.execute("UPDATE budget_days SET limit_usd = 'corrupt-text'")
        conn.commit()
    reopened = BudgetLedger(path, daily_limit_usd=Decimal("1.00"))
    try:
        with pytest.raises((LedgerCorruptError, ValueError)):
            reopened.day_totals(reopened.current_day())
    finally:
        reopened.close()


def test_llm_service_402_and_halt_degrade_deterministically(tmp_path: Path):
    clock = _MutableClock()
    ledger = BudgetLedger(tmp_path / "svc.db", daily_limit_usd=Decimal("1.00"), clock=clock)

    class _Fail402OpenRouter:
        def __init__(self) -> None:
            self.calls = 0

        def chat(self, _req, **_kwargs):
            self.calls += 1
            raise ProviderError("HTTP 402", status_code=402, retryable=False)

    client = _Fail402OpenRouter()
    svc = LLMService(
        router=Router(),
        ledger=ledger,
        openrouter_client=client,  # type: ignore[arg-type]
        clock=clock,
        sleeper=lambda _: None,
    )
    res = svc.call("digestor", _prompt("digestor"), deterministic_fallback=lambda: {"ok": False})
    assert res.ok is True
    assert res.source == "deterministic"
    assert ledger.day_totals(date(2026, 12, 5)).reserved_usd == Decimal("0")

    # Good OpenRouter response reconciles cleanly
    class _OkOpenRouter:
        def chat(self, req, **_kwargs):
            return ChatResponse(
                model_id=req.model_id,
                requested_model_id=req.model_id,
                provider="openrouter",
                content='{"ok": true}',
                usage=Usage(prompt_tokens=10, completion_tokens=5, provider_cost_usd=Decimal("0.001")),
                latency_ms=10,
                raw={},
            )

    svc2 = LLMService(
        router=Router(),
        ledger=ledger,
        openrouter_client=_OkOpenRouter(),  # type: ignore[arg-type]
        clock=clock,
        sleeper=lambda _: None,
    )
    res2 = svc2.call("digestor", _prompt("digestor"), deterministic_fallback=lambda: {"ok": False})
    assert res2.ok is True
    assert res2.data == {"ok": True}
    assert res2.source != "deterministic"
    ledger.close()
