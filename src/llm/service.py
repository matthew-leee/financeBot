"""Cost-bounded hybrid System 2 LLM service (``SPEC-W4-02``).

Every provider/CLI call is preceded by a durable SQLite reservation and
immediately reconciled (or released) afterwards.  The service never makes a
call after ``HALT_INTEL``, never retries HTTP 402, never switches models on a
schema error (one same-model repair only), and degrades deterministically
instead of crashing into the trading loop.

``DegradationMode`` and the exact cost helpers live in
:mod:`src.llm.ledger`; the enum is re-exported here for callers that only
import the service.
"""

from __future__ import annotations

import inspect
import logging
import math
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from src.llm.agy_client import AgyClient
from src.llm.client import OpenRouterClient, compute_idempotency_key
from src.llm.ledger import (
    BudgetLedger,
    DegradationMode,
    HaltIntelError,
    Reservation,
    _exact_add,
    _exact_gt,
    _exact_sub,
    estimate_max_cost_usd,
)
from src.llm.models import (
    AgyClientError,
    BudgetExceededError,
    ChatRequest,
    ChatResponse,
    ModelSpec,
    OpenRouterError,
    Provider,
    ProviderError,
    RateLimitedError,
    RenderedPrompt,
    Role,
    RoleRoute,
    SchemaValidationError,
    Usage,
)
from src.llm.prompts import (
    build_repair_messages,
    cache_hit_rate,
    validate_json_output,
)
from src.llm.router import Router

logger = logging.getLogger(__name__)

_VALID_ROLES = (
    "digestor", "sentiment", "curator", "strategist",
    "pm_forecaster", "pm_rule_auditor",
)
_SOURCE_VALUES = ("llm", "cached_only", "deterministic", "halt_intel")
_FAILURE_BUDGET = "budget"
_FAILURE_PROVIDER = "provider"
_FAILURE_SCHEMA = "schema"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class ServiceResult:
    """Typed result of one ``LLMService.call``."""

    ok: bool
    role: Role
    data: dict | None
    served_model: str | None
    provider: Provider | None
    source: Literal["llm", "cached_only", "deterministic", "halt_intel"]
    mode: DegradationMode
    degraded: bool
    escalated: bool
    cost_usd: Decimal
    cache_hit_rate: Decimal
    savings_usd: Decimal
    template_id: str
    template_version: str
    schema_id: str
    schema_version: str
    prefix_hash: str
    prompt_hash: str
    fallback_events: tuple[dict, ...]
    reason: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool):
            raise ValueError("ok must be bool")
        if self.role not in _VALID_ROLES:
            raise ValueError(f"role must be one of {_VALID_ROLES}")
        if self.data is not None and not isinstance(self.data, dict):
            raise ValueError("data must be a dict or None")
        if self.source not in _SOURCE_VALUES:
            raise ValueError(f"source must be one of {_SOURCE_VALUES}")
        if not isinstance(self.mode, DegradationMode):
            raise ValueError("mode must be a DegradationMode")
        for name in ("degraded", "escalated"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be bool")
        for name in ("cost_usd", "cache_hit_rate", "savings_usd"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, Decimal):
                raise ValueError(f"{name} must be Decimal")
            if not value.is_finite() or value < 0:
                raise ValueError(f"{name} must be finite >= 0")
        if isinstance(self.fallback_events, list):
            object.__setattr__(self, "fallback_events", tuple(self.fallback_events))
        if not isinstance(self.fallback_events, tuple):
            raise ValueError("fallback_events must be a tuple")


@dataclass
class _TokenTotals:
    prompt_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: Decimal = field(default_factory=lambda: Decimal("0"))
    savings_usd: Decimal = field(default_factory=lambda: Decimal("0"))

    def add(self, usage: Usage, *, cost_usd: Decimal, savings_usd: Decimal) -> None:
        self.prompt_tokens += usage.prompt_tokens
        self.cached_tokens += usage.cached_tokens
        self.cache_write_tokens += usage.cache_write_tokens
        self.completion_tokens += usage.completion_tokens
        self.reasoning_tokens += usage.reasoning_tokens
        self.cost_usd = _exact_add(self.cost_usd, cost_usd)
        self.savings_usd = _exact_add(self.savings_usd, savings_usd)

    def hit_rate(self) -> Decimal:
        return cache_hit_rate(
            Usage(
                prompt_tokens=self.prompt_tokens,
                completion_tokens=self.completion_tokens,
                cached_tokens=self.cached_tokens,
                cache_write_tokens=self.cache_write_tokens,
                reasoning_tokens=self.reasoning_tokens,
            )
        )


@dataclass(frozen=True)
class _RepairOutcome:
    data: dict | None
    usage: Usage | None
    cost_usd: Decimal
    savings_usd: Decimal
    failure_kind: str | None
    reason: str | None
    exception: BaseException | None = None
    halt: bool = False
    day: date | None = None


class _HaltSignal(Exception):
    """A fresh UTC day is already HALT_INTEL; make zero further calls."""

    def __init__(self, day: date) -> None:
        super().__init__(f"HALT_INTEL on {day.isoformat()}")
        self.day = day


class _BudgetRefused(BudgetExceededError):
    """A reservation was refused by the ledger (not an HTTP 402)."""

    def __init__(self, message: str, day: date) -> None:
        super().__init__(message)
        self.day = day


class _ProviderBudgetExceeded(BudgetExceededError):
    """The provider returned HTTP 402 for a specific reservation day."""

    def __init__(self, message: str, day: date) -> None:
        super().__init__(message)
        self.day = day


class _MalformedAgyAttempt(Exception):
    """AGY returned a valid envelope but malformed inner model output."""

    def __init__(
        self,
        reservation: Reservation,
        error: AgyClientError,
    ) -> None:
        super().__init__(str(error))
        self.reservation = reservation
        self.error = error


def _require_callable(value: Any, field_name: str) -> None:
    if value is not None and not callable(value):
        raise ValueError(f"{field_name} must be callable or None")


def _as_utc(value: Any) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"clock must return a datetime (got {type(value).__name__})")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc)


class LLMService:
    """Role-separated hybrid router protected by a durable budget ledger."""

    def __init__(
        self,
        *,
        router: Router,
        ledger: BudgetLedger,
        openrouter_client: OpenRouterClient | None = None,
        agy_client: AgyClient | None = None,
        clock: Callable[[], datetime] | None = None,
        sleeper: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
        retry_window_seconds: float = 30.0,
    ) -> None:
        if router is None or not callable(getattr(router, "resolve_route", None)):
            raise ValueError("router must provide resolve_route")
        if ledger is None or not callable(getattr(ledger, "get_mode", None)):
            raise ValueError("ledger must provide get_mode")
        if clock is not None and not callable(clock):
            raise ValueError("clock must be callable")
        if sleeper is not None and not callable(sleeper):
            raise ValueError("sleeper must be callable")
        if monotonic is not None and not callable(monotonic):
            raise ValueError("monotonic must be callable")
        if isinstance(retry_window_seconds, bool) or not isinstance(
            retry_window_seconds, (int, float)
        ):
            raise ValueError("retry_window_seconds must be numeric")
        if retry_window_seconds < 0 or not math.isfinite(
            float(retry_window_seconds)
        ):
            raise ValueError("retry_window_seconds must be finite and >= 0")
        self._router = router
        self._ledger = ledger
        self._openrouter = openrouter_client
        self._agy = agy_client
        self._clock = clock or _utc_now
        self._sleeper = sleeper or time.sleep
        self._monotonic = monotonic or time.monotonic
        self._retry_window_seconds = float(retry_window_seconds)

    # -- public API --------------------------------------------------------
    def call(
        self,
        role: Role,
        rendered_prompt: RenderedPrompt,
        *,
        reason: str | None = None,
        deterministic_fallback: Callable[[], dict] | None = None,
        cached_fallback: Callable[[], dict] | None = None,
        require_tier_b: bool = False,
    ) -> ServiceResult:
        if not isinstance(rendered_prompt, RenderedPrompt):
            raise ValueError("rendered_prompt must be a RenderedPrompt")
        if rendered_prompt.role != role:
            raise ValueError(
                f"rendered_prompt.role {rendered_prompt.role!r} does not match "
                f"role {role!r}"
            )
        _require_callable(deterministic_fallback, "deterministic_fallback")
        _require_callable(cached_fallback, "cached_fallback")
        if not isinstance(require_tier_b, bool):
            raise ValueError("require_tier_b must be bool")
        if reason is not None and not isinstance(reason, str):
            raise ValueError("reason must be a string or None")

        resolved = self._router.resolve_route(role, reason=reason)
        route = resolved.route
        current_day = self._ledger.current_day()
        events: list[dict] = []
        totals = _TokenTotals()

        if self._ledger.get_mode(current_day) is DegradationMode.HALT_INTEL:
            logger.error(
                "[service] HALT_INTEL active role=%s day=%s; zero provider/CLI "
                "calls attempted",
                role,
                current_day.isoformat(),
            )
            return self._halt_terminal(
                role=role,
                rendered=rendered_prompt,
                cached_fallback=cached_fallback,
                deterministic_fallback=deterministic_fallback,
                totals=totals,
                events=events,
                reason="halt_intel",
            )

        chain = [route.primary, *route.fallbacks]
        if require_tier_b:
            filtered: list[ModelSpec] = []
            for index, spec in enumerate(chain):
                if spec.tier == "B":
                    filtered.append(spec)
                    continue
                next_allowed = next(
                    (item for item in chain[index + 1 :] if item.tier == "B"),
                    None,
                )
                self._add_event(
                    role=role,
                    events=events,
                    route_tier=route.tier,
                    from_spec=spec,
                    to_spec=next_allowed,
                    from_estimate=self._estimate(spec, rendered_prompt, route),
                    to_estimate=(
                        self._estimate(next_allowed, rendered_prompt, route)
                        if next_allowed is not None
                        else None
                    ),
                    reason="require_tier_b_rejected_tier_a",
                )
            chain = filtered
            if not chain:
                return self._non_provider_terminal(
                    role=role,
                    rendered=rendered_prompt,
                    cached_fallback=cached_fallback,
                    deterministic_fallback=deterministic_fallback,
                    totals=totals,
                    events=events,
                    reason="no_tier_b_candidate",
                )

        primary_estimate = self._estimate(route.primary, rendered_prompt, route)
        failed_openrouter_max_cost: Decimal | None = None
        last_failure_kind: str | None = None
        last_provider_exc: ProviderError | None = None
        budget_stop = False
        budget_refused_any = False
        budget_reason: str | None = None
        budget_day: date | None = None
        schema_failure = False
        nonretryable_stop = False
        last_transition_reason: str | None = None

        for index, candidate in enumerate(chain):
            next_spec = chain[index + 1] if index + 1 < len(chain) else None
            candidate_estimate = self._estimate(candidate, rendered_prompt, route)

            # After a budget refusal, never try an equal-or-pricier
            # OpenRouter fallback: only strictly cheaper candidates can fit.
            if (
                candidate.provider == "openrouter"
                and failed_openrouter_max_cost is not None
                and candidate_estimate >= failed_openrouter_max_cost
            ):
                transition_reason = "budget_refused_not_cheaper"
                self._add_event(
                    role=role,
                    events=events,
                    route_tier=route.tier,
                    from_spec=candidate,
                    to_spec=next_spec,
                    from_estimate=candidate_estimate,
                    to_estimate=(
                        self._estimate(next_spec, rendered_prompt, route)
                        if next_spec is not None
                        else None
                    ),
                    reason=transition_reason,
                )
                logger.warning(
                    "[budget] downgrade role=%s model=%s remaining_usd=%s "
                    "reason=%s",
                    role,
                    candidate.model_id,
                    self._remaining(self._ledger.current_day()),
                    transition_reason,
                )
                continue

            if candidate.provider == "antigravity" and self._agy is None:
                last_failure_kind = _FAILURE_PROVIDER
                last_provider_exc = ProviderError(
                    "antigravity client is not configured", retryable=True
                )
                transition_reason = "agy_client_missing"
                last_transition_reason = transition_reason
                self._add_event(
                    role=role,
                    events=events,
                    route_tier=route.tier,
                    from_spec=candidate,
                    to_spec=next_spec,
                    from_estimate=candidate_estimate,
                    to_estimate=(
                        self._estimate(next_spec, rendered_prompt, route)
                        if next_spec is not None
                        else None
                    ),
                    reason=transition_reason,
                )
                continue
            if candidate.provider == "openrouter" and self._openrouter is None:
                last_failure_kind = _FAILURE_PROVIDER
                last_provider_exc = ProviderError(
                    "OpenRouter client is not configured", retryable=True
                )
                transition_reason = "openrouter_client_missing"
                last_transition_reason = transition_reason
                self._add_event(
                    role=role,
                    events=events,
                    route_tier=route.tier,
                    from_spec=candidate,
                    to_spec=next_spec,
                    from_estimate=candidate_estimate,
                    to_estimate=(
                        self._estimate(next_spec, rendered_prompt, route)
                        if next_spec is not None
                        else None
                    ),
                    reason=transition_reason,
                )
                continue

            try:
                reservation, response = self._dispatch_with_retries(
                    role=role,
                    candidate=candidate,
                    route=route,
                    rendered=rendered_prompt,
                )
            except _HaltSignal:
                return self._halt_terminal(
                    role=role,
                    rendered=rendered_prompt,
                    cached_fallback=cached_fallback,
                    deterministic_fallback=deterministic_fallback,
                    totals=totals,
                    events=events,
                    reason="halt_intel",
                )
            except _BudgetRefused as exc:
                budget_refused_any = True
                budget_day = exc.day
                last_failure_kind = _FAILURE_BUDGET
                budget_reason = str(exc) or "budget_refused"
                transition_reason = budget_reason
                last_transition_reason = transition_reason
                if candidate.provider == "openrouter":
                    failed_openrouter_max_cost = candidate_estimate
                self._add_event(
                    role=role,
                    events=events,
                    route_tier=route.tier,
                    from_spec=candidate,
                    to_spec=next_spec,
                    from_estimate=candidate_estimate,
                    to_estimate=(
                        self._estimate(next_spec, rendered_prompt, route)
                        if next_spec is not None
                        else None
                    ),
                    reason=transition_reason,
                )
                logger.warning(
                    "[budget] downgrade role=%s model=%s remaining_usd=%s "
                    "reason=%s",
                    role,
                    candidate.model_id,
                    self._remaining(exc.day),
                    transition_reason,
                )
                continue
            except _MalformedAgyAttempt as malformed:
                malformed_usage = malformed.error.usage or Usage(
                    prompt_tokens=0,
                    completion_tokens=0,
                    provider_cost_usd=Decimal("0"),
                )
                reconciled = self._ledger.reconcile(
                    malformed.reservation,
                    usage=malformed_usage,
                    model=candidate,
                )
                totals.add(
                    malformed_usage,
                    cost_usd=reconciled.cost_usd,
                    savings_usd=reconciled.savings_usd,
                )
                logger.warning(
                    "[service] AGY malformed model output role=%s model=%s; "
                    "attempting exactly one same-model AGY repair",
                    role,
                    candidate.model_id,
                )
                repair = self._repair_once(
                    role=role,
                    route=route,
                    rendered=rendered_prompt,
                    candidate=candidate,
                    invalid_output=malformed.error.raw_content,
                    error=SchemaValidationError(
                        "AGY result string was not valid JSON"
                    ),
                )
                if repair.usage is not None:
                    totals.add(
                        repair.usage,
                        cost_usd=repair.cost_usd,
                        savings_usd=repair.savings_usd,
                    )
                if repair.halt:
                    return self._halt_terminal(
                        role=role,
                        rendered=rendered_prompt,
                        cached_fallback=cached_fallback,
                        deterministic_fallback=deterministic_fallback,
                        totals=totals,
                        events=events,
                        reason="halt_intel",
                    )
                if repair.data is not None:
                    return self._success_result(
                        role=role,
                        day=repair.day or self._ledger.current_day(),
                        rendered=rendered_prompt,
                        route=route,
                        candidate=candidate,
                        data=repair.data,
                        totals=totals,
                        events=events,
                        reason=last_transition_reason,
                        primary_estimate=primary_estimate,
                    )
                # Malformed AGY output never switches models: stop the chain
                # and degrade deterministically after the one repair.
                schema_failure = True
                last_failure_kind = _FAILURE_SCHEMA
                last_transition_reason = (
                    repair.reason or "agy_malformed_output_repair_failed"
                )
                break
            except BudgetExceededError as exc:
                budget_refused_any = True
                budget_stop = True
                budget_day = getattr(exc, "day", None) or self._ledger.current_day()
                last_failure_kind = _FAILURE_BUDGET
                budget_reason = str(exc) or "provider_402"
                transition_reason = "provider_402"
                last_transition_reason = transition_reason
                self._add_event(
                    role=role,
                    events=events,
                    route_tier=route.tier,
                    from_spec=candidate,
                    to_spec=next_spec,
                    from_estimate=candidate_estimate,
                    to_estimate=(
                        self._estimate(next_spec, rendered_prompt, route)
                        if next_spec is not None
                        else None
                    ),
                    reason=transition_reason,
                )
                logger.error(
                    "[service] provider HTTP 402 role=%s model=%s; budget "
                    "exhausted, not retrying",
                    role,
                    candidate.model_id,
                )
                break
            except (RateLimitedError, AgyClientError, ProviderError, OpenRouterError) as exc:
                retryable = bool(getattr(exc, "retryable", False))
                fallback_eligible = bool(
                    getattr(exc, "fallback_eligible", retryable)
                )
                status = getattr(exc, "status_code", None)
                last_failure_kind = _FAILURE_PROVIDER
                if isinstance(exc, ProviderError):
                    last_provider_exc = exc
                else:
                    last_provider_exc = ProviderError(
                        str(exc),
                        status_code=status,
                        retryable=retryable,
                        fallback_eligible=fallback_eligible,
                    )
                transition_reason = f"{type(exc).__name__}(status={status})"
                last_transition_reason = transition_reason
                self._add_event(
                    role=role,
                    events=events,
                    route_tier=route.tier,
                    from_spec=candidate,
                    to_spec=next_spec,
                    from_estimate=candidate_estimate,
                    to_estimate=(
                        self._estimate(next_spec, rendered_prompt, route)
                        if next_spec is not None
                        else None
                    ),
                    reason=transition_reason,
                )
                if not retryable and not fallback_eligible:
                    logger.error(
                        "[service] non-retryable provider error role=%s model=%s "
                        "status=%s; stopping fallback chain",
                        role,
                        candidate.model_id,
                        status,
                    )
                    nonretryable_stop = True
                    break
                continue
            except Exception as exc:  # defensive boundary: never leak untyped
                last_failure_kind = _FAILURE_PROVIDER
                last_provider_exc = ProviderError(
                    f"unexpected provider failure: {type(exc).__name__}",
                    retryable=False,
                )
                transition_reason = f"unexpected:{type(exc).__name__}"
                last_transition_reason = transition_reason
                self._add_event(
                    role=role,
                    events=events,
                    route_tier=route.tier,
                    from_spec=candidate,
                    to_spec=next_spec,
                    from_estimate=candidate_estimate,
                    to_estimate=None,
                    reason=transition_reason,
                )
                nonretryable_stop = True
                break

            # Tokens were spent: reconcile immediately, before validation.
            reconciled = self._ledger.reconcile(
                reservation,
                usage=response.usage,
                model=candidate,
            )
            totals.add(
                response.usage,
                cost_usd=reconciled.cost_usd,
                savings_usd=reconciled.savings_usd,
            )

            try:
                data = validate_json_output(
                    response.content, rendered_prompt.json_schema
                )
            except SchemaValidationError as schema_exc:
                logger.warning(
                    "[service] schema validation failed role=%s model=%s; "
                    "attempting exactly one same-model repair",
                    role,
                    candidate.model_id,
                )
                repair = self._repair_once(
                    role=role,
                    route=route,
                    rendered=rendered_prompt,
                    candidate=candidate,
                    invalid_output=response.content,
                    error=schema_exc,
                )
                if repair.usage is not None:
                    totals.add(
                        repair.usage,
                        cost_usd=repair.cost_usd,
                        savings_usd=repair.savings_usd,
                    )
                if repair.halt:
                    return self._halt_terminal(
                        role=role,
                        rendered=rendered_prompt,
                        cached_fallback=cached_fallback,
                        deterministic_fallback=deterministic_fallback,
                        totals=totals,
                        events=events,
                        reason="halt_intel",
                    )
                if repair.data is not None:
                    return self._success_result(
                        role=role,
                        day=repair.day or reservation.day,
                        rendered=rendered_prompt,
                        route=route,
                        candidate=candidate,
                        data=repair.data,
                        totals=totals,
                        events=events,
                        reason=last_transition_reason,
                        primary_estimate=primary_estimate,
                    )
                # A schema failure never switches models; any repair failure
                # stops the chain and degrades cleanly.
                last_failure_kind = repair.failure_kind or _FAILURE_SCHEMA
                if repair.failure_kind == _FAILURE_BUDGET:
                    budget_refused_any = True
                    budget_stop = True
                    budget_day = repair.day or budget_day
                    budget_reason = repair.reason or "repair_budget_refused"
                elif repair.failure_kind == _FAILURE_PROVIDER:
                    last_provider_exc = (
                        repair.exception
                        if isinstance(repair.exception, ProviderError)
                        else ProviderError(
                            repair.reason or "repair provider failure",
                            retryable=False,
                        )
                    )
                    nonretryable_stop = True
                else:
                    schema_failure = True
                last_transition_reason = repair.reason or last_transition_reason
                break

            return self._success_result(
                role=role,
                day=reservation.day,
                rendered=rendered_prompt,
                route=route,
                candidate=candidate,
                data=data,
                totals=totals,
                events=events,
                reason=last_transition_reason,
                primary_estimate=primary_estimate,
            )

        # -- chain exhausted -------------------------------------------------
        if budget_stop or (budget_refused_any and last_failure_kind == _FAILURE_BUDGET):
            return self._budget_terminal(
                role=role,
                rendered=rendered_prompt,
                day=budget_day or self._ledger.current_day(),
                cached_fallback=cached_fallback,
                deterministic_fallback=deterministic_fallback,
                totals=totals,
                events=events,
                reason=budget_reason or "budget_exhausted",
            )
        if last_failure_kind == _FAILURE_SCHEMA or schema_failure:
            return self._non_provider_terminal(
                role=role,
                rendered=rendered_prompt,
                cached_fallback=cached_fallback,
                deterministic_fallback=deterministic_fallback,
                totals=totals,
                events=events,
                reason=last_transition_reason or "schema_validation_failed",
            )
        if last_provider_exc is not None:
            if cached_fallback is not None or deterministic_fallback is not None:
                return self._provider_terminal(
                    role=role,
                    rendered=rendered_prompt,
                    cached_fallback=cached_fallback,
                    deterministic_fallback=deterministic_fallback,
                    totals=totals,
                    events=events,
                    reason=last_transition_reason or "provider_outage",
                )
            raise last_provider_exc
        if nonretryable_stop:
            raise ProviderError(
                last_transition_reason or "provider chain stopped",
                retryable=False,
            )
        # No runnable candidate (e.g. all candidates were filtered or no
        # client was configured) and no typed provider exception.
        return self._non_provider_terminal(
            role=role,
            rendered=rendered_prompt,
            cached_fallback=cached_fallback,
            deterministic_fallback=deterministic_fallback,
            totals=totals,
            events=events,
            reason=last_transition_reason or "no_runnable_candidate",
        )

    # -- dispatch ----------------------------------------------------------
    def _dispatch(
        self,
        candidate: ModelSpec,
        route: RoleRoute,
        rendered: RenderedPrompt,
        call_id: str,
        *,
        messages: Sequence[Mapping[str, Any]] | None = None,
    ) -> ChatResponse:
        effective_messages = (
            tuple(messages) if messages is not None else rendered.messages
        )
        reasoning_effort: str | None = None
        if (
            candidate.provider == "openrouter"
            and candidate.supports_reasoning_effort
            and route.reasoning_effort is not None
            and candidate.tier == route.tier
        ):
            reasoning_effort = route.reasoning_effort
        request = ChatRequest(
            model_id=candidate.model_id,
            messages=effective_messages,
            max_tokens=route.max_output_tokens,
            temperature=route.temperature,
            response_format=rendered.response_format,
            json_schema=rendered.json_schema,
            logprobs=route.require_logprobs,
            cache_control=rendered.cache_control,
            idempotency_key=compute_idempotency_key(
                rendered.role,
                {
                    "call_id": call_id,
                    "model_id": candidate.model_id,
                    "prompt_hash": rendered.prompt_hash,
                },
            ),
            reasoning_effort=reasoning_effort,
            timeout_seconds=90.0,
        )
        if candidate.provider == "antigravity":
            if self._agy is None:
                raise ProviderError(
                    "antigravity client is not configured", retryable=True
                )
            return self._agy.chat(
                request,
                cli_model_arg=candidate.cli_model_arg,
            )
        if self._openrouter is None:
            raise ProviderError(
                "OpenRouter client is not configured", retryable=True
            )
        if self._client_accepts_max_retries(self._openrouter):
            return self._openrouter.chat(
                request,
                allowed_model_aliases=candidate.canonical_aliases,
                max_retries=0,
            )
        return self._openrouter.chat(
            request,
            allowed_model_aliases=candidate.canonical_aliases,
        )

    # -- reservations + bounded transport retries --------------------------
    @staticmethod
    def _client_accepts_max_retries(client: Any) -> bool:
        try:
            parameters = inspect.signature(client.chat).parameters
        except (TypeError, ValueError):
            return False
        if "max_retries" in parameters:
            return True
        return any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )

    @staticmethod
    def _client_max_retries(client: Any) -> int:
        value = getattr(client, "max_retries", 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0
        return value

    def _retry_delay(
        self,
        exc: BaseException,
        attempt: int,
        deadline: float,
    ) -> float | None:
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            return None
        raw = getattr(exc, "retry_after_seconds", None)
        if raw is not None:
            if (
                isinstance(raw, bool)
                or not isinstance(raw, (int, float))
                or not math.isfinite(float(raw))
                or float(raw) < 0
            ):
                raw = None
        if raw is None:
            delay = min(0.5, 0.05 * (2**attempt))
        else:
            delay = float(raw)
        if delay > remaining:
            return None
        return delay

    def _dispatch_with_retries(
        self,
        *,
        role: Role,
        candidate: ModelSpec,
        route: RoleRoute,
        rendered: RenderedPrompt,
        messages: Sequence[Mapping[str, Any]] | None = None,
    ) -> tuple[Reservation, ChatResponse]:
        """Reserve once per outbound attempt; retry with a fresh reservation."""
        client = (
            self._agy
            if candidate.provider == "antigravity"
            else self._openrouter
        )
        retry_limit = (
            0
            if candidate.provider == "antigravity"
            else self._client_max_retries(client)
        )
        deadline = self._monotonic() + self._retry_window_seconds
        attempt = 0
        while True:
            check_day = self._ledger.current_day()
            if (
                self._ledger.get_mode(check_day)
                is DegradationMode.HALT_INTEL
            ):
                raise _HaltSignal(check_day)
            call_id = self._new_call_id(role)
            max_cost = (
                estimate_max_cost_usd(
                    messages,
                    route.max_output_tokens,
                    candidate,
                )
                if messages is not None
                else self._estimate(candidate, rendered, route)
            )
            try:
                reservation = self._ledger.reserve(
                    call_id=call_id,
                    role=role,
                    model_id=candidate.model_id,
                    max_cost_usd=max_cost,
                    provider=candidate.provider,
                    daily_call_cap=(
                        route.daily_call_cap
                        if candidate.provider == "antigravity"
                        else None
                    ),
                )
            except HaltIntelError as exc:
                raise _HaltSignal(
                    exc.day or self._ledger.current_day()
                ) from None
            except BudgetExceededError as exc:
                refusal_day = (
                    getattr(exc, "day", None)
                    or self._ledger.current_day()
                )
                raise _BudgetRefused(
                    str(exc) or "budget_refused",
                    refusal_day,
                ) from None

            try:
                response = self._dispatch(
                    candidate,
                    route,
                    rendered,
                    call_id,
                    messages=messages,
                )
            except BaseException as exc:
                if not isinstance(exc, Exception):
                    self._release_interrupted(reservation, exc)
                    raise
                if isinstance(exc, AgyClientError) and getattr(
                    exc, "malformed_model_output", False
                ):
                    # The AGY turn was consumed: reconcile before repair.
                    raise _MalformedAgyAttempt(reservation, exc) from None
                if isinstance(exc, BudgetExceededError):
                    self._ledger.release(reservation, reason="provider_402")
                    raise _ProviderBudgetExceeded(
                        str(exc) or "provider_402",
                        reservation.day,
                    ) from None
                if isinstance(
                    exc,
                    (RateLimitedError, AgyClientError, ProviderError, OpenRouterError),
                ):
                    retryable = bool(getattr(exc, "retryable", False))
                    status = getattr(exc, "status_code", None)
                    self._ledger.release(
                        reservation,
                        reason=f"{type(exc).__name__}:status={status}",
                    )
                    if retryable and attempt < retry_limit:
                        delay = self._retry_delay(exc, attempt, deadline)
                        if delay is not None:
                            next_day = self._ledger.current_day()
                            if (
                                self._ledger.get_mode(next_day)
                                is DegradationMode.HALT_INTEL
                            ):
                                raise _HaltSignal(next_day)
                            logger.warning(
                                "[service] retrying provider attempt role=%s "
                                "model=%s attempt=%s delay_s=%s",
                                role,
                                candidate.model_id,
                                attempt + 1,
                                delay,
                            )
                            self._sleeper(delay)
                            attempt += 1
                            continue
                    raise
                self._ledger.release(
                    reservation,
                    reason=f"unexpected:{type(exc).__name__}",
                )
                raise
            return reservation, response

    # -- repair ------------------------------------------------------------
    def _repair_once(
        self,
        *,
        role: Role,
        route: RoleRoute,
        rendered: RenderedPrompt,
        candidate: ModelSpec,
        invalid_output: str,
        error: SchemaValidationError,
    ) -> _RepairOutcome:
        safe_invalid_output = (
            invalid_output.encode("utf-8", errors="backslashreplace").decode("utf-8")
            if isinstance(invalid_output, str)
            else str(invalid_output)
        )
        messages = build_repair_messages(rendered, safe_invalid_output, error)
        try:
            reservation, response = self._dispatch_with_retries(
                role=role,
                candidate=candidate,
                route=route,
                rendered=rendered,
                messages=messages,
            )
        except _HaltSignal as exc:
            return _RepairOutcome(
                data=None,
                usage=None,
                cost_usd=Decimal("0"),
                savings_usd=Decimal("0"),
                failure_kind=_FAILURE_BUDGET,
                reason="halt_intel",
                halt=True,
                day=exc.day,
            )
        except _BudgetRefused as exc:
            reason = str(exc) or "repair_budget_refused"
            logger.warning(
                "[budget] repair refused role=%s model=%s reason=%s",
                role,
                candidate.model_id,
                reason,
            )
            return _RepairOutcome(
                data=None,
                usage=None,
                cost_usd=Decimal("0"),
                savings_usd=Decimal("0"),
                failure_kind=_FAILURE_BUDGET,
                reason=reason,
                day=exc.day,
            )
        except _MalformedAgyAttempt as malformed:
            usage = malformed.error.usage or Usage(
                prompt_tokens=0,
                completion_tokens=0,
                provider_cost_usd=Decimal("0"),
            )
            reconciled = self._ledger.reconcile(
                malformed.reservation,
                usage=usage,
                model=candidate,
            )
            return _RepairOutcome(
                data=None,
                usage=usage,
                cost_usd=reconciled.cost_usd,
                savings_usd=reconciled.savings_usd,
                failure_kind=_FAILURE_SCHEMA,
                reason="repair_output_malformed",
                day=malformed.reservation.day,
            )
        except BudgetExceededError as exc:
            reason = str(exc) or "provider_402"
            logger.error(
                "[service] repair HTTP 402 role=%s model=%s; not retrying",
                role,
                candidate.model_id,
            )
            return _RepairOutcome(
                data=None,
                usage=None,
                cost_usd=Decimal("0"),
                savings_usd=Decimal("0"),
                failure_kind=_FAILURE_BUDGET,
                reason=reason,
            )
        except (RateLimitedError, AgyClientError, ProviderError, OpenRouterError) as exc:
            retryable = bool(getattr(exc, "retryable", False))
            status = getattr(exc, "status_code", None)
            reason = f"repair_provider_error:{type(exc).__name__}(status={status})"
            logger.error(
                "[service] repair provider error role=%s model=%s reason=%s; "
                "no model switch on schema failure",
                role,
                candidate.model_id,
                reason,
            )
            return _RepairOutcome(
                data=None,
                usage=None,
                cost_usd=Decimal("0"),
                savings_usd=Decimal("0"),
                failure_kind=_FAILURE_PROVIDER,
                reason=reason,
                exception=(
                    exc
                    if isinstance(exc, ProviderError)
                    else ProviderError(
                        str(exc), status_code=status, retryable=retryable
                    )
                ),
            )
        except Exception as exc:
            return _RepairOutcome(
                data=None,
                usage=None,
                cost_usd=Decimal("0"),
                savings_usd=Decimal("0"),
                failure_kind=_FAILURE_PROVIDER,
                reason=f"repair_unexpected:{type(exc).__name__}",
                exception=ProviderError(
                    f"unexpected repair failure: {type(exc).__name__}",
                    retryable=False,
                ),
            )
        reconciled = self._ledger.reconcile(
            reservation,
            usage=response.usage,
            model=candidate,
        )
        try:
            data = validate_json_output(response.content, rendered.json_schema)
        except SchemaValidationError as repair_error:
            logger.error(
                "[service] same-model repair failed role=%s model=%s: %s",
                role,
                candidate.model_id,
                repair_error,
            )
            return _RepairOutcome(
                data=None,
                usage=response.usage,
                cost_usd=reconciled.cost_usd,
                savings_usd=reconciled.savings_usd,
                failure_kind=_FAILURE_SCHEMA,
                reason=f"repair_schema_invalid:{repair_error}",
                day=reservation.day,
            )
        return _RepairOutcome(
            data=data,
            usage=response.usage,
            cost_usd=reconciled.cost_usd,
            savings_usd=reconciled.savings_usd,
            failure_kind=None,
            reason=None,
            day=reservation.day,
        )

    # -- result builders ---------------------------------------------------
    def _success_result(
        self,
        *,
        role: Role,
        day: date,
        rendered: RenderedPrompt,
        route: RoleRoute,
        candidate: ModelSpec,
        data: dict,
        totals: _TokenTotals,
        events: list[dict],
        reason: str | None,
        primary_estimate: Decimal,
    ) -> ServiceResult:
        mode = self._ledger.get_mode(day)
        candidate_estimate = self._estimate(candidate, rendered, route)
        escalated = candidate_estimate > primary_estimate
        degraded = (
            candidate.model_id != route.primary.model_id
            or candidate.tier != route.primary.tier
            or mode is not DegradationMode.NORMAL
        )
        return ServiceResult(
            ok=True,
            role=role,
            data=data,
            served_model=candidate.model_id,
            provider=candidate.provider,
            source="llm",
            mode=mode,
            degraded=degraded,
            escalated=escalated,
            cost_usd=totals.cost_usd,
            cache_hit_rate=totals.hit_rate(),
            savings_usd=totals.savings_usd,
            template_id=rendered.template_id,
            template_version=rendered.template_version,
            schema_id=rendered.schema_id,
            schema_version=rendered.schema_version,
            prefix_hash=rendered.prefix_hash,
            prompt_hash=rendered.prompt_hash,
            fallback_events=tuple(events),
            reason=reason,
        )

    def _budget_terminal(
        self,
        *,
        role: Role,
        rendered: RenderedPrompt,
        day: date,
        cached_fallback: Callable[[], dict] | None,
        deterministic_fallback: Callable[[], dict] | None,
        totals: _TokenTotals,
        events: list[dict],
        reason: str,
    ) -> ServiceResult:
        new_mode = self._ledger.record_budget_refusal(
            day,
            role=role,
            reason=reason,
        )
        if new_mode is DegradationMode.HALT_INTEL:
            return self._halt_terminal(
                role=role,
                rendered=rendered,
                cached_fallback=cached_fallback,
                deterministic_fallback=deterministic_fallback,
                totals=totals,
                events=events,
                reason=reason,
            )
        if cached_fallback is not None:
            return self._degraded_result(
                role=role,
                rendered=rendered,
                source="cached_only",
                mode=DegradationMode.CACHED_ONLY,
                data=self._invoke_fallback(cached_fallback),
                totals=totals,
                events=events,
                reason=reason,
            )
        if deterministic_fallback is not None:
            return self._degraded_result(
                role=role,
                rendered=rendered,
                source="deterministic",
                mode=DegradationMode.DETERMINISTIC,
                data=self._invoke_fallback(deterministic_fallback),
                totals=totals,
                events=events,
                reason=reason,
            )
        return self._degraded_result(
            role=role,
            rendered=rendered,
            source="deterministic",
            mode=DegradationMode.DETERMINISTIC,
            data=None,
            totals=totals,
            events=events,
            reason=reason,
        )

    def _halt_terminal(
        self,
        *,
        role: Role,
        rendered: RenderedPrompt,
        cached_fallback: Callable[[], dict] | None,
        deterministic_fallback: Callable[[], dict] | None,
        totals: _TokenTotals,
        events: list[dict],
        reason: str,
    ) -> ServiceResult:
        data = self._invoke_fallback(cached_fallback)
        if data is None:
            data = self._invoke_fallback(deterministic_fallback)
        return self._degraded_result(
            role=role,
            rendered=rendered,
            source="halt_intel",
            mode=DegradationMode.HALT_INTEL,
            data=data,
            totals=totals,
            events=events,
            reason=reason,
        )

    def _provider_terminal(
        self,
        *,
        role: Role,
        rendered: RenderedPrompt,
        cached_fallback: Callable[[], dict] | None,
        deterministic_fallback: Callable[[], dict] | None,
        totals: _TokenTotals,
        events: list[dict],
        reason: str,
    ) -> ServiceResult:
        if cached_fallback is not None:
            return self._degraded_result(
                role=role,
                rendered=rendered,
                source="cached_only",
                mode=DegradationMode.CACHED_ONLY,
                data=self._invoke_fallback(cached_fallback),
                totals=totals,
                events=events,
                reason=reason,
            )
        return self._degraded_result(
            role=role,
            rendered=rendered,
            source="deterministic",
            mode=DegradationMode.DETERMINISTIC,
            data=self._invoke_fallback(deterministic_fallback),
            totals=totals,
            events=events,
            reason=reason,
        )

    def _non_provider_terminal(
        self,
        *,
        role: Role,
        rendered: RenderedPrompt,
        cached_fallback: Callable[[], dict] | None,
        deterministic_fallback: Callable[[], dict] | None,
        totals: _TokenTotals,
        events: list[dict],
        reason: str,
    ) -> ServiceResult:
        if cached_fallback is not None:
            return self._degraded_result(
                role=role,
                rendered=rendered,
                source="cached_only",
                mode=DegradationMode.CACHED_ONLY,
                data=self._invoke_fallback(cached_fallback),
                totals=totals,
                events=events,
                reason=reason,
            )
        if deterministic_fallback is not None:
            return self._degraded_result(
                role=role,
                rendered=rendered,
                source="deterministic",
                mode=DegradationMode.DETERMINISTIC,
                data=self._invoke_fallback(deterministic_fallback),
                totals=totals,
                events=events,
                reason=reason,
            )
        return self._degraded_result(
            role=role,
            rendered=rendered,
            source="deterministic",
            mode=DegradationMode.DETERMINISTIC,
            data=None,
            totals=totals,
            events=events,
            reason=reason,
        )

    def _degraded_result(
        self,
        *,
        role: Role,
        rendered: RenderedPrompt,
        source: Literal["llm", "cached_only", "deterministic", "halt_intel"],
        mode: DegradationMode,
        data: dict | None,
        totals: _TokenTotals,
        events: list[dict],
        reason: str | None,
    ) -> ServiceResult:
        return ServiceResult(
            ok=data is not None,
            role=role,
            data=data,
            served_model=None,
            provider=None,
            source=source,
            mode=mode,
            degraded=True,
            escalated=False,
            cost_usd=totals.cost_usd,
            cache_hit_rate=totals.hit_rate(),
            savings_usd=totals.savings_usd,
            template_id=rendered.template_id,
            template_version=rendered.template_version,
            schema_id=rendered.schema_id,
            schema_version=rendered.schema_version,
            prefix_hash=rendered.prefix_hash,
            prompt_hash=rendered.prompt_hash,
            fallback_events=tuple(events),
            reason=reason,
        )

    # -- misc helpers ------------------------------------------------------
    def _release_interrupted(
        self,
        reservation: Reservation,
        exc: BaseException,
    ) -> None:
        """Return reserved budget on ``KeyboardInterrupt``/``SystemExit``."""
        try:
            self._ledger.release(
                reservation,
                reason=f"interrupted:{type(exc).__name__}",
            )
        except BaseException:  # never mask the original interrupt
            logger.exception(
                "[service] failed to release interrupted reservation call_id=%s",
                reservation.call_id,
            )

    @staticmethod
    def _invoke_fallback(fallback: Callable[[], dict] | None) -> dict | None:
        if fallback is None:
            return None
        try:
            result = fallback()
        except Exception as exc:  # a broken fallback must not crash the bot
            logger.error(
                "[service] fallback callable failed: %s", type(exc).__name__
            )
            return None
        if not isinstance(result, dict):
            logger.error(
                "[service] fallback callable returned %s, expected dict",
                type(result).__name__,
            )
            return None
        return result

    @staticmethod
    def _new_call_id(role: Role) -> str:
        return f"{role}:{uuid.uuid4().hex}"

    def _today(self) -> date:
        return _as_utc(self._clock()).date()

    @staticmethod
    def _estimate(
        spec: ModelSpec,
        rendered: RenderedPrompt,
        route: RoleRoute,
    ) -> Decimal:
        if not isinstance(rendered, RenderedPrompt):
            raise ValueError("rendered prompt must be a RenderedPrompt")
        return estimate_max_cost_usd(
            rendered.messages, route.max_output_tokens, spec
        )

    def _remaining(self, day: date) -> Decimal | None:
        try:
            return self._ledger.day_totals(day).remaining_usd
        except Exception:  # logging must never mask the budget refusal
            return None

    def _add_event(
        self,
        *,
        role: Role,
        events: list[dict],
        route_tier: str,
        from_spec: ModelSpec,
        to_spec: ModelSpec | None,
        from_estimate: Decimal,
        to_estimate: Decimal | None,
        reason: str,
    ) -> dict:
        price_delta = (
            _exact_sub(to_estimate, from_estimate)
            if to_estimate is not None
            else Decimal("0")
        )
        escalated = _exact_gt(price_delta, Decimal("0"))
        event = {
            "role": role,
            "from_model": from_spec.model_id,
            "to_model": to_spec.model_id if to_spec is not None else "<none>",
            "reason": reason,
            "tier": route_tier,
            "route_tier": route_tier,
            "from_tier": from_spec.tier,
            "to_tier": to_spec.tier if to_spec is not None else None,
            "escalated": escalated,
            "degraded": True,
            "price_delta": price_delta,
        }
        logger.warning(
            "[service] fallback role=%s from_model=%s to_model=%s reason=%s "
            "tier=%s from_tier=%s to_tier=%s escalated=%s degraded=%s "
            "price_delta=%s",
            event["role"],
            event["from_model"],
            event["to_model"],
            event["reason"],
            event["tier"],
            event["from_tier"],
            event["to_tier"],
            event["escalated"],
            event["degraded"],
            event["price_delta"],
        )
        events.append(event)
        return event


__all__ = [
    "DegradationMode",
    "ServiceResult",
    "LLMService",
]
