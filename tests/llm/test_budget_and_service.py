"""SPEC-W4-02 offline tests: durable SQLite budget ledger + LLMService.

100% offline: every OpenRouter/AGY transport is an injected fake.  The
concurrency test uses real SQLite WAL files across threads and processes.
"""

from __future__ import annotations

import json
import logging
import math
import multiprocessing
import random
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from src.llm.agy_client import AgyClient
from src.llm.client import OpenRouterClient
from src.llm.ledger import (
    DAILY_LIMIT_USD,
    HALT_REFUSAL_THRESHOLD,
    LEDGER_SCHEMA_VERSION,
    RESERVATION_SAFETY_MULTIPLIER,
    BudgetLedger,
    DegradationMode,
    LedgerCorruptError,
    compute_actual_cost_usd,
    estimate_max_cost_usd,
)
from src.llm.models import (
    AgyClientError,
    BudgetExceededError,
    ChatRequest,
    ChatResponse,
    ModelSpec,
    ProviderError,
    RateLimitedError,
    RoleRoute,
    Usage,
)
from src.llm.prompts import (
    build_curator_prompt,
    build_digestor_prompt,
    build_sentiment_prompt,
    build_strategist_prompt,
)
from src.llm.router import Router
from src.llm.service import LLMService

UTC = timezone.utc
DAY = date(2026, 12, 5)
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
ZERO = Decimal("0")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now = self.now + delta


def _spec(
    model_id: str,
    *,
    provider: str = "openrouter",
    tier: str = "A",
    price_in: str = "0.045",
    price_out: str = "0.25",
    cache_read: str = "0.0025",
    cache_write: str = "0",
    aliases: tuple[str, ...] = (),
    cli_model_arg: str | None = None,
) -> ModelSpec:
    return ModelSpec(
        model_id=model_id,
        provider=provider,  # type: ignore[arg-type]
        tier=tier,  # type: ignore[arg-type]
        price_in_per_m=Decimal(price_in),
        price_out_per_m=Decimal(price_out),
        price_cache_read_per_m=Decimal(cache_read),
        price_cache_write_per_m=Decimal(cache_write),
        context_window=1048576,
        supports_structured_outputs=True,
        supports_logprobs=False,
        supports_reasoning_effort=provider == "openrouter",
        verified_at=NOW,
        source="https://example.invalid/model/endpoints#sha256=test",
        canonical_aliases=aliases,
        cli_model_arg=cli_model_arg,
    )


def _route(
    role: str,
    *,
    primary: ModelSpec,
    fallbacks: tuple[ModelSpec, ...] = (),
    tier: str | None = None,
    max_output_tokens: int = 512,
    reasoning_effort: str | None = None,
    daily_call_cap: int | None = None,
) -> RoleRoute:
    return RoleRoute(
        role=role,  # type: ignore[arg-type]
        tier=tier or primary.tier,  # type: ignore[arg-type]
        primary=primary,
        fallbacks=fallbacks,
        max_output_tokens=max_output_tokens,
        temperature=0.0,
        require_structured=True,
        require_logprobs=False,
        reasoning_effort=reasoning_effort,
        daily_call_cap=daily_call_cap,
    )


def _router(route: RoleRoute) -> Router:
    specs = (route.primary, *route.fallbacks)
    catalog = {spec.model_id: spec for spec in specs}
    return Router(catalog=catalog, routes={route.role: route})


def _ledger(
    tmp_path: Path,
    *,
    clock: Clock | None = None,
    limit: Decimal = DAILY_LIMIT_USD,
    name: str = "ledger.db",
) -> BudgetLedger:
    return BudgetLedger(
        tmp_path / name,
        daily_limit_usd=limit,
        clock=clock or Clock(),
    )


def _rendered(role: str):
    if role == "digestor":
        return build_digestor_prompt([{"event_id": "e1", "text": "news"}], as_of=DAY)
    if role == "sentiment":
        return build_sentiment_prompt([{"symbol": "SPY"}], as_of=DAY)
    if role == "curator":
        return build_curator_prompt(
            {"SPY": 1},
            {"regime": "risk_on"},
            [],
            target_size=3,
            max_per_sector=1,
            as_of=DAY,
        )
    if role == "strategist":
        return build_strategist_prompt("SPY", {"note": "test"}, as_of=DAY)
    raise AssertionError(role)


def _valid_output(role: str) -> str:
    return json.dumps(
        {
            "digestor": {"briefs": []},
            "sentiment": {"scores": []},
            "curator": {"selected": []},
            "strategist": {
                "symbol": "SPY",
                "verdict": "keep",
                "rationale": "test rationale",
            },
        }[role]
    )


def _usage(provider_cost: str | None = "0.0001", **overrides: Any) -> Usage:
    base: dict[str, Any] = {
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "provider_cost_usd": Decimal(provider_cost) if provider_cost is not None else None,
    }
    base.update(overrides)
    return Usage(**base)


def _response(
    spec: ModelSpec,
    content: str,
    *,
    usage: Usage | None = None,
) -> ChatResponse:
    return ChatResponse(
        model_id=spec.model_id,
        requested_model_id=spec.model_id,
        provider=spec.provider,
        content=content,
        usage=usage or _usage(),
        latency_ms=1,
        raw={},
    )


class FakeOpenRouter:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[Any] = []

    def chat(self, req, *, allowed_model_aliases: tuple[str, ...] = ()):
        self.calls.append(req)
        return self.handler(req, allowed_model_aliases)

    @property
    def models(self) -> list[str]:
        return [req.model_id for req in self.calls]


class FakeAgy:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[Any] = []

    def chat(
        self,
        req,
        *,
        cli_model_arg: str | None = None,
        allowed_model_aliases: tuple[str, ...] = (),
    ):
        self.calls.append(req)
        return self.handler(req, cli_model_arg, allowed_model_aliases)


# ---------------------------------------------------------------------------
# 1. Exact reservations
# ---------------------------------------------------------------------------


def test_reserve_reduces_remaining_exact_decimal(tmp_path):
    clock = Clock()
    ledger = _ledger(tmp_path, clock=clock)
    assert DAY == clock().date()

    initial = ledger.day_totals(DAY)
    assert initial.limit_usd == Decimal("2.00")
    assert initial.spent_usd == ZERO
    assert initial.reserved_usd == ZERO
    assert initial.remaining_usd == Decimal("2.00")

    first = ledger.reserve(
        call_id="call-1",
        role="digestor",
        model_id="test/model",
        max_cost_usd=Decimal("0.125"),
    )
    assert first.call_id == "call-1"
    assert first.day == DAY
    assert first.provider == "openrouter"
    assert first.reserved_usd == Decimal("0.125")

    totals = ledger.day_totals(DAY)
    assert totals.spent_usd == ZERO
    assert totals.reserved_usd == Decimal("0.125")
    assert totals.remaining_usd == Decimal("1.875")
    assert totals.call_count == 1

    second = ledger.reserve(
        call_id="call-2",
        role="sentiment",
        model_id="test/model",
        max_cost_usd=Decimal("0.20"),
    )
    assert second.reserved_usd == Decimal("0.20")
    totals = ledger.day_totals(DAY)
    assert totals.reserved_usd == Decimal("0.325")
    assert totals.remaining_usd == Decimal("1.675")

    with pytest.raises(ValueError, match="duplicate call_id"):
        ledger.reserve(
            call_id="call-1",
            role="digestor",
            model_id="test/model",
            max_cost_usd=Decimal("0.01"),
        )
    for bad in (0.1, 1, True, Decimal("NaN"), Decimal("Infinity"), Decimal("-0.01")):
        with pytest.raises(ValueError):
            ledger.reserve(
                call_id=f"bad-{bad!r}",
                role="digestor",
                model_id="test/model",
                max_cost_usd=bad,
            )


# ---------------------------------------------------------------------------
# 2. Reconcile releases the difference / provider cost floor
# ---------------------------------------------------------------------------


def test_reconcile_releases_difference_and_respects_provider_cost(tmp_path):
    ledger = _ledger(tmp_path)
    spec = _spec("test/priced", price_in="1", price_out="10", cache_read="0.1", cache_write="2")

    reservation = ledger.reserve(
        call_id="reconcile-1",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.10"),
    )
    usage = Usage(prompt_tokens=1000, completion_tokens=100, provider_cost_usd=None)
    reconciled = ledger.reconcile(reservation, usage=usage, model=spec)

    expected = (
        Decimal(1000) * Decimal("1") + Decimal(100) * Decimal("10")
    ) / Decimal("1000000")
    assert expected == Decimal("0.002")
    assert reconciled.cost_usd == expected
    assert reconciled.status == "reconciled"
    assert reconciled.overrun is False

    totals = ledger.day_totals(DAY)
    assert totals.spent_usd == expected
    assert totals.reserved_usd == ZERO
    assert totals.remaining_usd == Decimal("2.00") - expected

    second = ledger.reserve(
        call_id="reconcile-2",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.10"),
    )
    provider_usage = Usage(
        prompt_tokens=1,
        completion_tokens=1,
        provider_cost_usd=Decimal("0.05"),
    )
    provider_reconciled = ledger.reconcile(second, usage=provider_usage, model=spec)
    assert provider_reconciled.cost_usd == Decimal("0.05")
    assert provider_reconciled.provider_cost_usd == Decimal("0.05")

    with pytest.raises(ValueError, match="double reconcile/release"):
        ledger.reconcile(second, usage=provider_usage, model=spec)


# ---------------------------------------------------------------------------
# 3. Reasoning tokens and cache-write billing
# ---------------------------------------------------------------------------


def test_reasoning_tokens_not_double_counted_and_cache_write_billed(tmp_path):
    ledger = _ledger(tmp_path)
    spec = _spec(
        "test/cache",
        price_in="1",
        price_out="10",
        cache_read="0.1",
        cache_write="2",
    )
    usage = Usage(
        prompt_tokens=1000,
        completion_tokens=100,
        cached_tokens=400,
        cache_write_tokens=100,
        reasoning_tokens=60,
        provider_cost_usd=None,
    )
    expected = Decimal("0.00184")  # (600 + 40 + 200 + 1000) / 1e6
    assert compute_actual_cost_usd(usage, spec) == expected
    assert compute_actual_cost_usd(usage, spec) != Decimal("0.00244")

    reservation = ledger.reserve(
        call_id="cache-1",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.01"),
    )
    reconciled = ledger.reconcile(reservation, usage=usage, model=spec)
    assert reconciled.cost_usd == expected
    assert reconciled.reasoning_tokens == 60
    assert reconciled.cache_write_tokens == 100

    report = ledger.daily_report(DAY)
    assert report["reasoning_tokens"] == 60
    assert report["cache_write_tokens"] == 100
    assert report["reconciled_cost_usd"] == expected


# ---------------------------------------------------------------------------
# 4. Hard daily ceiling property
# ---------------------------------------------------------------------------


def test_day_cannot_exceed_fifty_cent_limit_property(tmp_path):
    ledger = _ledger(tmp_path)
    spec = _spec("test/property", price_in="0", price_out="0")
    rng = random.Random(20261205)
    booked = ZERO

    for index in range(400):
        amount = Decimal(rng.choice(("0.01", "0.02", "0.05", "0.10")))
        try:
            reservation = ledger.reserve(
                call_id=f"prop-{index}",
                role="digestor",
                model_id=spec.model_id,
                max_cost_usd=amount,
            )
        except BudgetExceededError:
            pass
        else:
            actual = Decimal("0.01")
            ledger.reconcile(
                reservation,
                usage=Usage(
                    prompt_tokens=1,
                    completion_tokens=1,
                    provider_cost_usd=actual,
                ),
                model=spec,
            )
            booked += actual
        totals = ledger.day_totals(DAY)
        assert totals.spent_usd == booked
        assert totals.spent_usd <= DAILY_LIMIT_USD
        assert totals.reserved_usd == ZERO
        assert totals.remaining_usd == max(
            ZERO, DAILY_LIMIT_USD - totals.spent_usd - totals.reserved_usd
        )

    assert booked == DAILY_LIMIT_USD
    with pytest.raises(BudgetExceededError):
        ledger.reserve(
            call_id="prop-final",
            role="digestor",
            model_id=spec.model_id,
            max_cost_usd=Decimal("0.01"),
        )


# ---------------------------------------------------------------------------
# 5. Threads + processes share one SQLite file
# ---------------------------------------------------------------------------

_CONCURRENT_SPEC = _spec("test/concurrent", price_in="0", price_out="0")
_CONCURRENT_USAGE = Usage(
    prompt_tokens=1, completion_tokens=1, provider_cost_usd=Decimal("0.20")
)


def _process_worker(path: str, index: int, barrier, queue) -> None:
    try:
        ledger = BudgetLedger(path, clock=lambda: NOW)
        barrier.wait(timeout=30)
        try:
            reservation = ledger.reserve(
                call_id=f"process-{index}",
                role="digestor",
                model_id=_CONCURRENT_SPEC.model_id,
                max_cost_usd=Decimal("0.20"),
            )
        except BudgetExceededError:
            queue.put(0)
            return
        ledger.reconcile(
            reservation,
            usage=_CONCURRENT_USAGE,
            model=_CONCURRENT_SPEC,
        )
        queue.put(1)
    except BaseException as exc:  # pragma: no cover - failure diagnostics
        queue.put(("error", type(exc).__name__, str(exc)))


def test_concurrent_threads_and_processes_never_overspend(tmp_path):
    thread_ledger = _ledger(tmp_path, name="threads.db")

    def thread_worker(index: int) -> int:
        try:
            reservation = thread_ledger.reserve(
                call_id=f"thread-{index}",
                role="digestor",
                model_id=_CONCURRENT_SPEC.model_id,
                max_cost_usd=Decimal("0.20"),
            )
        except BudgetExceededError:
            return 0
        thread_ledger.reconcile(
            reservation,
            usage=_CONCURRENT_USAGE,
            model=_CONCURRENT_SPEC,
        )
        return 1

    with ThreadPoolExecutor(max_workers=20) as executor:
        thread_results = list(executor.map(thread_worker, range(20)))
    assert sum(thread_results) == 10
    thread_totals = thread_ledger.day_totals(DAY)
    assert thread_totals.spent_usd == DAILY_LIMIT_USD
    assert thread_totals.reserved_usd == ZERO
    assert thread_totals.remaining_usd == ZERO

    process_path = str(tmp_path / "processes.db")
    BudgetLedger(process_path, clock=lambda: NOW)
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(20)
    queue = ctx.Queue()
    processes = [
        ctx.Process(
            target=_process_worker,
            args=(process_path, index, barrier, queue),
        )
        for index in range(20)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=90)
        assert not process.is_alive(), "concurrent ledger worker did not finish"

    process_results = [queue.get(timeout=15) for _ in processes]
    assert all(result in (0, 1) for result in process_results), process_results
    assert sum(process_results) == 10

    final = BudgetLedger(process_path, clock=lambda: NOW)
    process_totals = final.day_totals(DAY)
    assert process_totals.spent_usd == DAILY_LIMIT_USD
    assert process_totals.reserved_usd == ZERO
    assert process_totals.remaining_usd == ZERO
    assert final.daily_report(DAY)["calls"]["by_status"] == {"reconciled": 10}


# ---------------------------------------------------------------------------
# 6. Overrun clamps and trips HALT_INTEL
# ---------------------------------------------------------------------------


def test_overrun_clamps_remaining_and_trips_halt_intel(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    ledger = _ledger(tmp_path)
    spec = _spec("test/overrun", price_in="0", price_out="0")

    reservation = ledger.reserve(
        call_id="overrun-1",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.01"),
    )
    reconciled = ledger.reconcile(
        reservation,
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=1,
            provider_cost_usd=Decimal("1001"),
        ),
        model=spec,
    )
    assert reconciled.overrun is True
    assert reconciled.cost_usd == Decimal("1001")

    totals = ledger.day_totals(DAY)
    assert totals.spent_usd == Decimal("1001")
    assert totals.reserved_usd == ZERO
    assert totals.remaining_usd == ZERO
    assert totals.mode is DegradationMode.HALT_INTEL
    assert ledger.get_mode(DAY) is DegradationMode.HALT_INTEL
    assert "OVERRUN" in caplog.text
    assert "[budget] OVERRUN" in caplog.text
    assert "remaining_usd=0" in caplog.text

    with pytest.raises(BudgetExceededError, match="HALT_INTEL"):
        ledger.reserve(
            call_id="overrun-2",
            role="digestor",
            model_id=spec.model_id,
            max_cost_usd=Decimal("0.01"),
        )

    # Sub-cap estimate drift: actual > reservation does NOT trip HALT_INTEL
    # when new_spent stays under the daily cap; it is logged as
    # ESTIMATE_DRIFT and the day stays NORMAL.
    caplog.clear()
    second_ledger = _ledger(tmp_path, name="overrun-small.db")
    second_reservation = second_ledger.reserve(
        call_id="overrun-small",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.001"),
    )
    second = second_ledger.reconcile(
        second_reservation,
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=1,
            provider_cost_usd=Decimal("0.002"),
        ),
        model=spec,
    )
    assert second.overrun is False
    assert second.estimate_drift is True
    assert second.cost_usd == Decimal("0.002")
    assert second_ledger.day_totals(DAY).mode is DegradationMode.NORMAL
    assert second_ledger.get_mode(DAY) is DegradationMode.NORMAL
    assert second_ledger.day_totals(DAY).remaining_usd == Decimal("1.998")
    assert second_ledger.day_totals(DAY).spent_usd == Decimal("0.002")
    assert "[budget] ESTIMATE_DRIFT" in caplog.text
    assert "remaining_usd=1.998" in caplog.text

    # A follow-up call still reserves and reconciles cleanly after drift.
    followup_reservation = second_ledger.reserve(
        call_id="overrun-small-followup",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.01"),
    )
    followup = second_ledger.reconcile(
        followup_reservation,
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=1,
            provider_cost_usd=Decimal("0.005"),
        ),
        model=spec,
    )
    assert followup.overrun is False
    assert followup.estimate_drift is False
    assert followup.cost_usd == Decimal("0.005")
    assert second_ledger.day_totals(DAY).spent_usd == Decimal("0.007")
    assert second_ledger.day_totals(DAY).remaining_usd == Decimal("1.993")
    assert second_ledger.get_mode(DAY) is DegradationMode.NORMAL


def test_cumulative_spend_over_daily_cap_trips_halt_intel(tmp_path, caplog):
    """A second call pushing new_spent over the cap trips HALT_INTEL."""
    caplog.set_level(logging.WARNING)
    ledger = _ledger(tmp_path, name="cumulative.db")
    spec = _spec("test/cumulative", price_in="0", price_out="0")

    first_reservation = ledger.reserve(
        call_id="cumulative-1",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("1.50"),
    )
    first = ledger.reconcile(
        first_reservation,
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=1,
            provider_cost_usd=Decimal("1.50"),
        ),
        model=spec,
    )
    assert first.overrun is False
    assert first.estimate_drift is False
    assert ledger.day_totals(DAY).spent_usd == Decimal("1.50")
    assert ledger.get_mode(DAY) is DegradationMode.NORMAL

    # The $0.50 reservation fits the $2.00 cap; the $0.51 actual
    # pushes new_spent to $2.01 > $2.00 and must trip HALT_INTEL.
    second_reservation = ledger.reserve(
        call_id="cumulative-2",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.50"),
    )
    second = ledger.reconcile(
        second_reservation,
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=1,
            provider_cost_usd=Decimal("0.51"),
        ),
        model=spec,
    )
    assert second.overrun is True
    assert second.estimate_drift is True
    assert second.cost_usd == Decimal("0.51")

    totals = ledger.day_totals(DAY)
    assert totals.spent_usd == Decimal("2.01")
    assert totals.reserved_usd == ZERO
    assert totals.remaining_usd == ZERO
    assert totals.mode is DegradationMode.HALT_INTEL
    assert ledger.get_mode(DAY) is DegradationMode.HALT_INTEL
    assert "[budget] OVERRUN" in caplog.text

    with pytest.raises(BudgetExceededError, match="HALT_INTEL"):
        ledger.reserve(
            call_id="cumulative-3",
            role="digestor",
            model_id=spec.model_id,
            max_cost_usd=Decimal("0.01"),
        )


# ---------------------------------------------------------------------------
# 7. Release on error + orphan expiry
# ---------------------------------------------------------------------------


def test_release_on_error_and_orphan_expiry(tmp_path):
    clock = Clock()
    ledger = _ledger(tmp_path, clock=clock)
    spec = _spec("test/orphan", price_in="0", price_out="0")

    failed = ledger.reserve(
        call_id="failed-call",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.20"),
    )
    ledger.release(failed, reason="provider_error:AgyClientError")
    totals = ledger.day_totals(DAY)
    assert totals.reserved_usd == ZERO
    assert totals.remaining_usd == DAILY_LIMIT_USD
    assert ledger.daily_report(DAY)["calls"]["by_status"] == {"released": 1}

    with pytest.raises(ValueError, match="double release/reconcile"):
        ledger.release(failed, reason="again")
    with pytest.raises(ValueError, match="reason"):
        ledger.release(failed, reason="   ")

    orphan = ledger.reserve(
        call_id="orphan-call",
        role="sentiment",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.10"),
    )
    clock.advance(timedelta(hours=2))
    recent = ledger.reserve(
        call_id="recent-call",
        role="sentiment",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.20"),
    )
    assert ledger.day_totals(DAY).reserved_usd == Decimal("0.30")

    expired = ledger.expire_orphans(older_than=timedelta(hours=1))
    assert expired == 1
    totals = ledger.day_totals(DAY)
    assert totals.reserved_usd == Decimal("0.20")
    assert totals.remaining_usd == Decimal("1.80")
    assert ledger.expire_orphans(older_than=timedelta(hours=1)) == 0

    with sqlite3.connect(ledger.path) as conn:
        row = conn.execute(
            "SELECT status, reason FROM calls WHERE call_id=?",
            (orphan.call_id,),
        ).fetchone()
    assert row == ("released", "orphan_expired")
    ledger.release(recent, reason="cleanup")


# ---------------------------------------------------------------------------
# 8. UTC day boundary + historical limit audit
# ---------------------------------------------------------------------------


def test_day_boundary_utc_and_historical_limit_auditable(tmp_path):
    clock = Clock(datetime(2026, 12, 5, 23, 59, 59, tzinfo=UTC))
    path = tmp_path / "boundary.db"
    ledger = BudgetLedger(path, daily_limit_usd=Decimal("0.50"), clock=clock)
    spec = _spec("test/day", price_in="0", price_out="0")

    first = ledger.reserve(
        call_id="dec-5",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.10"),
    )
    assert first.day == date(2026, 12, 5)

    clock.now = datetime(2026, 12, 6, 0, 0, 1, tzinfo=UTC)
    second = ledger.reserve(
        call_id="dec-6",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.10"),
    )
    assert second.day == date(2026, 12, 6)
    assert ledger.day_totals(date(2026, 12, 5)).reserved_usd == Decimal("0.10")
    assert ledger.day_totals(date(2026, 12, 6)).reserved_usd == Decimal("0.10")

    # A later lower configured limit must not rewrite the historical day row.
    lower_ledger = BudgetLedger(
        path,
        daily_limit_usd=Decimal("0.25"),
        clock=clock,
    )
    third = lower_ledger.reserve(
        call_id="dec-6-second",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.15"),
    )
    assert third.day == date(2026, 12, 6)
    assert lower_ledger.day_totals(date(2026, 12, 6)).limit_usd == Decimal("0.50")
    assert lower_ledger.day_totals(date(2026, 12, 6)).reserved_usd == Decimal("0.25")

    # A brand-new day uses the new configured limit.
    clock.now = datetime(2026, 12, 7, 0, 0, 1, tzinfo=UTC)
    lower_ledger.reserve(
        call_id="dec-7",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.20"),
    )
    assert lower_ledger.day_totals(date(2026, 12, 7)).limit_usd == Decimal("0.25")
    with pytest.raises(BudgetExceededError):
        lower_ledger.reserve(
            call_id="dec-7-over",
            role="digestor",
            model_id=spec.model_id,
            max_cost_usd=Decimal("0.10"),
        )

    # A non-UTC aware clock still stamps the UTC date.
    clock.now = datetime(
        2026, 12, 8, 0, 30, tzinfo=timezone(timedelta(hours=2))
    )
    cross = lower_ledger.reserve(
        call_id="dec-7-tz",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.01"),
    )
    assert cross.day == date(2026, 12, 7)

    with sqlite3.connect(path) as conn:
        version = conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
    assert version == (str(LEDGER_SCHEMA_VERSION),)
    assert lower_ledger.daily_report(date(2026, 12, 5))["limit_usd"] == Decimal("0.50")


# ---------------------------------------------------------------------------
# 9. AGY daily caps + zero OpenRouter spend
# ---------------------------------------------------------------------------


def test_agy_daily_call_caps_enforced_and_zero_openrouter_spend(tmp_path):
    ledger = _ledger(tmp_path)
    agy_spec = _spec(
        "agy/gemini-4-carbon-high",
        provider="antigravity",
        tier="B",
        price_in="0",
        price_out="0",
        cache_read="0",
        cache_write="0",
        cli_model_arg="gemini-4-carbon-high",
    )
    first = ledger.reserve(
        call_id="agy-1",
        role="curator",
        model_id=agy_spec.model_id,
        max_cost_usd=ZERO,
        provider="antigravity",
        daily_call_cap=2,
    )
    second = ledger.reserve(
        call_id="agy-2",
        role="curator",
        model_id=agy_spec.model_id,
        max_cost_usd=ZERO,
        provider="antigravity",
        daily_call_cap=2,
    )
    with pytest.raises(BudgetExceededError, match="AGY daily call cap"):
        ledger.reserve(
            call_id="agy-3",
            role="curator",
            model_id=agy_spec.model_id,
            max_cost_usd=ZERO,
            provider="antigravity",
            daily_call_cap=2,
        )
    assert ledger.day_totals(DAY).spent_usd == ZERO
    assert ledger.day_totals(DAY).reserved_usd == ZERO

    ledger.release(second, reason="test_slot_freed")
    third = ledger.reserve(
        call_id="agy-3",
        role="curator",
        model_id=agy_spec.model_id,
        max_cost_usd=ZERO,
        provider="antigravity",
        daily_call_cap=2,
    )
    ledger.reconcile(
        first,
        usage=Usage(prompt_tokens=10, completion_tokens=5, provider_cost_usd=ZERO),
        model=agy_spec,
    )
    # One reconciled + one reserved still consumes both slots.
    with pytest.raises(BudgetExceededError):
        ledger.reserve(
            call_id="agy-4",
            role="curator",
            model_id=agy_spec.model_id,
            max_cost_usd=ZERO,
            provider="antigravity",
            daily_call_cap=2,
        )
    assert compute_actual_cost_usd(
        Usage(prompt_tokens=10, completion_tokens=5, provider_cost_usd=Decimal("99")),
        agy_spec,
    ) == ZERO
    with pytest.raises(ValueError, match="exactly Decimal"):
        ledger.reserve(
            call_id="agy-paid",
            role="curator",
            model_id=agy_spec.model_id,
            max_cost_usd=Decimal("0.01"),
            provider="antigravity",
            daily_call_cap=2,
        )
    ledger.release(third, reason="cleanup")

    # The service must pass route.daily_call_cap for AGY: third call falls
    # back to the OpenRouter carbon model instead of a third AGY call.
    router = Router()
    service_ledger = _ledger(tmp_path, name="service-caps.db")
    agy_spec_default = router.catalog["agy/gemini-4-carbon-high"]
    carbon_spec = router.catalog["google/gemini-4-carbon"]

    def agy_handler(req, cli, aliases):
        assert cli == "gemini-4-carbon-high"
        return _response(
            agy_spec_default,
            _valid_output("curator"),
            usage=Usage(
                prompt_tokens=10,
                completion_tokens=5,
                provider_cost_usd=ZERO,
            ),
        )

    agy = FakeAgy(agy_handler)
    openrouter = FakeOpenRouter(
        lambda req, aliases: _response(carbon_spec, _valid_output("curator"))
    )
    service = LLMService(
        router=router,
        ledger=service_ledger,
        openrouter_client=openrouter,
        agy_client=agy,
        clock=Clock(),
    )
    rendered = _rendered("curator")
    for _ in range(2):
        result = service.call("curator", rendered)
        assert result.ok and result.served_model == agy_spec_default.model_id
    third_result = service.call("curator", rendered)
    assert third_result.ok
    assert third_result.served_model == carbon_spec.model_id
    assert len(agy.calls) == 2
    assert openrouter.models == [carbon_spec.model_id]
    assert service_ledger.day_totals(DAY).spent_usd == Decimal("0.0004")


# ---------------------------------------------------------------------------
# 10. AGY unavailable -> carbon -> ember -> deepseek
# ---------------------------------------------------------------------------


def test_agy_unavailable_falls_back_to_carbon_then_ember_then_deepseek(tmp_path):
    router = Router()
    agy_spec = router.catalog["agy/gemini-4-carbon-high"]
    carbon = router.catalog["google/gemini-4-carbon"]
    ember = router.catalog["meta/muse-ember"]
    deepseek = router.catalog["deepseek/deepseek-v4.1-flash-1017"]

    agy = FakeAgy(
        lambda req, cli, aliases: (_ for _ in ()).throw(
            AgyClientError("agy unavailable", retryable=True)
        )
    )

    def handler(req, aliases):
        if req.model_id == carbon.model_id:
            assert aliases == carbon.canonical_aliases
            raise ProviderError("carbon 503", status_code=503, retryable=True)
        if req.model_id == ember.model_id:
            assert aliases == ember.canonical_aliases
            raise RateLimitedError(
                "ember 429",
                status_code=429,
                retryable=True,
                retry_after_seconds=1.0,
            )
        assert req.model_id == deepseek.model_id
        assert aliases == deepseek.canonical_aliases
        return _response(deepseek, _valid_output("curator"))

    openrouter = FakeOpenRouter(handler)
    ledger = _ledger(tmp_path)
    service = LLMService(
        router=router,
        ledger=ledger,
        openrouter_client=openrouter,
        agy_client=agy,
        clock=Clock(),
    )

    result = service.call("curator", _rendered("curator"))
    assert result.ok is True
    assert result.source == "llm"
    assert result.served_model == deepseek.model_id
    assert result.provider == "openrouter"
    assert result.degraded is True
    assert result.escalated is True
    assert len(agy.calls) == 1
    assert openrouter.models == [
        carbon.model_id,
        ember.model_id,
        deepseek.model_id,
    ]
    assert openrouter.calls[0].reasoning_effort == "high"
    assert openrouter.calls[1].reasoning_effort is None
    assert openrouter.calls[2].reasoning_effort is None
    assert result.template_id == "curator"
    assert result.template_version == "1.0.0"
    assert result.schema_id == "curator"
    assert result.schema_version == "1.0.0"
    assert result.prefix_hash
    assert result.prompt_hash

    events = result.fallback_events
    assert len(events) == 3
    assert events[0]["from_model"] == agy_spec.model_id
    assert events[0]["to_model"] == carbon.model_id
    assert events[0]["from_tier"] == "B"
    assert events[0]["to_tier"] == "B"
    assert "AgyClientError" in events[0]["reason"]
    assert events[1]["from_model"] == carbon.model_id
    assert events[1]["to_model"] == ember.model_id
    assert events[1]["to_tier"] == "A"
    assert events[1]["escalated"] is False
    assert events[2]["to_model"] == deepseek.model_id

    totals = ledger.day_totals(DAY)
    assert totals.spent_usd == Decimal("0.0001")
    assert totals.reserved_usd == ZERO


# ---------------------------------------------------------------------------
# 11. Schema repair: one same-model retry, never a model switch
# ---------------------------------------------------------------------------


def test_schema_error_repairs_once_on_same_model_never_switches_model(tmp_path):
    primary = _spec("test/primary", price_out="1")
    fallback = _spec("test/fallback", price_out="2")
    route = _route("digestor", primary=primary, fallbacks=(fallback,))
    router = _router(route)
    ledger = _ledger(tmp_path, name="repair-ok.db")
    primary_calls: list[Any] = []
    fallback_calls: list[Any] = []

    def handler(req, aliases):
        if req.model_id == fallback.model_id:
            fallback_calls.append(req)
            return _response(fallback, _valid_output("digestor"))
        primary_calls.append(req)
        if len(primary_calls) == 1:
            return _response(primary, "{}")
        assert len(req.messages) == 4
        assert req.messages[-1]["role"] == "user"
        assert "failed schema validation" in req.messages[-1]["content"]
        return _response(primary, _valid_output("digestor"))

    openrouter = FakeOpenRouter(handler)
    service = LLMService(
        router=router,
        ledger=ledger,
        openrouter_client=openrouter,
        clock=Clock(),
    )
    result = service.call("digestor", _rendered("digestor"))
    assert result.ok is True
    assert result.served_model == primary.model_id
    assert len(primary_calls) == 2
    assert fallback_calls == []
    assert ledger.day_totals(DAY).spent_usd == Decimal("0.0002")
    assert ledger.day_totals(DAY).reserved_usd == ZERO

    # A second invalid output must stop the chain, not switch models.
    second_ledger = _ledger(tmp_path, name="repair-fail.db")
    second_primary_calls: list[Any] = []
    second_fallback_calls: list[Any] = []

    def second_handler(req, aliases):
        if req.model_id == fallback.model_id:
            second_fallback_calls.append(req)
            return _response(fallback, _valid_output("digestor"))
        second_primary_calls.append(req)
        return _response(primary, "{}")

    second_service = LLMService(
        router=router,
        ledger=second_ledger,
        openrouter_client=FakeOpenRouter(second_handler),
        clock=Clock(),
    )
    deterministic = {"briefs": [], "deterministic": True}
    failed = second_service.call(
        "digestor",
        _rendered("digestor"),
        deterministic_fallback=lambda: deterministic,
    )
    assert failed.ok is True
    assert failed.source == "deterministic"
    assert failed.mode is DegradationMode.DETERMINISTIC
    assert failed.degraded is True
    assert failed.data == deterministic
    assert len(second_primary_calls) == 2
    assert second_fallback_calls == []
    assert second_ledger.day_totals(DAY).spent_usd == Decimal("0.0002")


# ---------------------------------------------------------------------------
# 12. Budget exhaustion -> deterministic -> HALT after three refusals
# ---------------------------------------------------------------------------


def test_budget_exhaustion_degrades_deterministically_and_halts_after_three(
    tmp_path, caplog
):
    caplog.set_level(logging.WARNING)
    expensive = _spec("test/too-expensive", price_in="1000", price_out="1000")
    route = _route("digestor", primary=expensive, max_output_tokens=8192)
    router = _router(route)
    ledger = _ledger(tmp_path)
    openrouter = FakeOpenRouter(
        lambda req, aliases: (_ for _ in ()).throw(
            AssertionError("budget-refused call must never reach the client")
        )
    )
    service = LLMService(
        router=router,
        ledger=ledger,
        openrouter_client=openrouter,
        clock=Clock(),
    )
    deterministic = {"briefs": [], "budget": "deterministic"}
    rendered = _rendered("digestor")

    assert estimate_max_cost_usd(
        rendered.messages, route.max_output_tokens, expensive
    ) > DAILY_LIMIT_USD

    for _ in range(2):
        result = service.call(
            "digestor", rendered, deterministic_fallback=lambda: deterministic
        )
        assert result.ok is True
        assert result.source == "deterministic"
        assert result.mode is DegradationMode.DETERMINISTIC
        assert result.degraded is True
        assert result.served_model is None
        assert result.data == deterministic
        assert ledger.get_mode(DAY) is DegradationMode.NORMAL
    assert ledger.daily_report(DAY)["budget_refusals"] == 2
    assert openrouter.calls == []

    halted = service.call(
        "digestor", rendered, deterministic_fallback=lambda: deterministic
    )
    assert halted.ok is True
    assert halted.source == "halt_intel"
    assert halted.mode is DegradationMode.HALT_INTEL
    assert halted.degraded is True
    assert halted.data == deterministic
    assert ledger.get_mode(DAY) is DegradationMode.HALT_INTEL
    assert ledger.daily_report(DAY)["budget_refusals"] == HALT_REFUSAL_THRESHOLD
    assert "[budget] HALT_INTEL" in caplog.text

    after_halt = service.call(
        "digestor", rendered, deterministic_fallback=lambda: deterministic
    )
    assert after_halt.source == "halt_intel"
    assert after_halt.mode is DegradationMode.HALT_INTEL
    assert openrouter.calls == []


def test_budget_exhaustion_prefers_cached_fallback(tmp_path):
    expensive = _spec("test/too-expensive-cached", price_in="1000", price_out="1000")
    route = _route("digestor", primary=expensive, max_output_tokens=8192)
    openrouter = FakeOpenRouter(
        lambda req, aliases: (_ for _ in ()).throw(
            AssertionError("budget-refused call must never reach the client")
        )
    )
    service = LLMService(
        router=_router(route),
        ledger=_ledger(tmp_path),
        openrouter_client=openrouter,
        clock=Clock(),
    )
    cached = {"briefs": [], "cached": True}
    deterministic = {"briefs": [], "deterministic": True}
    calls = {"cached": 0, "deterministic": 0}

    def cached_fallback():
        calls["cached"] += 1
        return cached

    def deterministic_fallback():
        calls["deterministic"] += 1
        return deterministic

    rendered = _rendered("digestor")
    for _ in range(2):
        result = service.call(
            "digestor",
            rendered,
            cached_fallback=cached_fallback,
            deterministic_fallback=deterministic_fallback,
        )
        assert result.ok is True
        assert result.source == "cached_only"
        assert result.mode is DegradationMode.CACHED_ONLY
        assert result.data == cached
    assert calls == {"cached": 2, "deterministic": 0}

    halted = service.call(
        "digestor",
        rendered,
        cached_fallback=cached_fallback,
        deterministic_fallback=deterministic_fallback,
    )
    assert halted.source == "halt_intel"
    assert halted.mode is DegradationMode.HALT_INTEL
    assert halted.data == cached
    assert calls == {"cached": 3, "deterministic": 0}
    assert openrouter.calls == []


# ---------------------------------------------------------------------------
# 13. Zero calls after HALT until the next UTC day
# ---------------------------------------------------------------------------

def test_no_calls_attempted_after_halt_intel_until_next_utc_day(tmp_path):
    router = Router()
    clock = Clock()
    ledger = _ledger(tmp_path, clock=clock)
    openrouter = FakeOpenRouter(
        lambda req, aliases: _response(
            router.catalog["deepseek/deepseek-v4.1-flash-1017"],
            _valid_output("digestor"),
        )
    )
    service = LLMService(
        router=router,
        ledger=ledger,
        openrouter_client=openrouter,
        clock=clock,
    )
    rendered = _rendered("digestor")
    fallback = {"briefs": [], "halt": True}

    assert (
        ledger.record_budget_refusal(DAY, role="digestor", reason="test_force_halt")
        is DegradationMode.NORMAL
    )
    assert (
        ledger.record_budget_refusal(DAY, role="digestor", reason="test_force_halt")
        is DegradationMode.NORMAL
    )
    assert (
        ledger.record_budget_refusal(DAY, role="digestor", reason="test_force_halt")
        is DegradationMode.HALT_INTEL
    )
    assert ledger.get_mode(DAY) is DegradationMode.HALT_INTEL

    halted = service.call(
        "digestor", rendered, deterministic_fallback=lambda: fallback
    )
    assert halted.source == "halt_intel"
    assert halted.mode is DegradationMode.HALT_INTEL
    assert halted.data == fallback
    assert openrouter.calls == []

    clock.now = datetime(2026, 12, 6, 0, 0, 1, tzinfo=UTC)
    next_day = service.call("digestor", rendered)
    assert next_day.ok is True
    assert next_day.source == "llm"
    assert next_day.mode is DegradationMode.NORMAL
    assert next_day.served_model == "deepseek/deepseek-v4.1-flash-1017"
    assert len(openrouter.calls) == 1
    assert ledger.get_mode(DAY) is DegradationMode.HALT_INTEL
    assert ledger.get_mode(date(2026, 12, 6)) is DegradationMode.NORMAL


# ---------------------------------------------------------------------------
# 14. Escalation + tier downgrade are logged explicitly
# ---------------------------------------------------------------------------


def test_escalation_and_tier_downgrade_logged_explicitly(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    router = Router()
    agy_spec = router.catalog["agy/gemini-4-carbon-high"]
    carbon = router.catalog["google/gemini-4-carbon"]
    ember = router.catalog["meta/muse-ember"]

    agy = FakeAgy(
        lambda req, cli, aliases: (_ for _ in ()).throw(
            AgyClientError("agy permission denied", retryable=True)
        )
    )

    def handler(req, aliases):
        if req.model_id == carbon.model_id:
            raise ProviderError("carbon down", status_code=503, retryable=True)
        assert req.model_id == ember.model_id
        return _response(ember, _valid_output("curator"))

    openrouter = FakeOpenRouter(handler)
    service = LLMService(
        router=router,
        ledger=_ledger(tmp_path),
        openrouter_client=openrouter,
        agy_client=agy,
        clock=Clock(),
    )
    result = service.call("curator", _rendered("curator"))
    assert result.ok is True
    assert result.served_model == ember.model_id
    assert result.degraded is True
    assert result.escalated is True

    events = result.fallback_events
    assert len(events) == 2
    assert events[0]["from_model"] == agy_spec.model_id
    assert events[0]["to_model"] == carbon.model_id
    assert events[0]["from_tier"] == "B"
    assert events[0]["to_tier"] == "B"
    assert events[0]["escalated"] is True
    assert events[0]["degraded"] is True
    assert events[0]["price_delta"] > ZERO

    assert events[1]["from_model"] == carbon.model_id
    assert events[1]["to_model"] == ember.model_id
    assert events[1]["from_tier"] == "B"
    assert events[1]["to_tier"] == "A"
    assert events[1]["escalated"] is False
    assert events[1]["degraded"] is True
    assert events[1]["price_delta"] < ZERO

    assert "[service] fallback" in caplog.text
    assert "from_model=" + agy_spec.model_id in caplog.text
    assert "to_model=" + carbon.model_id in caplog.text
    assert "from_tier=B" in caplog.text
    assert "to_tier=A" in caplog.text
    assert "escalated=True" in caplog.text
    assert "degraded=True" in caplog.text


# ---------------------------------------------------------------------------
# Adversarial extras
# ---------------------------------------------------------------------------


def test_require_tier_b_refuses_tier_a_fallback(tmp_path):
    router = Router()
    agy_spec = router.catalog["agy/gemini-4-carbon-high"]
    carbon = router.catalog["google/gemini-4-carbon"]
    ember = router.catalog["meta/muse-ember"]
    agy = FakeAgy(
        lambda req, cli, aliases: (_ for _ in ()).throw(
            AgyClientError("agy missing", retryable=True)
        )
    )

    def handler(req, aliases):
        if req.model_id == carbon.model_id:
            raise ProviderError("carbon down", status_code=503, retryable=True)
        raise AssertionError(f"Tier-A fallback must not be called: {req.model_id}")

    openrouter = FakeOpenRouter(handler)
    service = LLMService(
        router=router,
        ledger=_ledger(tmp_path, name="tier-b.db"),
        openrouter_client=openrouter,
        agy_client=agy,
        clock=Clock(),
    )
    fallback = {"selected": [], "tier_b_only": True}
    result = service.call(
        "curator",
        _rendered("curator"),
        deterministic_fallback=lambda: fallback,
        require_tier_b=True,
    )
    assert result.ok is True
    assert result.source == "deterministic"
    assert result.data == fallback
    assert result.degraded is True
    assert openrouter.models == [carbon.model_id]
    assert ember.model_id not in openrouter.models

    tier_a_router = Router()
    tier_a_openrouter = FakeOpenRouter(
        lambda req, aliases: (_ for _ in ()).throw(
            AssertionError("Tier-A route must be entirely refused")
        )
    )
    tier_a_service = LLMService(
        router=tier_a_router,
        ledger=_ledger(tmp_path, name="tier-a.db"),
        openrouter_client=tier_a_openrouter,
        clock=Clock(),
    )
    tier_a_result = tier_a_service.call(
        "digestor",
        _rendered("digestor"),
        deterministic_fallback=lambda: {"briefs": []},
        require_tier_b=True,
    )
    assert tier_a_result.ok is True
    assert tier_a_result.source == "deterministic"
    assert tier_a_openrouter.calls == []
    assert any(
        event["reason"] == "require_tier_b_rejected_tier_a"
        for event in tier_a_result.fallback_events
    )
    assert agy_spec.model_id not in openrouter.models


def test_corrupt_or_unversioned_sqlite_fails_closed(tmp_path):
    corrupt = tmp_path / "corrupt.db"
    payload = b"this is definitely not a sqlite database\n" * 128
    corrupt.write_bytes(payload)
    with pytest.raises(LedgerCorruptError):
        BudgetLedger(corrupt)
    assert corrupt.read_bytes() == payload

    unversioned = tmp_path / "unversioned.db"
    with sqlite3.connect(unversioned) as conn:
        conn.execute("CREATE TABLE calls(call_id TEXT PRIMARY KEY)")
    with pytest.raises(LedgerCorruptError, match="schema_meta"):
        BudgetLedger(unversioned)

    unrelated = tmp_path / "unrelated.db"
    with sqlite3.connect(unrelated) as conn:
        conn.execute("CREATE TABLE some_other_app(id INTEGER PRIMARY KEY)")
    with pytest.raises(LedgerCorruptError, match="schema_meta"):
        BudgetLedger(unrelated)

    wrong_version = tmp_path / "wrong-version.db"
    BudgetLedger(wrong_version)
    with sqlite3.connect(wrong_version) as conn:
        conn.execute(
            "UPDATE schema_meta SET value='999' WHERE key='schema_version'"
        )
    with pytest.raises(LedgerCorruptError, match="schema version mismatch"):
        BudgetLedger(wrong_version)


def test_nonretryable_400_does_not_burn_fallback_chain(tmp_path):
    primary = _spec("test/primary-400")
    fallback = _spec("test/fallback-400")
    route = _route("digestor", primary=primary, fallbacks=(fallback,))
    router = _router(route)

    def handler(req, aliases):
        assert req.model_id == primary.model_id
        raise ProviderError("bad prompt", status_code=400, retryable=False)

    openrouter = FakeOpenRouter(handler)
    ledger = _ledger(tmp_path, name="400-raise.db")
    service = LLMService(
        router=router,
        ledger=ledger,
        openrouter_client=openrouter,
        clock=Clock(),
    )
    with pytest.raises(ProviderError) as excinfo:
        service.call("digestor", _rendered("digestor"))
    assert excinfo.value.status_code == 400
    assert excinfo.value.retryable is False
    assert openrouter.models == [primary.model_id]
    assert ledger.day_totals(DAY).reserved_usd == ZERO
    assert ledger.day_totals(DAY).spent_usd == ZERO

    def fallback_forbidden(req, aliases):
        raise AssertionError(f"fallback must not be called: {req.model_id}")

    second_openrouter = FakeOpenRouter(fallback_forbidden)
    second_ledger = _ledger(tmp_path, name="400-fallback.db")
    second_service = LLMService(
        router=router,
        ledger=second_ledger,
        openrouter_client=second_openrouter,
        clock=Clock(),
    )
    deterministic = {"briefs": [], "nonretryable": True}
    result = second_service.call(
        "digestor",
        _rendered("digestor"),
        deterministic_fallback=lambda: deterministic,
    )
    assert result.ok is True
    assert result.source == "deterministic"
    assert result.mode is DegradationMode.DETERMINISTIC
    assert result.data == deterministic
    assert second_openrouter.models == [primary.model_id]
    assert second_ledger.day_totals(DAY).reserved_usd == ZERO


def test_daily_report_cache_hit_rate_and_savings(tmp_path):
    ledger = _ledger(tmp_path)
    spec = _spec(
        "test/report",
        price_in="1",
        price_out="10",
        cache_read="0.1",
        cache_write="2",
    )
    first = ledger.reserve(
        call_id="report-1",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.10"),
    )
    ledger.reconcile(
        first,
        usage=Usage(
            prompt_tokens=1000,
            completion_tokens=50,
            cached_tokens=400,
            cache_write_tokens=100,
            provider_cost_usd=None,
        ),
        model=spec,
    )
    second = ledger.reserve(
        call_id="report-2",
        role="sentiment",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.10"),
    )
    ledger.reconcile(
        second,
        usage=Usage(
            prompt_tokens=500,
            completion_tokens=50,
            cached_tokens=100,
            provider_cost_usd=None,
        ),
        model=spec,
    )

    report = ledger.daily_report(DAY)
    assert report["day"] == DAY.isoformat()
    assert report["limit_usd"] == DAILY_LIMIT_USD
    assert report["mode"] == "normal"
    assert report["budget_refusals"] == 0
    assert report["calls"] == {
        "total": 2,
        "by_role": {"digestor": 1, "sentiment": 1},
        "by_provider": {"openrouter": 2},
        "by_status": {"reconciled": 2},
    }
    assert report["prompt_tokens"] == 1500
    assert report["cached_tokens"] == 500
    assert report["cache_hit_rate"] == Decimal(500) / Decimal(1500)
    assert report["savings_usd"] == (
        Decimal(400) * (Decimal("1") - Decimal("0.1"))
        + Decimal(100) * (Decimal("1") - Decimal("0.1"))
    ) / Decimal("1000000")
    assert report["reconciled_cost_usd"] == (
        Decimal("0.00134") + Decimal("0.00091")
    )
    assert report["remaining_usd"] == (
        DAILY_LIMIT_USD - report["spent_usd"]
    )


def test_service_result_reports_cache_hit_rate_and_savings(tmp_path):
    primary = _spec(
        "test/service-cache",
        price_in="1",
        price_out="10",
        cache_read="0.1",
        cache_write="2",
    )
    route = _route("digestor", primary=primary)
    openrouter = FakeOpenRouter(
        lambda req, aliases: _response(
            primary,
            _valid_output("digestor"),
            usage=Usage(
                prompt_tokens=1000,
                completion_tokens=50,
                cached_tokens=400,
                cache_write_tokens=100,
                provider_cost_usd=None,
            ),
        )
    )
    service = LLMService(
        router=_router(route),
        ledger=_ledger(tmp_path),
        openrouter_client=openrouter,
        clock=Clock(),
    )
    result = service.call("digestor", _rendered("digestor"))
    assert result.ok is True
    assert result.source == "llm"
    assert result.mode is DegradationMode.NORMAL
    assert result.degraded is False
    assert result.escalated is False
    assert result.fallback_events == ()
    assert result.reason is None
    assert result.cost_usd == Decimal("0.00134")
    assert result.cache_hit_rate == Decimal("0.4")
    assert result.savings_usd == Decimal("0.00036")


def test_double_release_and_double_reconcile_rejected(tmp_path):
    ledger = _ledger(tmp_path)
    spec = _spec("test/double", price_in="0", price_out="0")
    usage = Usage(prompt_tokens=1, completion_tokens=1, provider_cost_usd=ZERO)

    released = ledger.reserve(
        call_id="double-release",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.10"),
    )
    ledger.release(released, reason="first")
    with pytest.raises(ValueError, match="double release/reconcile"):
        ledger.release(released, reason="second")

    reconciled = ledger.reserve(
        call_id="double-reconcile",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.10"),
    )
    ledger.reconcile(reconciled, usage=usage, model=spec)
    with pytest.raises(ValueError, match="double reconcile/release"):
        ledger.reconcile(reconciled, usage=usage, model=spec)
    with pytest.raises(ValueError, match="double release/reconcile"):
        ledger.release(reconciled, reason="late")

    totals = ledger.day_totals(DAY)
    assert totals.spent_usd == ZERO
    assert totals.reserved_usd == ZERO
    assert totals.remaining_usd == DAILY_LIMIT_USD


def test_provider_402_releases_and_stops_chain(tmp_path):
    primary = _spec("test/primary-402")
    fallback = _spec("test/fallback-402")
    route = _route("digestor", primary=primary, fallbacks=(fallback,))
    router = _router(route)

    def handler(req, aliases):
        assert req.model_id == primary.model_id
        raise BudgetExceededError("OpenRouter budget exceeded (HTTP 402)")

    openrouter = FakeOpenRouter(handler)
    ledger = _ledger(tmp_path)
    service = LLMService(
        router=router,
        ledger=ledger,
        openrouter_client=openrouter,
        clock=Clock(),
    )
    deterministic = {"briefs": [], "provider_402": True}
    result = service.call(
        "digestor",
        _rendered("digestor"),
        deterministic_fallback=lambda: deterministic,
    )
    assert result.ok is True
    assert result.source == "deterministic"
    assert result.mode is DegradationMode.DETERMINISTIC
    assert result.data == deterministic
    assert openrouter.models == [primary.model_id]
    assert result.fallback_events[0]["reason"] == "provider_402"
    assert ledger.day_totals(DAY).reserved_usd == ZERO
    assert ledger.daily_report(DAY)["budget_refusals"] == 1


def test_repair_budget_refusal_degrades_without_model_switch(tmp_path):
    primary = _spec(
        "test/big-budget",
        price_in="0",
        price_out="1000",
        cache_read="0",
        cache_write="0",
    )
    fallback = _spec("test/small-fallback", price_in="0", price_out="0")
    route = _route(
        "digestor",
        primary=primary,
        fallbacks=(fallback,),
        max_output_tokens=400,
    )
    router = _router(route)
    # SPEC-W7-07i: pin the small test ceiling explicitly so the repair-refusal
    # path (first call leaves too little for the repair) is still exercised
    # under the new $2.00 default and 2.50 reservation multiplier.
    ledger = _ledger(tmp_path, limit=Decimal("1.20"))
    fallback_calls: list[Any] = []

    def handler(req, aliases):
        if req.model_id == fallback.model_id:
            fallback_calls.append(req)
            return _response(fallback, _valid_output("digestor"))
        return _response(
            primary,
            "{}",
            usage=Usage(
                prompt_tokens=1,
                completion_tokens=1,
                provider_cost_usd=Decimal("0.44"),
            ),
        )

    openrouter = FakeOpenRouter(handler)
    service = LLMService(
        router=router,
        ledger=ledger,
        openrouter_client=openrouter,
        clock=Clock(),
    )
    deterministic = {"briefs": [], "repair_budget": True}
    result = service.call(
        "digestor",
        _rendered("digestor"),
        deterministic_fallback=lambda: deterministic,
    )
    assert result.ok is True
    assert result.source == "deterministic"
    assert result.data == deterministic
    assert fallback_calls == []
    assert openrouter.models == [primary.model_id]
    assert ledger.day_totals(DAY).reserved_usd == ZERO
    assert ledger.day_totals(DAY).spent_usd == Decimal("0.44")
    assert ledger.daily_report(DAY)["budget_refusals"] == 1


def test_estimate_max_cost_formula_and_antigravity_zero(tmp_path):
    spec = _spec("test/estimate", price_in="2", price_out="10")
    messages = (
        {"role": "system", "content": "stable"},
        {"role": "user", "content": "volatile"},
    )
    canonical = json.dumps(list(messages), sort_keys=True, ensure_ascii=False)
    estimated_prompt = math.ceil(len(canonical.encode("utf-8")) / 2) + 128
    expected = (
        (
            Decimal(estimated_prompt) * Decimal("2")
            + Decimal(256) * Decimal("10")
        )
        / Decimal("1000000")
    ) * RESERVATION_SAFETY_MULTIPLIER
    assert estimate_max_cost_usd(messages, 256, spec) == expected

    antigravity = _spec(
        "agy/test",
        provider="antigravity",
        tier="B",
        price_in="0",
        price_out="0",
        cache_read="0",
        cache_write="0",
    )
    assert estimate_max_cost_usd(messages, 256, antigravity) == ZERO
    with pytest.raises(ValueError):
        estimate_max_cost_usd(messages, 0, spec)
    with pytest.raises(ValueError):
        estimate_max_cost_usd(messages, True, spec)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        estimate_max_cost_usd(messages, 1.5, spec)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        estimate_max_cost_usd("not-a-sequence", 256, spec)  # type: ignore[arg-type]

    ledger = _ledger(tmp_path)
    with pytest.raises(ValueError, match="daily_limit_usd"):
        BudgetLedger(tmp_path / "bad-limit.db", daily_limit_usd=Decimal("50.000001"))
    with pytest.raises(ValueError, match="daily_limit_usd"):
        BudgetLedger(tmp_path / "float-limit.db", daily_limit_usd=0.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="durable file path"):
        BudgetLedger(":memory:")
    with pytest.raises(ValueError, match="durable file path"):
        BudgetLedger("   ")
    with pytest.raises(ValueError, match="durable file path"):
        BudgetLedger(Path(""))
    assert ledger.get_mode(DAY) is DegradationMode.NORMAL

    service_route = _route("digestor", primary=spec)
    service = LLMService(
        router=_router(service_route),
        ledger=_ledger(tmp_path, name="estimate-service.db"),
        clock=Clock(),
    )
    with pytest.raises(ValueError, match="RenderedPrompt"):
        service._estimate(spec, "not-rendered", service_route)  # type: ignore[arg-type]


def test_w7_07i_reservation_safety_multiplier():
    assert RESERVATION_SAFETY_MULTIPLIER == Decimal("2.50")


# ---------------------------------------------------------------------------
# Reviewer regressions: SQLite boundary hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_limit", ["100", "0", "-1"])
def test_tampered_budget_day_limit_fails_closed(tmp_path, bad_limit):
    path = tmp_path / "tampered-limit.db"
    ledger = BudgetLedger(path, clock=Clock())
    ledger.reserve(
        call_id="limit-seed",
        role="digestor",
        model_id="test/model",
        max_cost_usd=Decimal("0.01"),
    )
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE budget_days SET limit_usd=? WHERE day=?",
            (bad_limit, DAY.isoformat()),
        )

    reopened = BudgetLedger(path, clock=Clock())
    operations = (
        lambda: reopened.day_totals(DAY),
        lambda: reopened.daily_report(DAY),
        lambda: reopened.reserve(
            call_id=f"limit-{bad_limit}",
            role="digestor",
            model_id="test/model",
            max_cost_usd=Decimal("0.01"),
        ),
    )
    for operation in operations:
        with pytest.raises(LedgerCorruptError, match="budget_days.limit_usd"):
            operation()


def test_tampered_totals_state_and_call_status_fail_closed(tmp_path):
    def seed(name: str) -> Path:
        path = tmp_path / name
        ledger = BudgetLedger(path, clock=Clock())
        ledger.reserve(
            call_id=f"{name}-seed",
            role="digestor",
            model_id="test/model",
            max_cost_usd=Decimal("0.01"),
        )
        ledger.record_budget_refusal(DAY, role="digestor", reason="seed")
        return path

    spent_path = seed("spent.db")
    with sqlite3.connect(spent_path) as conn:
        conn.execute(
            "UPDATE budget_days SET spent_usd='-1' WHERE day=?",
            (DAY.isoformat(),),
        )
    with pytest.raises(LedgerCorruptError, match="budget_days.spent_usd"):
        BudgetLedger(spent_path, clock=Clock()).day_totals(DAY)

    reserved_path = seed("reserved.db")
    with sqlite3.connect(reserved_path) as conn:
        conn.execute(
            "UPDATE budget_days SET reserved_usd='not-a-decimal' WHERE day=?",
            (DAY.isoformat(),),
        )
    with pytest.raises(LedgerCorruptError, match="budget_days.reserved_usd"):
        BudgetLedger(reserved_path, clock=Clock()).day_totals(DAY)

    mode_path = seed("mode.db")
    with sqlite3.connect(mode_path) as conn:
        conn.execute(
            "UPDATE day_state SET mode='bogus' WHERE day=?",
            (DAY.isoformat(),),
        )
    with pytest.raises(LedgerCorruptError, match="day_state.mode"):
        BudgetLedger(mode_path, clock=Clock()).get_mode(DAY)

    refusals_path = seed("refusals.db")
    with sqlite3.connect(refusals_path) as conn:
        conn.execute(
            "UPDATE day_state SET budget_refusals=-1 WHERE day=?",
            (DAY.isoformat(),),
        )
    with pytest.raises(LedgerCorruptError, match="day_state.budget_refusals"):
        BudgetLedger(refusals_path, clock=Clock()).daily_report(DAY)
    with pytest.raises(LedgerCorruptError, match="day_state.budget_refusals"):
        BudgetLedger(refusals_path, clock=Clock()).get_mode(DAY)

    status_path = seed("status.db")
    with sqlite3.connect(status_path) as conn:
        conn.execute("UPDATE calls SET status='bogus'")
    with pytest.raises(LedgerCorruptError, match="calls.status"):
        BudgetLedger(status_path, clock=Clock()).daily_report(DAY)


def test_stricter_configured_limit_refuses_overspend_but_audits_history(
    tmp_path, caplog
):
    caplog.set_level(logging.WARNING)
    path = tmp_path / "stricter.db"
    spec = _spec("test/stricter", price_in="0", price_out="0")
    standard = BudgetLedger(path, daily_limit_usd=Decimal("0.50"), clock=Clock())
    seed = standard.reserve(
        call_id="stricter-seed",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.10"),
    )

    strict = BudgetLedger(path, daily_limit_usd=Decimal("0.05"), clock=Clock())
    with pytest.raises(BudgetExceededError, match="insufficient OpenRouter budget"):
        strict.reserve(
            call_id="stricter-too-big",
            role="digestor",
            model_id=spec.model_id,
            max_cost_usd=Decimal("0.30"),
        )

    totals = strict.day_totals(DAY)
    assert totals.limit_usd == Decimal("0.50")
    assert totals.reserved_usd == Decimal("0.10")
    assert strict.daily_report(DAY)["limit_usd"] == Decimal("0.50")

    with pytest.raises(BudgetExceededError, match="limit_usd=0.05"):
        strict.reserve(
            call_id="stricter-over-effective",
            role="digestor",
            model_id=spec.model_id,
            max_cost_usd=Decimal("0.05"),
        )

    # Reconcile also honors the stricter effective ceiling, not just the
    # historical row limit.
    reconciled = strict.reconcile(
        seed,
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=1,
            provider_cost_usd=Decimal("0.06"),
        ),
        model=spec,
    )
    assert reconciled.overrun is True
    assert strict.get_mode(DAY) is DegradationMode.HALT_INTEL
    after = strict.day_totals(DAY)
    assert after.limit_usd == Decimal("0.50")
    assert after.spent_usd == Decimal("0.06")
    assert after.remaining_usd == Decimal("0")
    assert "remaining_usd=0" in caplog.text


@pytest.mark.parametrize("table", ["budget_days", "calls", "day_state", "schema_meta"])
def test_dropped_ledger_table_fails_closed(tmp_path, table):
    path = tmp_path / f"missing-{table}.db"
    ledger = BudgetLedger(path, clock=Clock())
    ledger.reserve(
        call_id="drop-seed",
        role="digestor",
        model_id="test/model",
        max_cost_usd=Decimal("0.45"),
    )
    assert ledger.day_totals(DAY).reserved_usd == Decimal("0.45")

    with sqlite3.connect(path) as conn:
        conn.execute(f"DROP TABLE {table}")

    with pytest.raises(LedgerCorruptError, match="missing required table"):
        BudgetLedger(path, clock=Clock())


def test_dropped_ledger_column_fails_closed(tmp_path):
    path = tmp_path / "missing-column.db"
    BudgetLedger(path, clock=Clock()).reserve(
        call_id="column-seed",
        role="digestor",
        model_id="test/model",
        max_cost_usd=Decimal("0.10"),
    )
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE budget_days DROP COLUMN updated_at")

    with pytest.raises(LedgerCorruptError, match="unexpected columns"):
        BudgetLedger(path, clock=Clock())


@pytest.mark.parametrize("exc_type", [KeyboardInterrupt, SystemExit])
def test_dispatch_base_exception_releases_reservation_and_reraises(
    tmp_path, exc_type
):
    primary = _spec("test/interrupt")
    route = _route("digestor", primary=primary)

    def handler(req, aliases):
        raise exc_type("stop")

    ledger = _ledger(tmp_path)
    service = LLMService(
        router=_router(route),
        ledger=ledger,
        openrouter_client=FakeOpenRouter(handler),
        clock=Clock(),
    )
    with pytest.raises(exc_type):
        service.call("digestor", _rendered("digestor"))

    assert ledger.day_totals(DAY).reserved_usd == ZERO
    assert ledger.daily_report(DAY)["calls"]["by_status"] == {"released": 1}
    with sqlite3.connect(ledger.path) as conn:
        reason = conn.execute("SELECT reason FROM calls").fetchone()[0]
    assert reason == f"interrupted:{exc_type.__name__}"


def test_repair_base_exception_releases_repair_reservation(tmp_path):
    primary = _spec("test/repair-interrupt")
    route = _route("digestor", primary=primary)
    calls = {"count": 0}

    def handler(req, aliases):
        calls["count"] += 1
        if calls["count"] == 1:
            return _response(primary, "{}")
        raise KeyboardInterrupt("stop repair")

    ledger = _ledger(tmp_path)
    service = LLMService(
        router=_router(route),
        ledger=ledger,
        openrouter_client=FakeOpenRouter(handler),
        clock=Clock(),
    )
    with pytest.raises(KeyboardInterrupt):
        service.call("digestor", _rendered("digestor"))

    assert calls["count"] == 2
    totals = ledger.day_totals(DAY)
    assert totals.reserved_usd == ZERO
    assert totals.spent_usd == Decimal("0.0001")
    with sqlite3.connect(ledger.path) as conn:
        rows = conn.execute(
            "SELECT status, reason FROM calls ORDER BY created_at"
        ).fetchall()
    assert [row[0] for row in rows] == ["reconciled", "released"]
    assert rows[1][1] == "interrupted:KeyboardInterrupt"


def test_invalid_clock_and_daily_call_cap_rejected(tmp_path):
    with pytest.raises(ValueError, match="timezone-aware"):
        BudgetLedger(
            tmp_path / "naive.db",
            clock=lambda: datetime(2026, 12, 5, 12, 0),
        )

    ledger = _ledger(tmp_path, name="caps.db")
    for bad_cap in (-1, 0, 1.5, True):
        with pytest.raises(ValueError, match="daily_call_cap"):
            ledger.reserve(
                call_id=f"bad-cap-{bad_cap!r}",
                role="curator",
                model_id="agy/x",
                max_cost_usd=ZERO,
                provider="antigravity",
                daily_call_cap=bad_cap,
            )


# ---------------------------------------------------------------------------
# Alt-review regressions: exact arithmetic, accounting audit, schema loss,
# fresh UTC days, per-attempt retries, and AGY same-model repair.
# ---------------------------------------------------------------------------


def test_exact_decimal_arithmetic_refuses_tiny_reserve_and_preserves_digits(
    tmp_path,
):
    spec = _spec("test/exact", price_in="0", price_out="0")
    ledger = _ledger(tmp_path, name="exact-tiny.db")
    ledger.reserve(
        call_id="exact-full",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("2.00"),
    )
    with pytest.raises(BudgetExceededError):
        ledger.reserve(
            call_id="exact-tiny",
            role="digestor",
            model_id=spec.model_id,
            max_cost_usd=Decimal("1e-40"),
        )
    with pytest.raises(ValueError, match="exponent"):
        ledger.reserve(
            call_id="exact-extreme",
            role="digestor",
            model_id=spec.model_id,
            max_cost_usd=Decimal("1e-101"),
        )

    exact = _ledger(tmp_path, name="exact-30.db")
    cost = Decimal("0.512345678901234567890123456789")
    reservation = exact.reserve(
        call_id="exact-30",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.01"),
    )
    reconciled = exact.reconcile(
        reservation,
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=1,
            provider_cost_usd=cost,
        ),
        model=spec,
    )
    assert reconciled.cost_usd == cost
    assert exact.day_totals(DAY).spent_usd == cost
    assert exact.daily_report(DAY)["reconciled_cost_usd"] == cost
    with sqlite3.connect(exact.path) as conn:
        stored = conn.execute(
            "SELECT spent_usd FROM budget_days WHERE day=?",
            (DAY.isoformat(),),
        ).fetchone()[0]
    assert stored == "0.512345678901234567890123456789"

    summed = _ledger(tmp_path, name="exact-sum.db")
    first_cost = Decimal("0.123456789012345678901234567890")
    second_cost = Decimal("0.000000000000000000000000000001")
    first = summed.reserve(
        call_id="exact-sum-1",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.20"),
    )
    summed.reconcile(
        first,
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=1,
            provider_cost_usd=first_cost,
        ),
        model=spec,
    )
    second = summed.reserve(
        call_id="exact-sum-2",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.01"),
    )
    summed.reconcile(
        second,
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=1,
            provider_cost_usd=second_cost,
        ),
        model=spec,
    )
    assert summed.day_totals(DAY).spent_usd == (
        Decimal("0.123456789012345678901234567891")
    )
    with sqlite3.connect(summed.path) as conn:
        stored_sum = conn.execute(
            "SELECT spent_usd FROM budget_days WHERE day=?",
            (DAY.isoformat(),),
        ).fetchone()[0]
    assert stored_sum == "0.123456789012345678901234567891"


def test_accounting_audit_rejects_garbage_status_and_tampered_totals(tmp_path):
    agy_spec = _spec(
        "agy/test-audit",
        provider="antigravity",
        tier="B",
        price_in="0",
        price_out="0",
        cache_read="0",
        cache_write="0",
    )
    agy_path = tmp_path / "audit-agy.db"
    agy_ledger = BudgetLedger(agy_path, clock=Clock())
    agy_ledger.reserve(
        call_id="agy-audit",
        role="curator",
        model_id=agy_spec.model_id,
        max_cost_usd=ZERO,
        provider="antigravity",
        daily_call_cap=2,
    )
    with sqlite3.connect(agy_path) as conn:
        conn.execute("UPDATE calls SET status='garbage'")
    with pytest.raises(LedgerCorruptError, match="calls.status"):
        agy_ledger.reserve(
            call_id="after-garbage",
            role="digestor",
            model_id="test/model",
            max_cost_usd=Decimal("0.01"),
        )

    spec = _spec("test/audit-spent", price_in="0", price_out="0")
    spent_path = tmp_path / "audit-spent.db"
    spent_ledger = BudgetLedger(spent_path, clock=Clock())
    reservation = spent_ledger.reserve(
        call_id="spent-audit",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.50"),
    )
    spent_ledger.reconcile(
        reservation,
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=1,
            provider_cost_usd=Decimal("0.50"),
        ),
        model=spec,
    )
    with sqlite3.connect(spent_path) as conn:
        conn.execute("UPDATE budget_days SET spent_usd='0'")
    with pytest.raises(LedgerCorruptError, match="spent_usd"):
        spent_ledger.day_totals(DAY)
    with pytest.raises(LedgerCorruptError, match="spent_usd"):
        spent_ledger.reserve(
            call_id="after-spent-tamper",
            role="digestor",
            model_id=spec.model_id,
            max_cost_usd=Decimal("0.01"),
        )

    reserved_path = tmp_path / "audit-reserved.db"
    reserved_ledger = BudgetLedger(reserved_path, clock=Clock())
    reserved_ledger.reserve(
        call_id="reserved-audit",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.10"),
    )
    with sqlite3.connect(reserved_path) as conn:
        conn.execute("UPDATE budget_days SET reserved_usd='0'")
    with pytest.raises(LedgerCorruptError, match="reserved_usd"):
        reserved_ledger.reserve(
            call_id="after-reserved-tamper",
            role="digestor",
            model_id=spec.model_id,
            max_cost_usd=Decimal("0.01"),
        )


def test_emptied_database_and_runtime_schema_loss_fail_closed(tmp_path):
    path = tmp_path / "emptied.db"
    ledger = BudgetLedger(path, clock=Clock())
    ledger.reserve(
        call_id="emptied-seed",
        role="digestor",
        model_id="test/model",
        max_cost_usd=Decimal("0.45"),
    )
    with sqlite3.connect(path) as conn:
        for table in ("calls", "budget_days", "day_state", "schema_meta"):
            conn.execute(f"DROP TABLE {table}")
    with pytest.raises(LedgerCorruptError, match="emptied"):
        BudgetLedger(path, clock=Clock())

    calls_path = tmp_path / "runtime-calls.db"
    calls_ledger = BudgetLedger(calls_path, clock=Clock())
    calls_ledger.reserve(
        call_id="runtime-calls-seed",
        role="digestor",
        model_id="test/model",
        max_cost_usd=Decimal("0.10"),
    )
    with sqlite3.connect(calls_path) as conn:
        conn.execute("DROP TABLE calls")
    with pytest.raises(LedgerCorruptError, match="schema disappeared"):
        calls_ledger.day_totals(DAY)

    meta_path = tmp_path / "runtime-meta.db"
    meta_ledger = BudgetLedger(meta_path, clock=Clock())
    meta_ledger.reserve(
        call_id="runtime-meta-seed",
        role="digestor",
        model_id="test/model",
        max_cost_usd=Decimal("0.10"),
    )
    with sqlite3.connect(meta_path) as conn:
        conn.execute("DROP TABLE schema_meta")
    with pytest.raises(LedgerCorruptError, match="schema disappeared"):
        meta_ledger.day_totals(DAY)

    column_path = tmp_path / "runtime-column.db"
    column_ledger = BudgetLedger(column_path, clock=Clock())
    column_ledger.reserve(
        call_id="runtime-column-seed",
        role="digestor",
        model_id="test/model",
        max_cost_usd=Decimal("0.10"),
    )
    with sqlite3.connect(column_path) as conn:
        conn.execute("ALTER TABLE budget_days DROP COLUMN updated_at")
    with pytest.raises(LedgerCorruptError):
        column_ledger.reserve(
            call_id="runtime-column-next",
            role="digestor",
            model_id="test/model",
            max_cost_usd=Decimal("0.01"),
        )


def test_fresh_utc_day_checked_before_each_fallback_reservation(tmp_path):
    clock = Clock(datetime(2026, 12, 5, 23, 59, 59, tzinfo=UTC))
    ledger = _ledger(tmp_path, clock=clock)
    next_day = date(2026, 12, 6)
    for _ in range(3):
        ledger.record_budget_refusal(
            next_day,
            role="digestor",
            reason="pre-halt",
        )
    assert ledger.get_mode(next_day) is DegradationMode.HALT_INTEL

    primary = _spec("test/day-primary")
    fallback = _spec("test/day-fallback")
    route = _route("digestor", primary=primary, fallbacks=(fallback,))

    def handler(req, aliases):
        if req.model_id == primary.model_id:
            clock.now = datetime(2026, 12, 6, 0, 0, 1, tzinfo=UTC)
            raise ProviderError(
                "primary 503",
                status_code=503,
                retryable=True,
            )
        raise AssertionError(
            f"fallback must not be called after midnight HALT: {req.model_id}"
        )

    openrouter = FakeOpenRouter(handler)
    service = LLMService(
        router=_router(route),
        ledger=ledger,
        openrouter_client=openrouter,
        clock=clock,
    )
    deterministic = {"briefs": [], "fresh_day": True}
    result = service.call(
        "digestor",
        _rendered("digestor"),
        deterministic_fallback=lambda: deterministic,
    )
    assert result.ok is True
    assert result.source == "halt_intel"
    assert result.mode is DegradationMode.HALT_INTEL
    assert result.data == deterministic
    assert openrouter.models == [primary.model_id]
    assert ledger.day_totals(date(2026, 12, 5)).spent_usd == ZERO
    assert ledger.day_totals(date(2026, 12, 5)).reserved_usd == ZERO
    assert ledger.day_totals(next_day).reserved_usd == ZERO
    assert ledger.daily_report(next_day)["calls"]["total"] == 0


def test_atomic_reserve_day_derivation_refuses_midnight_halt(tmp_path):
    clock = Clock(datetime(2026, 12, 5, 23, 59, 59, tzinfo=UTC))
    next_day = date(2026, 12, 6)
    ticked = {"done": False}

    class MidnightRaceLedger(BudgetLedger):
        def __init__(self, *args, **kwargs):
            self.mode_reads = 0
            super().__init__(*args, **kwargs)

        def get_mode(self, day):
            mode = super().get_mode(day)
            self.mode_reads += 1
            if self.mode_reads == 2 and not ticked["done"]:
                ticked["done"] = True
                clock.now = datetime(2026, 12, 6, 0, 0, 1, tzinfo=UTC)
            return mode

    path = tmp_path / "midnight-race.db"
    ledger = MidnightRaceLedger(path, clock=clock)
    spec = _spec("test/midnight", price_in="0", price_out="0")

    # Dec 6 is both fully reserved and HALT_INTEL before the service call.
    ledger.reserve(
        call_id="dec6-full",
        role="digestor",
        model_id=spec.model_id,
        max_cost_usd=Decimal("0.50"),
        day=next_day,
    )
    for _ in range(HALT_REFUSAL_THRESHOLD):
        ledger.record_budget_refusal(
            next_day,
            role="digestor",
            reason="pre-halt",
        )
    assert ledger.get_mode(next_day) is DegradationMode.HALT_INTEL
    ledger.mode_reads = 0

    primary = _spec("test/midnight-primary")
    fallback = _spec("test/midnight-fallback")
    route = _route("digestor", primary=primary, fallbacks=(fallback,))
    openrouter = FakeOpenRouter(
        lambda req, aliases: (_ for _ in ()).throw(
            AssertionError(f"no outbound call allowed: {req.model_id}")
        )
    )
    service = LLMService(
        router=_router(route),
        ledger=ledger,
        openrouter_client=openrouter,
        clock=clock,
    )
    deterministic = {"briefs": [], "midnight_halt": True}
    result = service.call(
        "digestor",
        _rendered("digestor"),
        deterministic_fallback=lambda: deterministic,
    )

    assert result.ok is True
    assert result.source == "halt_intel"
    assert result.mode is DegradationMode.HALT_INTEL
    assert result.data == deterministic
    assert openrouter.calls == []
    assert ledger.daily_report(date(2026, 12, 5))["calls"]["total"] == 0
    assert ledger.day_totals(date(2026, 12, 5)).spent_usd == ZERO
    assert ledger.day_totals(date(2026, 12, 5)).reserved_usd == ZERO
    assert ledger.daily_report(next_day)["calls"]["total"] == 1
    assert ledger.day_totals(next_day).reserved_usd == Decimal("0.50")
    assert (
        ledger.daily_report(next_day)["budget_refusals"]
        == HALT_REFUSAL_THRESHOLD
    )


def test_openrouter_transport_retry_uses_two_separate_reservations(tmp_path):
    spec = _spec(
        "test/retry-reservations",
        price_in="1",
        price_out="10",
        cache_read="0",
    )
    route = _route("digestor", primary=spec)
    model_id = spec.model_id
    success_body = json.dumps(
        {
            "model": model_id,
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": _valid_output("digestor"),
                    },
                    "logprobs": None,
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "prompt_tokens_details": {
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                },
                "completion_tokens_details": {"reasoning_tokens": 0},
                "cost": 0.001,
            },
        }
    )
    headers_seen: list[dict] = []

    def transport(url, headers, body, timeout):
        headers_seen.append(dict(headers))
        if len(headers_seen) == 1:
            raise TimeoutError("simulated transport timeout")
        return 200, {}, success_body

    client = OpenRouterClient(
        api_key="sk-test",
        transport=transport,
        clock=lambda: 1000.0,
        sleeper=lambda _seconds: None,
    )
    service_sleeps: list[float] = []
    ledger = _ledger(tmp_path, name="retry-reservations.db")
    service = LLMService(
        router=_router(route),
        ledger=ledger,
        openrouter_client=client,
        clock=Clock(),
        sleeper=service_sleeps.append,
        monotonic=lambda: 0.0,
    )
    result = service.call("digestor", _rendered("digestor"))
    assert result.ok is True
    assert result.source == "llm"
    assert result.served_model == spec.model_id
    assert len(headers_seen) == 2
    assert all("Idempotency-Key" in headers for headers in headers_seen)
    assert headers_seen[0]["Idempotency-Key"] != headers_seen[1]["Idempotency-Key"]
    assert service_sleeps == [0.05]

    with sqlite3.connect(ledger.path) as conn:
        rows = conn.execute(
            "SELECT status, reason FROM calls"
        ).fetchall()
    assert sorted(row[0] for row in rows) == ["reconciled", "released"]
    released_reason = next(
        row[1] for row in rows if row[0] == "released"
    )
    assert released_reason.startswith("ProviderError:status=None")
    assert ledger.get_mode(DAY) is DegradationMode.NORMAL
    assert ledger.day_totals(DAY).reserved_usd == ZERO
    assert ledger.day_totals(DAY).spent_usd == result.cost_usd


def test_agy_malformed_output_repairs_same_model_without_openrouter(tmp_path):
    router = Router()
    agy_spec = router.catalog["agy/gemini-4-carbon-high"]
    openrouter = FakeOpenRouter(
        lambda req, aliases: (_ for _ in ()).throw(
            AssertionError(f"OpenRouter must not be called: {req.model_id}")
        )
    )
    cli_calls: list[list[str]] = []
    malformed = json.dumps(
        {
            "result": "{not valid json",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
    )
    repaired = json.dumps(
        {
            "result": _valid_output("curator"),
            "usage": {"prompt_tokens": 12, "completion_tokens": 6},
        }
    )
    outputs = [malformed, repaired]

    def runner(cmd, **kwargs):
        cli_calls.append(list(cmd))
        return 0, outputs[len(cli_calls) - 1], ""

    ledger = _ledger(tmp_path, name="agy-repair.db")
    service = LLMService(
        router=router,
        ledger=ledger,
        openrouter_client=openrouter,
        agy_client=AgyClient(runner=runner, clock=Clock()),
        clock=Clock(),
    )
    result = service.call(
        "curator",
        _rendered("curator"),
        deterministic_fallback=lambda: {"selected": [], "agy_repair": True},
    )
    assert result.ok is True
    assert result.source == "llm"
    assert result.served_model == agy_spec.model_id
    assert result.provider == "antigravity"
    assert openrouter.calls == []
    assert len(cli_calls) == 2
    for cmd in cli_calls:
        assert cmd[cmd.index("--model") + 1] == "gemini-4-carbon-high"
    report = ledger.daily_report(DAY)
    assert report["calls"]["by_provider"] == {"antigravity": 2}
    assert report["calls"]["by_status"] == {"reconciled": 2}
    assert ledger.day_totals(DAY).spent_usd == ZERO


def test_agy_malformed_output_repair_failure_degrades_without_openrouter(
    tmp_path,
):
    router = Router()
    openrouter = FakeOpenRouter(
        lambda req, aliases: (_ for _ in ()).throw(
            AssertionError(f"OpenRouter must not be called: {req.model_id}")
        )
    )
    cli_calls: list[list[str]] = []

    def runner(cmd, **kwargs):
        cli_calls.append(list(cmd))
        return (
            0,
            json.dumps(
                {
                    "result": "{still not json",
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }
            ),
            "",
        )

    ledger = _ledger(tmp_path, name="agy-repair-fail.db")
    service = LLMService(
        router=router,
        ledger=ledger,
        openrouter_client=openrouter,
        agy_client=AgyClient(runner=runner, clock=Clock()),
        clock=Clock(),
    )
    deterministic = {"selected": [], "agy_repair_failed": True}
    result = service.call(
        "curator",
        _rendered("curator"),
        deterministic_fallback=lambda: deterministic,
    )
    assert result.ok is True
    assert result.source == "deterministic"
    assert result.mode is DegradationMode.DETERMINISTIC
    assert result.data == deterministic
    assert openrouter.calls == []
    assert len(cli_calls) == 2
    report = ledger.daily_report(DAY)
    assert report["calls"]["by_provider"] == {"antigravity": 2}
    assert report["calls"]["by_status"] == {"reconciled": 2}


def test_agy_utf8_skip_is_only_selected_top_level_result_string():
    request = ChatRequest(
        model_id="agy/gemini-4-carbon-high",
        messages=({"role": "user", "content": "hello"},),
        max_tokens=16,
        temperature=0.0,
        response_format={"type": "json_object"},
        json_schema={"type": "object"},
        logprobs=False,
        cache_control=(),
        idempotency_key="agy-utf8-selection-test",
    )

    def run(stdout: str):
        return AgyClient(
            runner=lambda *a, **k: (0, stdout, ""),
            clock=Clock(),
        ).chat(request)

    valid_result = json.dumps({"selected": []})

    with pytest.raises(AgyClientError) as nested:
        run(
            json.dumps(
                {
                    "result": valid_result,
                    "meta": {"content": "\ud800"},
                }
            )
        )
    assert nested.value.malformed_model_output is False

    with pytest.raises(AgyClientError) as unused:
        run(
            json.dumps(
                {
                    "result": valid_result,
                    "response": "\ud800",
                }
            )
        )
    assert unused.value.malformed_model_output is False

    with pytest.raises(AgyClientError) as non_string:
        run(
            json.dumps(
                {
                    "result": {"selected": ["\ud800"]},
                }
            )
        )
    assert non_string.value.malformed_model_output is False

    with pytest.raises(AgyClientError) as selected:
        run(
            json.dumps(
                {
                    "result": json.dumps({"selected": ["\ud800"]}),
                }
            )
        )
    assert selected.value.malformed_model_output is True
    assert selected.value.raw_content is not None


def test_agy_client_flags_only_inner_model_output_as_malformed():
    request = ChatRequest(
        model_id="agy/gemini-4-carbon-high",
        messages=({"role": "user", "content": "hello"},),
        max_tokens=16,
        temperature=0.0,
        response_format={"type": "json_object"},
        json_schema={"type": "object"},
        logprobs=False,
        cache_control=(),
        idempotency_key="agy-malformed-test",
    )

    def run(stdout: str, returncode: int = 0) -> AgyClientError:
        return AgyClient(
            runner=lambda *a, **k: (returncode, stdout, ""),
            clock=Clock(),
        ).chat(request)

    with pytest.raises(AgyClientError) as malformed:
        run(
            json.dumps(
                {
                    "result": "not json",
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2},
                }
            )
        )
    assert malformed.value.malformed_model_output is True
    assert malformed.value.raw_content == "not json"
    assert malformed.value.usage is not None
    assert malformed.value.usage.prompt_tokens == 3

    with pytest.raises(AgyClientError) as inner_surrogate:
        run('{"result": "{\\"a\\": \\"\\ud800\\"}"}')
    assert inner_surrogate.value.malformed_model_output is True

    with pytest.raises(AgyClientError) as nonzero:
        run("", returncode=1)
    assert nonzero.value.malformed_model_output is False

    with pytest.raises(AgyClientError) as outer:
        run("this is not an outer JSON envelope")
    assert outer.value.malformed_model_output is False

    with pytest.raises(AgyClientError) as error_envelope:
        run(json.dumps({"error": "quota exhausted"}))
    assert error_envelope.value.malformed_model_output is False


def test_agy_malformed_output_with_lone_surrogate_repairs_safely(tmp_path):
    import os

    router = Router()
    openrouter = FakeOpenRouter(
        lambda req, aliases: (_ for _ in ()).throw(
            AssertionError(f"OpenRouter must not be called: {req.model_id}")
        )
    )
    cli_calls: list[list[str]] = []
    malformed_surrogate = '{"result": "{\\"selected\\": [\\"\\ud800\\"]}"}'
    repaired = json.dumps(
        {
            "result": _valid_output("curator"),
            "usage": {"prompt_tokens": 12, "completion_tokens": 6},
        }
    )
    outputs = [malformed_surrogate, repaired]

    def runner(cmd, **kwargs):
        # Verify every CLI argument is valid for POSIX subprocess exec.
        for arg in cmd:
            os.fsencode(arg)
        cli_calls.append(list(cmd))
        return 0, outputs[len(cli_calls) - 1], ""

    ledger = _ledger(tmp_path, name="agy-surrogate-repair.db")
    service = LLMService(
        router=router,
        ledger=ledger,
        openrouter_client=openrouter,
        agy_client=AgyClient(runner=runner, clock=Clock()),
        clock=Clock(),
    )
    result = service.call(
        "curator",
        _rendered("curator"),
        deterministic_fallback=lambda: {"selected": [], "agy_repair": True},
    )
    assert result.ok is True
    assert result.source == "llm"
    assert result.provider == "antigravity"
    assert openrouter.calls == []
    assert len(cli_calls) == 2

